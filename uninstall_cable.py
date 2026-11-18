"""VB-CABLE 的官方卸载流程、驱动探测与残留清理。"""

import os
import re
import time
import winreg

import i18n
from uninstall_helpers import HERE, _proc_seen, log, run


# 虚拟声卡（VB-CABLE）：包内带的官方安装器 + 官方注册的卸载入口
CABLE_DIR = os.path.join(HERE, "vbcable")
CABLE_SETUP_NAME = "VBCABLE_Setup_x64.exe"
CABLE_UNINST_ROOT = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"
# 官方安装会留下的两处痕迹（探测用；**不看 sounddevice**，理由见 do_cable 上面那段）
CABLE_SVC_NAMES = ("VB-Cable", "VBAudioVACMME")


# ---------------------------------------------------------------- 虚拟声卡（VB-CABLE）
# 语音的物理前提，但**它不是本程序装的**（用户点界面按钮装的官方驱动），
# 而且是**系统级**的：OBS / 变声器 / 直播工具可能也在用它。
#
# ⚠ 探测**不依赖 sounddevice**：清理脚本经常跑在一个没装依赖的解释器上（系统 Python），
#   那时 `import sounddevice` 直接失败，用"找不到设备"判断就会得出"没装"的**错结论** ——
#   用户会对着一台明明装了驱动的机器看到"不存在"。所以只读注册表，跟音频依赖无关。
def _cable_uninstall_exe():
    """官方注册的卸载程序路径（就是 Windows「应用和功能」里那条 UninstallString）。

    官方 Pack45 在注册表里留下的那条：
      HKLM\\SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\VB:VBCABLE {87459874-1236-4469}
        DisplayName     = "VBCABLE, The Virtual Audio Cable"
        Publisher       = VB-Audio Software
        UninstallString = C:\\Program Files\\VB\\CABLE\\VBCABLE_Setup_x64.exe   ← **不带参数**
        （**没有** QuietUninstallString → 官方确实不提供静默卸载，只能点 GUI 按钮）
    """
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, CABLE_UNINST_ROOT) as k:
            i = 0
            while True:
                try:
                    sub = winreg.EnumKey(k, i)
                except OSError:
                    break
                i += 1
                if "vbcable" not in sub.lower().replace(" ", ""):
                    continue
                try:
                    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                                        CABLE_UNINST_ROOT + "\\" + sub) as sk:
                        raw = str(winreg.QueryValueEx(sk, "UninstallString")[0]).strip()
                        # ★ 顺便核对"这一条确实是 VB-Audio 的"。光看子键名里有没有
                        #   "vbcable" 就提权执行它的 UninstallString 太宽了 —— 任何
                        #   往 HKLM\...\Uninstall 写过这种子键的软件都会被我们提权跑。
                        #   本机那条的 Publisher 是 "VB-Audio Software"、DisplayName 是
                        #   "VBCABLE, The Virtual Audio Cable"，以前这两个字段根本没读。
                        try:
                            pub = str(winreg.QueryValueEx(sk, "Publisher")[0])
                        except OSError:
                            pub = ""
                        try:
                            disp = str(winreg.QueryValueEx(sk, "DisplayName")[0])
                        except OSError:
                            disp = ""
                        blob = (pub + " " + disp).lower()
                        if not (("vb-audio" in blob) or ("vb-audio" in blob.replace(" ", ""))
                                or ("vbcable" in blob)):
                            continue
                except OSError:
                    continue
                # 可能是 "C:\...\setup.exe" /u 这种带参数的写法，把参数切掉。
                # 也展开 %ProgramFiles% 这类变量（官方那条是绝对路径，但别人写的
                # 可能是变量形式；不展开就会 os.path.exists 失败、静默退回包内那份）。
                raw = os.path.expandvars(raw)
                if raw.startswith('"'):
                    exe = raw[1:].split('"', 1)[0]
                else:
                    for sep in (" /", " -"):
                        if sep in raw:
                            raw = raw.split(sep, 1)[0]
                    exe = raw.strip()
                if exe and os.path.exists(exe):
                    return exe
    except OSError:
        pass
    return None


def cable_installed_probe():
    """装了没有 —— 只看注册表，不 import sounddevice。"""
    if _cable_uninstall_exe():
        return True
    for svc in CABLE_SVC_NAMES:
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                                r"SYSTEM\CurrentControlSet\Services" + "\\" + svc):
                return True
        except OSError:
            continue
    return False


# 官方 Pack45 里那个安装器的 SHA256 —— 提权运行**包内那份**之前必须核对。
# 清理在独立进程中运行，校验值与 app_install.py 保持同步。
CABLE_SETUP_SHA256 = "734C35DFA6D98F48782A451633CEB471166EC70D60482FD89A1123D0EE3C4F41"


