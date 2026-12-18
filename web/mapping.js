import { t } from './i18n.js';
import { $, $$, api, el, showPage, toast } from './ui.js';

/* ==================== 常量 ==================== */
// 修饰键顺序：左右分开，RALT / RCTRL 排最前
var MOD_ORDER = ['RALT', 'RCTRL', 'CTRL', 'SHIFT', 'ALT', 'LWIN', 'RSHIFT', 'RWIN'];
var MOD_LABEL = {
  RALT: 'RAlt', RCTRL: 'RCtrl', CTRL: 'Ctrl', SHIFT: 'Shift',
  ALT: 'Alt', LWIN: 'Win', RSHIFT: 'RShift', RWIN: 'RWin'
};
var MOD_CODES = {
  ControlLeft: 1, ControlRight: 1, ShiftLeft: 1, ShiftRight: 1,
  AltLeft: 1, AltRight: 1, MetaLeft: 1, MetaRight: 1
};

// 物理键盘 e.code → 后端目标键写法（大写、无空格）
var CODE_MAP = {
  Enter: 'ENTER', NumpadEnter: 'NUM_ENTER', Escape: 'ESC', Backspace: 'BACKSPACE',
  Tab: 'TAB', Space: 'SPACE', CapsLock: 'CAPSLOCK', Delete: 'DELETE', Insert: 'INSERT',
  BracketLeft: 'LBRACKET', BracketRight: 'RBRACKET', Backquote: 'BACKQUOTE',
  Equal: 'EQUAL', Minus: 'MINUS', Comma: 'COMMA', Period: 'PERIOD', Slash: 'SLASH',
  Semicolon: 'SEMICOLON', Quote: 'QUOTE', Backslash: 'BACKSLASH',
  AltRight: 'RALT', AltLeft: 'LALT', ControlRight: 'RCTRL', ControlLeft: 'LCTRL',
  ShiftRight: 'RSHIFT', ShiftLeft: 'LSHIFT', MetaRight: 'RWIN', MetaLeft: 'LWIN',
  ArrowUp: 'UP', ArrowDown: 'DOWN', ArrowLeft: 'LEFT', ArrowRight: 'RIGHT',
  Home: 'HOME', End: 'END', PageUp: 'PAGEUP', PageDown: 'PAGEDOWN',
  PrintScreen: 'PRINTSCREEN', ScrollLock: 'SCROLLLOCK', Pause: 'PAUSE',
  NumpadAdd: 'NUM_ADD', NumpadSubtract: 'NUM_SUB', NumpadMultiply: 'NUM_MUL',
  NumpadDivide: 'NUM_DIV', NumpadDecimal: 'NUM_DOT'
};

function codeToKey(code) {
  if (!code) return '';
  if (CODE_MAP[code]) return CODE_MAP[code];
  if (/^Key[A-Z]$/.test(code)) return code.slice(3);
  if (/^Digit[0-9]$/.test(code)) return code.slice(5);
  if (/^Numpad[0-9]$/.test(code)) return 'NUM_' + code.slice(6);
  if (/^F[0-9]{1,2}$/.test(code)) return code;
  return code.toUpperCase();
}

var KEY_LABEL = {
  ENTER: 'Enter', ESC: 'Esc', BACKSPACE: 'Backspace', TAB: 'Tab', SPACE: 'Space',
  LBRACKET: '[', RBRACKET: ']', BACKQUOTE: '`', EQUAL: '=', MINUS: '-',
  COMMA: ',', PERIOD: '.', SLASH: '/', SEMICOLON: ';', QUOTE: "'", BACKSLASH: '\\',
  CAPSLOCK: 'CapsLock', DELETE: 'Delete', INSERT: 'Insert',
  UP: '↑', DOWN: '↓', LEFT: '←', RIGHT: '→',
  HOME: 'Home', END: 'End', PAGEUP: 'PageUp', PAGEDOWN: 'PageDown',
  LALT: 'LAlt', RALT: 'RAlt', LCTRL: 'LCtrl', RCTRL: 'RCtrl',
  LSHIFT: 'LShift', RSHIFT: 'RShift', LWIN: 'LWin', RWIN: 'RWin', WIN: 'Win'
};
function keyLabel(k) { return KEY_LABEL[k] || k || '—'; }

// 这里存的是 i18n key，显示时统一走 t()（换语言后重渲染即可，不用重建 DOM）
var MOUSE_LABEL = {
  wheel_up: 'mouse.wheelUp', wheel_down: 'mouse.wheelDown',
  left: 'mouse.left', right: 'mouse.right', middle: 'mouse.middle'
};
var MOUSE_VALUES = ['wheel_up', 'wheel_down', 'left', 'right', 'middle'];

