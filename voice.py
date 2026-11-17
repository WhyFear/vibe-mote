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
import math
import threading
import time

import i18n
import keys

ADDR_DEFAULT = ""

ATVV_CTL = "ab5e0002"
ATVV_AUDIO = "ab5e0003"
ATVV_STATUS = "ab5e0004"

SR_IN, SR_OUT = 16000, 48000


def probe_mic(seconds=1.0):
    """读一秒**系统默认输入设备**，报出峰值 —— 给"声音输入不进去"这类问题定性。

    为什么要它：用户报"不管电脑麦克风阵列还是遥控器，电平都是 0"时，第一件要分清的是
    **系统这边本来就没声音**（隐私设置/设备静音/驱动卡死/硬件静音键）还是**我们没读到**。
    这里用和普通应用完全一样的方式（WASAPI 默认输入端点）读一秒，把原始峰值写进日志 ——
    连 0 都是 0 的话，就是系统侧的事，跟本程序无关。

    ⚠ 不用 sd.rec / numpy：本项目刻意不依赖 numpy（声音处理是纯 Python），
    所以走 RawInputStream + int16 字节，峰值用标准库 array 算。
    """
    import sounddevice as sd
    from array import array
    try:
        dev = sd.default.device[0]
    except Exception:
        dev = None
    name = i18n.L("（没有默认输入设备）", "(no default input device)")
    try:
        if dev is not None and int(dev) >= 0:
            name = str(sd.query_devices(int(dev))["name"])
    except Exception:
        pass
    frames = max(1, int(16000 * seconds))
    try:
        with sd.RawInputStream(device=dev, samplerate=16000, channels=1,
                               dtype="int16", blocksize=1600) as st:
            raw = bytes(st.read(frames)[0])
        a = array("h")
        a.frombytes(raw[:len(raw) - (len(raw) % 2)])
        peak = max((abs(v) for v in a), default=0)
    except Exception as e:
        return i18n.L(f"麦克风自检失败：{type(e).__name__}: {e}",
                      f"Microphone self-check failed: {type(e).__name__}: {e}")
    lvl = 100.0 * peak / 32768.0
    if lvl < 0.5:
        verdict = i18n.L(
            "→ 读数几乎是 0，说明**系统这边就没有声音进来**（跟本程序无关）。按顺序查："
            "① 设置 → 隐私和安全性 → 麦克风（允许访问 + 允许桌面应用）；"
            "② 该设备的「级别」有没有被拉到 0 或被静音；"
            "③ 笔记本的**麦克风静音键/指示灯**（硬件静音会让所有输入都是 0）；"
            "④ 重启一次电脑（音频驱动卡死时只有重启能救）；"
            "⑤ 关掉可能独占麦克风的其他程序（会议/变声/OBS）。",
            "→ Essentially 0, which means **no audio is reaching Windows at all** (nothing to do "
            "with this program). Check in order: (1) Settings → Privacy & security → Microphone "
            "(allow access + allow desktop apps); (2) that device's Level slider / mute; (3) a laptop's "
            "microphone-mute key or LED (hardware mute zeroes every input); (4) reboot (a stuck audio "
            "driver only recovers on reboot); (5) close programs that may hold the mic exclusively "
            "(meetings / voice changers / OBS).")
    else:
        verdict = i18n.L("→ 电平正常（对着麦克风说话时应有明显读数）。",
                         "→ Level looks normal (talking into the mic should read clearly).")
    return i18n.L(
        f"麦克风自检：默认输入设备「{name}」，{seconds:.0f} 秒内峰值 {lvl:.1f}%"
        f"（原始 {peak}/32768）。{verdict}"
        + _cable_naming_hint(),
        f"Microphone self-check: default input “{name}”, peak over {seconds:.0f}s is {lvl:.1f}% "
        f"(raw {peak}/32768). {verdict}"
        + _cable_naming_hint(en=True))


