"""Optional, build-checked Doubao shortcut adapter. Importing has no side effects."""

import csv
import ctypes
from ctypes import wintypes
import hashlib
from pathlib import Path
import secrets
import subprocess
import threading
import time

import i18n


# Build facts from ZSTDJan/windows-remote-mic-app v1.0.106, doubao_rpc.py.
# shortcut: only 1.0.0.23, verify new binaries and callback bytes before adding a build.
SERVICE_SHA256 = "fee3566aeb39913707b0afe6afd1c4e0ab84d5c676bf3abe1f9ea265d878cec3"
HOOK_SOURCE = """
const image = Process.getModuleByName('ImeService.exe');
rpc.exports = {
  path() { return image.path; },
  install(ticket, handsfree = false) {
    if (Process.arch !== 'x64' || Process.platform !== 'windows')
      throw new Error('Doubao requires Windows x64');
    const entry = image.base.add(0x7DDD90);
    const signature = [0x4C, 0x8B, 0xDC, 0x53, 0x56, 0x57, 0x41, 0x54, 0x41, 0x55,
                       0x41, 0x56, 0x41, 0x57, 0x48, 0x81, 0xEC, 0xB0, 0x0A, 0, 0];
    const actual = new Uint8Array(entry.readByteArray(signature.length));
    if (!signature.every((value, index) => actual[index] === value))
      throw new Error('Doubao callback signature changed');
    const marker = uint64(ticket);
    const frames = new Map();
    if (handsfree) {
      const site = image.base.add(0x7DF19D);
      const expected = [0xFF, 0x15, 0x7D, 0x72, 0xDE, 0, 0x48, 0x8B, 0xD8, 0x48,
                        0x8D, 0x8C, 0x24, 0x20, 0x07, 0, 0, 0xE8, 0x1D, 0x88, 0xFF, 0xFF, 0x48, 0x8B, 0xC3];
      const bytes = new Uint8Array(site.readByteArray(expected.length));
      const next = Process.getModuleByName('user32.dll').getExportByName('CallNextHookEx');
      if (!expected.every((value, index) => bytes[index] === value) ||
          !site.add(6).add(site.add(2).readS32()).readPointer().equals(next))
        throw new Error('Doubao forwarding signature changed');
      const signature = ['pointer', 'int', 'uint64', 'pointer'];
      const original = new NativeFunction(next, 'int64', signature);
      Interceptor.replace(next, new NativeCallback(function(handle, code, message, event) {
        const stack = frames.get(Process.getCurrentThreadId());
        const frame = stack && stack[stack.length - 1];
        if (code >= 0 && frame && frame.consume && frame.event.equals(event) &&
            frame.message === message.toNumber() && this.returnAddress.equals(image.base.add(0x7DF1A3)))
          return 1;
        return original(handle, code, message, event);
      }, 'int64', signature));
    }
    Interceptor.attach(entry, {
      onEnter(args) {
        const frame = { consume: false };
        if (handsfree) {
          const thread = Process.getCurrentThreadId();
          if (!frames.has(thread)) frames.set(thread, []);
          frames.get(thread).push(frame);
          this.thread = thread;
        }
        if (args[0].toInt32() < 0) return;
        const message = args[1].toUInt32();
        if (![0x100, 0x101, 0x104, 0x105].includes(message)) return;
        const event = args[2];
        const vk = event.readU32();
        if ((vk !== 0xA5 && !(handsfree && vk === 0x20)) ||
            event.add(16).readU64().compare(marker) !== 0) return;
        const flags = event.add(8).readU32();
        if ((flags & 0x10) === 0) return;
        event.add(8).writeU32(flags & ~0x12);
        event.add(16).writeU64(0);
        frame.consume = handsfree && vk === 0x20;
        frame.owned = true;
        frame.vk = vk;
        frame.event = event;
        frame.message = message;
      },
      onLeave() {
        if (this.thread === undefined) return;
        const stack = frames.get(this.thread);
        const frame = stack.pop();
        if (!stack.length) frames.delete(this.thread);
        if (frame.owned) send({ type: 'key_processed', vk: frame.vk });
      }
    });
    Interceptor.flush();
    return true;
  }
};
"""