// 按键实物排布
var DPAD = [
  { id: 'up', name: 'kname.up' }, { id: 'left', name: 'kname.left' }, { id: 'ok', name: 'kname.ok' },
  { id: 'right', name: 'kname.right' }, { id: 'down', name: 'kname.down' }
];
var PAD_MAIN = [
  { id: 'back', name: 'kname.back' }, { id: 'voice', name: 'kname.voice' },
  { id: 'home', name: 'kname.home' }, { id: 'mute', name: 'kname.mute' },
  { id: 'youtube', name: 'kname.youtube' }, { id: 'netflix', name: 'kname.netflix' },
  { id: 'power', name: 'kname.power' }, { id: 'input', name: 'kname.input' }
];
var PAD_SIDE = [
  { id: 'volup', name: '+', sub: 'kname.volupSub' },
  { id: 'voldown', name: '−', sub: 'kname.voldownSub' }
];
var ALL_DEFS = DPAD.concat(PAD_MAIN, PAD_SIDE);
var KEY_NAME = {};
ALL_DEFS.forEach(function (d) { KEY_NAME[d.id] = d.name; });
// 按键显示名：字典里没有的 id 直接显示 id 本身
function keyName(id) { return KEY_NAME[id] ? t(KEY_NAME[id]) : id; }

// 推荐配置（前端硬编码）
var RECOMMENDED_KEYS = {
  ok: { type: 'key', value: 'ENTER', mods: [], text: '' },
  back: { type: 'key', value: 'ESC', mods: [], text: '' },
  up: { type: 'holdmouse', value: 'wheel_up', mods: [], text: '' },
  down: { type: 'holdmouse', value: 'wheel_down', mods: [], text: '' },
  left: { type: 'combo', value: 'LBRACKET', mods: ['CTRL', 'SHIFT'], text: '' },
  right: { type: 'combo', value: 'RBRACKET', mods: ['CTRL', 'SHIFT'], text: '' },
  home: { type: 'combo', value: 'A', mods: ['CTRL', 'ALT'], text: '' },
  power: { type: 'combo', value: 'N', mods: ['CTRL'], text: '' },
  input: { type: 'combo', value: 'P', mods: ['CTRL'], text: '' },
  youtube: { type: 'combo', value: 'BACKQUOTE', mods: ['CTRL'], text: '' },
  mute: { type: 'combo', value: 'J', mods: ['CTRL'], text: '' },
  netflix: { type: 'combo', value: 'R', mods: ['CTRL'], text: '' },
  volup: { type: 'combo', value: 'EQUAL', mods: ['CTRL'], text: '' },
  voldown: { type: 'combo', value: 'MINUS', mods: ['CTRL'], text: '' },
  voice: { type: 'hold', value: 'RALT', mods: [], text: '' }
};
var RECOMMENDED_VOICE = { mode: 'hold', key: 'RALT', mods: [] };

// 输入法预设（tip 存 i18n key）
var VOICE_PRESETS = {
  qwen: { mode: 'hold', key: 'RALT', mods: [], tip: '' },
  sogou: { mode: 'hold', key: 'RCTRL', mods: [], tip: '' },
  wechat: { mode: 'hold', key: 'LWIN', mods: ['CTRL', 'LWIN'], tip: '' },
  win: { mode: 'tap', key: 'H', mods: ['LWIN'], tip: '' },
  doubao: { mode: 'toggle', key: 'RALT', mods: [], provider: 'doubao-keyboard', tip: 'voice.tip.doubao' },
  custom: null
};

var config = null;         // /api/config（以服务端为准）
var configLoaded = false;  // 未成功读到后端配置前，禁止保存
var selectedKey = null;
var locateMode = false;
var signalTimer = null;
var keyEls = {};

/* ==================== 配置辅助 ==================== */
function describe(m) {
  if (!m || !m.type) return null;
  var mods = (m.mods || []).map(function (x) { return MOD_LABEL[x] || x; });
  var v = keyLabel(m.value);
  var list;
  switch (m.type) {
    case 'voice_toggle': return t('map.voiceToggle');
    case 'key': return v;
    case 'combo':
      list = mods.concat(m.value ? [v] : []);
      return list.length ? list.join('+') : '—';
    case 'hold': return t('map.hold', v);
    case 'holdcombo':
      list = mods.concat(m.value ? [v] : []);
      return t('map.hold', list.length ? list.join('+') : '—');
    case 'mouse': return MOUSE_LABEL[m.value] ? t(MOUSE_LABEL[m.value]) : (m.value || '—');
    case 'holdmouse': {
      var mv = MOUSE_LABEL[m.value] ? t(MOUSE_LABEL[m.value]) : (m.value || '—');
      // 滚轮按住是"连续滚"，跟"按住左键"不是一回事，标签要分开写
      var rep = (m.value === 'wheel_up' || m.value === 'wheel_down');
      return t(rep ? 'map.holdWheel' : 'map.hold', mv);
    }
    case 'text':
      if (!m.text) return t('map.textEmpty');
      return t('map.textPrefix', m.text.length > 10 ? m.text.slice(0, 10) + '…' : m.text);
    default: return null;
  }
}

