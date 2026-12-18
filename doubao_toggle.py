"""Capture ownership for the Doubao hands-free start and submit paths."""

import asyncio
import ctypes
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import threading

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from doubao import find_service, verify_service
import i18n
from voice_capture import read_active_captures


# Exact 1.0.0.23 build facts published by Remote Mic v1.0.106, doubao_rpc.py.
STOP_DLL_HASHES = {
    "rpc.dll": "de0ab466cd4b667bf6a6ec7710c4f0750c41fb806c7809d52538f1d4d5b07749",
    "tsf-oime-core.dll": "8fa4b16de76d88d179d8e1133eaa18652a665c51abe086060ce0b88dff0ea67b",
}
STOP_TIMEOUT = 2.0


def read_toggle_shortcut(path=None):
    """Read the supported native shortcut; never change Doubao's settings."""
    if path is None:
        appdata = os.environ.get("APPDATA")
        if not appdata:
            raise RuntimeError("Doubao settings directory is unavailable")
        path = Path(appdata) / "DoubaoIME" / "conf" / "config.json"
    voice = json.loads(Path(path).read_text(encoding="utf-8-sig")).get("voice") or {}
    shortcut = voice.get("voiceShortcut") or {}
    if voice.get("enableVoiceShortcut") is False:
        raise RuntimeError(i18n.L("请在豆包启用免按语音快捷键", "Enable Doubao's hands-free shortcut"))
    # Doubao 1.0.0.23 uses 0x800 for right Alt and 0x1 for its modifier family.
    flags, code = shortcut.get("modifierFlags"), shortcut.get("keyCode")
    if type(flags) is not int or type(code) is not int or flags != 0x801 or code not in (0, 0x20):
        raise RuntimeError(i18n.L("当前仅支持豆包免按快捷键为右 Alt 或右 Alt+空格",
                                 "Doubao hands-free shortcut must be Right Alt or Right Alt+Space"))
    return {"mode": "toggle", "key": "SPACE" if code else "RALT",
            "mods": ["RALT"] if code else [], "provider": "doubao"}


def verify_stop_files(service):
    service = verify_service(service)
    for name, digest in STOP_DLL_HASHES.items():
        if hashlib.sha256(service.with_name(name).read_bytes()).hexdigest() != digest:
            raise RuntimeError(i18n.L("豆包停止接口版本未适配", "Unsupported Doubao stop interface build"))
    return service.with_name("rpc.dll")


def capture_identity(identity):
    if (not isinstance(identity, list) or len(identity) != 3
            or any(not isinstance(part, str) or not 0 < len(part) <= 4096 for part in identity[:2])
            or type(identity[2]) is not int or not 0 < identity[2] <= 0xFFFFFFFF):
        raise ValueError("Invalid capture identity")
    return tuple(identity)


def finish_in_child(service, identity):
    """Recheck the exact capture immediately before the one native stop call."""
    identity = capture_identity(identity)
    service = verify_service(service)
    pid, running = find_service()
    if pid != identity[2] or running != service:
        raise RuntimeError("Doubao process changed")
    library = ctypes.WinDLL(str(verify_stop_files(service)))
    stop = library.RpcPipe_SimpleMessageEx
    stop.argtypes = [ctypes.c_char_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_char_p]
    stop.restype = ctypes.c_int32
    if read_active_captures(pid) != {tuple(identity)}:
        return "ended"
    # shortcut: this global RPC cannot atomically test an identity; recheck immediately before calling.
    result = stop(br"\\.\pipe\ObricIme\oime-server", 0x3E9, 1, 0, None)
    if result != 0:
        raise RuntimeError(f"Doubao stop returned {result}")
    return "sent"


def _helper_command(action):
    executable = Path(sys.executable)
    if executable.name.casefold() == "pythonw.exe":
        executable = executable.with_name("python.exe")
    return [str(executable), str(Path(__file__).resolve()), action]


def _run_helper(action, request):
    # subprocess.run kills and reaps the native caller on timeout; an accepted RPC's result stays unknown.
    result = subprocess.run(
        _helper_command(action),
        input=json.dumps(request).encode("utf-8"), capture_output=True, timeout=STOP_TIMEOUT,
        creationflags=0x08000000 if sys.platform == "win32" else 0,
    )
    return _helper_response(result.stdout, result.returncode)


def _helper_response(stdout, returncode):
    if len(stdout) > 262144:
        raise RuntimeError("Invalid Doubao stop helper response")
    response = json.loads(stdout)
    if not isinstance(response, dict):
        raise RuntimeError("Invalid Doubao stop helper response")
    if returncode or "error" in response:
        raise RuntimeError(response.get("error") or "Doubao stop helper failed")
    return response


def finish_capture(service, identity):
    response = _run_helper("--finish", {"service": str(service), "identity": identity})
    if response.get("state") not in ("sent", "ended"):
        raise RuntimeError("Invalid Doubao stop helper state")
    return response["state"]


def capture_snapshot(pid):
    return _captures(pid, _run_helper("--capture", {"pid": pid}))


