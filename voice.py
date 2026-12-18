# -*- coding: utf-8 -*-
"""语音通道：遥控器语音键 + 遥控器麦克风 → 虚拟声卡。

两条链路都在 ATVV 私有服务（ab5e0001）上，和普通按键走的 HID 完全不同：

    ab5e0002  控制特征（写）   —— 查询能力、开关麦和保活
    ab5e0003  音频特征（通知） —— 16kHz IMA ADPCM，无帧头
    ab5e0004  状态特征（通知） —— 音频起停、同步和能力响应

音频处理全部用纯 Python（不依赖 numpy）：128B ADPCM → 256 个 16k 样本 →
去直流 → 线性插值升到 48k → 增益 / AGC → 软限幅 → 虚拟声卡。
16k 解码 + 48k 输出一共才 6.4 万样本/秒，纯 Python 绰绰有余。

★ 铁律：遥控器的 BLE 通道同一时间只能有一个客户端。第二个客户端拿到的
  服务表只剩 4 个基础服务（1800/1801/180a/180f），ATVV 会整个消失 ——
  日志表现就是「缺少 ATVV 特征」。所以每次开新会话前必须先把上一条关干净。
"""
from __future__ import annotations

import asyncio
import ctypes
import threading
import time

import i18n
import keys

from voice_audio import (
    MicRelay, Sink, _dev_name, cable_device_names as cable_device_names,
    find_cable, probe_mic as probe_mic,
)


ADDR_DEFAULT = ""

ATVV_CTL = "ab5e0002"
ATVV_AUDIO = "ab5e0003"
ATVV_STATUS = "ab5e0004"
ATVV_SERVICE = "ab5e0001-5a21-4f05-bc7d-af01f617b664"


def pairing_hint(name, text):
    """把蓝牙那几句"天书"翻译成该干什么。

    真机见过两次（别人机器上）：
      · `BleakGATTProtocolError: (5, 'GATT Protocol Error: Insufficient Authentication')`
        —— 遥控器的 ATT 服务要求一条**已加密**的链路，而 Windows 这边没拿那对密钥，
        **几乎都是配对没配好**：最有效的是"删掉设备重新配对"，不是重启程序、更不是动驱动。
      · 连接直接被拒/找不到设备 —— 系统里根本没配好这台设备。
    返回空串表示"这句我认不出来，不瞎猜"。
    """
    t = f"{name} {text}".lower()
    if "insufficient authentication" in t or "insufficient_authentication" in t:
        return i18n.L(
            "语音：遥控器要求一条已加密的链路（GATT Insufficient Authentication）—— "
            "通常是配对没配好。请到「设置 → 蓝牙和其他设备」把遥控器**删除设备**，"
            "然后按住遥控器的【返回 + 主页】重新配对，回来再点「重启」。"
            "（不用动驱动、不用重装程序）",
            "Voice: the remote requires an encrypted link (GATT Insufficient Authentication) — "
            "this is almost always an incomplete pairing. Remove the device under "
            "Settings → Bluetooth & devices, then hold 【Back + Home】 on the remote to pair it "
            "again, and click Restart afterwards. (No drivers, no reinstall.)")
    if "not paired" in t or "unreachable" in t or "not found" in t or "device not found" in t:
        return i18n.L(
            "语音：系统里找不到这台设备 —— 先在「设置 → 蓝牙和其他设备」把它配上，再点「重启」。",
            "Voice: the device was not found in Windows — pair it under "
            "Settings → Bluetooth & devices first, then click Restart.")
    return ""


# ============================================================ 语音键
def spec_to_vk(spec):
    """{'mode','key','mods'} -> (mode, [修饰 VK], 主键 VK)；认不出返回 None。"""
    key = keys.vk_of(spec.get("key"))
    if not key:
        return None
    mods = [v for v in (keys.vk_of(m) for m in (spec.get("mods") or [])) if v]
    return (spec.get("mode") or "hold"), mods, key


class VoiceKey:
    """把「语音键按下/松开」变成键盘动作。

    hold（按住）：先按修饰键再按主键，松开时反序抬起 —— 输入法的
                  「按住说话」要的就是这个。
    tap（按一下）：给 Windows 语音输入（Win+H）那种开关式快捷键。
    """

    def __init__(self, spec):
        self.spec = spec or {}
        parsed = spec_to_vk(self.spec)
        self.ok = parsed is not None
        self.mode, self.mods, self.key = parsed or (self.spec.get("mode") or "hold", [], 0)
        self.down = False
        self.bridge = None
        self.toggle = None
        self._pulse_keys = []
        self._shortcut_valid = True
        self._error = ""
        provider = self.spec.get("provider")
        if provider in ("doubao", "doubao-keyboard"):
            keyboard = provider == "doubao-keyboard"
            hold = (not keyboard and self.mode == "hold" and self.key == keys.VK["RALT"]
                    and not self.spec.get("mods"))
            toggle = self.mode == "toggle" and (
                (self.key == keys.VK["RALT"] and not self.spec.get("mods")) or
                (self.key == keys.VK["SPACE"] and self.mods == [keys.VK["RALT"]]
                 and len(self.spec.get("mods") or []) == 1))
            if not (hold or toggle):
                self.ok = False
                self._error = (i18n.L("新版豆包需要点按模式和匹配的免按快捷键",
                                      "New Doubao requires toggle mode and the matching hands-free shortcut")
                               if keyboard else i18n.L("豆包按住模式用右 Alt，点按开关须匹配其右 Alt 或右 Alt+空格",
                                      "Doubao requires hold Right Alt; toggle must match Right Alt or Right Alt+Space"))
            if keyboard:
                from doubao_keyboard import DoubaoKeyboard
                self.bridge = DoubaoKeyboard(space=self.key == keys.VK["SPACE"])
            else:
                from doubao import DoubaoBridge
                self.bridge = DoubaoBridge(handsfree=self.mode == "toggle")
            if self.mode == "toggle":
                from doubao_toggle import DoubaoToggle
                self.toggle = DoubaoToggle(self.bridge, keyboard=keyboard)

    @property
    def ready(self):
        return (self.ok and self._shortcut_valid and not self._pulse_keys and (self.bridge is None or self.bridge.ready)
                and (self.toggle is None or self.toggle.ready))

    @property
    def error(self):
        if self._error:
            return self._error
        if self.toggle and self.toggle.error:
            return self.toggle.error
        if self.bridge and not self.bridge.ready:
            return self.bridge.error or i18n.L("豆包适配未就绪", "Doubao adapter not ready")
        return ""

    def prepare(self):
        if not self.ok:
            return False
        if self.toggle:
            from doubao_toggle import read_toggle_shortcut
            try:
                native = read_toggle_shortcut()
                native_mods = [keys.vk_of(m) for m in native["mods"]]
                self._shortcut_valid = self.key == keys.vk_of(native["key"]) and self.mods == native_mods
                if not self._shortcut_valid:
                    shortcut = "+".join(native["mods"] + [native["key"]])
                    self._error = i18n.L(f"豆包免按快捷键实际为 {shortcut}，请在语音页重新选择点按开关并保存",
                                         f"Doubao uses {shortcut}; select toggle again on the Voice page and save")
                    return False
                self._error = ""
            except Exception as exc:
                self._shortcut_valid = False
                self._error = str(exc)
                return False
        return (self.ok and (self.bridge is None or self.bridge.prepare())
                and (self.toggle is None or self.toggle.prepare()))

    def pulse_doubao(self):
        """Pulse the configured native shortcut, releasing only this attempt's keys."""
        shortcut = self.mods + [self.key]
        if not self.ready or self._pulse_keys or any(keys.key_is_down(vk) for vk in shortcut):
            self._error = i18n.L(f"请先松开 {self.label}", f"Release {self.label} first")
            return False
        delivered = True
        try:
            for vk in shortcut:
                if not keys.key_down(vk, extra_info=self.bridge.marker):
                    delivered = False
                    break
                self._pulse_keys.append(vk)
        finally:
            released = self.release()
        if delivered and released:
            self._error = ""
        elif not self._error:
            self._error = i18n.L("豆包启动快捷键发送失败", "Doubao start shortcut failed")
        return delivered and released

    @property
    def label(self):
        names = [m for m in (self.spec.get("mods") or [])]
        return "+".join(names + [str(self.spec.get("key") or "")])

    def press(self):
        if not self.ok or self.down:
            return False
        if self.bridge:
            if self.mode != "hold":
                return False
            if not self.ready:
                return False
            if keys.key_is_down(self.key):
                self._error = i18n.L("请先松开键盘上的右 Alt", "Release the physical Right Alt first")
                return False
            self.down = keys.key_down(self.key, extra_info=self.bridge.marker)
            self._error = "" if self.down else i18n.L("语音键按下失败", "Voice key-down failed")
            return self.down
        self.down = True
        for m in self.mods:
            keys.key_down(m)
        keys.key_down(self.key)
        return True

    def release(self):
        if self._pulse_keys:
            for vk in tuple(reversed(self._pulse_keys)):
                if keys.key_up(vk, extra_info=self.bridge.marker):
                    self._pulse_keys.remove(vk)
            if self._pulse_keys:
                self._error = i18n.L("豆包快捷键释放失败，请重试停止客户端",
                                     "Doubao shortcut release failed; retry stopping the client")
                return False
            self._error = ""
        if not self.ok or not self.down:
            return True
        if self.bridge:
            if not keys.key_up(self.key, extra_info=self.bridge.marker):
                self._error = i18n.L("右 Alt 释放失败，请重试停止客户端",
                                     "Right Alt release failed; retry stopping the client")
                return False
            self.down = False
            self._error = ""
            return True
        self.down = False
        keys.key_up(self.key)
        for m in reversed(self.mods):
            keys.key_up(m)
        return True

    def close(self):
        for _ in range(3):
            if self.release():
                break
            time.sleep(0.05)
        else:
            return False
        if self.bridge:
            if self.toggle and not self.toggle.close():
                return False
            try:
                self.bridge.close()
            except Exception as exc:
                self._error = i18n.L(f"豆包适配清理失败：{exc}", f"Doubao adapter cleanup failed: {exc}")
                return False
        return True

    def tap(self):
        if not self.ok or self.bridge:
            return False
        pressed = [keys.key_down(vk) for vk in [*self.mods, self.key]]
        keys.key_up(self.key)
        for m in reversed(self.mods):
            keys.key_up(m)
        return all(pressed)

    def clear_stuck(self):
        """启动时补一次抬起：上次进程在「按住」期间被杀，键会一直处于按下态。"""
        if not self.ok or self.bridge:
            return False
        vks = self.mods + [self.key]
        if not any(keys.key_is_down(v) for v in vks):
            return False
        keys.key_up(self.key)
        for m in reversed(self.mods):
            keys.key_up(m)
        return True