def _dev_name(idx):
    """设备索引 → 名字（find_cable 返回的是索引；日志给用户看要用名字）。"""
    try:
        import sounddevice as sd
        return str(sd.query_devices(int(idx))["name"])
    except Exception:
        return ""


def _cable_naming_hint(en=False):
    """把 VB-CABLE 那对"反直觉"的名字说清楚 —— 每个用户都会问一次。"""
    try:
        cable_in, cable_out = find_cable()
    except Exception:
        cable_in = cable_out = None
    n_in = _dev_name(cable_in) or "CABLE Input"
    n_out = _dev_name(cable_out) or "CABLE Output"
    if not (cable_in is not None or cable_out is not None):
        return ""
    if en:
        return (f" Note: VB-CABLE names its ends from the cable's point of view — "
                f"「{n_in}」 shows up under **Playback** (programs write into it) "
                f"and 「{n_out}」 shows up under **Recording** (programs read from it). "
                f"So the IME must pick the Output end: this program writes into the Input end.")
    return (f" 注：VB-CABLE 的名字是「从线缆角度」起的 —— "
            f"「{n_in}」出现在**播放设备**里（程序往里写），"
            f"「{n_out}」出现在**录制设备**里（程序从它读）。"
            f"所以输入法要选的是 **Output** 那一个：本程序往 Input 那一端写。")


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
FRAME_BYTES = 128
# 高通截止频率：人声主体在 300–3400 Hz，男声基频最低 ~85 Hz，
# 所以 100 Hz 既安全又够用（ASR 前端一般 80–100 Hz 起）。
# 实测不切的时候 0–50 Hz 占了 7.4% 的能量、还有 ±600 的直流漂移在带偏 AGC。
HP_FC = 100.0

STEP_TABLE = [
    7, 8, 9, 10, 11, 12, 13, 14, 16, 17, 19, 21, 23, 25, 28, 31, 34, 37, 41, 45,
    50, 55, 60, 66, 73, 80, 88, 97, 107, 118, 130, 143, 157, 173, 190, 209, 230,
    253, 279, 307, 337, 371, 408, 449, 494, 544, 598, 658, 724, 796, 876, 963,
    1060, 1166, 1282, 1411, 1552, 1707, 1878, 2066, 2272, 2499, 2749, 3024, 3327,
    3660, 4026, 4428, 4871, 5358, 5894, 6484, 7132, 7845, 8630, 9493, 10442,
    11487, 12635, 13899, 15289, 16818, 18500, 20350, 22385, 24686, 27086, 29794,
    32767,
]
INDEX_TABLE = [-1, -1, -1, -1, 2, 4, 6, 8, -1, -1, -1, -1, 2, 4, 6, 8]


# ============================================================ 音频元件
class ImaDecoder:
    """跨帧连续的 IMA/DVI ADPCM 解码器，输出 int16 列表。

    ATVV 是**高 nibble 先**（与 IMA 标准相反）。写反了会让
    直流偏移到 43.8% 满量程 —— 这是判断 nibble 顺序的决定性证据。
    """

    def __init__(self):
        self.predictor = 0
        self.index = 0

    def reset(self, predictor=0, index=0):
        self.predictor = predictor
        self.index = index

    def decode(self, data: bytes) -> list:
        pred, idx = self.predictor, self.index
        out = []
        for byte in data:
            for nib in (byte >> 4, byte & 0x0F):
                step = STEP_TABLE[idx]
                diff = step >> 3
                if nib & 1:
                    diff += step >> 2
                if nib & 2:
                    diff += step >> 1
                if nib & 4:
                    diff += step
                pred = pred - diff if nib & 8 else pred + diff
                if pred > 32767:
                    pred = 32767
                elif pred < -32768:
                    pred = -32768
                idx += INDEX_TABLE[nib]
                if idx < 0:
                    idx = 0
                elif idx > 88:
                    idx = 88
                out.append(pred)
        self.predictor, self.index = pred, idx
        return out


