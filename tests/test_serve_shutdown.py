#!/usr/bin/env python3
"""产品化收尾 P3：**优雅停止**的验证（结论：无缺陷）。

背景（一次被误读的实测）
────────────────────────────────────────────────────────────────────────
产品化验收里用 `Popen.send_signal(signal.CTRL_BREAK_EVENT)` 结束服务，观察到
退出码 `0xC000013A`（STATUS_CONTROL_C_EXIT）且 **没有** 打印 "shutting down ..."，
一度像是"优雅停止不生效"。查清后是**测试手法的假象**：

    >>> signal.getsignal(signal.SIGINT)    # 真实用户按的 Ctrl+C
    <built-in function default_int_handler>   → 抛 KeyboardInterrupt
    >>> signal.getsignal(signal.SIGBREAK)  # 我们发的是 Ctrl+Break
    0                                         → SIG_DFL，系统直接终止进程

也就是说 `CTRL_BREAK` 根本不会变成 `KeyboardInterrupt`，Python 代码没有机会收尾 ——
换成真实控制台里的 Ctrl+C，`main()` 的 `except KeyboardInterrupt` 会正常执行。
本文件把"那条会被执行到的收尾代码"钉住，避免以后被改坏。

★ 本机无交互式控制台，"真按一次 Ctrl+C"无法在无头环境里复现（H3 记录了链条证据；
  仍建议人工在真实终端确认一次）。

────────────────────────────────────────────────────────────────────────
契约（共 4 条）
────────────────────────────────────────────────────────────────────────
C1 `main()` 在 `serve_forever()` 抛 `KeyboardInterrupt` 时**返回 0**（正常退出，不是异常退出）。
C2 同时打印 "shutting down"（用户看得见的收尾提示）。
C3 返回后**端口立刻释放**：同一端口能立即重新绑上（证明 `server_close()` 真跑了）。
C4 数据层也收尾：`Store.close()` 被调用。

────────────────────────────────────────────────────────────────────────
护栏（共 4 条）
────────────────────────────────────────────────────────────────────────
H1 正常路径不受影响：真实子进程能起来（横幅）+ `GET /` 200；收掉后端口释放。
H2 非 KeyboardInterrupt 的异常：`finally` 仍收尾（`server_close()` 被调用），且异常**继续抛出**
   （fail-loud，不吞异常、不假装成功）。
H3 链条证据：`SIGINT` 的处理器是 `default_int_handler`（⇒ 真实 Ctrl+C 会走到 C1 那条路）；
   而 `SIGBREAK` 是 `SIG_DFL`（⇒ 别再把 CTRL_BREAK 当作 Ctrl+C 用）。
H4 `serve.py` 的路由/页面零改动（`/api/*` 集合与基线一致；不含 `match_id`）。
"""

import contextlib
import io
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
CODE_ROOT = os.path.abspath(os.path.join(HERE, ".."))
SERVE_PY = os.path.join(CODE_ROOT, "serve.py")
PY = sys.executable
sys.path.insert(0, CODE_ROOT)

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

import serve  # noqa: E402

results = []
BANNER = re.compile(r"listening on http://127\.0\.0\.1:(\d+)")
BASE_ROUTES = {"/api/overview", "/api/dashboard", "/api/repairs", "/api/repairs/",
               "/api/experiences", "/api/experiences/builtin", "/api/experiences/local",
               "/api/experiences/export", "/api/failures", "/api/agents"}


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f"  | {detail}" if detail and not ok else ""))


def make_root():
    tmp = tempfile.mkdtemp(prefix="rslv-shut-")
    os.makedirs(os.path.join(tmp, "data", "experiences"), exist_ok=True)
    os.makedirs(os.path.join(tmp, "data", "failures"), exist_ok=True)
    shutil.copy(os.path.join(CODE_ROOT, "data", "experiences", "builtin.jsonl"),
                os.path.join(tmp, "data", "experiences", "builtin.jsonl"))
    open(os.path.join(tmp, "data", "experiences", "local.jsonl"), "w", encoding="utf-8").close()
    return tmp


ROOT = make_root()


def run_main(raiser, *, want_close=True):
    """跑一次 serve.main(--port 0)，把 serve_forever 换成 raiser()。

    返回 (rc|异常, stdout 文本, 事件记录)。
    """
    ev = {"server_close": 0, "store_close": 0}
    orig_serve_forever = serve.ResolutionServer.serve_forever
    orig_server_close = serve.ResolutionServer.server_close
    orig_store_close = serve.Store.close

    def server_close(self):
        ev["server_close"] += 1
        return orig_server_close(self)

    def store_close(self):
        ev["store_close"] += 1
        return orig_store_close(self)

    serve.ResolutionServer.serve_forever = lambda self, *a, **k: raiser()
    serve.ResolutionServer.server_close = server_close
    serve.Store.close = store_close
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            rc = serve.main(["--port", "0", "--data-root", ROOT])
        exc = None
    except BaseException as e:                                   # noqa: BLE001
        rc, exc = None, e
    finally:
        serve.ResolutionServer.serve_forever = orig_serve_forever
        serve.ResolutionServer.server_close = orig_server_close
        serve.Store.close = orig_store_close
    return (rc if exc is None else exc), buf.getvalue(), ev


