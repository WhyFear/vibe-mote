import asyncio
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import doubao_toggle as dt


CAPTURE = ("endpoint", "instance-1", 41)
REPLACEMENT = ("endpoint", "instance-2", 41)


class NativeShortcutTest(unittest.TestCase):
    def test_modifier_only_and_space_shortcuts_are_read_from_doubao(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "config.json"
            for code, key, mods in ((0, "RALT", []), (32, "SPACE", ["RALT"])):
                path.write_text(json.dumps({"voice": {"voiceShortcut": {"keyCode": code, "modifierFlags": 2049}}}), encoding="utf-8-sig")
                actual = dt.read_toggle_shortcut(path)
                self.assertEqual(actual, {"mode": "toggle", "key": key, "mods": mods, "provider": "doubao"})
            path.write_text(json.dumps({"voice": {"voiceShortcut": {"keyCode": 65, "modifierFlags": 2049}}}))
            with self.assertRaises(RuntimeError):
                dt.read_toggle_shortcut(path)

    def test_disabled_or_invalid_shortcuts_are_not_silently_replaced_by_defaults(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "config.json"
            for voice in ({"enableVoiceShortcut": False}, {}, {"voiceShortcut": {"modifierFlags": True, "keyCode": 0}}):
                path.write_text(json.dumps({"voice": voice}))
                with self.assertRaises(RuntimeError):
                    dt.read_toggle_shortcut(path)


class StopHelperTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "DoubaoIME" / "ImeService.exe"
        self.path.parent.mkdir()
        self.path.write_bytes(b"service")
        hashes = {}
        for name in dt.STOP_DLL_HASHES:
            self.path.with_name(name).write_bytes(name.encode())
            hashes[name] = hashlib.sha256(name.encode()).hexdigest()
        for patcher in (
            patch.object(dt, "verify_service", side_effect=Path),
            patch.object(dt, "STOP_DLL_HASHES", hashes),
            patch.object(dt, "find_service", return_value=(41, self.path)),
        ):
            self.addCleanup(patcher.stop)
            patcher.start()

    def test_unknown_stop_binary_is_rejected(self):
        dt.verify_stop_files(self.path)
        self.path.with_name("rpc.dll").write_bytes(b"updated binary")
        with self.assertRaises(RuntimeError):
            dt.verify_stop_files(self.path)

    def test_child_rechecks_identity_then_sends_exact_native_stop_once(self):
        library = Mock()
        stop = library.RpcPipe_SimpleMessageEx
        stop.return_value = 0
        with patch.object(dt.ctypes, "WinDLL", return_value=library, create=True), \
                patch.object(dt, "read_active_captures", return_value={CAPTURE}) as read:
            self.assertEqual(dt.finish_in_child(str(self.path), list(CAPTURE)), "sent")
        read.assert_called_once_with(41)
        stop.assert_called_once_with(br"\\.\pipe\ObricIme\oime-server", 0x3E9, 1, 0, None)
        self.assertEqual(len(stop.argtypes), 5)

    def test_replacement_and_invalid_identity_never_receive_a_stop(self):
        library = Mock()
        with patch.object(dt.ctypes, "WinDLL", return_value=library, create=True), \
                patch.object(dt, "read_active_captures", return_value={REPLACEMENT}):
            self.assertEqual(dt.finish_in_child(str(self.path), list(CAPTURE)), "ended")
            with self.assertRaises(ValueError):
                dt.finish_in_child(str(self.path), ["endpoint", "instance", True])
        library.RpcPipe_SimpleMessageEx.assert_not_called()

    def test_changed_process_or_unknown_snapshot_never_receive_a_stop(self):
        library = Mock()
        with patch.object(dt.ctypes, "WinDLL", return_value=library, create=True), \
                patch.object(dt, "find_service", return_value=(42, self.path)):
            with self.assertRaisesRegex(RuntimeError, "process changed"):
                dt.finish_in_child(str(self.path), list(CAPTURE))
        with patch.object(dt.ctypes, "WinDLL", return_value=library, create=True), \
                patch.object(dt, "read_active_captures", side_effect=OSError("audio unavailable")):
            with self.assertRaises(OSError):
                dt.finish_in_child(str(self.path), list(CAPTURE))
        library.RpcPipe_SimpleMessageEx.assert_not_called()

    def test_helper_request_has_a_timeout_and_structured_arguments(self):
        outcome = SimpleNamespace(returncode=0, stdout=b'{"state":"sent"}')
        with patch.object(dt.subprocess, "run", return_value=outcome) as run:
            self.assertEqual(dt.finish_capture(self.path, CAPTURE), "sent")
        args = run.call_args
        self.assertEqual(args.args[0][-1], "--finish")
        self.assertGreater(args.kwargs["timeout"], 0)
        self.assertEqual(json.loads(args.kwargs["input"])["identity"], list(CAPTURE))
        with patch.object(dt.subprocess, "run", return_value=SimpleNamespace(returncode=0, stdout=b'[]')):
            with self.assertRaises(RuntimeError):
                dt.finish_capture(self.path, CAPTURE)

    def test_invalid_cli_request_exits_without_any_native_call(self):
        result = subprocess.run([sys.executable, str(Path(dt.__file__)), "--finish"],
                                input=b'{}', capture_output=True, timeout=5)
        self.assertEqual(result.returncode, 1)
        self.assertIn("error", json.loads(result.stdout))

    def test_capture_helper_timeout_kills_and_reaps_a_blocked_reader(self):
        run, popen = subprocess.run, subprocess.Popen
        children = []

        def spawn(*args, **kwargs):
            child = popen(*args, **kwargs)
            children.append(child)
            return child

        def blocked_reader(command, **kwargs):
            return run([command[0], "-c", "import time; time.sleep(60)"], **kwargs)

        with patch.object(dt, "STOP_TIMEOUT", 0.05), \
                patch.object(dt.subprocess, "Popen", side_effect=spawn), \
                patch.object(dt.subprocess, "run", side_effect=blocked_reader):
            with self.assertRaises(subprocess.TimeoutExpired):
                dt.capture_snapshot(41)
        self.assertEqual(len(children), 1)
        self.assertIsNotNone(children[0].returncode)

    def test_capture_helper_validates_complete_owner_metadata(self):
        with patch.object(dt, "_run_helper", return_value={"captures": [list(CAPTURE)]}) as helper:
            self.assertEqual(dt.capture_snapshot(41), {CAPTURE})
            helper.assert_called_once_with("--capture", {"pid": 41})
        with patch.object(dt, "_run_helper", return_value={"captures": [["endpoint", "other", 42]]}):
            with self.assertRaises(RuntimeError):
                dt.capture_snapshot(41)


class ToggleLifecycleTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.bridge = SimpleNamespace(ready=True, session=object(), pid=41,
                                      path=Path("DoubaoIME/ImeService.exe"), key_events=0)
        self.control = dt.DoubaoToggle(self.bridge)
        self.control.generation = self.bridge.session
        self.read = self.control._read = AsyncMock(side_effect=[set(), {CAPTURE}])
        self.stop = Mock(return_value="sent")
        self.patcher = patch.object(dt, "finish_capture", self.stop)
        self.patcher.start()
        self.addCleanup(self.patcher.stop)

    def send(self):
        self.bridge.key_events += 2
        return True

    async def begin(self):
        self.assertTrue(await self.control.begin(self.send, lambda: True))
        self.read.side_effect = None
        self.read.return_value = {CAPTURE}

    async def test_start_binds_unique_new_capture_and_finish_is_at_most_once(self):
        await self.begin()
        self.assertEqual(self.control.identity, CAPTURE)
        self.assertTrue(await self.control.finish())
        self.assertTrue(await self.control.finish())
        self.stop.assert_called_once_with(self.bridge.path, CAPTURE)

    async def test_prestarted_capture_helper_timeout_reaps_child(self):
        popen = subprocess.Popen
        children = []

        def blocked(command, **kwargs):
            child = popen([command[0], "-c", "import time; time.sleep(60)"], **kwargs)
            children.append(child)
            return child

        self.bridge.find_ime_pid = lambda: 41
        with patch.object(dt, "STOP_TIMEOUT", 0.1), patch.object(dt.subprocess, "Popen", side_effect=blocked):
            check = dt._KeyboardStartCheck(self.bridge)
            with self.assertRaises(subprocess.TimeoutExpired):
                await check.read()
        self.assertIsNotNone(children[0].returncode)

    async def test_existing_or_unknown_capture_refuses_start(self):
        for active in ({CAPTURE}, OSError("unknown capture state")):
            self.read.side_effect = active if isinstance(active, Exception) else None
            self.read.return_value = active
            send = Mock()
            self.assertFalse(await self.control.begin(send, lambda: True))
            send.assert_not_called()
        self.stop.assert_not_called()

    async def test_cancel_before_send_has_no_side_effects(self):
        send = Mock()
        self.assertFalse(await self.control.begin(send, lambda: False))
        send.assert_not_called()
        self.assertTrue(await self.control.finish())
        self.stop.assert_not_called()

    async def test_cancel_after_pulse_still_binds_late_capture_for_cleanup(self):
        allowed = True

        def send():
            nonlocal allowed
            allowed = False
            return self.send()

        self.assertFalse(await self.control.begin(send, lambda: allowed))
        self.assertEqual(self.control.identity, CAPTURE)
        self.read.side_effect = None
        self.read.return_value = {CAPTURE}
        self.assertTrue(await self.control.finish())
        self.stop.assert_called_once()

    async def test_replacement_is_never_adopted_even_if_old_identity_reappears(self):
        await self.begin()
        self.read.return_value = {REPLACEMENT}
        self.assertFalse(await self.control.observe())
        self.read.return_value = {CAPTURE}
        self.assertFalse(await self.control.observe())
        self.assertTrue(await self.control.finish())
        self.stop.assert_not_called()

    async def test_empty_snapshot_is_rechecked_once_for_the_same_capture(self):
        await self.begin()
        self.read.reset_mock()
        self.read.side_effect = [set(), {CAPTURE}]
        self.assertTrue(await self.control.observe())
        self.assertEqual(self.read.await_count, 2)
        self.assertEqual(self.control.identity, CAPTURE)
        self.assertEqual(self.bridge.key_events, 2)
        self.stop.assert_not_called()

    async def test_ended_replaced_and_multiple_captures_are_distinguished(self):
        for replies, note in (([set(), set()], "已结束"),
                              ([set(), {REPLACEMENT}], "已被替换"),
                              ([{CAPTURE, REPLACEMENT}], "多个录音")):
            with self.subTest(note=note):
                self.control.identity = CAPTURE
                self.control._next_poll = 0
                self.read.reset_mock()
                self.read.side_effect = replies
                self.assertFalse(await self.control.observe())
                self.assertIn(note, self.control.error)
                self.assertEqual(self.read.await_count, len(replies))
                self.assertIsNone(self.control.identity)
        self.stop.assert_not_called()

    async def test_recheck_cannot_reclaim_a_capture_after_a_restart(self):
        await self.begin()
        async def restarted():
            self.bridge.session = object()
            return {CAPTURE}
        self.read.side_effect = restarted
        self.assertFalse(await self.control.observe())
        self.assertIsNone(self.control.identity)
        await self.control.finish()
        self.stop.assert_not_called()

    async def test_capture_recheck_is_bounded_and_never_sends_a_stop_on_timeout(self):
        await self.begin()
        self.control.EMPTY_RECHECK_TIMEOUT = .03
        async def stall_second_read():
            if self.read.await_count == 1:
                return set()
            await asyncio.Event().wait()
        self.read.reset_mock()
        self.read.side_effect = stall_second_read
        self.assertFalse(await asyncio.wait_for(self.control.observe(), .5))
        self.assertIsNone(self.control.identity)
        self.assertTrue(self.control.manual_finish)
        self.assertEqual(self.read.await_count, 2)
        self.assertFalse(await self.control.finish())
        self.stop.assert_not_called()

    async def test_process_restart_and_uncertain_metadata_abandon_stop(self):
        await self.begin()
        self.bridge.session = object()
        self.assertFalse(await self.control.finish())
        self.stop.assert_not_called()
        self.control._finish_task = None
        self.control.generation = self.bridge.session
        self.control.identity = CAPTURE
        self.read.side_effect = OSError("audio service unavailable")
        self.assertFalse(await self.control.observe())
        self.assertFalse(await self.control.finish())
        self.stop.assert_not_called()

    async def test_timeout_stays_unknown_and_is_not_retried(self):
        await self.begin()
        self.stop.side_effect = subprocess.TimeoutExpired(["helper"], dt.STOP_TIMEOUT)
        self.assertFalse(await self.control.finish())
        self.assertFalse(await self.control.finish())
        self.assertTrue(self.control.manual_finish)
        self.assertFalse(self.control.ready)
        self.stop.assert_called_once()

    async def test_capture_without_owned_key_ack_is_not_claimed(self):
        self.control.START_TIMEOUT = 0.01
        self.read.side_effect = None
        self.read.return_value = set()

        def no_ack():
            self.read.return_value = {CAPTURE}
            return True

        self.assertFalse(await self.control.begin(no_ack, lambda: True))
        self.assertIsNone(self.control.identity)
        self.assertFalse(await self.control.finish())
        self.stop.assert_not_called()

    async def test_cancellation_waits_for_the_stop_worker_before_returning(self):
        await self.begin()
        entered, release = asyncio.Event(), asyncio.Event()

        async def stop_worker(*args):
            entered.set()
            await release.wait()
            return "sent"

        # Replace the thread dispatch only for the stop operation, retaining the actual lifecycle.
        with patch.object(dt.asyncio, "to_thread", side_effect=stop_worker):
            task = asyncio.create_task(self.control.finish())
            await entered.wait()
            task.cancel()
            await asyncio.sleep(0)
            self.assertFalse(task.done())
            self.assertFalse(self.control.close())
            release.set()
            self.assertTrue(await task)
        self.assertTrue(self.control.close())


@unittest.skipUnless(sys.platform == "win32", "requires the Windows voice role")
class DoubaoToggleIntegrationTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from voice import ToggleSession, VoiceRole

        self.bridge = SimpleNamespace(ready=True, session=object(), pid=41, error="", marker=123,
                                      path=Path("DoubaoIME/ImeService.exe"), key_events=0)
        self.pulse = []

        def down(vk, **kwargs):
            self.pulse.append(("down", vk))
            self.bridge.key_events += 1
            return True

        for patcher in (
            patch("doubao.DoubaoBridge", return_value=self.bridge),
            patch("keys.key_is_down", return_value=False),
            patch("keys.key_down", side_effect=down),
            patch("keys.key_up", side_effect=lambda vk, **kw: self.pulse.append(("up", vk)) or True),
            patch.object(dt, "finish_capture", return_value="sent"),
        ):
            self.addCleanup(patcher.stop)
            value = patcher.start()
        self.stop = value
        self.role = VoiceRole(Mock(), voice_spec={"mode":"toggle", "key":"SPACE", "mods":["RALT"], "provider":"doubao"})
        self.control = self.role.voice.toggle
        self.control.generation = self.bridge.session
        self.control._read = AsyncMock(side_effect=[set(), {CAPTURE}])
        self.role.sink = SimpleNamespace(alive=True, decoder=Mock(), feed_adpcm=Mock(), tail_delay=lambda: 0)
        self.client = SimpleNamespace(is_connected=True, write_gatt_char=AsyncMock())
        self.session = ToggleSession(self.role, self.client, SimpleNamespace(properties=["write-without-response"]))

    async def start(self):
        self.session.status(bytes.fromhex("0b0100020300f70100"))
        self.session.status(bytes((4, 3, 2, 7)))
        self.session.status(bytes((0, 2)))
        await self.session.poll()
        self.session.status(bytes((4, 0, 2, 0)))
        self.session.audio(b"\x01")

    async def listening(self):
        await self.start()
        self.assertTrue(await self.session.start_task)
        self.control._read.side_effect = None
        self.control._read.return_value = {CAPTURE}
        await self.session.poll()

    async def test_two_presses_use_a_short_pulse_then_one_stop_rpc(self):
        await self.listening()
        self.assertEqual(self.pulse, [("down", 0xA5), ("down", 0x20), ("up", 0x20), ("up", 0xA5)])
        self.assertFalse(self.role.voice.down)
        self.session.status(bytes((4, 3, 2, 8)))
        self.session.status(bytes((0, 2)))
        await self.session.poll()
        await self.session.shutdown("stopped")
        self.stop.assert_called_once_with(self.bridge.path, CAPTURE)
        self.assertEqual(len(self.pulse), 4)
        self.assertFalse(self.role._active)

    def use_virtual_keyboard(self):
        from voice import VoiceKey

        keyboard = SimpleNamespace(ready=True, session=object(), pid=41, error="", pulse=Mock(),
                                   find_ime_pid=Mock(return_value=41), prepare=Mock(return_value=True))
        spec = {"mode": "toggle", "key": "RALT", "mods": [], "provider": "doubao-keyboard"}
        with patch("doubao_keyboard.DoubaoKeyboard", return_value=keyboard), \
                patch("doubao.DoubaoBridge", side_effect=AssertionError("legacy hook")), \
                patch.object(dt, "read_toggle_shortcut", return_value=spec), \
                patch.object(dt, "verify_stop_files", side_effect=AssertionError("legacy RPC")):
            self.role.voice_spec = spec
            self.role.voice = VoiceKey(spec)
            self.assertTrue(self.role.voice.prepare())
        self.session.key = self.role.voice
        self.control = self.role.voice.toggle
        self.control._read = AsyncMock(return_value={CAPTURE})
        self.helper = self.enter_helper_mock()
        return keyboard

    def enter_helper_mock(self):
        patcher = patch.object(dt.subprocess, "Popen")
        self.addCleanup(patcher.stop)
        helper = patcher.start().return_value.__enter__.return_value
        helper.returncode = 0
        helper.poll.return_value = 0
        helper.communicate.return_value = (b'{"captures":[]}', b'')
        return helper

    async def open_mapped_mic(self):
        self.session.status(bytes.fromhex("0b0100020300f70100"))
        self.session.button_press(2, None, mapping_epoch=self.role._mapping_epoch)
        await self.session.poll()
        self.session.status(b"\x04\x00\x02\x00")

    async def test_mapped_open_prepares_early_but_reads_fresh_capture_on_first_audio(self):
        keyboard = self.use_virtual_keyboard()
        looked_up = threading.Event()
        keyboard.find_ime_pid.side_effect = lambda: looked_up.set() or 41
        await self.open_mapped_mic()
        self.assertTrue(await asyncio.to_thread(looked_up.wait, 1))
        self.helper.communicate.assert_not_called()
        keyboard.pulse.assert_not_called()
        self.helper.communicate.return_value = (json.dumps({"captures": [CAPTURE]}).encode(), b"")
        self.session.audio(b"\x01")
        self.assertFalse(await self.session.start_task)
        self.helper.communicate.assert_called_once_with(b'{"pid": 41}', timeout=dt.STOP_TIMEOUT)
        keyboard.pulse.assert_not_called()
        self.assertFalse(self.control.manual_finish)

    async def test_cancel_before_audio_discards_slow_lookup_and_reaps_helper(self):
        keyboard = self.use_virtual_keyboard()
        entered, release, killed = threading.Event(), threading.Event(), threading.Event()

        def lookup():
            entered.set()
            release.wait(2)
            return 99

        keyboard.find_ime_pid.side_effect = lookup
        self.helper.poll.return_value = None
        self.helper.kill.side_effect = killed.set
        await self.open_mapped_mic()
        self.assertTrue(await asyncio.to_thread(entered.wait, 1))
        self.session.button_press(2, None)
        await self.session.poll()
        self.assertIsNone(self.session.start_check)
        release.set()
        self.assertTrue(await asyncio.to_thread(killed.wait, 1))
        keyboard.pulse.assert_not_called()
        self.assertEqual(keyboard.pid, 41)

    async def test_no_audio_timeout_does_not_dispatch_or_reuse_preparation(self):
        keyboard = self.use_virtual_keyboard()
        await self.open_mapped_mic()
        self.session.audio_due = 0
        await self.session.poll()
        self.assertTrue(self.session.reconnect)
        self.assertIsNone(self.session.start_check)
        keyboard.pulse.assert_not_called()

    async def test_failed_lookup_does_not_send_a_shortcut(self):
        keyboard = self.use_virtual_keyboard()
        keyboard.find_ime_pid.side_effect = OSError("lookup failed")
        await self.start()
        self.assertFalse(await self.session.start_task)
        self.assertIn("lookup failed", self.control.error)
        keyboard.pulse.assert_not_called()

    async def test_helper_replacement_during_preparation_blocks_dispatch(self):
        keyboard = self.use_virtual_keyboard()
        await self.open_mapped_mic()
        keyboard.session = object()
        self.session.audio(b"\x01")
        self.assertFalse(await self.session.start_task)
        keyboard.pulse.assert_not_called()

    async def test_keyboard_rechecks_process_immediately_before_start(self):
        from doubao_keyboard import DoubaoKeyboard

        keyboard = DoubaoKeyboard(space=False)
        keyboard.session = Mock()
        keyboard.session.poll.return_value = None
        keyboard._ready = True
        keyboard.pid = 41
        with patch.object(keyboard, "find_ime_pid", return_value=42), patch.object(keyboard, "close"):
            with self.assertRaises(RuntimeError):
                keyboard.pulse("start")
        keyboard.session.stdin.write.assert_not_called()

    async def test_new_doubao_uses_the_keyboard_once_per_remote_press(self):
        keyboard = self.use_virtual_keyboard()
        await self.listening()
        stages = [c.args[1] for c in self.role.on_event.call_args_list
                  if c.args[0] == "log" and " ms · " in c.args[1]]
        self.assertEqual([line.split(" · ")[1].split("，")[0] for line in stages],
                         ["开始接通遥控器音频", "语音键松开", "发起 MIC_OPEN",
                          "ATVV MIC_OPEN 写入完成", "收到续流首帧",
                          "已发送豆包启动快捷键", "已确认豆包录音"])
        def submit(action):
            self.assertEqual(action, "finish")
            self.control._read.return_value = set()
        keyboard.pulse.side_effect = submit
        self.session.status(bytes((4, 3, 2, 8)))
        self.session.status(bytes((0, 2)))
        await self.session.poll()
        await self.session.shutdown("stopped")
        self.assertEqual([entry.args for entry in keyboard.pulse.call_args_list], [("start",), ("finish",)])
        self.role.sink.feed_adpcm.assert_called_once()
        self.assertEqual(self.pulse, [])
        self.stop.assert_not_called()

    async def test_slow_capture_check_uses_current_audio_deadline(self):
        await self.listening()
        now = self.session.now()
        self.session.now = lambda: now
        self.session.audio_due = now + 1

        async def slow_check():
            nonlocal now
            now += 2
            return True

        self.control.observe = slow_check
        await self.session.poll()
        self.assertTrue(self.session.reconnect)
        self.session.status(bytes((0, 0)))
        await self.session.poll()
        self.stop.assert_called_once()

    async def test_new_doubao_does_not_toggle_a_replacement_capture(self):
        keyboard = self.use_virtual_keyboard()
        await self.listening()
        self.control._read.return_value = {(CAPTURE[0], "different capture", CAPTURE[2])}
        self.session.status(bytes((4, 3, 2, 8)))
        self.session.status(bytes((0, 2)))
        await self.session.poll()
        keyboard.pulse.assert_called_once_with("start")

    async def test_new_doubao_does_not_retry_an_unconfirmed_finish(self):
        keyboard = self.use_virtual_keyboard()
        keyboard.pulse.side_effect = [None, RuntimeError("The Doubao input field changed")]
        await self.listening()
        self.session.status(bytes((4, 3, 2, 8)))
        self.session.status(bytes((0, 2)))
        await self.session.poll()
        self.assertFalse(await self.control.finish())
        self.assertEqual([entry.args for entry in keyboard.pulse.call_args_list], [("start",), ("finish",)])
        self.assertIn("field changed", self.role.note)

    async def test_new_doubao_reports_when_the_capture_does_not_stop(self):
        keyboard = self.use_virtual_keyboard()
        await self.listening()
        with patch.object(dt, "STOP_TIMEOUT", 0):
            self.assertFalse(await self.control.finish())
        self.assertTrue(self.control.manual_finish)
        self.assertEqual([entry.args for entry in keyboard.pulse.call_args_list], [("start",), ("finish",)])

    async def test_keyboard_helper_exit_recovers_only_reported_keys(self):
        import io
        from queue import Queue
        from doubao_keyboard import DoubaoKeyboard

        keyboard = DoubaoKeyboard(space=True)
        keyboard._collect_output(io.StringIO("keys:ralt-space\n"), Queue())
        pressed = {0xA5, 0x20, 0xA2}
        with patch("keys.key_is_down", side_effect=lambda vk: vk in pressed), \
                patch("keys.key_up", side_effect=pressed.discard), patch("doubao_keyboard.time.sleep"):
            keyboard.close()
        self.assertEqual(pressed, {0xA2})
        self.assertEqual(keyboard._held, ())

    async def test_actual_modifier_only_shortcut_does_not_send_a_cancelling_space(self):
        from voice import VoiceKey

        key = VoiceKey({"mode": "toggle", "key": "RALT", "mods": [], "provider": "doubao"})
        key.toggle.generation = self.bridge.session
        self.assertTrue(key.ok)
        self.assertTrue(key.pulse_doubao())
        self.assertEqual(self.pulse, [("down", 0xA5), ("up", 0xA5)])

    async def test_mismatched_native_shortcut_refuses_preparation_before_hooking(self):
        with patch.object(dt, "read_toggle_shortcut", return_value={"key": "RALT", "mods": []}), \
                patch.object(self.bridge, "prepare", create=True) as prepare:
            self.assertFalse(self.role.voice.prepare())
        prepare.assert_not_called()
        self.assertFalse(self.role.voice.ready)
        self.assertIn("RALT", self.role.voice.error)

    async def test_modifier_only_shortcut_can_bind_and_finish_without_any_space_event(self):
        from voice import VoiceKey

        spec = {"mode": "toggle", "key": "RALT", "mods": [], "provider": "doubao"}
        self.role.voice_spec = spec
        self.role.voice = VoiceKey(spec)
        self.control = self.role.voice.toggle
        self.control.generation = self.bridge.session
        self.control._read = AsyncMock(side_effect=[set(), {CAPTURE}])
        self.session.key = self.role.voice
        await self.listening()
        self.session.status(bytes((4, 3, 2, 8)))
        self.session.status(bytes((0, 2)))
        await self.session.poll()
        self.assertEqual(self.pulse, [("down", 0xA5), ("up", 0xA5)])
        self.stop.assert_called_once()

    async def test_native_shortcut_endpoint_only_reads_settings(self):
        from app_http import Handler

        handler = object.__new__(Handler)
        handler.path = "/api/doubao-shortcut"
        handler._guard = lambda: True
        handler._json = lambda value: value
        native = {"mode": "toggle", "key": "RALT", "mods": [], "provider": "doubao"}
        with patch("app_http.load_config", return_value={}), \
                patch.object(dt, "read_toggle_shortcut", return_value=native) as read:
            self.assertEqual(handler._do_GET(), {"ok": True, "voice": native})
        read.assert_called_once_with()

    async def test_partial_key_release_is_retried_during_normal_completion(self):
        attempts = 0

        def up(vk, **kwargs):
            nonlocal attempts
            if vk == 0x20:
                attempts += 1
                return attempts > 1
            return True

        with patch("keys.key_up", side_effect=up):
            await self.start()
            self.assertFalse(await self.session.start_task)
            self.assertEqual(self.role.voice._pulse_keys, [0x20])
            self.control._read.side_effect = None
            self.control._read.return_value = {CAPTURE}
            await self.session.poll()
            self.session.status(bytes((0, 0)))
            await self.session.poll()
        self.assertEqual(attempts, 2)
        self.assertEqual(self.role.voice._pulse_keys, [])
        self.stop.assert_called_once()
        self.assertFalse(self.role._active)

    async def test_idle_retries_residual_keys_before_preparing_another_dictation(self):
        self.role.voice._pulse_keys = [0x20]
        self.assertFalse(self.role.voice.ready)
        with patch.object(self.role.voice, "prepare", return_value=True) as prepare:
            await self.role._prepare_voice_key()
        self.assertEqual(self.role.voice._pulse_keys, [])
        prepare.assert_called_once()

    async def test_second_press_during_startup_still_finishes_the_late_capture(self):
        gate = asyncio.Event()
        reads = 0

        async def read():
            nonlocal reads
            reads += 1
            if reads == 1:
                return set()
            if reads == 2:
                await gate.wait()
            return {CAPTURE}

        self.control._read.side_effect = read
        await self.start()
        while not self.pulse:
            await asyncio.sleep(0)
        self.session.status(bytes((4, 3, 2, 8)))
        self.session.status(bytes((0, 2)))
        gate.set()
        await self.session.poll()
        self.stop.assert_called_once()
        self.assertFalse(self.role._active)

    async def test_disconnect_waits_for_audio_tail_and_finishes_once(self):
        await self.listening()
        self.role.sink.tail_delay = lambda: 0.02
        self.client.is_connected = False
        await self.session.shutdown("disconnect")
        await self.session.shutdown("disconnect")
        self.stop.assert_called_once()
        self.assertFalse(self.role._active)

    async def test_ended_capture_closes_remote_without_stopping_replacement(self):
        await self.listening()
        self.control._next_poll = 0
        self.control._read.return_value = {REPLACEMENT}
        await self.session.poll()
        self.session.status(bytes((0, 0)))
        await self.session.poll()
        self.assertFalse(self.role._active)
        self.stop.assert_not_called()

    async def test_toggle_survives_one_missing_snapshot_without_a_second_shortcut(self):
        keyboard = self.use_virtual_keyboard()
        await self.listening()
        self.control._next_poll = 0
        self.control._read.side_effect = [set(), {CAPTURE}]
        await self.session.poll()
        self.assertEqual(self.session.phase, "streaming")
        self.assertEqual(self.client.write_gatt_char.await_count, 1)
        keyboard.pulse.assert_called_once_with("start")