// 语音键优先读 keys.voice，没有则回落到 /api/config 的 voice 字段
function effectiveMapping(id) {
  var m = (config && config.keys) ? config.keys[id] : null;
  if (m && m.type) return m;
  if (id === 'voice' && config && config.voice && config.voice.key) {
    var mods = config.voice.mods || [];
    var hold = config.voice.mode === 'hold';
    return {
      type: hold ? (mods.length ? 'holdcombo' : 'hold') : (mods.length ? 'combo' : 'key'),
      value: config.voice.key,
      mods: mods,
      text: ''
    };
  }
  return null;
}

/* ==================== 按键面板 ==================== */
function makeKeyButton(def) {
  var b = el('button', 'key');
  b.type = 'button';
  b.dataset.key = def.id;
  var n = el('span', 'key-name', t(def.name));
  var mp = el('span', 'key-map', t('map.unmapped'));
  b.appendChild(n);
  b.appendChild(mp);
  if (def.sub) b.setAttribute('title', t(def.sub));
  b.addEventListener('click', function () { selectKey(def.id, false); });
  keyEls[def.id] = b;
  return b;
}

function buildPad() {
  var pad = $('#pad');
  pad.innerHTML = '';
  var dpad = el('div', 'dpad');
  DPAD.forEach(function (d) {
    var b = makeKeyButton(d);
    b.style.gridArea = d.id;
    dpad.appendChild(b);
  });
  pad.appendChild(dpad);
  pad.appendChild(el('div', 'pad-sep'));

  var grid = el('div', 'pad-grid');
  PAD_MAIN.forEach(function (d) { grid.appendChild(makeKeyButton(d)); });
  pad.appendChild(grid);
  pad.appendChild(el('div', 'pad-sep'));

  var side = el('div', 'pad-side');
  side.appendChild(el('span', 'pad-side-label', t('kname.side')));
  var sk = el('div', 'pad-side-keys');
  PAD_SIDE.forEach(function (d) {
    var b = makeKeyButton(d);
    b.querySelector('.key-name').textContent = t(d.name);
    sk.appendChild(b);
  });
  side.appendChild(sk);
  pad.appendChild(side);
}

// 键帽上的名字（换语言要跟着变）
function renderPadNames() {
  ALL_DEFS.forEach(function (d) {
    var b = keyEls[d.id];
    if (!b) return;
    var n = b.querySelector('.key-name');
    if (n) n.textContent = t(d.name);
  });
}

function renderPadLabels() {
  ALL_DEFS.forEach(function (d) {
    var b = keyEls[d.id];
    if (!b) return;
    var m = effectiveMapping(d.id);
    var label = describe(m);
    var mp = b.querySelector('.key-map');
    if (label) {
      mp.textContent = label;
      b.classList.remove('unmapped');
    } else {
      mp.textContent = t('map.unmapped');
      b.classList.add('unmapped');
    }
    if (d.id === selectedKey) b.classList.add('selected');
    else b.classList.remove('selected');
  });
}

// 语音页预设备注（换语言要跟着变）
function doubaoProvider(value) {
  return value === 'doubao' || value === 'doubao-keyboard' ? value : undefined;
}

function renderVoiceTip() {
  var tip = $('#voiceTip');
  if (!tip) return;
  var sel = $('#voicePreset');
  var p = sel ? VOICE_PRESETS[sel.value] : null;
  tip.textContent = (p && p.tip) ? t(p.tip) : '';
  $('#voiceToggleHint').hidden = $('#voiceMode').value !== 'toggle';
  var doubao = config && doubaoProvider(config.voice.provider);
  $('#voiceToggleHint').textContent = t(doubao ? 'voice.doubaoToggleHint' : 'voice.toggleHint');
  Array.from($('#voiceMode').options).forEach(function (option) {
    option.disabled = (doubao === 'doubao-keyboard' && option.value !== 'toggle') || (doubao === 'doubao' && option.value === 'tap');
  });
  $('#btnTestVoice').disabled = !!doubao;
}

/* ==================== 映射编辑面板 ==================== */
function buildMods(container, checked) {
  container.innerHTML = '';
  MOD_ORDER.forEach(function (m) {
    var lab = el('label', 'mod');
    var cb = document.createElement('input');
    cb.type = 'checkbox';
    cb.value = m;
    cb.checked = (checked || []).indexOf(m) >= 0;
    lab.appendChild(cb);
    lab.appendChild(el('span', null, MOD_LABEL[m]));
    container.appendChild(lab);
  });
}
function readMods(container) {
  return $$('input:checked', container).map(function (i) { return i.value; });
}

