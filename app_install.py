"""Python 依赖与 VB-CABLE 的检测和安装。"""

import importlib.util
import os
import subprocess
import sys
import threading

import i18n
from app_config import HERE


WHEELS = os.path.join(HERE, "wheels")
VENV = os.path.join(HERE, ".venv")
VENV_PY = os.path.join(VENV, "Scripts", "python.exe")
CREATE_NO_WINDOW = 0x08000000


# ============================================================ 依赖 / 环境
DEPS = [("bleak", i18n.pair("语音键与遥控器麦克风", "voice button + remote microphone")),
        ("sounddevice", i18n.pair("音频输出", "audio output")),
        ("cffi", i18n.pair("sounddevice 依赖", "a sounddevice dependency"))]
KEY_DEPS = [("frida", i18n.pair("按键映射", "key mapping"))]


def _venv_has(mod):
    """包内 .venv 里有没有这个顶层模块。

    ⚠ 别用 dist-info 目录名去反推包名：
    `sounddevice-0.5.6.dist-info` 里版本带点，rsplit("-",1) 得到的是
    `sounddevice-0.5.6`，永远匹配不上 `sounddevice`；而 bleak/cffi 因为刚好
    同时有同名目录才没露馅。结果就是**装成功了却报「缺 sounddevice」**，
    用户看到的是"点了没反应"。
    直接看真实可导入的形态（目录 / .py / .pyd）最可靠。
    """
    if not venv_python():
        return False
    sp = os.path.join(VENV, "Lib", "site-packages")
    try:
        entries = os.listdir(sp)
    except OSError:
        return False
    if mod in entries:                                  # bleak/ frida/ cffi/
        return True
    for suf in (".py", ".pyd", ".so"):                  # sounddevice.py
        if mod + suf in entries:
            return True
    return any(n.startswith(mod + ".") and n.endswith(".pyd") for n in entries)


def deps_state():
    """依赖是否齐全。

    ⚠ 要同时看**两个地方**，只看一个就会骗人：
      · 当前进程的解释器（app 自己跑在哪）
      · 包内 .venv（「安装依赖」装到哪）
    因为 app 很可能跑在系统 Python 上而依赖装在 .venv 里：那种情况其实装成功了，
    只看当前解释器就会一直显示"缺依赖"。这种状态标记 restart_needed，界面会提示重启。
    """
    proc_missing = [m for m, _ in DEPS if importlib.util.find_spec(m) is None]
    proc_missing_keys = [m for m, _ in KEY_DEPS if importlib.util.find_spec(m) is None]
    missing = [i18n.L(f"{m}（{i18n.pick(why)}）", f"{m} ({i18n.pick(why)})")
               for m, why in DEPS
               if importlib.util.find_spec(m) is None and not _venv_has(m)]
    missing_keys = [i18n.L(f"{m}（{i18n.pick(why)}）", f"{m} ({i18n.pick(why)})")
                    for m, why in KEY_DEPS
                    if importlib.util.find_spec(m) is None and not _venv_has(m)]
    restart_needed = (bool(venv_python()) and bool(proc_missing) and not missing)
    return {"ok": not missing, "missing": missing,
            "keys_ok": not missing_keys, "missing_keys": missing_keys,
            "in_venv": bool(venv_python()), "restart_needed": restart_needed,
            # 离线全量包：依赖预装在自带的 runtime\ 里（界面上要说明，
            # 否则用户会奇怪"为什么没有 .venv 也说依赖齐全"）
            "bundled": is_bundled_runtime()}


def _run_hidden(cmd, on_line, collect=None):
    """跑一个子进程并把输出逐行喂给前端。这是全程序唯一会起子进程的地方，
    所以必须带 CREATE_NO_WINDOW —— 否则就会冒出黑框。

    `collect`：可选的列表，用来留一份输出（给"失败时判因"用，比如认代理错误）。
    只留最后 200 行，别让一个话痨进程把内存占了。
    """
    p = subprocess.Popen(cmd, cwd=HERE, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, text=True,
                         encoding="utf-8", errors="replace",
                         creationflags=CREATE_NO_WINDOW)
    for line in p.stdout:
        s = line.rstrip()
        on_line(s)
        if collect is not None:
            collect.append(s)
            if len(collect) > 200:
                del collect[:len(collect) - 200]
    return p.wait()


def system_proxy():
    """读系统（WinINET）里配的代理，返回 "host:port" 或 ""。

    ★ 为什么要读它：**pip 在 Windows 上会走系统代理**。而"代理软件没开、但系统里还留着
    127.0.0.1:7890"这种事极其常见（换网络、代理软件退出、重启之后都很容易这样）。
    这时所有 PyPI 源都连不上，而 pip 报的是
        ERROR: Could not find a version that satisfies the requirement bleak==3.0.2
               (from versions: none)
    —— 看着像"这个包不存在"，用户根本想不到是代理：
    五个国内镜像依次"没有这个包"，其实是本机 7890 端口没人听。
    所以这里主动读出来，失败时直接告诉用户。
    """
    try:
        import winreg
        with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Internet Settings") as k:
            if not winreg.QueryValueEx(k, "ProxyEnable")[0]:
                return ""
            return str(winreg.QueryValueEx(k, "ProxyServer")[0] or "")
    except OSError:
        return ""


