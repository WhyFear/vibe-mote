"""Windows 自启、权限和系统维护操作。"""

import json
import os
import subprocess
import sys
import time

import i18n
from app_config import HERE
from app_events import BUS
from app_install import CREATE_NO_WINDOW, VENV
from launcher import autostart_command


AUTOSTART_NAME = "VibeMote"


def is_elevated():
    try:
        import ctypes
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def _read_python_txt():
    """读 python.txt 里那一行解释器路径。

    ⚠ 编码：启动器（vbs）是用 **ANSI/GBK** 读这个文件的，而这里有中文路径时
    用 UTF-8 读会得到乱码、`os.path.exists` 直接为假 —— 两边读法不一致就是个雷。
    所以先按 UTF-8 试，不成就按系统 ANSI 再来一次。
    """
    p = os.path.join(HERE, "python.txt")
    try:
        raw = open(p, "rb").read()
    except OSError:
        return None
    for enc in ("utf-8-sig", "utf-8", "mbcs", "gbk"):
        try:
            line = raw.decode(enc).strip().splitlines()[0].strip()
        except (UnicodeDecodeError, LookupError):
            continue
        except IndexError:
            return None
        if line and os.path.exists(line):
            return line
    return None


def host_pythonw():
    """跑「清理脚本 / 一次性优化」该用哪个解释器 —— **必须在 .venv 和 runtime 之外**。

    ⚠ 必须排除 .venv 和 runtime 里的解释器：以前这里用 sys.executable，而客户端自己就跑在
    `.venv\\Scripts\\pythonw.exe` 上，于是清理脚本也由那个 pythonw.exe 启动 ——
    而 Windows 上**正在运行的镜像文件是锁住的**，结果 .venv 永远删不干净：
    日志里是「✗ 删不掉 .venv（可能还有进程占着）」，最后只剩一个
    `Scripts\\pythonw.exe` 的空壳。更糟的是下次双击启动器会优先选这个壳
    → 界面根本打不开，"双击没反应"。

    离线全量包（内置 `runtime\\`）是同一个问题的翻版：清理脚本会跑在
    `runtime\\pythonw.exe` 上，于是那 154MB 的运行时死活删不掉。所以这里一并排除。
    真的一个外部解释器都没有时（离线包 + 目标机没装 Python），只能退回包内的 ——
    那种情况由 `uninstall.py` 的「退出后再删」兜底，不再是死路。
    """
    def outside_app_env(p):
        if not p or not os.path.exists(p):
            return False
        try:
            a = os.path.normcase(os.path.abspath(p))
            for d in (VENV, os.path.join(HERE, "runtime")):
                if a.startswith(os.path.normcase(os.path.abspath(d)) + os.sep):
                    return False
            return True
        except Exception:
            return False

    line = _read_python_txt()
    if line and outside_app_env(line):
        return line
    cands = [os.path.join(os.path.dirname(sys.executable), "pythonw.exe")]
    for ver in ("313", "312", "311", "310"):
        cands.append(os.path.join(
            os.environ.get("LOCALAPPDATA", ""), "Programs", "Python",
            f"Python{ver}", "pythonw.exe"))
        cands.append(rf"C:\Python{ver}\pythonw.exe")
    for c in cands:
        if outside_app_env(c):
            return c
    # 一个外部解释器都没有：退回包内的（清理脚本会走"退出后再删"那条路）
    for p in (os.path.join(VENV, "Scripts", "pythonw.exe"),
              os.path.join(HERE, "runtime", "pythonw.exe")):
        if os.path.exists(p):
            return p
    return sys.executable


def best_pythonw():
    """该用哪个解释器重启自己 —— 必须跟启动器（vbs）同一套优先级。

    ⚠ 不能用 sys.executable：当 app 跑在系统 Python、
    依赖却装在 .venv 里时，重启只会拉起又一个没依赖的自己 —— 死循环，
    用户看到的就是"重启了还是缺依赖"。
    """
    v = os.path.join(VENV, "Scripts", "pythonw.exe")
    if os.path.exists(v):
        return v
    line = _read_python_txt()
    if line:
        return line
    w = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    return w if os.path.exists(w) else sys.executable


