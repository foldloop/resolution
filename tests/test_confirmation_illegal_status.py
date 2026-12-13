#!/usr/bin/env python3
"""V0.1.1 修复测试（P1-1）：非法 `confirmation.status` 必须被**正确分类**为可诊断的错误码。

问题（Freeze Audit · P1-1）
--------------------------
`core/confirmation.py::from_blob` 在 `status not in STATUSES` 时返回 `None`，与
"blob 结构非法" 共用一个出口 ⇒ 仓储 `get_confirmation()` 返回 `None` ⇒ CLI 把
**"这条记录被破坏"** 报成 **"没有这条确认请求（NOT_FOUND）"**，排障方向被带偏。
同时 `_decidable()` / `runnable()` 里的 `UNKNOWN_STATUS` 分支在持久化路径上**不可达**
（只有手工伪造对象才能触发）。

本测试锁定的行为
----------------
  D1  仓储层新增 `get_confirmation_ex()` → `(req, code)`；合法 → `(req, "OK")`
  D2  非法 status → `(None, "UNKNOWN_STATUS")`（不再与 NOT_FOUND 混同）
  D3  blob 结构非法 → `(None, "MALFORMED")`（与 UNKNOWN_STATUS 可区分）
  D4  行不存在 / request_id 非法 → `(None, "NOT_FOUND")`（**回归：不变**）
  D5  `get_confirmation()`（旧入口）行为**逐字节不变**（审计修复不得改既有契约）
  D6  `from_blob()`（旧入口）对非法 status 仍返回 `None`（**回归：不变**）
  D7  CLI `confirm show / approve / run` 报 **UNKNOWN_STATUS**，而不是 NOT_FOUND
  D8  **fail-closed 不变**：拒绝执行 —— `repair_results` 行数 = 0、无子进程
  D9  诊断是**只读**的：不改写 `repair_attempts.status`（不静默"自愈"）
  D10 非法 status 不影响**其它**合法请求（逐个诊断，不整表失败）
"""

import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
CODE_ROOT = os.path.abspath(os.path.join(HERE, ".."))
sys.path.insert(0, CODE_ROOT)

from core import confirmation as C          # noqa: E402
from core.store import ResolutionStore      # noqa: E402

PY = sys.executable
CLI = os.path.join(CODE_ROOT, "cli.py")
CONFIRM = os.path.join(CODE_ROOT, "confirm.py")

results = []
TMPDIRS = []


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print("  [%s] %s%s" % ("PASS" if ok else "FAIL", name,
                           ("  | " + str(detail)) if detail and not ok else ""))


def _mkdir(prefix="rslv-p1a-"):
    d = tempfile.mkdtemp(prefix=prefix)
    TMPDIRS.append(d)
    return d


def make_root():
    root = _mkdir()
    for sub in ("data/experiences", "data/failures", "data/events", "runtime"):
        os.makedirs(os.path.join(root, sub), exist_ok=True)
    shutil.copy(os.path.join(CODE_ROOT, "data", "experiences", "builtin.jsonl"),
                os.path.join(root, "data", "experiences", "builtin.jsonl"))
    return root


PLAN = {
    "plan_id": "plan-p1a-illegal-status",
    "category": "dependency",
    "target": {"ecosystem": "python", "name": "mypkg", "root": "."},
    "actions": [{"kind": "PY_INSTALL_FROM_DECLARATION", "argv": ["python", "-m", "pip"],
                 "cwd": "."}],
    "preconditions": [{"statement": "目标依赖已在 requirements.txt 中声明"}],
    "verification": {"kind": "IMPORT_MODULE", "target": "mypkg"},
    "risk": "low",
}