// 捕获按钮：点击进入捕获态，按物理键后用 e.code 解析
// 「按键捕获」不只抓键盘键，**鼠标动作也能抓**：滚一下滚轮 = 滚轮上/下，
// 点一下鼠标键 = 左/中/右。抓到鼠标动作时按当前"按一下 / 按住"的语义自动选类型：
//   key / combo（按一下）      → mouse     （点一下滚一格）
//   hold / holdcombo（按住）   → holdmouse （按住一直滚 / 按住不放，松开才抬）
//   mouse / holdmouse          → 保持不变
// 这样"按住不放 + 滚轮"不用先绕去类型下拉框里翻。
function mouseTypeFor(current) {
  if (current === 'key' || current === 'combo') return 'mouse';
  if (current === 'hold' || current === 'holdcombo') return 'holdmouse';
  return current === 'holdmouse' ? 'holdmouse' : 'mouse';
}

function bindCapture(btn, input, hintEl, isComboType, mouseSelect) {
  var armed = false;
  function disarm() {
    armed = false;
    btn.classList.remove('armed');
    btn.textContent = t('map.capture');
    if (hintEl) hintEl.textContent = '';
  }
  if (mouseSelect) $('#mapType').addEventListener('change', disarm);
  function takeMouse(value) {
    var next = mouseTypeFor($('#mapType').value);
    $('#mapType').value = next;
    if (mouseSelect) mouseSelect.value = value;
    if (input) input.value = '';
    syncMappingFields();
    disarm();
  }
  btn.addEventListener('click', function () {
    if (armed) { disarm(); return; }
    armed = true;
    btn.classList.add('armed');
    btn.textContent = t('map.captureArmed');
    if (hintEl) {
      hintEl.textContent = (isComboType && isComboType())
        ? t('map.captureHintCombo')
        : t('map.captureHint');
    }
  });
  window.addEventListener('keydown', function (e) {
    if (!armed) return;
    // combo 类型下忽略纯粹的修饰键，方便用户先按住修饰键再按主键
    if (isComboType && isComboType() && MOD_CODES[e.code]) {
      if (hintEl) hintEl.textContent = t('map.captureHintMods');
      e.preventDefault();
      return;
    }
    e.preventDefault();
    e.stopPropagation();
    input.value = codeToKey(e.code);
    disarm();
  }, true);
  // 滚轮：必须 passive:false 才拦得住页面滚动
  window.addEventListener('wheel', function (e) {
    if (!armed || !mouseSelect || selectedKey === 'voice') return;
    e.preventDefault();
    e.stopPropagation();
    takeMouse(e.deltaY < 0 ? 'wheel_up' : 'wheel_down');
  }, { capture: true, passive: false });
  // 鼠标键：点在按钮/输入框上不算（那是"取消捕获"或"改别的字段"）
  window.addEventListener('mousedown', function (e) {
    if (!armed || !mouseSelect || selectedKey === 'voice') return;
    if (e.target && e.target.closest && e.target.closest('button, select, input, textarea, a')) return;
    e.preventDefault();
    e.stopPropagation();
    takeMouse(e.button === 0 ? 'left' : (e.button === 1 ? 'middle' : 'right'));
  }, true);
}

function syncMappingFields() {
  var type = $('#mapType').value;
  $('#fieldKey').hidden = !(type === 'key' || type === 'combo' || type === 'hold' || type === 'holdcombo');
  $('#fieldMods').hidden = !(type === 'combo' || type === 'holdcombo');
  $('#fieldMouse').hidden = !(type === 'mouse' || type === 'holdmouse');
  $('#fieldText').hidden = (type !== 'text');
  var toggle = type === 'voice_toggle';
  var needsToggle = toggle && (!config || config.voice.mode !== 'toggle');
  $('#btnSaveMap').disabled = needsToggle;
  var hint = selectedKey === 'voice' ? 'map.hintVoice' : 'map.hintSave';
  if (toggle) hint = needsToggle ? 'map.toggleRequired' : 'map.toggleHint';
  $('#mapPanelHint').textContent = t(hint);
}

function selectKey(id, scroll) {
  selectedKey = id;
  renderPadLabels();
  renderMappingPanel();
  if (scroll) {
    var b = keyEls[id];
    if (b) {
      b.classList.remove('locate');
      void b.offsetWidth;
      b.classList.add('locate');
      setTimeout(function () { b.classList.remove('locate'); }, 1100);
      if (window.innerWidth <= 1000 && b.scrollIntoView) {
        b.scrollIntoView({ behavior: 'smooth', block: 'center' });
      }
    }
  }
}