def _sha256_file(path):
    """算文件的 SHA256（大写十六进制）。读不出来返回空串。"""
    try:
        import hashlib
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest().upper()
    except OSError:
        return ""


def do_cable(dry):
    """卸载虚拟声卡（VB-CABLE）。

    ⚠ 跟别的项**不是一类**，日志里必须讲清楚，否则用户会以为"点一下就好了"：
      1. 它是**系统级音频驱动**，OBS / 变声器 / 直播工具可能也在用；
      2. 官方**没有静默卸载** —— Windows 那条 UninstallString 就是安装器本身、不带参数，
         人必须在它窗口里点一下「Remove Driver」；
      3. 官方 readme：卸载**必须重启**系统才算卸完。
    所以本函数只做两件事：把官方卸载器提权拉起来 + 把上面三条讲明白。

    ★ 它**不进 VERIFY**：用户还没点完 GUI，核实环节就会喊"没删掉" —— 那是误报。
    """
    if not cable_installed_probe():
        log(i18n.L("  - 没装 VB-CABLE，不用卸",
                   "  - VB-CABLE is not installed; nothing to uninstall"))
        return
    if dry:
        log(i18n.L("  （预览）会启动 VB-CABLE 卸载器（需要管理员；要在它窗口里点"
                   "「Remove Driver」，卸完必须重启）",
                   "  (preview) would launch the VB-CABLE uninstaller (needs admin; click "
                   "“Remove Driver” in its window; a reboot is required afterwards)"))
        return
    exe = _cable_uninstall_exe() or os.path.join(CABLE_DIR, CABLE_SETUP_NAME)
    if not os.path.exists(exe):
        log(i18n.L(f"  ✗ 找不到卸载器（官方注册的路径和包内 {CABLE_SETUP_NAME} 都不在）。"
                   f"可以从 Windows「应用和功能」里卸载 VBCABLE，或从官网下一份放回 vbcable\\",
                   f"  ✗ No uninstaller found (neither the officially registered path nor the "
                   f"bundled {CABLE_SETUP_NAME}). Uninstall VBCABLE from Windows “Apps & "
                   f"features”, or download the package from the official site into vbcable\\"))
        return
    log(i18n.L(f"  用：{exe}", f"  Using: {exe}"))

    # ★ 提权之前先确认"这个 exe 值不值得提权"。两类来源，判定不同：
    #   · 包内的 vbcable\ —— **普通用户就能写**。低权限的恶意程序把它换成自己的 exe，
    #     再等用户点这里，我们就会把它提升到管理员。所以必须核对 SHA256。
    #   · HKLM 注册表里那条 UninstallString 指的路径（通常是 C:\Program Files\VB\CABLE\）
    #     —— 那个键**只有管理员能写**，而且 Program Files 也不许普通用户改，
    #     来源本身就是可信的；而且不核哈希才能容忍官方以后升级版本。
    inside_pkg = os.path.normcase(os.path.abspath(exe)).startswith(
        os.path.normcase(os.path.abspath(HERE)) + os.sep)
    if inside_pkg:
        digest = _sha256_file(exe)
        if digest != CABLE_SETUP_SHA256:
            log(i18n.L(f"  ✗ 拒绝提权运行包内的 {CABLE_SETUP_NAME}：SHA256 与官方文件不符"
                       f"（{digest[:16] or '读取失败'}…）。它可能被换过 —— "
                       f"从官网重新解压一份到 vbcable\\，或用 Windows「应用和功能」卸载 VBCABLE",
                       f"  ✗ Refusing to run the bundled {CABLE_SETUP_NAME} elevated: its "
                       f"SHA256 does not match the official file "
                       f"({digest[:16] or 'unreadable'}…). It may have been swapped — unzip a "
                       f"fresh copy into vbcable\\, or uninstall VBCABLE from Windows "
                       f"“Apps & features”"))
            return
        log(i18n.L(f"  ✓ 包内卸载器 SHA256 核对通过（{digest[:16]}…）",
                   f"  ✓ Bundled uninstaller SHA256 verified ({digest[:16]}…)"))
    else:
        log(i18n.L("  （这个路径来自 HKLM 官方卸载项，只有管理员能写，直接用它）",
                   "  (This path comes from the official HKLM uninstall entry, which only an "
                   "administrator can write — using it as-is)"))
    log(i18n.L("  ⚠ 虚拟声卡是**系统级驱动**：OBS / 变声器 / 直播工具可能也在用它，"
               "删了它们就没声了。",
               "  ⚠ The virtual audio cable is a **system-wide driver**: OBS, voice changers "
               "and streaming tools may be using it too — removing it silences them."))
    log(i18n.L("  用管理员权限启动官方卸载器（会弹一次 UAC，点「是」）…",
               "  Launching the official uninstaller elevated (one UAC prompt — click Yes)…"))
    try:
        import ctypes
        rc = ctypes.windll.shell32.ShellExecuteW(
            None, "runas", exe, "", os.path.dirname(exe), 1)
    except Exception as e:
        log(i18n.L(f"  ✗ 启动卸载器失败：{e!r}",
                   f"  ✗ Could not start the uninstaller: {e!r}"))
        return
    if rc <= 32:
        log(i18n.L(f"  ✗ 提权被拒绝或失败（ShellExecute 返回 {rc}）",
                   f"  ✗ Elevation denied or failed (ShellExecute returned {rc})"))
        return
    log(i18n.L("  ✓ 卸载器已启动：在它窗口里点「Remove Driver」，等它说驱动已移除。",
               "  ✓ The uninstaller has started: click “Remove Driver” in its window and wait "
               "for it to report the driver has been removed."))
    log(i18n.L("  ⚠ 卸完**必须重启一次**系统才算卸完（VB-Audio 官方 readme 的要求）。",
               "  ⚠ You **must reboot** afterwards to finalize it (VB-Audio's own readme)."))
    # ★ 等用户把那个窗口关掉再往下走。为什么要等：
    #   cable 排在最前面（见 ORDER 的注释），后面紧跟的就是"结束客户端进程" ——
    #   不等的话，用户还在向导弹窗里点，这边的控制台就已经断线了；而且"卸载"这件事
    #   本来就没完成，清理流程却已经宣称走完了。等它关掉，"卸载完成"和"继续收尾"
    #   在时间上才对得上。
    log(i18n.L("  ⏳ 等你把卸载器那个窗口关掉再继续（最多等 15 分钟）——"
               "在这之前我不会去结束客户端，免得你看着看着控制台就没了",
               "  ⏳ Waiting for you to close the uninstaller window before continuing "
               "(up to 15 minutes) — the client will not be stopped until then, so the "
               "console does not vanish under your hands"))
    if _wait_for_gui(CABLE_SETUP_NAME, 15 * 60):
        log(i18n.L("  ✓ 卸载器窗口已关闭，继续后面的清理",
                   "  ✓ The uninstaller window is closed; continuing with the rest"))
    else:
        log(i18n.L("  （没等到卸载器窗口，或者超过 15 分钟没关 —— 不再等了，继续后面的清理。"
                   "驱动如果没卸干净，重新勾这一项再来一次即可）",
                   "  (Did not see the uninstaller window, or it stayed open for over 15 "
                   "minutes — not waiting any longer; continuing. If the driver was not "
                   "fully removed, tick this item again)"))


