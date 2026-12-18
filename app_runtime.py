"""语音和按键角色、客户端状态与后台任务。"""

from __future__ import annotations

import importlib.util
import os
import sys
import threading
import time

import i18n
from app_config import APP_VERSION, HERE, load_config
from app_events import BUS
from app_install import cable_state, deps_state, is_bundled_runtime, venv_python
from app_windows import (
    ELEVATE_LOG, QWEN_OPTOUT, auto_qwen_flag, autostart_state, frida_leftovers,
    is_elevated, plan_task_exists, qwen_flag_state, qwen_installed,
)


REMOTE_LABELS = {
    "power": "电源", "input": "输入源", "up": "上", "down": "下",
    "left": "左", "right": "右", "ok": "OK", "back": "返回", "home": "主页",
    "voice": "语音", "mute": "静音", "youtube": "YouTube", "netflix": "NETFLIX",
    "volup": "音量+", "voldown": "音量-",
}
MOUSE_LABELS = {"wheel_up": "滚轮上", "wheel_down": "滚轮下",
                "left": "鼠标左键", "right": "鼠标右键", "middle": "鼠标中键"}


def describe_mapping(m):
    """给日志用的人类可读写法。"""
    t, v = (m or {}).get("type"), (m or {}).get("value")
    if t == "voice_toggle":
        return i18n.L("语音点按开关", "Voice toggle")
    if t == "mouse":
        return MOUSE_LABELS.get(v, str(v))
    if t == "holdmouse":
        # 滚轮按住是"连续滚"，这一点日志里要说清，否则用户会以为按住只滚一格
        tail = "（按住·连续）" if v in ("wheel_up", "wheel_down") else "（按住）"
        return MOUSE_LABELS.get(v, str(v)) + tail
    if t == "text":
        return f"文本「{str(m.get('text') or '')[:12]}」"
    mods = "+".join(m.get("mods") or [])
    name = (mods + "+" if mods else "") + str(v)
    return name + ("（按住）" if t in ("hold", "holdcombo") else "")


