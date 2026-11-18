"""清理脚本和 VB-CABLE 清理共用的日志与进程命令。"""

import os
import subprocess
import time


HERE = os.path.dirname(os.path.abspath(__file__))
LOG = os.path.join(HERE, "uninstall.log")
CREATE_NO_WINDOW = 0x08000000


def log(msg):
    line = f"[{time.strftime('%H:%M:%S')}] {msg}"
    try:
        print(line, flush=True)
    except Exception:
        # 实在打不出去（被换成不支持的流）也不能让整个清理挂掉
        pass
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def _dec(b: bytes) -> str:
    for enc in ("utf-8", "gbk", "mbcs"):
        try:
            return b.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return b.decode("utf-8", "replace")


def run(cmd, timeout=60):
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=timeout,
                           creationflags=CREATE_NO_WINDOW)
        return p.returncode, _dec(p.stdout or b"") + _dec(p.stderr or b"")
    except Exception as e:
        return -1, repr(e)


def _proc_seen(name):
    rc, out = run(["tasklist", "/FI", f"IMAGENAME eq {name}", "/NH"])
    return name.lower() in out.lower()
