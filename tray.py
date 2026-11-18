"""Windows notification-area icon owned by the management server process."""

import ctypes as c
from ctypes import wintypes as w
import threading
import time

import i18n

WM_NULL = 0x0000
WM_CLOSE = 0x0010
WM_CONTEXTMENU = 0x007B
WM_TRAY = 0x8001  # WM_APP + 1
WM_LBUTTONUP = 0x0202
WM_RBUTTONUP = 0x0205
NIN_SELECT, NIN_KEYSELECT = 0x0400, 0x0401
NIM_ADD, NIM_MODIFY, NIM_DELETE, NIM_SETFOCUS, NIM_SETVERSION = range(5)
NIF_MESSAGE, NIF_ICON, NIF_TIP, NIF_SHOWTIP = 1, 2, 4, 0x80
SM_CXSMICON, SM_CYSMICON = 49, 50
TPM_RIGHTBUTTON, TPM_NONOTIFY, TPM_RETURNCMD = 0x0002, 0x0080, 0x0100
MENU_OPEN, MENU_EXIT = 1, 2
LRESULT = c.c_ssize_t
WNDPROC = c.WINFUNCTYPE(LRESULT, w.HWND, w.UINT, w.WPARAM, w.LPARAM)


class WNDCLASS(c.Structure):
    _fields_ = [("style", w.UINT), ("proc", WNDPROC),
                ("cls_extra", c.c_int), ("wnd_extra", c.c_int),
                ("instance", w.HINSTANCE), ("icon", w.HICON), ("cursor", w.HANDLE),
                ("background", w.HBRUSH), ("menu_name", w.LPCWSTR), ("class_name", w.LPCWSTR)]


class NOTIFYICONDATA(c.Structure):
    _fields_ = [("size", w.DWORD), ("hwnd", w.HWND), ("id", w.UINT),
                ("flags", w.UINT), ("callback", w.UINT), ("icon", w.HICON),
                ("tip", c.c_wchar * 128), ("state", w.DWORD), ("state_mask", w.DWORD),
                ("info", c.c_wchar * 256), ("version", w.UINT), ("info_title", c.c_wchar * 64),
                ("info_flags", w.DWORD), ("guid", c.c_ubyte * 16), ("balloon_icon", w.HICON)]


class NOTIFYICONIDENTIFIER(c.Structure):
    _fields_ = [("size", w.DWORD), ("hwnd", w.HWND), ("id", w.UINT), ("guid", c.c_ubyte * 16)]


def _winapi(dll, name, result, *arguments):
    fn = getattr(dll, name)
    fn.restype = result
    fn.argtypes = arguments
    return fn


user = c.WinDLL("user32", use_last_error=True)
shell = c.WinDLL("shell32", use_last_error=True)
kernel = c.WinDLL("kernel32", use_last_error=True)
module_handle = _winapi(kernel, "GetModuleHandleW", w.HMODULE, w.LPCWSTR)
register_class = _winapi(user, "RegisterClassW", w.ATOM, c.POINTER(WNDCLASS))
unregister_class = _winapi(user, "UnregisterClassW", w.BOOL, w.LPCWSTR, w.HINSTANCE)
create_window = _winapi(user, "CreateWindowExW", w.HWND, w.DWORD, w.LPCWSTR, w.LPCWSTR,
                        w.DWORD, c.c_int, c.c_int, c.c_int, c.c_int, w.HWND, w.HMENU,
                        w.HINSTANCE, w.LPVOID)
default_proc = _winapi(user, "DefWindowProcW", LRESULT, w.HWND, w.UINT, w.WPARAM, w.LPARAM)
post_message = _winapi(user, "PostMessageW", w.BOOL, w.HWND, w.UINT, w.WPARAM, w.LPARAM)
post_quit = _winapi(user, "PostQuitMessage", None, c.c_int)
get_message = _winapi(user, "GetMessageW", c.c_int, c.POINTER(w.MSG), w.HWND, w.UINT, w.UINT)
dispatch_message = _winapi(user, "DispatchMessageW", LRESULT, c.POINTER(w.MSG))
destroy_window = _winapi(user, "DestroyWindow", w.BOOL, w.HWND)
load_image = _winapi(user, "LoadImageW", w.HANDLE, w.HINSTANCE, w.LPCWSTR, w.UINT,
                     c.c_int, c.c_int, w.UINT)