# ============================================================ 角色管理
class Roles:
    """把语音和按键两个角色装在本进程的线程里，并提供启动/停止/重启。"""

    def __init__(self, cfg):
        self.cfg = cfg
        self.voice = None
        self.keytap = None
        self.lock = threading.Lock()
        self._environment = None

    def _on_event(self, kind, payload=None):
        if kind == "log":
            BUS.log(payload)
        elif kind == "key":
            p = payload or {}
            kid, down = p.get("id"), bool(p.get("down"))
            if down and p.get("voice_toggle"):
                voice = self.voice
                if voice and (self.cfg.get("keys", {}).get(kid) or {}).get("type") == "voice_toggle":
                    voice.request_toggle()
            BUS.push({"ev": "key", "id": kid, "down": down})
            # 按键事件必须同时写一行日志：用户「按了半天没反应」时，
            # 只有日志能区分「根本没读到」和「读到了但没映射」。
            if down:
                label = REMOTE_LABELS.get(kid, str(kid))
                if kid == "voice":
                    spec = self.cfg.get("voice") or {}
                    if spec.get("mode") == "toggle":
                        target = "+".join([*(spec.get("mods") or []), str(spec.get("key"))])
                        BUS.log(f"[按键] 语音点按 · 目标 {target} · 控制台连接数 {BUS.subscriber_count()}")
                    else:
                        how = "按一下" if spec.get("mode") == "tap" else "按住"
                        BUS.log(f"[按键] 语音 → {how} {spec.get('key')}")
                else:
                    m = (self.cfg.get("keys") or {}).get(kid)
                    BUS.log(f"[按键] {label} → "
                            + (describe_mapping(m) if m else "（未映射）"))
        elif kind == "status":
            # 蓝牙回调只读内存。启动、停止和 /api/state 负责完整的环境检查。
            # 首次检查尚未结束时，启动流程本身会推送最新状态。
            environment = self._environment
            if environment is not None:
                BUS.push({"ev": "state", "state": _with_live_state(environment, self.cfg, self)})

    def start(self):
        d = deps_state()
        if not d["ok"]:
            return False, i18n.L(
                "缺依赖（" + "、".join(d["missing"]) +
                "）—— 先在「设置 → 诊断」点「安装基础依赖」",
                "Missing dependencies (" + ", ".join(d["missing"]) +
                ") — click “Install base dependencies” under “Settings → Diagnostics” first")
        if d.get("restart_needed"):
            return False, i18n.L(
                "依赖已经装进包内 .venv 了，但当前进程用的是另一个 Python —— "
                "点「重启整个客户端」才生效",
                "The dependencies are in the bundled .venv, but this process runs on "
                "a different Python — click “Restart the whole client” to apply")
        # 千问「允许注入」开关：语音键能不能出字的前提，必须在角色起来**之前**弄好，
        # 否则会出现"刚启动那几秒按了没反应"。它由 _ensure_qwen_flag() 负责（见那里的注释）。
        self._ensure_qwen_flag()
        with self.lock:
            if self.voice and self.voice.stop_flag.is_set():
                if self.voice.is_alive():
                    return False, i18n.L("语音连接仍在关闭，请稍后重试",
                                         "Voice is still shutting down; retry in a moment")
                if not self.voice.voice.close():
                    return False, self.voice.voice.error
                self.voice = None
            if self.voice is None:
                import voice as voice_mod
                self.voice = voice_mod.VoiceRole(
                    self._on_event, addr=self.cfg.get("remote_addr"),
                    audio=self.cfg.get("audio"), voice_spec=self.cfg.get("voice"),
                    relay=bool((self.cfg.get("audio") or {}).get("relay", True)))
                self.voice.start()
            if self.keytap is None and importlib.util.find_spec("frida") is not None:
                import keys as keys_mod
                self.keytap = keys_mod.KeyTap(self._on_event)
                self.keytap.set_mapping(self.cfg.get("keys") or {})
                self.keytap.start()
        BUS.log(i18n.L("客户端已启动", "Client started"))
        BUS.push({"ev": "state", "state": state_snapshot(self.cfg, self)})
        return True, i18n.L("已启动", "Started")

    def _ensure_qwen_flag(self):
        """语音键在千问里能不能出字，取决于这个全局开关 —— 起角色前先弄好。

        ⚠ 刻意**放在"启动角色"这条必经之路上**（而不是 main() 里无条件调用）：
          `--no-start` 的语义是"只开界面、什么都不启动"，而 main() 里无条件调用会让
          **打包自检**也去改用户 HKCU 里的全局环境变量、还顺带重启一次千问输入法 ——
          自检不该留下这种副作用（本机构建完自检完，机器就不"干净"了）。
          放在这里还有个附带好处：`--no-start` 起来之后在界面点「启动」，开关照样会被弄好。
        """
        try:
            auto_qwen_flag(BUS.log)
        except Exception as e:
            BUS.log(i18n.L(
                f"自动打开千问注入开关失败（不影响使用，可在设置页手动点）：{e!r}",
                f"Could not turn on Qianwen's injection switch automatically (not fatal — "
                f"you can click it on the Settings page): {e!r}"))
        try:
            self._warn_ime_mismatch()
        except Exception:
            pass

    def _warn_ime_mismatch(self):
        """预设里的输入法和"本机实际装的"对不上 —— 那语音键就是白按。

        真机踩过两次：预设被切成「微信输入法」之后，遥控器发的是 **Ctrl+Win**，而千问
        只认 **RALT** —— 连接、音频、音频帧全都正常，唯独千问的浮层不弹，用户看到的是
        "语音键没反应 / 千问不能用了"，而且这个选择**存在配置里**，重启后照旧。
        预设本来就把握手键绑在输入法上，所以启动时对一次、对不上直接说清楚。
        """
        ime = str((self.cfg.get("profile") or {}).get("ime") or "")
        v = self.cfg.get("voice") or {}
        key = str(v.get("key") or "").upper()
        mods = [str(m).upper() for m in (v.get("mods") or [])]
        if not qwen_installed():
            return
        if key == "RALT" and not mods:
            return                      # 千问认的就是「按住 RALT」，没问题
        spec = "+".join(mods + [key]) if key else "（空）"
        BUS.log(i18n.L(
            f"⚠ 本机装的是**千问**输入法，它只认「按住 RALT」，而现在注入的是 {spec}"
            + (f"（预设选的是「{ime}」）" if ime else "")
            + " —— 按语音键不会出字。到「按键映射 → 预设方案」把输入法切回「千问输入法」即可。",
            f"⚠ This machine has the **Qianwen** IME, which only answers “hold RALT”, but {spec} "
            f"is being injected" + (f" (preset: “{ime}”)" if ime else "")
            + " — the voice key will do nothing. Switch the preset's IME back to Qianwen."))

    def stop(self, quiet=False):
        with self.lock:
            if self.voice:
                self.voice.stop()
                self.voice.join(timeout=4.0)
                if self.voice.is_alive():
                    return False, i18n.L("语音连接仍在关闭，请稍后重试",
                                         "Voice is still shutting down; retry in a moment")
                if not self.voice.voice.close():
                    return False, self.voice.voice.error
                self.voice = None
            if self.keytap:
                self.keytap.stop()
                self.keytap = None
        if not quiet:
            BUS.log(i18n.L("客户端已停止", "Client stopped"))
            BUS.push({"ev": "state", "state": state_snapshot(self.cfg, self)})
        return True, i18n.L("已停止", "Stopped")

    def restart(self):
        ok, msg = self.stop(quiet=True)
        return self.start() if ok else (ok, msg)

    def apply_config(self, cfg):
        """配置保存后热更新：映射即时生效，不用重启。

        ★ 遥控器地址也要一起热更新：以前这里只管按键映射和语音键，地址改了却要
        重启客户端才生效 —— 用户看到的是"地址填对了、语音键还是没反应"。
        """
        mappings_changed = self.cfg.get("keys") != cfg.get("keys")
        self.cfg = cfg
        addr = str(cfg.get("remote_addr") or "").strip()
        changed = False
        with self.lock:
            if self.voice and mappings_changed:
                self.voice.invalidate_mapped_presses()
            if self.keytap:
                self.keytap.set_mapping(cfg.get("keys") or {})
            if self.voice:
                self.voice.set_voice_spec(cfg.get("voice") or {})
                changed = self.voice.set_addr(addr)
        if changed:
            BUS.log(i18n.L(
                f"遥控器地址已更新为 {addr or '（空）'}，无需重启",
                f"Remote address updated to {addr or '(empty)'}. No restart needed."))
        BUS.log(i18n.L("配置已生效（映射热更新，无需重启）",
                       "Config applied (mappings update live, no restart needed)"))

    @property
    def running(self):
        return self.voice is not None