class DcBlocker:
    """一阶高通，抹掉遥控器麦克风的直流偏置。y[n]=x[n]-x[n-1]+a*y[n-1]"""

    def __init__(self, a=0.995):
        self.a = a
        self.x1 = 0.0
        self.y1 = 0.0

    def process(self, x):
        out = []
        for v in x:
            y = v - self.x1 + self.a * self.y1
            self.x1 = v
            self.y1 = y
            out.append(y)
        return out


class HighPass:
    r"""二阶高通（RBJ biquad）：把**不属于人声的低频**整段拿掉。

    为什么需要（实测数据）：把虚拟声卡线上的语音拿去算频谱，得到
        0–20 Hz 3.4% / 20–50 Hz 4.0% / 50–100 Hz 10.5% / 100–200 Hz 17.2%
    而对照（同一套分析跑标准语音）0–50 Hz 只有 1.1%。
    更要命的是**每 170 ms 的直流均值在 ±600 之间漂移**（满量程 32768）——
    那是 IMA ADPCM 在低码率下步长自适应慢留下的**缓慢漂移**，不是人声。

    它有两个直接危害：
      · 占掉了 AGC 的动态范围：AGC 盯的是**峰值**，而峰值被这个漂移/隆隆声顶着，
        于是增益被压低，真正的人声（300–3400 Hz）反而录得偏小；
      · 识别器看的是语音特征，这些低频纯属噪声。

    人声主体在 300–3400 Hz，男声基频最低到 ~85 Hz，所以切在 100 Hz 既安全又够用
    （电话带宽的标准做法是 300 Hz 起，ASR 前端一般 80–100 Hz 起）。
    """

    def __init__(self, fc=100.0, sr=16000.0, q=0.707):
        w0 = 2.0 * math.pi * fc / sr
        cw, sw = math.cos(w0), math.sin(w0)
        alpha = sw / (2.0 * q)
        b0, b1, b2 = (1.0 + cw) / 2.0, -(1.0 + cw), (1.0 + cw) / 2.0
        a0, a1, a2 = 1.0 + alpha, -2.0 * cw, 1.0 - alpha
        self.b0, self.b1, self.b2 = b0 / a0, b1 / a0, b2 / a0
        self.a1, self.a2 = a1 / a0, a2 / a0
        self.x1 = self.x2 = self.y1 = self.y2 = 0.0

    def process(self, x):
        out = []
        b0, b1, b2, a1, a2 = self.b0, self.b1, self.b2, self.a1, self.a2
        x1, x2, y1, y2 = self.x1, self.x2, self.y1, self.y2
        for v in x:
            y = b0 * v + b1 * x1 + b2 * x2 - a1 * y1 - a2 * y2
            x2, x1 = x1, v
            y2, y1 = y1, y
            out.append(y)
        self.x1, self.x2, self.y1, self.y2 = x1, x2, y1, y2
        return out

    def reset(self):
        self.x1 = self.x2 = self.y1 = self.y2 = 0.0


class Resampler3x:
    """16k → 48k：整数倍线性插值，跨块保持相位。"""

    def __init__(self, factor=3):
        self.f = factor
        self.prev = 0.0

    def process(self, x):
        if not x:
            return []
        out = []
        prev = self.prev
        f = self.f
        for v in x:
            step = (v - prev) / f
            cur = prev
            for _ in range(f):
                cur += step
                out.append(cur)
            prev = v
        self.prev = prev
        return out


class Agc:
    """极简自动增益：跟踪近段峰值，向目标电平靠拢（带上下限）。"""

    def __init__(self, target=0.35, lo=1.0, hi=12.0, decay=0.995):
        self.target, self.lo, self.hi, self.decay = target, lo, hi, decay
        self.peak = 0.0
        self.gain = 1.0
        self.blocks = 0

    def process(self, x):
        peak = 0.0
        for v in x:
            a = v if v >= 0 else -v
            if a > peak:
                peak = a
        self.peak = max(peak, self.peak * self.decay)
        if self.blocks % 20 == 0 and self.peak > 1e-4:
            want = self.target / self.peak
            self.gain = max(self.lo, min(self.hi, want))
        self.blocks += 1
        g = self.gain
        return [v * g for v in x]