def looks_like_proxy_failure(text):
    """pip 的输出看起来是不是"被代理挡住了"。

    两种典型表现：
      · 直接报代理连不上：`ProxyError` / `Cannot connect to proxy` / WinError 10061；
      · 更阴的：源连不上时 pip 说的是 "from versions: none"（看着像包不存在）——
        这种情况配合"系统里确实配着代理"一起判断，否则会误报。
    """
    t = (text or "").lower()
    if "proxyerror" in t or "cannot connect to proxy" in t or "10061" in t:
        return True
    return bool(system_proxy()) and "from versions: none" in t


def venv_python():
    return VENV_PY if os.path.exists(VENV_PY) else None


def _pip_ok(py):
    """这个解释器能用 pip 吗？—— 半成品 .venv（建到一半没 pip）必须先识别出来，
    否则启动器会优先选它，然后「装依赖」永远失败。"""
    try:
        p = subprocess.run([py, "-m", "pip", "--version"],
                           capture_output=True, timeout=30,
                           creationflags=CREATE_NO_WINDOW)
        return p.returncode == 0
    except Exception:
        return False


def _rmtree_manual(path):
    """手工删目录。别用 shutil.rmtree —— 会被某些宿主劫持成「移到回收站」，
    在无桌面/沙箱环境下直接抛 safe-delete 错误。"""
    for root, dirs, files in os.walk(path, topdown=False):
        for f in files:
            try:
                os.unlink(os.path.join(root, f))
            except OSError:
                pass
        for d in dirs:
            try:
                os.rmdir(os.path.join(root, d))
            except OSError:
                pass
    try:
        os.rmdir(path)
    except OSError:
        pass


def ensure_venv(on_line):
    """确保有一个可用的包内 .venv，返回其中的 python；做不到就返回 None。

    为什么优先 .venv：装在 Program Files 里的 Python 往 site-packages 写东西
    需要管理员 —— 「装依赖」这个动作绝不该弹 UAC。包内 .venv 还能随目录一起拷。
    """
    py = venv_python()
    if py:
        if _pip_ok(py):
            on_line(i18n.L(f"使用包内虚拟环境：{py}",
                           f"Using the bundled virtualenv: {py}"))
            return py
        on_line(i18n.L("包内 .venv 不完整（没有 pip），删掉重建…",
                       "The bundled .venv is incomplete (no pip); deleting and rebuilding…"))
        _rmtree_manual(VENV)

    on_line(i18n.L("创建包内虚拟环境 .venv（不污染系统 Python，也不需要管理员）…",
                   "Creating the bundled virtualenv .venv (does not touch the system "
                   "Python and needs no administrator rights)…"))
    rc = _run_hidden([sys.executable, "-m", "venv", VENV], on_line)
    py = venv_python()
    if rc != 0 or not py or not _pip_ok(py):
        on_line(i18n.L("✗ 建 .venv 没成功，改用当前解释器 + --user 安装",
                       "✗ Failed to create .venv; falling back to the current interpreter "
                       "with --user"))
        if py:
            _rmtree_manual(VENV)        # 别留半成品害下一次启动
        return None
    return py


# 下载源：按顺序尝试，**上一个失败自动换下一个**。
#
# 为什么必须这样：默认走官方 pypi.org，国内很多人没 VPN —— 慢、断流、超时。
# 而且报错只有 "Read timed out"，用户完全不知道怎么办。
#
# ⚠ 这张表按 bleak==3.0.2 的实际可下载情况排序：
#      腾讯云    ✓ 1.1s      frida 索引 0.9s   ← 最快
#      中科大    ✓ 1.0s      frida 索引 8.6s
#      阿里云    ✓ 1.4s      frida 索引 6.2s
#      华为云    ✓ 1.1s
#      官方 PyPI ✓ 2.5s      frida 索引 2.4s   ← 国外/有代理时最稳，放兜底
#      清华 TUNA ✗ 返回空索引（from versions: none）→ 降级到最后
#      网易 163  ✗ 索引停更（bleak 只到 0.5.0）→ **不收录**，会装出老版本
#
# 想加/换源：直接改这张表（显示名, index-url）；空字符串 = 用 pip 默认（官方）。
PIP_MIRRORS = [
    ("腾讯云", "https://mirrors.cloud.tencent.com/pypi/simple"),
    ("中科大 USTC", "https://mirrors.ustc.edu.cn/pypi/simple"),
    ("阿里云", "https://mirrors.aliyun.com/pypi/simple"),
    ("华为云", "https://mirrors.huaweicloud.com/repository/pypi/simple"),
    ("清华 TUNA", "https://pypi.tuna.tsinghua.edu.cn/simple"),
    ("官方 PyPI", ""),
]


