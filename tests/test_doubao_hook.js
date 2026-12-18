// Run with node tests/test_doubao_hook.js; no real Frida or keyboard input.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '..', 'doubao.py'), 'utf8')
  .match(/HOOK_SOURCE = """\r?\n([\s\S]*?)"""/)[1];
const signature = [0x4C, 0x8B, 0xDC, 0x53, 0x56, 0x57, 0x41, 0x54, 0x41, 0x55,
                   0x41, 0x56, 0x41, 0x57, 0x48, 0x81, 0xEC, 0xB0, 0x0A, 0, 0];
const ticket = 0x564D123456789ABCn;
const uint64 = value => ({ value: BigInt(value), compare(other) {
  return this.value === other.value ? 0 : (this.value > other.value ? 1 : -1);
} });

const forwardBytes = [0xFF, 0x15, 0x7D, 0x72, 0xDE, 0, 0x48, 0x8B, 0xD8, 0x48,
  0x8D, 0x8C, 0x24, 0x20, 0x07, 0, 0, 0xE8, 0x1D, 0x88, 0xFF, 0xFF, 0x48, 0x8B, 0xC3];
function install({ bytes = signature, arch = 'x64', handsfree = false,
                   forward = forwardBytes, validIat = true } = {}) {
  const state = { original: [], messages: [], thread: 1 };
  class Address {
    constructor(value) { this.value = value; }
    add(value) { return new Address(this.value + value); }
    equals(other) { return this.value === other.value; }
    readByteArray() {
      assert.ok(this.value === 0x7DDD90 || this.value === 0x7DF19D);
      return Uint8Array.from(this.value === 0x7DDD90 ? bytes : forward).buffer;
    }
    readS32() { assert.equal(this.value, 0x7DF19D + 2); return 0xDE727D; }
    readPointer() {
      assert.equal(this.value, 0x7DF19D + 6 + 0xDE727D);
      return new Address(validIat ? 0x1234 : 0x9999);
    }
  }
  const next = new Address(0x1234);
  const context = {
    Process: { arch, platform: 'windows', getCurrentThreadId: () => state.thread,
      getModuleByName: name => name === 'user32.dll'
        ? { getExportByName(exported) { assert.equal(exported, 'CallNextHookEx'); return next; } }
        : { path: 'C:\\Program Files\\DoubaoIME\\ImeService.exe', base: new Address(0) }
    },
    rpc: {}, uint64, send: message => state.messages.push(message),
    NativeFunction: function(address) {
      assert.ok(address.equals(next));
      return (...args) => { state.original.push(args); return 77; };
    },
    NativeCallback: function(callback) { return callback; },
    Interceptor: {
      attach(address, callbacks) { assert.equal(address.value, 0x7DDD90); state.hook = callbacks; },
      replace(address, callback) { assert.ok(address.equals(next)); state.forward = callback; }, flush() {}
    }
  };
  vm.runInNewContext(source, context);
  context.rpc.exports.install(String(ticket), handsfree);
  state.callNext = (edge, { caller = 0x7DF1A3, code = 0, message = edge.message, event = edge.event } = {}) =>
    state.forward.call({ returnAddress: new Address(caller) }, 0, code, { toNumber: () => message }, event);
  return state;
}

function enter(state, { vk = 0xA5, marker = ticket, flags = 0x33, message = 0x104, code = 0 } = {}) {
  const memory = { flags, marker };
  const event = {
    equals(other) { return this === other; },
    readU32: () => vk,
    add(offset) {
      if (offset === 8) return {
        readU32: () => memory.flags, writeU32: value => { memory.flags = value; }
      };
      assert.equal(offset, 16);
      return {
        readU64: () => uint64(memory.marker), writeU64: value => { memory.marker = BigInt(value); }
      };
    }
  };
  const invocation = {};
  state.hook.onEnter.call(invocation, [{ toInt32: () => code }, { toUInt32: () => message }, event]);
  return { memory, event, message, invocation };
}
function leave(state, edge) { state.hook.onLeave.call(edge.invocation); }
function edge(state, options) {
  const item = enter(state, options);
  leave(state, item);
  return item.memory;
}