class ToggleSession:
    """One point-and-release dictation session at a time on an existing ATVV connection."""

    # 声明支持的交互能力，以遥控器实际返回的模式为准。
    CAPS = b"\x0a\x01\x00\x00\x03\x03"
    AUDIO_TIMEOUT = 2.0
    KEEPALIVE = 4.0
    STREAM_REFRESH = 55.0  # Chromecast can stop a single stream at 60 seconds despite MIC_EXTEND.
    MAX_DURATION = 300.0
    CLOSE_TIMEOUT = 1.0

    def __init__(self, role, client, control):
        self.role = role
        self.client = client
        self.control = control
        self.key = role.voice
        self.addr = role.addr
        props = getattr(control, "properties", ())
        self.can_write = "write" in props or "write-without-response" in props
        self.with_response = "write" in props and "write-without-response" not in props
        self.wake = asyncio.Event()
        self.now = asyncio.get_running_loop().time
        self.capable = None if self.can_write else False
        self.on_request = False
        self.caps_due = None
        self.pending_press = None
        self.pending_press_due = 0.0
        self.pending_release = False
        self.restoring = False
        self.wake_deadline = 0.0
        self.wake_release = False
        self.last_signal = None
        self.phase = "idle"
        self.stream_id = None
        self.last_press_id = None
        self.started_by_mapping = False
        self.sync = None
        self.pressed_at = None
        self.started_at = None
        self.shortcut_sent = False
        self.start_check = None
        self.start_task = None
        self.start_checked = False
        self.audio_due = self.extend_due = self.refresh_due = 0.0
        self.open_pending = False
        self.close_pending = set()
        self.close_until = self.drain_until = 0.0
        self.finish_note = ""
        self.received_frames = 0
        self.exiting = self.reconnect = False

    def note(self, message):
        self.role.note = message
        self.role._emit("status", {"connected": self.role.connected, "note": message})

    def can_start(self):
        return (not self.exiting and not self.reconnect and not self.role.stop_flag.is_set()
                and self.role.voice_spec == self.key.spec and self.role.addr == self.addr)

    def trace_start(self, stage):
        if self.pressed_at is not None:
            elapsed = (self.now() - self.pressed_at) * 1000
            self.role._log(f"语音：点按 +{elapsed:.0f} ms · {stage}")

    def restore_press(self):
        # 旧连接的流 ID 不能用于新连接。复用协商中的点按状态，让第二按仍能取消。
        saved, self.role._reconnect_press = self.role._reconnect_press, None
        if not saved:
            return
        addr, key, stream_id, pressed_at = saved
        deadline = pressed_at + self.AUDIO_TIMEOUT
        if (self.can_start() and self.can_write and addr == self.addr and key is self.key
                and self.now() < deadline):
            self.last_press_id = stream_id
            self.restoring = True
            self.pending_press = (0x02, None, pressed_at, None)
            self.pending_press_due = deadline
            self.wake_deadline = 0.0
        else:
            self.role._log("语音：重连期间的点按已失效")

    async def write(self, command):
        await asyncio.wait_for(
            self.client.write_gatt_char(self.control, command, response=self.with_response),
            timeout=self.CLOSE_TIMEOUT,
        )

    async def negotiate(self):
        if not self.can_write:
            self.note(i18n.L("点按不可用：遥控器没有可写的语音控制特征",
                             "Toggle unavailable: no writable voice control characteristic"))
            return
        if self.capable is None:
            self.caps_due = self.now() + self.AUDIO_TIMEOUT
            self.note(i18n.L("正在确认点按能力…", "Checking toggle support…"))
        try:
            await self.write(self.CAPS)
        except Exception as e:
            self.role._log(f"语音：点按 GET_CAPS 失败 {e!r}")
            if self.capable is None:
                self.capable = False
                self.caps_due = self.pending_press = None
                self.note(i18n.L("点按不可用：语音能力查询失败",
                                 "Toggle unavailable: voice capability request failed"))

    def status(self, data):
        op = data[0]
        if op in (0x00, 0x04, 0x08):
            # 0x02 专指松开语音键，也可能出现在一段听写结束后。
            # 只容许休眠唤醒后、协商前唯一的一次松开。其他信号使该候选失效。
            now = self.now()
            self.wake_release = (self.capable is None and self.last_signal is None
                                 and data == b"\x00\x02" and now < self.wake_deadline)
            self.last_signal = now
        if op == 0x0B:
            if self.capable is not None or self.exiting:
                return  # 迟到的响应不能切换已协商的按键语义。
            self.caps_due = None
            self.wake.set()
            pending_press, self.pending_press = self.pending_press, None
            self.capable = (self.can_write and len(data) >= 7 and data[1:3] == b"\x01\x00"
                            and bool(data[3] & 0x02) and data[4] in (0x00, 0x03))
            self.on_request = self.capable and data[4] == 0
            self.role._log(f"语音：点按 ATVV CAPS {data.hex()}")
            if self.phase == "idle" and not self.exiting:
                if self.capable:
                    protocol = "按需开麦" if self.on_request else "松手续流"
                    self.role._log(f"语音：就绪 —— 点按模式（{protocol}），按一次开始，再按一次结束")
                    self.note(i18n.L("点按就绪 · 按语音键开始", "Toggle ready · press to start"))
                    if (self.wake_release and not self.on_request and not self.received_frames
                            and self.now() < self.wake_deadline and self.can_start()):
                        self.role._log("语音：休眠重连时只收到首次语音键松开，补一次点按")
                        self.start_press(0x02, None)
                    elif (pending_press and self.now() < self.pending_press_due
                          and not (self.on_request and self.restoring)):
                        if self.restoring:
                            self.role._log("语音：已重连，恢复新收到的点按")
                        self.start_press(*pending_press)
                        if self.pending_release and self.phase == "holding":
                            self.reopen_stream(self.now() + self.AUDIO_TIMEOUT)
                        self.wake.set()
                else:
                    self.note(i18n.L("点按需要 ATVV 1.0、16 kHz 和按需或按住说话能力",
                                     "Toggle requires ATVV 1.0, 16 kHz and on-request or hold-to-talk support"))
        elif data == b"\x08":
            # START_SEARCH 是这支遥控器发来的 ATVV 通知，不接受系统搜索键。
            if self.capable is None or self.on_request:
                self.role._log("语音：点按 ATVV START_SEARCH")
                self.button_press(0x02, None)
                self.wake.set()
        elif op == 0x04 and len(data) >= 4:
            self.audio_started(data[1], data[2], data[3])
        elif op == 0x00 and len(data) >= 2:
            self.audio_stopped(data[1])
        elif op == 0x0A and len(data) >= 7:
            if data[1] == 0x02 and data[6] <= 88:
                state = (int.from_bytes(data[4:6], "big", signed=True), data[6])
                if self.stream_id is not None and self.phase != "closing" and self.role.sink:
                    self.role.sink.decoder.reset(*state)
                elif self.phase in ("idle", "opening"):
                    self.sync = state
            elif data[1] != 0x02 and self.started_at is not None:
                self.finish(i18n.L("遥控器切换了音频编码", "Remote switched audio codecs"))
        elif op == 0x0C and self.phase == "opening" and not self.open_pending:
            self.role._log(f"语音：点按 ATVV MIC_OPEN_ERROR {data.hex()}")
            self.reconnect = True
            self.finish(i18n.L("遥控器拒绝续流，重连", "Remote refused to reopen the microphone, reconnecting"))

    def button_press(self, codec, stream_id, pressed_at=None, mapping_epoch=None):
        """HTT supplies a physical stream. START_SEARCH and mapped keys request a stream."""
        now = self.now()
        if pressed_at is None:
            pressed_at = now
        if mapping_epoch is not None:
            # A HID press is already explicit. A stray HTT release must not add another press.
            self.wake_release = False
            self.last_signal = now
        if stream_id is not None:
            if stream_id == self.last_press_id:
                return
            self.last_press_id = stream_id
            # 通知可能先于下一轮 poll 到达。已过期的开麦不再占用这次按键。
            if self.phase == "opening" and not self.shortcut_sent and now >= self.audio_due:
                self.audio_timeout()
            if self.reconnect:
                if (codec == 0x02 and self.client.is_connected and not self.role.stop_flag.is_set()
                        and self.role.addr == self.addr and self.role.voice_spec == self.key.spec):
                    saved = self.role._reconnect_press
                    if saved and now < saved[3] + self.AUDIO_TIMEOUT:
                        self.role._reconnect_press = None
                        self.role._log("语音：再次点按，取消重连期间的开麦请求")
                    else:
                        self.role._reconnect_press = (self.addr, self.key, stream_id, now)
                        self.role._log("语音：重连期间收到新点按，等待语音就绪")
                return
            if self.phase == "closing":
                self.stream_id = stream_id
                self.close_pending.add(stream_id)
        if self.phase == "closing" or not self.can_start():
            return
        if self.phase != "idle":
            if stream_id is not None:
                self.stream_id = stream_id
            self.finish(i18n.L("点按结束", "Finished by remote button"))
        elif self.capable:
            self.start_press(codec, stream_id, pressed_at, mapping_epoch)
        elif self.capable is None:
            # Two distinct presses during negotiation cancel one another.
            self.restoring = False
            previous_mapping = self.pending_press[3] if self.pending_press else None
            if (self.pending_press and now < self.pending_press_due
                    and (previous_mapping is None or previous_mapping is self.role._mapping_epoch)):
                self.pending_press = None
                self.role._log("语音：再次点按，取消协商期间的开麦请求")
            else:
                self.pending_press = (codec, stream_id, pressed_at, mapping_epoch)
                self.pending_press_due = pressed_at + self.AUDIO_TIMEOUT
                if self.caps_due is not None:
                    self.pending_press_due = min(self.pending_press_due, self.caps_due)
                self.pending_release = False

    def audio_started(self, reason, codec, stream_id):
        self.role._log(f"语音：点按 ATVV START reason={reason:#04x} codec={codec:#04x} "
                       f"stream={stream_id} rx={self.received_frames}")
        if reason == 0x03 and 1 <= stream_id <= 0x80 and not self.on_request:
            self.button_press(codec, stream_id)
        elif reason == 0x00 and stream_id == 0 and self.can_write:
            if self.phase == "opening" and not self.open_pending and self.now() < self.audio_due:
                if self.stream_id != 0:
                    self.stream_id = 0
                    if codec != 0x02:
                        self.finish(i18n.L("续流编码不支持", "Reopened stream uses an unsupported codec"))
                    else:
                        self.reset_decoder()
            elif self.phase not in ("streaming", "refreshing"):
                # A late MIC_OPEN response is never a new physical gesture.
                if self.phase in ("idle", "closing"):
                    self.stream_id = stream_id
                    self.finish(i18n.L("已关闭迟到的音频流", "Closed a late audio stream"))
                self.close_pending.add(stream_id)
        self.wake.set()

    def start_press(self, codec, stream_id, pressed_at=None, mapping_epoch=None):
        if not self.can_start():
            return
        if mapping_epoch is not None and mapping_epoch is not self.role._mapping_epoch:
            return
        self.stream_id = stream_id
        if codec != 0x02 or not self.role.sink or not self.role.sink.alive:
            self.finish(i18n.L("点按不可用：16 kHz 音频出口未就绪",
                               "Toggle unavailable: 16 kHz audio output is not ready"))
        elif self.key.ready:
            self.phase = "holding"
            self.started_at = self.now()
            self.pressed_at = self.started_at if pressed_at is None else pressed_at
            self.audio_due = self.started_at + self.AUDIO_TIMEOUT
            if stream_id is None:
                self.reopen_stream(self.audio_due)
            self.reset_decoder()
            self.role._session_frames = 0
            self.role.sessions += 1
            self.role._active = True
            if self.role.relay_obj:
                self.role.relay_obj.active_holder = False
            self.started_by_mapping = mapping_epoch is not None
            if not self.started_by_mapping:
                self.role._emit("key", {"id": "voice", "down": True})
            self.trace_start("开始接通遥控器音频")
            self.note(i18n.L("正在接通遥控器音频…", "Opening remote audio…"))
        else:
            self.finish(self.key.error or i18n.L("语音快捷键无效", "Invalid voice shortcut"))

    def reopen_stream(self, deadline):
        self.stream_id = self.sync = None
        self.audio_due = deadline
        self.phase = "opening"
        self.open_pending = True

    def reset_decoder(self):
        if self.role.sink:
            self.role.sink.decoder.reset(*(self.sync or (0, 0)))
        self.sync = None

    def audio_stopped(self, reason):
        self.role._log(f"语音：点按 ATVV STOP reason={reason:#04x} stream={self.stream_id} "
                       f"rx={self.received_frames}")
        if self.phase == "closing":
            if reason != 0x04:
                self.stream_id = None
        elif self.pending_press:
            if reason == 0x02:
                self.pending_release = True
            else:
                self.pending_press = None
        elif self.phase == "holding" and reason == 0x02:
            self.trace_start("语音键松开")
            self.reopen_stream(self.now() + self.AUDIO_TIMEOUT)
        elif self.phase == "refreshing" and reason == 0x00:
            self.reopen_stream(self.refresh_due)
        elif self.phase == "refreshing" and reason == 0x04:
            self.stream_id = None
        elif self.stream_id is not None and self.started_at is not None and reason not in (0x00, 0x02):
            self.stream_id = self.sync = None
            if reason == 0x04:
                # The replacement START carries the new stream ID. STOP has no ID.
                self.phase = "replacing"
                self.open_pending = False
                self.audio_due = self.now() + self.AUDIO_TIMEOUT
            else:
                self.finish(i18n.L("遥控器收音已中断", "Remote audio stopped unexpectedly"))
        self.wake.set()

    def audio(self, data):
        if not data:
            return
        self.received_frames += 1
        now = self.now()
        if (self.stream_id is None or self.phase == "closing"
                or now >= self.audio_due or self.started_at is None):
            return
        if self.phase == "holding":
            self.audio_due = now + self.AUDIO_TIMEOUT
            return
        if not self.shortcut_sent and not self.can_start():
            return
        sink = self.role.sink
        if not sink or not sink.alive:
            self.finish(i18n.L("虚拟声卡已断开", "Virtual audio cable disconnected"))
            return
        try:
            sink.feed_adpcm(bytes(data))
        except Exception as e:
            self.role._log(f"语音：点按音频输出失败 {e!r}")
            self.finish(i18n.L("音频输出失败", "Audio output failed"))
            return
        self.role.frames += 1
        self.role._session_frames += 1
        self.audio_due = now + self.AUDIO_TIMEOUT
        if self.phase == "opening":
            if not self.shortcut_sent:
                if not self.can_start():
                    return
                self.trace_start("收到续流首帧")
                if self.key.toggle:
                    self.start_checked = False
                    check, self.start_check = self.start_check, None
                    self.start_task = asyncio.create_task(self.key.toggle.begin(
                        self.key.pulse_doubao,
                        lambda: self.can_start() and self.phase != "closing",
                        self.trace_start, check))
                    self.note(i18n.L("正在启动豆包听写…", "Starting Doubao dictation…"))
                else:
                    if not self.key.tap():
                        self.finish(i18n.L("语音快捷键发送失败", "Could not send the voice shortcut"))
                        return
                    self.trace_start(f"已发送 {self.key.label}")
                    self.note(i18n.L("点按收音中 · 再按一次结束", "Listening · press again to finish"))
                self.shortcut_sent = True
            self.phase = "streaming"
            self.extend_due = now + self.KEEPALIVE
            self.refresh_due = now + self.STREAM_REFRESH
            self.role._log(f"语音：点按续流已收到音频 stream={self.stream_id} "
                           f"rx={self.received_frames}")
            self.wake.set()

    def audio_timeout(self):
        self.reconnect = True
        self.finish(i18n.L("遥控器音频超时，重连", "Remote audio timed out, reconnecting"))

    def finish(self, note):
        if self.phase == "closing":
            return
        if self.start_check:
            self.start_check.cancel()
            self.start_check = None
        if self.stream_id is None and (self.phase == "refreshing"
                                       or (self.phase == "opening" and not self.open_pending)):
            self.stream_id = 0  # An in-flight software start may not have acknowledged yet.
        self.phase = "closing"
        self.pending_press = None
        self.open_pending = False
        if self.stream_id is not None:
            self.close_pending.add(self.stream_id)
        self.close_until = self.now() + self.CLOSE_TIMEOUT
        sink = self.role.sink
        delay = sink.tail_delay() if self.shortcut_sent and sink and sink.alive else 0
        self.drain_until = self.now() + delay
        self.finish_note = note
        self.wake.set()

    async def complete(self):
        if self.started_at is not None:
            if self.shortcut_sent:
                if self.key.toggle:
                    if self.start_task:
                        try:
                            await asyncio.shield(self.start_task)
                        except asyncio.CancelledError:
                            if not self.start_task.cancelled():
                                await self.start_task
                    stopped = await self.key.toggle.finish()
                    for _ in range(3):
                        if self.key.release():
                            break
                        await asyncio.sleep(0.05)
                    else:
                        stopped = False
                else:
                    stopped = self.key.tap()
                if not stopped:
                    self.role._log("语音：点按结束快捷键发送失败")
                    self.finish_note += " · " + (self.key.error or i18n.L("结束快捷键发送失败", "Stop shortcut failed"))
                self.shortcut_sent = False
            self.started_at = None
            self.pressed_at = None
            self.role._active = False
            if not self.started_by_mapping:
                self.role._emit("key", {"id": "voice", "down": False})
            self.started_by_mapping = False
        self.phase = "idle"
        self.stream_id = self.sync = None
        self.note(self.finish_note)
        self.role._log(f"语音：{self.finish_note} · "
                       f"本段 {self.role._session_frames} 帧 rx={self.received_frames}")

    async def poll(self):
        if self.start_task and self.start_task.done() and not self.start_checked:
            self.start_checked = True
            if self.start_task.cancelled() or not self.start_task.result():
                self.finish(self.key.error or i18n.L("豆包启动已取消", "Doubao startup cancelled"))
            elif self.phase != "closing":
                self.note(i18n.L("点按收音中 · 再按一次结束", "Listening · press again to finish"))
        if (self.key.toggle and self.start_checked and self.shortcut_sent and self.phase != "closing"
                and not await self.key.toggle.observe()):
            self.finish(self.key.error or i18n.L("豆包录音已结束", "Doubao capture ended"))
        now = self.now()
        if self.caps_due is not None and now >= self.caps_due:
            self.capable = False
            self.caps_due = self.pending_press = None
            self.note(i18n.L("点按不可用：遥控器未确认语音能力",
                             "Toggle unavailable: no remote voice capability response"))
        if self.started_at is not None and self.phase != "closing":
            if now >= self.started_at + self.MAX_DURATION:
                self.finish(i18n.L("已到 5 分钟录音上限", "Reached the 5-minute recording limit"))
            elif now >= self.audio_due or (self.phase == "refreshing" and now >= self.refresh_due):
                self.audio_timeout()
        if self.close_pending:
            stream_id = self.close_pending.pop()
            if self.client.is_connected:
                try:
                    await self.write(bytes((0x0D, stream_id)))
                    self.role._log(f"语音：点按 ATVV MIC_CLOSE stream={stream_id}")
                except Exception as e:
                    self.role._log(f"语音：点按关麦失败 {e!r}")
                    self.reconnect = True
                    self.finish_note += i18n.L(" · 关麦失败，重连", " · Mic close failed, reconnecting")
        if self.phase == "closing":
            now = self.now()
            if (not self.close_pending and now >= self.drain_until
                    and (self.stream_id is None or not self.client.is_connected
                         or now >= self.close_until)):
                if self.stream_id is not None and self.client.is_connected:
                    self.reconnect = True
                    self.finish_note += i18n.L(" · 遥控器未确认关麦，重连",
                                               " · Mic close unconfirmed, reconnecting")
                await self.complete()
        elif self.phase == "opening" and self.open_pending:
            if not self.can_start() or not self.client.is_connected:
                self.finish(i18n.L("已取消开麦", "Microphone request cancelled"))
                return
            self.open_pending = False
            await self.write_in_session(b"\x0c\x00")
        elif self.phase == "streaming":
            if now >= self.refresh_due:
                self.phase = "refreshing"
                self.refresh_due = now + self.AUDIO_TIMEOUT
                self.role._log("语音：点按长录音关麦续流")
                await self.write_in_session(bytes((0x0D, self.stream_id)))
            elif now >= self.extend_due:
                self.extend_due = now + self.KEEPALIVE
                await self.write_in_session(bytes((0x0E, self.stream_id)))

    async def write_in_session(self, command):
        opening = command[0] == 0x0C
        if opening:
            self.trace_start("发起 MIC_OPEN")
            if self.key.toggle and not self.shortcut_sent and self.start_check is None:
                self.start_check = self.key.toggle.prepare_start()
        started = self.now()
        try:
            await self.write(command)
            if opening:
                self.trace_start(f"ATVV MIC_OPEN 写入完成，耗时 {(self.now() - started) * 1000:.0f} ms")
        except Exception as e:
            self.reconnect = True
            self.role._log(f"语音：点按 ATVV 写入失败 {command.hex()} {e!r} "
                           f"耗时 {(self.now() - started) * 1000:.0f} ms")
            self.finish(i18n.L("遥控器语音控制失败，重连", "Remote voice command failed, reconnecting"))

    async def wait(self):
        try:
            await asyncio.wait_for(self.wake.wait(), timeout=0.1)
        except asyncio.TimeoutError:
            pass

    async def shutdown(self, note):
        self.exiting = True
        if self.phase != "idle":
            self.finish(note)
        try:
            until = self.now() + 2 * self.CLOSE_TIMEOUT
            while (self.phase == "closing" or self.close_pending) and self.now() < until:
                self.wake.clear()
                await self.poll()
                if self.phase == "closing":
                    await self.wait()
        finally:
            if self.started_at is not None:
                await self.complete()