def relaunch_elevated():
    """以管理员身份重新拉起自己 —— **只会弹一次 UAC**。

    Frida 首次挂载 WUDFHost 可能要一次提权。与其让它在后台反复重试、把授权框
    弹个不停，不如给用户一个明确的一次性入口：点一下 → 弹一次 → 点「是」。
    """
    try:
        import ctypes
    except Exception:
        return False, i18n.L("无法提权（ctypes 不可用）",
                             "Cannot elevate (ctypes unavailable)")
    exe = sys.executable
    params = f'"{os.path.join(HERE, "app.py")}" --silent --takeover'
    try:
        rc = ctypes.windll.shell32.ShellExecuteW(None, "runas", exe, params, HERE, 1)
    except Exception as e:
        return False, i18n.L(f"提权启动失败：{e!r}", f"Elevation launch failed: {e!r}")
    if rc <= 32:
        return False, i18n.L(f"提权被拒绝或失败（ShellExecute 返回 {rc}）",
                             f"Elevation was denied or failed "
                             f"(ShellExecute returned {rc})")
    return True, i18n.L("已拉起管理员实例。请在 UAC 里点「是」，约 5 秒后刷新本页面",
                        "Administrator instance launched. Click “Yes” in the UAC "
                        "prompt, then refresh this page in about 5 seconds")


def qwen_flag_state():
    """千问输入法是否已允许「程序注入的按键」。它默认会丢弃注入按键。"""
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as k:
            v, _ = winreg.QueryValueEx(k, "QIANWEN_IME_UTILITY_VOICE_HOOK_ALLOW_INJECTED")
            return str(v) not in ("", "0")
    except Exception:
        return False


def qwen_installed():
    """千问输入法装了吗？只读目录/卸载信息，不启动任何东西、不写注册表。"""
    pf = os.environ.get("ProgramFiles", r"C:\Program Files")
    pf86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
    lad = os.environ.get("LOCALAPPDATA", "")
    for p in (os.path.join(pf, "QianwenIME"), os.path.join(pf86, "QianwenIME"),
              os.path.join(lad, "QianwenIME") if lad else ""):
        if p and os.path.isdir(p):
            return True
    try:
        import winreg
        for root in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            for sub in (r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall",
                        r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"):
                try:
                    with winreg.OpenKey(root, sub) as k:
                        n = winreg.QueryInfoKey(k)[0]
                except OSError:
                    continue
                for i in range(n):
                    try:
                        with winreg.OpenKey(k, winreg.EnumKey(k, i)) as sk:
                            dn, _ = winreg.QueryValueEx(sk, "DisplayName")
                    except OSError:
                        continue
                    s = str(dn).lower().replace(" ", "")
                    if "qianwen" in s or "千问" in s:
                        return True
    except Exception:
        pass
    return False


# 用户在「清理」里删过千问开关 → 留个标记，之后不再自动加回来。
# 为什么要有它：否则用户删了、下次启动又冒出来，看着像个删不掉的 bug。
QWEN_OPTOUT = os.path.join(HERE, "qwen_optout")


def auto_qwen_flag(on_line):
    """**首次启动就替用户把千问「允许注入」打开** —— 这才是默认该有的样子。

    为什么必须自动化：这个开关决定"语音键在千问里到底出不出字"。
    把它做成设置页里的一个按钮，结果就是用户按了语音键没反应、也不知道还有这么个开关。
    写 HKCU\\Environment 不需要管理员、随时可以删，
    没有任何理由让用户自己去找。
    """
    if os.path.exists(QWEN_OPTOUT):
        return False
    if not qwen_installed():
        return False                     # 没装千问就别往注册表留垃圾
    if qwen_flag_state():
        return False                     # 已经是开的，不折腾（也就不重启输入法）
    on_line(i18n.L("千问输入法：检测到已安装，自动打开「允许注入」"
                   "（不开的话千问会丢弃程序发的语音快捷键）",
                   "Qianwen IME: found, turning on “allow injection” automatically "
                   "(without it Qianwen discards the voice hotkey this program sends)"))
    enable_qwen_flag(on_line)
    return True


def qwen_exe(name):
    """找到千问某个 exe 的完整路径（版本子目录会变，挑版本号最大的那个）。"""
    pf = os.environ.get("ProgramFiles", r"C:\Program Files")
    pf86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
    lad = os.environ.get("LOCALAPPDATA", "")
    hits = []
    for root in (os.path.join(pf, "QianwenIME"), os.path.join(pf86, "QianwenIME"),
                 (os.path.join(lad, "QianwenIME") if lad else "")):
        if not root or not os.path.isdir(root):
            continue
        direct = os.path.join(root, name)
        if os.path.exists(direct):
            hits.append(("", direct))
        try:
            subs = os.listdir(root)
        except OSError:
            continue
        for sub in subs:
            p = os.path.join(root, sub, name)
            if os.path.exists(p):
                hits.append((sub, p))
    if not hits:
        return None
    # 版本号倒序：0.9.0.32 > 0.9.0.9（按数字段比，别按字符串比）
    def key(item):
        return [int(x) if x.isdigit() else 0 for x in item[0].replace("-", ".").split(".")]
    hits.sort(key=key, reverse=True)
    return hits[0][1]


def frida_leftovers():
    """Frida 的历史残留：几条 frida-* 服务、几个 frida-helper 进程。

    为什么要专门看这个：Frida 每挂载一个不属于自己的进程（我们的目标 WUDFHost
    是 SYSTEM），都会注册一条临时服务 `frida-<helper pid>-x86*/x86_64` ——
    而注册服务需要管理员，所以**普通权限下每挂一次就弹一次 UAC**。
    客户端重启一次就重新挂一次，于是"重启几次就弹几次"。残留会随重启不断累积
    （攒到几十条很常见）。
    一次性优化（`一键优化`）就是干这个的：清残留 + 让自启以最高权限跑，之后一次都不弹。
    """
    svc = []
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            r"SYSTEM\CurrentControlSet\Services") as k:
            i = 0
            while True:
                try:
                    n = winreg.EnumKey(k, i)
                except OSError:
                    break
                if n.lower().startswith("frida-"):
                    svc.append(n)
                i += 1
    except OSError:
        pass
    help_n = 0
    for exe in ("frida-helper-x86.exe", "frida-helper-x86_64.exe"):
        if _proc_running(exe):
            help_n += 1
    return {"services": len(svc), "helpers": help_n, "names": svc}