def _pip_sources():
    """按尝试顺序返回 [(显示名, 额外参数)]。包内 wheels 目录排第一（纯离线）。"""
    src = []
    if os.path.isdir(WHEELS) and any(os.listdir(WHEELS)):
        src.append(("包内 wheels（纯离线）", ["--no-index", "--find-links", WHEELS]))
    for name, url in PIP_MIRRORS:
        src.append((name, ["-i", url] if url else []))
    return src


def run_pip(args, on_line, python=None, user=False):
    """装依赖：多源轮着试，第一个成功就停。"""
    py = python or venv_python() or sys.executable
    last = 1
    told_proxy = False
    sources = _pip_sources()
    for i, (name, extra) in enumerate(sources, 1):
        base = [py, "-m", "pip", "install", "--disable-pip-version-check",
                "--timeout", "30", "--retries", "2"]
        if user:
            base.append("--user")
        cmd = base + extra + args
        on_line(i18n.L(f"── 下载源 {i}/{len(sources)}：{name}",
                       f"── Download source {i}/{len(sources)}: {name}"))
        on_line("$ " + " ".join(cmd))
        buf = []
        rc = _run_hidden(cmd, on_line, collect=buf)
        if rc == 0:
            on_line(i18n.L(f"✓ 用「{name}」装好了", f"✓ Installed using “{name}”"))
            return 0
        last = rc
        # ★ 认出"其实是系统代理挡住了"。不认的话用户看到的是
        #   "Could not find a version … (from versions: none)" —— 看着像包不存在，
        #   完全想不到是本机的代理端口没人听。
        if not told_proxy and looks_like_proxy_failure("\n".join(buf)):
            told_proxy = True
            ps = system_proxy()
            on_line(i18n.L(
                f"⚠ 看起来不是「源里没有这个包」，而是**系统代理连不上**："
                f"你系统里配着代理 {ps or '（已开启但没写地址）'}，但那个代理软件现在没在跑。",
                f"⚠ This does not look like “the source lacks this package” but like a "
                f"**dead system proxy**: Windows has a proxy configured "
                f"({ps or 'enabled, no address'}) but the proxy app is not running."))
            on_line(i18n.L(
                "   两个办法（任选一个再点一次）：① 把代理软件打开；"
                "② 关掉系统代理：Windows 设置 → 网络和 Internet → 代理 → 关掉「使用代理服务器」。",
                "   Two options (pick one and click again): (1) start your proxy app; "
                "(2) turn the system proxy off: Windows Settings → Network & Internet → "
                "Proxy → disable “Use a proxy server”."))
        if i < len(sources):
            on_line(i18n.L(f"✗「{name}」这次没成（返回码 {rc}），自动换下一个源…",
                           f"✗ “{name}” did not work this time (exit code {rc}); "
                           f"trying the next source…"))
    on_line(i18n.L("✗ 所有下载源都失败了。三个办法：",
                   "✗ Every download source failed. Three options:"))
    on_line(i18n.L("   1) 换个网络（手机热点）再点一次；",
                   "   1) Switch networks (phone hotspot) and click again;"))
    on_line(i18n.L("   2) 手动指定源：在「设置 → 诊断」里看日志里最后一个失败的源名；",
                   "   2) Pick a source manually: the Logs page shows the last source "
                   "that failed;"))
    on_line(i18n.L("   3) 走纯离线：把 wheels 目录（见 说明.md 第五节）放到程序目录，"
                   "程序会自动优先用它，完全不联网。",
                   "   3) Go fully offline: put the wheels directory (see section 5 of "
                   "the README) next to the program — it is then preferred automatically, "
                   "with no network access at all."))
    if system_proxy() and not told_proxy:
        # 全失败 + 系统里配着代理 → 最可能就是这个（pip 的报错不会明说是代理）
        on_line(i18n.L(
            f"⚠ 另外注意：你系统里配着代理 {system_proxy()}。如果那个代理软件没在跑，"
            f"上面的「这个包不存在」其实全是它造成的 —— 打开代理软件，或关掉系统代理再试。",
            f"⚠ Also note: Windows has a proxy configured ({system_proxy()}). If that "
            f"proxy app is not running, all of the “package does not exist” errors above "
            f"are caused by it — start the proxy app, or turn the system proxy off and "
            f"try again."))
    return last


def is_bundled_runtime():
    """本程序是不是跑在**自带的 Python 运行时**上（离线全量包 / U 盘版）。

    为什么必须认出来：官方 embeddable 包**没有 pip、也建不了 venv**（缺 ensurepip）。
    不认的话，界面上的「安装依赖」会一路走到 `python -m venv` + `pip install`，
    最后报一堆看不懂的错 —— 而这个包里依赖本来就是预装好的，根本不该走到那一步。
    """
    try:
        exe = os.path.normcase(os.path.abspath(sys.executable or ""))
        rt = os.path.normcase(os.path.join(HERE, "runtime")) + os.sep
        return exe.startswith(rt)
    except Exception:
        return False