class Sink:
    """把 PCM 写进虚拟声卡的输出端点（CABLE Input）。

    用 RawOutputStream + 阻塞写：不需要 numpy，也不需要处理回调缓冲区类型。
    待播缓冲刻意留小（~200ms）—— 采集和播放是两个独立时钟，
    速率微差会让积压一路涨，延迟就变成「听到几百毫秒前的声音」。
    """

    def __init__(self, device, gain=4.0, agc=True, soft_k=0.9, on_log=None):
        self.device = device
        self.gain = gain
        self.use_agc = agc
        self.soft_k = soft_k
        self.on_log = on_log or (lambda m: None)
        self.lock = threading.Lock()
        self.buf = bytearray()
        self.max_bytes = int(SR_OUT * 0.2) * 4      # 200ms 立体声 int16
        self.stream = None
        self.thread = None
        self.run_flag = threading.Event()
        self.alive = False                  # 出口是否可用（看护任务据此重建）
        self.decoder = ImaDecoder()
        self.dc = DcBlocker()
        self.hp = HighPass(HP_FC, SR_IN)     # ★ 去掉低频漂移/隆隆声，让 AGC 盯着人声
        self.rs = Resampler3x()
        self.agc = Agc()
        self.frames = 0
        self.underruns = 0

    def start(self):
        import sounddevice as sd
        self.stream = sd.RawOutputStream(device=self.device, samplerate=SR_OUT,
                                         channels=2, dtype="int16",
                                         blocksize=int(SR_OUT * 0.02))
        self.stream.start()
        self.run_flag.set()
        self.alive = True
        self.thread = threading.Thread(target=self._pump, daemon=True, name="audio-out")
        self.thread.start()

    def _pump(self):
        chunk = int(SR_OUT * 0.02) * 4              # 20ms 立体声 int16
        silent = b"\x00" * chunk
        fails = 0
        while self.run_flag.is_set():
            with self.lock:
                if len(self.buf) >= chunk:
                    data = bytes(self.buf[:chunk])
                    del self.buf[:chunk]
                else:
                    data = silent
                    self.underruns += 1
            try:
                self.stream.write(data)
                fails = 0
            except Exception:
                # 连续半秒都写不进去 = 设备被拔了/音频服务重启了 → 判掉线，
                # 让看护任务重建一条（开机时尤其常见）。
                fails += 1
                if fails > 25:
                    self.alive = False
                    return
                time.sleep(0.02)

    def feed_adpcm(self, frame: bytes):
        if not self.alive:
            return
        self.frames += 1
        pcm = self.decoder.decode(frame)
        x = self.dc.process(pcm)
        x = self.hp.process(x)                      # 高通：低频漂移在这里被拿掉
        x = self.rs.process(x)                      # -> 48k float
        if self.use_agc:
            x = self.agc.process([v / 32768.0 for v in x])
        else:
            x = [v / 32768.0 * self.gain for v in x]
        k = self.soft_k
        out = bytearray()
        for v in x:
            s = int(k * math.tanh(v / k) * 32767.0)
            if s > 32767:
                s = 32767
            elif s < -32768:
                s = -32768
            out += (s & 0xFFFF).to_bytes(2, "little") * 2      # 左右同相
        with self.lock:
            self.buf += out
            if len(self.buf) > self.max_bytes:                 # 超了丢最旧的
                del self.buf[:len(self.buf) - self.max_bytes]

    def reset(self):
        with self.lock:
            self.buf.clear()
        self.decoder.reset()
        self.dc.x1 = self.dc.y1 = 0.0
        self.hp.reset()
        self.rs.prev = 0.0

    def tail_delay(self):
        chunk = int(SR_OUT * 0.02) * 4
        with self.lock:
            # The pump writes full blocks. Pad the final partial block with silence.
            self.buf.extend(bytes(-len(self.buf) % chunk))
            queued = len(self.buf) / (SR_OUT * 4)
        return min(0.5, queued + self.stream.latency + 0.02)

    def stop(self):
        self.alive = False
        self.run_flag.clear()
        if self.thread:
            self.thread.join(timeout=1.0)
            self.thread = None
        if self.stream:
            try:
                self.stream.stop()
                self.stream.close()
            except Exception:
                pass
            self.stream = None


