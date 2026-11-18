"""环境体检与遥控器扫描。"""

import os
import sys

import i18n
from app_config import APP_NAME, APP_VERSION, HERE, load_config
from app_install import (
    CABLE_URL, CREATE_NO_WINDOW, VENV, cable_files_missing, cable_state,
    deps_state, find_cable_names, is_bundled_runtime, venv_python,
)
from app_windows import (
    QWEN_OPTOUT, autostart_state, frida_leftovers, is_elevated, qwen_flag_state,
    qwen_installed,
)


def do_check(on_line):
    cfg = load_config()
    on_line(f"{APP_NAME} v{APP_VERSION}")
    on_line(i18n.L(f"Python：{sys.version.split()[0]}  ({sys.executable})",
                   f"Python: {sys.version.split()[0]}  ({sys.executable})"))
    on_line(i18n.L(f"包目录：{HERE}", f"Package directory: {HERE}"))
    vpy = venv_python()
    if is_bundled_runtime():
        on_line(i18n.L("运行方式：**离线全量包**（自带 Python 运行时 + 预装依赖，"
                       "目标机器不需要装 Python，也不需要联网）",
                       "Mode: **offline full bundle** (bundles a Python runtime + "
                       "pre-installed dependencies; the target machine needs neither "
                       "Python nor internet access)"))
    else:
        on_line(i18n.L("包内虚拟环境：", "Bundled virtualenv: ")
                + (i18n.L(f"有（{vpy}）", f"yes ({vpy})") if vpy
                   else i18n.L("没有 —— 点「安装基础依赖」会自动创建",
                               "none — clicking “Install base dependencies” creates one "
                               "automatically")))
    d = deps_state()
    if d["ok"]:
        on_line(i18n.L("基础依赖（语音）：齐全 ✓",
                       "Base dependencies (voice): all present ✓"))
    else:
        for m in d["missing"]:
            on_line(i18n.L(f"基础依赖（语音）：缺 {m}",
                           f"Base dependencies (voice): missing {m}"))
    if d["keys_ok"]:
        on_line(i18n.L("按键映射依赖（frida）：齐全 ✓",
                       "Key-mapping dependency (frida): present ✓"))
    else:
        on_line(i18n.L("按键映射依赖（frida）：缺 ",
                       "Key-mapping dependency (frida): missing ")
                + i18n.L("、", ", ").join(d["missing_keys"])
                + i18n.L("（不装也可以用语音键）",
                         " (the voice button works without it)"))
    cables = find_cable_names()
    cab = cable_state()
    if cables:
        on_line(i18n.L(f"虚拟声卡：{cables[0]} ✓",
                       f"Virtual audio cable: {cables[0]} ✓"))
        on_line(i18n.L("  ⚠ 输入法里的麦克风要选 “CABLE Output (VB-Audio Virtual Cable)”",
                       "  ⚠ In your input method editor, select "
                       "“CABLE Output (VB-Audio Virtual Cable)” as the microphone"))
    elif cab["registered"]:
        # 注册表说装了、但枚举不到能用的输出端点。**必须跟 cable_state 说一致**
        # （以前这里只看设备列表，而别处取"设备或注册表"，同一个体检里会一个说
        #  "已装"、一个说"没找到"，用户完全不知道该信谁）。
        on_line(i18n.L("虚拟声卡：注册表里装了 VB-CABLE，但**现在枚举不到可用的输出端点** ✗",
                       "Virtual audio cable: VB-CABLE is registered but **no usable output "
                       "endpoint is enumerated right now** ✗"))
        on_line(i18n.L("  常见原因：设备被禁用了 / 只装了半边 / 卸载残留 / 刚装完还没重启。"
                       "先重启一次；还不行就在设备管理器里看 “VB-Audio Virtual Cable”，"
                       "或从界面点「安装虚拟声卡」重装一次",
                       "  Usual causes: the device is disabled / only one half got installed / "
                       "uninstall leftovers / installed but not rebooted yet. Reboot once; if "
                       "it still fails, look for “VB-Audio Virtual Cable” in Device Manager, "
                       "or reinstall from the UI's install button"))
    else:
        on_line(i18n.L("虚拟声卡：没找到 VB-CABLE ✗（遥控器麦克风没地方出声）",
                       "Virtual audio cable: VB-CABLE not found ✗ (the remote "
                       "microphone has nowhere to play)"))
        miss = cable_files_missing()
        if miss:
            # 只放一个 exe 是不够的 —— 安装器要从自己所在目录读 .inf/.sys。
            # 这里明说，免得用户点了按钮只看到一个装不上的报错。
            on_line(i18n.L("  ⚠ 包内安装器不全（缺 " + "、".join(miss)
                           + "）：点按钮时程序会先去官网补齐，也可以手动把整个包解压到 "
                             "vbcable\\ 里",
                           "  ⚠ The bundled installer is incomplete (missing "
                           + ", ".join(miss) + "): the program will fetch the full set from "
                             "the official site when you click the button, or you can unzip "
                             "the whole package into vbcable\\ yourself"))
        if cable_state()["bundled"]:
            on_line(i18n.L("  装法：点界面「安装虚拟声卡（VB-CABLE）」—— 包内已带安装器，需要一次管理员",
                           "  How to install: click “Install the virtual audio cable "
                           "(VB-CABLE)” in the UI — the installer is bundled and needs "
                           "administrator rights once"))
        else:
            on_line(i18n.L("  装法：点界面「安装虚拟声卡（VB-CABLE）」—— 会自动从官网下载（约 1.3MB）再安装，"
                           "需要一次管理员",
                           "  How to install: click “Install the virtual audio cable "
                           "(VB-CABLE)” in the UI — it downloads from the official site "
                           "(~1.3MB) and installs; needs administrator rights once"))
            on_line(i18n.L(f"  手动下载：{CABLE_URL}", f"  Manual download: {CABLE_URL}"))
        on_line(i18n.L("  ⚠ VB-Audio 官方要求：装完**必须重启一次**系统才算装完",
                       "  ⚠ VB-Audio's own requirement: you **must reboot** to finalize "
                       "the installation"))
    try:
        import keys as keys_mod
        pid = keys_mod.find_wudfhost_pid()
        if pid:
            on_line(i18n.L(f"蓝牙 HID 驱动宿主：PID {pid} ✓（遥控器在 HID 通道上活着）",
                           f"Bluetooth HID driver host: PID {pid} ✓ (the remote is alive "
                           f"on the HID channel)"))
        else:
            on_line(i18n.L("蓝牙 HID 驱动宿主：没找到 —— 遥控器配对了吗？按一下遥控器键试试",
                           "Bluetooth HID driver host: not found — is the remote paired? "
                           "Press a button on the remote and try again"))
    except Exception as e:
        on_line(i18n.L(f"蓝牙 HID 驱动宿主：查询失败 {type(e).__name__}",
                       f"Bluetooth HID driver host: query failed {type(e).__name__}"))
    # ★ 蓝牙电台本身的状态：被禁用时**所有蓝牙设备都会从列表里消失**（用户会以为"设备全没了"）。
    #   真机上出现过（重置电台那一步如果中途被打断就会这样）—— 这里主动查一次并给出手动恢复步骤。
    try:
        import subprocess as _sp
        rc, out = 0, ""
        try:
            p = _sp.run(["powershell", "-NoProfile", "-Command",
                         "$d = @(Get-PnpDevice -Class Bluetooth -ErrorAction SilentlyContinue | "
                         "Where-Object { $_.InstanceId -like 'USB*' });"
                         "if ($d.Count -eq 0) { 'NO-RADIO' } else {"
                         " $d | ForEach-Object { $_.Status + ' | ' + $_.FriendlyName } }"],
                        capture_output=True, timeout=25, creationflags=CREATE_NO_WINDOW)
            out = ""
            raw = (p.stdout or b"") + (p.stderr or b"")
            for enc in ("utf-8", "gbk", "mbcs"):     # 中文设备名会是 GBK，写死 utf-8 会乱码
                try:
                    out = raw.decode(enc)
                    break
                except (UnicodeDecodeError, LookupError):
                    continue
            else:
                out = raw.decode("utf-8", "replace")
        except Exception as e:
            out = f"QUERY-FAIL {e!r}"
        text = (out or "").strip()
        broken = []
        for line in text.splitlines():
            low = line.lower()
            if "|" in line and ("error" in low or "unknown" in low or "disabled" in low
                                or "已禁用" in line or "错误" in line):
                broken.append(line.strip())
        if "NO-RADIO" in text:
            on_line(i18n.L("蓝牙电台：没找到 USB 上的蓝牙适配器 —— 设备管理器里看看它是否被禁用/掉了",
                           "Bluetooth radio: no USB Bluetooth adapter found — check Device Manager "
                           "whether it is disabled or missing"))
        elif broken:
            on_line(i18n.L(
                f"⚠ 蓝牙电台状态不对（{broken[0]}）—— **所有蓝牙设备都会消失**。救回来："
                f"设备管理器 → 蓝牙 → 右键那个适配器 → 「启用设备」；不行就**完全关机**"
                f"（不是重启）再开机。",
                f"⚠ Bluetooth radio is not healthy ({broken[0]}) — **every Bluetooth device "
                f"disappears** while it is like this. Fix: Device Manager → Bluetooth → "
                f"right-click the adapter → Enable device; if that fails, do a full **shutdown** "
                f"(not a restart) and power on."))
        elif text and "|" in text:
            on_line(i18n.L(f"蓝牙电台：正常（{text.splitlines()[0]}）",
                           f"Bluetooth radio: OK ({text.splitlines()[0]})"))
    except Exception:
        pass
    # Frida 残留 / UAC 会不会反复弹 —— 用户最容易被这个吓到，必须明说
    fl = frida_leftovers()
    if fl["services"] or fl["helpers"]:
        on_line(i18n.L(
            f"Frida 残留：{fl['services']} 条 frida-* 服务、{fl['helpers']} 个 helper 进程",
            f"Frida leftovers: {fl['services']} frida-* service(s), "
            f"{fl['helpers']} helper process(es)"))
        if is_elevated():
            on_line(i18n.L("  当前已是管理员，挂载不会再弹 UAC；点「一键优化」可以顺手清掉这些残留",
                           "  Already running as administrator, so attaching will not "
                           "prompt for UAC again; “One-click optimization” can clear "
                           "these leftovers too"))
        else:
            on_line(i18n.L("  ⚠ 普通权限下**每次挂载都会重新注册服务 → 每挂一次弹一次 UAC**"
                           "（重启客户端也算一次）",
                           "  ⚠ Without administrator rights **every attach re-registers "
                           "the service → one UAC prompt per attach** (restarting the "
                           "client counts as one too)"))
            on_line(i18n.L("  修法：点「一键优化」—— 弹**最后一次** UAC，之后自启走最高权限计划任务，"
                           "再也不会弹",
                           "  Fix: click “One-click optimization” — the **last** UAC "
                           "prompt, after which autostart runs from a highest-privilege "
                           "scheduled task and never prompts again"))
    elif os.path.exists(os.path.join(VENV, "Lib", "site-packages", "frida")):
        on_line(i18n.L("Frida 残留：无 ✓（没有多余的服务和 helper 进程）",
                       "Frida leftovers: none ✓ (no extra services or helper processes)"))
    on_line(i18n.L(f"界面端口：{cfg.get('ui_port')}（只监听 127.0.0.1）",
                   f"UI port: {cfg.get('ui_port')} (listening on 127.0.0.1 only)"))
    on_line(i18n.L(f"开机自启：{'已设置' if autostart_state() else '未设置'}",
                   f"Autostart: {'enabled' if autostart_state() else 'not set'}"))
    if is_elevated():
        on_line(i18n.L("当前权限：管理员", "Privileges: administrator"))
    else:
        on_line(i18n.L("当前权限：普通用户（够用。只有按键映射提示「需要提权」时，"
                       "才在设置页点一次「以管理员身份重启」）",
                       "Privileges: standard user (enough. Only when key mapping says "
                       "“elevation required” do you click “Restart as administrator” once "
                       "on the Settings page)"))
    if qwen_flag_state():
        on_line(i18n.L("千问「允许注入」开关：已开 ✓",
                       "Qianwen “allow injection” switch: on ✓"))
    elif os.path.exists(QWEN_OPTOUT):
        on_line(i18n.L("千问「允许注入」开关：未开 —— 你之前在「清理」里明确删过它，"
                       "所以程序不再自动打开",
                       "Qianwen “allow injection” switch: off — you explicitly deleted "
                       "it under “Cleanup”, so the program no longer turns it back on "
                       "automatically"))
        on_line(i18n.L("  想再开：设置页点「打开千问允许注入开关」（会重启千问输入法）",
                       "  To turn it on again: click “Turn on Qianwen's allow-injection "
                       "switch” on the Settings page (this restarts the Qianwen IME)"))
    elif not qwen_installed():
        on_line(i18n.L("千问「允许注入」开关：本机没装千问输入法，不需要",
                       "Qianwen “allow injection” switch: the Qianwen IME is not "
                       "installed on this machine, so it does not apply"))
    else:
        on_line(i18n.L("千问「允许注入」开关：未开 —— 千问会丢弃程序发的语音快捷键",
                       "Qianwen “allow injection” switch: off — Qianwen will discard the "
                       "injected voice hotkey"))
        on_line(i18n.L("  修法：重启一次客户端就会自动打开（或点设置页那个按钮）",
                       "  Fix: restart the client once and it turns on automatically "
                       "(or click that button on the Settings page)"))
    out_idx, in_idx = None, None
    try:
        import voice as voice_mod
        out_idx, in_idx = voice_mod.find_cable()
    except Exception:
        pass
    on_line(i18n.L(f"音频端点：出口={out_idx} 输入={in_idx}",
                   f"Audio endpoints: output={out_idx} input={in_idx}"))
    on_line(i18n.L("蓝牙通道提醒：同一时间只允许一个客户端。若另一个客户端在跑，"
                   "本客户端会看到「缺少 ATVV 特征」。",
                   "Bluetooth channel reminder: only one client at a time. If another "
                   "client is running, this one reports “ATVV characteristic missing”."))
    return 0