def _proc_running(name):
    """进程在不在（只读，tasklist）。名字要带 .exe。"""
    try:
        out = subprocess.run(["tasklist", "/FI", f"IMAGENAME eq {name}", "/NH"],
                             capture_output=True, timeout=15,
                             creationflags=CREATE_NO_WINDOW).stdout or b""
        return name.lower().encode() in out.lower()
    except Exception:
        return False


def _broadcast_env_change():
    """告诉已运行的进程"环境变量变了"（标准做法）。失败无所谓。"""
    try:
        import ctypes
        HWND_BROADCAST, WM_SETTINGCHANGE, SMTO_ABORTIFHUNG = 0xFFFF, 0x1A, 0x0002
        ctypes.windll.user32.SendMessageTimeoutW(
            HWND_BROADCAST, WM_SETTINGCHANGE, 0, "Environment",
            SMTO_ABORTIFHUNG, 2000, None)
    except Exception:
        pass


def enable_qwen_flag(on_line):
    """打开千问的「允许注入」，**并且真的把它重启到生效**。

    三步缺一不可，少一步就等于没做：
      1. 写 `HKCU\\Environment`（静默、不需要管理员）；
      2. **同步更新本进程的 os.environ** —— 子进程继承的是父进程的环境块，
         只写注册表的话，下面拉起来的千问读到的还是旧值，重启等于白重启；
      3. **杀完必须拉回来**。千问的 `QianwenIMEServer.exe` / `QianwenIMEUiClient.exe`
         被杀之后**不会自己回来**（维护服务是 Automatic 但不管保活），
         只杀不拉就是"把用户的输入法弄瘸了"。
         那两个 exe 本身是启动器壳：跑一下就派生真正的进程然后自己退出，所以直接拉它们就行。
    """
    import winreg
    name = "QIANWEN_IME_UTILITY_VOICE_HOOK_ALLOW_INJECTED"
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, "Environment") as k:
        winreg.SetValueEx(k, name, 0, winreg.REG_SZ, "1")
    os.environ[name] = "1"                      # ← 关键：让下面拉起的子进程继承到
    _broadcast_env_change()
    on_line(i18n.L(f"已写入用户环境变量 {name}=1",
                   f"Wrote user environment variable {name}=1"))

    exes = [qwen_exe("QianwenIMEServer.exe"), qwen_exe("QianwenIMEUiClient.exe")]
    killed = False
    for exe in ("QianwenIMEServer.exe", "QianwenIMEUiClient.exe"):
        try:
            rc = subprocess.run(["taskkill", "/IM", exe, "/F"],
                                creationflags=CREATE_NO_WINDOW,
                                capture_output=True, timeout=20).returncode
            if rc == 0:
                killed = True
        except Exception:
            pass
    # 杀掉后要等一下，否则新进程可能被旧实例的残留挡回去
    if killed:
        time.sleep(1.5)

    launched, failed = [], []
    for p in exes:
        if not p:
            continue
        try:
            subprocess.Popen([p], cwd=os.path.dirname(p),
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL,
                             creationflags=0x00000008 | 0x00000200)  # DETACHED | NEW_GROUP
            launched.append(os.path.basename(p))
        except Exception:
            failed.append(os.path.basename(p))      # 多半是"需要提升"——见下面的兜底核实

    # 别信"启动成功"，隔几秒回头核实（QianwenIMEUiClient.exe 带 requireAdministrator
    # 清单，非管理员的我们根本拉不起来，但千问的维护服务会自己把它捞回来）。
    if killed or failed:
        time.sleep(4)
        for p in exes:
            if not p:
                continue
            base = os.path.basename(p)
            if _proc_running(base):
                if base in failed:
                    failed.remove(base)
                if base not in launched:
                    launched.append(base)
    if launched:
        on_line(i18n.L("已重启千问输入法（" + "、".join(launched) + "），新开关已生效",
                       "Restarted the Qianwen IME (" + ", ".join(launched)
                       + "); the new switch is now in effect"))
    if failed:
        on_line(i18n.L("⚠ 这几个千问进程没起来：" + "、".join(failed)
                       + "（通常由千问的维护服务自动拉起；若语音键仍无效，手动打开一次千问即可）",
                       "⚠ These Qianwen processes did not come back: " + ", ".join(failed)
                       + " (its maintenance service usually restarts them; if the voice key still "
                         "does nothing, just open Qianwen once by hand)"))
    if not killed and not launched:
        on_line(i18n.L("千问当时没在跑，下次它启动时会带上新开关",
                       "Qianwen was not running; it will pick up the new switch next time it starts"))