class MicRelay:
    """系统默认麦克风 → 同一个 CABLE Input 的实时直通。

    为什么需要：输入法把麦克风**钉死在配置里**（千问的 deviceId 且
    isDefault=false），改系统默认录音设备对它无效；而遥控器音频必须经
    虚拟声卡才能被输入法读到。于是让 CABLE 这一路在「按住键盘语音快捷键」
    时永远有声音 —— 日常用键盘说话照旧，其他应用仍走真实麦克风，互不影响。
    """

    def __init__(self, sink, on_log=None):
        self.sink = sink
        self.on_log = on_log or (lambda m: None)
        self.stream = None
        self.thread = None
        self.run_flag = threading.Event()
        self.active_holder = False          # 由 _alt_watch 置位
        self.device = None
        self.name = "?"
        self.sr = SR_OUT
        self._prev = 0.0
        self._t = 0.0
        self.frames = 0

    @staticmethod
    def _usable(d):
        """这个录音端点能不能当"直通源"。

        ★ 虚拟声卡自己的端点绝对不行：机器上很常见的一种配置是把系统默认
          录音设备就设成 `CABLE Output`（为了让输入法/微信听到遥控器）。
          这时候如果直通还去读"默认录音设备"，就等于**把虚拟声卡的输出
          再灌回它自己的输入** —— 自己喂自己。遥控器的声音会在声卡里
          叠上一层延迟副本（听起来发闷、像有混响），输入法的识别率会
          明显下降。所以这里必须把虚拟声卡/回环端点排除掉。
        """
        if d["max_input_channels"] <= 0:
            return False
        raw = d["name"]
        n = raw.lower()
        if _is_vb_audio(n) or "cable" in n:
            return False
        if "voicemeeter" in n or "point" in n:
            return False
        # 立体声混音 / What U Hear 这类是"回放的回环"，同样会自己喂自己
        if "stereo mix" in n or "what u hear" in n or "立体声混音" in raw:
            return False
        return True

    def probe(self):
        """挑一个**真实**麦克风当直通源（默认设备优先，但绝不选虚拟声卡）。"""
        import sounddevice as sd
        devs, hosts = sd.query_devices(), sd.query_hostapis()
        wasapi = [h for h in hosts if "wasapi" in h["name"].lower()]
        order, seen = [], set()

        def push(i):
            if i is None or i < 0 or i in seen or i >= len(devs):
                return
            seen.add(i)
            if self._usable(devs[i]):
                order.append(i)

        for h in wasapi:                       # 1) WASAPI 的默认录音设备（用户自己选的那个）
            push(h.get("default_input_device"))
        for i in range(len(devs)):             # 2) 其余 WASAPI 录音端点
            try:
                is_wasapi = "wasapi" in hosts[devs[i]["hostapi"]]["name"].lower()
            except Exception:
                is_wasapi = False
            if is_wasapi:
                push(i)
        for i in range(len(devs)):             # 3) 兜底：别的 host API 也行（延迟差一点，总比没有好）
            push(i)

        if not order:
            return False
        i = order[0]
        self.device = i
        self.name = devs[i]["name"]
        self.sr = int(devs[i].get("default_samplerate") or 0) or SR_OUT
        return True

    def start(self):
        import sounddevice as sd
        self.stream = sd.RawInputStream(device=self.device, samplerate=self.sr,
                                        channels=1, dtype="int16",
                                        blocksize=int(self.sr * 0.02))
        self.stream.start()
        self.run_flag.set()
        self.thread = threading.Thread(target=self._pump, daemon=True, name="mic-relay")
        self.thread.start()

    def _pump(self):
        step = self.sr / float(SR_OUT)
        while self.run_flag.is_set():
            try:
                data, _overflow = self.stream.read(int(self.sr * 0.02))
            except Exception:
                time.sleep(0.05)
                continue
            if not self.active_holder:
                self._t = 0.0
                continue
            samples = memoryview(data).cast("h")
            out = bytearray()
            pos = self._t
            n = len(samples)
            while pos < n - 1:
                i = int(pos)
                f = pos - i
                v = samples[i] * (1 - f) + samples[i + 1] * f
                s = int(v)
                out += (s & 0xFFFF).to_bytes(2, "little") * 2
                pos += step
            self._t = pos - n
            self._prev = samples[-1] if n else self._prev
            self.frames += 1
            with self.sink.lock:
                self.sink.buf += out
                if len(self.sink.buf) > self.sink.max_bytes:
                    del self.sink.buf[:len(self.sink.buf) - self.sink.max_bytes]

    def stop(self):
        self.run_flag.clear()
        if self.thread:
            self.thread.join(timeout=1.0)
            self.thread = None
        if self.stream:
            try:
                self.stream.stop()
                self.stream.close()
            except Exception:
                pass
            self.stream = None


