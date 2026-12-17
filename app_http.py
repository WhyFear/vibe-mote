"""本地控制台的 HTTP 路由、请求校验和 SSE。"""

import json
import os
import queue
import select
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import app_install
import app_runtime
import app_windows
import i18n
from app_config import HERE, _merge_defaults, load_config, save_config
from app_diagnostics import do_check, do_scan
from app_events import BUS


WEB = os.path.join(HERE, "web")
WEB_CONTENT_TYPES = {
    "/index.html": "text/html; charset=utf-8",
    "/styles.css": "text/css; charset=utf-8",
    "/app.js": "text/javascript; charset=utf-8",
    "/cleanup.js": "text/javascript; charset=utf-8",
    "/i18n.js": "text/javascript; charset=utf-8",
    "/mapping.js": "text/javascript; charset=utf-8",
    "/ui.js": "text/javascript; charset=utf-8",
}


class Handler(BaseHTTPRequestHandler):
    server_version = "VibeMote"
    protocol_version = "HTTP/1.1"

    # ★★ 本地 HTTP 服务必须自己防「借刀」。界面跑在 127.0.0.1 上、没有登录态，
    #    所以**任何网页**都能朝它发请求。两种攻击都是真的，各挡一层：
    #
    #  1) DNS rebinding：攻击者的域名解析到 127.0.0.1，浏览器就以为"同源"，
    #     于是能读响应、也能免预检地发 POST。→ 用 **Host 头白名单**挡：
    #     rebinding 时 Host 是攻击者的域名，不是 127.0.0.1/localhost。
    #
    #  2) 跨站简单请求（CSRF）：`fetch(url, {method:'POST', mode:'no-cors',
    #     headers:{'Content-Type':'text/plain'}, body:'{"action":"uninstall",…}'})`
    #     —— text/plain 属于 CORS 安全列表里的值，**不触发预检**，浏览器会直接把请求发出去；
    #     而我们的 _body() 本来不看 Content-Type，直接 json.loads ——
    #     于是攻击者读不到响应，但**动作已经真的做了**（装驱动弹 UAC、删配置、提权重启）。
    #     → 用 **要求 Content-Type: application/json** 挡：这会强制预检，
    #       而我们**不返回任何 CORS 头**，预检必然失败，请求根本发不出去。
    #       再叠一层 Origin 白名单，双保险。
    #
    # 代价：非浏览器客户端（启动器、命令行、curl）不发 Origin，所以"没有 Origin 就放行"，
    # 但**必须**带对 Content-Type 才能 POST。
    ALLOWED_HOSTS = ("127.0.0.1", "localhost", "[::1]", "::1")
    MAX_BODY = 1 << 20            # 1 MiB：配置/动作的 body 连 1KB 都用不到

    def log_message(self, *a):        # 别把访问日志打到 stderr
        pass

    # ---- 请求来源闸门 ----
    def _host_ok(self):
        h = (self.headers.get("Host") or "").strip().lower()
        if not h:
            return False
        if h.startswith("["):                 # IPv6 形如 [::1]:8787
            host = h.split("]", 1)[0] + "]"
        elif ":" in h:
            host = h.split(":", 1)[0]
        else:
            host = h
        return host in self.ALLOWED_HOSTS

    def _origin_ok(self):
        o = (self.headers.get("Origin") or "").strip().lower()
        if not o:
            return True                       # 非浏览器客户端不发 Origin
        if o == "null":
            return False                      # file:// 页面 / 沙箱 iframe
        try:
            u = urlparse(o)
        except Exception:
            return False
        return ((u.scheme or "") in ("http", "https")
                and (u.hostname or "") in ("127.0.0.1", "localhost", "::1"))

    def _fetch_site_ok(self):
        """Sec-Fetch-Site 兜底：`<img src="http://127.0.0.1:8787/api/events">` 这类
        **不发 Origin** 的跨站请求，只能靠这个头挡（现代浏览器都会带）。

        为什么单拎出来：`/api/events` 是长连接，服务端为每条连接挂一个线程 +
        一个队列等着。跨站页面用 `<img>`/EventSource 挂着不放，就能把线程耗光 ——
        而 `<img>` 的请求**没有 Origin**，上面那道闸门看不到它。
        没有这个头（老浏览器、curl、启动器）就放行 —— 它们不是"网页借刀"的载体。
        """
        s = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if not s:
            return True
        return s in ("same-origin", "none")

    def _guard(self, need_json=False):
        """通过返回 True；不通过时已经回过 4xx 了。"""
        if not self._host_ok():
            self._json({"ok": False, "msg": i18n.L(
                "拒绝：请求的 Host 不是本机地址（DNS 重绑定防护）",
                "Refused: the request Host is not this machine "
                "(DNS-rebinding protection)")}, 403)
            return False
        if not self._origin_ok():
            self._json({"ok": False, "msg": i18n.L(
                "拒绝：请求来自站外页面（跨站请求防护）",
                "Refused: the request came from another site's page "
                "(cross-site request protection)")}, 403)
            return False
        if not self._fetch_site_ok():
            self._json({"ok": False, "msg": i18n.L(
                "拒绝：请求是站外页面发起的（跨站防护）",
                "Refused: the request was initiated by another site's page "
                "(cross-site protection)")}, 403)
            return False
        if need_json:
            ct = (self.headers.get("Content-Type") or "").lower()
            if "application/json" not in ct:
                self._json({"ok": False, "msg": i18n.L(
                    "拒绝：POST 必须带 Content-Type: application/json"
                    "（跨站简单请求防护 —— 否则任何网页都能借这个服务做事）",
                    "Refused: POST must send Content-Type: application/json "
                    "(cross-site simple-request protection — otherwise any web page "
                    "could drive this service)")}, 415)
                return False
        return True

    # ---- 工具 ----
    def _send(self, code, body: bytes, ctype="application/json; charset=utf-8"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        # 三层纯纵深防御（界面现在没有注入点，这几条是给"万一以后有"兜底的）：
        #  · nosniff：别让浏览器把 JSON/纯文本猜成 HTML 去执行；
        #  · X-Frame-Options: DENY：别让别的网页把本机控制台嵌进 iframe 里
        #    做点击劫持（诱导用户点「开始清理」）。Host/Origin 闸门已经会挡掉
        #    跨站 iframe 的文档请求，这条是第二道。
        #  · Referrer-Policy：别把本机地址泄漏给外站。
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    def _body(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            return {}
        # ★ 上限：Content-Length 是客户端说了算的。不设限的话，一句
        #   `Content-Length: 2000000000` 就能让本进程按这个大小往内存里读 ——
        #   本地服务被人（或一个卡死的页面）拖爆内存不值得。
        if n < 0 or n > self.MAX_BODY:
            return None
        try:
            return json.loads(self.rfile.read(n).decode("utf-8")) if n else {}
        except Exception:
            return {}

    def _file(self, path, ctype):
        try:
            with open(path, "rb") as f:
                self._send(200, f.read(), ctype)
        except FileNotFoundError:
            self._send(404, b"not found", "text/plain; charset=utf-8")

    # ---- GET ----
    def do_GET(self):
        # ★ 原来这里**没有任何异常处理**：`/api/log?n=abc` 的 int() 会抛出去，
        #   连接被直接掐断（用户在页面上看到"连接被关闭"，而 socket 层只是打了条 traceback）。
        #   跟 do_POST 一样兜住，并且把 n 夹在合理范围里。
        try:
            self._do_GET()
        except Exception as e:
            try:
                self._json({"ok": False, "msg": f"{type(e).__name__}: {e}"}, 500)
            except Exception:
                pass

    def _do_GET(self):
        if not self._guard():
            return
        u = urlparse(self.path)
        path, qs = u.path, parse_qs(u.query)
        asset = "/index.html" if path == "/" else path
        ctype = WEB_CONTENT_TYPES.get(asset)
        if ctype:
            return self._file(os.path.join(WEB, asset[1:]), ctype)
        cfg = load_config()
        if path == "/api/ping":
            return self._json({"ok": True})
        if path == "/api/state":
            return self._json(app_runtime.state_snapshot(cfg, app_runtime.ROLES))
        if path == "/api/config":
            return self._json({"remote_addr": cfg["remote_addr"],
                               "profile": cfg["profile"],
                               "voice": cfg["voice"], "audio": cfg["audio"],
                               "keys": cfg["keys"]})
        if path == "/api/profiles":
            import profiles
            return self._json(profiles.catalog())
        if path == "/api/doubao-shortcut":
            try:
                from doubao_toggle import read_toggle_shortcut
                return self._json({"ok": True, "voice": read_toggle_shortcut()})
            except Exception as exc:
                return self._json({"ok": False, "msg": str(exc)})
        if path == "/api/uninstall-items":
            import uninstall as un_mod
            # 带上"现在在不在 / 多大"：界面上会显示「（154 MB）」「（不存在）」，
            # 用户才知道哪些勾了真有用 —— 离线包上最容易误会（.venv 永远不存在，
            # 真正占地方的是 runtime\）。
            try:
                pres = un_mod.presence()
            except Exception:
                pres = {}
            return self._json({"items": [
                {"id": i[0], "label": i18n.pick(i[1]), "desc": i18n.pick(i[2]),
                 "admin": i[3], "recommend": i[4],
                 "present": pres.get(i[0], {})} for i in un_mod.ITEMS]})
        if path == "/api/log":
            try:
                n = int((qs.get("n") or ["200"])[0])
            except (TypeError, ValueError):
                n = 200
            n = max(1, min(n, 2000))          # 夹住：别让 ?n=-1 / ?n=999999 玩出花样
            return self._json({"ok": True, "lines": BUS.tail(n)})
        if path == "/api/job":
            jid = (qs.get("id") or [""])[0]
            with app_runtime.JOBS_LOCK:
                j = app_runtime.JOBS.get(jid)
                if not j:
                    return self._json({"ok": False,
                                       "msg": i18n.L("没有这个任务", "No such job")})
                return self._json({"ok": True, "lines": list(j["lines"]),
                                   "done": j["done"]})
        if path == "/api/events":
            return self._sse()
        return self._send(404, b"not found", "text/plain; charset=utf-8")

    def _sse(self):
        # ★ 订阅者上限。SSE 是长连接，服务端每条连接挂一个线程 + 一个队列等着；
        #   没有上限时，一个反复刷新的页面（或几个被塞进页面里的 <img>/iframe）
        #   就能把线程耗光。正常的界面只开 1~2 条（多标签页也就几条）。
        n = BUS.subscriber_count()
        if n >= BUS.MAX_SUBS:
            return self._send(503, b"too many event streams", "text/plain; charset=utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "keep-alive")
        self.end_headers()
        q = BUS.subscribe()
        try:
            self.wfile.write(b": connected\n\n")
            self.wfile.flush()
            last_ping = time.time()
            while True:
                # ★ 边推边盯着对端活没活。原来直接 `q.get(timeout=15)`：页面早关了也要等
                #   满 15 秒、等下一次心跳写失败，才走到 finally 释放订阅名额 ——
                #   而名额是有限的（MAX_SUBS=8）。被别人反复占满的这段时间里，
                #   用户自己的界面会连不上实时流（表现为"页面不动了"）。
                #   所以每 0.5 秒 select 一下：对端关闭/发来数据都能立刻看出来。
                try:
                    # 已有事件时只检查断开，避免每条语音日志都额外排队半秒。
                    ready, _, _ = select.select([self.connection], [], [], 0.5 if q.empty() else 0)
                except Exception:
                    break
                if ready:
                    try:
                        if self.connection.recv(1, socket.MSG_PEEK) == b"":
                            break                      # 对端已关闭 → 立刻释放名额
                        self.connection.recv(4096)     # 客户端多发了东西：读掉丢弃
                    except Exception:
                        break
                try:
                    msg = q.get_nowait()
                except queue.Empty:
                    if time.time() - last_ping >= 15:
                        self.wfile.write(b": ping\n\n")
                        self.wfile.flush()
                        last_ping = time.time()
                    continue
                data = json.dumps(msg, ensure_ascii=False)
                self.wfile.write(f"data: {data}\n\n".encode("utf-8"))
                self.wfile.flush()
        except Exception:
            pass
        finally:
            BUS.unsubscribe(q)

    # ---- POST ----
    def do_POST(self):
        try:
            self._do_POST()
        except Exception as e:
            # 任何路由异常都必须变成一条 JSON 回复：直接断连接会让用户看到
            # 「连接被关闭」而完全不知道发生了什么。
            try:
                self._json({"ok": False, "msg": f"{type(e).__name__}: {e}"})
            except Exception:
                pass

    def _do_POST(self):
        path = urlparse(self.path).path
        # ★ 两道闸门放在最前面：Host/Origin 白名单 + 必须 application/json。
        #   没有这两条，任何网页都能 drive-by 让本机做危险动作（装驱动弹 UAC、删配置、
        #   提权重启）—— 因为 mode:'no-cors' 的 text/plain POST 不触发预检。
        if not self._guard(need_json=True):
            return
        body = self._body()
        if body is None:
            return self._json({"ok": False, "msg": i18n.L(
                "请求体过大（上限 1MB）", "Request body too large (limit 1MB)")}, 413)
        cfg = load_config()
        if path == "/api/config":
            if not isinstance(body, dict):
                return self._json({"ok": False,
                                   "msg": i18n.L("配置格式不对", "Bad config format")})
            merged = load_config()
            if "keys" in body:
                merged["keys"] = body["keys"] if isinstance(body["keys"], dict) else {}
            if "voice" in body and isinstance(body["voice"], dict):
                merged["voice"] = body["voice"]
            if "audio" in body and isinstance(body["audio"], dict):
                merged["audio"] = body["audio"]
            if "remote_addr" in body:
                merged["remote_addr"] = body["remote_addr"]
            clean = save_config(merged)
            if app_runtime.ROLES:
                app_runtime.ROLES.apply_config(_merge_defaults(clean))
            return self._json({"ok": True, "msg": i18n.L(
                f"已保存 {len(clean['keys'])} 条映射",
                f"Saved {len(clean['keys'])} key mappings")})
        if path == "/api/action":
            return self._action(body)
        return self._send(404, b"not found", "text/plain; charset=utf-8")

    def _action(self, body):
        act = (body or {}).get("action")
        cfg = load_config()
        if act == "apply-profile":
            import profiles
            app_id = str((body or {}).get("app") or "").strip()
            ime_id = str((body or {}).get("ime") or "").strip()
            keys, voice = profiles.build(app_id, ime_id)
            merged = load_config()
            merged["keys"] = keys
            if voice:
                merged["voice"] = voice
            merged["profile"] = {"app": app_id, "ime": ime_id}
            clean = save_config(merged)
            if app_runtime.ROLES:
                app_runtime.ROLES.apply_config(_merge_defaults(clean))
            na = i18n.pick(profiles.APPS.get(app_id, {}).get("name", app_id))
            ni = i18n.pick(profiles.IMES.get(ime_id, {}).get("name", ime_id))
            BUS.log(i18n.L(f"已应用预设：{na} + {ni}", f"Preset applied: {na} + {ni}"))
            return self._json({
                "ok": True,
                "msg": i18n.L(
                    f"已应用「{na} + {ni}」：{len(clean['keys'])} 个按键映射",
                    f"Applied “{na} + {ni}”: {len(clean['keys'])} key mappings")
                       + (i18n.L("，语音键已同步", ", voice key synced") if voice
                          else i18n.L("（语音键保持原样）", " (voice key unchanged)")),
                "data": {"keys": clean["keys"], "voice": clean["voice"]}})
        if act == "uninstall":
            if not os.path.exists(app_windows.UNINSTALL_PY):
                return self._json({"ok": False,
                                   "msg": i18n.L("缺少 uninstall.py", "uninstall.py is missing")})
            import uninstall as un_mod
            picked = [x for x in ((body or {}).get("items") or [])
                      if x in un_mod.ITEM_IDS]
            if not picked:
                return self._json({"ok": False, "msg": i18n.L(
                    "还没勾选任何要删除的项目", "No items are selected for deletion yet")})
            # 先自己把角色停掉，释放蓝牙通道和 frida，省得卸载脚本杀进程时打架
            if app_runtime.ROLES:
                app_runtime.ROLES.stop(quiet=True)
            try:
                if os.path.exists(app_windows.UNINSTALL_LOG):
                    os.remove(app_windows.UNINSTALL_LOG)
            except OSError:
                pass
            import ctypes
            params = f'"{app_windows.UNINSTALL_PY}" --items=' + ",".join(picked)
            # 只有勾了「需要管理员」的项（计划任务 / frida 服务）才提权 ——
            # 只删 __pycache__、日志这种也弹 UAC 就太烦了。
            needs_admin = any(x in un_mod.ADMIN_IDS for x in picked)
            verb = "open" if (app_windows.is_elevated() or not needs_admin) else "runas"
            # ⚠ 用 host_pythonw()（.venv 之外的解释器），**不能用 sys.executable**：
            # 本进程就跑在 .venv 的 pythonw.exe 上，用它启动清理脚本会锁住自己，
            # 导致勾了「删除依赖（.venv）」也永远删不掉（详见 host_pythonw 注释）。
            hostpy = app_windows.host_pythonw()
            try:
                rc = ctypes.windll.shell32.ShellExecuteW(
                    None, verb, hostpy, params, HERE, 0)
            except Exception as e:
                return self._json({"ok": False, "msg": i18n.L(
                    f"启动清理失败：{e!r}", f"Failed to start cleanup: {e!r}")})
            if rc <= 32:
                return self._json({"ok": False, "msg": i18n.L(
                    f"启动清理被拒绝（返回码 {rc}）",
                    f"Cleanup launch was refused (return code {rc})")})
            names = i18n.L("、", ", ").join(
                i18n.pick(un_mod.LABELS.get(x, x)) for x in picked)
            BUS.log(i18n.L(f"开始清理（{len(picked)} 项）：{names}",
                           f"Starting cleanup ({len(picked)} items): {names}"))
            BUS.log(i18n.L(f"清理进程用的解释器：{hostpy}",
                           f"Interpreter used by the cleanup process: {hostpy}"))
            if "venv" in picked and os.path.normcase(os.path.abspath(hostpy)).startswith(
                    os.path.normcase(os.path.abspath(app_install.VENV))):
                BUS.log(i18n.L("⚠ 本机只有 .venv 里的解释器可用，.venv 可能删不干净；"
                               "装一个系统 Python 后重试即可。",
                               "⚠ The only interpreter on this machine lives in .venv, "
                               "so .venv may not be deleted cleanly; install a system "
                               "Python and try again."))
            BUS.log(i18n.L("提示：清理脚本最后会结束本客户端，届时这个页面会失去连接。",
                           "Note: the cleanup script stops this client at the end, so "
                           "this page will lose its connection."))
            threading.Thread(target=app_windows.follow_uninstall_log, daemon=True).start()
            return self._json({"ok": True, "msg": i18n.L(
                f"已开始清理 {len(picked)} 项，过程见日志页",
                f"Cleanup of {len(picked)} items started; follow it on the Logs page")})
        if act == "start":
            ok, msg = app_runtime.ROLES.start()
            return self._json({"ok": ok, "msg": msg})
        if act == "stop":
            ok, msg = app_runtime.ROLES.stop()
            return self._json({"ok": ok, "msg": msg})
        if act == "restart":
            ok, msg = app_runtime.ROLES.restart()
            return self._json({"ok": ok,
                               "msg": i18n.L("已重启", "Restarted") if ok else msg})
        if act == "check":
            lines = []
            do_check(lines.append)
            for ln in lines:
                BUS.log(ln)
            return self._json({"ok": True, "msg": i18n.L(
                f"体检完成（{len(lines)} 项）",
                f"Environment check finished ({len(lines)} checks)"),
                               "data": lines})
        if act == "scan":
            items = []
            do_scan(BUS.log, items.extend)
            msg = (i18n.L(f"扫到 {len(items)} 个蓝牙设备",
                          f"Found {len(items)} Bluetooth device(s)") if items
                   else i18n.L("没扫到设备（遥控器空闲时不广播，按一下它再扫）",
                               "No devices found (the remote does not advertise while "
                               "idle — press a button on it and scan again)"))
            return self._json({"ok": True, "msg": msg, "data": items})
        if act == "install-deps":
            return self._json({"ok": True, "job": app_runtime.background(i18n.L(
                "安装基础依赖", "Install base dependencies"), app_install.install_deps)})
        if act == "install-keys":
            return self._json({"ok": True, "job": app_runtime.background(i18n.L(
                "安装按键映射依赖（frida）", "Install key-mapping dependencies (frida)"),
                app_install.install_keys_deps)})
        if act == "install-all":
            # 新用户在横幅上点「全部安装」走这条：一次把语音和按键依赖都装好，
            # 省得他装完语音发现方向键没反应、再去设置页翻第二个按钮。
            # ③ 虚拟声卡也算在里头：它是语音的硬性前提，不装的话"依赖齐全"是假的。
            def both(on_line):
                on_line(i18n.L("① 基础依赖（语音必需，约 10MB）",
                               "① Base dependencies (required for voice, ~10MB)"))
                rc = app_install.install_deps(on_line)
                if rc != 0:
                    on_line(i18n.L("基础依赖没装成，先不装按键映射了。",
                                   "Base dependencies failed; skipping the "
                                   "key-mapping ones."))
                    return rc
                on_line("")
                on_line(i18n.L("② 按键映射依赖 frida（可选，约 130MB）",
                               "② Key-mapping dependency frida (optional, ~130MB)"))
                rc2 = app_install.install_keys_deps(on_line)
                on_line("")
                if app_install.cable_state()["installed"]:
                    on_line(i18n.L("③ 虚拟声卡：已经在用了，跳过 ✓",
                                   "③ Virtual audio cable: already in use, skipping ✓"))
                else:
                    on_line(i18n.L("③ 虚拟声卡 VB-CABLE（语音的物理前提）",
                                   "③ VB-CABLE virtual audio cable (the physical prerequisite "
                                   "for voice)"))
                    app_install.install_cable(on_line)
                return rc2
            return self._json({"ok": True,
                               "job": app_runtime.background(i18n.L(
                                   "安装全部依赖（语音 + 按键映射 + 虚拟声卡）",
                                   "Install everything (voice + key mapping + virtual audio "
                                   "cable)"),
                                   both)})
        if act == "autostart":
            ok, msg = app_windows.set_autostart(bool(body.get("on")))
            BUS.log(msg)
            return self._json({"ok": ok, "msg": msg})
        if act == "qwen-inject":
            # 用户点这个按钮 = 明确"我要开"，顺便把之前"别再自动开"的标记清掉。
            try:
                if os.path.exists(app_windows.QWEN_OPTOUT):
                    os.remove(app_windows.QWEN_OPTOUT)
                    BUS.log(i18n.L("已清除「不再自动打开千问开关」的标记",
                                   "Cleared the “do not auto-enable the Qianwen "
                                   "switch” marker"))
            except OSError:
                pass
            return self._json({"ok": True, "job": app_runtime.background(i18n.L(
                "打开千问允许注入开关",
                "Turn on Qianwen's allow-injection switch"), app_windows.enable_qwen_flag)})
        if act == "set-lang":
            # 界面切语言时调这里：写进 config.json（只动 lang 一项），然后**立刻推一份新状态** ——
            # 界面靠这条 SSE 拿到"后端换语言后"的那批文案（依赖说明、预设备注、清单项…）。
            lang = i18n.save_to_config((body or {}).get("lang"))
            BUS.log(i18n.L("语言已切换：", "Language switched: ")
                    + ("English" if lang == "en" else "中文"))
            BUS.push({"ev": "state", "state": app_runtime.state_snapshot(load_config(), app_runtime.ROLES)})
            return self._json({"ok": True, "lang": lang})
        if act == "install-cable":
            # 语音的物理前提。包内带安装器就直接跑，没带就从官网下一份再跑；
            # 两种都要提权（VB-CABLE 是内核音频驱动，它自己的安装器要求管理员）。
            if app_install.cable_state()["installed"]:
                return self._json({"ok": False, "msg": i18n.L(
                    "虚拟声卡已经在用了（体检里能看到设备名），不用再装",
                    "The virtual audio cable is already in use (the environment check "
                    "shows the device name); no need to install it again")})
            return self._json({"ok": True, "job": app_runtime.background(i18n.L(
                "安装虚拟声卡（VB-CABLE）",
                "Install the virtual audio cable (VB-CABLE)"), app_install.install_cable)})
        if act == "setup-elevated":
            if not os.path.exists(app_windows.ELEVATE_PY):
                return self._json({"ok": False, "msg": i18n.L(
                    "缺少 elevate_setup.py", "elevate_setup.py is missing")})
            if app_windows.is_elevated():
                return self._json({"ok": True, "job": app_runtime.background(
                    i18n.L("一次性优化", "One-click optimization"),
                    app_windows.run_elevate_setup)})
            try:
                if os.path.exists(app_windows.ELEVATE_LOG):
                    os.remove(app_windows.ELEVATE_LOG)
            except OSError:
                pass
            ok, msg = app_windows.relaunch_elevated_script(app_windows.ELEVATE_PY)
            if ok:
                BUS.log(i18n.L("已请求管理员权限做一次性优化（UAC 只会弹这最后一次）…",
                               "Requested administrator rights for one-click "
                               "optimization (this is the last UAC prompt)…"))
                threading.Thread(target=app_runtime.follow_elevate_log, daemon=True).start()
            return self._json({"ok": ok, "msg": msg})
        if act == "mic-selfcheck":
            # 「麦克风自检」：读一秒系统默认输入设备，报峰值。用来分清"系统就没声音"
            # 和"程序没读到"（用户报"所有麦克风电平都是 0"时第一件要做的事）。
            try:
                import voice as voice_mod
                msg = voice_mod.probe_mic(1.0)
            except Exception as e:
                msg = i18n.L(f"麦克风自检失败：{e!r}", f"Microphone self-check failed: {e!r}")
            BUS.log(msg)
            return self._json({"ok": True, "msg": msg})
        if act == "keys-selfcheck":
            # 「按键映射自检」：把钩子里那几个原始计数铺到日志里。给"界面显示就绪、
            # 按键却没反应"这种情况定位用 —— 一眼分清是挂错了宿主，还是这支遥控器的
            # 报文格式跟预期不同（公司电脑上则多半是杀软把注入拦了，见下面的提示）。
            kt = app_runtime.ROLES.keytap if app_runtime.ROLES else None
            if kt is None:
                msg = i18n.L("按键映射没在运行（先确认「运行依赖」里 frida 齐全）",
                             "Key mapping is not running (first check that frida is installed)")
            else:
                try:
                    msg = kt.selfcheck()
                except Exception as e:
                    msg = i18n.L(f"自检失败：{e!r}", f"Self-check failed: {e!r}")
            BUS.log(msg)
            return self._json({"ok": True, "msg": msg})
        if act == "reset-bt":
            # 重置蓝牙电台：BLE 外设只接受一个连接，系统 HID 有时会把那条唯一的连接
            # 攥住不放（遥控器从此不广播 → 程序永远连不上）。拔电池能解开，
            # 这个按钮等价于"用代码关开一次蓝牙电台"。要管理员，所以走提权脚本。
            if not os.path.exists(app_windows.ELEVATE_PY):
                return self._json({"ok": False, "msg": i18n.L(
                    "缺少 elevate_setup.py", "elevate_setup.py is missing")})
            if app_windows.is_elevated():
                return self._json({"ok": True, "job": app_runtime.background(
                    i18n.L("重置蓝牙电台", "Reset Bluetooth radio"), app_windows.run_reset_bt)})
            try:
                if os.path.exists(app_windows.ELEVATE_LOG):
                    os.remove(app_windows.ELEVATE_LOG)
            except OSError:
                pass
            ok, msg = app_windows.reset_bluetooth_radio()
            if ok:
                BUS.log(i18n.L("已请求管理员权限重置蓝牙电台（几秒后会自动重连）…",
                               "Requested administrator rights to reset the Bluetooth "
                               "radio (it reconnects automatically in a few seconds)…"))
                threading.Thread(target=app_runtime.follow_elevate_log, daemon=True).start()
            return self._json({"ok": ok, "msg": msg})
        if act == "restart-app":
            # --takeover 会结束旧进程，语音角色必须先关麦并释放连接。
            import ctypes
            was_running = app_runtime.ROLES and app_runtime.ROLES.running
            if was_running:
                ok, msg = app_runtime.ROLES.stop(quiet=True)
                if not ok:
                    return self._json({"ok": False, "msg": msg})
            exe = app_windows.best_pythonw()
            params = f'"{os.path.join(HERE, "app.py")}" --silent --takeover'
            try:
                rc = ctypes.windll.shell32.ShellExecuteW(None, "open", exe, params, HERE, 0)
            except Exception as e:
                if was_running:
                    app_runtime.ROLES.start()
                return self._json({"ok": False, "msg": i18n.L(
                    f"重启失败：{e!r}", f"Restart failed: {e!r}")})
            if rc <= 32:
                if was_running:
                    app_runtime.ROLES.start()
                return self._json({"ok": False, "msg": i18n.L(
                    f"重启失败（返回码 {rc}）",
                    f"Restart failed (return code {rc})")})
            if app_runtime.TRAY:
                app_runtime.TRAY.close()
            BUS.log(i18n.L(
                f"正在重启客户端（用 {os.path.basename(exe)} 拉起新实例）…",
                f"Restarting the client (launching a new instance with "
                f"{os.path.basename(exe)})…"))
            threading.Thread(target=lambda: (time.sleep(2.5), os._exit(0)),
                             daemon=True).start()
            return self._json({"ok": True, "msg": i18n.L(
                "正在重启，约 5 秒后刷新本页面",
                "Restarting — refresh this page in about 5 seconds")})
        if act == "elevate":
            if app_windows.is_elevated():
                return self._json({"ok": True, "msg": i18n.L(
                    "已经是管理员身份了，不用再提权",
                    "Already running as administrator; no need to elevate again")})
            was_running = app_runtime.ROLES and app_runtime.ROLES.running
            if was_running:
                ok, msg = app_runtime.ROLES.stop(quiet=True)
                if not ok:
                    return self._json({"ok": False, "msg": msg})
            ok, msg = app_windows.relaunch_elevated()
            if not ok and was_running:
                app_runtime.ROLES.start()
            if ok:
                if app_runtime.TRAY:
                    app_runtime.TRAY.close()
                BUS.log(i18n.L("已请求以管理员身份重启（UAC 只弹这一次，点「是」即可）",
                               "Requested a restart as administrator (this is the only "
                               "UAC prompt — just click “Yes”)"))
                # 让位给新的管理员实例：等它起来再退出，避免端口冲突
                threading.Thread(target=lambda: (time.sleep(3.0), os._exit(0)),
                                 daemon=True).start()
            return self._json({"ok": ok, "msg": msg})
        if act == "test-voice":
            try:
                import voice as voice_mod
                role = getattr(app_runtime.ROLES, "voice", None)
                spec = cfg["voice"]
                if spec.get("provider") in ("doubao", "doubao-keyboard"):
                    return self._json({"ok": False, "msg": i18n.L(
                        "豆包适配请用遥控器测试：按住模式松手提交；点按开关再按一次提交",
                        "Test Doubao with the remote: release to submit in hold mode, or press again in toggle mode")})
                vk = voice_mod.VoiceKey(spec)
                if not vk.ok:
                    return self._json({"ok": False, "msg": i18n.L(
                        f"认不出目标键 {spec}", f"Unrecognized target key {spec}")})
                if vk.mode == "toggle" and role and role._active:
                    return self._json({"ok": False, "msg": i18n.L(
                        "请先用遥控器结束听写", "Finish dictation with the remote first")})
                if vk.mode in ("tap", "toggle"):
                    vk.tap()
                    msg = i18n.L(f"已按一下 {vk.label}", f"Tapped {vk.label}")
                else:
                    vk.press()
                    time.sleep(0.4)
                    vk.release()
                    msg = i18n.L(f"已按住并松开 {vk.label}",
                                 f"Held and released {vk.label}")
                BUS.log(i18n.L("测试发键：", "Test key sent: ") + msg)
                return self._json({"ok": True, "msg": msg})
            except Exception as e:
                return self._json({"ok": False, "msg": f"{type(e).__name__}: {e}"})
        if act == "clear-log":
            BUS.lines.clear()
            return self._json({"ok": True,
                               "msg": i18n.L("已清空", "Cleared")})
        return self._json({"ok": False, "msg": i18n.L(
            f"不认识的动作 {act}", f"Unknown action {act}")})


class Server(ThreadingHTTPServer):
    """浏览器关页面 / SSE 断线是常态，别把 ConnectionReset 打成一大片红字。"""

    daemon_threads = True
    # On Windows SO_REUSEADDR can bind over a different process's live listener.
    allow_reuse_address = os.name != "nt"
    # ★ 并发上限。ThreadingHTTPServer 是**每连接一个线程、且没有上限**：本地这个服务
    #   只要有人（或几个被塞进网页的 <img>/iframe/EventSource）不停开连接，
    #   线程就被耗光，用户看到的界面就"卡死了"。64 条对"一个浏览器 + 偶尔 curl"
    #   绰绰有余（SSE 长连接也占名额，但订阅数另有 MAX_SUBS=8 卡着）。
    MAX_WORKERS = 64

    def __init__(self, *a, **kw):
        self._slots = threading.Semaphore(self.MAX_WORKERS)
        super().__init__(*a, **kw)

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            # 满了就**直接关掉**这条连接，不排队、不新开线程
            try:
                request.close()
            except Exception:
                pass
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._slots.release()
            raise

    def shutdown_request(self, request):
        try:
            super().shutdown_request(request)
        finally:
            self._slots.release()

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)):
            return
        BUS.trace("HTTP 处理线程", exc)
        super().handle_error(request, client_address)
