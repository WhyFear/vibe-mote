import asyncio
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call, patch

if sys.platform != "win32":
    raise unittest.SkipTest("requires the Windows keyboard module")

import app_config
import app_runtime
import keys
from voice import ToggleSession, VoiceRole


CAPS = bytes.fromhex("0b0100020300f70100")
MAPPING = {"type": "voice_toggle", "value": "", "mods": [], "text": ""}
SPEC = {"mode": "toggle", "key": "RALT", "mods": []}


class VoiceMappingTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        bus = patch.object(app_runtime, "BUS")
        self.bus = bus.start()
        self.addCleanup(bus.stop)
        self.cfg = {"remote_addr": "00:11:22:33:44:55", "voice": SPEC,
                    "keys": dict.fromkeys(keys.KEY_TO_USAGE, MAPPING)}
        self.roles = app_runtime.Roles(self.cfg)
        self.hid = self.roles.keytap = keys.KeyTap(self.roles._on_event)
        self.hid.set_mapping(self.cfg["keys"])
        self.hid.player = Mock()
        self.role = self.roles.voice = VoiceRole(self.roles._on_event, addr=self.cfg["remote_addr"],
                                                 voice_spec=SPEC)
        self.role._loop = asyncio.get_running_loop()
        self.role.voice.tap = Mock(return_value=True)
        self.role.sink = SimpleNamespace(alive=True, decoder=Mock(), feed_adpcm=Mock(), tail_delay=lambda: 0)
        self.client = SimpleNamespace(is_connected=True, write_gatt_char=AsyncMock())
        self.t = self.role._toggle = ToggleSession(self.role, self.client,
                                                   SimpleNamespace(properties=["write"]))

    @property
    def commands(self):
        return [c.args[1] for c in self.client.write_gatt_char.await_args_list]

    def report(self, key):
        data = keys.KEY_TO_USAGE[key].to_bytes(2, "little")
        for frame in [data, data, bytes(2)]:
            self.hid._on_report("02 " + frame.hex(" "))

    async def press(self, key):
        await asyncio.to_thread(self.report, key)
        await asyncio.sleep(0)
        await self.t.poll()

    def test_save_normalizes_without_overwriting_voice_or_other_keys(self):
        voice = dict(SPEC, provider="doubao-keyboard")
        esc = dict(MAPPING, type="key", value="ESC")
        with tempfile.TemporaryDirectory() as folder, \
                patch.object(app_config, "CONFIG", str(Path(folder) / "config.json")):
            app_config.save_config({"voice": voice, "keys": {
                "voice": MAPPING, "back": esc, "up": {"type": "voice_toggle"},
                "netflix": dict(MAPPING, value="ESC", mods=["CTRL"], text="old")}})
            clean = app_config.load_config()
        self.assertEqual(clean["voice"], voice)
        self.assertEqual(clean["keys"], {"netflix": MAPPING, "up": MAPPING, "back": esc})

    async def test_all_regular_keys_once_per_press_no_player_or_extra_voice_events(self):
        self.t.status(CAPS)
        self.assertCountEqual(self.hid.blocked_usages, keys.USAGE_TO_KEY)
        for key in keys.KEY_TO_USAGE:
            self.t.wake.clear()
            await self.press(key)
            self.assertTrue(self.t.wake.is_set())
            self.assertEqual(self.t.phase, "opening")
            self.assertEqual(self.commands[-1], b"\x0c\x00")
            self.t.status(b"\x04\x00\x02\x00")
            self.t.audio(b"\x01")
            await self.press("netflix")
            self.assertEqual(self.commands[-1], b"\x0d\x00")
            self.t.status(b"\x00\x00")
            await self.t.poll()
            self.assertEqual(self.t.phase, "idle")
        self.assertEqual(self.role.voice.tap.call_count, 2 * len(keys.KEY_TO_USAGE))
        self.assertEqual(self.hid.player.mock_calls, [])
        self.assertFalse(any(c.args[0].get("id") == "voice" for c in self.bus.push.call_args_list))

    async def test_native_and_mapped_keys_share_the_session(self):
        self.t.status(CAPS)
        await self.press("youtube")
        self.t.status(b"\x04\x00\x02\x00")
        self.t.audio(b"\x01")
        self.t.status(b"\x04\x03\x02\x01")
        await self.t.poll()
        self.t.status(b"\x00\x00")
        await self.t.poll()
        self.t.status(b"\x00\x02")
        self.t.status(b"\x04\x03\x02\x02")
        self.assertEqual(self.t.phase, "holding")
        self.t.status(b"\x00\x02")
        await self.t.poll()
        self.t.status(b"\x04\x00\x02\x00")
        self.t.audio(b"\x01")
        await self.press("ok")
        self.t.status(b"\x00\x00")
        await self.t.poll()
        self.assertEqual(self.commands, [b"\x0c\x00", b"\x0d\x01", b"\x0c\x00", b"\x0d\x00"])
        self.assertEqual(self.role.voice.tap.call_count, 4)
        self.assertEqual(self.t.phase, "idle")

    async def test_cancel_before_first_frame_does_not_send_shortcut(self):
        self.t.status(CAPS)
        await self.press("netflix")
        await self.press("back")
        self.assertEqual(self.commands, [b"\x0c\x00", b"\x0d\x00"])
        # The remote can acknowledge MIC_OPEN after we've already sent MIC_CLOSE.
        self.t.status(b"\x04\x00\x02\x00")
        self.t.audio(b"\x01")
        await self.t.poll()
        self.role.voice.tap.assert_not_called()
        self.assertEqual(self.commands, [b"\x0c\x00", b"\x0d\x00", b"\x0d\x00"])

    async def test_changed_mapping_does_not_consume_next_press_during_setup(self):
        await self.press("netflix")
        self.roles.apply_config(dict(self.cfg, keys={"ok": MAPPING}))
        await self.press("ok")
        self.t.status(CAPS)
        await self.t.poll()
        self.assertEqual(self.commands, [b"\x0c\x00"])

    async def test_stale_press_does_not_start_after_edit_or_mode_change(self):
        await self.press("netflix")
        self.roles.apply_config(dict(self.cfg, keys={"ok": MAPPING}))
        self.t.status(CAPS)
        await self.t.poll()
        self.role.request_toggle()
        self.roles.apply_config(dict(self.cfg, voice=dict(SPEC, mode="hold")))
        await self.press("ok")
        self.assertEqual(self.commands, [])
        self.assertFalse(self.role._active)

    async def test_expired_and_stopped_requests_do_not_open_mic(self):
        self.t.status(CAPS)
        self.role._mapped_press(self.t.now() - 3, self.role._mapping_epoch)
        self.role.request_toggle()
        self.role.stop()
        await asyncio.sleep(0)
        await self.t.poll()
        self.assertFalse(self.role._active)
        self.assertEqual(self.commands, [])

    async def test_edit_while_held_releases_original_binding(self):
        hold = dict(MAPPING, type="hold", value="CTRL")
        self.roles.apply_config(dict(self.cfg, keys={"netflix": hold}))
        self.hid._on_report("02 78 00")
        self.roles.apply_config(self.cfg)
        self.hid._on_report("02 00 00")
        self.assertEqual(self.hid.player.mock_calls, [call.down(hold), call.up(hold)])
        self.assertIsNone(self.t.pending_press)
