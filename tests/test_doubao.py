import hashlib
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, call, mock_open, patch

import doubao


SPEC = {"mode": "hold", "key": "RALT", "mods": [], "provider": "doubao"}


class DoubaoBridgeTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name) / "DoubaoIME"
        self.directory.mkdir()
        self.service = self.directory / "ImeService.exe"
        self.service.write_bytes(b"verified test service")
        digest = hashlib.sha256(self.service.read_bytes()).hexdigest()
        self.start_patch(patch.object(doubao, "SERVICE_SHA256", digest))
        self.start_patch(patch.object(doubao.threading, "Timer"))
        self.find = self.start_patch(patch.object(doubao, "find_service", return_value=(123, self.service)))
        self.session = Mock(is_detached=False)
        self.script = self.session.create_script.return_value
        self.script.exports_sync.path.return_value = str(self.service)
        self.script.exports_sync.install.return_value = True
        self.frida = SimpleNamespace(Cancellable=MagicMock(), attach=Mock(return_value=self.session))
        self.start_patch(patch.dict(sys.modules, frida=self.frida))
        self.bridge = doubao.DoubaoBridge()

    def start_patch(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    def test_exact_file_and_directory_are_required(self):
        self.assertEqual(doubao.verify_service(self.service), self.service)
        self.service.write_bytes(b"new version")
        with self.assertRaisesRegex(RuntimeError, "1.0.0.23"):
            doubao.verify_service(self.service)
        other = self.directory.parent / "ImeService.exe"
        other.write_bytes(b"verified test service")
        with self.assertRaises(RuntimeError):
            doubao.verify_service(other)

    def test_preparation_checks_loaded_path_before_installing_and_reuses_session(self):
        self.assertFalse(self.bridge.ready)
        self.assertTrue(self.bridge.prepare())
        self.script.exports_sync.install.assert_called_once_with(str(self.bridge.marker))
        self.assertTrue(self.bridge.prepare())
        self.frida.attach.assert_called_once_with(123)
        self.bridge.close()
        self.session.detach.assert_called_once()
        self.assertFalse(self.bridge.ready)

    def test_unverified_process_is_never_attached(self):
        self.find.side_effect = RuntimeError("unverified build")
        self.assertFalse(self.bridge.prepare())
        self.frida.attach.assert_not_called()
        self.assertIn("unverified build", self.bridge.error)
        self.bridge.prepare()
        self.assertEqual(self.find.call_count, 1)  # Failed preparation is throttled.

    def test_loaded_module_changed_after_process_discovery(self):
        other = self.directory / "versions" / "ImeService.exe"
        other.parent.mkdir()
        other.write_bytes(self.service.read_bytes())
        self.script.exports_sync.path.return_value = str(other)
        self.assertFalse(self.bridge.prepare())
        self.script.exports_sync.install.assert_not_called()
        self.session.detach.assert_called_once()

    def test_memory_signature_failure_detaches_without_becoming_ready(self):
        self.script.exports_sync.install.side_effect = RuntimeError("callback signature changed")
        self.assertFalse(self.bridge.prepare())
        self.assertFalse(self.bridge.ready)
        self.session.detach.assert_called_once()

    def test_detach_failure_retains_resources_for_retry(self):
        self.assertTrue(self.bridge.prepare())
        self.session.detach.side_effect = RuntimeError("detach failed")
        with self.assertRaisesRegex(RuntimeError, "detach failed"):
            self.bridge.close()
        self.assertIs(self.bridge.session, self.session)
        self.assertFalse(self.bridge.ready)
        self.bridge._retry_at = 0
        self.assertFalse(self.bridge.prepare())
        self.assertEqual(self.frida.attach.call_count, 1)
        self.session.detach.side_effect = None
        self.bridge.close()

    def test_stale_script_error_cannot_invalidate_replacement(self):
        self.assertTrue(self.bridge.prepare())
        old_callback = self.script.on.call_args.args[1]
        self.session.is_detached = True
        new = Mock(is_detached=False)
        new.create_script.return_value.exports_sync.path.return_value = str(self.service)
        new.create_script.return_value.exports_sync.install.return_value = True
        self.frida.attach.return_value = new
        self.bridge._retry_at = 0
        self.assertTrue(self.bridge.prepare())
        old_callback({"type": "error", "description": "old session"}, None)
        self.assertTrue(self.bridge.ready)
        callback = new.create_script.return_value.on.call_args.args[1]
        callback({"type": "error", "description": "current session"}, None)
        self.assertFalse(self.bridge.ready)

    def test_missing_frida_is_reported_without_installing_anything(self):
        with patch.dict(sys.modules, frida=None):
            self.assertFalse(self.bridge.prepare())
        self.assertIn("frida", self.bridge.error)
        self.find.assert_not_called()


@unittest.skipUnless(sys.platform == "win32", "requires the Windows keyboard module")
class DoubaoVoiceKeyTest(unittest.TestCase):
    def setUp(self):
        from voice import VoiceKey
        import keys

        self.senders = (keys.key_down, keys.key_up)
        self.bridge = Mock(ready=True, marker=0x564D123456789ABC, error="")
        self.bridge.prepare.return_value = True
        for patcher in (
            patch("doubao.DoubaoBridge", return_value=self.bridge),
            patch("keys.key_down", return_value=True),
            patch("keys.key_up", return_value=True),
            patch("keys.key_is_down", return_value=False),
            patch("voice.time.sleep"),
        ):
            self.addCleanup(patcher.stop)
            patcher.start()
        self.key = VoiceKey(SPEC)

    def test_only_owned_edges_are_marked_and_clear_stuck_does_not_release_physical_keys(self):
        import keys

        self.assertFalse(self.key.clear_stuck())
        keys.key_up.assert_not_called()
        self.assertTrue(self.key.press())
        self.assertFalse(self.key.press())
        keys.key_down.assert_called_once_with(0xA5, extra_info=self.bridge.marker)
        self.assertTrue(self.key.release())
        self.assertTrue(self.key.close())
        keys.key_up.assert_called_once_with(0xA5, extra_info=self.bridge.marker)
        self.bridge.close.assert_called_once()

    def test_unready_or_failed_key_down_does_not_own_a_release(self):
        import keys

        self.bridge.ready = False
        self.assertFalse(self.key.press())
        keys.key_down.assert_not_called()
        self.bridge.ready = True
        keys.key_down.return_value = False
        self.assertFalse(self.key.press())
        self.assertTrue(self.key.release())
        keys.key_up.assert_not_called()
        self.assertFalse(self.key.down)

    def test_physical_right_alt_is_not_claimed(self):
        import keys

        keys.key_is_down.return_value = True
        self.assertFalse(self.key.press())
        self.key.close()
        keys.key_down.assert_not_called()
        keys.key_up.assert_not_called()

    def test_failed_release_is_retained_before_detach_and_retried_even_after_doubao_exits(self):
        import keys

        self.key.press()
        keys.key_up.return_value = False
        self.assertFalse(self.key.close())
        self.assertTrue(self.key.down)
        self.bridge.close.assert_not_called()
        self.bridge.ready = False
        keys.key_up.return_value = True
        self.assertTrue(self.key.close())
        self.assertFalse(self.key.down)
        self.bridge.prepare.assert_not_called()
        self.bridge.close.assert_called_once()

    def test_tap_and_other_keys_are_refused(self):
        from voice import VoiceKey
        import keys

        for change in ({"mode": "tap"}, {"key": "SPACE"}, {"mods": ["CTRL"]}):
            with self.subTest(change=change):
                key = VoiceKey(dict(SPEC, **change))
                self.assertFalse(key.ok)
                self.assertFalse(key.prepare())
                self.assertFalse(key.press())
                self.assertFalse(key.tap())
                self.assertTrue(key.error)
        keys.key_down.assert_not_called()
        self.bridge.prepare.assert_not_called()

    def test_sendinput_keeps_64_bit_marker_without_marking_ordinary_input(self):
        import ctypes
        import keys

        for sender, flags in zip(self.senders, (1, 3)):
            with patch.object(keys, "_send", return_value=True) as send:
                sender(0xA5, extra_info=self.bridge.marker)
                inp = send.call_args.args[0][0].u.ki
                self.assertEqual(inp.wVk, 0xA5)
                self.assertEqual(inp.dwFlags, flags)
                self.assertEqual(ctypes.cast(inp.dwExtraInfo, ctypes.c_void_p).value, self.bridge.marker)
                sender(0xA5)
                self.assertFalse(send.call_args.args[0][0].u.ki.dwExtraInfo)

    def test_software_test_does_not_create_another_doubao_hook(self):
        from app_http import Handler

        handler = object.__new__(Handler)
        handler._json = lambda value: value
        with patch("app_http.load_config", return_value={"voice": SPEC}), \
                patch("voice.VoiceKey") as key:
            self.assertFalse(handler._action({"action": "test-voice"})["ok"])
        key.assert_not_called()

    @patch("app_config.os.replace")
    @patch("app_config.open", mock_open(), create=True)
    def test_config_round_trip_and_legacy_mapping_keep_explicit_provider(self, _replace):
        from app_config import save_config

        cfg = {"voice": SPEC, "keys": {"voice": {"type": "hold", "value": "RALT", "mods": []}}}
        self.assertEqual(save_config(cfg)["voice"], SPEC)
        cfg["voice"] = dict(SPEC, provider="unsupported")
        with self.assertRaises(ValueError):
            save_config(cfg)

    def test_doubao_profile_previews_and_applies_the_native_toggle_shortcut(self):
        import profiles

        for key, mods in (("RALT", []), ("SPACE", ["RALT"])):
            with self.subTest(key=key):
                native = {"mode": "toggle", "key": key, "mods": mods, "provider": "doubao"}
                expected = dict(native, provider="doubao-keyboard")
                with patch("doubao_toggle.read_toggle_shortcut", return_value=native):
                    preview = next(ime for ime in profiles.catalog()["imes"] if ime["id"] == "doubao")
                    _, applied = profiles.build("codex", "doubao")
                self.assertEqual(preview["spec"], expected)
                self.assertEqual(applied, expected)

    def test_doubao_profile_does_not_guess_an_unavailable_shortcut(self):
        import profiles

        with patch("doubao_toggle.read_toggle_shortcut", side_effect=FileNotFoundError), \
                patch("app_http.save_config") as save:
            from app_http import Handler

            catalog = {ime["id"]: ime for ime in profiles.catalog()["imes"]}
            self.assertIn("qwen", catalog)
            self.assertNotIn("key", catalog["doubao"]["spec"])
            with self.assertRaises(RuntimeError):
                object.__new__(Handler)._action({"action": "apply-profile", "app": "codex", "ime": "doubao"})
        save.assert_not_called()


@unittest.skipUnless(sys.platform == "win32", "requires the Windows voice role")
class DoubaoRoleTest(unittest.IsolatedAsyncioTestCase):
    async def test_stop_releases_before_detaching(self):
        from voice import VoiceRole
        from unittest.mock import AsyncMock

        bridge = Mock(ready=True, error="", marker=123)
        events = []
        bridge.close.side_effect = lambda: events.append("detach")
        with patch("doubao.DoubaoBridge", return_value=bridge), \
                patch("keys.key_is_down", return_value=False), \
                patch("keys.key_down", side_effect=lambda *a, **kw: events.append("down") or True), \
                patch("keys.key_up", side_effect=lambda *a, **kw: events.append("up") or True):
            role = VoiceRole(Mock(), addr="00:11:22:33:44:55", voice_spec=SPEC)
            role._audio_supervisor = AsyncMock()
            role._alt_watch = AsyncMock()

            async def disconnect(*args):
                role._on_status(bytes((4, 3, 2, 7)))
                role.stop()

            role._session = disconnect
            from winrt.windows.devices.bluetooth import BluetoothConnectionStatus
            device = Mock(connection_status=BluetoothConnectionStatus.CONNECTED)
            with patch("winrt.windows.devices.bluetooth.BluetoothLEDevice", SimpleNamespace(
                    from_bluetooth_address_async=AsyncMock(return_value=device))):
                await role._main()
            self.assertEqual(events, ["down", "up", "detach"])
            self.assertFalse(role.voice.down)

    async def test_changed_config_cannot_start_an_old_gesture(self):
        from voice import VoiceRole

        bridge = Mock(ready=True, error="", marker=123)
        with patch("doubao.DoubaoBridge", return_value=bridge), patch("keys.key_down") as down:
            role = VoiceRole(Mock(), voice_spec=SPEC)
            role.set_voice_spec({"mode": "hold", "key": "RCTRL"})
            role._on_status(bytes((4, 3, 2, 7)))
            self.assertFalse(role._active)
            down.assert_not_called()

    async def test_prepare_is_outside_notifications_and_cleanup_precedes_config_change(self):
        from voice import VoiceRole

        bridge = Mock(ready=False, error="waiting", marker=123)
        events = []
        bridge.prepare.side_effect = lambda: setattr(bridge, "ready", True) or True
        with patch("doubao.DoubaoBridge", return_value=bridge), \
                patch("keys.key_is_down", return_value=False), \
                patch("keys.key_down", return_value=True), \
                patch("keys.key_up", side_effect=lambda *a, **kw: events.append("up") or True):
            role = VoiceRole(Mock(), voice_spec=SPEC)
            role._on_status(bytes((4, 3, 2, 7)))
            bridge.prepare.assert_not_called()
            self.assertFalse(role.voice.down)
            role._on_status(bytes((0, 2)))
            await role._prepare_voice_key()
            role._on_status(bytes((4, 3, 2, 8)))
            self.assertTrue(role.voice.down)
            bridge.close.side_effect = lambda: events.append("detach")
            role.set_voice_spec({"mode": "hold", "key": "RCTRL"})
            await role._apply_voice_spec()
            self.assertEqual(events, ["up", "detach"])
            self.assertIsNone(role.voice.bridge)

    async def test_doubao_restart_releases_old_key_without_replaying_down(self):
        from voice import VoiceRole

        bridge = Mock(ready=True, error="", marker=123)
        with patch("doubao.DoubaoBridge", return_value=bridge), \
                patch("keys.key_is_down", return_value=False), \
                patch("keys.key_down", return_value=True) as down, \
                patch("keys.key_up", return_value=True) as up:
            role = VoiceRole(Mock(), voice_spec=SPEC)
            role._on_status(bytes((4, 3, 2, 7)))
            bridge.ready = False
            bridge.prepare.side_effect = lambda: setattr(bridge, "ready", True) or True
            await role._prepare_voice_key()
            role._on_status(bytes((4, 3, 2, 7)))  # Duplicate notification from the old gesture.
            down.assert_called_once()
            up.assert_called_once_with(0xA5, extra_info=123)
            self.assertFalse(role.voice.down)