function renderMappingPanel() {
  var head = $('#mappingHead');
  var empty = $('#mappingEmpty');
  var form = $('#mappingForm');

  if (!selectedKey) {
    head.textContent = t('map.edit');
    empty.hidden = false;
    form.hidden = true;
    return;
  }

  empty.hidden = true;
  form.hidden = false;
  head.innerHTML = '';
  head.appendChild(document.createTextNode(t('map.editOf', keyName(selectedKey))));
  var badge = el('span', 'badge', selectedKey);
  head.appendChild(badge);

  var m = (config && config.keys ? config.keys[selectedKey] : null) || null;
  var shown = m || effectiveMapping(selectedKey);

  var voiceKey = selectedKey === 'voice';
  $('#mapType').closest('.field').hidden = voiceKey;
  $('#btnClearMap').hidden = voiceKey;
  $('#mapType').value = voiceKey ? 'combo' : (shown ? shown.type : 'key');
  buildMods($('#mapMods'), shown ? shown.mods : []);
  $('#mapValue').value = (shown && shown.value && MOUSE_VALUES.indexOf(shown.value) < 0) ? shown.value : '';
  $('#mapText').value = (shown && shown.text) ? shown.text : '';
  $('#mapMouse').value = (shown && MOUSE_VALUES.indexOf(shown.value) >= 0) ? shown.value : 'wheel_up';

  $('#btnSaveMap').textContent = t('map.save');

  syncMappingFields();
}

function currentPanelMapping() {
  var type = $('#mapType').value;
  var m = { type: type, value: '', mods: [], text: '' };
  if (type === 'key' || type === 'combo' || type === 'hold' || type === 'holdcombo') {
    m.value = ($('#mapValue').value || '').trim().toUpperCase();
  } else if (type === 'mouse' || type === 'holdmouse') {
    m.value = $('#mapMouse').value;
  } else if (type === 'text') {
    m.text = $('#mapText').value;
  }
  if (type === 'combo' || type === 'holdcombo') m.mods = readMods($('#mapMods'));
  return m;
}

/* ==================== 保存配置 ==================== */
function saveConfig() {
  if (!configLoaded || !config) {
    toast(t('toast.notLoaded'), true);
    return Promise.resolve(false);
  }
  return api('/api/config', { method: 'POST', body: JSON.stringify(config) }).then(function (r) {
    if (r && r.ok) {
      toast(r.msg || t('toast.saved'));
      return true;
    }
    toast((r && r.msg) || t('toast.saveFail'), true);
    // 保存失败时以服务端为准重新拉取
    return loadConfig().then(function () { return false; });
  });
}

function loadConfig() {
  return api('/api/config').then(function (r) {
    // 必须是形如配置对象的响应才接受，否则保持“未读到”状态，避免用空配置覆盖后端
    if (r && typeof r === 'object' &&
        ('keys' in r || 'remote_addr' in r || 'voice' in r || 'audio' in r)) {
      applyConfig(r);
      return true;
    } else {
      configLoaded = false;
      toast(t('toast.loadConfigFail'), true);
    }
    renderConfigAll();
    return configLoaded;
  });
}

function normalizeConfig(r) {
  var keys = {};
  if (r.keys && typeof r.keys === 'object') {
    Object.keys(r.keys).forEach(function (k) {
      var m = r.keys[k];
      if (m && typeof m === 'object' && m.type) {
        keys[k] = {
          type: m.type,
          value: m.value == null ? '' : String(m.value),
          mods: Array.isArray(m.mods) ? m.mods.slice() : [],
          text: m.text == null ? '' : String(m.text)
        };
      }
    });
  }
  return {
    remote_addr: r.remote_addr == null ? '' : String(r.remote_addr),
    voice: {
      mode: (r.voice && r.voice.mode) || 'hold',
      key: (r.voice && r.voice.key) || '',
      mods: (r.voice && Array.isArray(r.voice.mods)) ? r.voice.mods.slice() : [],
      provider: doubaoProvider(r.voice && r.voice.provider)
    },
    audio: {
      gain: (r.audio && typeof r.audio.gain === 'number') ? r.audio.gain : 4.0,
      agc: !!(r.audio && r.audio.agc),
      relay: !!(r.audio && r.audio.relay)
    },
    keys: keys
  };
}

function renderConfigAll() {
  if (!config) return;
  renderPadLabels();
  if (selectedKey) renderMappingPanel();
  // 语音页
  if (document.activeElement !== $('#voiceMode')) $('#voiceMode').value = config.voice.mode || 'hold';
  if (document.activeElement !== $('#voiceKey')) $('#voiceKey').value = config.voice.key || '';
  buildMods($('#voiceMods'), config.voice.mods);
  if (config.voice.provider === VOICE_PRESETS.doubao.provider) $('#voicePreset').value = 'doubao';
  else if ($('#voicePreset').value === 'doubao') $('#voicePreset').value = '';
  renderVoiceTip();
  // 设置页
  if (document.activeElement !== $('#remoteAddr')) $('#remoteAddr').value = config.remote_addr || '';
  var g = $('#gain');
  if (document.activeElement !== g) {
    g.value = config.audio.gain;
    $('#gainVal').textContent = Number(config.audio.gain).toFixed(1) + '×';
  }
  $('#agc').checked = !!config.audio.agc;
  $('#relay').checked = !!config.audio.relay;
}

