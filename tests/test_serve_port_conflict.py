#!/usr/bin/env python3
"""P1 修复测试：Web 服务端口被占用时必须**明确失败**（fail-closed），不得静默抢绑。

背景（产品化验收实测到的真实问题）
────────────────────────────────────────────────────────────────────────
`ResolutionServer` 原本 `allow_reuse_address = True`。在 Windows 上 `SO_REUSEADDR` 的语义
**不是**"端口处于 TIME_WAIT 时也能绑"，而是**允许两个 socket 同时绑同一地址**：第二个
`python cli.py serve` 会**静默抢绑**同一端口、**不报任何错**，于是
  ① 用户以为"又开了一个"，实际两个进程并存；
  ② 新连接被后绑定的那个进程接管 ⇒ 页面看到的数据可能来自**另一个数据根**；
  ③ 用户完全无从察觉。
要求（本次修复的验收口径）：端口已被占用 ⇒ **启动明确失败 + 非 0 退出码**，
且**不得**改变正常启动 / API / 页面 / 数据层行为。

────────────────────────────────────────────────────────────────────────
契约（共 7 条；本次修复针对 C1–C4，C5–C7 是"不许误伤"的边界）
────────────────────────────────────────────────────────────────────────
C1 目标端口被**另一个 Resolution 实例**占用 → 第二个进程**非 0 退出**（不是"启动了"）。
C2 失败信息**明确**：同时给出端口号与中文原因，且**不喷 Traceback**（人看得懂）。
C3 失败者**不得抢绑**：原实例仍在服务，且 `/api/experiences` 返回的仍是**原数据根**的数据。
C4 端口被**非 Resolution 的普通进程**占用（自建监听 socket，等价"别的程序占了 8765"）→ 同样明确失败。
C5 `--port 0`（系统分配可用端口）**必须照常成功** —— 不许把"拒绝被占用"做成一刀切拒绝。
C6 进程被强杀后，同一端口**仍可立即重启**（去掉 SO_REUSEADDR 不得引入"端口残留"回归）。
C7 `make_server(0, root)` 的对外形状不变（测试与复用点仍可用）。

────────────────────────────────────────────────────────────────────────
护栏（共 5 条）
────────────────────────────────────────────────────────────────────────
H1 正常启动不受影响：横幅 + `GET /` 200 + 5 个 tab。
H2 5 个核心只读 API 仍 200。
H3 `serve.py` 的判定/数据层零改动：不含 `match_id`；`do_GET` 的 `/api/*` 路由集合与基线一致；
   `PAGE_HTML` 仍是 6 个 tab。
H4 `--port abc` 仍 rc=2（argparse 用法错误，既有行为不变）。
H5 默认绑定不变：`DEFAULT_HOST == "127.0.0.1"`、`DEFAULT_PORT == 8765`，仍不提供 0.0.0.0。
"""

import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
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


def env_for(root):
    e = {**os.environ, "RESOLUTION_ROOT": root, "PYTHONIOENCODING": "utf-8"}
    e.pop("NODE_OPTIONS", None)
    return e


def spawn(port, root):
    """起一个 serve.py 子进程；stdout/stderr 合并，便于一次性读失败信息。

    ★ `encoding="utf-8"` 必须显式给：`text=True` 在 Windows 上会用**区域编码**
      （本机 = GBK）去解子进程的字节流；一旦 serve.py 打印了中文，
      就会 `UnicodeDecodeError: 'gbk' codec can't decode ...`（CC 实测复现过）。
      显式钉 UTF-8 后，父子两端编码一致，与区域设置无关。
    """
    return subprocess.Popen([PY, SERVE_PY, "--port", str(port)], cwd=CODE_ROOT,
                            env=env_for(root), stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, encoding="utf-8")


def drain(p, timeout=25):
    """读到横幅 → (True, 端口, 已读文本)；进程先退出 → (False, None, 已读文本)。

    ★ 不能"读一行就当横幅"：失败进程会先打印**错误行**再退出。
    """
    t0, buf = time.time(), []
    while time.time() - t0 < timeout:
        line = p.stdout.readline()
        if line:
            buf.append(line)
            m = BANNER.search(line)
            if m:
                return True, int(m.group(1)), "".join(buf)
            continue
        if p.poll() is not None:
            break
        time.sleep(0.05)
    try:
        buf.append(p.stdout.read() or "")
    except Exception:                                            # noqa: BLE001
        pass
    return False, None, "".join(buf)