CABLE_PROGRAM_DIR = r"C:\Program Files\VB"
CABLE_FILES_DIR = os.path.join(CABLE_PROGRAM_DIR, "CABLE")
# C:\Program Files\VB\CABLE 里**官方就这三个文件**。只有"一个不多一个不少"时才删这个目录 ——
# 多出任何东西就说明那不是我们认识的 VB-CABLE 安装，宁可不动。
CABLE_KNOWN_FILES = {"VBCABLE_Setup_x64.exe", "VBCABLE_ControlPanel.exe",
                     "vbMmeCable64_win10.inf"}

# ============================================================================
# ⚠⚠ 允许删的注册表路径：**写死的白名单**。
#   绝不从命令行/界面/配置里拼一个键路径进来删 —— "清注册表"最怕的就是多删一位。
#   路径只从这里来，删之前再 assert 一次在名单里。
#
#   特别注意 `HKLM\SOFTWARE\VB-Audio` 是**厂商级**键：Voicemeeter 也挂在它下面
#   （Banana / Potato 会写 VB-Audio\Voicemeeter 之类）。所以这里删的是
#   **`VB-Audio\Cable` 这一支**（里面只有 VBAudioCableWDM_* 这些 VB-CABLE 自己的设置），
#   且只有"删完之后厂商键空了"才顺手删那个空壳；只要还有别的子键，**一律不碰**。
# ============================================================================
CABLE_SVC_KEY_FMT = r"HKLM\SYSTEM\CurrentControlSet\Services" + "\\" + "%s"
CABLE_VENDOR_KEY = r"HKLM\SOFTWARE\VB-Audio"
CABLE_VENDOR_SUBKEY = r"Cable"
CABLE_REG_KEYS = [CABLE_SVC_KEY_FMT % s for s in CABLE_SVC_NAMES] + \
                 [CABLE_VENDOR_KEY + "\\" + CABLE_VENDOR_SUBKEY]