ROLES: Roles | None = None
TRAY = None


def _with_live_state(environment, cfg, roles):
    v = getattr(roles, "voice", None)
    k = getattr(roles, "keytap", None)
    return {
        **environment,
        "running": bool(roles and roles.running),
        "remote_addr": cfg.get("remote_addr"),
        "voice": {
            "mode": (cfg.get("voice") or {}).get("mode", "hold"),
            "key": (cfg.get("voice") or {}).get("key", "RALT"),
            "mods": (cfg.get("voice") or {}).get("mods", []),
            "ready": bool(v and v.voice.ready),
            "connected": bool(v and v.connected),
            "note": ((v.voice.error or v.note) if v else i18n.L("未启动", "Not started")),
        },
        "keys": {
            "ready": bool(k and k.ready),
            "note": (k.note if k else (i18n.L("未安装 frida", "frida not installed")
                                       if not environment["deps"]["ok"]
                                       else i18n.L("未启动", "Not started"))),
            "blocked_count": len(getattr(k, "blocked_usages", []) or []),
        },
    }


def state_snapshot(cfg, roles=None):
    roles = roles or ROLES
    d = deps_state()
    cable = cable_state()
    # 虚拟声卡是语音的**硬性前提**（没它语音出不了字），但**不并进 deps["missing"]**：
    # deps["ok"] 还管着"要不要启动语音/按键角色"，而按键映射根本不需要声卡 ——
    # 并进去会变成"没装声卡就整个不启动"，那是更糟的结果。所以单独给 cable_ok，
    # 由界面的「首次准备」把这几件事一起摆出来。
    # cable_ok 取"设备 + 注册表"两者之或：**装了就别再劝人重装**。
    # 另外单独给 cable_usable（设备真的能用）与 cable_ghost（注册表有、设备没有）：
    # 后者是"卸完还没重启 / 驱动被禁用 / 只装了半边"那种状态 —— 语音同样是坏的，
    # 顶部横幅必须说话，但要说的**不是**"点安装"而是"先重启一次"。
    d = dict(d,
             cable_ok=bool(cable["installed"] or cable["registered"]),
             cable_usable=bool(cable["installed"]),
             cable_ghost=bool(cable["registered"] and not cable["installed"]))
    environment = {
        "deps": d,
        "autostart": autostart_state(),
        "qwen_flag": qwen_flag_state(),
        # 界面要靠这个决定"要不要摆那个按钮"：没装千问的机器上摆一个点了没反应的
        # 按钮比不摆更糟（用户会以为程序坏了）。
        "qwen_installed": qwen_installed(),
        "qwen_optout": os.path.exists(QWEN_OPTOUT),
        # 当前语言（zh/en）。界面靠它确认"后端跟界面说的是同一种话"。
        "lang": i18n.current(),
        # 虚拟声卡：语音的物理前提。界面靠这个决定"要不要显示安装按钮"。
        "cable": cable,
        "frida_leftovers": frida_leftovers(),
        "elevated": is_elevated(),
        # 「一键优化」做过没有 = 最高权限计划任务在不在。做了之后 Frida 不再弹 UAC。
        "optimized": plan_task_exists(),
        "versions": {"python": sys.version.split()[0], "app": APP_VERSION,
                     "bundled": is_bundled_runtime(),
                     "runtime": (i18n.L("内置运行时（离线包）",
                                        "Bundled runtime (offline bundle)")
                                 if is_bundled_runtime()
                                 else (".venv" if venv_python()
                                       else i18n.L("系统 Python", "system Python")))},
        "home": HERE,          # 界面会显示它 —— 防止"跑的是另一份副本"这种事故
    }
    if roles is not None:
        roles._environment = environment
    return _with_live_state(environment, cfg, roles)