print("\n" + "=" * 78)
print("契约")
print("=" * 78)

# ---- C1/C2/C3/C4：serve_forever 抛 KeyboardInterrupt（= 真实 Ctrl+C 走到的那条路）
_rc, _out, _ev = run_main(lambda: (_ for _ in ()).throw(KeyboardInterrupt()))
_m = BANNER.search(_out)
_PORT = int(_m.group(1)) if _m else None

check("C1 KeyboardInterrupt → main() 返回 0（正常退出）",
      _rc == 0, "rc=%r" % (_rc,))
check("C2 打印了 'shutting down'（用户可见的收尾提示）",
      "shutting down" in _out, "stdout=%r" % (_out.strip()[-90:],))

_free = False
if _PORT:
    _s = socket.socket()
    try:
        _s.bind(("127.0.0.1", _PORT))
        _free = True
    except OSError:
        _free = False
    finally:
        _s.close()
check("C3 返回后端口立刻释放（server_close() 真跑了）",
      _PORT is not None and _free, "port=%r free=%s" % (_PORT, _free))

check("C4 数据层也收尾：Store.close() 被调用", _ev["store_close"] >= 1, "ev=%r" % (_ev,))

# ---------------------------------------------------------------------------
print("\n" + "=" * 78)
print("护栏")
print("=" * 78)

# ---- H2：非 KeyboardInterrupt 的异常也走 finally，且不吞异常
_rc2, _out2, _ev2 = run_main(lambda: (_ for _ in ()).throw(RuntimeError("boom")))
check("H2 非 KeyboardInterrupt 异常：仍收尾且异常继续抛出（fail-loud，不吞）",
      isinstance(_rc2, RuntimeError) and _ev2["server_close"] >= 1
      and _ev2["store_close"] >= 1,
      "exc=%r ev=%r" % (_rc2, _ev2))

# ---- H3：信号链条证据
check("H3 SIGINT → default_int_handler（真实 Ctrl+C 会变成 KeyboardInterrupt）；SIGBREAK 是 SIG_DFL",
      signal.getsignal(signal.SIGINT) is signal.default_int_handler
      and signal.getsignal(signal.SIGBREAK) == 0,
      "SIGINT=%r SIGBREAK=%r" % (signal.getsignal(signal.SIGINT),
                                 signal.getsignal(signal.SIGBREAK)))

# ---- H1：正常路径（真实子进程）
_env = {**os.environ, "RESOLUTION_ROOT": ROOT, "PYTHONIOENCODING": "utf-8"}
_env.pop("NODE_OPTIONS", None)
_p = subprocess.Popen([PY, SERVE_PY, "--port", "0"], cwd=CODE_ROOT, env=_env,
                      stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
_line = _p.stdout.readline().strip()
_pm = BANNER.search(_line)
_PORT2 = int(_pm.group(1)) if _pm else None
_st = None
if _PORT2:
    try:
        with urllib.request.urlopen("http://127.0.0.1:%d/" % _PORT2, timeout=15) as r:
            _body = r.read().decode("utf-8", "replace")
            _st = r.status
    except Exception as e:                                       # noqa: BLE001
        _st = "%s: %s" % (type(e).__name__, e)
_p.kill()
_p.wait(timeout=15)
_s2 = socket.socket()
try:
    _s2.bind(("127.0.0.1", _PORT2)) if _PORT2 else None
    _after = True
except OSError:
    _after = False
finally:
    _s2.close()
check("H1 正常路径不受影响（子进程起得来 + GET / 200；收掉后端口释放）",
      _PORT2 and _st == 200 and "Resolution Admin" in _body and _after,
      "banner=%r status=%r port_free=%s" % (_line[:50], _st, _after))

# ---- H4：路由 / 页面零改动
_src = open(SERVE_PY, encoding="utf-8").read()
_src_get = _src.split("def do_GET", 1)[1].split("def do_POST", 1)[0]
_routes = set(re.findall(r'"(/api/[A-Za-z0-9_/<>\-]*)"', _src_get))
check("H4 路由/页面零改动（/api/* 集合一致；不含 match_id）",
      _routes == BASE_ROUTES and "match_id" not in _src,
      "多出=%r 缺少=%r" % (sorted(_routes - BASE_ROUTES), sorted(BASE_ROUTES - _routes)))

# ═════════════════ 汇总 ═════════════════
n_pass = sum(1 for _, c_, _ in results if c_)
CONTRACT = {"C1", "C2", "C3", "C4"}
GUARDS = {"H1", "H2", "H3", "H4"}
_failed_c = [n for n, ok, _ in results if n.split()[0] in CONTRACT and not ok]
_failed_h = [n for n, ok, _ in results if n.split()[0] in GUARDS and not ok]
print("\n契约未通过 %d 条：%s" % (len(_failed_c), _failed_c or "无"))
print("护栏被破坏：%s" % (_failed_h or "无"))
print(f"\n===== {n_pass}/{len(results)} PASS =====")
sys.exit(0 if n_pass == len(results) else 1)