# ============================================================ 自启动
def autostart_value():
    command, args = autostart_command(HERE)
    return f'"{command}" {args}'


def autostart_state():
    """开机自启是否已设置。两种方式任一存在即算：HKCU Run，或最高权限计划任务。

    计划任务那条是为了**彻底不弹 UAC**：普通权限启动时，Frida 给助手提权会弹框；
    以最高权限的计划任务启动，权限现成，一次都不会弹。
    """
    if plan_task_exists():
        return True
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Run") as k:
            v, _ = winreg.QueryValueEx(k, AUTOSTART_NAME)
            return bool(v)
    except Exception:
        return False


def plan_task_exists(name=AUTOSTART_NAME):
    """只看 Tasks 目录里的文件 —— 不需要管理员，比 schtasks 可靠。"""
    p = os.path.join(os.environ.get("WINDIR", r"C:\Windows"),
                     "System32", "Tasks", name)
    return os.path.exists(p)


ELEVATE_PY = os.path.join(HERE, "elevate_setup.py")
ELEVATE_LOG = os.path.join(HERE, "elevate_setup.log")
UNINSTALL_PY = os.path.join(HERE, "uninstall.py")
UNINSTALL_LOG = os.path.join(HERE, "uninstall.log")
UNINSTALL_RESULT = os.path.join(HERE, "_uninstall_result.json")


def relaunch_elevated_script(script, wait_hide=True):
    """用 UAC 提权跑一个脚本 —— **只弹这一次**。"""
    try:
        import ctypes
        rc = ctypes.windll.shell32.ShellExecuteW(
            None, "runas", sys.executable, f'"{script}"', HERE,
            0 if wait_hide else 1)
    except Exception as e:
        return False, i18n.L(f"提权失败：{e!r}", f"Elevation failed: {e!r}")
    if rc <= 32:
        return False, i18n.L(f"提权被拒绝或失败（ShellExecute 返回 {rc}）",
                             f"Elevation was denied or failed "
                             f"(ShellExecute returned {rc})")
    return True, i18n.L("已请求管理员权限", "Administrator rights requested")


