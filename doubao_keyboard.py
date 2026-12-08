"""System .NET keyboard helper for the optional Doubao hands-free preset."""

import os
from pathlib import Path
from queue import Empty, Queue
import subprocess
import threading
import time

from doubao import find_service
import i18n
import keys


HELPER = Path(__file__).resolve().parent / "runtime" / "doubao-keyboard" / "VoiceKeyboard.dll"
KEY_REPORTS = {"keys:ralt": (keys.VK["RALT"],),
               "keys:ralt-space": (keys.VK["SPACE"], keys.VK["RALT"]), "keys:neutral": ()}


def _doubao_service(path):
    path = Path(path)
    if not any(parent.name.casefold() == "doubaoime" for parent in path.parents):
        raise RuntimeError(i18n.L("请先启动豆包输入法", "Start Doubao IME first"))
    return path


class DoubaoKeyboard:
    def __init__(self, *, space):
        self.shortcut = "ralt-space" if space else "ralt"
        self.session = None
        self.pid = 0
        self.error = ""
        self._retry_at = 0
        self._ready = False
        self._held = ()
        self._reader = None

    @property
    def ready(self):
        return self._ready and self.session is not None and self.session.poll() is None

    def _response(self, expected, timeout):
        try:
            response = self._responses.get(timeout=timeout)
        except Empty:
            raise RuntimeError(i18n.L("豆包键盘助手超时", "Doubao keyboard helper timed out")) from None
        if response == "driver-missing":
            raise RuntimeError(i18n.L("USB/IP 虚拟键盘驱动未就绪", "The USB/IP virtual keyboard driver is unavailable"))
        if response != expected:
            raise RuntimeError(response or i18n.L("豆包键盘助手已退出", "Doubao keyboard helper exited"))

    def _collect_output(self, stream, responses):
        try:
            with stream:
                for line in stream:
                    value = line.strip()
                    if value in KEY_REPORTS:
                        self._held = KEY_REPORTS[value]
                    else:
                        responses.put(value)
        finally:
            responses.put(None)

    def prepare(self):
        if self.ready:
            return True
        if time.monotonic() < self._retry_at:
            return False
        self.close()
        try:
            if not HELPER.is_file():
                raise RuntimeError(i18n.L("新版豆包键盘助手文件缺失", "The new Doubao keyboard helper is missing"))
            dotnet = Path(os.environ.get("ProgramW6432") or os.environ.get("ProgramFiles", "C:/Program Files"))
            dotnet = dotnet / "dotnet" / "dotnet.exe"
            if not dotnet.is_file():
                raise RuntimeError(i18n.L("新版豆包需要系统 .NET 10 x64", "New Doubao requires system .NET 10 x64"))
            self.refresh_ime()
            env = {name: value for name, value in os.environ.items() if not name.upper().startswith(
                ("DOTNET_", "CORECLR_", "COMPLUS_", "COR_", "HIDMAESTRO_"))}
            self.session = subprocess.Popen(
                [str(dotnet), str(HELPER), self.shortcut], cwd=HELPER.parent, env=env,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace", creationflags=subprocess.CREATE_NO_WINDOW,
            )
            self._responses = Queue()
            reader = threading.Thread(target=self._collect_output, args=(self.session.stdout, self._responses),
                                      daemon=True)
            reader.start()
            self._reader = reader
            self._response("ready", 12)
            self._ready = True
            self.error = ""
            return True
        except Exception as exc:
            self.error = str(exc)
            self.close()
            self._retry_at = time.monotonic() + 5
            return False

    def refresh_ime(self):
        self.pid, _ = find_service(_doubao_service)

    def pulse(self, action):
        if not self.ready or action not in ("start", "finish"):
            raise RuntimeError(i18n.L("豆包键盘助手未就绪", "Doubao keyboard helper is not ready"))
        try:
            pid, _ = find_service(_doubao_service)
            if pid != self.pid:
                raise RuntimeError(i18n.L("豆包进程已变化，快捷键未发送", "Doubao restarted; shortcut not sent"))
            self.session.stdin.write(action + "\n")
            self.session.stdin.flush()
            self._response("ok", 2)
        except Exception:
            self.close()
            raise

    def close(self):
        self._ready = False
        process, self.session = self.session, None
        if process:
            try:
                process.stdin.close()
            except BrokenPipeError:
                pass
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=2)
        if self._reader:
            self._reader.join(timeout=0.5)
            if self._reader.is_alive():
                raise RuntimeError("Doubao keyboard helper output did not close")
            self._reader = None
        if self._held:
            for vk in self._held:
                if keys.key_is_down(vk):
                    keys.key_up(vk)
            time.sleep(0.05)
            self._held = tuple(vk for vk in self._held if keys.key_is_down(vk))
            if self._held:
                raise RuntimeError(i18n.L("豆包快捷键释放未确认", "Doubao keyboard key-up was not confirmed"))