def _reg_enum(root, path, kind="subkey"):
    """枚举 HKLM 下某个键的子键名 / 值名（打不开就返回空列表）。"""
    out = []
    try:
        with winreg.OpenKey(root, path) as k:
            n = winreg.QueryInfoKey(k)[0 if kind == "subkey" else 1]
            for i in range(n):
                out.append(winreg.EnumKey(k, i) if kind == "subkey"
                           else winreg.EnumValue(k, i)[0])
    except OSError:
        pass
    return out


def _sc_state(name):
    """向 SCM 问这个服务的状态，形如 "4  RUNNING" / "3  STOP_PENDING"；问不到返回 ""。

    用来发现那种"注册表键已经删了、SCM 里还挂着"的**待删除**影子 —— 它就是
    安装时报 1072 的根因（见 do_cable_residue 里那段注释）。
    """
    rc, out = run(["sc", "query", name], timeout=60)
    m = re.search(r"STATE\s*:\s*(\d+)\s+(\S+)", out or "")
    return ("%s %s" % (m.group(1), m.group(2))) if m else ""


def _cable_uninstall_entries():
    """`HKLM\\...\\Uninstall` 下属于 VB-CABLE 的那几条。

    ⚠ 不能按子键名里有 "vbcable" 就删：任何软件都可能往这个根下写这种名字。
      这里跟 `_cable_uninstall_exe()` 用**同一套确认**（Publisher / DisplayName 里
      必须有 vb-audio / vbcable），确认不过的一律不删。返回完整 HKLM 路径。
    （漏了这一处是个真缺口：清完残留、设备也删了，可 app 的 `cable_registry_present()`
      仍然看到这条 → 界面永远停在"虚拟声卡现在用不了"那个横幅上，用户出不来。）
    """
    out = []
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, CABLE_UNINST_ROOT) as root:
            n = winreg.QueryInfoKey(root)[0]
            for i in range(n):
                try:
                    sub = winreg.EnumKey(root, i)
                except OSError:
                    break
                if "vbcable" not in sub.lower().replace(" ", ""):
                    continue
                try:
                    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                                        CABLE_UNINST_ROOT + "\\" + sub) as sk:
                        blob = ""
                        for v in ("Publisher", "DisplayName"):
                            try:
                                blob += " " + str(winreg.QueryValueEx(sk, v)[0])
                            except OSError:
                                pass
                except OSError:
                    continue
                # ★ 必须看到 **vb-audio**（厂商名），不能只看 "vbcable"：
                #   DisplayName 里带 vbcable 字样的第三方条目完全可能存在，
                #   只按它判断就会去删别人的卸载项。官方那条的 Publisher 是
                #   "VB-Audio Software"，所以这个判据既准又够。
                #   （名字过滤只是廉价的预筛，真正的判据在这一行。）
                low = blob.lower().replace(" ", "")
                if "vb-audio" in low:
                    out.append("HKLM\\" + CABLE_UNINST_ROOT + "\\" + sub)
    except OSError:
        pass
    return out


def _cable_svc_key_exists(name):
    """服务键在不在（单独抽出来：测试要能替换掉"真实注册表"这一层）。"""
    try:
        winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                       r"SYSTEM\CurrentControlSet\Services" + "\\" + name).Close()
        return True
    except OSError:
        return False


def _cable_svc_guard(name):
    """删服务键之前问一句"这真的是 VB-CABLE 的服务吗"。返回 (能不能删, 理由)。

      · 名字必须在 CABLE_SVC_NAMES 白名单里（调用方已保证，这里再兜一次）；
      · ImagePath / DisplayName / Description 里出现 **voicemeeter** → 绝不删（那是别人的声卡）；
      · ImagePath 有内容 → 必须指向 VB-CABLE 的驱动（vbaudio_cable64 / vbmmecable64）；
      · ImagePath 为空（半卸后 SCM 都不认的孤儿键）→ 允许删，日志里说明白。
    """
    if name not in CABLE_SVC_NAMES:
        return False, "不在白名单里"
    path = r"SYSTEM\CurrentControlSet\Services" + "\\" + name
    vals = {}
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path) as k:
            for v in ("ImagePath", "DisplayName", "Description"):
                try:
                    vals[v] = str(winreg.QueryValueEx(k, v)[0])
                except OSError:
                    vals[v] = ""
    except OSError:
        return False, "键不存在"
    if "voicemeeter" in " ".join(vals.values()).lower():
        return False, "里面有 Voicemeeter 字样，是别人家的声卡，不删"
    ip = vals.get("ImagePath", "").strip()
    if not ip:
        return True, "孤儿服务键（ImagePath 为空、SCM 已经不认它）"
    low = ip.lower()
    if "vbaudio_cable64" in low or "vbmmecable64" in low:
        return True, "ImagePath 指向 VB-CABLE 驱动"
    return False, "ImagePath 不指向 VB-CABLE 驱动（%s…），不删" % ip[:40]


