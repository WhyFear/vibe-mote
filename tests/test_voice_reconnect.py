import asyncio
import sys
import unittest
from itertools import count
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

if sys.platform != "win32":
    raise unittest.SkipTest("requires the Windows Bleak backend")

from bleak import BleakClient, BleakScanner
from bleak.backends.device import BLEDevice
from bleak.backends.winrt import client as winrt

from voice import ToggleSession, VoiceRole


class VoiceReconnectTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.ready = asyncio.Queue()
        self.events = []
        self.role = VoiceRole(self.on_event, addr="00:11:22:33:44:55",
                              voice_spec={"key": ""})
        self.remote = BLEDevice(self.role.addr, "Test Remote", None)
        self.role._device_with_details = AsyncMock(return_value=self.remote)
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
                self.role.poke()
                return [base_service]
            base_service.obj.close.assert_called_once()
            return [self.service]

        self.discover.side_effect = rediscover_services
        handler = first_session.add_session_status_changed.call_args.args[0]
        first_session.session_status = winrt.GattSessionStatus.CLOSED
        handler(first_session, SimpleNamespace(status=winrt.GattSessionStatus.CLOSED,
                                               error=winrt.BluetoothError.SUCCESS))
        self.role.poke()

        await asyncio.wait_for(self.ready.get(), 2)
        self.assertTrue(self.role.connected)
        self.assertEqual(self.notify.await_count, 4)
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

    async def test_scan_failures_retry_without_resetting_the_radio(self):
        self.role.set_voice_spec({"key": "", "auto_unstick": True})
        get_radios = AsyncMock(return_value=[])
        self.start_patch(patch("winrt.windows.devices.radios.Radio",
                               SimpleNamespace(get_radios_async=get_radios)))
        # 每次读时间都跨过退避间隔，让后台自行重试。
        self.start_patch(patch("voice.time", SimpleNamespace(time=count(1000, 60).__next__)))
        self.scan.side_effect = [None, OSError("test scan failed"), None]

        def requester_when_available(_address):
            if self.scan.await_count < 3:
                raise OSError("test connection failed")
            return self.requester

        create_requester = winrt.BleakClientWinRT._create_requester
        create_requester.side_effect = requester_when_available
        task = asyncio.create_task(self.role._loop_sessions())
        self.addAsyncCleanup(self.stop_role, task)

        await asyncio.wait_for(self.ready.get(), 2)
        self.assertTrue(self.role.connected)
        self.assertEqual(self.scan.await_count, 3)
        self.assertEqual(create_requester.await_count, 6)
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
                self.role.poke()
                raise OSError("test status subscription failed")

        self.notify.side_effect = fail_once
        task = asyncio.create_task(self.role._loop_sessions())
        self.addAsyncCleanup(self.stop_role, task)

        await asyncio.wait_for(self.ready.get(), 2)
        self.service.obj.close.assert_called_once()
        self.assertEqual([p["connected"] for kind, p in self.events if kind == "status"],
                         [False, True])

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
                notify_status = self.notify.await_args.args[1]
                notify_status(None, b"\x04\x03\x02\x07")
                notify_status(None, bytes.fromhex("0b0100020300f70100"))
            elif data == b"\x0c\x00":
                open_requested.set()
            elif data == b"\x0d\x00":
                self.notify.await_args.args[1](None, b"\x00\x00")

        writes = self.start_patch(patch.object(BleakClient, "write_gatt_char", side_effect=write))

        async def discover(**_):
            if self.discover.await_count == 2:
                self.service.obj.close.assert_called_once()
            return [self.service]

        self.discover.side_effect = discover
        task = asyncio.create_task(self.role._loop_sessions())
        self.addAsyncCleanup(self.stop_role, task)
        await asyncio.wait_for(self.ready.get(), 2)
        old_notify = self.notify.await_args.args[1]
        old_notify(None, b"\x00\x02")
        await asyncio.wait_for(open_requested.wait(), 2)
        old_notify(None, b"\x04\x00\x02\x00")
        self.notify.await_args_list[-2].args[1](None, bytearray(128))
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
