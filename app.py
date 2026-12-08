# -*- coding: utf-8 -*-
"""遥控器客户端 —— 单一入口（纯标准库，零第三方依赖也能起界面）。

设计上的三条硬规矩（都是为了「不弹黑框」和「好维护」）：

  1. **只有一个客户端进程**。语音和按键在本进程的线程里跑；豆包点按的
     状态查询、停止接口使用有超时的临时辅助进程，和安装依赖一样显式隐藏窗口。
  2. **界面只监听 127.0.0.1**。既安全，又不会触发 Windows 防火墙弹窗
     （监听 0.0.0.0 才会弹，而且弹了还会反复弹）。
  3. **配置以后端 config.json 为准**。前端不许用 localStorage 缓存配置再推回来
     —— 历史上这个 bug 把用户配置冲掉过。

启动方式：
    双击「启动遥控器.vbs」（无黑框）；或 python app.py [--silent] [--port N]
    --silent 只起服务不开浏览器（开机自启用这个）。
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from http.client import HTTPConnection, HTTPException


HERE = os.path.dirname(os.path.abspath(__file__))

# ★ 必须把自己的目录塞进 sys.path —— 离线全量包靠这行才能跑起来。
# 原因：官方 embeddable Python 带一个 `python313._pth`，一旦存在就进入**隔离模式**：
# sys.path 被换成 _pth 里列的几项（runtime\ + python313.zip + Lib\site-packages），
# **脚本所在目录不会自动加进去**（`_pth` 里的 `.` 指的是 runtime 目录本身，不是程序目录）。
# 后果：`import voice` / `import keys` 直接 ModuleNotFoundError → 进程当场退出；
# 而 pythonw 没有控制台，用户那端看到的就是"双击没反应"，毫无线索。
# 放在这里（模块级、所有延迟 import 之前）就一劳永逸，系统 Python / .venv 下也不会有副作用。
if HERE not in sys.path:
    sys.path.insert(0, HERE)

# 中英双语：界面自己管界面上的字，后端管"要显示在界面上的消息"（见 i18n.py）。
# 只依赖标准库，所以可以模块级导入 —— 不必像 voice/keys 那样延迟导入。
import i18n  # noqa: E402  （必须在 sys.path 之后就位）
import app_runtime
from app_config import APP_VERSION as APP_VERSION
from app_config import DEFAULT_PORT, load_config, save_config as save_config
from app_events import BUS, Bus
from app_http import Handler, Server
from app_install import (
    CABLE_AUTOTRIED, CABLE_PACK_FILES as CABLE_PACK_FILES, CREATE_NO_WINDOW,
    cable_state, deps_state, install_cable,
)
from app_runtime import Roles, background
from app_windows import is_elevated
from launcher import remember_session_exit, session_exit_marker


LOCKS = 29741                      # 单实例锁（只在 127.0.0.1）
LOCK_PORT = LOCKS
# 启动器靠它判断"界面真的起来了"（内容：端口 + pid）
READY = os.path.join(HERE, "_ready.txt")
# 「上次是不是正常退出」的记录：正常退出时删掉（见 main 的清理段）
RUNSTATE = os.path.join(HERE, "_run_state.txt")
# 「退出后再删」那条分离进程留下结果的地方（uninstall.py 写，这里读一次就说清楚）
DEFERRED_RESULT = os.path.join(HERE, "_deferred_result.txt")


# ============================================================ 控制台编码
def _utf8_console():
    """中文 Windows 的控制台是 GBK，打印设备名里的 ® 会直接把进程打死。"""
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


# ============================================================ 单实例
def already_running(port):
    """识别已在监听的管理页，避免把其他服务误当成现有实例。"""
    connection = HTTPConnection("127.0.0.1", port, timeout=0.6)
    try:
        connection.request("GET", "/api/ping")
        response = connection.getresponse()
        server = response.getheader("Server", "").partition(" ")[0]
        return response.status == 200 and server == Handler.server_version
    except (OSError, HTTPException):
        return False
    finally:
        connection.close()


def open_management_page(url):
    if sys.platform == "win32" and is_elevated():
        # Let the desktop shell open the URL without inheriting the client's elevation.
        powershell = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32",
                                  "WindowsPowerShell", "v1.0", "powershell.exe")
        command = ("$ErrorActionPreference='Stop'; $location=$null; $root=$null; $hwnd=0; "
                   "$windows=(New-Object -ComObject Shell.Application).Windows(); "
                   "$desktop=$windows.FindWindowSW([ref]$location,[ref]$root,8,[ref]$hwnd,1); "
                   "$desktop.Document.Application.ShellExecute($env:VIBEMOTE_MANAGEMENT_URL)")
        try:
            subprocess.run([powershell, "-NoProfile", "-NonInteractive", "-Command", command],
                           env=dict(os.environ, VIBEMOTE_MANAGEMENT_URL=url),
                           creationflags=CREATE_NO_WINDOW, capture_output=True, check=True, timeout=10)
        except subprocess.CalledProcessError as exc:
            detail = exc.stderr.decode(errors="replace").strip()
            BUS.log(f"VibeMote: could not open {url} via Explorer: {detail or exc}")
        except (OSError, subprocess.TimeoutExpired) as exc:
            BUS.log(f"VibeMote: could not open {url} via Explorer: {exc}")
        return
    try:
        os.startfile(url)
    except (AttributeError, OSError):
        webbrowser.open(url)


def port_owners(port):
    """谁在监听这个端口（解析 netstat，纯标准库）。"""
    try:
        p = subprocess.run(["netstat", "-ano"], capture_output=True,
                           creationflags=CREATE_NO_WINDOW, timeout=20)
        out = p.stdout.decode("utf-8", "replace")
    except Exception:
        return []
    pids = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 5 and parts[1].endswith(f":{port}") \
                and parts[3].upper() == "LISTENING":
            try:
                pids.append(int(parts[4]))
            except ValueError:
                pass
    return sorted(set(pids))


def python_processes():
    """[(pid, 命令行)] —— 进程名以 python 开头的那些。一次 WMI 查询，约 0.3~1 秒。

    只在"启动/接管"这条路径上用，不值得更快。
    """
    ps = ("Get-CimInstance Win32_Process -Filter \"Name like 'python%'\" | "
          "Select-Object ProcessId,CommandLine | ConvertTo-Json -Compress")
    try:
        p = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                           capture_output=True, timeout=25, creationflags=CREATE_NO_WINDOW)
    except Exception:
        return []
    raw = p.stdout or b""
    text = None
    for enc in ("utf-8", "gbk", "mbcs"):
        try:
            text = raw.decode(enc)
            break
        except (UnicodeDecodeError, LookupError):
            continue
    if text is None:
        text = raw.decode("utf-8", "replace")
    try:
        data = json.loads(text.strip() or "[]")
    except Exception:
        return []
    if isinstance(data, dict):
        data = [data]
    out = []
    for it in data:
        try:
            out.append((int(it.get("ProcessId")), str(it.get("CommandLine") or "")))
        except (TypeError, ValueError, AttributeError):
            continue
    return out


def our_instances(procs=None):
    """**这一份程序**（同一个目录里的 app.py）正在跑的进程 PID，排除自己。

    为什么要有它：原来的接管只杀"占着界面端口"的那个进程 —— 可一个刚起来、还没绑上
    端口的实例不在这个名单里，于是**两个实例同时活着**：抢蓝牙（日志刷"缺少 ATVV 特征"）、
    界面显示的还可能是旧配置。真机上就是这么被坑的。
    这里按**命令行**认人：只认命令行里带本目录 app.py 的进程；别的 python 程序 ——
    包括**别的目录里的另一份 vibe-mote** —— 一概不碰。
    """
    if procs is None:
        procs = python_processes()
    mine = os.path.normcase(os.path.join(HERE, "app.py"))
    me = os.getpid()
    out = []
    for pid, cmd in procs:
        if pid == me:
            continue
        if mine in os.path.normcase(cmd):
            out.append(pid)
    return sorted(set(out))


def take_lock():
    s = socket.socket()
    try:
        s.bind(("127.0.0.1", LOCK_PORT))
        s.listen(1)
        return s
    except OSError:
        s.close()
        return None


def _selftest():
    """`--selftest`：只验证"本目录的模块能不能 import"，不启动任何角色。

    为什么需要它：离线全量包用的是官方 embeddable Python，它的 `._pth` 会让
    sys.path 进入隔离模式、**不含脚本目录** —— 于是 `import voice` 直接炸，
    而 pythonw 没控制台，用户看到的就是"双击没反应"。
    光验证"界面能起来"（`--no-start`）是**抓不到**这个的：角色不启动就不会 import
    voice/keys。所以构建离线包时必须跑一次这个自检。
    """
    ok = True
    print(f"python: {sys.version.split()[0]}  ({sys.executable})")
    print(f"程序目录: {HERE}")
    print(f"sys.path: {sys.path}")
    for mod in ("voice", "keys", "doubao", "doubao_keyboard", "doubao_toggle", "voice_capture",
                "profiles", "uninstall", "elevate_setup", "i18n", "launcher", "tray"):
        try:
            __import__(mod)
            print(f"  ✓ import {mod}")
        except Exception as e:
            ok = False
            print(f"  ✗ import {mod} 失败：{type(e).__name__}: {e}")
    print("自检结果：" + ("全部通过 ✓" if ok else "有失败 ✗"))
    return 0 if ok else 1


def main():
    _utf8_console()
    ap = argparse.ArgumentParser(description="遥控器客户端")
    ap.add_argument("--silent", action="store_true", help="只起服务，不开浏览器")
    ap.add_argument("--port", type=int, default=None)
    ap.add_argument("--no-start", action="store_true", help="只开界面，不自动启动角色")
    ap.add_argument("--selftest", action="store_true",
                    help="只检查本目录模块能否 import（构建离线包时用），不启动任何东西")
    ap.add_argument("--takeover", action="store_true",
                    help="接管正在运行的实例（管理员重启时用）")
    # --boot：这一份是**开机自启**拉起来的（不是用户双击启动器）。
    # 它专门用来关掉"自动弹 UAC 装虚拟声卡"那条路 —— 开机时用户不在电脑前，
    # 弹了也没人点，还会变成每次开机都弹一次（用户完全不知道是谁要权限）。
    ap.add_argument("--boot", action="store_true",
                    help="由开机自启拉起（不主动弹任何提权框）")
    args = ap.parse_args()

    if args.selftest:
        return _selftest()

    cfg = load_config()
    # 语言要在启动任何会说话的东西之前定好（角色备注、启动日志都按它出）
    i18n.load_from_config()
    port = args.port or int(cfg.get("ui_port") or DEFAULT_PORT)
    url = f"http://127.0.0.1:{port}/"
    show_browser = not (args.silent or args.boot)

    if already_running(port) and not args.takeover:
        if show_browser:
            open_management_page(url)
        return 0

    if args.takeover:
        # 接管：把**本目录的所有**旧实例结束掉再启动。只在这个显式参数下做，平时不会。
        # 客户端以最高权限运行时，普通权限杀不掉它 —— 所以这一步必须由
        # 「自己拉起的、同样提权的新实例」来做（见 restart-app 动作）。
        #
        # ★ 两处改过（真机踩坑）：
        #   ① 不能只杀"占着端口"的那个：刚起来还没绑端口的实例不在这名单里，
        #      于是两个实例同时活着抢蓝牙 → 日志刷「缺少 ATVV 特征」、界面还可能显示旧配置。
        #      现在按命令行把本目录的实例全找出来一起结束。
        #   ② 端口被**别的程序**占着时不能杀 —— 那不是我们的客户端。说清楚再退出。
        procs = python_processes()
        owners = set(port_owners(port))
        ours = set(our_instances(procs))
        foreign = owners - ours
        if foreign:
            detail = "、".join(f"PID {p}" for p in sorted(foreign))
            BUS.log(i18n.L(
                f"界面端口 {port} 被**另一个程序**占着（{detail}），它不是本目录的客户端 —— "
                f"我不会去杀它。先关掉它（或改 config.json 里的 ui_port）再启动。",
                f"UI port {port} is held by **another program** ({detail}) that is not this "
                f"folder's client — I will not kill it. Close it first (or change ui_port in "
                f"config.json), then start again."))
            return 3
        old = sorted(ours | owners)
        if old:
            BUS.log(i18n.L(f"接管模式：结束 {len(old)} 个旧实例 {old}",
                           f"Takeover: stopping {len(old)} old instance(s) {old}"))
            for pid in old:
                try:
                    # 不加 /T：旧实例的子进程里可能有正在跑的卸载脚本，
                    # 连坐杀掉它会让"卸载到一半就没了"。
                    subprocess.run(["taskkill", "/PID", str(pid), "/F"],
                                   creationflags=CREATE_NO_WINDOW, timeout=30)
                except Exception:
                    pass
            for _ in range(80):                 # 最多等 20 秒
                time.sleep(0.25)
                if not already_running(port) and not our_instances():
                    break
            left = our_instances()
            if left:
                BUS.log(i18n.L(
                    f"还有 {len(left)} 个旧实例没能结束（{left}）—— 先继续启动，"
                    f"但它们可能抢蓝牙；必要时手动结束它们。",
                    f"{len(left)} old instance(s) survived ({left}) — starting anyway, but they "
                    f"may fight over Bluetooth; kill them by hand if needed."))

    lock = take_lock()
    if lock is None and args.takeover:
        for _ in range(80):                 # 最多再等 20 秒
            time.sleep(0.25)
            lock = take_lock()
            if lock:
                BUS.log(i18n.L("已接管。", "Taken over."))
                break
    if lock is None:
        # 锁被占：多半已经有实例。端口在听就只开浏览器，否则等它起来。
        for _ in range(20):
            if already_running(port):
                if show_browser:
                    open_management_page(url)
                return 0
            time.sleep(0.25)
        BUS.log(i18n.L("已有另一个实例在跑，但界面端口没起来。先关掉旧实例再试。",
                       "Another instance is already running, but its UI port is not up. "
                       "Close the old instance and try again."))
        return 1

    exit_marker = None
    if sys.platform == "win32":
        try:
            exit_marker, logon_stamp = session_exit_marker()
            if args.boot:
                try:
                    with exit_marker.open("rb") as marker:
                        exited_this_logon = marker.read(len(logon_stamp) + 1) == logon_stamp
                except FileNotFoundError:
                    exited_this_logon = False
                if exited_this_logon:
                    lock.close()
                    return 0
            else:
                exit_marker.unlink(missing_ok=True)
        except OSError as exc:
            BUS.log(f"VibeMote: could not check this logon's tray exit: {exc}")

    BUS.log("=" * 58)
    BUS.log(i18n.L("  遥控器客户端 启动", "  VibeMote client starting"))
    BUS.log("=" * 58)

    # 上一次「退出后再删」的结果。那条路是**分离进程**干的，当时没法回报成功没有 ——
    # 它会留下一个结果文件，这里读出来如实说（否则"报成功其实没删掉"会重演：
    # .venv 剩个壳 → 下次启动器优先选它 → 用户看到的是"双击没反应"）。
    try:
        if os.path.exists(DEFERRED_RESULT):
            _txt = open(DEFERRED_RESULT, encoding="utf-8", errors="replace").read().strip()
            os.remove(DEFERRED_RESULT)
            _what = _txt[3:].strip() if len(_txt) > 3 else "?"
            if _txt.upper().startswith("FAIL"):
                BUS.log(i18n.L(
                    f"⚠ 上次清理没能删掉「{_what}」（后台命令重试 90 次后放弃了）——"
                    f"手动删掉它即可",
                    f"⚠ The previous cleanup could not delete “{_what}” (the background "
                    f"command gave up after 90 retries) — just delete it by hand"))
            elif _txt:
                BUS.log(i18n.L(f"上次清理已完成：「{_what}」已删除",
                               f"The previous cleanup finished: “{_what}” was deleted"))
    except OSError:
        pass
    d = deps_state()
    if not d["ok"]:
        BUS.log(i18n.L("缺依赖：", "Missing dependencies: ")
                + i18n.L("、", ", ").join(d["missing"])
                + i18n.L("（界面里点「安装基础依赖」即可，不影响先打开界面）",
                         " (click “Install base dependencies” in the UI — the UI opens "
                         "without them)"))

    roles = app_runtime.ROLES = Roles(cfg)
    # ⚠ 「千问允许注入开关」不在这里弄了 —— 它跟着**启动角色**走（Roles._ensure_qwen_flag），
    #   因为在这里无条件调用会让 `--no-start`（打包自检）也去改用户 HKCU 的全局环境变量
    #   并重启一次千问输入法。顺序要求（必须在角色之前）由 Roles.start() 自己保证。
    if not args.no_start and d["ok"]:
        roles.start()
    elif not args.no_start:
        BUS.log(i18n.L("依赖不全，先不启动语音/按键。装完依赖点「启动」。",
                       "Dependencies are incomplete, so voice/key mapping will not start "
                       "yet. Install them, then click “Start”."))

    # 首次启动：语音的物理前提（虚拟声卡）没装 → **自动帮你把官方安装器拉起来**。
    # 能自动的只有这一步：VB-CABLE 的安装器没有任何命令行开关，它是个必须人点
    # 「Install Driver」的向导，官方还要求装完重启。所以省掉的是"自己去找那个按钮"，
    # 不是那一次确认。
    #
    # ⚠ 四个前提，缺一不可：
    #   · `not args.no_start`：构建/自检时不要弹 UAC。
    #   · ★ `not args.boot`：**开机自启拉起的那一份绝对不能弹**。自启命令带 --silent --boot，
    #     要是这里不看 --boot，
    #     开机 6 秒后就会凭空冒出一个 UAC，用户根本不在电脑前，而且会变成**每次开机都弹**。
    #   · `d["ok"]`：依赖没装（轻包首启）时 sounddevice 都导不进来，根本判断不了声卡在不在 ——
    #     那种情况走界面上的「全部安装」（它含虚拟声卡这一步）。
    #   · ★ `not cable_ok`（= **设备用不了、注册表里也没有**）：注意**不是**只看
    #     `cable_state()["installed"]`。只看设备的话，有两种情况会误判成"没装"从而弹 UAC：
    #       a) 依赖装在 .venv、本进程是系统 Python → 枚举不到设备，但驱动明明装着；
    #       b) **刚卸完还没重启**：设备没了，但服务键/DriverStore 还在 ——
    #          这时该说的是"先重启一次"，而不是再弹一次 UAC 叫人重装。
    #   · 标记文件：只自动试一次，用户拒了 UAC 就不再烦他。
    #     ★ 而且**写不进标记就不许自动弹**：写不进（Program Files / 只读盘 / ACL 过的 U 盘）
    #       意味着下次启动条件依然成立 → 退化成"每次开机都弹 UAC"。宁可这次也不弹。
    cable_now = cable_state()
    cable_ok = bool(cable_now["installed"] or cable_now["registered"])
    auto_ok = (not args.no_start and not args.boot and d["ok"]
               and not cable_ok
               and not os.path.exists(CABLE_AUTOTRIED))
    if auto_ok:
        try:
            with open(CABLE_AUTOTRIED, "w", encoding="utf-8") as f:
                f.write("本程序在首次启动时自动尝试安装过一次虚拟声卡（VB-CABLE）。\n"
                        "删掉本文件后，下次启动会再自动试一次。\n")
        except OSError as e:
            auto_ok = False
            BUS.log(i18n.L(
                f"（写不下「已自动试过」的标记：{e}）—— 这次不自动弹提权框，"
                f"想装虚拟声卡请在界面上点一下",
                f"(Could not write the “already auto-tried” marker: {e}) — not prompting "
                f"for elevation this time; click the button in the UI to install the cable"))

    if auto_ok:
        def _auto_cable():
            # 先等界面起来：不然用户只看到一个凭空冒出来的 UAC，不知道是谁要的权限。
            time.sleep(6.0)
            BUS.log(i18n.L(
                "首次启动：虚拟声卡（语音的物理前提）还没装，自动帮你把官方安装器拉起来…",
                "First run: the virtual audio cable (the prerequisite for voice) is not "
                "installed — starting its official installer for you…"))
            background(i18n.L("安装虚拟声卡（VB-CABLE）",
                              "Install the virtual audio cable (VB-CABLE)"), install_cable)

        threading.Thread(target=_auto_cable, daemon=True, name="auto-cable").start()

    httpd = Server(("127.0.0.1", port), Handler)
    BUS.log(i18n.L(f"界面地址：{url}（只监听本机，外网进不来）",
                   f"UI address: {url} (listening on this machine only; not reachable "
                   f"from the network)"))

    # 「上次是不是正常退出」诊断：这个文件正常退出时会被删掉，所以**启动时还看到它**
    # = 上一次是崩溃 / 被强杀 / 系统休眠关机没走正常关闭流程。真机上出现过"客户端
    # 不知什么时候就没了、日志里什么都没有"的情况，只能靠这个把话说清楚。
    try:
        if os.path.exists(RUNSTATE):
            try:
                old = open(RUNSTATE, encoding="utf-8").read().strip()
            except OSError:
                old = ""
            try:
                start_epoch = float([l for l in old.splitlines()
                                     if l.startswith("start_epoch=")][0].split("=", 1)[1])
            except Exception:
                start_epoch = 0.0
            # ★ 先排除"这次是被重启/关机结束的"—— 那属于**正常**，不该吓人。
            #   判据：本次开机时长 < 我们那次运行的时长 → 说明开机发生在我们启动之后。
            try:
                up = ctypes.windll.kernel32.GetTickCount64() / 1000.0
            except Exception:
                up = -1.0
            rebooted = start_epoch and up >= 0 and up < (time.time() - start_epoch)
            if rebooted:
                BUS.log(i18n.L("上次运行是被系统重启/关机结束的（正常）",
                               "The previous run ended with a system restart/shutdown (normal)"))
            else:
                BUS.log(i18n.L(
                    f"上次运行没有正常退出（记录：{old.replace(chr(10), ' / ')}）—— 可能是崩溃、"
                    f"被强杀，或系统休眠没走正常关闭流程。",
                    f"The previous run did not exit cleanly (record: "
                    f"{old.replace(chr(10), ' / ')}) — it may have crashed, been force-killed, or the "
                    f"system slept without a clean shutdown."))
        with open(RUNSTATE, "w", encoding="utf-8") as f:
            f.write(f"pid={os.getpid()}\nstart={time.strftime('%Y-%m-%d %H:%M:%S')}\n"
                    f"start_epoch={time.time():.0f}\n")
    except OSError:
        pass

    if sys.platform == "win32":
        def exit_from_tray():
            try:
                if exit_marker is not None:
                    remember_session_exit(exit_marker, logon_stamp)
            except OSError as exc:
                BUS.log(f"VibeMote: could not remember tray exit for this logon: {exc}")
            finally:
                httpd.shutdown()

        try:
            from tray import TrayIcon
            app_runtime.TRAY = TrayIcon(os.path.join(HERE, "vibemote.ico"),
                            lambda: open_management_page(url), BUS.log, is_elevated(),
                            on_exit=exit_from_tray)
        except (ImportError, OSError, AttributeError) as exc:
            BUS.log(f"VibeMote: tray initialization failed: {exc}")

    # 启动器用标记里的实际端口与 PID 判断新实例是否就绪。
    try:
        with open(READY, "w", encoding="utf-8") as f:
            f.write(f"{port}\n{os.getpid()}\n")
    except OSError as e:
        BUS.log(i18n.L(f"（写就绪标记失败，不影响使用：{e}）",
                       f"(Failed to write the ready marker; not fatal: {e})"))

    if show_browser:
        open_management_page(url)

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        BUS.log(i18n.L("收到 Ctrl+C", "Received Ctrl+C"))
    finally:
        if app_runtime.TRAY:
            app_runtime.TRAY.close()
            app_runtime.TRAY = None
        httpd.server_close()
        if roles:
            roles.stop(quiet=True)
        try:
            os.remove(READY)          # 别留着一个"我活着"的假标记
        except OSError:
            pass
        try:
            os.remove(RUNSTATE)       # 正常退出 → 下次启动就不会再报"上次没正常退出"
        except OSError:
            pass
        try:
            lock.close()
        except Exception:
            pass
    return 0


def _install_crash_hooks():
    """把未捕获异常写进 client.log。

    为什么必须有：程序跑在 pythonw 下（没有控制台），任何异常都只会
    "进程忽然没了"，用户看到的就是"双击没反应"。有了这两个钩子，
    至少日志里有一份完整 traceback 可以对着看。
    """
    def hook(exc_type, exc, tb):
        BUS.trace("主线程", exc if exc else exc_type)
    sys.excepthook = hook
    try:
        def thook(args):
            BUS.trace(f"线程 {getattr(args.thread, 'name', '?')}", args.exc_value)
        threading.excepthook = thook
    except Exception:
        pass


if __name__ == "__main__":
    try:
        _install_crash_hooks()
        sys.exit(main())
    except SystemExit:
        raise
    except BaseException as e:           # noqa: BLE001
        # 连 main() 都没跑起来（比如依赖/环境问题）—— 必须留下痕迹
        try:
            BUS.trace("启动", e)
            BUS.log(i18n.L(f"启动失败，日志在上面。日志文件：{Bus.LOG}",
                           f"Startup failed; the log is above. Log file: {Bus.LOG}"))
        except Exception:
            pass
        raise