function applyConfig(r) {
  config = normalizeConfig(r);
  configLoaded = true;
  renderConfigAll();
}

function setRemoteAddr(addr) {
  if (config) config.remote_addr = String(addr);
}

/* ==================== 遥控器实时事件 ==================== */
// 回到"等待信号"的静止态（换语言时也用它，免得停在旧语言）
function resetSignal() {
  var sig = $('#signal');
  var txt = $('#sigText');
  if (txt) txt.textContent = t('sig.wait');
  if (sig) sig.classList.remove('mapped', 'unmapped', 'flash');
}

function signalPing(id, down) {
  var sig = $('#signal');
  var txt = $('#sigText');
  var mapped = !!effectiveMapping(id);
  sig.classList.remove('flash');
  void sig.offsetWidth;
  sig.classList.add('flash');
  sig.classList.toggle('mapped', mapped);
  sig.classList.toggle('unmapped', !mapped);
  txt.textContent = (down ? t('sig.down', keyName(id)) : t('sig.up', keyName(id)))
    + (mapped ? '' : t('sig.unmapped'));
  clearTimeout(signalTimer);
  signalTimer = setTimeout(resetSignal, 2600);
}

function onKeyEvent(id, down) {
  signalPing(id, down);
  var b = keyEls[id];
  if (b) {
    if (down) {
      b.classList.add('down');
      b.classList.remove('pulse');
      void b.offsetWidth;
      b.classList.add('pulse');
    } else {
      b.classList.remove('down');
    }
    setTimeout(function () { b.classList.remove('pulse'); }, 520);
  }
  if (down && locateMode) selectKey(id, true);
}

/* ==================== 导出 / 导入 ==================== */
function exportConfig() {
  if (!configLoaded || !config) { toast(t('toast.notLoadedShort'), true); return; }
  var text = JSON.stringify(config, null, 2);
  var blob = new Blob([text], { type: 'application/json' });
  var url = URL.createObjectURL(blob);
  var a = document.createElement('a');
  a.href = url;
  a.download = 'vibe-mote-config.json';
  document.body.appendChild(a);
  a.click();
  document.body.removeChild(a);
  setTimeout(function () { URL.revokeObjectURL(url); }, 1500);
  toast(t('toast.exported'));
}

function importConfig(file) {
  var reader = new FileReader();
  reader.onload = function () {
    var obj;
    try { obj = JSON.parse(String(reader.result)); } catch (e) { toast(t('toast.importJson'), true); return; }
    if (!obj || typeof obj !== 'object') { toast(t('toast.importObj'), true); return; }
    if (!configLoaded) { toast(t('toast.notLoaded'), true); return; }
    if (obj.remote_addr != null) config.remote_addr = String(obj.remote_addr);
    if (obj.audio) {
      config.audio = {
        gain: typeof obj.audio.gain === 'number' ? obj.audio.gain : config.audio.gain,
        agc: !!obj.audio.agc,
        relay: !!obj.audio.relay
      };
    }
    if (obj.voice && typeof obj.voice === 'object') {
      config.voice = {
        mode: obj.voice.mode || 'hold',
        key: obj.voice.key || '',
        mods: Array.isArray(obj.voice.mods) ? obj.voice.mods.slice() : [],
        provider: doubaoProvider(obj.voice.provider)
      };
    }
    if (obj.keys && typeof obj.keys === 'object') {
      var keys = {};
      Object.keys(obj.keys).forEach(function (k) {
        var m = obj.keys[k];
        if (m && typeof m === 'object' && m.type) {
          keys[k] = {
            type: m.type,
            value: m.value == null ? '' : String(m.value),
            mods: Array.isArray(m.mods) ? m.mods.slice() : [],
            text: m.text == null ? '' : String(m.text)
          };
        }
      });
      config.keys = keys;
    }
    renderConfigAll();
    saveConfig().then(function (ok) { if (ok) toast(t('toast.imported')); });
  };
  reader.readAsText(file);
}

/* ==================== 预设方案（应用 × 输入法） ==================== */
var PROFILES = null;
var profChoice = { app: 'workbuddy', ime: 'qwen' };