def settle(p, started):
    """收尾：成功启动的被杀；失败的等它自然退出的 rc。"""
    if started:
        p.kill()
        try:
            p.wait(timeout=15)
        except Exception:                                        # noqa: BLE001
            pass
        return "started(抢绑成功)"
    try:
        return p.wait(timeout=20)
    except subprocess.TimeoutExpired:
        p.kill()
        return "TIMEOUT(未退出)"


def http(port, path):
    try:
        with urllib.request.urlopen("http://127.0.0.1:%d%s" % (port, path), timeout=15) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")


def make_root(local_title=None):
    tmp = tempfile.mkdtemp(prefix="rslv-port-")
    os.makedirs(os.path.join(tmp, "data", "experiences"), exist_ok=True)
    os.makedirs(os.path.join(tmp, "data", "failures"), exist_ok=True)
    shutil.copy(os.path.join(CODE_ROOT, "data", "experiences", "builtin.jsonl"),
                os.path.join(tmp, "data", "experiences", "builtin.jsonl"))
    open(os.path.join(tmp, "data", "experiences", "local.jsonl"), "w", encoding="utf-8").close()
    if local_title:
        from core.store import ResolutionStore
        rs = ResolutionStore(tmp)
        rs.experiences.create_local({"category": "dependency", "title": local_title,
                                     "common_causes": ["c"], "checks": ["k"], "hints": ["h"]})
        rs.close()
    return tmp


print("\n" + "=" * 78)
print("造证据：两棵不同的数据根（local 条数不同 ⇒ 能判定\"到底是谁在服务\"）")
print("=" * 78)
ROOT_A = make_root()                      # 8 builtin + 0 local
ROOT_B = make_root(local_title="B-only")  # 8 builtin + 1 local
print("  A(local=0) / B(local=1) 已就绪")

# ---------------------------------------------------------------------------
print("\n" + "=" * 78)
print("契约")
print("=" * 78)

# ---- C1/C2/C3：A 先占着端口，B 想用同一个端口
A = spawn(0, ROOT_A)
_ok_a, PORT_A, _t_a = drain(A)
print("  A 已启动: port=%s" % (PORT_A,))

B = spawn(PORT_A, ROOT_B)
_ok_b, _p_b, _t_b = drain(B)
rc_b = settle(B, _ok_b)
check("C1 目标端口被占用 → 第二个进程**非 0 退出**（而非启动成功）",
      (not _ok_b) and isinstance(rc_b, int) and rc_b != 0,
      "started=%s rc=%r" % (_ok_b, rc_b))

check("C2 失败信息明确（含端口号 + 中文原因，且不喷 Traceback）",
      (not _ok_b) and str(PORT_A) in _t_b and "占用" in _t_b and "Traceback" not in _t_b,
      "输出=%r" % (_t_b.strip()[:170],))

_st_a, _body_a = http(PORT_A, "/api/experiences")
_counts_a = json.loads(_body_a)["groups"] if _st_a == 200 else {}
check("C3 失败者不得抢绑：原实例仍在服务且仍返回**原数据根**的数据",
      _st_a == 200 and len(_counts_a.get("local") or []) == 0
      and len(_counts_a.get("builtin") or []) == 8,
      "status=%s builtin=%s local=%s"
      % (_st_a, len(_counts_a.get("builtin") or []), len(_counts_a.get("local") or [])))

# ---- C4：端口被"非 Resolution 的普通进程"占用
_sock = socket.socket()
_sock.bind(("127.0.0.1", 0))
_sock.listen(1)
PORT_X = _sock.getsockname()[1]
X = spawn(PORT_X, ROOT_A)
_ok_x, _p_x, _t_x = drain(X)
rc_x = settle(X, _ok_x)
_sock.close()
check("C4 端口被普通 socket 占用（等价\"别的程序占了 8765\"）→ 同样明确失败",
      (not _ok_x) and isinstance(rc_x, int) and rc_x != 0
      and str(PORT_X) in _t_x and "占用" in _t_x,
      "started=%s rc=%r 输出=%r" % (_ok_x, rc_x, _t_x.strip()[:130]))

# ---- C5：--port 0 必须照常成功（不许一刀切拒绝）
C5 = spawn(0, ROOT_A)
_ok_c5, PORT_C5, _t_c5 = drain(C5)
check("C5 --port 0（系统分配端口）必须照常成功启动",
      _ok_c5 and PORT_C5 and PORT_C5 > 0, "banner=%r" % (_t_c5.strip()[:70],))

# ---- C6：强杀后同一端口可立即重启（不得引入端口残留）
A.kill()
A.wait(timeout=15)
time.sleep(0.5)
C6 = spawn(PORT_A, ROOT_B)
_ok_c6, _p_c6, _t_c6 = drain(C6)
check("C6 强杀后同一端口可**立即重启**（去掉 SO_REUSEADDR 未引入端口残留）",
      _ok_c6 and _p_c6 == PORT_A, "banner=%r" % (_t_c6.strip()[:70],))

