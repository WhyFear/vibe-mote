import os
from pathlib import Path
import tempfile


def autostart_command(directory):
    exe = os.path.join(directory, "VibeMote.exe")
    if os.path.isfile(exe):
        return exe, "--silent --boot"

    vbs = os.path.join(directory, "启动遥控器.vbs")
    if os.path.isfile(vbs):
        return "wscript.exe", f'"{vbs}" --silent --boot'

    raise FileNotFoundError(f"VibeMote.exe / 启动遥控器.vbs ({directory})")


def session_exit_marker():
    import ctypes as c
    from ctypes import wintypes as w

    wts = c.WinDLL("wtsapi32", use_last_error=True)
    query = wts.WTSQuerySessionInformationW
    query.argtypes = (w.HANDLE, w.DWORD, c.c_int, c.POINTER(c.c_void_p), c.POINTER(w.DWORD))
    query.restype = w.BOOL
    release = wts.WTSFreeMemory
    release.argtypes = (c.c_void_p,)
    release.restype = None
    buffer, size = c.c_void_p(), w.DWORD()
    # WTS_CURRENT_SERVER_HANDLE, WTS_CURRENT_SESSION, WTSSessionInfo.
    if not query(None, 0xFFFFFFFF, 24, c.byref(buffer), c.byref(size)):
        raise c.WinError(c.get_last_error())
    try:
        # WTSINFOW ends with the LogonTime and CurrentTime LARGE_INTEGER fields.
        times = c.c_int64 * 2
        if not buffer.value or size.value < c.sizeof(times):
            raise OSError("Windows did not report the current logon time")
        logon_time = times.from_address(buffer.value + size.value - c.sizeof(times))[0]
        if logon_time <= 0:
            raise OSError("Windows did not report the current logon time")
    finally:
        release(buffer)

    local_appdata = os.environ.get("LOCALAPPDATA")
    directory = Path(local_appdata) / "Temp" if local_appdata else Path(tempfile.gettempdir())
    # Use the same temporary file for scheduled and manual launches in any install folder.
    return directory / "VibeMote-exit-session.txt", str(logon_time).encode("ascii")


def remember_session_exit(marker, stamp):
    tmp = tempfile.NamedTemporaryFile(dir=marker.parent, prefix="VibeMote-exit-", delete=False)
    staged = Path(tmp.name)
    try:
        with tmp:
            tmp.write(stamp)
        os.replace(staged, marker)
    finally:
        staged.unlink(missing_ok=True)