def run_cli(root, *argv):
    env = {**os.environ, "RESOLUTION_ROOT": root, "PYTHONDONTWRITEBYTECODE": "1",
           "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}
    r = subprocess.run([PY, "-B", CONFIRM] + list(argv), capture_output=True,
                       env=env, cwd=CODE_ROOT, timeout=300)
    return (r.returncode, r.stdout.decode("utf-8", "replace"),
            r.stderr.decode("utf-8", "replace"))


def raw_sql(root, q, a=()):
    c = sqlite3.connect(os.path.join(root, "resolution.db"))
    try:
        with c:
            c.execute(q, a)
    finally:
        c.close()


def get_ex(store, request_id):
    """调用被测入口；方法尚不存在时返回哨兵（保证红灯阶段能跑完全部用例）。"""
    try:
        return store.repairs.get_confirmation_ex(request_id)
    except AttributeError:
        return "<NO_SUCH_METHOD>"


def q1(root, q, a=()):
    c = sqlite3.connect(os.path.join(root, "resolution.db"))
    c.row_factory = sqlite3.Row
    try:
        r = c.execute(q, a).fetchone()
        return dict(r) if r else None
    finally:
        c.close()


# ===========================================================================
# 准备：一个正常开出的 PENDING 确认单（走生产 API）
# ===========================================================================
root = make_root()
proj = os.path.join(root, "proj")
os.makedirs(proj, exist_ok=True)
io.open(os.path.join(proj, "requirements.txt"), "w", encoding="utf-8").write("mypkg\n")

st = ResolutionStore(root)
plan = dict(PLAN)
plan["target"] = {"ecosystem": "python", "name": "mypkg", "root": proj}
req, code = C.make_request(plan, None, session_id="p1a", fingerprint="PYTHON_DEP|mypkg")
rid = st.repairs.create_confirmation(req)
st.close()
check("D0 前置：正常开出一张 PENDING 确认单（走生产 API）",
      rid == "req-1" and q1(root, "SELECT status FROM repair_attempts WHERE id=1")["status"] == "pending",
      "rid=%s" % rid)

# ===========================================================================
# D1 合法行 → (req, OK)      D5 旧入口行为不变
# ===========================================================================
st = ResolutionStore(root)
got_ex = get_ex(st, rid)
got_old = st.repairs.get_confirmation(rid)
st.close()
check("D1 get_confirmation_ex(合法) → (req, OK)",
      isinstance(got_ex, tuple) and got_ex[1] == C.CODE_OK and got_ex[0] is not None
      and got_ex[0].request_id == rid,
      "got=%r" % (got_ex if not isinstance(got_ex, tuple) else (got_ex[0], got_ex[1]),))
check("D5 get_confirmation(合法) 旧入口不变（仍是 req 对象）",
      got_old is not None and got_old.request_id == rid)
check("D6 from_blob(合法 status) 不变 → 返回对象",
      C.from_blob(got_old.to_blob_text(), 1, "2026-01-01T00:00:00", "pending") is not None)

# ===========================================================================
# D2 非法 status → UNKNOWN_STATUS
# ===========================================================================
raw_sql(root, "UPDATE repair_attempts SET status='weird' WHERE id=1")
st = ResolutionStore(root)
ex_unknown = get_ex(st, rid)
old_unknown = st.repairs.get_confirmation(rid)
lists = len(st.repairs.confirmations())
st.close()
check("D2 非法 status → (None, UNKNOWN_STATUS)（不再报 NOT_FOUND）",
      isinstance(ex_unknown, tuple) and ex_unknown[0] is None
      and ex_unknown[1] == C.CODE_UNKNOWN_STATUS,
      "got=%r" % (ex_unknown,))
check("D5b get_confirmation(非法 status) 旧入口**仍返回 None**（契约不变）",
      old_unknown is None)
check("D6b from_blob(非法 status) 仍返回 None（契约不变）",
      C.from_blob(q1(root, "SELECT notes FROM repair_attempts WHERE id=1")["notes"],
                  1, "2026-01-01T00:00:00", "weird") is None)
check("D10 相同调用下 confirmations() 仍跳过坏行（不整表崩）", lists == 0, "len=%s" % lists)

# ===========================================================================
# D7 / D8 / D9 CLI 路径
# ===========================================================================
c_run, o_run, e_run = run_cli(root, "run", rid, "--project-root", proj)
c_show, o_show, e_show = run_cli(root, "show", rid)
c_appr, o_appr, e_appr = run_cli(root, "approve", rid, "--project-root", proj, "--no-run")
blob_run = o_run + e_run
blob_show = o_show + e_show
blob_appr = o_appr + e_appr

check("D7a CLI `run` 报 UNKNOWN_STATUS（而非 NOT_FOUND）",
      c_run == 2 and C.CODE_UNKNOWN_STATUS in blob_run and C.CODE_NOT_FOUND not in blob_run,
      "rc=%s out=%r err=%r" % (c_run, o_run[:160], e_run[:160]))
check("D7b CLI `show` 报 UNKNOWN_STATUS（而非 NOT_FOUND）",
      c_show == 2 and C.CODE_UNKNOWN_STATUS in blob_show and C.CODE_NOT_FOUND not in blob_show,
      "rc=%s out=%r err=%r" % (c_show, o_show[:160], e_show[:160]))
check("D7c CLI `approve` 报 UNKNOWN_STATUS（而非 NOT_FOUND）",
      c_appr == 2 and C.CODE_UNKNOWN_STATUS in blob_appr and C.CODE_NOT_FOUND not in blob_appr,
      "rc=%s out=%r err=%r" % (c_appr, o_appr[:160], e_appr[:160]))

res_n = q1(root, "SELECT COUNT(*) n FROM repair_results")["n"]
status_now = q1(root, "SELECT status FROM repair_attempts WHERE id=1")["status"]
check("D8 fail-closed 不变：未产生任何执行结果（repair_results = 0）", res_n == 0, "n=%s" % res_n)
check("D9 诊断只读：status 未被改写（仍是 weird，不静默自愈）", status_now == "weird",
      "status=%s" % status_now)

# ===========================================================================
# D3 blob 结构非法 → MALFORMED（与 UNKNOWN_STATUS 可区分）
# ===========================================================================
raw_sql(root, "UPDATE repair_attempts SET status='pending', notes='{ 这不是 JSON' WHERE id=1")
st = ResolutionStore(root)
ex_mal = get_ex(st, rid)
st.close()
c_mal, o_mal, e_mal = run_cli(root, "run", rid, "--project-root", proj)
blob_mal = o_mal + e_mal
check("D3 blob 不可解析 → (None, MALFORMED)",
      isinstance(ex_mal, tuple) and ex_mal[0] is None and ex_mal[1] == C.CODE_MALFORMED,
      "got=%r" % (ex_mal,))
check("D7d CLI 对 MALFORMED 也报 MALFORMED（不报 NOT_FOUND）",
      c_mal == 2 and C.CODE_MALFORMED in blob_mal and C.CODE_NOT_FOUND not in blob_mal,
      "rc=%s out=%r" % (c_mal, o_mal[:160]))

# 版本不符也归 MALFORMED（既有判定口径不变，只是分类可见）
st = ResolutionStore(root)
try:
    st.conn.execute("UPDATE repair_attempts SET notes=? WHERE id=1",
                    (json.dumps({"v": "旧的版本", "repair_plan_id": "p", "reason": "r",
                                 "plan": {"plan_id": "p"}}),))
    st.conn.commit()
    ex_ver = get_ex(st, rid)
except Exception as ex:
    ex_ver = "EXC:%s" % ex
st.close()
check("D3b 版本不符 → MALFORMED（同一出口，分类可见）",
      isinstance(ex_ver, tuple) and ex_ver[1] == C.CODE_MALFORMED, "got=%r" % (ex_ver,))

# ===========================================================================
# D4 回归：不存在的行 / 非法 request_id 仍是 NOT_FOUND
# ===========================================================================
st = ResolutionStore(root)
ex_missing = get_ex(st, "req-999")
ex_badid = get_ex(st, "not-a-request-id")
st.close()
c14a, o14a, e14a = run_cli(root, "show", "req-999")
c14b, o14b, e14b = run_cli(root, "approve", "not-a-request-id")
check("D4a 行不存在 → (None, NOT_FOUND)",
      ex_missing == (None, C.CODE_NOT_FOUND), "got=%r" % (ex_missing,))
check("D4b request_id 非法 → (None, NOT_FOUND)",
      ex_badid == (None, C.CODE_NOT_FOUND), "got=%r" % (ex_badid,))
check("D4c CLI：不存在的 / 非法的 request_id 仍 exit 2 + NOT_FOUND（回归）",
      c14a == 2 and C.CODE_NOT_FOUND in (o14a + e14a)
      and c14b == 2 and C.CODE_NOT_FOUND in (o14b + e14b),
      "%s/%s" % (c14a, c14b))

# ===========================================================================
# D10b 非法 status 不连累其它合法请求（逐行诊断）
# ===========================================================================
plan2 = dict(PLAN)
plan2["plan_id"] = "plan-p1a-second"
plan2["target"] = {"ecosystem": "python", "name": "mypkg", "root": proj}
st = ResolutionStore(root)
good_req, _ = C.make_request(plan2, None, session_id="p1a", fingerprint="PYTHON_DEP|mypkg2")
rid2 = st.repairs.create_confirmation(good_req)
st.close()
# 把 req-1 改成非法 status，req-2 保持合法
raw_sql(root, "UPDATE repair_attempts SET status='weird', notes=? WHERE id=1",
        (json.dumps({"v": C.CONFIRMATION_VERSION, "repair_plan_id": "plan-p1a-illegal-status",
                     "reason": "r", "plan": plan}),))
st = ResolutionStore(root)
a1 = get_ex(st, rid)
a2 = get_ex(st, rid2)
st.close()
check("D10b 坏行与好行并存：坏行 UNKNOWN_STATUS、好行 OK（不整表失败）",
      a1 == (None, C.CODE_UNKNOWN_STATUS) and isinstance(a2, tuple)
      and a2[1] == C.CODE_OK and a2[0].request_id == rid2,
      "bad=%r good=%r" % (a1, (a2[1] if isinstance(a2, tuple) else a2),))

# ===========================================================================
for d in TMPDIRS:
    shutil.rmtree(d, ignore_errors=True)

n = sum(1 for _, ok, _ in results if ok)
print("\n===== %d/%d PASS =====" % (n, len(results)))
sys.exit(0 if n == len(results) else 1)
