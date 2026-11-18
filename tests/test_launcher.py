from contextlib import ExitStack
import os
from pathlib import Path
import runpy
import socket
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch
from xml.etree import ElementTree

import app


class LauncherTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.tmp = stack.enter_context(tempfile.TemporaryDirectory(prefix="VibeMote 托盘 "))
        self.directory = Path(self.tmp)
        stack.enter_context(patch.object(app, "HERE", self.tmp))
        stack.enter_context(patch.object(app, "BUS", Mock()))

    def test_both_autostart_paths_prefer_exe_and_support_legacy_packages(self):
        vbs = self.directory / "启动遥控器.vbs"
        vbs.touch()
        self.assertEqual(app.autostart_value(), f'"wscript.exe" "{vbs}" --silent --boot')
        exe = self.directory / "VibeMote.exe"
        exe.touch()
        expected = f'"{exe}" --silent --boot'

        registry = MagicMock()
        registry.QueryValueEx.return_value = (expected, registry.REG_SZ)
        with patch.dict("sys.modules", winreg=registry):
            self.assertTrue(app.set_autostart(True)[0])
            task_xml = runpy.run_path(str(Path(app.__file__).with_name("elevate_setup.py")))["task_xml"]
        registry.SetValueEx.assert_called_once_with(
            registry.CreateKeyEx.return_value.__enter__.return_value, "VibeMote", 0,
            registry.REG_SZ, expected)

        task_xml.__globals__["HERE"] = self.tmp
        task = ElementTree.fromstring(task_xml())
        self.assertEqual(task.findtext(".//{*}Command"), str(exe))
        self.assertEqual(task.findtext(".//{*}Arguments"), "--silent --boot")

    def test_switch_off_waits_for_actual_task_removal(self):
        registry = MagicMock()
        with patch.dict("sys.modules", winreg=registry), patch.object(app.subprocess, "run") as run:
            with patch.object(app, "plan_task_exists", side_effect=[True, True]):
                self.assertFalse(app.set_autostart(False)[0])
            registry.DeleteValue.assert_not_called()

            with patch.object(app, "plan_task_exists", side_effect=[True, False]):
                self.assertTrue(app.set_autostart(False)[0])
            for call in run.call_args_list:
                self.assertEqual(call.args[0][1:], ["/delete", "/tn", "VibeMote", "/f"])
            self.assertEqual(run.call_count, 2)
            registry.DeleteValue.assert_called_once()

    def test_startup_checks_for_the_management_service(self):
        with patch.object(app, "HTTPConnection") as connection:
            response = connection.return_value.getresponse.return_value
            response.status = 200
            response.getheader.return_value = "OtherService"
            self.assertFalse(app.already_running(17878))
            response.getheader.return_value = "VibeMote Python/3.13"
            self.assertTrue(app.already_running(17878))
            connection.return_value.request.assert_called_with("GET", "/api/ping")

    @unittest.skipUnless(os.name == "nt", "requires Windows Winsock")
    def test_management_server_rejects_a_port_with_a_live_listener(self):
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            with self.assertRaises(OSError):
                with app.Server(listener.getsockname(), app.Handler):
                    pass

    def test_manual_and_logon_startup_use_the_same_tray(self):
        url = "http://127.0.0.1:17878/"
        marker = self.directory / "exit-session"
        stamp = b"current-logon"
        cases = (([], True, stamp, False),
                 (["--silent", "--boot"], False, b"old-logon", False),
                 (["--silent", "--boot"], False, stamp, True))
        for flags, automatic, previous_exit, paused in cases:
            with self.subTest(flags=flags), ExitStack() as stack:
                marker.write_bytes(previous_exit)
                tray = Mock()
                stack.enter_context(patch.dict("sys.modules", tray=SimpleNamespace(TrayIcon=tray)))
                stack.enter_context(patch("sys.argv", ["app.py", "--no-start", *flags]))
                values = dict(
                    sys=SimpleNamespace(platform="win32"),
                    READY=str(self.directory / "ready"), RUNSTATE=str(self.directory / "runstate"),
                    ROLES=None, TRAY=None, Server=Mock(), Roles=Mock(), _utf8_console=Mock(),
                    already_running=Mock(return_value=False), take_lock=Mock(),
                    load_config=Mock(return_value={"ui_port": 17878}),
                    deps_state=Mock(return_value={"ok": True}),
                    cable_state=Mock(return_value={"installed": True, "registered": True}),
                    open_management_page=Mock(), is_elevated=Mock(return_value=False),
                    session_exit_marker=Mock(return_value=(marker, stamp)),
                )
                for name, value in values.items():
                    stack.enter_context(patch.object(app, name, value))
                stack.enter_context(patch.object(app.i18n, "load_from_config"))

                def serve():
                    self.assertEqual(app.open_management_page.call_count, int(automatic))
                    if automatic:
                        self.assertFalse(marker.exists())
                    tray.assert_called_once()
                    tray.call_args.args[1]()  # Activate the registered tray callback.
                    app.open_management_page.assert_called_with(url)
                    tray.call_args.kwargs["on_exit"]()
                    self.assertEqual(marker.read_bytes(), stamp)
                    app.Server.return_value.shutdown.assert_called_once()

                app.Server.return_value.serve_forever.side_effect = serve
                self.assertEqual(app.main(), 0)
                if paused:
                    app.Server.assert_not_called()
                    tray.assert_not_called()
                    app.take_lock.return_value.close.assert_called_once()
                else:
                    tray.return_value.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