def _is_vb_audio(name):
    n = name.lower()
    return ("vb-audio" in n or "vbaudio" in n or "vb audio" in n)


def _score_render(idx, dev, apis):
    """给"可能是那根线的输出端"打分，分高者优先。

    ⚠ 优先顺序很重要：VB-CABLE 会建**两个**渲染端点 ——
      · "CABLE Input"（2 声道）这是规范的那一个，输入法读的 "CABLE Output" 就是它的对面；
      · "CABLE In 16 Ch"（16 声道）是另一个端点，不是输入法那一侧。
    所以必须让 2 声道那个赢：只按"CABLE In"给高分，会选中 16 声道那路
    —— 而 Windows 把规范端点改名成「扬声器 (2- VB-Audio Virtual Cable)」之后，
    "扬声器"这个名字一个关键字都不含，很容易被 16 声道那路挤掉。
    """
    n = dev["name"].lower()
    if dev["max_output_channels"] <= 0:
        return None
    if not _is_vb_audio(n):
        return None
    # 别家的产品：Voicemeeter 的 "Point" 系列也带 VB-Audio 的名字，但它不是我们要的线
    if "point" in n or "voicemeeter" in n:
        return None
    score = 0
    if "cable input" in n:
        score += 100            # 规范名，最好
    elif "16 ch" in n or "16ch" in n:
        score -= 40             # 16 声道那路：不是输入法读的那一侧
    else:
        score += 25             # 其他 VB-Audio 渲染端点（被改名成"扬声器"时就是这种）
    try:
        if apis[dev["hostapi"]]["name"].lower().startswith("windows wasapi"):
            score += 20         # WASAPI：延迟和质量都更好
    except Exception:
        pass
    return score