def reset_bluetooth_radio():
    """重置蓝牙电台（要管理员）：拆掉可能"卡住"的那条 BLE 连接。

    为什么需要（真机踩过）：BLE 外设只接受**一个**连接。Windows 的 HID 栈有时会把
    那条唯一的连接攥住不放 —— 遥控器从此不再广播，而程序要自己建一条 GATT 连接
    才能收语音，于是"永远连不上"（表现：日志一直刷连接超时，但按键还有用）。
    拔电池/关开蓝牙开关能解开；这个动作就等于"用代码关开一次蓝牙电台"。
    """
    try:
        import ctypes
        rc = ctypes.windll.shell32.ShellExecuteW(
            None, "runas", sys.executable, f'"{ELEVATE_PY}" --reset-bt', HERE, 0)
    except Exception as e:
        return False, i18n.L(f"提权失败：{e!r}", f"Elevation failed: {e!r}")
    if rc <= 32:
        return False, i18n.L(f"提权被拒绝或失败（ShellExecute 返回 {rc}）",
                             f"Elevation was denied or failed (ShellExecute returned {rc})")
    return True, i18n.L("已请求管理员权限：正在重置蓝牙电台，几秒后会自动重连",
                        "Administrator rights requested: resetting the Bluetooth radio; "
                        "it reconnects automatically in a few seconds")