# ============================================================ 后台任务
JOBS = {}
JOBS_LOCK = threading.Lock()
JOB_SEQ = [0]
MAX_JOBS = 40                  # 同时在内存里保留的任务上限（超了淘汰最老的）
RUNNING = {}                   # 标题 -> jid：同一个任务不许并发跑两份


def new_job(title):
    # ⚠ 原来的 id 是 `int(time.time()*1000) % 1000000` —— 同一毫秒内起两个任务会**撞 id
    #   并互相覆盖**（真实但难撞）。加一个自增序号就不会了，而且仍然按时间递增。
    with JOBS_LOCK:
        JOB_SEQ[0] += 1
        jid = f"job{int(time.time() * 1000) % 1000000}{JOB_SEQ[0] % 1000}"
        JOBS[jid] = {"title": title, "lines": [], "done": False}
        # 淘汰：JOBS 原来只增不减，每个任务还能挂 4000 行 —— 攒久了就是纯泄漏。
        # 从最老的开始扔（dict 保持插入顺序）；**正在跑的那些不扔**（RUNNING 里那几条），
        # 否则用户会看到"任务在跑但输出一片空白"。RUNNING 的条数 = 不同动作标题数（十来个），
        # 所以这个上限是硬的。
        if len(JOBS) > MAX_JOBS:
            live = set(RUNNING.values())
            for old in list(JOBS):
                if len(JOBS) <= MAX_JOBS:
                    break
                if old in live or old == jid:
                    continue
                JOBS.pop(old, None)
    return jid


