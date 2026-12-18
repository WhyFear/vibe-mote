"""客户端配置的默认值、兼容转换和读写。"""

import json
import os
import time

import i18n
from app_events import BUS


HERE = os.path.dirname(os.path.abspath(__file__))

APP_NAME = "VibeMote"
APP_VERSION = "1.1.0"          # 报 bug 时请带上这个版本号（界面「设置 → 界面」能看到）
CONFIG = os.path.join(HERE, "config.json")
DEFAULT_PORT = 8787


RECOMMENDED = {
    "ok":      {"type": "key",    "value": "ENTER",     "mods": [], "text": ""},
    "back":    {"type": "key",    "value": "ESC",       "mods": [], "text": ""},
    # 上/下 = 滚轮，而且是**按住不放连续滚**：轻点滚一格、按住一直滚。
    # 出厂默认就是这个（用户要的行为），"按一下只滚一格"反而是不好用的那个。
    "up":      {"type": "holdmouse", "value": "wheel_up",  "mods": [], "text": ""},
    "down":    {"type": "holdmouse", "value": "wheel_down", "mods": [], "text": ""},
    "left":    {"type": "combo",  "value": "LBRACKET",  "mods": ["CTRL", "SHIFT"], "text": ""},
    "right":   {"type": "combo",  "value": "RBRACKET",  "mods": ["CTRL", "SHIFT"], "text": ""},
    "home":    {"type": "combo",  "value": "A",         "mods": ["CTRL", "ALT"], "text": ""},
    "power":   {"type": "combo",  "value": "N",         "mods": ["CTRL"], "text": ""},
    "input":   {"type": "combo",  "value": "P",         "mods": ["CTRL"], "text": ""},
    "youtube": {"type": "combo",  "value": "BACKQUOTE", "mods": ["CTRL"], "text": ""},
    "mute":    {"type": "combo",  "value": "J",         "mods": ["CTRL"], "text": ""},
    "netflix": {"type": "combo",  "value": "R",         "mods": ["CTRL"], "text": ""},
    "volup":   {"type": "combo",  "value": "EQUAL",     "mods": ["CTRL"], "text": ""},
    "voldown": {"type": "combo",  "value": "MINUS",     "mods": ["CTRL"], "text": ""},
}
DEFAULT_CONFIG = {
    "_comment": "遥控器客户端配置。以后端这份为准；界面改完点保存会写回这里。",
    "remote_addr": "",
    "ui_port": DEFAULT_PORT,
    "profile": {"app": "workbuddy", "ime": "qwen"},
    "voice": {"mode": "hold", "key": "RALT", "mods": []},
    "audio": {"gain": 4.0, "agc": True, "relay": True},
    "keys": RECOMMENDED,
}
TYPES = ("key", "hold", "combo", "holdcombo", "mouse", "holdmouse", "text", "voice_toggle")


def _merge_defaults(cfg):
    out = dict(DEFAULT_CONFIG)
    out.update(cfg or {})
    prof = dict(DEFAULT_CONFIG["profile"])
    prof.update(cfg.get("profile") or {})
    out["profile"] = prof
    voice = dict(DEFAULT_CONFIG["voice"])
    voice.update(cfg.get("voice") or {})
    out["voice"] = voice
    audio = dict(DEFAULT_CONFIG["audio"])
    audio.update(cfg.get("audio") or {})
    out["audio"] = audio
    keys_map = cfg.get("keys")
    out["keys"] = dict(keys_map) if isinstance(keys_map, dict) else dict(RECOMMENDED)
    return out


def load_config():
    # ★ 加了重试：config.json 被另一个进程（**或者自己的保存动作**）正在写的那一刻，
    #   Windows 会直接抛 PermissionError（共享冲突）—— 原来一失败就"用默认值继续跑"，
    #   用户看到的是"我的设置莫名其妙变回默认了"（真机日志里出现过：
    #   `配置读取失败…PermissionError`，同一秒 config.json 正好被写入）。
    #   重试几次基本都能读到；真失败才退回默认值，并且日志写清楚。
    last = None
    for attempt in range(6):
        try:
            # utf-8-sig：记事本另存为 "UTF-8" 会加 BOM，用 utf-8 读会 JSONDecodeError
            # → 用户的配置被**静默重置成默认值**（还只留一行"配置读取失败"）。吃 BOM 最省事。
            with open(CONFIG, encoding="utf-8-sig") as f:
                return _merge_defaults(json.load(f))
        except FileNotFoundError:
            return _merge_defaults({})
        except Exception as e:
            last = e
            time.sleep(0.15 * (attempt + 1))        # 0.15→0.9 秒，够写入方收尾
    if last is not None:
        BUS.log(i18n.L(f"配置读取失败（重试 6 次仍失败），用默认值："
                       f"{type(last).__name__}: {last}",
                       f"Failed to read the config (6 retries), using defaults: "
                       f"{type(last).__name__}: {last}"))
    return _merge_defaults({})