def find_cable():
    """找 VB-CABLE 的两端：输出=我们往里写的那一侧，输入=输入法读的那一侧。

    ⚠ **不能只认 "cable input" / "cable output" 这两个字样。**
    驱动被 PnP 重装（卸载后重启，Windows 从 DriverStore 里又把它装回来）之后，
    Windows 会把**渲染端点**改名成「扬声器 (2- VB-Audio Virtual Cable)」——
    名字里根本没有 "cable input"。后果是语音桥接找不到输出端点、完全没有声音，
    而设备在设备管理器里明明是好的。

    所以分两步：
      ① 先按规范名找 —— 绝大多数机器上就是它，行为完全不变；
      ② 找不到再按**厂商名**兜底：名字里有 vb-audio、有输出通道、且不是
         Voicemeeter 的 "Point" 那一侧；优先规范名 > 非 16 声道 > WASAPI。
    """
    import sounddevice as sd
    devs = sd.query_devices()
    apis = sd.query_hostapis()
    out_idx = in_idx = None
    # ① 规范名（保持原行为）。输入端要排除 Voicemeeter 的 "Point" 那一侧 ——
    #    它的名字里也带 "cable output"，但那是**另一个产品**的线，
    #    报给用户看会让人以为"输入法该选它"。
    for i, d in enumerate(devs):
        name = d["name"].lower()
        if "cable input" in name and d["max_output_channels"] > 0:
            out_idx = i
        if ("cable output" in name and d["max_input_channels"] > 0
                and "point" not in name and "voicemeeter" not in name):
            in_idx = i
    # ② 兜底：按厂商名找输出端
    if out_idx is None:
        best = None
        for i, d in enumerate(devs):
            s = _score_render(i, d, apis)
            if s is None:
                continue
            if best is None or s > best[0]:
                best = (s, i)
        if best is not None:
            out_idx = best[1]
    # ② 兜底：输入端（"CABLE Output ..." 通常不会被改名，但一并兜住）
    if in_idx is None:
        for i, d in enumerate(devs):
            n = d["name"].lower()
            if d["max_input_channels"] > 0 and _is_vb_audio(n) \
                    and "point" not in n and "voicemeeter" not in n:
                if in_idx is None or "cable output" in n:
                    in_idx = i
    return out_idx, in_idx


