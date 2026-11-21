import ctypes as c
import unittest
from unittest.mock import Mock, patch

import voice_capture as capture


class CaptureTest(unittest.TestCase):
    def setUp(self):
        self.ole = Mock()
        self.ole.CoInitializeEx.return_value = 0
        self.ole.CoCreateInstance.side_effect = lambda *args: self.write(args[-1], 1)
        self.sessions = {0: [(7, 1, 0), (8, 1, 0)], 1: [(7, 0, 0), (8, 1, 13)]}
        self.calls, self.buffers, self.released = [], [], []
        self.failure = None
        for patcher in (
            patch.object(capture.sys, "platform", "win32"),
            patch.object(capture.c, "WinDLL", return_value=self.ole, create=True),
            patch.object(capture, "_invoke", side_effect=self.invoke),
            patch.object(capture, "_release", side_effect=lambda value: self.released.append(value.value)),
        ):
            self.addCleanup(patcher.stop)
            patcher.start()

    def write(self, output, value):
        output._obj.value = value
        return 0

    def string(self, output, text):
        buffer = c.create_unicode_buffer(text)
        self.buffers.append(buffer)
        return self.write(output, c.addressof(buffer))

    def invoke(self, pointer, slot, types, *args):
        identity = pointer.value
        self.calls.append((identity, slot, args))
        if self.failure == (identity, slot):
            raise OSError("enumeration failed")
        if identity == 1:
            self.assertEqual(args[:2], (1, 1))
            return self.write(args[-1], 2)
        if identity == 2:
            return self.write(args[-1], 2 if slot == 3 else 10 + args[0] * 10)
        device = (identity // 10) - 1
        if identity in (10, 20):
            return self.string(args[-1], f"endpoint-{device}") if slot == 5 else self.write(args[-1], identity + 1)
        if identity in (11, 21):
            return self.write(args[-1], identity + 1)
        if identity in (12, 22):
            if slot == 3:
                return self.write(args[-1], len(self.sessions[device]))
            return self.write(args[-1], 100 + device * 100 + args[0] * 2)
        if identity % 2 == 0:
            return self.write(args[-1], identity + 1)
        device, index = (identity // 100) - 1, (identity % 100) // 2
        pid, state, status = self.sessions[device][index]
        if slot == 14:
            self.write(args[-1], pid)
            return status
        if slot == 3:
            return self.write(args[-1], state)
        return self.string(args[-1], f"instance-{device}-{index}")

    def test_all_capture_devices_filter_owner_state_and_multi_process_sessions(self):
        self.assertEqual(capture.read_active_captures(7), {("endpoint-0", "instance-0-0", 7)})
        self.assertEqual(len(self.released), 16)
        self.assertEqual(len(set(self.released)), 16)
        self.assertEqual(self.ole.CoTaskMemFree.call_count, 3)
        self.ole.CoUninitialize.assert_called_once()
        self.assertEqual(self.released[-2:], [2, 1])

    def test_mid_enumeration_failure_propagates_and_releases_every_acquired_interface(self):
        self.failure = (101, 3)
        with self.assertRaisesRegex(OSError, "enumeration failed"):
            capture.read_active_captures(7)
        self.assertEqual(self.released, [101, 100, 12, 11, 10, 2, 1])
        self.ole.CoTaskMemFree.assert_called_once()
        self.ole.CoUninitialize.assert_called_once()

    def test_failed_initialization_is_not_reported_as_idle(self):
        self.ole.CoInitializeEx.return_value = -1
        with self.assertRaises(OSError):
            capture.read_active_captures(7)
        self.ole.CoCreateInstance.assert_not_called()
        self.ole.CoUninitialize.assert_not_called()

    def test_target_shared_capture_is_uncertain_instead_of_idle(self):
        self.sessions[1] = [(7, 1, 13)]
        with self.assertRaisesRegex(OSError, "multiple processes"):
            capture.read_active_captures(7)
        self.assertEqual(self.released[-2:], [2, 1])
        self.ole.CoUninitialize.assert_called_once()

    def test_existing_sta_is_not_uninitialized_by_reader(self):
        self.ole.CoInitializeEx.return_value = -2147417850
        capture.read_active_captures(7)
        self.ole.CoUninitialize.assert_not_called()

    def test_count_limit_cannot_silently_truncate_snapshot(self):
        self.sessions[0] = [(7, 1, 0)] * 4097
        with self.assertRaisesRegex(OSError, "count"):
            capture.read_active_captures(7)
        self.assertEqual(self.released[-2:], [2, 1])

    def test_pid_is_validated_before_any_native_call(self):
        for value in (True, 0, -1, "7", 2**32):
            with self.assertRaises(ValueError):
                capture.read_active_captures(value)
        self.ole.CoInitializeEx.assert_not_called()
