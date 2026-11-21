import sys
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call, mock_open, patch

if sys.platform != "win32":
    raise unittest.SkipTest("requires the Windows keyboard module")

from voice import ToggleSession, VoiceRole


CAPS = bytes.fromhex("0b0100020300f70100")
RELEASE = bytes((0x00, 0x02))


def start(stream, *, physical=True):
    return bytes((0x04, 0x03 if physical else 0, 0x02, stream))


class VoiceToggleTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.role = VoiceRole(Mock(), voice_spec={"mode": "toggle", "key": "RALT"})
        self.role.voice.tap = Mock(return_value=True)
        self.role.sink = SimpleNamespace(
            alive=True, decoder=Mock(), feed_adpcm=Mock(), tail_delay=Mock(return_value=0),
        )
        self.client = SimpleNamespace(is_connected=True, write_gatt_char=AsyncMock())
        self.control = SimpleNamespace(properties=["write-without-response"])
        self.toggle = ToggleSession(self.role, self.client, self.control)
        self.clock = 100.0
        self.toggle.now = lambda: self.clock

    @property
    def commands(self):
        return [item.args[1] for item in self.client.write_gatt_char.await_args_list]

    def press(self, stream):
        self.toggle.status(start(stream))

    async def reopen(self):
        self.toggle.status(CAPS)
        self.press(7)
        self.toggle.status(RELEASE)
        await self.toggle.poll()

    async def test_two_presses_reopen_keepalive_and_close_the_replacement(self):
        await self.toggle.negotiate()
        self.toggle.status(CAPS)
        self.press(7)
        self.press(7)
        self.role.voice.tap.assert_not_called()
        self.toggle.audio(b"\x01")
        self.role.sink.feed_adpcm.assert_not_called()
        self.toggle.status(RELEASE)
        await self.toggle.poll()
        self.assertEqual(self.commands, [ToggleSession.CAPS, b"\x0c\x00"])

        self.toggle.status(bytes.fromhex("0a020000ff9c11"))
        self.toggle.status(start(0, physical=False))
        self.role.sink.decoder.reset.assert_called_with(-100, 17)
        self.role.voice.tap.assert_not_called()
        for _ in range(5):
            self.toggle.audio(b"\x02")
            self.clock += 1
            await self.toggle.poll()
        self.assertEqual(self.commands[-1], b"\x0e\x00")
        self.assertEqual(self.role.voice.tap.call_count, 1)

        self.toggle.status(b"\x00\x04")
        await self.toggle.poll()
        self.assertEqual(self.role.voice.tap.call_count, 1)
        self.role.sink.tail_delay.return_value = 0.25
        self.press(8)
        self.press(8)
        await self.toggle.poll()
        self.assertEqual(self.commands[-1], b"\x0d\x08")
        self.assertEqual(self.role.voice.tap.call_count, 1)

        self.toggle.status(RELEASE)
        self.clock += 0.3
        await self.toggle.poll()
        self.toggle.audio(b"\x03")
        self.press(8)
        self.assertEqual(self.role.voice.tap.call_count, 2)
        self.assertEqual(self.role.sink.feed_adpcm.call_args_list, [call(b"\x02")] * 5)
        self.assertEqual(self.toggle.received_frames, 7)
        self.assertEqual(self.role.frames, 5)
        self.assertFalse(self.role._active)

    async def test_press_before_caps_opens_on_release(self):
        await self.toggle.negotiate()
        self.press(3)
        await self.toggle.poll()
        self.assertEqual(self.commands, [ToggleSession.CAPS])
        self.assertFalse(self.role._active)

        self.toggle.status(CAPS)
        self.press(3)  # Duplicate START for the same physical press.
        self.toggle.status(RELEASE)
        await self.toggle.poll()
        self.assertEqual(self.commands, [ToggleSession.CAPS, b"\x0c\x00"])
        self.assertEqual(self.role.sessions, 1)
        self.toggle.status(start(0, physical=False))
        self.role.voice.tap.assert_not_called()
        self.toggle.audio(b"\x01")
        self.role.voice.tap.assert_called_once()

    async def test_press_and_release_before_caps_request_can_reopen(self):
        self.press(3)
        self.toggle.status(RELEASE)
        await self.toggle.negotiate()
        self.toggle.status(CAPS)
        await self.toggle.poll()
        self.assertEqual(self.commands, [ToggleSession.CAPS, b"\x0c\x00"])
        self.assertEqual(self.role.sessions, 1)

    async def test_late_caps_does_not_replay_expired_press(self):
        await self.toggle.negotiate()
        self.press(3)
        self.toggle.status(RELEASE)
        self.clock += ToggleSession.AUDIO_TIMEOUT + 0.01
        self.toggle.status(CAPS)
        await self.toggle.poll()
        self.assertEqual(self.commands, [ToggleSession.CAPS])
        self.assertFalse(self.role._active)

        self.press(4)
        self.toggle.status(RELEASE)
        await self.toggle.poll()
        self.assertEqual(self.commands, [ToggleSession.CAPS, b"\x0c\x00"])

    async def test_two_presses_before_caps_cancel_pending_start(self):
        await self.toggle.negotiate()
        for stream in (3, 4):
            self.press(stream)
            self.toggle.status(RELEASE)
        self.toggle.status(CAPS)
        await self.toggle.poll()
        self.assertEqual(self.commands, [ToggleSession.CAPS])
        self.assertFalse(self.role._active)

    async def test_second_press_while_mic_open_is_pending(self):
        await self.reopen()
        self.press(8)
        self.toggle.status(start(0, physical=False))
        await self.toggle.poll()
        self.toggle.status(RELEASE)
        await self.toggle.poll()
        self.assertCountEqual(self.commands, [b"\x0c\x00", b"\x0d\x08", b"\x0d\x00"])
        self.role.voice.tap.assert_not_called()

    async def test_zero_frames_and_late_start_never_trigger_the_ime(self):
        await self.reopen()
        self.toggle.status(start(0, physical=False))
        self.clock += 2.1
        await self.toggle.poll()
        self.toggle.status(b"\x00\x00")
        await self.toggle.poll()
        self.toggle.status(start(0, physical=False))
        await self.toggle.poll()
        self.toggle.status(b"\x00\x00")
        await self.toggle.poll()
        self.assertEqual(self.commands, [b"\x0c\x00", b"\x0d\x00", b"\x0d\x00"])
        self.role.voice.tap.assert_not_called()
        self.role.sink.feed_adpcm.assert_not_called()

    async def test_disconnect_uses_original_shortcut_and_finishes_once(self):
        await self.reopen()
        self.toggle.status(start(0, physical=False))
        self.toggle.audio(b"\x01")
        old_key = self.role.voice
        self.role.set_voice_spec({"mode": "hold", "key": "RCTRL"})
        self.client.is_connected = False
        await self.toggle.shutdown("disconnected")
        await self.toggle.shutdown("disconnected")
        self.assertEqual(old_key.tap.call_count, 2)
        self.assertEqual(self.commands, [b"\x0c\x00"])
        self.assertFalse(self.role._active)

    async def test_first_frame_after_configuration_change_does_not_start_dictation(self):
        await self.reopen()
        self.toggle.status(start(0, physical=False))
        self.role.set_voice_spec({"mode": "hold", "key": "RCTRL"})
        self.toggle.audio(b"\x01")
        self.role.sink.feed_adpcm.assert_not_called()
        self.role.voice.tap.assert_not_called()

    async def test_five_minute_limit_closes_a_live_stream(self):
        await self.reopen()
        self.toggle.status(start(0, physical=False))
        self.toggle.audio(b"\x01")
        self.clock = self.toggle.started_at + ToggleSession.MAX_DURATION
        self.toggle.audio_due = self.clock + 1
        await self.toggle.poll()
        self.assertEqual(self.commands[-1], b"\x0d\x00")
        self.toggle.status(b"\x00\x00")
        await self.toggle.poll()
        self.assertEqual(self.role.voice.tap.call_count, 2)
        self.assertIn("5", self.role.note)

    async def test_long_dictation_reopens_the_software_stream_without_retriggering_the_ime(self):
        await self.reopen()
        self.toggle.status(start(0, physical=False))
        for elapsed in range(56):
            self.clock = 100.0 + elapsed
            self.toggle.audio(b"\x01")
            await self.toggle.poll()
        self.assertEqual(self.commands[-1], b"\x0d\x00")
        self.assertEqual(self.commands.count(b"\x0c\x00"), 1)
        self.assertEqual(self.role.voice.tap.call_count, 1)

        self.toggle.audio(b"\x02")
        self.role.sink.feed_adpcm.assert_called_with(b"\x02")
        self.toggle.status(b"\x00\x00")
        await self.toggle.poll()
        self.assertEqual(self.commands.count(b"\x0c\x00"), 2)
        self.toggle.status(bytes.fromhex("0a020000ff9c11"))
        self.toggle.status(start(0, physical=False))
        self.toggle.audio(b"\x03")
        self.role.sink.decoder.reset.assert_called_with(-100, 17)
        self.role.sink.feed_adpcm.assert_called_with(b"\x03")
        self.assertTrue(self.role._active)
        self.assertEqual(self.role.voice.tap.call_count, 1)

        self.toggle.status(b"\x00\x00")  # Duplicate ACK for the previous stream.
        await self.toggle.poll()
        self.toggle.audio(b"\x04")
        self.role.sink.feed_adpcm.assert_called_with(b"\x04")
        self.assertEqual(self.role.voice.tap.call_count, 1)

        self.press(8)
        await self.toggle.poll()
        self.toggle.status(b"\x00\x00")
        await self.toggle.poll()
        self.assertEqual(self.commands[-1], b"\x0d\x08")
        self.assertEqual(self.role.voice.tap.call_count, 2)

    async def test_invalid_capabilities_do_not_inject_shortcuts(self):
        self.toggle.status(bytes.fromhex("0b0004000100860014"))
        self.press(7)
        self.toggle.status(RELEASE)
        await self.toggle.poll()
        self.assertEqual(self.commands, [])
        self.role.voice.tap.assert_not_called()

    async def test_close_failure_requests_reconnect(self):
        await self.reopen()
        self.toggle.status(start(0, physical=False))
        self.toggle.audio(b"\x01")
        self.client.write_gatt_char.side_effect = OSError("disconnected during write")
        self.press(8)
        await self.toggle.poll()
        self.assertTrue(self.toggle.reconnect)
        self.client.is_connected = False
        await self.toggle.shutdown("disconnect")
        self.assertEqual(self.role.voice.tap.call_count, 2)

    async def test_missing_close_ack_requests_reconnect_even_when_audio_is_quiet(self):
        await self.reopen()
        self.toggle.status(start(0, physical=False))
        self.toggle.audio(b"\x01")
        self.press(8)
        await self.toggle.poll()
        self.clock += ToggleSession.CLOSE_TIMEOUT + 0.01
        await self.toggle.poll()
        self.assertTrue(self.toggle.reconnect)
        self.assertEqual(self.role.voice.tap.call_count, 2)
        self.assertEqual(self.commands[-1], b"\x0d\x08")