def cable_device_names():
    """给"状态显示"用：先给**我们真正会写入的那个端点**，再补输入端。

    app.py 的 cable_state() 靠它判断"声卡到底能不能用"，所以这里必须走
    find_cable() 那套（含兜底）逻辑 —— 两边判断不一致的话，就会出现
    "体检说没找到、清单说已装"这种自相矛盾的诊断。
    """
    try:
        import sounddevice as sd
        devs = sd.query_devices()
    except Exception:
        return []
    out_idx, in_idx = find_cable()
    names = []
    for i in (out_idx, in_idx):
        if i is not None:
            names.append(devs[i]["name"])
    if names:
        return names
    # 真的一个可用端点都没有：把名字里带 cable 的都列出来（至少让用户看到"有东西在"）
    return [d["name"] for d in devs if "cable" in d["name"].lower()]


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

    @property
    def label(self):
        names = [m for m in (self.spec.get("mods") or [])]
        return "+".join(names + [str(self.spec.get("key") or "")])

    def press(self):
        if not self.ok or self.down:
            return
        self.down = True
        for m in self.mods:
            keys.key_down(m)
        keys.key_down(self.key)

    def release(self):
        if not self.ok or not self.down:
            return
        self.down = False
        keys.key_up(self.key)
        for m in reversed(self.mods):
            keys.key_up(m)

    def tap(self):
        if not self.ok:
            return False
        pressed = [keys.key_down(vk) for vk in [*self.mods, self.key]]
        keys.key_up(self.key)
        for m in reversed(self.mods):
            keys.key_up(m)
        return all(pressed)

    def clear_stuck(self):
        """启动时补一次抬起：上次进程在「按住」期间被杀，键会一直处于按下态。"""
        if not self.ok:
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
        self.capable = False
        self.caps_due = None
        self.phase = "idle"
        self.stream_id = None
        self.last_press_id = None
        self.sync = None
        self.started_at = None
        self.shortcut_sent = False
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
        self.caps_due = self.now() + self.AUDIO_TIMEOUT
        self.note(i18n.L("正在确认点按能力…", "Checking toggle support…"))
        try:
            await self.write(self.CAPS)
        except Exception as e:
            self.caps_due = None
            self.role._log(f"语音：点按 GET_CAPS 失败 {e!r}")
            self.note(i18n.L("点按不可用：语音能力查询失败",
                             "Toggle unavailable: voice capability request failed"))

    def status(self, data):
        op = data[0]
        if op == 0x0B:
            self.caps_due = None
            self.capable = (self.can_write and len(data) >= 7 and data[1:3] == b"\x01\x00"
                            and bool(data[3] & 0x02) and data[4] == 0x03)
            self.role._log(f"语音：点按 ATVV CAPS {data.hex()}")
            if self.phase == "idle" and not self.exiting:
                if self.capable:
                    self.note(i18n.L("点按就绪 · 按语音键开始", "Toggle ready · press to start"))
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
            elif self.capable and self.can_start():
                self.stream_id = stream_id
                if codec != 0x02 or not self.role.sink or not self.role.sink.alive:
                    self.finish(i18n.L("点按不可用：16 kHz 音频出口未就绪",
                                       "Toggle unavailable: 16 kHz audio output is not ready"))
                elif self.key.ok:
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
                    self.finish(i18n.L("语音快捷键无效", "Invalid voice shortcut"))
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
        elif ((self.phase == "holding" and reason == 0x02)
              or (self.phase == "refreshing" and reason == 0x00)):
            self.stream_id = self.sync = None
            self.audio_due = (self.refresh_due if self.phase == "refreshing"
                              else self.now() + self.AUDIO_TIMEOUT)
            self.phase = "opening"
            self.open_pending = True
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
                if not self.key.tap():
                    self.finish(i18n.L("语音快捷键发送失败", "Could not send the voice shortcut"))
                    return
                self.shortcut_sent = True
                self.note(i18n.L("点按收音中 · 再按一次结束", "Listening · press again to finish"))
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
        self.open_pending = False
        if self.stream_id is not None:
            self.close_pending.add(self.stream_id)
        self.close_until = self.now() + self.CLOSE_TIMEOUT
        sink = self.role.sink
        delay = sink.tail_delay() if self.shortcut_sent and sink and sink.alive else 0
        self.drain_until = self.now() + delay
        self.finish_note = note
        self.wake.set()

    def complete(self):
        if self.started_at is not None:
            self.started_at = None
            if self.shortcut_sent:
                self.shortcut_sent = False
                if not self.key.tap():
                    self.role._log("语音：点按结束快捷键发送失败")
                    self.finish_note += i18n.L(" · 结束快捷键发送失败", " · Stop shortcut failed")
            self.role._active = False
            self.role._emit("key", {"id": "voice", "down": False})
        self.phase = "idle"
        self.stream_id = self.sync = None
        self.note(self.finish_note)
        self.role._log(f"语音：{self.finish_note} · "
                       f"本段 {self.role._session_frames} 帧 rx={self.received_frames}")

    async def poll(self):
        now = self.now()
        if self.caps_due is not None and now >= self.caps_due:
            self.caps_due = None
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
                self.complete()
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
                self.complete()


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

    def _apply_voice_spec(self):
        if self.voice_spec != self.voice.spec:
            self.voice.release()
            self.voice = VoiceKey(self.voice_spec)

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
        self._apply_voice_spec()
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
            self.voice.release()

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
            self._apply_voice_spec()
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
        if toggle:
            self._log("语音：就绪 —— 点按模式，按一次开始，再按一次结束")
        else:
            self._log("语音：就绪 —— 按住遥控器【语音键】说话，松开即停")

        while (not self.stop_flag.is_set() and not disconnected.is_set()
               and client.is_connected):
            if self.addr != addr:
                return
            if self.voice_spec != self.voice.spec:
                if toggle or self.voice_spec.get("mode") == "toggle":
                    return
                self._apply_voice_spec()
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
            self._active = True
            self.sessions += 1
            self._session_frames = 0
            self._emit("key", {"id": "voice", "down": True})
            self._log(f"语音：▼ 开始（第 {self.sessions} 次会话）")
            if self.voice.mode == "tap":
                self.voice.tap()
            else:
                self.voice.press()
        elif b[0] == 0x00 and active:
            self._active = False
            self._emit("key", {"id": "voice", "down": False})
            self.voice.release()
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