def job_line(jid, line):
    with JOBS_LOCK:
        j = JOBS.get(jid)
        if j and len(j["lines"]) < 4000:
            j["lines"].append(line)
    BUS.push({"ev": "job", "job": jid, "line": line, "done": False})


def job_done(jid):
    with JOBS_LOCK:
        if jid in JOBS:
            JOBS[jid]["done"] = True
    BUS.push({"ev": "job", "job": jid, "line": "", "done": True})


def background(title, fn):
    """起一个后台任务。**同一个标题不许并发跑两份** —— 返回已经在跑的那个 jid。

    为什么必须去重（这不是防 DoS，是防真损坏）：重复点「全部安装」/「安装基础依赖」
    会同时起两个 `pip install --target .venv` 进程，往同一个目录里写 —— 轻则报错，
    重则把 .venv 装成半成品（而启动器会优先选那个半成品，表现为"双击没反应"）。
    """
    with JOBS_LOCK:
        running = RUNNING.get(title)
        if running and not JOBS.get(running, {}).get("done"):
            BUS.log(i18n.L(f"「{title}」已经在跑了，这次不重复起",
                           f"“{title}” is already running; not starting another one"))
            return running
    jid = new_job(title)
    with JOBS_LOCK:
        RUNNING[title] = jid
    BUS.log(i18n.L(f"开始：{title}", f"Started: {title}"))

    def runner():
        try:
            rc = fn(lambda s: job_line(jid, s))
            job_line(jid, i18n.L(f"完成（返回码 {rc}）", f"Done (return code {rc})")
                     if rc is not None else i18n.L("完成", "Done"))
        except Exception as e:
            job_line(jid, i18n.L(f"出错：{type(e).__name__}: {e}",
                                 f"Error: {type(e).__name__}: {e}"))
        finally:
            job_done(jid)
            with JOBS_LOCK:
                if RUNNING.get(title) == jid:
                    RUNNING.pop(title, None)      # 跑完了才允许同名任务再来一份
            BUS.log(i18n.L(f"结束：{title}", f"Finished: {title}"))
            BUS.push({"ev": "state", "state": state_snapshot(load_config(), ROLES)})

    threading.Thread(target=runner, daemon=True, name=f"job-{title}").start()
    return jid


def follow_elevate_log():
    """提权后的进程没有 stdout 给我们，所以它把过程写进 elevate_setup.log，
    这里跟着读出来显示在界面上（daemon 线程，进程退出就一起走）。"""
    deadline = time.time() + 120
    seen = 0
    while time.time() < deadline:
        if os.path.exists(ELEVATE_LOG):
            try:
                with open(ELEVATE_LOG, encoding="utf-8", errors="replace") as f:
                    lines = f.read().splitlines()
            except Exception:
                lines = []
            for ln in lines[seen:]:
                BUS.log(ln)
            seen = len(lines)
            if lines and lines[-1].strip().endswith("DONE"):
                BUS.push({"ev": "state",
                          "state": state_snapshot(load_config(), ROLES)})
                return
        time.sleep(0.5)
    BUS.log(i18n.L("（等提权进程结束超时；稍后可直接看 elevate_setup.log）",
                   "(Timed out waiting for the elevated process; you can read elevate_setup.log later)"))
