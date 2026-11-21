"""Read Windows capture-session identities without opening an audio stream."""

import ctypes as c
from contextlib import ExitStack
import sys
import uuid


def _guid(text):
    return (c.c_ubyte * 16).from_buffer_copy(uuid.UUID(text).bytes_le)


def _check(result):
    if result < 0:
        raise OSError(f"Core Audio HRESULT 0x{result & 0xffffffff:08X}")
    return result


def _invoke(pointer, slot, types, *arguments):
    if not pointer:
        raise OSError("Core Audio returned a null interface")
    vtable = c.cast(pointer, c.POINTER(c.POINTER(c.c_void_p))).contents
    method = c.WINFUNCTYPE(c.c_int32, c.c_void_p, *types)(vtable[slot])
    return _check(method(pointer, *arguments))


def _release(pointer):
    if pointer:
        vtable = c.cast(pointer, c.POINTER(c.POINTER(c.c_void_p))).contents
        c.WINFUNCTYPE(c.c_uint32, c.c_void_p)(vtable[2])(pointer)


def read_active_captures(pid):
    """Return (endpoint ID, session instance ID, PID) for active own captures.

    Errors propagate: an incomplete snapshot must never be mistaken for idle.
    """
    if type(pid) is not int or not 0 < pid <= 0xffffffff:
        raise ValueError("A positive Windows process ID is required")
    if sys.platform != "win32":
        raise OSError("Windows Core Audio is required")
    ole = c.WinDLL("ole32")
    ptr, uint, integer = c.c_void_p, c.c_uint32, c.c_int32
    ole.CoInitializeEx.argtypes, ole.CoInitializeEx.restype = (ptr, uint), integer
    ole.CoUninitialize.argtypes, ole.CoUninitialize.restype = (), None
    ole.CoCreateInstance.argtypes = (ptr, ptr, uint, ptr, ptr)
    ole.CoCreateInstance.restype = integer
    ole.CoTaskMemFree.argtypes, ole.CoTaskMemFree.restype = (ptr,), None

    with ExitStack() as resources:
        result = ole.CoInitializeEx(None, 0)
        if result >= 0:
            resources.callback(ole.CoUninitialize)
        elif result & 0xffffffff != 0x80010106:  # An existing STA can also enumerate.
            _check(result)

        def output(stack):
            value = ptr()
            stack.callback(_release, value)
            return value

        def text(interface, slot):
            value = ptr()
            try:
                _invoke(interface, slot, (ptr,), c.byref(value))
                if not value:
                    raise OSError("Core Audio returned a null identity")
                return c.wstring_at(value)
            finally:
                if value:
                    ole.CoTaskMemFree(value)

        enumerator = output(resources)
        clsid = _guid("BCDE0395-E52F-467C-8E3D-C4579291692E")
        iid = _guid("A95664D2-9614-4F35-A746-DE8DB63617E6")
        _check(ole.CoCreateInstance(c.byref(clsid), None, 1, c.byref(iid), c.byref(enumerator)))
        devices = output(resources)
        _invoke(enumerator, 3, (integer, uint, ptr), 1, 1, c.byref(devices))  # eCapture, ACTIVE
        count = uint()
        _invoke(devices, 3, (ptr,), c.byref(count))
        if count.value > 256:
            raise OSError("Too many capture endpoints to enumerate completely")
        active = set()
        for device_index in range(count.value):
            with ExitStack() as device_resources:
                device = output(device_resources)
                _invoke(devices, 4, (uint, ptr), device_index, c.byref(device))
                endpoint = text(device, 5)
                manager = output(device_resources)
                iid = _guid("77AA99A0-1BD6-484F-8BC7-2C654C9A9B6F")
                _invoke(device, 3, (ptr, uint, ptr, ptr), c.byref(iid), 23, None, c.byref(manager))
                sessions = output(device_resources)
                _invoke(manager, 5, (ptr,), c.byref(sessions))
                total = integer()
                _invoke(sessions, 3, (ptr,), c.byref(total))
                if not 0 <= total.value <= 4096:
                    raise OSError("Invalid capture session count")
                for session_index in range(total.value):
                    with ExitStack() as session_resources:
                        control = output(session_resources)
                        _invoke(sessions, 4, (integer, ptr), session_index, c.byref(control))
                        control2 = output(session_resources)
                        iid = _guid("BFB7FF88-7239-4FC9-8FA2-07C950BE9C6D")
                        _invoke(control, 0, (ptr, ptr), c.byref(iid), c.byref(control2))
                        owner = uint()
                        single = _invoke(control2, 14, (ptr,), c.byref(owner))
                        if single != 0 and owner.value == pid:
                            raise OSError("Target capture session spans multiple processes")
                        if single != 0 or owner.value != pid:
                            continue
                        state = integer()
                        _invoke(control2, 3, (ptr,), c.byref(state))
                        if state.value == 1:
                            identity = text(control2, 13)
                            if not endpoint or not identity:
                                raise OSError("Empty capture identity")
                            active.add((endpoint, identity, pid))
        return active