def _install(on_line, req):
    path = os.path.join(HERE, req)
    if not os.path.exists(path):
        on_line(i18n.L(f"找不到 {req}", f"{req} not found"))
        return 1
    if is_bundled_runtime():
        # 到这儿说明内置运行时里确实缺东西（正常情况不会）。嵌入式包没法就地 pip 安装，
        # 所以别硬试，直接给一条用户能走通的路。
        on_line(i18n.L("这是「离线全量包」：依赖内置在 runtime\\ 里，不能再往里面装。",
                       "This is the offline full bundle: the dependencies are built into "
                       "runtime\\ and nothing can be added to it."))
        on_line(i18n.L("修法：换用带联网安装的轻包（vibe-mote-v1.zip），"
                       "或者重新解压一份离线包（可能被误删了文件）。",
                       "Fix: switch to the light package with online installation "
                       "(vibe-mote-v1.zip), or unpack the offline bundle again "
                       "(files may have been deleted by accident)."))
        return 1
    py = ensure_venv(on_line)
    if py:
        return run_pip(["-r", path], on_line, python=py)
    # 兜底：装到当前解释器的用户目录（%APPDATA%\Python），同样不需要管理员
    return run_pip(["-r", path], on_line, python=sys.executable, user=True)


def install_deps(on_line):
    if deps_state()["ok"]:
        on_line(i18n.L("基础依赖已经齐全，不用重装 ✓",
                       "Base dependencies are all present; no reinstall needed ✓"))
        return 0
    rc = _install(on_line, "requirements.txt")
    if rc == 0:
        on_line(i18n.L("✓ 基础依赖装好了", "✓ Base dependencies installed"))
        if venv_python():
            on_line(i18n.L("→ 请关掉客户端，再双击「启动遥控器.vbs」"
                           "（启动器优先用包内 .venv，装好的依赖才生效）",
                           "→ Close the client, then double-click 启动遥控器.vbs "
                           "(the launcher prefers the bundled .venv, where the "
                           "dependencies went)"))
        else:
            on_line(i18n.L("→ 重启客户端后生效",
                           "→ Takes effect after restarting the client"))
    return rc


def install_keys_deps(on_line):
    """frida 约 130MB，单独一个动作 —— 要用按键映射时才装。"""
    if deps_state()["keys_ok"]:
        on_line(i18n.L("按键映射依赖（frida）已经齐全，不用重装 ✓",
                       "The key-mapping dependency (frida) is present; no reinstall needed ✓"))
        return 0
    rc = _install(on_line, "requirements-keys.txt")
    if rc == 0:
        on_line(i18n.L("✓ 按键映射依赖装好了（重启客户端后生效）",
                       "✓ Key-mapping dependencies installed (takes effect after "
                       "restarting the client)"))
    return rc


def find_cable_names():
    """虚拟声卡端点的名字（「环境体检」和「虚拟声卡」那张卡靠它判断能不能用）。

    ★ 必须跟 voice.find_cable() 用**同一套**判定。以前这里自己写了一遍
    `"cable input" in name`，voice 那边也写了一遍 —— 端点被 Windows 改名时
    （驱动被 PnP 重装后，渲染端点会变成「扬声器 (2- VB-Audio Virtual Cable)」）
    两边会同时失灵；更糟的是以后只修一边，就会出现"体检说没找到、清单说已装"
    这种自相矛盾的诊断。所以统一委托给 voice。
    """
    try:
        import voice
        return voice.cable_device_names()
    except Exception:
        return []


def cable_registry_present():
    """注册表探测：VB-CABLE 装了没有。**不依赖 sounddevice**。

    为什么必须有这个兜底：`find_cable_names()` 靠 sounddevice，
    而 sounddevice 就在"依赖"里 —— 当本进程是**系统 Python**、依赖却装在 `.venv`
    （`deps.restart_needed` 那种状态）时，`import sounddevice` 直接失败，
    于是明明装好了虚拟声卡也会被报成"没装"：横幅一直喊"还差虚拟声卡"、
    首页清单那一行标红，用户照着点还会去重装一遍。
    官方安装会留下两处痕迹，读它们跟 Python 依赖无关：
      · HKLM\\...\\Uninstall\\VB:VBCABLE {…}（Windows「应用和功能」里那条）
      · HKLM\\SYSTEM\\CurrentControlSet\\Services\\{VB-Cable, VBAudioVACMME}
    （uninstall.py 里有一份同样用途的探测，那个是独立进程、要单独能判断，所以是刻意重复。）
    """
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall") as k:
            i = 0
            while True:
                try:
                    sub = winreg.EnumKey(k, i)
                except OSError:
                    break
                i += 1
                if "vbcable" in sub.lower().replace(" ", ""):
                    return True
    except OSError:
        pass
    for svc in ("VB-Cable", "VBAudioVACMME"):
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                                r"SYSTEM\CurrentControlSet\Services" + "\\" + svc):
                return True
        except OSError:
            continue
    return False