const hold = install();
assert.deepEqual(edge(hold), { flags: 0x21, marker: 0n });
assert.deepEqual(edge(hold, { flags: 0xB3, message: 0x105 }), { flags: 0xA1, marker: 0n });
assert.deepEqual(edge(hold, { vk: 0x20 }), { flags: 0x33, marker: ticket });
assert.equal(hold.forward, undefined);
assert.ok(install({ forward: [0], validIat: false }).hook);
for (const change of [
  { marker: 0n }, { marker: ticket + 1n }, { vk: 0x41 }, { code: -1 }, { message: 0x200 }
]) {
  const result = edge(hold, change);
  assert.equal(result.flags, 0x33);
  assert.equal(result.marker, change.marker === undefined ? ticket : change.marker);
}
assert.deepEqual(edge(hold, { flags: 1 }), { flags: 1, marker: ticket });
assert.throws(() => install({ bytes: [0] }), /signature changed/);
assert.throws(() => install({ arch: 'ia32' }), /Windows x64/);
for (const wrong of [{ bytes: [0] }, { forward: [0] }, { validIat: false }]) {
  assert.throws(() => install({ handsfree: true, ...wrong }), /signature changed/);
}

const free = install({ handsfree: true });
for (const message of [0x100, 0x101]) {
  const item = enter(free, { vk: 0x20, message, flags: message === 0x101 ? 0xB3 : 0x33 });
  assert.equal(item.memory.marker, 0n);
  assert.equal(item.memory.flags, message === 0x101 ? 0xA1 : 0x21);
  assert.equal(free.callNext(item), 1);
  leave(free, item);
}
assert.equal(free.original.length, 0);
assert.deepEqual(free.messages.map(message => message.type), ['key_processed', 'key_processed']);
for (const change of [{ marker: 0n }, { vk: 0xA5 }, { vk: 0x41 }, { code: -1 }, { flags: 1 }]) {
  const item = enter(free, { vk: 0x20, ...change });
  const before = free.original.length;
  assert.equal(free.callNext(item), 77);
  assert.equal(free.original.length, before + 1);
  assert.equal(free.original.at(-1)[3], item.event);
  leave(free, item);
}
const outer = enter(free, { vk: 0x20 });
for (const override of [{ caller: 1 }, { code: -1 }, { message: 0x101 }, { event: { different: true } }]) {
  assert.equal(free.callNext(outer, override), 77);
}
const nested = enter(free, { vk: 0x41, marker: 0n });
assert.equal(free.callNext(outer), 77); // Outer ownership cannot consume a nested callback.
assert.equal(free.callNext(nested), 77);
leave(free, nested);
assert.equal(free.callNext(outer), 1);
free.thread = 2;
assert.equal(free.callNext(outer), 77); // Ownership never crosses threads.
free.thread = 1;
leave(free, outer);
assert.equal(free.callNext(outer), 77); // No stale ownership after native cleanup.
assert.equal(free.messages.filter(message => message.vk === 0x20).length, 3);
assert.ok(free.messages.some(message => message.vk === 0xA5));
const owner = enter(free, { vk: 0x20 });
const child = enter(free, { vk: 0x20, message: 0x101 });
assert.equal(free.callNext(owner), 77);
assert.equal(free.callNext(child), 1);
leave(free, child);
assert.equal(free.callNext(owner), 1);
leave(free, owner);
assert.equal(free.messages.filter(message => message.vk === 0x20).length, 5);