class VoiceToggleConfigTest(unittest.TestCase):
    def test_invalid_shortcut_keeps_the_configured_mode(self):
        voice = VoiceRole(Mock(), voice_spec={"mode": "toggle", "key": ""}).voice
        self.assertEqual(voice.mode, "toggle")
        self.assertFalse(voice.ok)

    @patch("app_config.os.replace")
    @patch("app_config.open", mock_open(), create=True)
    def test_legacy_mapping_preserves_existing_toggle_mode(self, _replace):
        from app import save_config

        cfg = {"keys": {"voice": {"type": "combo", "value": "F9", "mods": ["ctrl"]}}}
        self.assertEqual(save_config(cfg)["voice"], {"mode": "tap", "key": "F9", "mods": ["CTRL"]})
        cfg["voice"] = {"mode": "toggle", "key": "RALT"}
        self.assertEqual(save_config(cfg)["voice"], {"mode": "toggle", "key": "F9", "mods": ["CTRL"]})

    def test_restart_waits_for_the_voice_thread_before_starting(self):
        from app import Roles

        roles = Roles({})
        previous_voice = roles.voice = Mock()
        previous_voice.is_alive.return_value = True
        with patch.object(roles, "start", return_value=(True, "started")) as start_role:
            self.assertFalse(roles.restart()[0])
            self.assertIs(roles.voice, previous_voice)
            previous_voice.join.assert_called_once_with(timeout=4.0)
            start_role.assert_not_called()

            previous_voice.is_alive.return_value = False
            self.assertTrue(roles.restart()[0])
            self.assertIsNone(roles.voice)
            start_role.assert_called_once()