# ============================================================ 虚拟声卡（VB-CABLE）
CABLE_DIR = os.path.join(HERE, "vbcable")
CABLE_SETUP = os.path.join(CABLE_DIR, "VBCABLE_Setup_x64.exe")
# 官方下载地址（VB-Audio 的虚拟声卡安装包，约 1.3MB）。仓库里不放这个二进制：
# 它是第三方闭源安装器，放进源码仓库有许可与体积问题；但要装就让它一键能装成，
# 所以包内没带安装器时从这里下。
CABLE_URL = "https://download.vb-audio.com/Download_CABLE/VBCABLE_Driver_Pack45.zip"
CABLE_HOME = "https://vb-audio.com/Cable/"
CABLE_CREDIT = "https://vb-cable.com/"

# ★★ 安装器**不是自包含的**，它从**自己所在的目录**读驱动文件：
#   只把 VBCABLE_Setup_x64.exe 放进包里，一键安装会**必然失败**，而本机因为早就装好了
#   虚拟声卡，所以一直没暴露。证据（对 VBCABLE_Setup_x64.exe 937,728 字节做的静态分析）：
#     · 整个二进制里**没有任何 INF 内容**（无 DriverVer / ServiceBinary / [Version] /
#       Signature / Manufacturer，ASCII 与 UTF-16 都查过）→ 它不是把驱动嵌在自己身上；
#     · 但有一组用于**运行时拼名字**的片段：
#       "vbMmeCable" + "64" + "_win10.inf" / "vbaudio_cable" + "64" + "_win10.sys"；
#     · 导入表里有 GetModuleFileNameA/W（取自己的目录）+ SetupDiGetINFClassA（要 INF 路径）
#       + UpdateDriverForPlugAndPlayDevicesA（装驱动）。
#   官方 readme.txt 也是这么说的：「Just UNZIP the package in a folder somewhere on your
#   hard-disk and launch the Setup program from there」。
#   所以：**必须把下面这几个文件一起发**，缺一个按钮就是坏的。
CABLE_REQUIRED = ("vbMmeCable64_win10.inf", "vbaudio_cable64_win10.sys")
CABLE_PACK_FILES = CABLE_REQUIRED + ("vbaudio_cable64_win10.cat", "readme.txt",
                                     "VBCABLE_Setup_x64.exe", "VBCABLE_ControlPanel.exe")
# 首启自动尝试装虚拟声卡，只试**一次**（用户拒了 UAC 就不要再每次开机弹他）。
# 删掉这个文件 = 允许下次启动再自动试一次。
CABLE_AUTOTRIED = os.path.join(HERE, "cable_autotried")
# 官方 Pack45 里那个安装器的 SHA256。**提权运行之前必须核对**（理由见 check_cable_installer）：
# vbcable\ 在程序目录里、普通用户就能写，不核对就等于"谁都能让本程序把一个自己写的
# exe 提升到管理员"。官方换新版本时这个值会失配 —— 那种情况靠数字签名兜底，不会卡死。
CABLE_SETUP_SHA256 = "734C35DFA6D98F48782A451633CEB471166EC70D60482FD89A1123D0EE3C4F41"
# 同一时间只允许一个虚拟声卡安装流程（三个入口可能几乎同时触发，见 install_cable）
CABLE_INSTALL_LOCK = threading.Lock()


def cable_files_missing():
    """包内缺哪些安装必需的文件（空 = 齐全）。"""
    return [n for n in CABLE_REQUIRED
            if not os.path.exists(os.path.join(CABLE_DIR, n))]


def cable_state():
    """虚拟声卡状态：装没装、包内文件全不全。界面据此决定按钮怎么写。

    `installed` = **现在真的能用**（枚举到输出端点）；`registered` = 注册表里装了。
    两者分开是因为它们会不一致，而混在一起会给出自相矛盾的诊断：
      · 依赖装在 .venv、本进程是系统 Python → `import sounddevice` 失败 →
        设备枚举不出来，但注册表说装了。这时若把两者取"或"就变成"已装"，
        而同一个体检里的 do_check 又照设备列表打出"没找到 VB-CABLE ✗" —— 用户懵。
      · 设备被禁用 / 只装了半边 / 卸载残留 → `registered=True` 但 `installed=False`，
        这时该提示"修一下/重启一次"，而不是"已装、不用管"。
    """
    names = find_cable_names()
    return {"installed": bool(names),
            "registered": cable_registry_present(),
            "device": (names[0] if names else ""),
            "bundled": os.path.exists(CABLE_SETUP),
            "files_ok": not cable_files_missing(),
            "missing_files": cable_files_missing(),
            "url": CABLE_URL,
            "home": CABLE_HOME,
            "credit": CABLE_CREDIT}