// Exercise the actual config normalizer and preset handlers without a browser.
(async function verifyUI() {

const elements = new Map();
const element = selector => {
  if (!elements.has(selector)) elements.set(selector, {
    value: '', options: [{ value: 'hold' }, { value: 'tap' }, { value: 'toggle' }],
    addEventListener(name, callback) { this[name] = callback; }
  });
  return elements.get(selector);
};
const mapping = fs.readFileSync(path.join(__dirname, '..', 'web', 'mapping.js'), 'utf8')
  .replace(/^import .*;\r?\n/gm, '').replace(/export \{[\s\S]*?\};\s*$/, '');
const ui = { $: element, t: key => key, api: async () => ({ok: true, voice: {key: 'RALT', mods: []}}) };
vm.runInNewContext(mapping, ui);
const spec = { mode: 'hold', key: 'RALT', mods: [], provider: 'doubao' };
ui.config = ui.normalizeConfig({ voice: spec });
assert.equal(ui.config.voice.provider, 'doubao');
let shownMods;
ui.buildMods = (_container, mods) => { shownMods = mods; };
ui.bindCapture = () => {};
ui.renderPadLabels = () => {};
ui.document = { activeElement: null };
ui.bindMappingUI();
ui.renderConfigAll();
assert.equal(element('#voicePreset').value, '');
assert.equal(ui.config.voice.provider, 'doubao');
assert.equal(element('#voiceMode').value, 'hold');
assert.equal(element('#voiceMode').options[1].disabled, true);
assert.equal(element('#btnTestVoice').disabled, true);
assert.equal(element('#voiceMode').options[2].disabled, false);
element('#voiceMode').value = 'toggle';
await element('#voiceMode').change();
assert.equal(element('#voiceKey').value, 'RALT');
assert.deepEqual(Array.from(shownMods), []);
assert.equal(element('#btnSaveVoice').disabled, false);
assert.equal(element('#voiceToggleHint').hidden, false);
assert.equal(element('#voiceToggleHint').textContent, 'voice.doubaoToggleHint');
element('#voiceMode').value = 'hold';
element('#voiceMode').change();
assert.equal(element('#voiceKey').value, 'RALT');
assert.deepEqual(Array.from(shownMods), []);
element('#voicePreset').value = 'qwen';
element('#voicePreset').change({ target: { value: 'qwen' } });
assert.equal(ui.config.voice.provider, undefined);
assert.equal(element('#voiceMode').options[1].disabled, false);
assert.equal(element('#btnTestVoice').disabled, false);
assert.equal(element('#voiceToggleHint').textContent, 'voice.toggleHint');

ui.api = async () => ({ ok: true, voice: { key: 'SPACE', mods: ['RALT'] } });
element('#voicePreset').value = 'doubao';
await element('#voicePreset').change({ target: { value: 'doubao' } });
assert.equal(ui.config.voice.provider, 'doubao-keyboard');
assert.equal(element('#voiceMode').value, 'toggle');
assert.equal(element('#voiceMode').options[0].disabled, true);
assert.equal(element('#voiceMode').options[2].disabled, false);
assert.equal(element('#voiceKey').value, 'SPACE');
assert.deepEqual(Array.from(shownMods), ['RALT']);
assert.equal(element('#btnSaveVoice').disabled, false);
const keyboardSpec = { mode: 'toggle', key: 'SPACE', mods: ['RALT'], provider: 'doubao-keyboard' };
ui.config = ui.normalizeConfig({ voice: keyboardSpec });
element('#voicePreset').value = '';
ui.renderConfigAll();
assert.equal(element('#voicePreset').value, 'doubao');
assert.equal(ui.imeVoiceLabel(keyboardSpec), 'voice.toggle RALT+SPACE');
const html = fs.readFileSync(path.join(__dirname, '..', 'web', 'index.html'), 'utf8');
assert.equal((html.match(/<option value="doubao"/g) || []).length, 1);
assert.ok(!html.includes('<option value="doubao-keyboard"'));
assert.ok(html.includes('<option value="voice_toggle"'));
ui.selectedKey = 'netflix';
element('#mapType').value = 'voice_toggle';
element('#mapValue').value = 'ESC';
ui.syncMappingFields();
for (const field of ['Key', 'Mods', 'Mouse', 'Text']) assert.equal(element('#field' + field).hidden, true);
assert.equal(element('#btnSaveMap').disabled, false);
ui.renderConfigAll = () => {};
ui.saveConfig = () => {};
element('#btnSaveMap').click();
assert.equal(ui.config.keys.netflix.type, 'voice_toggle');
assert.equal(ui.config.keys.netflix.value, '');
assert.equal(ui.describe(ui.config.keys.netflix), 'map.voiceToggle');
assert.equal(ui.config.voice.key, 'SPACE');
assert.equal(ui.config.voice.provider, 'doubao-keyboard');
ui.config.voice.mode = 'hold';
ui.syncMappingFields();
assert.equal(element('#btnSaveMap').disabled, true);
assert.equal(element('#mapPanelHint').textContent, 'map.toggleRequired');

})().then(() => console.log('Doubao hook filtering and native shortcut UI checks passed')).catch(error => { console.error(error); process.exitCode = 1; });