def do_scan(on_line, on_data=None):
    try:
        import asyncio
        from bleak import BleakScanner
    except ImportError:
        on_line(i18n.L("缺 bleak，无法扫描。先点「安装依赖」。",
                       "bleak is missing, cannot scan. Click “Install dependencies” first."))
        return 1
    on_line(i18n.L("扫描 6 秒……（遥控器空闲时不广播，先按一下遥控器键再扫）",
                   "Scanning for 6 seconds… (the remote does not advertise while idle — "
                   "press any key on it first)"))

    async def run():
        return await BleakScanner.discover(timeout=6.0, return_adv=True)

    try:
        found = asyncio.run(run())
    except Exception as e:
        on_line(i18n.L(f"扫描失败 {type(e).__name__}: {e}",
                       f"Scan failed {type(e).__name__}: {e}"))
        return 1
    items = []
    for addr, (dev, adv) in (found or {}).items():
        name = dev.name or adv.local_name or i18n.L("(未知)", "(unknown)")
        on_line(f"  {addr}  {name}  RSSI={adv.rssi}")
        items.append({"address": addr, "name": name, "rssi": adv.rssi})
    if not items:
        on_line(i18n.L("没扫到设备。遥控器不按键时不广播，这是正常的。",
                       "No devices found. The remote does not advertise unless a key is pressed — "
                       "that is normal."))
    if on_data is not None:
        on_data(items)
    return 0