def _cable_driver_packages():
    r"""从 `pnputil /enum-drivers` 里挑出 VB-CABLE 的驱动包名。

    ⚠ 不能写死 `oem634.inf`：那只在"已发布"时存在，而我们要处理的恰恰是
      "只剩 staged、发布名已经没了"的半卸状态 —— 写死的话命令会报
      "没有匹配的驱动包"，而 DriverStore 那份**原地留着**，脚本看上去却跑完了。
      返回 Published Name 和 Original Name 两种写法，逐个试（pnputil 两种都收）。
    ⚠ 判据是 **vbmmecable / vbaudio_cable** 这些 VB-CABLE 专属字样，
      不能只看 "Provider 是 VB-Audio" —— Voicemeeter 的 Provider 也是 VB-Audio，
      按厂商匹配会把人家的驱动包删掉。
    ⚠ 名字**不能按英文标签解析**：pnputil 的输出是**本地化**的，中文系统上打的是
      「发布名称 / 原始名称」而不是 "Published Name / Original Name"。所以在块里抓
      `.inf` 结尾的 token —— 跟语言无关。
    ⚠⚠ 分块必须容忍 CRLF：块之间是 `\r\n\r\n`，用 `split("\n\n")` **切不开**
      （两个 \n 中间夹着 \r），于是整份清单被当成一个块，里面"恰好"含 vbmmecable
      就通过筛选 —— 结果把**全机器几百个驱动包**都收了进来。干跑预览一眼看出来
      （列了几百个 .inf），但真跑就是灾难。现在用 `re.split(r"\r?\n\s*\r?\n")`，
      并且**加了一条数量上限**：VB-CABLE 只有 1 个驱动包，匹配到超过 4 个
      一律视为解析出错、直接返回空（宁可不删，也不乱删）。
    """
    rc, out = run(["pnputil", "/enum-drivers"], timeout=90)
    names = []
    for blk in re.split(r"\r?\n\s*\r?\n", out):
        if "vbmmecable" not in blk.lower() and "vbaudio_cable" not in blk.lower():
            continue
        for m in re.finditer(r"[^\s\\/:]+\.inf", blk, re.I):
            names.append(m.group(0).strip())
    seen, uniq = set(), []
    for n in names:
        if n.lower() not in seen:
            seen.add(n.lower())
            uniq.append(n)
    if len(uniq) > 4:
        log(i18n.L(f"  ✗ 解析 pnputil 输出时匹配到 {len(uniq)} 个驱动包（正常只有 1 个），"
                   f"判定为解析出错 —— **一个都不删**，请把这个情况反馈给作者",
                   f"  ✗ Parsing pnputil matched {len(uniq)} driver packages (normally just 1); "
                   f"treating it as a parse error — **deleting nothing**. Please report this"))
        return []
    return uniq


