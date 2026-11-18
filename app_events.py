"""客户端日志和 SSE 事件总线。"""

import os
import queue
import sys
import threading
import time


class Bus:
    """日志环 + SSE 订阅者。所有角色都通过它往前推消息。

    ⚠ 为什么必须**同时写文件**：程序是用 `pythonw.exe` 启动的（为了不弹黑框），
    而 pythonw 下 `sys.stdout` 是 `None` —— `print()` 不会报错，但**什么都不输出**。
    于是"双击没反应"这类问题在用户手上完全没有线索：进程从哪一步退出、退出前报了什么，
    全都拿不到。所以从第一行日志开始就落盘到 `client.log`，再加两个崩溃钩子兜底。
    """
    LOG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "client.log")
    LOG_MAX = 512 * 1024          # 超过就重开一次，别让它无限长大
    MAX_SUBS = 8                  # SSE 订阅者上限（界面正常只开 1~2 条）

    def __init__(self, capacity=800):
        self.lines = []
        self.capacity = capacity
        self.subs = []
        self.lock = threading.Lock()
        self.fh = None
        self._log_tried = False
        # ⚠ **故意不在这里开文件**。本对象是模块级的（BUS = Bus()），
        #   要是构造时就落盘，那任何"只是 import 一下"的场景（状态探针、测试脚本）
        #   都会在程序目录里凭空多出一个 client.log —— 一眼看去像程序自己跑过了。
        #   改成**第一条日志到达时才开**；崩溃钩子也走 log()，所以 traceback 不会丢。

    def _open_log(self):
        self._log_tried = True
        try:
            if os.path.exists(self.LOG) and os.path.getsize(self.LOG) > self.LOG_MAX:
                os.remove(self.LOG)
            self.fh = open(self.LOG, "a", encoding="utf-8", buffering=1)
            self.fh.write(f"\n===== 启动 {time.strftime('%Y-%m-%d %H:%M:%S')} "
                          f"pid={os.getpid()} {sys.executable} =====\n")
        except Exception:
            self.fh = None

    def log(self, msg):
        line = f"[{time.strftime('%H:%M:%S')}] {msg}"
        with self.lock:
            if not self._log_tried:
                self._open_log()
            self.lines.append(line)
            if len(self.lines) > self.capacity:
                del self.lines[:len(self.lines) - self.capacity]
            if self.fh:
                try:
                    self.fh.write(line + "\n")
                except Exception:
                    self.fh = None
        print(line, flush=True)
        self.push({"ev": "log", "line": line})

    def trace(self, where, exc=None):
        """把未捕获异常写进日志（崩溃钩子用）。"""
        import traceback
        head = f"！！未捕获异常（{where}）："
        if exc is None:
            self.log(head)
            self.log(traceback.format_exc())
        else:
            self.log(head + f"{type(exc).__name__}: {exc}")
            try:
                self.log("".join(traceback.format_exception(
                    type(exc), exc, exc.__traceback__)))
            except Exception:
                pass

    def push(self, msg):
        with self.lock:
            subs = list(self.subs)
        for q in subs:
            try:
                q.put_nowait(msg)
            except Exception:
                pass

    def subscribe(self):
        q = queue.Queue(maxsize=500)
        with self.lock:
            self.subs.append(q)
        return q

    def subscriber_count(self):
        with self.lock:
            return len(self.subs)

    def unsubscribe(self, q):
        with self.lock:
            if q in self.subs:
                self.subs.remove(q)

    def tail(self, n=200):
        with self.lock:
            return self.lines[-n:]


BUS = Bus()