metric = _winapi(user, "GetSystemMetrics", c.c_int, c.c_int)
find_window = _winapi(user, "FindWindowW", w.HWND, w.LPCWSTR, w.LPCWSTR)
destroy_icon = _winapi(user, "DestroyIcon", w.BOOL, w.HICON)
registered_message = _winapi(user, "RegisterWindowMessageW", w.UINT, w.LPCWSTR)
allow_message = _winapi(user, "ChangeWindowMessageFilterEx", w.BOOL, w.HWND, w.UINT,
                        w.DWORD, w.LPVOID)
notify_icon = _winapi(shell, "Shell_NotifyIconW", w.BOOL, w.DWORD, c.POINTER(NOTIFYICONDATA))
icon_rect = _winapi(shell, "Shell_NotifyIconGetRect", w.LONG, c.POINTER(NOTIFYICONIDENTIFIER),
                   c.POINTER(w.RECT))
cursor_pos = _winapi(user, "GetCursorPos", w.BOOL, c.POINTER(w.POINT))
create_menu = _winapi(user, "CreatePopupMenu", w.HMENU)
append_menu = _winapi(user, "AppendMenuW", w.BOOL, w.HMENU, w.UINT, c.c_size_t, w.LPCWSTR)
destroy_menu = _winapi(user, "DestroyMenu", w.BOOL, w.HMENU)
set_foreground = _winapi(user, "SetForegroundWindow", w.BOOL, w.HWND)
track_menu = _winapi(user, "TrackPopupMenu", w.UINT, w.HMENU, w.UINT, c.c_int, c.c_int,
                      c.c_int, w.HWND, c.POINTER(w.RECT))
end_menu = _winapi(user, "EndMenu", w.BOOL)

try:
    window_dpi = _winapi(user, "GetDpiForWindow", w.UINT, w.HWND)
    metric_for_dpi = _winapi(user, "GetSystemMetricsForDpi", c.c_int, c.c_int, w.UINT)
    set_thread_dpi = _winapi(user, "SetThreadDpiAwarenessContext", w.HANDLE, w.HANDLE)
except AttributeError:  # Windows 10 versions before 1607
    window_dpi = metric_for_dpi = set_thread_dpi = None


def _small_icon_size():
    if window_dpi is not None:
        taskbar = find_window("Shell_TrayWnd", None)
        if taskbar and (dpi := window_dpi(taskbar)):
            width = metric_for_dpi(SM_CXSMICON, dpi)
            height = metric_for_dpi(SM_CYSMICON, dpi)
            if width and height:
                return width, height
    return metric(SM_CXSMICON), metric(SM_CYSMICON)


def _show_menu(data):
    menu = create_menu()
    if not menu:
        raise c.WinError(c.get_last_error())
    try:
        if not (append_menu(menu, 0, MENU_OPEN, i18n.L("打开网页控制台", "Open web console")) and
                append_menu(menu, 0, MENU_EXIT, i18n.L("退出", "Exit"))):
            raise c.WinError(c.get_last_error())

        rect = w.RECT()
        identifier = NOTIFYICONIDENTIFIER(c.sizeof(NOTIFYICONIDENTIFIER), data.hwnd, data.id)
        if icon_rect(c.byref(identifier), c.byref(rect)) == 0:
            x, y = (rect.left + rect.right) // 2, rect.top
        else:
            point = w.POINT()
            if not cursor_pos(c.byref(point)):
                raise c.WinError(c.get_last_error())
            x, y = point.x, point.y

        set_foreground(data.hwnd)
        command = track_menu(menu, TPM_RIGHTBUTTON | TPM_NONOTIFY | TPM_RETURNCMD,
                             x, y, 0, data.hwnd, None)
        # Switch tasks after closing the menu so the next invocation can stay open.
        post_message(data.hwnd, WM_NULL, 0, 0)
        if command == 0:
            notify_icon(NIM_SETFOCUS, c.byref(data))
        return command
    finally:
        destroy_menu(menu)


