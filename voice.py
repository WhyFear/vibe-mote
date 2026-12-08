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
        self.caps_due = None
        self.pending_press = None
        self.pending_press_due = 0.0
        self.pending_release = False
        self.phase = "idle"
        self.stream_id = None
        self.last_press_id = None
        self.sync = None
        self.started_at = None
        self.shortcut_sent = False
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
        return (not self.exiting and not self.role.stop_flag.is_set()
                and self.role.voice_spec == self.key.spec and self.role.addr == self.addr)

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
        if op == 0x0B:
            self.caps_due = None
            pending_press, self.pending_press = self.pending_press, None
            self.capable = (self.can_write and len(data) >= 7 and data[1:3] == b"\x01\x00"
                            and bool(data[3] & 0x02) and data[4] == 0x03)
            self.role._log(f"语音：点按 ATVV CAPS {data.hex()}")
            if self.phase == "idle" and not self.exiting:
                if self.capable:
                    self.role._log("语音：就绪 —— 点按模式，按一次开始，再按一次结束")
                    self.note(i18n.L("点按就绪 · 按语音键开始", "Toggle ready · press to start"))
                    if pending_press and self.now() < self.pending_press_due:
                        self.start_press(*pending_press)
                        if self.pending_release and self.phase == "holding":
                            self.reopen_stream(self.now() + self.AUDIO_TIMEOUT)
                        self.wake.set()
                else:
                    self.note(i18n.L("点按需要 ATVV 1.0、16 kHz 和按住说话能力",
                                     "Toggle requires ATVV 1.0, 16 kHz and hold-to-talk support"))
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
            self.finish(i18n.L("遥控器拒绝续流", "Remote refused to reopen the microphone"))

    def audio_started(self, reason, codec, stream_id):
        self.role._log(f"语音：点按 ATVV START reason={reason:#04x} codec={codec:#04x} "
                       f"stream={stream_id} rx={self.received_frames}")
        if reason == 0x03 and 1 <= stream_id <= 0x80:
            if stream_id == self.last_press_id:
                return
            self.last_press_id = stream_id
            if self.phase == "closing":
                self.stream_id = stream_id
                self.close_pending.add(stream_id)
            elif self.phase != "idle":
                self.stream_id = stream_id
                self.finish(i18n.L("点按结束", "Finished by remote button"))
            elif self.capable:
                self.start_press(codec, stream_id)
            elif self.capable is None and self.can_start():
                # A press can arrive as soon as status notifications are subscribed.
                now = self.now()
                if self.pending_press and now < self.pending_press_due:
                    self.pending_press = None
                else:
                    self.pending_press = (codec, stream_id)
                    self.pending_press_due = now + self.AUDIO_TIMEOUT
                    if self.caps_due is not None:
                        self.pending_press_due = min(self.pending_press_due, self.caps_due)
                    self.pending_release = False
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

    def start_press(self, codec, stream_id):
        if not self.can_start():
            return
        self.stream_id = stream_id
        if codec != 0x02 or not self.role.sink or not self.role.sink.alive:
            self.finish(i18n.L("点按不可用：16 kHz 音频出口未就绪",
                               "Toggle unavailable: 16 kHz audio output is not ready"))
        elif self.key.ready:
            self.phase = "holding"
            self.started_at = self.now()
            self.audio_due = self.started_at + self.AUDIO_TIMEOUT
            self.reset_decoder()
            self.role._session_frames = 0
            self.role.sessions += 1
            self.role._active = True
            if self.role.relay_obj:
                self.role.relay_obj.active_holder = False
            self.role._emit("key", {"id": "voice", "down": True})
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
                if self.key.toggle:
                    self.start_checked = False
                    self.start_task = asyncio.create_task(self.key.toggle.begin(
                        self.key.pulse_doubao,
                        lambda: self.can_start() and self.phase != "closing"))
                    self.note(i18n.L("正在启动豆包听写…", "Starting Doubao dictation…"))
                else:
                    if not self.key.tap():
                        self.finish(i18n.L("语音快捷键发送失败", "Could not send the voice shortcut"))
                        return
                    self.note(i18n.L("点按收音中 · 再按一次结束", "Listening · press again to finish"))
                self.shortcut_sent = True
            self.phase = "streaming"
            self.extend_due = now + self.KEEPALIVE
            self.refresh_due = now + self.STREAM_REFRESH
            self.role._log(f"语音：点按续流已收到音频 stream={self.stream_id} "
                           f"rx={self.received_frames}")
            self.wake.set()

    def finish(self, note):
        if self.phase == "closing":
            return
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
            self.role._active = False
            self.role._emit("key", {"id": "voice", "down": False})
        self.phase = "idle"
        self.stream_id = self.sync = None
        self.note(self.finish_note)
        self.role._log(f"语音：{self.finish_note} · "
                       f"本段 {self.role._session_frames} 帧 rx={self.received_frames}")

    async def poll(self):
        now = self.now()
        if self.start_task and self.start_task.done() and not self.start_checked:
            self.start_checked = True
            if self.start_task.cancelled() or not self.start_task.result():
                self.finish(self.key.error or i18n.L("豆包启动已取消", "Doubao startup cancelled"))
            elif self.phase != "closing":
                self.note(i18n.L("点按收音中 · 再按一次结束", "Listening · press again to finish"))
        if (self.key.toggle and self.start_checked and self.shortcut_sent and self.phase != "closing"
                and not await self.key.toggle.observe()):
            self.finish(self.key.error or i18n.L("豆包录音已结束", "Doubao capture ended"))
        if self.caps_due is not None and now >= self.caps_due:
            self.capable = False
            self.caps_due = self.pending_press = None
            self.note(i18n.L("点按不可用：遥控器未确认语音能力",
                             "Toggle unavailable: no remote voice capability response"))
        if self.started_at is not None and self.phase != "closing":
            if now >= self.started_at + self.MAX_DURATION:
                self.finish(i18n.L("已到 5 分钟录音上限", "Reached the 5-minute recording limit"))
            elif now >= self.audio_due or (self.phase == "refreshing" and now >= self.refresh_due):
                self.finish(i18n.L("遥控器音频超时", "Remote audio timed out"))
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
        try:
            await self.write(command)
            if command[0] == 0x0C:
                self.role._log("语音：点按 ATVV MIC_OPEN")
        except Exception as e:
            self.role._log(f"语音：点按 ATVV 写入失败 {command.hex()} {e!r}")
            self.finish(i18n.L("遥控器语音控制失败", "Remote voice command failed"))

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
        self._poke = threading.Event()      # 遥控器有按键活动 → 立刻重试连接
        self.sink = None
        self.relay_obj = None
        self.connected = False
        self.note = i18n.L("未启动", "Not started")
        self.sessions = 0
        self.frames = 0
        self.misses = 0
        self._session_frames = 0
        self._active = False
        self._cable_warned = False
        self._relay_warned = False
        self._audio_task = None
        self._watch = None
        self._client = None
        self._toggle = None

    # ---------- 对外 ----------
    def poke(self):
        """遥控器刚有按键活动 —— 现在它醒着，立刻重试一次连接。

        为什么关键：BLE 外设只在刚醒的一小段时间里能被连上（之后又睡，
        或被系统 HID 拿走那唯一的连接），而失败退避最长要等 45 秒 ——
        靠"等"就把窗口全错过去了。按键钩子（keys.KeyTap.on_activity）负责叫醒这里。
        """
        self._poke.set()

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
        self._addr_warned = False
        self._no_addr = not new
        self._fails = 0
        self.poke()                      # 停止退避，马上按新地址试一次
        return True

    def _emit(self, kind, payload=None):
        try:
            self.on_event(kind, payload)
        except Exception:
            pass

    def _log(self, msg):
        self._emit("log", msg)

    def set_voice_spec(self, spec):
        if spec:
            self.voice_spec = dict(spec)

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
            await asyncio.to_thread(key.prepare)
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
    async def _try_connect(self, device, on_disconnect):
        from bleak import BleakClient

        client = BleakClient(device, disconnected_callback=on_disconnect, timeout=10.0,
                             winrt={"use_cached_services": False})
        self._client = client
        try:
            # 等 Bleak 完成 WinRT 的超时清理，再扫描或创建下一条连接。
            await client.connect()
        except (TimeoutError, asyncio.TimeoutError):
            self._log("语音：连接超时 —— 遥控器可能在休眠")
        except Exception as e:
            self._log(f"语音：连接失败 {type(e).__name__}: {e}")
        else:
            return client
        await self._close_current()
        return None

    async def _close_current(self):
        """释放当前 GATT 会话和订阅。"""
        c, self._client = self._client, None
        if c is None:
            return
        try:
            await c.disconnect()
        except Exception as e:
            self._log(f"语音：关闭连接失败 {type(e).__name__}: {e}")

    async def _loop_sessions(self):
        while not self.stop_flag.is_set():
            await self._apply_voice_spec()
            await self._prepare_voice_key()
            addr = self.addr
            try:
                await self._session()
            except asyncio.CancelledError:
                raise
            except (ImportError, ModuleNotFoundError) as e:
                # 依赖没装：每 3 秒重试一万次也没用，只会把日志刷爆。
                # 明确停下来说清楚该干什么。
                self.note = i18n.L(
                    f"缺依赖（{e}）—— 装完依赖重启客户端即可",
                    f"Missing dependency ({e}) — install dependencies, then restart the client")
                self._emit("status", {"connected": False, "note": self.note})
                self._log(f"语音：{self.note}；本角色已停止（不会反复重试）")
                return
            except Exception as e:
                self._log(f"语音：连接异常 {type(e).__name__}: {e}")
                hint = pairing_hint(type(e).__name__, str(e))
                if hint and hint != getattr(self, "_last_hint", None):
                    self._last_hint = hint
                    self._log(hint)
            finally:
                toggle, self._toggle = self._toggle, None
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
                    await self._close_current()
            if self.stop_flag.is_set():
                break
            self._emit("status", {"connected": False, "note": self.note})
            if addr != self.addr or self.voice_spec != self.voice.spec:
                continue
            # 语音订阅成功才重置退避，避免 Windows 蓝牙栈积压重复请求。
            if getattr(self, "_no_addr", False):
                # 还没填遥控器地址：这不是"连不上"，别拿它刷"已连续 N 次没连上"
                # （新用户首启会看到这条，容易误读成程序坏了）。
                fails = getattr(self, "_fails", 0)
                delay = 10.0
            else:
                fails = 0 if getattr(self, "_session_ok", False) else getattr(self, "_fails", 0) + 1
                self._fails = fails
                delay = min(3.0 * (2 ** min(fails, 4)), 45.0)
                if fails >= 8 and fails % 8 == 0:
                    self._log(f"语音：已连续 {fails} 次没连上，退避到 {delay:.0f} 秒；"
                              f"若一直这样，关开一次蓝牙开关再重试")
            # 等退避，但遥控器一有按键活动就立刻重试（那会儿它刚醒，成功率最高）
            end = time.time() + delay
            while (time.time() < end and not self.stop_flag.is_set()
                   and not self._poke.is_set()):
                await asyncio.sleep(0.2)
            if self._poke.is_set():
                self._poke.clear()
                self._log("语音：遥控器有按键活动 —— 不再退避，立刻重试连接")

    async def _device_with_details(self):
        """不靠广播拿到设备对象，塞进 BLEDevice.details。

        为什么必须这么做（真机实测）：BLE 外设只接受**一个**连接。Windows 的 HID
        栈一旦拿住遥控器，它就不再广播 —— 同一秒里"按键能进 Windows、扫描却什么都
        看不到"。而原来的流程是「details=None 硬连 → 扫广播 → 再连」，于是只要
        HID 拿着连接，**扫不到就永远连不上**，一卡就是一整晚（重启程序、重启电脑都
        治不好，因为开机自启起来立刻又进这个循环）。

        Windows 自己有配对记录，`FromBluetoothAddressAsync` 拿设备对象**不需要广播**，
        把对象塞进 details 后 bleak 就能直接连（实测这一步能走到真正的 connect）。
        """
        try:
            from winrt.windows.devices.bluetooth import BluetoothLEDevice
            from bleak.backends.device import BLEDevice
        except Exception:
            return None
        try:
            n = int(str(self.addr).replace(":", "").replace("-", ""), 16)
        except Exception:
            return None
        try:
            dev = await BluetoothLEDevice.from_bluetooth_address_async(n)
        except Exception as e:
            self._log(f"语音：按地址取设备对象失败 {type(e).__name__}: {e}")
            return None
        if dev is None:
            return None
        h = "%012X" % int(dev.bluetooth_address)
        mac = ":".join(h[i:i + 2] for i in range(0, 12, 2))
        return BLEDevice(mac, dev.name or "Chromecast Remote", dev)

    async def _session(self):
        from bleak import BleakScanner
        from bleak.backends.device import BLEDevice

        self._session_ok = False
        addr = self.addr
        if not (addr or "").strip():
            # 出厂默认地址是空的（不把开发机那支遥控器的地址写进公开仓库），
            # 所以新用户第一次启动会走到这里：说清楚该干什么，别刷超时。
            self._no_addr = True
            if not getattr(self, "_addr_warned", False):
                self._addr_warned = True
                self._log("语音：还没填遥控器蓝牙地址 —— 到「设置」点「扫描」选中它，或直接粘贴地址")
            self.note = i18n.L("还没填遥控器蓝牙地址（到设置页扫描一次）",
                               "No remote address yet (scan it on the Settings page)")
            return
        self._no_addr = False
        self._log(f"语音：连接遥控器 {addr} …")
        dev = await self._device_with_details()
        if dev is None:
            dev = BLEDevice(addr, "Chromecast Remote", None)
        loop = asyncio.get_running_loop()
        disconnected = asyncio.Event()

        def on_disconnect(client):
            if client is self._client:
                loop.call_soon_threadsafe(disconnected.set)

        client = await self._try_connect(dev, on_disconnect)
        if client is None and not self.stop_flag.is_set():
            # 兜底：扫一次（只在设备正好在广播时有用；HID 拿着连接时它不会广播）
            self._log("语音：直连没成，扫一次看它在不在广播（它平时不广播，属正常）…")
            found = None
            try:
                found = await BleakScanner.find_device_by_address(addr, timeout=4.0)
            except Exception as e:
                self._log(f"语音：扫描异常 {type(e).__name__}: {e}")
            if found is None:
                self._log("语音：没扫到遥控器广播 —— 重试连接")
            if not self.stop_flag.is_set():
                client = await self._try_connect(found or dev, on_disconnect)

        if client is None:
            self.note = i18n.L(
                "未连上（按一下遥控器任意键会重试；一直不行就点「重置蓝牙电台」）",
                "Not connected (press any remote button to retry; if it keeps failing use "
                "“Reset Bluetooth radio”)")
            return
        if self.stop_flag.is_set() or self.addr != addr:
            return
        self._log(f"语音：已连接遥控器 {addr}")
        self.note = i18n.L("正在连接语音服务…", "Connecting to the voice service…")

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
        if not (audio and status):
            self.misses += 1
            self.note = i18n.L("暂时读不到语音服务（ATVV）",
                               "Voice service (ATVV) is currently unavailable")
            self._log(f"语音：缺少 ATVV 特征（本次枚举到 {len(uuids)} 个服务："
                      f"{', '.join(uuids) or '空'}）")
            if self.misses == 3:
                self._log(i18n.L(
                    "语音：连续 3 次读不到 ATVV，将继续重试。若一直未恢复，可点「重启整个客户端」。",
                    "Voice: ATVV was missing three times. Retrying. If it stays unavailable, "
                    "use “Restart the whole client”."))
            return

        if self.sink:
            self.sink.reset()

        toggle = self._toggle = ToggleSession(self, client, ctl) if self.voice.mode == "toggle" else None

        def on_status(_c, data: bytearray):
            if data and self._client is client and not disconnected.is_set():
                if toggle:
                    toggle.status(bytes(data))
                elif not self.stop_flag.is_set():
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

        # 音频订阅必须先于状态订阅，避免丢掉起始帧
        await client.start_notify(audio, on_audio)
        await client.start_notify(status, on_status)
        if toggle:
            await toggle.negotiate()
        elif ctl:
            try:
                await client.write_gatt_char(ctl, bytes([0x0A, 0x00, 0x04, 0x00, 0x01]),
                                             response=False)
            except Exception as e:
                self._log(f"语音：GET_CAPS 发送失败（不影响收流）: {e}")

        if disconnected.is_set() or not client.is_connected:
            self.note = i18n.L("已断开", "Disconnected")
            return
        if self.stop_flag.is_set():
            return
        self.misses = 0
        self._session_ok = True
        self.connected = True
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