def run_reset_bt(on_line):
    """已经以管理员身份在跑：直接执行提权脚本的 --reset-bt，把输出喂给界面。"""
    import subprocess
    on_line(i18n.L("重置蓝牙电台：禁用 → 等 3 秒 → 启用（期间蓝牙设备会短暂断开）…",
                   "Resetting the Bluetooth radio: disable → wait 3 s → enable "
                   "(Bluetooth devices drop briefly)…"))
    try:
        p = subprocess.run([sys.executable, ELEVATE_PY, "--reset-bt"],
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace", cwd=HERE, timeout=120)
        for ln in (p.stdout or "").splitlines():
            on_line(ln)
        if p.stderr:
            on_line((p.stderr or "").strip()[:300])
        on_line(i18n.L("完成 —— 几秒后会自动重连遥控器",
                       "Done — the remote reconnects automatically in a few seconds"))
    except Exception as e:
        on_line(i18n.L(f"失败：{e!r}", f"Failed: {e!r}"))


def run_elevate_setup(on_line):
    """已经在管理员身份下就直接跑（省掉一次 UAC）。"""
    import elevate_setup
    rc = elevate_setup.main()
    try:
        with open(ELEVATE_LOG, encoding="utf-8", errors="replace") as f:
            for ln in f.read().splitlines():
                on_line(ln)
    except Exception:
        pass
    return rc


def follow_uninstall_log():
    """跟着读卸载日志。卸载脚本最后会结束本进程，所以这里大概率读不到结尾 —— 正常。"""
    deadline = time.time() + 180
    seen = 0
    while time.time() < deadline:
        if os.path.exists(UNINSTALL_LOG):
            try:
                with open(UNINSTALL_LOG, encoding="utf-8", errors="replace") as f:
                    lines = f.read().splitlines()
            except Exception:
                lines = []
            for ln in lines[seen:]:
                BUS.log(ln)
            seen = len(lines)
            if lines and lines[-1].strip().endswith("DONE"):
                # 卸载脚本最后会把本进程杀掉，所以这里要**抢在死之前**把结果推给界面，
                # 否则用户那边只会看到"忽然读不到状态"，以为程序崩了。
                msg = i18n.L("已按你勾选的项清理完毕",
                             "Cleanup of the items you selected is complete")
                failed = []
                kills = True
                try:
                    with open(UNINSTALL_RESULT, encoding="utf-8-sig") as f:
                        d = json.load(f)
                    items = d.get("items") or []
                    failed = d.get("failed") or []
                    kills = bool(d.get("kills_client", True))
                    msg = i18n.L(f"已清理 {d.get('count', len(items))} 项：",
                                 f"Cleaned {d.get('count', len(items))} item(s): ") \
                        + i18n.L("、", ", ").join(items)
                    if failed:
                        # 报成功但东西还在 —— 必须如实说，否则用户下次启动失败会更懵
                        msg += i18n.L("；但有 ", "; but ") \
                            + i18n.L(f"{len(failed)} 项没删掉：",
                                     f"{len(failed)} item(s) were not removed: ") \
                            + i18n.L("、", ", ").join(failed)
                except Exception:
                    pass
                finally:
                    # 读完就删：它是清理脚本留下的"回执"，我们已经把内容推给界面了。
                    # 留着的话，"清理干净"的程序目录里会多一个没人再读的 json。
                    try:
                        os.remove(UNINSTALL_RESULT)
                    except OSError:
                        pass
                BUS.push({"ev": "uninstalled", "msg": msg, "failed": failed,
                          "kills_client": kills})
                if kills:
                    BUS.log(i18n.L("清理完成 ✅ —— 客户端马上退出（页面读不到状态是正常的）",
                                   "Cleanup finished ✅ — the client is about to exit "
                                   "(losing the status feed is normal)"))
                else:
                    BUS.log(i18n.L("清理完成 ✅ —— 客户端继续运行，页面不用关。",
                                   "Cleanup finished ✅ — the client keeps running; "
                                   "leave this page open."))
                if failed:
                    BUS.log(i18n.L("⚠ 没删掉的项：", "⚠ Items not removed: ")
                            + i18n.L("、", ", ").join(failed)
                            + i18n.L(" —— 多半还有进程占着，关掉相关程序后再点一次「清理」。",
                                     " — something is probably still holding them; close "
                                     "the related programs and click “Cleanup” again."))
                time.sleep(1.2)          # 留点时间让 SSE 推出去再被结束
                return
        time.sleep(0.5)


def set_autostart(on, on_line=None):
    """普通自启用当前用户的 Run 项，关闭时也检查一键优化的计划任务。"""
    import winreg
    key = r"Software\Microsoft\Windows\CurrentVersion\Run"
    try:
        if not on and plan_task_exists():
            scheduler = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"),
                                     "System32", "schtasks.exe")
            try:
                subprocess.run([scheduler, "/delete", "/tn", AUTOSTART_NAME, "/f"],
                               creationflags=CREATE_NO_WINDOW, capture_output=True, timeout=10)
            except (OSError, subprocess.TimeoutExpired):
                pass
            if plan_task_exists():
                return False, i18n.L(
                    "未能取消计划任务。请在「设置 → 清理 / 卸载」取消开机自启计划任务。",
                    "Could not disable the scheduled task. Remove the autostart task in Settings → Cleanup.")

        access = winreg.KEY_SET_VALUE | winreg.KEY_QUERY_VALUE
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, key, 0, access) as k:
            if on:
                try:
                    val = autostart_value()
                except FileNotFoundError as exc:
                    return False, i18n.L(f"找不到启动器：{exc}", f"Launcher not found: {exc}")
                winreg.SetValueEx(k, AUTOSTART_NAME, 0, winreg.REG_SZ, val)
                got, _ = winreg.QueryValueEx(k, AUTOSTART_NAME)   # 回读校验
                if got != val:
                    return False, i18n.L("写入后回读不一致，自启可能没生效",
                                         "Read-back after writing does not match; "
                                         "autostart may not be active")
                BUS.log(i18n.L(f"已写入开机自启：{val}", f"Autostart written: {val}"))
                return True, i18n.L("已设置开机自启（当前用户，无需管理员）",
                                    "Autostart enabled (current user, no administrator needed)")
            try:
                winreg.DeleteValue(k, AUTOSTART_NAME)
            except FileNotFoundError:
                pass
            return True, i18n.L("已取消开机自启", "Autostart disabled")
    except PermissionError as e:
        return False, i18n.L(f"没有权限写自启项（被安全策略挡了）：{e}",
                             f"No permission to write the autostart entry "
                             f"(blocked by security policy): {e}")
    except OSError as e:
        return False, i18n.L(f"写自启项失败：{type(e).__name__}: {e}",
                             f"Failed to write the autostart entry: "
                             f"{type(e).__name__}: {e}")