function loadProfiles() {
  return api('/api/profiles').then(function (r) {
    // ★ 形状校验：apps/imes 不是数组时下面 forEach 会抛，整个预设方案就废了。
    if (!r || !Array.isArray(r.apps) || !Array.isArray(r.imes) || !r.apps.length) {
      return false;
    }
    PROFILES = r;
    var sa = $('#profApp'), si = $('#profIme');
    sa.innerHTML = ''; si.innerHTML = '';
    r.apps.forEach(function (a) {
      var o = document.createElement('option');
      o.value = a.id; o.textContent = a.name; sa.appendChild(o);
    });
    r.imes.forEach(function (m) {
      var o = document.createElement('option');
      o.value = m.id;
      // 选项名只留输入法名字本身，不挂任何后缀 —— 下拉框里又长又乱；
      // 下拉框里又长又乱；这些差别下面那行备注（profNote）已经写清楚了，
      // 而且每条都给了"为什么"和"怎么办"。
      o.textContent = m.name;
      si.appendChild(o);
    });
    // 后端配置里记着上次选的是哪套；读到就还原
    api('/api/config').then(function (c) {
      if (c && c.profile) {
        if (c.profile.app) profChoice.app = c.profile.app;
        if (c.profile.ime) profChoice.ime = c.profile.ime;
      }
      sa.value = profChoice.app; si.value = profChoice.ime;
      renderProfilePreview();
    });
    sa.addEventListener('change', function () {
      profChoice.app = sa.value; renderProfilePreview();
    });
    si.addEventListener('change', function () {
      profChoice.ime = si.value; renderProfilePreview();
    });
    renderProfilePreview();
  });
}

function currentProfile() {
  if (!PROFILES) return null;
  var app = PROFILES.apps.filter(function (a) { return a.id === profChoice.app; })[0]
            || PROFILES.apps[0];
  var ime = PROFILES.imes.filter(function (m) { return m.id === profChoice.ime; })[0]
            || PROFILES.imes[0];
  return { app: app, ime: ime };
}

function imeVoiceLabel(spec) {
  if (!spec) return t('voice.keep');
  var parts = (spec.mods || []).concat(spec.key ? [spec.key] : []);
  if (spec.mode === 'toggle') return [t('voice.toggle'), parts.join('+')].filter(Boolean).join(' ');
  return t(spec.mode === 'tap' ? 'voice.tapPrefix' : 'voice.holdPrefix', parts.join('+'));
}

function renderProfilePreview() {
  var cur = currentProfile(), box = $('#profPreview'), note = $('#profNote');
  // cur.app 可能是 undefined（/api/profiles 返回空 apps 时 currentProfile() 会回落到
  // apps[0]）；不判就会在下面读 .keys 时抛 TypeError，把预览画一半就断在那儿。
  if (!cur || !cur.app || !cur.ime || !box) return;
  box.innerHTML = '';
  var appKeys = (cur.app.keys && typeof cur.app.keys === 'object') ? cur.app.keys : {};
  ALL_DEFS.forEach(function (d) {
    var wrap = el('div', 'pp');
    wrap.appendChild(el('b', null, t(d.name)));
    if (d.id === 'voice') {
      wrap.appendChild(el('span', null, imeVoiceLabel(cur.ime.spec)));
    } else {
      var m = appKeys[d.id];
      if (!m) wrap.classList.add('unmapped');
      wrap.appendChild(el('span', null, describe(m) || t('map.unmapped')));
    }
    box.appendChild(wrap);
  });
  note.textContent = t('keys.profileNote', cur.app.name, cur.app.note, cur.ime.name, cur.ime.note);
}

function applyProfile(doAction) {
  var cur = currentProfile();
  if (!cur) return;
  doAction({ action: 'apply-profile', app: cur.app.id, ime: cur.ime.id },
           $('#profResult'), t('act.applyProfile'))
    .then(function (r) {
      if (r && r.ok) {
        toast(r.msg || t('toast.applied'));
        return loadConfig();
      }
      if (r && !r.ok) toast(r.msg || t('toast.applyFail'), true);
    });
}

function renderMappingLanguage() {
  resetSignal();
  renderPadNames();
  renderPadLabels();
  renderMappingPanel();
  renderVoiceTip();
  if (PROFILES) renderProfilePreview();
}