def verify_service(path):
    path = Path(path)
    if (path.name.casefold() != "imeservice.exe"
            or not any(parent.name.casefold() == "doubaoime" for parent in path.parents)
            or hashlib.sha256(path.read_bytes()).hexdigest() != SERVICE_SHA256):
        raise RuntimeError(i18n.L("豆包版本未适配（仅支持 1.0.0.23），未启用语音键适配",
                                 "Unsupported Doubao build (requires 1.0.0.23); adapter disabled"))
    return path


def find_service(verify=None):
    """Query paths before attaching; another vendor can also use ImeService.exe."""
    error = (i18n.L("请先启动豆包输入法", "Start Doubao IME first") if verify else
             i18n.L("请先启动豆包输入法 1.0.0.23", "Start Doubao IME 1.0.0.23 first"))
    verify = verify or verify_service
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
    kernel.QueryFullProcessImageNameW.restype = wintypes.BOOL
    output = subprocess.run(
        ["tasklist", "/FI", "IMAGENAME eq ImeService.exe", "/FO", "CSV", "/NH"],
        capture_output=True, check=True, timeout=2, creationflags=0x08000000,
    ).stdout.decode("utf-8", "replace")
    for row in csv.reader(output.splitlines()):
        if len(row) < 2 or row[0].casefold() != "imeservice.exe" or not row[1].isdigit():
            continue
        pid = int(row[1])
        handle = kernel.OpenProcess(0x1000, False, pid)
        if not handle:
            continue
        try:
            buffer = ctypes.create_unicode_buffer(32768)
            size = wintypes.DWORD(len(buffer))
            if not kernel.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
                continue
            try:
                return pid, verify(buffer.value)
            except (OSError, RuntimeError) as exc:
                error = str(exc)
        finally:
            kernel.CloseHandle(handle)
    raise RuntimeError(error)


class DoubaoBridge:
    def __init__(self, handsfree=False):
        self.handsfree = handsfree
        self.marker = (0x564D << 48) | secrets.randbits(48)
        self.session = None
        self.script = None
        self.error = ""
        self._state = {}
        self._retry_at = 0
        self.pid = 0
        self.path = None

    @property
    def key_events(self):
        return self._state.get("key_events", 0)

    @property
    def ready(self):
        return bool(self.session and not self.session.is_detached
                    and self._state.get("ready") and not self._state.get("error"))

    def prepare(self):
        """Called in a worker before a gesture, never from a BLE notification."""
        if self.ready:
            return True
        if time.monotonic() < self._retry_at:
            return False
        self._retry_at = time.monotonic() + 5
        try:
            self.close()
            import frida

            pid, expected = find_service()
            state = self._state = {}
            cancel = frida.Cancellable()
            timer = threading.Timer(2, cancel.cancel)
            timer.daemon = True
            timer.start()
            try:
                with cancel:
                    self.session = frida.attach(pid)
                    self.script = self.session.create_script(HOOK_SOURCE)

                    def on_message(message, _data):
                        if message.get("type") == "error":
                            state["error"] = str(message.get("description") or "Frida script failed")
                        elif message.get("type") == "send" and (message.get("payload") or {}).get("type") == "key_processed":
                            state["key_events"] = state.get("key_events", 0) + 1

                    self.script.on("message", on_message)
                    self.script.load()
                    loaded = verify_service(self.script.exports_sync.path())
                    if loaded != expected:
                        raise RuntimeError("Doubao process path changed during attach")
                    args = (str(self.marker), True) if self.handsfree else (str(self.marker),)
                    state["ready"] = bool(self.script.exports_sync.install(*args))
                    if not self.ready:
                        raise RuntimeError(state.get("error") or "Doubao hook did not become ready")
            finally:
                timer.cancel()
            self.error = ""
            self.pid, self.path = pid, expected
            return True
        except Exception as exc:
            self.error = i18n.L(f"豆包适配未就绪：{exc}", f"Doubao adapter not ready: {exc}")
            try:
                self.close()
            except Exception as cleanup_error:
                self.error += f"; cleanup: {cleanup_error}"
            return False

    def close(self):
        self._state["ready"] = False
        if self.session and not self.session.is_detached:
            import frida

            cancel = frida.Cancellable()
            timer = threading.Timer(2, cancel.cancel)
            timer.daemon = True
            timer.start()
            try:
                with cancel:
                    self.session.detach()
            finally:
                timer.cancel()
        self.session = self.script = None
        self.pid, self.path = 0, None