def _captures(pid, response):
    rows = response.get("captures")
    if not isinstance(rows, list) or len(rows) > 16:
        raise RuntimeError("Doubao capture snapshot is incomplete")
    identities = {capture_identity(row) for row in rows}
    if any(identity[2] != pid for identity in identities):
        raise RuntimeError("Unexpected process in capture snapshot")
    return identities


class _KeyboardStartCheck:
    """Warm up the read-only helper during MIC_OPEN. Only the first frame releases stdin."""

    def __init__(self, bridge):
        self.session = bridge.session
        self._gate = threading.Event()
        self._cancelled = False
        self._result = asyncio.get_running_loop().run_in_executor(None, self._run, bridge.find_ime_pid)

    def _run(self, find_pid):
        with subprocess.Popen(_helper_command("--capture"), stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              creationflags=0x08000000 if sys.platform == "win32" else 0) as child:
            try:
                pid = find_pid()
                if not self._gate.wait(STOP_TIMEOUT) or self._cancelled:
                    raise RuntimeError("Doubao startup check expired")
                stdout, _ = child.communicate(json.dumps({"pid": pid}).encode(), timeout=STOP_TIMEOUT)
                return pid, _captures(pid, _helper_response(stdout, child.returncode))
            finally:
                if child.poll() is None:
                    child.kill()
                    child.communicate()

    async def read(self):
        self._gate.set()
        return await self._result

    def cancel(self):
        self._cancelled = True
        self._gate.set()
        if not self._result.cancel() and not self._result.cancelled():
            self._result.exception()  # A failed lookup can finish before audio is cancelled.