def _cable_fetch_pack(on_line):
    """从官网下一份官方包，把需要的文件解到 vbcable\\。返回 0 = 齐了。"""
    on_line(i18n.L("从 VB-Audio 官网下载安装包（约 1.3MB）…",
                   "Downloading the installer package from VB-Audio (~1.3MB)…"))
    try:
        import io
        import urllib.request
        import zipfile
        with urllib.request.urlopen(CABLE_URL, timeout=60) as r:
            data = r.read()
        zf = zipfile.ZipFile(io.BytesIO(data))
        # zip 里的文件名大小写/路径不一定规整，按 basename 小写索引
        byname = {}
        for n in zf.namelist():
            byname.setdefault(os.path.basename(n.replace("/", "\\")).lower(), n)
        os.makedirs(CABLE_DIR, exist_ok=True)
        got = []
        for n in CABLE_PACK_FILES:
            src = byname.get(n.lower())
            if not src:
                continue
            # ★ 先写 .part 再原子改名：直接写最终文件名的话，中途失败（磁盘满 / 被杀 /
            #   杀软插手）会留下**半截文件**，而 cable_files_missing() 只 exists() 一下就
            #   认为"有了"，下一次点击就把半截 exe 提权跑起来。
            final = os.path.join(CABLE_DIR, n)
            tmp = final + ".part"
            with zf.open(src) as fsrc, open(tmp, "wb") as dst:
                dst.write(fsrc.read())
            os.replace(tmp, final)
            got.append(n)
        missing_now = [n for n in CABLE_PACK_FILES if n not in got]
        if missing_now:
            # ★ 官方包改结构（比如 Pack46 换了文件名）时**必须说出来**。
            #   原来的写法是"✓ 已解出 0 个文件"然后当作成功 —— 于是会拿 vbcable\ 里
            #   上一版的残留继续用，装的不是你以为的那一版。
            on_line(i18n.L("✗ 官方包里没找到这些文件：" + "、".join(missing_now),
                           "✗ These files are not in the official package: "
                           + ", ".join(missing_now)))
            on_line(i18n.L("   （官方可能改了打包结构。可以从官网手动下载解压到 vbcable\\）",
                           "   (The vendor may have changed the package layout. You can "
                           "download it manually and unzip it into vbcable\\)"))
            return 1
        on_line(i18n.L(f"✓ 已解出 {len(got)} 个文件到 vbcable\\：",
                       f"✓ Extracted {len(got)} file(s) into vbcable\\: ")
                + "、".join(got))
    except Exception as e:
        on_line(i18n.L(f"✗ 下载失败：{type(e).__name__}: {e}",
                       f"✗ Download failed: {type(e).__name__}: {e}"))
        on_line(i18n.L(f"   手动下载：{CABLE_URL}",
                       f"   Download manually: {CABLE_URL}"))
        on_line(i18n.L("   解压后把**整个包**里的 VBCABLE_Setup_x64.exe、vbMmeCable64_win10.inf、"
                       "vbaudio_cable64_win10.sys 一起放进程序目录的 vbcable\\ 里，再点一次本按钮",
                       "   Unzip it and put VBCABLE_Setup_x64.exe, vbMmeCable64_win10.inf and "
                       "vbaudio_cable64_win10.sys — **the whole set** — into the program's "
                       "vbcable\\ folder, then click this button again"))
    return 0 if not cable_files_missing() and os.path.exists(CABLE_SETUP) else 1


def install_cable(on_line):
    """装虚拟声卡：包内带安装器就直接提权运行；没带（或不全）就先去官网补齐再运行。

    为什么要提权：VB-CABLE 是内核音频驱动，它**自己的安装器**要求管理员 ——
    这次 UAC 与本程序无关（本体是纯用户态），日志里要讲清楚，免得用户以为程序在要权限。

    ⚠ 这里只能"把官方安装器拉起来"，**不能静默装**：该 exe 没有任何命令行开关
    （二进制里没有 -i / -s / -h / /S / usage / silent 之类的串），它是个必须人点
    「Install Driver」的向导。官方 readme 还写明装完**必须重启**系统才算装完。
    """
    # ★ 闸门：同一时间只允许一个安装流程。三个入口（界面按钮 / 「全部安装」第③步 /
    #   首启自动）都可能几乎同时触发，原来会**弹两次 UAC、开两个向导**去动同一套
    #   .inf/.sys，通常两个都装不成。非阻塞拿锁，拿不到就直说"已经在装了"。
    if not CABLE_INSTALL_LOCK.acquire(blocking=False):
        on_line(i18n.L("虚拟声卡的安装已经在进行了，这次不重复拉（看上面的输出）",
                       "The virtual-audio-cable install is already in progress; not "
                       "starting another one (see the output above)"))
        return 0
    try:
        # 再复查一次：用户可能在自动流程的 6 秒等待里已经自己点了按钮装完了。
        if cable_state()["installed"]:
            on_line(i18n.L("虚拟声卡已经在用了，跳过 ✓",
                           "The virtual audio cable is already in use, skipping ✓"))
            return 0
        return _install_cable_locked(on_line)
    finally:
        CABLE_INSTALL_LOCK.release()