# ---- C7：make_server 对外形状不变
_m = serve.make_server(0, ROOT_A)
try:
    check("C7 make_server(0, root) 形状不变（可用 + 有 server_address / store）",
          bool(_m.server_address) and getattr(_m, "store", None) is not None
          and _m.server_address[0] == "127.0.0.1",
          "addr=%r" % (_m.server_address,))
finally:
    _m.server_close()

# ---------------------------------------------------------------------------
print("\n" + "=" * 78)
print("护栏")
print("=" * 78)

_st_root, _html = http(PORT_C5, "/")
check("H1 正常启动不受影响（GET / 200 + Resolution Admin + 6 个 tab）",
      _st_root == 200 and "Resolution Admin" in _html
      and _html.count('<button data-tab=') == 6, "status=%s" % (_st_root,))

_bad_api = []
for p in ("/api/overview", "/api/dashboard", "/api/repairs", "/api/experiences", "/api/failures"):
    st, _b = http(PORT_C5, p)
    if st != 200:
        _bad_api.append((p, st))
check("H2 5 个核心只读 API 仍 200", not _bad_api, "异常=%r" % (_bad_api,))

_src = open(SERVE_PY, encoding="utf-8").read()
_src_get = _src.split("def do_GET", 1)[1].split("def do_POST", 1)[0]
_routes = set(re.findall(r'"(/api/[A-Za-z0-9_/<>\-]*)"', _src_get))
check("H3 判定/数据层零改动（无 match_id / 路由集合不变 / 页面仍 5 tab）",
      "match_id" not in _src and _routes == BASE_ROUTES
      and serve.PAGE_HTML.count('<button data-tab=') == 6,
      "路由多出=%r 缺少=%r" % (sorted(_routes - BASE_ROUTES), sorted(BASE_ROUTES - _routes)))

_r = subprocess.run([PY, SERVE_PY, "--port", "abc"], cwd=CODE_ROOT, env=env_for(ROOT_A),
                    capture_output=True, text=True, encoding="utf-8")   # 同 spawn()：显式 UTF-8，不吃区域编码
check("H4 --port abc 仍 rc=2（argparse 用法错误，行为不变）",
      _r.returncode == 2 and "invalid int value" in _r.stderr, "rc=%s" % (_r.returncode,))

# ★ 不能用子串扫源码：`serve.py` 的注释里写着"不提供监听 0.0.0.0 的选项"，
#   子串检查会把这个**说明文字**误判成"提供了 0.0.0.0"。按 test_serve.py S2 的做法，
#   只查**字符串字面量**（并排除模块 docstring）。
import ast as _ast  # noqa: E402
_tree = _ast.parse(_src)
_doc = (_tree.body[0].value.value
        if _tree.body and isinstance(_tree.body[0], _ast.Expr)
        and isinstance(_tree.body[0].value, _ast.Constant) else None)
_lits = [n.value for n in _ast.walk(_tree)
         if isinstance(n, _ast.Constant) and isinstance(n.value, str) and n.value is not _doc]
check("H5 默认绑定不变（127.0.0.1:8765；无任何字符串字面量监听 0.0.0.0）",
      serve.DEFAULT_HOST == "127.0.0.1" and serve.DEFAULT_PORT == 8765
      and not any("0.0.0.0" in s for s in _lits),
      "host=%r port=%r 命中=%r"
      % (serve.DEFAULT_HOST, serve.DEFAULT_PORT, [s[:30] for s in _lits if "0.0.0.0" in s]))

for _p in (C5, C6):
    try:
        _p.kill()
        _p.wait(timeout=10)
    except Exception:                                            # noqa: BLE001
        pass

# ═════════════════ 汇总 ═════════════════
n_pass = sum(1 for _, c_, _ in results if c_)
CONTRACT = {"C1", "C2", "C3", "C4", "C5", "C6", "C7"}
GUARDS = {"H1", "H2", "H3", "H4", "H5"}
_failed_c = [n for n, ok, _ in results if n.split()[0] in CONTRACT and not ok]
_failed_h = [n for n, ok, _ in results if n.split()[0] in GUARDS and not ok]
print("\n契约未通过 %d 条：%s" % (len(_failed_c), _failed_c or "无"))
print("护栏被破坏：%s" % (_failed_h or "无"))
print(f"\n===== {n_pass}/{len(results)} PASS =====")
sys.exit(0 if n_pass == len(results) else 1)