# ============================================================ 语音角色
class VoiceRole(threading.Thread):
    """独立线程里跑一个 asyncio 事件循环，保持 ATVV 长连接。"""

    # 仅 Windows 已连接、ATVV 初始化失败时使用。首次失败立即绕过服务缓存。
    ONLINE_RETRIES = (0, 1, 3)
    SETUP_TIMEOUT = 12.0
    WAKE_MIN_OFFLINE = 5.0

    def __init__(self, on_event, addr=ADDR_DEFAULT, audio=None, voice_spec=None,
                 relay=True):
        super().__init__(daemon=True, name="VoiceRole")
        self.on_event = on_event
        self.addr = addr
        cfg = dict(audio or {})
        self.gain = float(cfg.get("gain", 4.0))
        self.agc = bool(cfg.get("agc", True))
        self.want_relay = bool(relay)
        self.voice_spec = voice_spec or {"mode": "hold", "key": "RALT", "mods": []}
        self.voice = VoiceKey(self.voice_spec)
        self.stop_flag = threading.Event()
        self._wakeup = None
        self.sink = None
        self.relay_obj = None
        self.connected = False
        self.note = i18n.L("未启动", "Not started")
        self.sessions = 0
        self.frames = 0
        self._session_frames = 0
        self._active = False
        self._cable_warned = False
        self._relay_warned = False
        self._audio_task = None
        self._watch = None
        self._client = None
        self._toggle = None
        self._loop = None
        self._mapping_epoch = object()
        self._waiting_toggle = None
        self._reconnect_press = None
        self._idle_before_drop = False
        self._wake_deadline = 0.0

    # ---------- 对外 ----------
    def invalidate_mapped_presses(self):
        # 映射、目标或连接变化后，排队中的按键不能启动新会话或抵消新按键。
        self._mapping_epoch = object()
        self._waiting_toggle = None

    def request_toggle(self):
        """从 HID 线程转交按下事件，所有 ATVV 操作在语音线程执行。"""
        if self.voice_spec.get("mode") != "toggle":
            self._log("语音：普通键开麦需要在「语音」页选择点按开关")
            return
        loop = self._loop
        if loop and not self.stop_flag.is_set():
            try:
                loop.call_soon_threadsafe(self._mapped_press, loop.time(), self._mapping_epoch)
            except RuntimeError:  # 语音线程已退出
                pass

    def _mapped_press(self, pressed_at, epoch):
        if self.stop_flag.is_set() or epoch is not self._mapping_epoch:
            return
        now = asyncio.get_running_loop().time()
        if now - pressed_at >= ToggleSession.AUDIO_TIMEOUT:
            self._log("语音：等待语音就绪超时，普通键点按已失效")
            return
        toggle = self._toggle
        if toggle is None:
            # 唤醒时 HID 可能先于 ATVV 到达。仅交给本次初始化，第二按取消。
            pending = self._waiting_toggle
            if pending and pending[1] is epoch and now - pending[0] < ToggleSession.AUDIO_TIMEOUT:
                self._waiting_toggle = None
                self._log("语音：再次点按，取消等待开麦")
            else:
                self._waiting_toggle = (pressed_at, epoch)
                self._log("语音：普通键点按，等待语音就绪")
            return
        if toggle.can_start() and toggle.client.is_connected:
            toggle.button_press(0x02, None, pressed_at, epoch)
            toggle.wake.set()

    def _wake_monitor(self):
        wake = self._wakeup
        if wake:
            wake()

    def set_addr(self, addr):
        """遥控器蓝牙地址热更新。

        ⚠ 以前这里没有：界面里把地址改好、保存之后，**运行中的语音角色还用着旧地址**，
        表现就是"地址明明填对了，语音键还是没反应"，非得重启客户端才行。
        返回 True 表示地址真的变了（调用方拿来决定要不要记日志 / 立刻重连）。
        """
        new = (addr or "").strip()
        if new == (self.addr or "").strip():
            return False
        self.addr = new
        self.invalidate_mapped_presses()
        self._reconnect_press = None
        self._wake_monitor()
        return True

    def _emit(self, kind, payload=None):
        try:
            self.on_event(kind, payload)
        except Exception:
            pass

    def _log(self, msg):
        self._emit("log", msg)

    def set_voice_spec(self, spec):
        if spec and spec != self.voice_spec:
            self.voice_spec = dict(spec)
            self.invalidate_mapped_presses()
            self._reconnect_press = None
            self._wake_monitor()

    async def _apply_voice_spec(self):
        if self.voice_spec != self.voice.spec:
            if not await asyncio.to_thread(self.voice.close):
                raise RuntimeError(self.voice.error)
            self.voice = VoiceKey(self.voice_spec)

    async def _prepare_voice_key(self):
        key = self.voice
        if not key.bridge:
            return
        if key.toggle and self._toggle and self._toggle.started_at is not None:
            return
        previous = key.error
        if key._pulse_keys or (key.down and (not self._active or not key.ready)):
            key.release()
        if not key.down and not key._pulse_keys:
            started = time.monotonic()
            await asyncio.to_thread(key.prepare)
            elapsed = time.monotonic() - started
            if elapsed >= 0.25:
                self._log(f"语音：准备豆包快捷键耗时 {elapsed * 1000:.0f} ms")
        if key.error != previous:
            self._log(key.error or i18n.L("豆包适配就绪", "Doubao adapter ready"))
            self._emit("status", {"connected": self.connected, "note": key.error or self.note})

    # ---------- 线程主体 ----------
    def run(self):
        try:
            # 监听线程里必须自己初始化 COM，否则 WinRT 会报
            # "Illegal attempt to resolve or release an IAgileReference after uninitializing COM"
            ctypes.windll.ole32.CoInitializeEx(None, 0x0)      # COINIT_MULTITHREADED
        except Exception:
            pass
        try:
            asyncio.run(self._main())
        except Exception as e:
            self._emit("status", {"connected": False,
                                  "note": i18n.L(f"语音线程退出：{e}",
                                                 f"Voice thread exited: {e}")})

    async def _main(self):
        await self._apply_voice_spec()
        if self.voice.clear_stuck():
            self._log("语音键：清掉上次残留的按下状态")

        # ★ 音频出口交给「看护任务」，不在启动这一刻一锤定音。
        #   开机自启时，虚拟声卡 / Windows 音频服务往往比我们晚就绪；
        #   只在启动时 find_cable() 一次的话，找不到就**永远**没声音 ——
        #   这正是「开机后按语音键没反应」的真因。现在改成每 5 秒重试，
        #   声卡一就绪就自动接上，中途掉了也会重建。
        self._audio_task = asyncio.ensure_future(self._audio_supervisor())
        self._watch = asyncio.ensure_future(self._alt_watch())

        try:
            await self._loop_sessions()
        finally:
            for t in (self._watch, self._audio_task):
                if t:
                    t.cancel()
            if self.relay_obj:
                self.relay_obj.stop()
                self.relay_obj = None
            if self.sink:
                self.sink.stop()
                self.sink = None
            if not await asyncio.to_thread(self.voice.close):
                raise RuntimeError(self.voice.error)

    async def _audio_supervisor(self):
        """看护「音频出口 + 内置麦克风直通」：没有就建，坏了就重建。"""
        while not self.stop_flag.is_set():
            if self.sink is not None and not self.sink.alive:
                self._log("语音：音频出口掉线，正在重开…")
                self.sink.stop()
                self.sink = None
                if self.relay_obj:
                    self.relay_obj.stop()
                    self.relay_obj = None

            if self.sink is None:
                out_idx, _in_idx = find_cable()
                if out_idx is None:
                    if not self._cable_warned:
                        self._cable_warned = True
                        self.note = i18n.L("等虚拟声卡就绪…",
                                           "Waiting for the virtual audio cable…")
                        self._emit("status", {"connected": False, "note": self.note})
                        self._log("语音：暂时找不到虚拟声卡 VB-CABLE"
                                  "（开机后声卡常比程序晚就绪）—— 每 5 秒重试")
                else:
                    try:
                        s = Sink(out_idx, gain=self.gain, agc=self.agc,
                                 on_log=self._log)
                        s.start()
                        self.sink = s
                        self._cable_warned = False
                        # ★ 把**设备名**一起写进日志：用户最常问的就是"虚拟声卡的 in/out
                        #   到底哪个是哪个"。日志里直接说清"程序往哪写、输入法该读哪个"，
                        #   能省一整轮来回（真机上被问过两次）。
                        dev_out = ""
                        try:
                            import sounddevice as sd
                            dev_out = str(sd.query_devices(out_idx)["name"])
                        except Exception:
                            pass
                        try:
                            _ci, _co = find_cable()
                        except Exception:
                            _ci = _co = None
                        self._log("语音：音频出口已开启（"
                                  + ("AGC" if self.agc else f"固定增益 {self.gain}x")
                                  + "）" + (f" → 写入「{dev_out}」" if dev_out else "")
                                  + (f"；输入法那边请选「{_dev_name(_co)}」（录制设备）"
                                     if _co is not None else ""))
                    except Exception as e:
                        if not self._cable_warned:
                            self._cable_warned = True
                            self._log(f"语音：打开音频出口失败 "
                                      f"{type(e).__name__}: {e}（每 5 秒重试）")

            if self.want_relay and self.sink is not None and self.relay_obj is None:
                try:
                    r = MicRelay(self.sink, on_log=self._log)
                    if r.probe():
                        r.start()
                        self.relay_obj = r
                        self._log(f"语音：麦克风直通已就绪（{r.name}，"
                                  f"按住键盘语音快捷键时转发）")
                        self._relay_warned = False
                    elif not self._relay_warned:
                        self._relay_warned = True
                        self._log("语音：没找到可用的真实麦克风，直通暂时不开"
                                  "（系统默认录音设备若是 CABLE Output，"
                                  "直通会自己喂自己，所以这里故意不用）")
                except Exception:
                    pass
            elif not self.want_relay and self.relay_obj is not None:
                self.relay_obj.stop()
                self.relay_obj = None

            await asyncio.sleep(5)

    async def _alt_watch(self):
        """轮询键盘语音键状态，决定麦克风直通开不开。

        ⚠ 遥控器正在送音频时必须关掉直通：遥控器的声音本来就是从
        CABLE 这一路出去的，这时候再直通一路进来，输入法会同时听到
        **同一句话的两份**（真实麦克风还会早到几百毫秒），识别率会
        明显变差 —— 这个「双份」曾被认为是"千问不认虚拟声卡"。
        所以：只有「按住键盘语音键、且遥控器没在说话」时才直通。
        """
        while not self.stop_flag.is_set():
            if self.relay_obj:
                vks = self.voice.mods + [self.voice.key] if self.voice.ok else []
                # `all` 而不是 `any`：组合键要**整组**按住才算"在按语音键"。
                # 写成 any 的话，只要碰一下 Ctrl（很多组合键的修饰键）就开直通，
                # 真实麦克风会被悄悄混进虚拟声卡里。
                held = vks and all(keys.key_is_down(v) for v in vks)
                self.relay_obj.active_holder = bool(held) and not bool(
                    getattr(self, "_active", False))
            await asyncio.sleep(0.05)

    # ---------- 连接 ----------
    def _offline(self, note):
        self.note = note
        self._emit("status", {"connected": False, "note": note})

    async def _loop_sessions(self):
        loop = asyncio.get_running_loop()
        self._loop = loop
        while not self.stop_flag.is_set():
            # 每个地址单独持有事件。已排队的 WinRT 回调只能唤醒旧的等待者。
            changed = asyncio.Event()

            def signal(event=changed):
                try:
                    loop.call_soon_threadsafe(event.set)
                except RuntimeError:  # 线程已退出
                    pass

            self._wakeup = signal
            addr = self.addr
            try:
                if not (addr or "").strip():
                    self._offline(i18n.L("还没填遥控器蓝牙地址（到设置页扫描一次）",
                                         "No remote address yet (scan it on the Settings page)"))
                    self._log("语音：" + self.note)
                    if not self.stop_flag.is_set():
                        await changed.wait()
                    continue
                await self._watch_remote(addr, changed, signal)
            except ImportError as e:
                self._offline(i18n.L(f"缺依赖（{e}）—— 装完依赖重启客户端即可",
                                     f"Missing dependency ({e}) — install it and restart the client"))
                self._log("语音：" + self.note)
                return
            except Exception as e:
                # 例如刚开机蓝牙电台尚未就绪。只重建 Windows 监听，不探测 GATT。
                self._offline(i18n.L("无法监听遥控器，请检查蓝牙和配对",
                                     "Cannot monitor the remote. Check Bluetooth and pairing."))
                self._log(f"语音：Windows 连接监听失败 {type(e).__name__}: {e}")
                if not self.stop_flag.is_set() and addr == self.addr:
                    try:
                        await asyncio.wait_for(changed.wait(), 15)
                    except asyncio.TimeoutError:
                        pass
            finally:
                self._wakeup = None

    async def _watch_remote(self, addr, changed, signal):
        from winrt.windows.devices.bluetooth import BluetoothConnectionStatus, BluetoothLEDevice

        number = int(addr.replace(":", "").replace("-", ""), 16)
        device = await asyncio.wait_for(BluetoothLEDevice.from_bluetooth_address_async(number), 3)
        if device is None:
            raise RuntimeError("Windows 未找到已配对的遥控器")

        # 同一轮循环可能先后收到断开和上线。即使最终读到在线，也要淘汰旧会话。
        dropped = threading.Event()

        def on_link(sender, _):
            try:
                if sender.connection_status != BluetoothConnectionStatus.CONNECTED:
                    dropped.set()
            except (OSError, RuntimeError):
                dropped.set()
            signal()

        def online():
            return not dropped.is_set() and device.connection_status == BluetoothConnectionStatus.CONNECTED

        token = None
        try:
            # 先注册再读当前状态，覆盖启动时已连接以及恰好在注册时上线的情况。
            token = device.add_connection_status_changed(on_link)
            failures = 0
            waiting_since = None
            self._idle_before_drop = False
            loop = asyncio.get_running_loop()
            retry_at = 0
            while not self.stop_flag.is_set() and self.addr == addr:
                changed.clear()
                if self.voice_spec != self.voice.spec:
                    self._idle_before_drop = False
                    failures = 0
                if dropped.is_set():
                    dropped.clear()
                    self.invalidate_mapped_presses()
                    self._reconnect_press = None
                    failures = 0
                await self._apply_voice_spec()
                if not online():
                    self._reconnect_press = None
                    failures = 0
                    if waiting_since is None:
                        waiting_since = loop.time()
                        self._offline(i18n.L("等待 Windows 连接遥控器（按任意键唤醒）",
                                             "Waiting for Windows to connect the remote. Press any button to wake it."))
                        self._log("语音：" + self.note)
                    # 在休眠时准备输入法，避免唤醒后才冷启动豆包助手。
                    await self._prepare_voice_key()
                    await changed.wait()
                    continue

                if not failures:
                    self._log("语音：Windows 已连接遥控器，正在初始化 ATVV")
                    started = time.monotonic()
                    # 启动、短暂闪断、录音中掉线、同一次上线的重试都不补松手。
                    self._wake_deadline = 0.0
                    if (self._idle_before_drop and waiting_since is not None
                            and loop.time() - waiting_since >= self.WAKE_MIN_OFFLINE):
                        self._wake_deadline = loop.time() + ToggleSession.AUDIO_TIMEOUT
                    waiting_since = None
                    self._idle_before_drop = False
                if failures > len(self.ONLINE_RETRIES):
                    self._offline(i18n.L("语音初始化失败，请重启客户端或等待遥控器重新连接",
                                         "Voice setup failed. Restart the client or reconnect the remote."))
                    await changed.wait()
                    continue
                if failures:
                    delay = retry_at - time.monotonic()
                    if delay > 0:
                        try:
                            await asyncio.wait_for(changed.wait(), delay)
                            continue
                        except asyncio.TimeoutError:
                            pass

                await self._prepare_voice_key()
                if (self.stop_flag.is_set() or self.addr != addr or self.voice_spec != self.voice.spec
                        or not online()):
                    continue
                ok = await self._run_online(addr, online, changed, cached=not failures, started=started)
                failures = 0 if ok or self.voice_spec != self.voice.spec else failures + 1
                if 0 < failures <= len(self.ONLINE_RETRIES):
                    retry_at = time.monotonic() + self.ONLINE_RETRIES[failures - 1]
        finally:
            self._reconnect_press = None
            try:
                if token is not None:
                    device.remove_connection_status_changed(token)
            finally:
                device.close()

    async def _run_online(self, addr, online, changed, cached, started):
        disconnected = asyncio.Event()

        async def interrupted():
            while True:
                changed.clear()
                if not online():
                    disconnected.set()
                    return
                if (self.stop_flag.is_set() or self.addr != addr
                        or (not self.connected and self.voice_spec != self.voice.spec)):
                    return
                await changed.wait()

        # 初始化中掉线必须取消并等 Bleak 释放会话。已开始的录音仍走正常的关麦流程。
        session = asyncio.create_task(self._session(addr, disconnected, cached, online, started))
        control = asyncio.create_task(interrupted())
        try:
            done, _ = await asyncio.wait((session, control), return_when=asyncio.FIRST_COMPLETED)
            if control in done:
                await control
                if not self.connected:
                    return False
            await session
            return self.connected
        except ImportError:
            raise
        except asyncio.TimeoutError:
            self._log("语音：ATVV 初始化超时")
            return False
        except Exception as e:
            self._log(f"语音：ATVV 初始化或会话异常 {type(e).__name__}: {e}")
            hint = pairing_hint(type(e).__name__, str(e))
            if hint and hint != getattr(self, "_last_hint", None):
                self._last_hint = hint
                self._log(hint)
            return False
        finally:
            control.cancel()
            session.cancel()
            await asyncio.gather(control, session, return_exceptions=True)
            await self._end_session(addr)

    async def _end_session(self, addr):
        self.invalidate_mapped_presses()
        toggle, self._toggle = self._toggle, None
        self._idle_before_drop = bool(
            toggle and self.connected and toggle.phase == "idle" and not self._active
            and (toggle.last_signal is None or toggle.now() - toggle.last_signal >= toggle.AUDIO_TIMEOUT)
            and self.addr == addr and self.voice_spec == self.voice.spec)
        try:
            if toggle:
                if self.stop_flag.is_set():
                    note = i18n.L("客户端已停止", "Client stopped")
                elif addr != self.addr or self.voice_spec != self.voice.spec:
                    note = i18n.L("语音配置已切换", "Voice settings changed")
                else:
                    note = i18n.L("遥控器连接已中断", "Remote connection interrupted")
                await toggle.shutdown(note)
        finally:
            self.connected = False
            if self._active:
                self._active = False
                self._emit("key", {"id": "voice", "down": False})
            self.voice.release()
            client, self._client = self._client, None
            if client is not None:
                try:
                    await client.disconnect()
                except Exception as e:
                    self._log(f"语音：关闭连接失败 {type(e).__name__}: {e}")
            if not self.stop_flag.is_set():
                self._offline(self.note)

    async def _subscribe(self, addr, disconnected, cached, online):
        from bleak import BleakClient
        from bleak.backends.device import BLEDevice

        if self.stop_flag.is_set() or self.addr != addr or not online():
            return False

        loop = asyncio.get_running_loop()

        def on_disconnect(client):
            if client is self._client:
                loop.call_soon_threadsafe(disconnected.set)

        # WinRT 从 BLEDevice 的地址创建 requester。传字符串会触发 Bleak 隐式扫描。
        device = BLEDevice(addr, "Chromecast Remote", None)
        self.note = i18n.L("正在连接语音服务…", "Connecting to the voice service…")
        start = time.monotonic()
        client = self._client = BleakClient(
            device, disconnected_callback=on_disconnect, timeout=10.0,
            services=[ATVV_SERVICE] if cached else None,
            winrt={"use_cached_services": cached})
        await client.connect()
        if self.stop_flag.is_set() or self.addr != addr or disconnected.is_set() or not online():
            return False
        source = "优先缓存" if cached else "完整查询"
        self._log(f"语音：ATVV 服务发现（{source}）耗时 {(time.monotonic() - start) * 1000:.0f} ms")

        chars, uuids = [], []
        for service in client.services:
            uuids.append(str(service.uuid).lower()[:8])
            chars.extend(service.characteristics)

        def find(prefix):
            for c in chars:
                if str(c.uuid).lower().startswith(prefix):
                    return c
            return None

        audio, status = find(ATVV_AUDIO), find(ATVV_STATUS)
        ctl = find(ATVV_CTL)
        if not (audio and status) or (self.voice.mode == "toggle" and not ctl):
            self.note = i18n.L("暂时读不到语音服务（ATVV）",
                               "Voice service (ATVV) is currently unavailable")
            self._log(f"语音：缺少 ATVV 特征（本次枚举到 {len(uuids)} 个服务："
                      f"{', '.join(uuids) or '空'}）")
            return False

        if self.sink:
            self.sink.reset()

        toggle = self._toggle = ToggleSession(self, client, ctl) if self.voice.mode == "toggle" else None
        if toggle and cached:
            toggle.wake_deadline = self._wake_deadline
        if toggle:
            toggle.restore_press()
            pending, self._waiting_toggle = self._waiting_toggle, None
            if pending:
                self._mapped_press(*pending)

        def on_status(_c, data: bytearray):
            if data and self._client is client and not disconnected.is_set():
                if toggle:
                    toggle.status(bytes(data))
                elif not self.stop_flag.is_set() and self.addr == addr:
                    self._on_status(bytes(data))

        def on_audio(_c, data: bytearray):
            if self._client is not client or disconnected.is_set():
                return
            if toggle:
                toggle.audio(data)
                return
            self.frames += 1
            self._session_frames += 1
            if self.sink:
                try:
                    self.sink.feed_adpcm(bytes(data))
                except Exception:
                    pass

        # 点按先接收按键信号，覆盖启用音频通知期间的首次按下和松开。
        # 按住说话仍先接收音频，避免漏掉开头的帧。
        if toggle:
            await client.start_notify(status, on_status)
        await client.start_notify(audio, on_audio)
        if not toggle:
            await client.start_notify(status, on_status)
        if toggle:
            await toggle.negotiate()
            while toggle.capable is None and client.is_connected and not disconnected.is_set():
                toggle.wake.clear()
                await toggle.poll()
                if toggle.capable is None:
                    await toggle.wait()
            if not toggle.capable:
                self._log("语音：" + self.note)
                return False
        elif ctl:
            try:
                await client.write_gatt_char(ctl, bytes([0x0A, 0x00, 0x04, 0x00, 0x01]),
                                             response=False)
            except Exception as e:
                self._log(f"语音：GET_CAPS 发送失败（不影响收流）: {e}")

        return True

    async def _session(self, addr, disconnected, cached, online, started):
        # 超时只覆盖上线后的初始化，包含订阅和点按能力确认，不限制空闲和录音时长。
        if not await asyncio.wait_for(self._subscribe(addr, disconnected, cached, online),
                                      self.SETUP_TIMEOUT):
            return
        client, toggle = self._client, self._toggle
        if disconnected.is_set() or not client.is_connected or not online():
            self.note = i18n.L("已断开", "Disconnected")
            return
        if self.stop_flag.is_set() or self.addr != addr:
            return
        self.connected = True
        self._log(f"语音：Windows 连接确认至 ATVV 就绪耗时 {(time.monotonic() - started) * 1000:.0f} ms")
        if not toggle:
            self.note = i18n.L("已连接", "Connected")
        self._emit("status", {"connected": True, "note": self.note})

        how = "按一下" if self.voice.mode in ("tap", "toggle") else "按住"
        if self.voice.ok:
            self._log(f"语音：语音键目标 = {how} {self.voice.label}")
        else:
            self._log(f"语音：✗ 认不出语音键目标 {self.voice_spec} —— 语音键不会发任何键")
        if not toggle:
            self._log("语音：就绪 —— 按住遥控器【语音键】说话，松开即停")

        while (not self.stop_flag.is_set() and not disconnected.is_set()
               and client.is_connected):
            if self.addr != addr:
                return
            if self.voice_spec != self.voice.spec:
                if (toggle or self.voice_spec.get("mode") == "toggle" or self.voice.bridge
                        or self.voice_spec.get("provider") in ("doubao", "doubao-keyboard")):
                    return
                await self._apply_voice_spec()
            await self._prepare_voice_key()
            if toggle:
                toggle.wake.clear()
                await toggle.poll()
                if toggle.reconnect:
                    return
                await toggle.wait()
            else:
                await asyncio.sleep(0.5)
        if not self.stop_flag.is_set():
            self._log("语音：连接已断开")
        self.note = i18n.L("已断开", "Disconnected")

    # ---------- 语音键事件 ----------
    def _on_status(self, b: bytes):
        active = getattr(self, "_active", False)
        if b[0] == 0x04 and not active:
            if self.voice_spec != self.voice.spec:
                return
            self._active = True
            self.sessions += 1
            self._session_frames = 0
            self._emit("key", {"id": "voice", "down": True})
            self._log(f"语音：▼ 开始（第 {self.sessions} 次会话）")
            if self.voice.mode == "tap":
                self.voice.tap()
            else:
                if not self.voice.press():
                    self._log(self.voice.error or "语音快捷键发送失败")
                    self._emit("status", {"connected": self.connected, "note": self.voice.error})
        elif b[0] == 0x00 and active:
            self._active = False
            self._emit("key", {"id": "voice", "down": False})
            if not self.voice.release():
                self._log(self.voice.error)
            n = self._session_frames
            self._log(f"语音：▲ 结束（本段 {n} 帧音频 ≈ {n / 62.5:.1f}s）")
            if n < 20:
                # 按键通了、但遥控器没送音频 —— 这是另一类问题（没真正进录音态），
                # 跟「语音键读不到」完全不是一回事，日志里必须分开说。
                self._log("语音：⚠ 音频帧太少 —— 遥控器没在送音频（多半没真正进录音态）")
            elif self.sink is None:
                self._log("语音：⚠ 音频出口还没就绪，这段没送出去（看护任务正在重试）")
        elif b[0] not in (0x00,):
            # 既不是"开始说话"(0x04) 也不是"结束"(0x00)：把原始字节打出来。
            # 遥控器换过固件/重新配对之后，通知里的操作码**有可能不一样** ——
            # 以前这种情况会被静默丢掉，表现就是"按语音键日志一行都没有"，
            # 让排查变成瞎猜。这里留一行原始帧，一眼就能看出它到底发了什么。
            self._log(f"语音：未识别的状态帧 {b.hex()}（首字节 0x{b[0]:02x}）")

    def stop(self):
        self.stop_flag.set()
        self._wake_monitor()