def _install_cable_locked(on_line):
    exe = CABLE_SETUP
    if not os.path.exists(exe) or cable_files_missing():
        miss = cable_files_missing()
        if miss:
            on_line(i18n.L("安装器不完整（缺 " + "、".join(miss) + "），先去官网补全…",
                           "The installer is incomplete (missing " + ", ".join(miss)
                           + "); fetching the full set from the official site…"))
        if _cable_fetch_pack(on_line) != 0:
            on_line(i18n.L("✗ 没凑齐安装必需的文件，一键安装做不了。"
                           "（只放一个 VBCABLE_Setup_x64.exe 是不够的 —— 它要从自己所在目录读 "
                           "vbMmeCable64_win10.inf 和 vbaudio_cable64_win10.sys）",
                           "✗ The files needed to install are still missing, so one-click "
                           "install cannot work. (Dropping in VBCABLE_Setup_x64.exe alone is not "
                           "enough — it reads vbMmeCable64_win10.inf and "
                           "vbaudio_cable64_win10.sys from its own folder.)"))
            return 1

    # ★ 提权运行之前必须确认"这就是那个安装器"（详见 check_cable_installer 的注释：
    #   vbcable\ 普通用户就能写，不查就等于给低权限程序一条提权路）。
    ok_sig, why = check_cable_installer(exe)
    on_line(i18n.L(f"校验安装器：{why}", f"Verifying the installer: {why}"))
    if not ok_sig:
        on_line(i18n.L("✗ 拒绝提权运行它 —— 这个 exe 既不是官方那一版，也没有有效数字签名。"
                       "请从 VB-Audio 官网手动下载安装，或把官方 vbcable 包重新解压到 vbcable\\",
                       "✗ Refusing to run it elevated — this exe is neither the official "
                       "revision nor validly signed. Install it manually from the VB-Audio "
                       "site, or unzip the official vbcable package into vbcable\\ again"))
        return 1

    on_line(i18n.L("用管理员权限启动 VB-CABLE 安装器（会弹一次 UAC，点「是」）…",
                   "Launching the VB-CABLE installer elevated (one UAC prompt — click Yes)…"))
    try:
        import ctypes
        rc = ctypes.windll.shell32.ShellExecuteW(None, "runas", exe, "", CABLE_DIR, 1)
    except Exception as e:
        on_line(i18n.L(f"✗ 启动安装器失败：{e!r}", f"✗ Could not start the installer: {e!r}"))
        return 1
    if rc <= 32:
        on_line(i18n.L(f"✗ 提权被拒绝或失败（ShellExecute 返回 {rc}）",
                       f"✗ Elevation denied or failed (ShellExecute returned {rc})"))
        return 1
    on_line(i18n.L("安装器窗口出来后，点它上面的「Install Driver」，等它说 Installation Complete。",
                   "When the installer window appears, click “Install Driver” in it and wait "
                   "for “Installation Complete”."))
    on_line(i18n.L("⚠ VB-Audio 官方 readme 写明：装完**必须重启一次**系统才算装完。",
                   "⚠ VB-Audio's own readme states that you **must reboot** to finalize the "
                   "installation."))
    on_line(i18n.L("重启后回「设置 → 环境体检」确认虚拟声卡已被识别；"
                   "再在输入法里把麦克风选成 “CABLE Output (VB-Audio Virtual Cable)”。",
                   "After rebooting, come back to Settings → Environment check to confirm the "
                   "cable is detected, then select “CABLE Output (VB-Audio Virtual Cable)” as "
                   "the microphone in your input method editor."))
    on_line(i18n.L("（本程序每 5 秒重试一次找设备：万一没重启设备就出现了，它会自己接上，不用管。）",
                   "(This program retries every 5 seconds: if the device shows up without a "
                   "reboot, it will pick it up on its own.)"))
    return 0


def _sha256_file(path):
    try:
        import hashlib
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest().upper()
    except OSError:
        return ""


