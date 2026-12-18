import asyncio
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

if sys.platform != "win32":
    raise unittest.SkipTest("requires the Windows Bleak backend")

from bleak import BleakClient, BleakScanner
from bleak.backends.device import BLEDevice
from bleak.backends.winrt import client as winrt
from winrt.windows.devices import bluetooth
from winrt.windows.devices.bluetooth import BluetoothConnectionStatus as Link

from voice import ToggleSession, VoiceRole


class VoiceReconnectTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.ready = asyncio.Queue()
        self.events = []
        self.role = VoiceRole(self.on_event, addr="00:11:22:33:44:55",
                              voice_spec={"key": ""})
        self.remote = BLEDevice(self.role.addr, "Test Remote", None)
        self.device = Mock(connection_status=Link.CONNECTED)
        self.lookup = AsyncMock(return_value=self.device)
        self.start_patch(patch.object(bluetooth, "BluetoothLEDevice", SimpleNamespace(
            from_bluetooth_address_async=self.lookup)))
        self.requester = Mock()
        self.session = Mock(session_status=winrt.GattSessionStatus.ACTIVE)
        self.service = SimpleNamespace(
            uuid="ab5e0001",
            characteristics=[SimpleNamespace(uuid="ab5e0003"),
                             SimpleNamespace(uuid="ab5e0004")],
            obj=Mock(),
        )
        self.start_patch(patch.object(winrt.BleakClientWinRT, "_create_requester",
                                      return_value=self.requester))
        self.start_patch(patch.object(winrt, "GattSession", SimpleNamespace(
            from_device_id_async=AsyncMock(return_value=self.session))))
        self.discover = self.start_patch(patch.object(winrt.BleakClientWinRT,
                                                     "_get_services",
                                                     return_value=[self.service]))
        self.notify = self.start_patch(patch.object(BleakClient, "start_notify"))
        self.scan = self.start_patch(patch.object(BleakScanner, "find_device_by_address",
                                                  return_value=self.remote))

    def start_patch(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    def on_event(self, kind, payload):
        self.events.append((kind, payload))
        if kind == "log" and "语音：就绪" in payload:
            self.ready.put_nowait(None)

    async def stop_role(self, task):
        self.role.stop()
        await asyncio.wait_for(task, 2)

    def launch(self):
        task = asyncio.create_task(self.role._loop_sessions())
        self.addAsyncCleanup(self.stop_role, task)
        return task

    async def until(self, condition):
        async def wait():
            while not condition():
                await asyncio.sleep(0.005)
        await asyncio.wait_for(wait(), 2)

    def change_link(self, status, device=None):
        device = device or self.device
        device.connection_status = status
        device.add_connection_status_changed.call_args.args[0](device, None)

    async def test_offline_start_waits_for_windows_without_hid_or_scan(self):
        self.device.connection_status = Link.DISCONNECTED
        self.launch()
        await self.until(lambda: self.device.add_connection_status_changed.called)
        self.change_link(Link.DISCONNECTED)
        await asyncio.sleep(.05)
        self.scan.assert_not_called()
        winrt.BleakClientWinRT._create_requester.assert_not_awaited()
        self.notify.assert_not_awaited()
        self.assertFalse(self.role.connected)
        await asyncio.to_thread(self.change_link, Link.CONNECTED)
        await asyncio.wait_for(self.ready.get(), 2)
        self.change_link(Link.CONNECTED)
        await asyncio.sleep(.05)
        self.discover.assert_awaited_once()
        self.assertEqual(self.discover.await_args.kwargs["cache_mode"],
                         winrt.BluetoothCacheMode.CACHED)
        self.assertEqual([str(u) for u in self.role._client._backend._requested_services],
                         ["ab5e0001-5a21-4f05-bc7d-af01f617b664"])
        self.scan.assert_not_called()

    async def test_subscribe_before_reading_initial_connection(self):
        self.device.connection_status = Link.DISCONNECTED

        def subscribe(callback):
            self.device.connection_status = Link.CONNECTED
            callback(self.device, None)
            return 0

        self.device.add_connection_status_changed.side_effect = subscribe
        task = self.launch()
        await asyncio.wait_for(self.ready.get(), 2)
        await self.stop_role(task)
        self.device.remove_connection_status_changed.assert_called_once_with(0)
        self.device.close.assert_called_once()
        self.discover.assert_awaited_once()

    async def test_offline_stop_and_address_switch_ignore_stale_events(self):
        self.role.set_addr("")
        task = self.launch()
        await self.until(lambda: bool(self.events))
        self.lookup.assert_not_awaited()
        self.device.connection_status = Link.DISCONNECTED
        self.role.set_addr(self.remote.address)
        await self.until(lambda: self.device.add_connection_status_changed.called)
        self.role.set_voice_spec({"mode": "tap", "key": ""})
        await self.until(lambda: self.role.voice.spec.get("mode") == "tap")
        other = Mock(connection_status=Link.DISCONNECTED)
        self.lookup.return_value = other
        self.role.set_addr("11:22:33:44:55:66")
        await self.until(lambda: other.add_connection_status_changed.called)
        self.device.remove_connection_status_changed.assert_called_once()
        self.device.close.assert_called_once()
        self.change_link(Link.CONNECTED)
        await asyncio.sleep(.05)
        await self.stop_role(task)
        other.remove_connection_status_changed.assert_called_once()
        other.close.assert_called_once()
        self.scan.assert_not_called()
        self.discover.assert_not_awaited()

    async def test_drop_while_discovering_cancels_before_next_wake(self):
        cancelled = asyncio.Event()

        async def slow(**kwargs):
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        self.discover.side_effect = slow
        self.launch()
        await self.until(lambda: self.discover.await_count == 1)
        self.change_link(Link.DISCONNECTED)
        await asyncio.wait_for(cancelled.wait(), 1)
        await self.until(lambda: self.session.close.called)
        self.requester.close.assert_called_once()
        self.discover.side_effect = None
        self.discover.assert_awaited_once()
        self.scan.assert_not_called()
        self.change_link(Link.CONNECTED)
        await asyncio.wait_for(self.ready.get(), 2)
        self.assertEqual(self.discover.await_count, 2)

    async def test_windows_disconnect_without_bleak_callback_releases_held_key(self):
        self.launch()
        await asyncio.wait_for(self.ready.get(), 2)
        old_status = self.notify.await_args.args[1]
        old_status(None, b"\x04")
        self.assertTrue(self.role._active)
        self.change_link(Link.DISCONNECTED)
        await self.until(lambda: self.session.close.called)
        self.assertFalse(self.role.connected)
        self.assertFalse(self.role._active)
        self.assertEqual([p["down"] for k, p in self.events if k == "key"], [True, False])
        old_status(None, b"\x04")
        self.assertFalse(self.role._active)
        self.discover.assert_awaited_once()
        self.change_link(Link.CONNECTED)
        await asyncio.wait_for(self.ready.get(), 2)
        self.assertEqual(self.discover.await_count, 2)
        self.scan.assert_not_called()

    async def test_stop_while_subscribing_releases_client(self):
        async def wait(*args):
            await asyncio.Event().wait()
        self.notify.side_effect = wait
        task = self.launch()
        await self.until(lambda: self.notify.await_count == 1)
        await self.stop_role(task)
        self.service.obj.close.assert_called_once()
        self.session.close.assert_called_once()
        self.assertFalse(self.role.connected)
        self.device.close.assert_called_once()

    async def test_stalled_subscription_times_out_and_retries_while_online(self):
        async def stall_once(*args):
            if self.notify.await_count == 1:
                await asyncio.Event().wait()
        self.notify.side_effect = stall_once
        self.role.SETUP_TIMEOUT = .2
        self.launch()
        await asyncio.wait_for(self.ready.get(), 2)
        self.assertEqual(self.discover.await_count, 2)
        self.assertEqual(self.discover.await_args.kwargs["cache_mode"],
                         winrt.BluetoothCacheMode.UNCACHED)
        self.service.obj.close.assert_called_once()
        self.scan.assert_not_called()

    async def test_address_change_cancels_setup_before_switching(self):
        async def stall(*args):
            await asyncio.Event().wait()
        self.notify.side_effect = stall
        self.launch()
        await self.until(lambda: self.notify.await_count == 1)
        other = Mock(connection_status=Link.DISCONNECTED)
        self.lookup.return_value = other
        self.role.set_addr("11:22:33:44:55:66")
        await self.until(lambda: other.add_connection_status_changed.called)
        self.session.close.assert_called_once()
        self.device.close.assert_called_once()
        self.notify.side_effect = None
        self.change_link(Link.CONNECTED, other)
        await asyncio.wait_for(self.ready.get(), 2)
        self.assertEqual(self.role._client.address, "11:22:33:44:55:66")

    def toggle_notify(self, uuid):
        return next(call.args[1] for call in reversed(self.notify.await_args_list)
                    if call.args[0].uuid == uuid)

    async def test_silent_stream_reconnects_and_transfers_only_the_new_tap(self):
        self.role.set_voice_spec({"mode": "toggle", "key": "RALT"})
        self.service.characteristics.append(SimpleNamespace(
            uuid="ab5e0002", properties=["write-without-response"]))
        self.role.sink = SimpleNamespace(
            alive=True, reset=Mock(), decoder=Mock(), feed_adpcm=Mock(), tail_delay=lambda: 0)
        tap = self.start_patch(patch("voice.VoiceKey.tap", return_value=True))
        opens = []

        async def write(_, data, **kwargs):
            status = self.toggle_notify("ab5e0004")
            if data == ToggleSession.CAPS:
                status(None, bytes.fromhex("0b0100020300f70100"))
            elif data == b"\x0c\x00":
                opens.append(self.discover.await_count)
                status(None, b"\x04\x00\x02\x00")
                if len(opens) == 1:
                    self.role._toggle.audio_due = 0
                else:
                    self.toggle_notify("ab5e0003")(None, bytearray(128))
            elif data[0] == 0x0D:
                status(None, b"\x00\x00")
                if self.discover.await_count == 1:
                    status(None, b"\x04\x03\x02\x0d")
                    status(None, b"\x00\x02")
                    self.toggle_notify("ab5e0003")(None, bytearray(128))
                    tap.assert_not_called()

        self.start_patch(patch.object(BleakClient, "write_gatt_char", side_effect=write))
        self.launch()
        await self.until(lambda: self.role.connected)
        old_status = self.toggle_notify("ab5e0004")
        old_status(None, b"\x04\x03\x02\x0b")
        old_status(None, b"\x00\x02")
        await self.until(lambda: tap.call_count == 1)
        self.assertEqual(opens, [1, 2])
        self.assertEqual(self.role.sessions, 2)
        self.role.sink.feed_adpcm.assert_called_once()
        old_status(None, b"\x04\x03\x02\x0e")
        self.assertTrue(self.role._active)
        self.toggle_notify("ab5e0004")(None, b"\x04\x03\x02\x0e")
        await self.until(lambda: not self.role._active)
        self.assertEqual(tap.call_count, 2)
        self.assertEqual(self.discover.await_count, 2)

    async def test_toggle_captures_a_tap_while_audio_notifications_are_enabled(self):
        self.role.set_voice_spec({"mode": "toggle", "key": "RALT"})
        self.service.characteristics.append(SimpleNamespace(
            uuid="ab5e0002", properties=["write-without-response"]))
        self.role.sink = SimpleNamespace(
            alive=True, reset=Mock(), decoder=Mock(), feed_adpcm=Mock(), tail_delay=lambda: 0)
        tap = self.start_patch(patch("voice.VoiceKey.tap", return_value=True))
        calls = []
        async def notify(characteristic, callback):
            calls.append(characteristic.uuid)
            if characteristic.uuid == "ab5e0003" and "ab5e0004" in calls:
                status = self.toggle_notify("ab5e0004")
                status(None, b"\x04\x03\x02\x01")
                status(None, b"\x00\x02")

        async def write(_, data, **kwargs):
            calls.append(data)
            if data == ToggleSession.CAPS:
                self.toggle_notify("ab5e0004")(None, bytes.fromhex("0b0100020300f70100"))
            elif data == b"\x0d\x00":
                self.toggle_notify("ab5e0004")(None, b"\x00\x00")
        self.notify.side_effect = notify
        self.start_patch(patch.object(BleakClient, "write_gatt_char", side_effect=write))
        self.launch()
        await self.until(lambda: self.role.connected)
        self.assertEqual(calls[:2], ["ab5e0004", "ab5e0003"])
        await self.until(lambda: len(calls) == 4)
        self.assertEqual(calls[2:], [ToggleSession.CAPS, b"\x0c\x00"])
        tap.assert_not_called()

    async def test_mapped_key_wakes_remote_once_and_never_replays_on_retry(self):
        self.device.connection_status = Link.DISCONNECTED
        self.role.set_voice_spec({"mode": "toggle", "key": "RALT"})
        self.service.characteristics.append(SimpleNamespace(
            uuid="ab5e0002", properties=["write-without-response"]))
        self.role.sink = SimpleNamespace(
            alive=True, reset=Mock(), decoder=Mock(), feed_adpcm=Mock(), tail_delay=lambda: 0)
        tap = self.start_patch(patch("voice.VoiceKey.tap", return_value=True))
        writes = []

        async def write(_, data, **kwargs):
            writes.append(data)
            status = self.toggle_notify("ab5e0004")
            if data == ToggleSession.CAPS:
                if len(writes) == 1:
                    raise OSError("setup failed")
                status(None, bytes.fromhex("0b0100020300f70100"))
            elif data == b"\x0d\x00":
                status(None, b"\x00\x00")

        self.start_patch(patch.object(BleakClient, "write_gatt_char", side_effect=write))
        self.launch()
        await self.until(lambda: self.device.add_connection_status_changed.called)
        await asyncio.to_thread(self.role.request_toggle)
        await self.until(lambda: self.role._waiting_toggle is not None)
        self.change_link(Link.CONNECTED)
        await self.until(lambda: self.role.connected)
        self.assertEqual(writes, [ToggleSession.CAPS] * 2)

        self.change_link(Link.DISCONNECTED)
        await self.until(lambda: not self.role.connected)
        await self.until(lambda: sum(k == "log" and "Windows" in p and "等待" in p
                                     for k, p in self.events) >= 2)
        self.role.request_toggle()
        self.role.request_toggle()
        await asyncio.sleep(0)
        self.assertIsNone(self.role._waiting_toggle)
        self.role.request_toggle()
        await self.until(lambda: self.role._waiting_toggle is not None)
        self.change_link(Link.CONNECTED)
        await self.until(lambda: len(writes) >= 4)
        self.assertEqual(writes[2:], [ToggleSession.CAPS, b"\x0c\x00"])
        tap.assert_not_called()

    async def test_idle_sleep_then_release_before_caps_recovers_one_tap(self):
        self.role.set_voice_spec({"mode": "toggle", "key": "RALT"})
        self.service.characteristics.append(SimpleNamespace(
            uuid="ab5e0002", properties=["write-without-response"]))
        self.role.sink = SimpleNamespace(
            alive=True, reset=Mock(), decoder=Mock(), feed_adpcm=Mock(), tail_delay=lambda: 0)
        self.role.WAKE_MIN_OFFLINE = .04
        tap = self.start_patch(patch("voice.VoiceKey.tap", return_value=True))
        opens = []

        async def write(_, data, **kwargs):
            status = self.toggle_notify("ab5e0004")
            if data == ToggleSession.CAPS:
                # The capture at 17:38:23 contained a release, but no matching START.
                status(None, b"\x00\x02")
                status(None, bytes.fromhex("0b0100020300f70100"))
            elif data == b"\x0c\x00":
                opens.append(self.discover.await_count)
                status(None, b"\x04\x00\x02\x00")
                self.toggle_notify("ab5e0003")(None, bytearray(128))
            elif data[0] == 0x0D:
                status(None, b"\x00\x00")

        self.start_patch(patch.object(BleakClient, "write_gatt_char", side_effect=write))
        self.launch()
        await self.until(lambda: self.role.connected)
        self.assertEqual(opens, [])  # Already online at startup.
        self.role._toggle.last_signal -= 60  # Idle for a minute before sleep.

        async def sleep_and_wake():
            before = len(self.events)
            self.change_link(Link.DISCONNECTED)
            await self.until(lambda: any(k == "log" and "Windows" in p
                                        for k, p in self.events[before:]))
            await asyncio.sleep(.08)
            self.change_link(Link.CONNECTED)
            await self.until(lambda: self.role.connected)

        await sleep_and_wake()
        await self.until(lambda: self.role._active)
        self.assertEqual(opens, [2])
        tap.assert_called_once()
        self.toggle_notify("ab5e0004")(None, b"\x00\x02")
        await sleep_and_wake()  # A lost recording cannot authorize a new one.
        self.assertEqual(opens, [2])
        self.assertFalse(self.role._active)
        self.assertEqual(tap.call_count, 2)

    async def test_quick_drop_recent_release_and_setup_retry_cannot_recover_a_release(self):
        self.role.set_voice_spec({"mode": "toggle", "key": "RALT"})
        self.service.characteristics.append(SimpleNamespace(
            uuid="ab5e0002", properties=["write-without-response"]))
        self.role.sink = SimpleNamespace(
            alive=True, reset=Mock(), decoder=Mock(), feed_adpcm=Mock(), tail_delay=lambda: 0)
        tap = self.start_patch(patch("voice.VoiceKey.tap", return_value=True))
        deadlines = []
        writes = []

        async def write(_, data, **kwargs):
            writes.append(data)
            if data == ToggleSession.CAPS:
                deadlines.append(self.role._toggle.wake_deadline)
                status = self.toggle_notify("ab5e0004")
                status(None, b"\x00\x02")
                if len(deadlines) == 4:
                    raise OSError("First cached setup failed")
                status(None, bytes.fromhex("0b0100020300f70100"))

        self.start_patch(patch.object(BleakClient, "write_gatt_char", side_effect=write))
        self.launch()
        await self.until(lambda: self.role.connected)
        for idle, min_offline in ((True, 60), (False, 0), (True, 0)):
            if idle:
                self.role._toggle.last_signal -= 60
            self.role.WAKE_MIN_OFFLINE = min_offline
            before = len(self.events)
            self.change_link(Link.DISCONNECTED)
            await self.until(lambda: any(k == "log" and "Windows" in p
                                        for k, p in self.events[before:]))
            self.change_link(Link.CONNECTED)
            await self.until(lambda: self.role.connected)
        self.assertEqual([bool(t) for t in deadlines], [False, False, False, True, False])
        self.assertEqual(writes, [ToggleSession.CAPS] * 5)
        self.assertFalse(self.role._active)
        tap.assert_not_called()

    async def test_toggle_invalid_cached_control_requires_fresh_caps(self):
        self.role.set_voice_spec({"mode": "toggle", "key": "RALT"})
        ctl = SimpleNamespace(uuid="ab5e0002", properties=[])
        self.service.characteristics.append(ctl)

        async def discover(**kwargs):
            if kwargs["cache_mode"] == winrt.BluetoothCacheMode.UNCACHED:
                ctl.properties = ["write-without-response"]
            return [self.service]

        self.discover.side_effect = discover
        sent = asyncio.Event()

        async def write(*args, **kwargs):
            sent.set()

        self.start_patch(patch.object(BleakClient, "write_gatt_char", side_effect=write))
        self.launch()
        await asyncio.wait_for(sent.wait(), 2)
        self.assertEqual(self.discover.await_count, 2)
        self.assertFalse(self.role.connected)
        self.assertTrue(self.ready.empty())
        self.toggle_notify("ab5e0004")(None, bytes.fromhex("0b0100020300f70100"))
        await self.until(lambda: self.role.connected)
        self.assertFalse(self.ready.empty())

    async def test_toggle_missing_caps_retries_without_marking_ready(self):
        self.role.set_voice_spec({"mode": "toggle", "key": "RALT"})
        self.service.characteristics.append(SimpleNamespace(
            uuid="ab5e0002", properties=["write-without-response"]))
        self.start_patch(patch.object(ToggleSession, "AUDIO_TIMEOUT", .05))

        async def write(*args, **kwargs):
            if self.discover.await_count == 2:
                self.toggle_notify("ab5e0004")(None, bytes.fromhex("0b0100020300f70100"))

        self.start_patch(patch.object(BleakClient, "write_gatt_char", side_effect=write))
        self.launch()
        await self.until(lambda: self.role.connected)
        self.assertEqual(self.discover.await_count, 2)
        self.assertEqual(self.ready.qsize(), 1)
        self.assertEqual(sum(p["connected"] for k, p in self.events if k == "status"), 1)

    async def test_unavailable_monitor_recovers_on_new_address_without_gatt(self):
        other = Mock(connection_status=Link.CONNECTED)
        self.device.add_connection_status_changed.side_effect = OSError("radio unavailable")
        self.lookup.side_effect = [None, self.device, other]
        self.launch()
        await self.until(lambda: self.lookup.await_count == 1 and self.events)
        self.role.set_addr("11:22:33:44:55:66")
        await self.until(lambda: self.device.close.called)
        self.discover.assert_not_awaited()
        self.scan.assert_not_called()
        self.role.set_addr("22:33:44:55:66:77")
        await asyncio.wait_for(self.ready.get(), 2)
        self.assertEqual(self.lookup.await_count, 3)

    async def test_reconnect_after_winrt_disconnect(self):
        task = asyncio.create_task(self.role._loop_sessions())
        self.addAsyncCleanup(self.stop_role, task)
        await asyncio.wait_for(self.ready.get(), 2)
        voice_status = self.notify.await_args.args[1]
        voice_status(None, bytearray(b"\x04"))
        await asyncio.sleep(0)
        self.assertTrue(self.role._active)

        first_session, first_requester = self.session, self.requester
        self.session = Mock(session_status=winrt.GattSessionStatus.ACTIVE)
        winrt.GattSession.from_device_id_async.return_value = self.session
        self.requester = Mock()
        winrt.BleakClientWinRT._create_requester.return_value = self.requester
        base_service = SimpleNamespace(uuid="00001800", characteristics=[], obj=Mock())

        async def rediscover_services(**_):
            first_session.close.assert_called_once()
            first_requester.close.assert_called_once()
            self.service.obj.close.assert_called_once()
            if self.discover.await_count == 2:
                return [base_service]
            base_service.obj.close.assert_called_once()
            return [self.service]

        self.discover.side_effect = rediscover_services
        handler = first_session.add_session_status_changed.call_args.args[0]
        first_session.session_status = winrt.GattSessionStatus.CLOSED
        handler(first_session, SimpleNamespace(status=winrt.GattSessionStatus.CLOSED,
                                               error=winrt.BluetoothError.SUCCESS))

        await asyncio.wait_for(self.ready.get(), 2)
        self.assertTrue(self.role.connected)
        self.assertEqual(self.notify.await_count, 4)
        self.assertEqual(self.discover.await_args.kwargs["cache_mode"],
                         winrt.BluetoothCacheMode.UNCACHED)
        self.assertIsNone(self.role._client._backend._requested_services)
        self.assertEqual([p["down"] for kind, p in self.events if kind == "key"],
                         [True, False])
        voice_status(None, bytearray(b"\x04"))  # 已断开的订阅还有排队中的通知
        await asyncio.sleep(0)
        self.assertFalse(self.role._active)

        voice_audio = self.notify.await_args_list[-2].args[1]
        voice_status = self.notify.await_args.args[1]
        voice_status(None, bytearray(b"\x04"))
        await asyncio.sleep(0)
        voice_audio(None, bytearray(128))
        self.assertTrue(self.role._active)
        self.assertEqual(self.role.frames, 1)

    async def test_online_recovery_is_bounded_without_scanning_or_resetting_radio(self):
        self.role.set_voice_spec({"key": "", "auto_unstick": True})
        get_radios = AsyncMock(return_value=[])
        self.start_patch(patch("winrt.windows.devices.radios.Radio",
                               SimpleNamespace(get_radios_async=get_radios)))
        self.role.ONLINE_RETRIES = (0, .08)
        create_requester = winrt.BleakClientWinRT._create_requester
        create_requester.side_effect = OSError("test connection failed")
        self.launch()
        await self.until(lambda: create_requester.await_count == 2)
        for _ in range(15):
            self.change_link(Link.CONNECTED)
            await asyncio.sleep(.015)
        self.assertEqual(create_requester.await_count, 3)
        create_requester.side_effect = None
        # 两次系统事件之间不给 asyncio 主循环运行机会，仍要重置重试次数。
        self.change_link(Link.DISCONNECTED)
        self.change_link(Link.CONNECTED)
        await asyncio.wait_for(self.ready.get(), 2)
        self.assertTrue(self.role.connected)
        self.scan.assert_not_called()
        self.assertEqual(create_requester.await_count, 4)
        get_radios.assert_not_awaited()

    async def test_slow_discovery_does_not_start_second_connection(self):
        async def slow_discovery(**_):
            await asyncio.sleep(3.2)
            return [self.service]

        self.discover.side_effect = slow_discovery
        task = asyncio.create_task(self.role._loop_sessions())
        self.addAsyncCleanup(self.stop_role, task)

        await asyncio.wait_for(self.ready.get(), 8)
        self.scan.assert_not_called()
        self.discover.assert_awaited_once()

    async def test_retry_after_notification_setup_fails(self):
        async def fail_once(_characteristic, _callback):
            if self.notify.await_count == 2:
                raise OSError("test status subscription failed")

        self.notify.side_effect = fail_once
        task = asyncio.create_task(self.role._loop_sessions())
        self.addAsyncCleanup(self.stop_role, task)

        await asyncio.wait_for(self.ready.get(), 2)
        self.service.obj.close.assert_called_once()
        self.assertEqual(self.discover.await_args.kwargs["cache_mode"],
                         winrt.BluetoothCacheMode.UNCACHED)
        self.assertEqual(sum(p["connected"] for k, p in self.events if k == "status"), 1)

    async def test_toggle_hot_update_finishes_with_old_shortcut_before_reconnect(self):
        self.service.characteristics.append(SimpleNamespace(
            uuid="ab5e0002", properties=["write-without-response"],
        ))
        self.role.sink = SimpleNamespace(
            alive=True, reset=Mock(), decoder=Mock(), feed_adpcm=Mock(),
            tail_delay=Mock(return_value=0),
        )
        self.role.set_voice_spec({"mode": "toggle", "key": "RALT"})
        tap = self.start_patch(patch("voice.VoiceKey.tap", autospec=True, return_value=True))
        open_requested = asyncio.Event()

        async def write(_characteristic, data, **_):
            if data == ToggleSession.CAPS:
                notify_status = self.toggle_notify("ab5e0004")
                notify_status(None, b"\x04\x03\x02\x07")
                notify_status(None, bytes.fromhex("0b0100020300f70100"))
            elif data == b"\x0c\x00":
                open_requested.set()
            elif data == b"\x0d\x00":
                self.toggle_notify("ab5e0004")(None, b"\x00\x00")

        writes = self.start_patch(patch.object(BleakClient, "write_gatt_char", side_effect=write))

        async def discover(**_):
            if self.discover.await_count == 2:
                self.service.obj.close.assert_called_once()
            return [self.service]

        self.discover.side_effect = discover
        task = asyncio.create_task(self.role._loop_sessions())
        self.addAsyncCleanup(self.stop_role, task)
        await asyncio.wait_for(self.ready.get(), 2)
        old_notify = self.toggle_notify("ab5e0004")
        old_notify(None, b"\x00\x02")
        await asyncio.wait_for(open_requested.wait(), 2)
        old_notify(None, b"\x04\x00\x02\x00")
        self.toggle_notify("ab5e0003")(None, bytearray(128))
        self.role.set_voice_spec({"mode": "toggle", "key": "RALT"})
        await asyncio.sleep(0.2)
        self.assertTrue(self.role._active)
        self.discover.assert_awaited_once()

        self.role.set_voice_spec({"mode": "hold", "key": "RCTRL"})
        await asyncio.wait_for(self.ready.get(), 2)
        self.assertEqual([c.args[0].label for c in tap.call_args_list], ["RALT", "RALT"])
        self.assertEqual([c.args[1] for c in writes.await_args_list], [
            b"\x0a\x01\x00\x00\x03\x03", b"\x0c\x00", b"\x0d\x00", b"\x0a\x00\x04\x00\x01",
        ])
        self.assertEqual(self.role.voice.label, "RCTRL")
        old_notify(None, b"\x04\x03\x02\x08")
        self.assertFalse(self.role._active)