class TrayIcon:
    def __init__(self, icon_path, open_page, log, elevated, *, on_exit):
        self._hwnd = None
        self._closing = threading.Event()
        self._log = log
        self._thread = threading.Thread(target=self._run, name="VibeMoteTray", daemon=True,
                                        args=(icon_path, open_page, elevated, on_exit))
        self._thread.start()

    def close(self):
        self._closing.set()
        hwnd = self._hwnd
        if hwnd:
            post_message(hwnd, WM_CLOSE, 0, 0)
        self._thread.join(timeout=1)

    def _run(self, icon_path, open_page, elevated, on_exit):
        if set_thread_dpi is not None:
            set_thread_dpi(c.c_void_p(-3))  # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE
        instance = module_handle(None)
        class_name = "VibeMote.Tray"
        taskbar_created = registered_message("TaskbarCreated")
        data = NOTIFYICONDATA(size=c.sizeof(NOTIFYICONDATA), id=1,
                              flags=NIF_MESSAGE | NIF_ICON | NIF_TIP | NIF_SHOWTIP,
                              callback=WM_TRAY, tip="VibeMote", version=4)
        last_open = 0.0
        version_4 = False
        menu_open = False

        def add_icon():
            nonlocal version_4
            width, height = _small_icon_size()
            image = load_image(None, icon_path, 1, width, height, 0x10)
            if not image:
                self._log(f"VibeMote: could not load tray icon: {c.WinError(c.get_last_error())}")
                return
            previous = data.icon
            data.icon = image
            if notify_icon(NIM_ADD, c.byref(data)):
                version_4 = bool(notify_icon(NIM_SETVERSION, c.byref(data)))
            elif not notify_icon(NIM_MODIFY, c.byref(data)):
                data.icon = previous
                destroy_icon(image)
                self._log("VibeMote: could not add the tray icon (Shell_NotifyIconW)")
                return
            if previous:
                destroy_icon(previous)

        @WNDPROC
        def window_proc(hwnd, message, wparam, lparam):
            nonlocal last_open, menu_open
            if message == WM_CLOSE:
                if menu_open:
                    end_menu()
                post_quit(0)
                return 0
            if message == taskbar_created and data.hwnd and not self._closing.is_set():
                add_icon()
                return 0
            if message == WM_TRAY and not self._closing.is_set() and not menu_open:
                event = lparam & 0xFFFF
                # Explorer can report mouse-up and activation for the same click.
                if event in (WM_LBUTTONUP, NIN_SELECT, NIN_KEYSELECT):
                    now = time.monotonic()
                    if now - last_open >= 0.25:
                        last_open = now
                        threading.Thread(target=open_page, daemon=True).start()
                elif event == (WM_CONTEXTMENU if version_4 else WM_RBUTTONUP):
                    menu_open = True
                    try:
                        command = _show_menu(data)
                    except OSError as exc:
                        self._log(f"VibeMote: tray menu failed: {exc}")
                        return 0
                    finally:
                        menu_open = False
                    if not self._closing.is_set():
                        if command == MENU_OPEN:
                            threading.Thread(target=open_page, daemon=True).start()
                        elif command == MENU_EXIT:
                            self._closing.set()
                            threading.Thread(target=on_exit, daemon=True).start()
                return 0
            return default_proc(hwnd, message, wparam, lparam)

        window_class = WNDCLASS(proc=window_proc, instance=instance, class_name=class_name)
        try:
            if not taskbar_created or not register_class(c.byref(window_class)):
                raise c.WinError(c.get_last_error())
            try:
                data.hwnd = self._hwnd = create_window(0, class_name, "VibeMote", 0, 0, 0, 0, 0,
                                                       None, None, instance, None)
                if not data.hwnd:
                    raise c.WinError(c.get_last_error())
                if self._closing.is_set():
                    return
                if elevated:
                    # Only the Explorer callbacks for this window need to cross UIPI.
                    for message in (WM_TRAY, taskbar_created):
                        if not allow_message(data.hwnd, message, 1, None):
                            self._log(f"VibeMote: could not enable tray message {message:#x}")
                add_icon()
                msg = w.MSG()
                while (result := get_message(c.byref(msg), None, 0, 0)) > 0:
                    dispatch_message(c.byref(msg))
                if result == -1:
                    raise c.WinError(c.get_last_error())
            finally:
                self._hwnd = None
                if data.hwnd:
                    notify_icon(NIM_DELETE, c.byref(data))
                    destroy_window(data.hwnd)
                if data.icon:
                    destroy_icon(data.icon)
                unregister_class(class_name, instance)
        except OSError as exc:
            self._log(f"VibeMote: tray icon failed: {exc}")