def _authenticode_ok(path):
    """WinVerifyTrust：这个 exe 有没有**有效的** Authenticode 签名（含证书链）。

    纯 ctypes，不启外部进程 —— 策略受限的机器上也能用；故意设成
    「不联网查吊销 + 只用本地缓存」，免得在离线机器上卡住。
    返回 (是否有效, 说明)。
    """
    import ctypes
    from ctypes import wintypes

    class GUID(ctypes.Structure):
        _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD),
                    ("Data3", wintypes.WORD), ("Data4", ctypes.c_ubyte * 8)]

    class WINTRUST_FILE_INFO(ctypes.Structure):
        _fields_ = [("cbStruct", wintypes.DWORD),
                    ("pcwszFilePath", wintypes.LPCWSTR),
                    ("hFile", wintypes.HANDLE),
                    ("pgKnownSubject", ctypes.POINTER(GUID))]

    class WINTRUST_DATA(ctypes.Structure):
        _fields_ = [
            ("cbStruct", wintypes.DWORD),
            ("pPolicyCallbackData", ctypes.c_void_p),
            ("pSIPClientData", ctypes.c_void_p),
            ("dwUIChoice", wintypes.DWORD),
            ("fdwRevocationChecks", wintypes.DWORD),
            ("dwUnionChoice", wintypes.DWORD),
            ("pFile", ctypes.POINTER(WINTRUST_FILE_INFO)),
            ("dwStateAction", wintypes.DWORD),
            ("hWVTStateData", wintypes.HANDLE),
            ("pwszURLReference", wintypes.LPCWSTR),
            ("dwProvFlags", wintypes.DWORD),
            ("dwUIContext", wintypes.DWORD),
            ("pSignatureSettings", ctypes.c_void_p),
        ]

    # WINTRUST_ACTION_GENERIC_VERIFY_V2 {00AAC56B-CD44-11d0-8CC2-00C04FC295EE}
    action = GUID(0x00AAC56B, 0xCD44, 0x11D0,
                  (ctypes.c_ubyte * 8)(0x8C, 0xC2, 0x00, 0xC0, 0x4F, 0xC2, 0x95, 0xEE))
    fi = WINTRUST_FILE_INFO(ctypes.sizeof(WINTRUST_FILE_INFO),
                            ctypes.c_wchar_p(os.path.abspath(path)), None, None)
    wd = WINTRUST_DATA()
    wd.cbStruct = ctypes.sizeof(WINTRUST_DATA)
    wd.dwUIChoice = 2                     # WTD_UI_NONE：绝不弹窗
    wd.fdwRevocationChecks = 0            # WTD_REVOKE_NONE：不联网
    wd.dwUnionChoice = 1                  # WTD_CHOICE_FILE
    wd.pFile = ctypes.pointer(fi)
    wd.dwStateAction = 1                  # WTD_STATEACTION_VERIFY
    wd.dwProvFlags = 0x1000 | 0x100       # CACHE_ONLY_URL_RETRIEVAL | SAFER_FLAG
    try:
        wt = ctypes.windll.wintrust
        hr = wt.WinVerifyTrust(None, ctypes.byref(action), ctypes.byref(wd))
        # 必须收尾释放状态，否则句柄泄漏
        wd.dwStateAction = 2              # WTD_STATEACTION_CLOSE
        try:
            wt.WinVerifyTrust(None, ctypes.byref(action), ctypes.byref(wd))
        except Exception:
            pass
        if hr == 0:
            return True, "签名有效"
        return False, "0x%08X" % (hr & 0xFFFFFFFF)
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"


def check_cable_installer(path):
    """★ 提权运行之前必须过这一关：**这个 exe 是不是我们认得的那个**。

    为什么非做不可 —— 这是一条真实的提权路径：
      `vbcable\\` 就在程序目录里，**普通用户权限就能写**。一个低权限的恶意程序
      把 `VBCABLE_Setup_x64.exe` 换成自己的东西，然后等用户点「一键安装虚拟声卡」，
      我们的 `ShellExecuteW(None, "runas", exe, ...)` 就会把它提升到管理员。
      UAC 框上显示的还是用户预期的那个名字 —— 从"普通用户进程"到"管理员"就这么一步。

    判定规则（两选一即可，这样官方以后发新版本也不会把一键安装卡死）：
      · SHA256 命中我们审过的那份官方文件；**或者**
      · 有有效的 Authenticode 签名（证书链可信）—— 官方包是 BUREL VINCENT 签的。
    返回 (是否放行, 给用户看的一行说明)。
    """
    if not path or not os.path.exists(path):
        return False, i18n.L("文件不存在", "file does not exist")
    digest = _sha256_file(path)
    if digest and digest == CABLE_SETUP_SHA256:
        return True, i18n.L(f"SHA256 与官方文件一致（{digest[:16]}…）",
                            f"SHA256 matches the official file ({digest[:16]}…)")
    ok, why = _authenticode_ok(path)
    if ok:
        return True, i18n.L(f"不是我们审过的那一版，但有有效数字签名（{why}）—— 放行",
                            f"Not the revision we audited, but it carries a valid digital "
                            f"signature ({why}) — allowed")
    return False, i18n.L(
        f"既不是官方文件（SHA256={digest[:16] or '读取失败'}…），也没有有效数字签名（{why}）",
        f"Neither the official file (SHA256={digest[:16] or 'unreadable'}…) nor validly "
        f"signed ({why})")