function bindMappingUI(doAction, loadState) {
  $('#btnApplyProfile').addEventListener('click', function () { applyProfile(doAction); });

  // 映射面板
  $('#mapType').addEventListener('change', syncMappingFields);
  bindCapture($('#mapCapture'), $('#mapValue'), $('#mapCaptureHint'), function () {
    var type = $('#mapType').value;
    return selectedKey !== 'voice' && (type === 'combo' || type === 'holdcombo');
  }, $('#mapMouse'));
  $('#btnSaveMap').addEventListener('click', function () {
    if (!selectedKey) return;
    var m = currentPanelMapping();
    if (m.type !== 'text' && m.type !== 'mouse' && m.type !== 'voice_toggle' && !m.value) {
      toast(t('toast.pickKey'), true);
      return;
    }
    if (m.type === 'text' && !m.text) {
      toast(t('toast.textEmptyWarn'), false);
    }
    if (!config) return;
    if (selectedKey === 'voice') {
      config.voice.key = m.value;
      config.voice.mods = m.mods;
      delete config.keys.voice;
    } else {
      config.keys[selectedKey] = m;
    }
    saveConfig();
    renderConfigAll();
  });
  $('#btnClearMap').addEventListener('click', function () {
    if (!selectedKey || !config) return;
    if (Object.prototype.hasOwnProperty.call(config.keys, selectedKey)) {
      delete config.keys[selectedKey];
      saveConfig();
    } else {
      toast(t('toast.noSuchMap'));
    }
    renderConfigAll();
  });

  // 工具栏
  $('#btnRecommended').addEventListener('click', function () {
    if (!config) return;
    if (!window.confirm(t('confirm.recommended'))) return;
    var keys = {};
    Object.keys(RECOMMENDED_KEYS).forEach(function (k) {
      var m = RECOMMENDED_KEYS[k];
      keys[k] = { type: m.type, value: m.value, mods: m.mods.slice(), text: m.text || '' };
    });
    config.keys = keys;
    config.voice = {
      mode: RECOMMENDED_VOICE.mode,
      key: RECOMMENDED_VOICE.key,
      mods: RECOMMENDED_VOICE.mods.slice()
    };
    saveConfig();
    renderConfigAll();
  });
  $('#btnClearAll').addEventListener('click', function () {
    if (!config) return;
    if (!window.confirm(t('confirm.clearAll'))) return;
    config.keys = {};
    saveConfig();
    renderConfigAll();
  });
  $('#btnExport').addEventListener('click', exportConfig);
  $('#btnImport').addEventListener('click', function () { $('#importFile').click(); });
  $('#importFile').addEventListener('change', function (e) {
    var f = e.target.files && e.target.files[0];
    if (f) importConfig(f);
    e.target.value = '';
  });
  $('#locateToggle').addEventListener('change', function (e) {
    locateMode = !!e.target.checked;
    toast(t(locateMode ? 'toast.locateOn' : 'toast.locateOff'));
  });

  // 语音页
  bindCapture($('#voiceCapture'), $('#voiceKey'), $('#voiceCaptureHint'), function () { return false; });
  function loadDoubaoShortcut() {
    var provider = config && doubaoProvider(config.voice.provider);
    if (!provider || $('#voiceMode').value !== 'toggle') return;
    $('#btnSaveVoice').disabled = true;
    return api('/api/doubao-shortcut').then(function (r) {
      if (!r.ok) throw new Error(r.msg);
      if (config.voice.provider === provider && $('#voiceMode').value === 'toggle') {
        $('#voiceKey').value = r.voice.key;
        buildMods($('#voiceMods'), r.voice.mods);
      }
    }).catch(function (e) { toast(e.message, true); })
      .finally(function () { $('#btnSaveVoice').disabled = false; });
  }
  $('#voiceMode').addEventListener('change', function () {
    if (config && config.voice.provider === 'doubao' && $('#voiceMode').value === 'hold') {
      $('#voiceKey').value = 'RALT';
      buildMods($('#voiceMods'), []);
    }
    renderVoiceTip();
    return loadDoubaoShortcut();
  });
  $('#voicePreset').addEventListener('change', function (e) {
    var p = VOICE_PRESETS[e.target.value];
    if (config) config.voice.provider = p ? p.provider : undefined;
    if (p) {
      $('#voiceMode').value = p.mode;
      $('#voiceKey').value = p.key;
      buildMods($('#voiceMods'), p.mods);
    }
    renderVoiceTip();
    return loadDoubaoShortcut();
  });
  $('#btnSaveVoice').addEventListener('click', function () {
    if (!config) return;
    config.voice = {
      mode: $('#voiceMode').value,
      key: ($('#voiceKey').value || '').trim().toUpperCase(),
      mods: readMods($('#voiceMods')),
      provider: config.voice.provider
    };
    delete config.keys.voice;
    saveConfig().then(function () { renderConfigAll(); });
  });

  // 设置页
  $('#gain').addEventListener('input', function (e) {
    $('#gainVal').textContent = Number(e.target.value).toFixed(1) + '×';
  });
  $('#btnSaveSettings').addEventListener('click', function () {
    if (!config) return;
    config.remote_addr = ($('#remoteAddr').value || '').trim();
    config.audio = {
      gain: Number($('#gain').value),
      agc: $('#agc').checked,
      relay: $('#relay').checked
    };
    saveConfig().then(function () { renderConfigAll(); loadState(); });
  });
}

export {
  PROFILES, applyConfig, bindMappingUI, buildPad, configLoaded, loadConfig,
  loadProfiles, onKeyEvent, renderMappingLanguage, setRemoteAddr
};