class DoubaoToggle:
    START_TIMEOUT = 3.0
    EMPTY_RECHECK_TIMEOUT = 0.5

    def __init__(self, bridge, *, keyboard=False):
        self.bridge = bridge
        self.keyboard = keyboard
        self.generation = None
        self.identity = None
        self.manual_finish = False
        self.error = ""
        self._next_poll = 0
        self._finish_task = None

    @property
    def ready(self):
        return (self.bridge.ready and self.generation is self.bridge.session
                and not self.manual_finish
                and (self._finish_task is None or self._finish_task.done()))

    def prepare(self):
        try:
            if not self.bridge.ready:
                return False
            if self.generation is not self.bridge.session:
                if not self.keyboard:
                    verify_stop_files(self.bridge.path)
                self.generation = self.bridge.session
            if self.manual_finish:
                if capture_snapshot(self.bridge.pid):
                    return False
                self.manual_finish = False
            self.error = ""
            return True
        except Exception as exc:
            self.error = str(exc)
            return False

    async def _read(self):
        return await asyncio.to_thread(capture_snapshot, self.bridge.pid)

    def prepare_start(self):
        if self.keyboard and self.ready and self.identity is None:
            return _KeyboardStartCheck(self.bridge)

    async def begin(self, send_shortcut, can_start, trace=None, check=None):
        if self.identity is not None or not self.ready:
            if check:
                check.cancel()
            self.error = i18n.L("请先结束上一段豆包听写", "Finish the previous Doubao dictation first")
            return False
        sent = False
        self.identity = None
        self._finish_task = None
        try:
            if check:
                if not can_start() or check.session is not self.bridge.session:
                    check.cancel()
                    return False
                pid, active = await check.read()
                if not can_start() or not self.ready or check.session is not self.bridge.session:
                    return False
                self.bridge.pid = pid
            else:
                if self.keyboard:
                    self.bridge.pid = await asyncio.to_thread(self.bridge.find_ime_pid)
                active = await self._read()
            if not self.ready or active:
                raise RuntimeError(i18n.L("豆包已有录音或适配未就绪，请先结束当前听写",
                                         "Doubao is recording or not ready; finish current dictation first"))
            if not can_start() or not self.ready:
                return False
            key_events = None if self.keyboard else self.bridge.key_events
            sent = True
            if self.keyboard:
                await asyncio.to_thread(self.bridge.pulse, "start")
                delivered = True
            else:
                delivered = send_shortcut()
            if delivered and trace:
                trace("已发送豆包启动快捷键")
            loop = asyncio.get_running_loop()
            deadline = loop.time() + self.START_TIMEOUT
            while loop.time() < deadline:
                if not self.bridge.ready or self.generation is not self.bridge.session:
                    raise RuntimeError("Doubao adapter disconnected during startup")
                active = await self._read()
                if len(active) == 1 and (self.keyboard or self.bridge.key_events > key_events):
                    self.identity = next(iter(active))
                    if trace:
                        trace("已确认豆包录音")
                    self._next_poll = 0
                    self.error = ""
                    return delivered and can_start()
                if len(active) > 1:
                    raise RuntimeError("Doubao capture ownership is ambiguous")
                await asyncio.sleep(0.05)
            raise RuntimeError(i18n.L("未确认豆包开始录音，请核对其免按快捷键",
                                     "Doubao capture not confirmed; check its hands-free shortcut"))
        except asyncio.CancelledError:
            self.manual_finish = sent
            self.error = i18n.L("豆包启动被取消，请检查并手动结束录音",
                                 "Doubao startup cancelled; check and finish recording manually")
            raise
        except Exception as exc:
            self.manual_finish = sent
            self.error = str(exc)
            if sent:
                self.error += i18n.L("；请在豆包检查并手动结束录音", "; check Doubao and finish recording manually")
            return False

    async def observe(self):
        identity = self.identity
        if identity is None:
            return False

        def still_ours():
            if self.identity != identity:
                return False
            if (self.bridge.ready and self.generation is self.bridge.session
                    and self.bridge.pid == identity[2]):
                return True
            self.identity = None
            self.error = i18n.L("豆包连接已变化，放弃本段停止请求", "Doubao connection changed; stop request abandoned")
            return False

        if not still_ours():
            return False
        now = asyncio.get_running_loop().time()
        if now < self._next_poll:
            return True
        self._next_poll = now + 0.5
        try:
            active = await self._read()
            if not still_ours():
                return False
            if not active:
                # 仅复核空快照一次。辅助进程本身另有硬超时，复核不会发送快捷键。
                active = await asyncio.wait_for(self._read(), self.EMPTY_RECHECK_TIMEOUT)
                if not still_ours():
                    return False
            if active == {identity}:
                return True
            self.identity = None
            if not active:
                self.error = i18n.L("豆包本段录音已结束（两次均未检测到录音）",
                                    "Doubao capture ended (no recording on two checks)")
            elif len(active) == 1:
                self.error = i18n.L("豆包本段录音已被替换", "Doubao capture was replaced")
            else:
                self.error = i18n.L("豆包存在多个录音会话，已停止传送", "Multiple Doubao captures detected, streaming stopped")
        except Exception as exc:
            if not still_ours():
                return False
            self.identity = None
            self.manual_finish = True
            if isinstance(exc, asyncio.TimeoutError):
                self.error = i18n.L("豆包录音复核超时，请检查是否仍在听写",
                                    "Doubao capture recheck timed out. Check whether dictation is still active.")
                return False
            self.error = i18n.L(f"无法确认录音归属，请在豆包手动结束：{exc}",
                                 f"Capture ownership unknown; finish in Doubao manually: {exc}")
        return False

    async def finish(self):
        if self._finish_task is None:
            self._finish_task = asyncio.create_task(self._finish())
        try:
            return await asyncio.shield(self._finish_task)
        except asyncio.CancelledError:
            return await self._finish_task

    async def _finish(self):
        identity, self.identity = self.identity, None
        if identity is None:
            return not self.manual_finish
        if not self.bridge.ready or self.generation is not self.bridge.session:
            self.error = i18n.L("豆包连接已变化，未发送停止请求", "Doubao connection changed; stop not sent")
            return False
        try:
            if await self._read() != {identity}:
                return True
            if self.keyboard:
                await asyncio.to_thread(self.bridge.pulse, "finish")
                loop = asyncio.get_running_loop()
                deadline = loop.time() + STOP_TIMEOUT
                while identity in await self._read():
                    if loop.time() >= deadline:
                        raise RuntimeError(i18n.L("豆包仍在录音", "Doubao is still recording"))
                    await asyncio.sleep(0.05)
            else:
                await asyncio.to_thread(finish_capture, self.bridge.path, identity)
            self.error = ""
            return True
        except Exception as exc:
            self.manual_finish = True
            self.error = i18n.L(f"豆包停止未确认，请手动结束录音（不会重试）：{exc}",
                                 f"Doubao stop unconfirmed; finish manually (no retry): {exc}")
            return False

    def close(self):
        if self._finish_task is not None and not self._finish_task.done():
            self.error = "Doubao stop helper is still shutting down"
            return False
        if self.identity is not None:
            self.error = "Doubao capture still owned; finish it before detaching"
            return False
        if self.manual_finish and not self.keyboard:
            try:
                if capture_snapshot(self.bridge.pid):
                    return False
                self.manual_finish = False
            except Exception:
                return False
        return True


def _main():
    try:
        if sys.argv[1:] not in (["--finish"], ["--capture"]):
            return 2
        raw = sys.stdin.buffer.read(16385)
        if len(raw) > 16384:
            raise ValueError("Stop request too large")
        request = json.loads(raw)
        if sys.argv[1] == "--capture":
            if not isinstance(request, dict) or set(request) != {"pid"}:
                raise ValueError("Invalid capture request")
            print(json.dumps({"captures": sorted(read_active_captures(request["pid"]))}))
            return 0
        if set(request) != {"service", "identity"} or not isinstance(request["service"], str):
            raise ValueError("Invalid stop request")
        state = finish_in_child(request["service"], request["identity"])
        print(json.dumps({"state": state}))
        return 0
    except Exception as exc:
        print(json.dumps({"error": str(exc)[:1500]}))
        return 1


if __name__ == "__main__":
    raise SystemExit(_main())
