import ctypes as c
from ctypes import wintypes as w
from pathlib import Path
import sys
import threading
import unittest
from unittest.mock import Mock, patch

if sys.platform != "win32":
    raise unittest.SkipTest("requires the Windows notification area API")

import i18n
import tray


class TrayTests(unittest.TestCase):
    def test_menu_has_two_items_in_order(self):
        get_text = tray.user.GetMenuStringW
        get_text.argtypes = (w.HMENU, w.UINT, w.LPWSTR, c.c_int, w.UINT)
        get_text.restype = c.c_int
        count = tray.user.GetMenuItemCount
        count.argtypes = (w.HMENU,)
        count.restype = c.c_int

        def select_exit(menu, flags, x, y, *args):
            self.assertEqual(count(menu), 2)
            for index, label in enumerate(("打开网页控制台", "退出")):
                text = c.create_unicode_buffer(32)
                get_text(menu, index, text, len(text), 0x0400)  # MF_BYPOSITION
                self.assertEqual(text.value, label)
            return tray.MENU_EXIT

        i18n_lang = i18n.current()
        self.addCleanup(i18n.set_lang, i18n_lang)
        i18n.set_lang("zh")
        data = tray.NOTIFYICONDATA(hwnd=1, id=1)
        with patch.object(tray, "icon_rect", return_value=0), patch.object(tray, "set_foreground"), \
                patch.object(tray, "post_message") as posted, patch.object(tray, "track_menu", select_exit):
            self.assertEqual(tray._show_menu(data), tray.MENU_EXIT)
            posted.assert_called_once_with(data.hwnd, tray.WM_NULL, 0, 0)

    def test_context_menu_routes_open_and_exit(self):
        ready, opened, exited = threading.Event(), threading.Event(), threading.Event()

        def notify(command, _data):
            if command == tray.NIM_SETVERSION:
                ready.set()
            return 1

        asset = Path(tray.__file__).with_name("vibemote.ico")
        with patch.object(tray, "notify_icon", side_effect=notify), \
                patch.object(tray, "_show_menu", side_effect=[tray.MENU_OPEN, tray.MENU_EXIT]) as menu:
            icon = tray.TrayIcon(str(asset), opened.set, Mock(), False, on_exit=exited.set)
            try:
                self.assertTrue(ready.wait(3))
                context_click = (1 << 16) | tray.WM_CONTEXTMENU
                self.assertTrue(tray.post_message(icon._hwnd, tray.WM_TRAY, 0, context_click))
                self.assertTrue(opened.wait(3))
                self.assertTrue(tray.post_message(icon._hwnd, tray.WM_TRAY, 0, context_click))
                self.assertTrue(exited.wait(3))
                self.assertEqual(menu.call_count, 2)
            finally:
                icon.close()