def save_config(cfg):
    clean = {"_comment": DEFAULT_CONFIG["_comment"]}
    # ⚠ 语言必须在这里保住：save_config 只保留白名单字段，界面保存配置时不会带上 lang，
    #    不写这一行的话用户每次点「保存」都会把语言重置掉（表现为"切成英文又自己变回中文"）。
    clean["lang"] = i18n.current()
    clean["remote_addr"] = str(cfg.get("remote_addr") or DEFAULT_CONFIG["remote_addr"])
    clean["ui_port"] = int(cfg.get("ui_port") or DEFAULT_PORT)
    p = cfg.get("profile") or {}
    clean["profile"] = {"app": str(p.get("app") or DEFAULT_CONFIG["profile"]["app"]),
                        "ime": str(p.get("ime") or DEFAULT_CONFIG["profile"]["ime"])}
    v = cfg.get("voice") or {}
    mode = v.get("mode")
    clean["voice"] = {"mode": mode if mode in ("tap", "toggle") else "hold",
                      "key": str(v.get("key") or "RALT"),
                      "mods": [str(x).upper() for x in (v.get("mods") or [])]}
    if v.get("provider") in ("doubao", "doubao-keyboard"):
        clean["voice"]["provider"] = v["provider"]
    elif v.get("provider"):
        raise ValueError("Unknown voice provider")
    a = cfg.get("audio") or {}
    clean["audio"] = {"gain": float(a.get("gain", 4.0)),
                      "agc": bool(a.get("agc", True)),
                      "relay": bool(a.get("relay", True))}
    keys_map = {}
    voice_alias = None
    for k, m in (cfg.get("keys") or {}).items():
        if k.startswith("_") or not isinstance(m, dict):
            continue
        if m.get("type") == "voice_toggle":
            if k != "voice":
                keys_map[k] = {"type": "voice_toggle", "value": "", "mods": [], "text": ""}
            continue
        if m.get("type") not in TYPES or not isinstance(m.get("value"), str):
            continue
        # 界面在「按键映射」页也能点「语音」键 —— 那份写法存成 keys.voice。
        # 语音键其实不走 HID、由语音通道单独处理，所以这里把它归一到顶层 voice，
        # 免得同一个设置有两个真相。
        if k == "voice":
            if m.get("type") in ("hold", "holdcombo", "key", "combo"):
                voice_alias = {"mode": "hold" if m["type"].startswith("hold") else "tap",
                               "key": m["value"],
                               "mods": [str(x).upper() for x in (m.get("mods") or [])]}
            continue
        keys_map[k] = {"type": m["type"], "value": m["value"],
                       "mods": [str(x).upper() for x in (m.get("mods") or [])],
                       "text": str(m.get("text") or "")}
    clean["keys"] = keys_map
    if voice_alias:
        if mode == "toggle":
            voice_alias["mode"] = mode
        if clean["voice"].get("provider"):
            voice_alias["provider"] = clean["voice"]["provider"]
        clean["voice"] = voice_alias
    # ★ 原子写：读的人不会读到半个文件。两处细节别改回去：
    #   · 临时文件名带 pid —— i18n.save_to_config() 也写 config.json，
    #     原来两边共用 `config.json.tmp`，并发时会互相 replace 掉，
    #     结果丢修改、还在程序目录里留下一个带完整配置的 .tmp；
    #   · 用 i18n.CONFIG_LOCK 串行化，保证「保存设置」和「切语言」不会互相覆盖。
    with i18n.CONFIG_LOCK:
        tmp = f"{CONFIG}.{os.getpid()}.tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(clean, f, ensure_ascii=False, indent=2)
                f.write("\n")
            os.replace(tmp, CONFIG)
        except OSError:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise
    return clean