def _cable_residue_state():
    """官方卸载器**永远不碰**的那几处，逐项探一遍（给日志和"清完没清完"用）。"""
    out = []
    for svc in CABLE_SVC_NAMES:
        if not _cable_svc_key_exists(svc):
            # ★ 注册表键没了、SCM 里还挂着 = "待删除"影子。它**不会**自己消失，
            #   而且会让下一次安装报 1072 —— 必须列进残留清单，不能当"干净"。
            st = _sc_state(svc)
            if st:
                out.append("SCM 待删除 %s（%s）" % (svc, st))
            continue
        ok, why = _cable_svc_guard(svc)
        out.append("service %s%s" % (svc, "" if ok else "（不删：%s）" % why))
    subs = _reg_enum(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\VB-Audio", "subkey")
    if CABLE_VENDOR_SUBKEY in subs:
        out.append(r"HKLM\SOFTWARE\VB-Audio\Cable")
    others = [s for s in subs if s != CABLE_VENDOR_SUBKEY]
    if others:
        out.append(r"HKLM\SOFTWARE\VB-Audio 下还有别的（" + ",".join(others) + "）不动")
    out += ["driver " + n for n in _cable_driver_packages()]
    for k in _cable_uninstall_entries():
        out.append(k + "（应用和功能里那条）")
    if os.path.isdir(CABLE_FILES_DIR):
        try:
            files = sorted(os.listdir(CABLE_FILES_DIR))
        except OSError:
            files = []
        if files and set(files) <= CABLE_KNOWN_FILES:
            out.append(CABLE_FILES_DIR + "（官方那三个文件）")
        else:
            out.append(CABLE_FILES_DIR + "（内容不是官方那三个，不动）")
    return out


def do_cable_residue(dry):
    """清除虚拟声卡残留（`cable_residue`）。

    为什么需要它：官方卸载器只会删掉**设备**和「应用和功能」里那条，
    服务键、`HKLM\\SOFTWARE\\VB-Audio\\Cable`、DriverStore 驱动包、`oem*.inf` 全都留着。
    这些残留会把**下一次安装**挡住（现象：注册表里有、设备枚举不出来，
    在官方安装器里点 Install Driver 没反应）。清干净 → 重启 → 再装一次就好。

    ★★ 安全底线（用户专门叮嘱过"清注册表一定注意，别清错了"）★★
      · 能删的注册表路径是**写死的白名单** `CABLE_REG_KEYS`，删之前 assert 一次，
        路径**绝不**从命令行/界面/配置里来；
      · `HKLM\\SOFTWARE\\VB-Audio` 是**厂商级**键，Voicemeeter 也挂在下面 ——
        只删 `VB-Audio\\Cable` 这一支；只有"删完之后厂商键空了"才顺手删空壳，
        底下还有别的子键就**一律不碰**；
      · 服务键删之前用 `_cable_svc_guard()` 验一遍（有 Voicemeeter 字样、
        或 ImagePath 不指向 VB-CABLE 驱动 → 拒绝删）；
      · 驱动包按 **vbmmecable / vbaudio_cable** 字样匹配，不看"Provider 是 VB-Audio"
        （Voicemeeter 的 Provider 也是 VB-Audio）；
      · `C:\\Program Files\\VB\\CABLE` 只在"文件恰好是官方那三个"时才删，
        `VB\\Voicemeeter` 之类绝不碰。

    它**不进 VERIFY**（不是"勾了就该消失"的东西），也不需要人点 GUI。
    """
    before = _cable_residue_state()
    if not before:
        log(i18n.L("  - 没有 VB-CABLE 残留，不用清",
                   "  - No VB-CABLE leftovers found; nothing to clear"))
        return
    log(i18n.L("  发现残留：" + "、".join(before),
               "  Leftovers found: " + ", ".join(before)))
    if dry:
        log(i18n.L("  （预览）只会删这几处（白名单写死，别处一律不动）："
                   "服务键 VB-Cable / VBAudioVACMME、HKLM\\SOFTWARE\\VB-Audio\\Cable、"
                   "DriverStore 里的 VB-CABLE 驱动包、C:\\Program Files\\VB\\CABLE"
                   "（仅当里面恰好是官方那三个文件）。"
                   "**Voicemeeter 的键和目录一个都不会碰。** 清完要重启再重装",
                   "  (preview) would only delete these (hard-coded allowlist, nothing else): the "
                   "service keys VB-Cable / VBAudioVACMME, HKLM\\SOFTWARE\\VB-Audio\\Cable, the "
                   "VB-CABLE driver packages in the DriverStore, and C:\\Program Files\\VB\\CABLE "
                   "(only when it holds exactly the three official files). **Voicemeeter keys and "
                   "folders are never touched.** Reboot and reinstall afterwards"))
        return

    # ---------------------------------------------------------------- 1) 服务键
    # ★★ 顺序必须是 **先 stop、再 delete**。为什么（实测踩到，代价是用户录视频时卡住）：
    #   一个**正在运行的内核驱动**被 `sc delete` 之后，SCM 会把它标成"待删除"
    #   （ERROR_SERVICE_MARKED_FOR_DELETE = 1072），而且这个状态**在驱动卸载前一直不消**。
    #   用户随后去跑官方安装器，安装器要创建同名服务 → 直接弹
    #   「Unknown Error 1072 … Be sure to run this program in Administrator mode」——
    #   那句提示是**误导**（他本来就是管理员跑的），真因是我们留下的"待删除"服务。
    #   先 stop 能让驱动尽快卸载；卸不掉（STOP_PENDING 卡住）就只剩重启一条路，
    #   所以这里要**明确告诉用户"必须重启"**，而不是让他对着 1072 干瞪眼。
    session_restart_needed = False
    for svc in CABLE_SVC_NAMES:
        if not _cable_svc_key_exists(svc):
            # 注册表键没了，但 SCM 里可能还留着"待删除"的影子 —— 探测一下。
            # 这个影子**删不掉**（sc delete 会回 1072），只能靠重启清掉，
            # 所以这里只报状态并让用户知道"必须重启"，别让他反复点安装。
            st = _sc_state(svc)
            if st:
                log(i18n.L(f"  ⚠ SCM 里还留着 {svc}（状态 {st}，注册表键已删）—— "
                           f"这就是「待删除」状态，**必须重启一次**才能创建同名服务",
                           f"  ⚠ {svc} is still known to the SCM (state {st}, registry key "
                           f"already gone) — that is the “marked for deletion” state; "
                           f"**a reboot is required** before the same service can be created"))
                session_restart_needed = True
            continue
        ok, why = _cable_svc_guard(svc)
        if not ok:
            log(i18n.L(f"  · 跳过服务 {svc}：{why}", f"  · Skipping service {svc}: {why}"))
            continue
        run(["sc", "stop", svc], timeout=90)          # ★ 先停，别直接 delete
        time.sleep(1.0)
        st = _sc_state(svc)
        if st and "STOP" in st.upper() and "STOPPED" not in st.upper():
            log(i18n.L(f"  ⚠ {svc} 停不下来（{st}）—— 重启一次系统后它就自然没了",
                       f"  ⚠ {svc} will not stop ({st}) — a reboot will clear it"))
            session_restart_needed = True
        run(["sc", "delete", svc], timeout=60)
        if _cable_svc_key_exists(svc):     # SCM 不认的孤儿键 sc delete 删不掉，得直接删键
            hklm_path = CABLE_SVC_KEY_FMT % svc
            assert hklm_path in CABLE_REG_KEYS, hklm_path       # ★ 白名单守卫
            run(["reg", "delete", hklm_path, "/f"], timeout=60)
        log(i18n.L(f"  ✓ 服务键 {svc} 已删（{why}）",
                   f"  ✓ Service key {svc} removed ({why})"))

    # ---------------------------------------------------------------- 2) 厂商键（只删 Cable 那一支）
    subs = _reg_enum(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\VB-Audio", "subkey")
    if CABLE_VENDOR_SUBKEY in subs:
        key = CABLE_VENDOR_KEY + "\\" + CABLE_VENDOR_SUBKEY
        assert key in CABLE_REG_KEYS, key                       # ★ 白名单守卫
        run(["reg", "delete", key, "/f"], timeout=60)
        log(i18n.L(r"  ✓ HKLM\SOFTWARE\VB-Audio\Cable 已删（只有 VB-CABLE 自己的设置）",
                   r"  ✓ HKLM\SOFTWARE\VB-Audio\Cable removed (only VB-CABLE's own settings)"))
    others = [s for s in subs if s != CABLE_VENDOR_SUBKEY]
    if others:
        log(i18n.L(r"  · HKLM\SOFTWARE\VB-Audio 下还有 " + "、".join(others)
                   + "（Voicemeeter 之类），**一个都没动**",
                   r"  · HKLM\SOFTWARE\VB-Audio still has " + ", ".join(others)
                   + " (Voicemeeter etc.) — **left untouched**"))
    elif _reg_enum(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\VB-Audio", "subkey") == [] \
            and _reg_enum(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\VB-Audio", "value") == []:
        run(["reg", "delete", CABLE_VENDOR_KEY, "/f"], timeout=60)
        log(i18n.L(r"  ✓ HKLM\SOFTWARE\VB-Audio 已经空了，顺手删掉这个空壳键",
                   r"  ✓ HKLM\SOFTWARE\VB-Audio is now empty; removed the empty shell key"))

    # ------------------------------------------------- 2.5) 「应用和功能」里那条卸载项
    # ⚠ 必须删：app 的 cable_registry_present() 会看到它 → 界面一直停在
    #   "虚拟声卡现在用不了"那个横幅上，用户怎么清都出不来。
    #   只删**验明正身过**的那几条（名字含 vbcable + Publisher/DisplayName 是 VB-Audio）。
    for key in _cable_uninstall_entries():
        assert key.startswith("HKLM\\" + CABLE_UNINST_ROOT + "\\"), key   # ★ 只许在这个根下
        run(["reg", "delete", key, "/f"], timeout=60)
        log(i18n.L("  ✓ 删掉「应用和功能」里那条：" + key.rsplit("\\", 1)[-1],
                   "  ✓ Removed the “Apps & features” entry: " + key.rsplit("\\", 1)[-1]))

    # ---------------------------------------------------------------- 3) 驱动包    # 一个包会有两个名字（发布的 oemNN.inf + 原始的 vbmmecable64_win10.inf），
    # pnputil 只认**发布名**。所以先试发布名，成功就停；两个都失败才报错 ——
    # 不然日志里会出现一行没意义的"✗ 指定的文件不是安装的 OEM INF"。
    names = _cable_driver_packages()
    names.sort(key=lambda n: (not n.lower().startswith("oem"), n.lower()))
    for name in names:
        rc, out = run(["pnputil", "/delete-driver", name, "/uninstall", "/force"], timeout=180)
        tail = (out or "").strip().splitlines()
        if rc == 0:
            log(i18n.L(f"  ✓ 驱动包已删（{name}）",
                       f"  ✓ Driver package removed ({name})"))
            break
        log(i18n.L(f"  · 驱动包 {name} 这个写法删不掉（{tail[-1][:60] if tail else '?'}），换下一个名字",
                   f"  · Driver package {name} could not be removed this way "
                   f"({tail[-1][:60] if tail else '?'}); trying the other name"))
    else:
        if names:
            log(i18n.L("  ✗ 驱动包两种写法都没删掉（多半是正被占用或权限不足）",
                       "  ✗ Neither name worked (usually in use, or not enough rights)"))

    # ---------------------------------------------------------------- 4) 程序目录（只认官方那三个文件）
    if os.path.isdir(CABLE_FILES_DIR):
        try:
            files = sorted(os.listdir(CABLE_FILES_DIR))
        except OSError:
            files = []
        if files and set(files) <= CABLE_KNOWN_FILES:
            for fn in files:
                try:
                    os.remove(os.path.join(CABLE_FILES_DIR, fn))
                except OSError as e:
                    log(i18n.L(f"  ✗ 删不掉 {fn}：{e}", f"  ✗ Could not delete {fn}: {e}"))
            try:
                os.rmdir(CABLE_FILES_DIR)
                log(i18n.L(r"  ✓ 删掉 C:\Program Files\VB\CABLE（里面恰好是官方那三个文件）",
                           r"  ✓ Removed C:\Program Files\VB\CABLE (exactly the three official files)"))
            except OSError:
                pass
        elif files:
            log(i18n.L(r"  · C:\Program Files\VB\CABLE 里还有别的东西（"
                       + "、".join(files[:5]) + "），**没动它**",
                       r"  · C:\Program Files\VB\CABLE holds other files ("
                       + ", ".join(files[:5]) + "); **left alone**"))
    if os.path.isdir(CABLE_PROGRAM_DIR):
        try:
            left = os.listdir(CABLE_PROGRAM_DIR)
        except OSError:
            left = []
        if not left:
            try:
                os.rmdir(CABLE_PROGRAM_DIR)
                log(i18n.L(r"  ✓ C:\Program Files\VB 空了，删掉",
                           r"  ✓ C:\Program Files\VB is empty; removed"))
            except OSError:
                pass
        else:
            log(i18n.L(r"  · C:\Program Files\VB 下还有 " + "、".join(left)
                       + "（Voicemeeter 之类），**没动**",
                       r"  · C:\Program Files\VB still has " + ", ".join(left)
                       + " (Voicemeeter etc.); **left alone**"))

    after = _cable_residue_state()
    if after:
        log(i18n.L("  ⚠ 还剩：" + "、".join(after) + "（多半是权限不足或驱动包正被占用）",
                   "  ⚠ Still present: " + ", ".join(after)
                   + " (usually a permissions or in-use problem)"))
    else:
        log(i18n.L("  ✓ 残留已清干净。**现在重启一次系统**，然后点「一键安装虚拟声卡」重新装",
                   "  ✓ Leftovers cleared. **Reboot now**, then click “install the virtual audio "
                   "cable” again"))
    if session_restart_needed:
        log(i18n.L("  ⚠⚠ 这次**必须重启**：还有个服务停在「待删除 / 停不下来」的状态，"
                   "不重启的话官方安装器会报 `Unknown Error 1072`（它提示「请用管理员运行」是误导，"
                   "你本来就是管理员）。重启后再装即可。",
                   "  ⚠⚠ **A reboot is required this time**: a service is stuck in the "
                   "“marked for deletion / will not stop” state. Without a reboot the official "
                   "installer fails with `Unknown Error 1072` (its “run as administrator” hint is "
                   "misleading — you already are). Reboot, then install again."))
    log(i18n.L("  （重启这一步省不掉：Windows 要重启后才会重新枚举音频设备）",
               "  (The reboot cannot be skipped: Windows only re-enumerates audio devices "
               "after a restart)"))


def _wait_for_gui(image_name, seconds=900):
    """等一个 GUI 进程消失（用户把窗口关了）。返回 True = 等到了。

    用 `_proc_seen()`（tasklist /FI，不带管道、不碰 GNU find —— 那个坑见文件头）。
    先确认它真的起来了再等：用户拒了 UAC 的话进程根本不存在，那就别在这儿空等 15 分钟。
    """
    try:
        time.sleep(1.5)                       # 给它一点时间起来
        if not _proc_seen(image_name):
            return False
        deadline = time.time() + seconds
        while time.time() < deadline:
            time.sleep(2.0)
            if not _proc_seen(image_name):
                return True
    except Exception:
        return False
    return False
