using System;
using System.Collections.Generic;
using System.Linq;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using HIDMaestro;
using HIDMaestro.Internal.Usbip;

internal static class VoiceKeyboard
{
    private static int Main(string[] args)
    {
        if (args.Length != 1 || args[0] is not ("--probe" or "ralt" or "ralt-space"))
            return 2;
        try
        {
            if (!UsbipBackend.IsAvailable)
            {
                Console.WriteLine("driver-missing");
                return 3;
            }
            if (args[0] == "--probe")
            {
                Console.WriteLine("driver-present");
                return 0;
            }

            using var context = new HMContext(HMBackend.Usbip);
            var profile = new HMProfileBuilder().Id("vibemote-voice-keyboard")
                .Name("VibeMote Voice Keyboard").Vid(0xf055).Pid(0x0f17)
                .Vendor("VibeMote").ProductString("VibeMote Voice Keyboard")
                .Type("keyboard").Connection("usb")
                .Descriptor(new HidDescriptorBuilder().Keyboard().Build()).InputReportSize(8).Build();
            var originalDevices = KeyboardDevices().ToHashSet();
            using var keyboard = context.CreateController(profile);
            var deadline = Environment.TickCount64 + 2000;
            while (!KeyboardDevices().Any(device => !originalDevices.Contains(device)))
            {
                if (Environment.TickCount64 >= deadline)
                    throw new InvalidOperationException("Windows did not enumerate the VibeMote keyboard");
                Thread.Sleep(25);
            }
            Console.WriteLine("ready");

            Focus? target = null;
            while (Console.ReadLine() is { } command)
            {
                var expected = command switch
                {
                    "start" => CurrentFocus(),
                    "finish" => target,
                    _ => null,
                };
                if (expected is not { } field)
                    throw new InvalidOperationException("Doubao needs the original focused input field");
                target = null;
                Pulse(keyboard, field, args[0] == "ralt-space");
                if (command == "start")
                    target = field;
                Console.WriteLine("ok");
            }
            return 0;
        }
        catch (Exception error)
        {
            Console.WriteLine(error.Message.Replace('\r', ' ').Replace('\n', ' '));
            return 1;
        }
    }

    private static void Pulse(HMController keyboard, Focus field, bool space)
    {
        VerifyFocus(field);
        if (Down(0x10) || Down(0x11) || Down(0x12) || Down(0x5b) || Down(0x5c) || (space && Down(0x20)))
            throw new InvalidOperationException("Release the physical modifier keys before using Doubao");

        bool spaceDown = false;
        try
        {
            Console.WriteLine("keys:ralt");
            keyboard.SubmitKeyboard(HMKeyModifiers.RightAlt, []);
            if (space)
            {
                Thread.Sleep(55);
                VerifyFocus(field);
                Console.WriteLine("keys:ralt-space");
                spaceDown = true;
                keyboard.SubmitKeyboard(HMKeyModifiers.RightAlt, [HMKey.Space]);
            }
            Thread.Sleep(110);
        }
        finally
        {
            try
            {
                if (spaceDown)
                {
                    keyboard.SubmitKeyboard(HMKeyModifiers.RightAlt, []);
                    Thread.Sleep(45);
                }
            }
            finally
            {
                // Keep the device connected while Windows consumes the key-up report.
                keyboard.SubmitKeyboard(HMKeyModifiers.None, []);
                Thread.Sleep(120);
            }
        }
        if (Down(0xa5) || (space && Down(0x20)))
            throw new InvalidOperationException("Doubao keyboard key-up was not confirmed");
        Console.WriteLine("keys:neutral");
    }

    private static IEnumerable<nint> KeyboardDevices()
    {
        uint count = 0, size = (uint)Marshal.SizeOf<RawDevice>();
        if (GetRawInputDeviceList(null, ref count, size) == uint.MaxValue || count == 0)
            yield break;
        var devices = new RawDevice[count];
        uint actual = GetRawInputDeviceList(devices, ref count, size);
        if (actual == uint.MaxValue)
            yield break;
        for (int index = 0; index < actual; index++)
        {
            var device = devices[index];
            const uint DeviceName = 0x20000007;
            uint length = 0;
            if (device.Type != 1 || GetRawInputDeviceInfo(device.Handle, DeviceName, null, ref length) == uint.MaxValue
                || length == 0 || length > 1024)
                continue;
            var name = new StringBuilder((int)length);
            if (GetRawInputDeviceInfo(device.Handle, DeviceName, name, ref length) != uint.MaxValue
                && name.ToString().Contains("VID_F055&PID_0F17", StringComparison.OrdinalIgnoreCase))
                yield return device.Handle;
        }
    }

    private static void VerifyFocus(Focus field)
    {
        if (CurrentFocus() != field)
            throw new InvalidOperationException("The Doubao input field changed");
    }

    private static Focus? CurrentFocus()
    {
        nint window = GetForegroundWindow();
        uint thread = GetWindowThreadProcessId(window, out uint process);
        var info = new GuiThreadInfo { Size = (uint)Marshal.SizeOf<GuiThreadInfo>() };
        if (thread == 0 || !GetGUIThreadInfo(thread, ref info) || info.Focus == 0 || GetForegroundWindow() != window)
            return null;
        if (GetWindowThreadProcessId(info.Focus, out uint fieldProcess) == 0)
            return null;
        return new Focus(window, info.Focus, process, fieldProcess);
    }

    private static bool Down(int key) => (GetAsyncKeyState(key) & 0x8000) != 0;

    private readonly record struct Focus(nint Window, nint Field, uint Process, uint FieldProcess);

    [StructLayout(LayoutKind.Sequential)]
    private struct RawDevice
    {
        public nint Handle;
        public uint Type;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct GuiThreadInfo
    {
        public uint Size, Flags;
        public nint Active, Focus, Capture, MenuOwner, MoveSize, Caret;
        public int Left, Top, Right, Bottom;
    }

    [DllImport("user32.dll")]
    private static extern nint GetForegroundWindow();

    [DllImport("user32.dll")]
    private static extern uint GetWindowThreadProcessId(nint window, out uint process);

    [DllImport("user32.dll")]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static extern bool GetGUIThreadInfo(uint thread, ref GuiThreadInfo info);

    [DllImport("user32.dll")]
    private static extern short GetAsyncKeyState(int key);

    [DllImport("user32.dll")]
    private static extern uint GetRawInputDeviceList([Out] RawDevice[]? devices, ref uint count, uint size);

    [DllImport("user32.dll", EntryPoint = "GetRawInputDeviceInfoW", CharSet = CharSet.Unicode, ExactSpelling = true)]
    private static extern uint GetRawInputDeviceInfo(nint device, uint command, StringBuilder? name, ref uint size);
}
