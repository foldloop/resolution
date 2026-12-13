#!/usr/bin/env python3
"""Step 5H-R2 测试：确认闸（core/confirmation.py + pipeline.execute_approved_plan
+ adapters/codex/hook.py 开单 + confirm.py CLI）。

覆盖 R1–R17：
  R1  纯状态模型：生成 / 转移 / 终态 / 超时 / blob 往返 / 非法 blob
  R2  **Case 1**：AUTO_FIX → PENDING，**Executor 调用次数 = 0**
  R3  **Case 2**：AUTO_FIX → APPROVED → 真的执行 → VERIFIED
  R4  **Case 3**：AUTO_FIX → REJECTED → 拒绝执行，**Executor 调用次数 = 0**
  R5  PENDING 不能执行（未批准）
  R6  超时的 PENDING 既不能批准、也不能执行 → EXPIRED
  R7  终态不可逆：重复批准 / 批准后再拒绝 一律 NOT_PENDING
  R8  `execute_approved_plan(confirmed=False)` 仍不执行（确认判据没被绕开）
  R9  批准后仍受 5F 全量校验：篡改的计划 → PLAN_TAMPERED 且零调用
  R10 幂等：同一 plan_id 重复触发不重复开单
  R11 Hook 源码不含 confirmed=True / 不构造 ExecEnv·VerifyEnv
  R12 Hook 只开 PENDING —— 绝不自己批准
  R13 CLI 路径：reject 后 run 仍被拒（终局）
  R14 CLI：非法 / 不存在的 request_id → NOT_FOUND
  R15 confirm.py 不引入第三方依赖
  R16 CLI 审计日志落盘，且不含 raw 事件内容
  R17 一份计划**最多执行一次**：已执行过的 request 再 run → 拒绝且零子进程
  R18 跨进程互斥：另一个进程正在执行同一份计划时，run → 拒绝且零执行
      R18d 锁文件打不开（瞬时 PermissionError）→ 拒绝执行（fail-closed，不放行）
      R18e 「已经执行过」终局闸读失败 → 无法证明未执行 → 拒绝执行
  R19 同 plan 并发开单竞态：schema v3 唯一索引兜底 → 复用先到者、绝不重复开单

核心手段：以 spy 替换 `subprocess.run`；hook 与 CLI 走真实子进程 + 隔离数据根（RESOLUTION_ROOT）。
"""

import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from contextlib import contextmanager, redirect_stderr, redirect_stdout

HERE = os.path.dirname(os.path.abspath(__file__))
CODE_ROOT = os.path.abspath(os.path.join(HERE, ".."))
sys.path.insert(0, CODE_ROOT)

from core import confirmation as C  # noqa: E402
from core.diagnosis import diagnose  # noqa: E402
from core.decision import decide  # noqa: E402
from core.fingerprint import analyze  # noqa: E402
from core.pipeline import HOOK_CONFIRMED, execute_approved_plan  # noqa: E402
from core.repair_plan import build_plan  # noqa: E402
from core.store import ResolutionStore  # noqa: E402

import requests  # noqa: E402

results = []


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f"  | {detail}" if detail and not ok else ""))


TMPDIRS = []
PY = sys.executable
HOOK = os.path.join(CODE_ROOT, "adapters", "codex", "hook.py")
CONFIRM = os.path.join(CODE_ROOT, "confirm.py")


def _mkdir(prefix="rslv-r2-"):
    d = tempfile.mkdtemp(prefix=prefix)
    TMPDIRS.append(d)
    return d


# ---------------------------------------------------------------------------
# spy
# ---------------------------------------------------------------------------

class Spy:
    def __init__(self, handler=None):
        self.calls = []
        self._handler = handler

    def __call__(self, argv, **kwargs):
        self.calls.append((list(argv), dict(kwargs)))
        if self._handler is None:
            return subprocess.CompletedProcess(list(argv), 0, stdout=b"", stderr=b"")
        return self._handler(len(self.calls) - 1, list(argv), dict(kwargs))

    @property
    def n(self):
        return len(self.calls)


@contextmanager
def spy(handler=None):
    s = Spy(handler)
    original = subprocess.run
    subprocess.run = s
    try:
        yield s
    finally:
        subprocess.run = original


def _is_verify_call(argv):
    return any("importlib" in str(a) or "require.resolve" in str(a) for a in argv)


# ---------------------------------------------------------------------------
# 语料与环境
# ---------------------------------------------------------------------------

PY_FAIL = ("Traceback (most recent call last):\n  File \"app.py\", line 1, in <module>\n"
           "    import requests\nModuleNotFoundError: No module named 'requests'\n")
NOT_FAIL = "hi\n"
REQ_VER = requests.__version__


def make_root():
    root = _mkdir()
    for sub in ("data/experiences", "data/failures", "data/events", "runtime"):
        os.makedirs(os.path.join(root, sub), exist_ok=True)
    shutil.copy(os.path.join(CODE_ROOT, "data", "experiences", "builtin.jsonl"),
                os.path.join(root, "data", "experiences", "builtin.jsonl"))
    io.open(os.path.join(root, "data", "experiences", "local.jsonl"), "w").close()
    proj = os.path.join(root, "proj")
    os.makedirs(proj, exist_ok=True)
    io.open(os.path.join(proj, "requirements.txt"), "w", encoding="utf-8").write(
        "requests==%s\n" % REQ_VER)
    return root, proj


def seed_policy(store):
    """经正式写入 API 放一条声明 auto_fix_candidate 的 local 经验。"""
    return store.experiences.create_local({
        "category": "dependency", "title": "已声明依赖未安装",
        "common_causes": ["未安装"], "checks": ["确认声明"], "hints": ["只修已声明依赖"],
        "repair_policy": {"mode": "auto_fix_candidate",
                          "required_preconditions": ["目标依赖已在声明文件中存在"]}})


def analysis_of(resp):
    return analyze("Bash", {"command": "python app.py"}, resp)


def event_of(proj, resp=PY_FAIL):
    return {
        "session_id": "r2-t", "turn_id": "t1", "tool_use_id": "u1",
        "transcript_path": os.path.join(proj, "rollout.jsonl"), "cwd": proj,
        "hook_event_name": "PostToolUse", "model": "gpt-5.6-sol",
        "permission_mode": "bypassPermissions", "tool_name": "Bash",
        "tool_input": {"command": "python app.py"}, "tool_response": resp,
    }


def run_hook(root, proj, resp=PY_FAIL, mode="inject"):
    env = {**os.environ, "RESOLUTION_ROOT": root, "PYTHONDONTWRITEBYTECODE": "1"}
    r = subprocess.run([PY, "-B", HOOK, mode], input=json.dumps(event_of(proj, resp)).encode("utf-8"),
                       capture_output=True, env=env, cwd=CODE_ROOT, timeout=180)
    return r.returncode, r.stdout.decode("utf-8", "replace")


def run_cli(root, *argv):
    env = {**os.environ, "RESOLUTION_ROOT": root, "PYTHONDONTWRITEBYTECODE": "1"}
    r = subprocess.run([PY, "-B", CONFIRM] + list(argv), capture_output=True,
                       env=env, cwd=CODE_ROOT, timeout=300)
    return (r.returncode, r.stdout.decode("utf-8", "replace"), r.stderr.decode("utf-8", "replace"))


def pipeline_rows(root):
    p = os.path.join(root, "runtime", "hook.log")
    if not os.path.isfile(p):
        return []
    return [json.loads(l) for l in io.open(p, encoding="utf-8", errors="replace")
            if l.strip() and json.loads(l).get("kind") == "pipeline"]


def build_chain(store):
    """真实 5C→5D→5E，返回 (decision, plan_obj, plan_dict)。"""
    from dataclasses import asdict
    inf = analysis_of(PY_FAIL)
    exp = store.matcher.match_one("PYTHON_DEP")
    dec = decide(diagnose(inf, context={"project_root": "x"}), experience=exp, context=None)
    po = build_plan(dec)
    plan = po.plan if po.plan is not None else None
    return dec, plan, (json.loads(json.dumps(asdict(plan), ensure_ascii=False, default=str))
                       if plan is not None else None)


# ===========================================================================
# R1 纯状态模型
# ===========================================================================
root0, proj0 = make_root()
st0 = ResolutionStore(root0)
seed_policy(st0)
dec0, plan0, plan_dict0 = build_chain(st0)

req0, code0 = C.make_request(plan0, dec0, session_id="s", fingerprint="fp")
check("R1a make_request 生成 PENDING，且带计划快照 / plan_id / 溯源 id",
      code0 is None and req0.status == C.STATUS_PENDING and req0.has_plan
      and req0.repair_plan_id == plan0.plan_id and req0.experience_id is not None
      and req0.reason == C.REASON_AUTO_FIX_PLAN_READY,
      f"{code0}/{getattr(req0, 'status', None)}")

rid0 = st0.repairs.create_confirmation(req0)
req0 = st0.repairs.get_confirmation(rid0)
check("R1b 落库 → 读回逐字段一致（blob 往返不丢信息）",
      rid0 == "req-1" and req0.repair_plan_id == plan0.plan_id
      and req0.has_plan and req0.plan.get("plan_version") == plan0.plan_version,
      f"rid={rid0}")

ap0, c_ap = C.approve(req0)
check("R1c approve 只改状态（PENDING → APPROVED），不产生任何执行",
      c_ap == C.CODE_OK and ap0.status == C.STATUS_APPROVED and req0.status == C.STATUS_PENDING,
      f"{c_ap}")
check("R1d 终态不可逆：已 APPROVED 再 reject → NOT_PENDING",
      C.reject(ap0)[1] == C.CODE_NOT_PENDING and C.approve(ap0)[1] == C.CODE_NOT_PENDING)

rj0, c_rj = C.reject(req0)
check("R1e PENDING 可 reject；已 REJECTED 再 approve → NOT_PENDING",
      c_rj == C.CODE_OK and rj0.status == C.STATUS_REJECTED
      and C.approve(rj0)[1] == C.CODE_NOT_PENDING)

stale = C.ConfirmationRequest(request_id="req-x", repair_plan_id="rp-x", reason="r",
                              created_at="2000-01-01T00:00:00", status=C.STATUS_PENDING,
                              plan={"plan_id": "rp-x"})
check("R1f 超时判定：陈旧 PENDING → effective_status=EXPIRED，且不能再被批准",
      stale.effective_status() == C.STATUS_EXPIRED
      and C.approve(stale)[1] == C.CODE_EXPIRED
      and C.runnable(stale)[1] == C.CODE_NOT_APPROVED)

check("R1g 时间戳不可解析 → 视为已过期（fail-closed，不放行'不知道何时提的'授权）",
      C.is_expired("not-a-time") is True and C.is_expired("") is True)

check("R1h 非法 blob 一律拒收：坏 JSON / 缺键 / 多未知键 / 版本不符 / plan 非 dict",
      C.from_blob("{oops", 1, "t", C.STATUS_PENDING) is None
      and C.from_blob(json.dumps({"v": C.CONFIRMATION_VERSION, "repair_plan_id": "a", "reason": "r"}),
                      1, "t", C.STATUS_PENDING) is None
      and C.from_blob(json.dumps({"v": C.CONFIRMATION_VERSION, "repair_plan_id": "a", "reason": "r",
                                  "plan": {"x": 1}, "evil": 1}), 1, "t", C.STATUS_PENDING) is None
      and C.from_blob(json.dumps({"v": "9.9", "repair_plan_id": "a", "reason": "r", "plan": {"x": 1}}),
                      1, "t", C.STATUS_PENDING) is None
      and C.from_blob(json.dumps({"v": C.CONFIRMATION_VERSION, "repair_plan_id": "a", "reason": "r",
                                  "plan": "not-a-dict"}), 1, "t", C.STATUS_PENDING) is None)

check("R1i 状态值不在值域内的记录 → 记录非法；runnable 亦拒",
      C.from_blob(json.dumps({"v": C.CONFIRMATION_VERSION, "repair_plan_id": "a", "reason": "r",
                              "plan": {"x": 1}}), 1, "t", "bogus") is None)

check("R1j HOOK_CONFIRMED 仍恒为 False（本步没有偷偷打开接线层的确认开关）",
      HOOK_CONFIRMED is False)

st0.close()

# ===========================================================================
# R2 Case 1：AUTO_FIX → PENDING，Executor 调用次数 = 0
# ===========================================================================
root1, proj1 = make_root()
st1 = ResolutionStore(root1)
seed_policy(st1)

with spy() as s2:
    from core import pipeline as P
    inf1 = analysis_of(PY_FAIL)
    pres = P.advance_from_hook(inf1, context={"project_root": proj1},
                               experience=st1.matcher.match_one("PYTHON_DEP"), history=None)

check("R2a Case1：AUTO_FIX 且计划 READY → 停在 HUMAN_CONFIRMATION_REQUIRED，"
      "**Executor 调用次数 = 0**",
      pres.decision_code == "AUTO_FIX" and pres.plan_status == "READY"
      and pres.stopped_reason == "HUMAN_CONFIRMATION_REQUIRED"
      and pres.awaiting_confirmation and pres.execution is None and s2.n == 0,
      f"{pres.decision_code}/{pres.stopped_reason}/n={s2.n}")
st1.close()

rc1, out1 = run_hook(root1, proj1)
rows1 = pipeline_rows(root1)
rid1 = rows1[-1].get("confirmation_request_id") if rows1 else None
st1 = ResolutionStore(root1)
req1 = st1.repairs.get_confirmation(rid1)
check("R2b Case1（真实 Hook 进程）：hook.log 记下 request_id，落库为 PENDING，零执行记录",
      rc1 == 0 and rid1 and req1 is not None and req1.status == C.STATUS_PENDING
      and not st1.repairs.results_of(rid1)
      and rows1[-1].get("stopped_reason") == "HUMAN_CONFIRMATION_REQUIRED",
      f"rc={rc1} rid={rid1} status={req1.status if req1 else None}")

# ===========================================================================
# R3 Case 2：AUTO_FIX → APPROVED → 执行 → VERIFIED
# ===========================================================================
ap1, c1 = C.approve(req1)
st1.repairs.set_confirmation_status(rid1, ap1.status)
ok1, rc1b = C.runnable(st1.repairs.get_confirmation(rid1))
check("R3a approve 落库后 runnable == True（APPROVED 且带计划）",
      c1 == C.CODE_OK and ok1 and rc1b == C.CODE_OK)

with spy() as s3:
    res3 = execute_approved_plan(req1.plan, confirmed=True,
                                 execution_env={"project_root": proj1, "confirmed": True,
                                                "python_path": PY},
                                 verify_env={"project_root": proj1, "python_path": PY})
check("R3b Case2：APPROVED → 真的执行（5F）+ 验证（5G）→ VERIFIED，且子进程调用 > 0",
      res3.stopped_reason == "VERIFIED" and res3.executed
      and res3.verification_status == "VERIFIED"
      and s3.n >= 2 and sum(1 for a, _ in s3.calls if _is_verify_call(a)) == 1,
      f"{res3.stopped_reason}/n={s3.n}/v={res3.verification_status}")

st1.repairs.add_result(rid1, res3.stopped_reason,
                       detail={"execution_status": res3.execution.status})
check("R3c 执行结果落库到 repair_results（status 仍为 approved —— 不被结果改写）",
      st1.repairs.get_confirmation(rid1).status == C.STATUS_APPROVED
      and len(st1.repairs.results_of(rid1)) == 1)

# ===========================================================================
# R4 Case 3：AUTO_FIX → REJECTED → 拒绝执行，Executor 调用次数 = 0
# ===========================================================================
root2, proj2 = make_root()
st2 = ResolutionStore(root2)
seed_policy(st2)
run_hook(root2, proj2)
rows2 = pipeline_rows(root2)
rid2 = rows2[-1].get("confirmation_request_id") if rows2 else None
st2.close()

st2 = ResolutionStore(root2)
req2 = st2.repairs.get_confirmation(rid2)
rj2, c2 = C.reject(req2)
st2.repairs.set_confirmation_status(rid2, rj2.status)

# confirm.py 在 **import 时**就从 RESOLUTION_ROOT 推导审计日志路径（与 hook.py 同款）。
# 测试进程里必须先把它指到隔离目录再 import —— 否则进程内调用会把审计行写进**真实工作区**的
# runtime/confirm.log（本文件曾经真的污染过一次，被 git status 抓到）。
_AUDIT_ROOT = _mkdir("rslv-r2-audit-")
os.environ["RESOLUTION_ROOT"] = _AUDIT_ROOT
import confirm as confirm_cli  # noqa: E402  (CLI 本体的真实执行路径，用于精确断言"零调用")

check("R0 测试自身的隔离前提：进程内 import confirm 后，其审计日志落在临时目录而非工作区",
      os.path.abspath(confirm_cli.AUDIT_LOG).startswith(os.path.abspath(_AUDIT_ROOT))
      and not os.path.abspath(confirm_cli.AUDIT_LOG).startswith(os.path.abspath(CODE_ROOT)),
      confirm_cli.AUDIT_LOG)

# R0b/R0c：工作区的**运行时产物**必须被忽略、且不得被跟踪。
#
# 承同一个真实事故（见上）："运行时产物把 git status 弄脏" 这一**发布卫生**问题
# 不只发生在 confirm.log 上 —— `hook.log` / `context-cache.json` / `injected-state.jsonl`
# 同目录、同性质。官方安装形态（`git clone && cli.py init`，DATA_ROOT = CODE_ROOT）下，
# 用户跑**一次** Hook 就会：`M runtime/hook.log`（被跟踪的文件被改写）+ 两个未忽略的新文件。
# 这不是功能缺陷，但它让"发布产物"里混进了运行时数据，且每个用户的仓库开箱即脏。
_RUNTIME_ARTIFACTS = (
    "runtime/hook.log",
    "runtime/confirm.log",
    "runtime/context-cache.json",
    "runtime/injected-state.jsonl",
)
_GITIGNORE = os.path.join(CODE_ROOT, ".gitignore")


def _git(args, rel):
    """在 CODE_ROOT 上跑一条只读 git 命令；git 不可用 → 返回 None（调用方退化处理）。"""
    try:
        r = subprocess.run(["git"] + args + [rel], cwd=CODE_ROOT,
                           capture_output=True, timeout=60)
    except Exception:
        return None
    if r.returncode in (0, 1):
        return r.returncode == 0
    return None


def _is_ignored(rel):
    res = _git(["check-ignore", "-q", "--"], rel)
    if res is not None:
        return res
    # 退化路径：git 不可用时只看 .gitignore 规则（目录规则 + glob）
    import fnmatch
    if not os.path.exists(_GITIGNORE):
        return False
    for line in open(_GITIGNORE, encoding="utf-8"):
        pat = line.strip()
        if not pat or pat.startswith("#"):
            continue
        if pat.endswith("/") and (rel == pat[:-1] or rel.startswith(pat)):
            return True
        if fnmatch.fnmatch(rel, pat) or fnmatch.fnmatch(os.path.basename(rel), pat):
            return True
    return False


def _is_tracked(rel):
    res = _git(["ls-files", "--error-unmatch", "--"], rel)
    return bool(res)  # None（git 不可用）按"未跟踪"处理，不误报


_not_ignored = [p for p in _RUNTIME_ARTIFACTS if not _is_ignored(p)]
check("R0b 工作区运行时产物都被 .gitignore 覆盖（跑一次 Hook 不得弄脏用户仓库）",
      not _not_ignored, f"未被忽略: {_not_ignored}")

_tracked = [p for p in _RUNTIME_ARTIFACTS if _is_tracked(p)]
check("R0c 工作区运行时产物都未被 git 跟踪（发布产物里不得混入运行时数据）",
      not _tracked, f"仍被跟踪: {_tracked}")

with spy() as s4, redirect_stdout(io.StringIO()):
    rc4 = confirm_cli._execute(st2, st2.repairs.get_confirmation(rid2), proj2, PY)
ok_r, code_r = C.runnable(st2.repairs.get_confirmation(rid2))
check("R4 Case3：REJECTED → CLI 执行路径直接拒绝，**Executor 调用次数 = 0**，零执行记录",
      c2 == C.CODE_OK and rc4 == 2 and s4.n == 0 and ok_r is False
      and code_r == C.CODE_NOT_APPROVED and not st2.repairs.results_of(rid2),
      f"exit={rc4}/n={s4.n}/{code_r}")

c4, o4, e4 = run_cli(root2, "run", rid2, "--project-root", proj2)   # M7 P1-2: 读 stdout+stderr
check("R4b CLI 子进程形态对 REJECTED 请求执行 → exit 2 + NOT_APPROVED，零执行记录",
      c4 == 2 and "NOT_APPROVED" in (o4 + e4) and not st2.repairs.results_of(rid2),
      f"exit={c4}")
st2.close()

# ===========================================================================
# R5 / R6 / R7：未批准 / 超时 / 终态
# ===========================================================================
root3, proj3 = make_root()
st3 = ResolutionStore(root3)
seed_policy(st3)
run_hook(root3, proj3)
rows3 = pipeline_rows(root3)
rid3 = rows3[-1].get("confirmation_request_id") if rows3 else None

with spy() as s5, redirect_stdout(io.StringIO()):
    rc5 = confirm_cli._execute(st3, st3.repairs.get_confirmation(rid3), proj3, PY)
c5, o5, e5 = run_cli(root3, "run", rid3, "--project-root", proj3)   # M7 P1-2: 读 stdout+stderr
check("R5 PENDING 未批准 → CLI 执行路径拒绝，**Executor 调用次数 = 0**（子进程形态同样 exit 2）",
      rc5 == 2 and s5.n == 0 and c5 == 2 and "NOT_APPROVED" in (o5 + e5)
      and not st3.repairs.results_of(rid3),
      f"inproc={rc5}/n={s5.n}/cli={c5}")

req3 = st3.repairs.get_confirmation(rid3)
stale_req = C.ConfirmationRequest(request_id=req3.request_id,
                                  repair_plan_id=req3.repair_plan_id, reason=req3.reason,
                                  created_at="2000-01-01T00:00:00", status=C.STATUS_PENDING,
                                  plan=req3.plan)
care, c6 = C.approve(stale_req)
ok6, rc6 = C.runnable(stale_req)
check("R6 超时 PENDING：既不能批准（EXPIRED），也不能执行（未 APPROVED）",
      care is None and c6 == C.CODE_EXPIRED and not ok6
      and rc6 in (C.CODE_NOT_APPROVED, C.CODE_EXPIRED),
      f"{c6}/{rc6}")

ap3, _ = C.approve(req3)
st3.repairs.set_confirmation_status(rid3, ap3.status)
g3 = st3.repairs.get_confirmation(rid3)
check("R7 终态不可逆：重复批准 / 批准后再拒绝 一律 NOT_PENDING",
      C.approve(g3)[1] == C.CODE_NOT_PENDING and C.reject(g3)[1] == C.CODE_NOT_PENDING)
st3.close()

# ===========================================================================
# R8 / R9：确认判据没被绕开；批准后仍受 5F 全量校验
# ===========================================================================
with spy() as s8:
    r8 = execute_approved_plan(plan_dict0, confirmed=False,
                               execution_env={"project_root": proj0, "confirmed": True,
                                              "python_path": PY})
check("R8 execute_approved_plan(confirmed=False) → HUMAN_CONFIRMATION_REQUIRED，零调用"
      "（'已批准'这件事由 CLI 判定后显式传参，pipeline 不会自己推断）",
      r8.stopped_reason == "HUMAN_CONFIRMATION_REQUIRED" and s8.n == 0, f"n={s8.n}")

ENV9 = {"project_root": proj0, "confirmed": True, "python_path": PY}
tamper_cases = [
    ("改 plan_id", lambda p: p.update(plan_id="rp-tampered")),
    ("加未知字段", lambda p: p.update(evil=1)),
    ("改 action kind", lambda p: p["actions"][0].update(kind="SHELL_RUN")),
]
bad_reasons = []
for label, mutate in tamper_cases:
    p = json.loads(json.dumps(plan_dict0))
    mutate(p)
    with spy() as sx:
        rx = execute_approved_plan(p, confirmed=True, execution_env=ENV9)
    fr = getattr(rx.execution, "failure_reason", None) if rx.execution else None
    bad_reasons.append((label, fr, sx.n))
check("R9 批准后仍受 5F 全量 fail-closed 校验：篡改的计划一律 PLAN_TAMPERED 且**零子进程调用**",
      all(fr == "PLAN_TAMPERED" and n == 0 for _, fr, n in bad_reasons),
      f"{bad_reasons}")

p_del = json.loads(json.dumps(plan_dict0))
p_del.pop("verification")
with spy() as s9b:
    r9b = execute_approved_plan(p_del, confirmed=True, execution_env=ENV9)
check("R9b 缺字段的计划 → PLAN_MALFORMED 且零调用",
      getattr(r9b.execution, "failure_reason", None) == "PLAN_MALFORMED" and s9b.n == 0)

# ===========================================================================
# R10 幂等：同一 plan_id 重复触发不重复开单
# ===========================================================================
root4, proj4 = make_root()
st4 = ResolutionStore(root4)
seed_policy(st4)
for _ in range(3):
    run_hook(root4, proj4)
ids4 = {r.get("confirmation_request_id") for r in pipeline_rows(root4)}
rows4 = st4.repairs.confirmations()
check("R10 同一失败重复触发 3 次 → 只开 1 张单（plan_id 是幂等键）",
      len(rows4) == 1 and len(ids4) == 1, f"rows={len(rows4)} ids={sorted(ids4)}")
st4.close()

# ===========================================================================
# R11 / R12：Hook 边界
# ===========================================================================
# V2-C2：接线层已搬到 adapters/wiring.py ⇒ 扫描范围必须是**整个适配层**
# （只扫 hook.py 会在代码搬家后变成永真断言、静默失效）。
src = ""
for _dp, _dn, _fn in os.walk(os.path.join(CODE_ROOT, "adapters")):
    for _f in sorted(_fn):
        if _f.endswith(".py"):
            with open(os.path.join(_dp, _f), encoding="utf-8") as _fh:
                src += _fh.read()
check("R11 适配层源码仍不含 confirmed=True，也不构造 ExecEnv / VerifyEnv",
      "confirmed=True" not in src and "confirmed = True" not in src
      and "execution_env" not in src and "verify_env" not in src)

root5, proj5 = make_root()
st5 = ResolutionStore(root5)
seed_policy(st5)
run_hook(root5, proj5)
st5b = ResolutionStore(root5)
all5 = st5b.repairs.confirmations()
check("R12 Hook 只开 PENDING —— 绝不自己批准（approve / run 只存在于 confirm.py）",
      len(all5) == 1 and all5[0].status == C.STATUS_PENDING
      and "runnable(" not in src and "confirmation.approve" not in src
      and not st5b.repairs.results_of(all5[0].request_id))
st5b.close()
st5.close()

# ===========================================================================
# R13 / R14：CLI 路径
# ===========================================================================
root6, proj6 = make_root()
st6 = ResolutionStore(root6)
seed_policy(st6)
run_hook(root6, proj6)
rid6 = pipeline_rows(root6)[-1].get("confirmation_request_id")
c13, o13, _ = run_cli(root6, "reject", rid6)
c13b, o13b, e13b = run_cli(root6, "run", rid6, "--project-root", proj6)  # M7 P1-2: 读 stdout+stderr
st6b = ResolutionStore(root6)
check("R13 CLI：reject → REJECTED；随后 run 仍被拒（拒绝是终局，Executor 调用次数 = 0）",
      c13 == 0 and "REJECTED" in o13 and c13b == 2 and "NOT_APPROVED" in (o13b + e13b)
      and not st6b.repairs.results_of(rid6))
st6b.close()
st6.close()

c14a, o14a, e14a = run_cli(root6, "show", "req-999")   # M7 P1-2: 读 stdout+stderr
c14b, o14b, e14b = run_cli(root6, "approve", "not-a-request-id")  # M7 P1-2
check("R14 CLI：不存在的 / 非法的 request_id → exit 2 + NOT_FOUND",
      c14a == 2 and "NOT_FOUND" in (o14a + e14a) and c14b == 2 and "NOT_FOUND" in (o14b + e14b),
      f"{c14a}/{c14b}")

# ===========================================================================
# R15 / R16：CLI 依赖与审计日志
# ===========================================================================
csrc = io.open(CONFIRM, encoding="utf-8").read()
imports = set(re.findall(r"^\s*(?:from|import)\s+([a-zA-Z_][\w]*)", csrc, re.M))
# contextlib / msvcrt / fcntl 都是标准库：R17/R18 的执行互斥用它做跨进程咨询锁
stdlib = {"argparse", "contextlib", "fcntl", "json", "msvcrt", "os", "sys", "time"}
local = {"core"}
check("R15 confirm.py 只用标准库 + 项目内模块（无第三方依赖）",
      imports <= (stdlib | local), f"imports={sorted(imports)}")
root7, proj7 = make_root()
st7 = ResolutionStore(root7)
seed_policy(st7)
run_hook(root7, proj7)
rid7 = pipeline_rows(root7)[-1].get("confirmation_request_id")
run_cli(root7, "run", rid7, "--project-root", proj7)      # 未批准 → refuse
run_cli(root7, "approve", rid7, "--no-run")
run_cli(root7, "reject", rid7)                            # 已批准 → NOT_PENDING
alog = os.path.join(root7, "runtime", "confirm.log")
lines7 = [json.loads(l) for l in io.open(alog, encoding="utf-8") if l.strip()] \
    if os.path.isfile(alog) else []
kinds7 = [x.get("action") for x in lines7]
check("R16 CLI 每次裁决都写审计日志（confirm.log）："
      "未批准执行→refuse；批准→approve；已批准再拒绝→reject+refuse；只含标识与结论码",
      kinds7 == ["refuse", "approve", "reject", "refuse"]
      and all(set(x) <= {"at", "action", "request_id", "code", "detail", "from", "to", "plan_id",
                         "stopped_reason", "execution_status", "verification_status",
                         "learned_experience_id", "learning", "learning_code"}
              for x in lines7)
      and not any("traceback" in json.dumps(x).lower() for x in lines7),
      f"kinds={kinds7}")
st7.close()

# ===========================================================================
# R17 一份计划最多执行一次
# ===========================================================================
root8, proj8 = make_root()
st8 = ResolutionStore(root8)
seed_policy(st8)
run_hook(root8, proj8)
rid8 = pipeline_rows(root8)[-1].get("confirmation_request_id")
ap8, _ = C.approve(st8.repairs.get_confirmation(rid8))
st8.repairs.set_confirmation_status(rid8, ap8.status)

# 第一次执行：用 spy 挡掉真实子进程，只观察"调用了几次子进程"
with spy() as s17a, redirect_stdout(io.StringIO()):
    rc17a = confirm_cli._execute(st8, st8.repairs.get_confirmation(rid8), proj8, PY)
n_first = s17a.n
res17a = st8.repairs.results_of(rid8)

# 第二次：同一个 request 再执行一次 —— 必须被拒绝，且**一次子进程都不许发**
# M7 P1-2：confirm 的拒绝信息改走 stderr ⇒ 这里必须**同时**捕获两个流。
# 只改"读哪个流"，断言判据（rc / 零子进程 / 结论码 / 行数）一字未动。
with spy() as s17b, redirect_stdout(io.StringIO()) as buf17, \
        redirect_stderr(io.StringIO()) as buf17e:
    rc17b = confirm_cli._execute(st8, st8.repairs.get_confirmation(rid8), proj8, PY)
out17 = buf17.getvalue() + buf17e.getvalue()
res17b = st8.repairs.results_of(rid8)

c17, o17, e17 = run_cli(root8, "run", rid8, "--project-root", proj8)  # M7 P1-2: 读 stdout+stderr
check("R17 ★一份计划最多执行一次：已执行过的 request 再 run → 拒绝、零子进程、零新结果行",
      n_first > 0 and rc17a == 0
      and rc17b == 2 and s17b.n == 0 and "ALREADY_EXECUTED" in out17
      and len(res17a) == 1 and len(res17b) == 1
      and c17 == 2 and "ALREADY_EXECUTED" in (o17 + e17),
      f"n1={n_first} rc1={rc17a} rc2={rc17b} n2={s17b.n} "
      f"rows={len(res17a)}->{len(res17b)} cli={c17}")
st8.close()

# ===========================================================================
# R18 跨进程互斥：另一个进程正在执行同一份计划 → 本进程拒绝执行
# ===========================================================================
root9, proj9 = make_root()
st9 = ResolutionStore(root9)
seed_policy(st9)
run_hook(root9, proj9)
rid9 = pipeline_rows(root9)[-1].get("confirmation_request_id")
ap9, _ = C.approve(st9.repairs.get_confirmation(rid9))
st9.repairs.set_confirmation_status(rid9, ap9.status)

# `confirm.py` 的互斥锁路径由**它自己的** DATA_ROOT 决定（import 时从 RESOLUTION_ROOT 读出）。
# 测试进程先把它指到 root9，于是"本进程持锁"与"子进程 run"争的就是同一把锁。
_data_root_backup = confirm_cli.DATA_ROOT
confirm_cli.DATA_ROOT = root9
try:
    with confirm_cli.execution_lock(rid9) as got_here:
        c18, o18, e18 = run_cli(root9, "run", rid9, "--project-root", proj9)  # M7 P1-2
    # 持锁方已经退出临界区 → 锁必须已被释放（咨询锁 + 显式解锁）
    with confirm_cli.execution_lock(rid9) as got_again:
        pass
finally:
    confirm_cli.DATA_ROOT = _data_root_backup

check("R18 ★跨进程互斥：另一进程正持锁时 run → 拒绝（ALREADY_RUNNING）、零执行结果",
      got_here and c18 == 2 and "ALREADY_RUNNING" in (o18 + e18)
      and not st9.repairs.results_of(rid9),
      f"here={got_here} rc={c18} rows={len(st9.repairs.results_of(rid9))} out={o18[:200]}")
check("R18b 持锁方退出后锁被释放（进程崩溃也不会留下死锁 —— 内核负责回收）",
      got_again is True)
alog9 = os.path.join(root9, "runtime", "confirm.log")
lines9 = [json.loads(l) for l in io.open(alog9, encoding="utf-8") if l.strip()] \
    if os.path.isfile(alog9) else []
check("R18c 这次拒绝也进了审计日志（action=refuse / code=ALREADY_RUNNING）",
      any(x.get("action") == "refuse" and x.get("code") == "ALREADY_RUNNING" for x in lines9),
      f"{[x.get('code') for x in lines9]}")

# R18d 锁文件**打不开**（PermissionError 等瞬时故障）→ 必须 fail-closed 拒绝执行，
#      而不是 fail-open 放行（M6 实测：并发下 open() 可抛 PermissionError，
#      旧代码 yield True 放行 → 两进程同时执行同一计划 = 9-10 双执行）。
#      注意必须在**本进程内**直调 _execute（monkeypatch 不会传给子进程）。
_orig_lock_path = confirm_cli._lock_path
_bad_dir = os.path.join(root9, "resolution.db")   # 把锁路径指进一个**已存在的文件**里
confirm_cli._lock_path = lambda rid: os.path.join(_bad_dir, "runtime", "exec-x.lock")
try:
    import contextlib as _cl2
    with _cl2.redirect_stdout(io.StringIO()) as _buf_d:
        c18d = confirm_cli._execute(st9, st9.repairs.get_confirmation(rid9),
                                    proj9, sys.executable)
        o18d = _buf_d.getvalue()
finally:
    confirm_cli._lock_path = _orig_lock_path
check("R18d 锁文件打不开 → 拒绝执行（fail-closed，绝不放行双执行）",
      c18d == 2 and not st9.repairs.results_of(rid9),
      f"rc={c18d} rows={len(st9.repairs.results_of(rid9))} out={o18d[:160]}")

# R18e 「已经执行过」终局闸的**读失败** → 无法证明未执行 → 拒绝（fail-closed）
class _BoomRepairs:
    def __init__(self, inner):
        self._inner = inner

    def __getattr__(self, k):
        return getattr(self._inner, k)

    def results_of(self, rid):
        raise RuntimeError("simulated store read failure")


class _BoomStore:
    def __init__(self, inner):
        self.repairs = _BoomRepairs(inner.repairs)


rows_before_e = len(st9.repairs.results_of(rid9))
with confirm_cli.execution_lock(rid9) as _got_e:
    assert _got_e
    rc_e, o_e = None, ""
    import contextlib as _cl
    with _cl.redirect_stdout(io.StringIO()) as _buf_e:
        try:
            rc_e = confirm_cli._execute_locked(_BoomStore(st9),
                                               st9.repairs.get_confirmation(rid9),
                                               proj9, sys.executable)
            o_e = _buf_e.getvalue()
        except Exception as ex:
            o_e = "RAISED %s: %s" % (type(ex).__name__, ex)
check("R18e 终局闸读失败 → 拒绝执行（fail-closed，不吞异常后照跑）",
      rc_e == 2 and len(st9.repairs.results_of(rid9)) == rows_before_e
      and "RAISED" not in o_e,
      f"rc={rc_e} rows={len(st9.repairs.results_of(rid9))} out={o_e[:160]}")
st9.close()

# ===========================================================================
# R19 同一 plan 的"先查后建"跨进程竞态：唯一索引兜底 → 复用先到者，绝不重复开单
# ===========================================================================
# hook.py 的 find_open_confirmation → create_confirmation 是跨进程读-改-写：
# 两个并发 Hook 可同时读到"没有 open 单"然后各开一张（M6 实测 9-7/9-13 重复开单）。
# schema v3 的部分唯一索引（每 plan 至多一条 open）在 DB 层兜底，第二次 create
# 撞 IntegrityError 后**复用先到者的 request_id**（与先查到的结果语义一致）。
root10, proj10 = make_root()
st10 = ResolutionStore(root10)
seed_policy(st10)
dec10, plan10, _ = build_chain(st10)
req10, code10 = C.make_request(plan10, dec10, session_id="s19", fingerprint="fp19")
assert code10 is None and req10 is not None

rid10a = st10.repairs.create_confirmation(req10)
rid10b = st10.repairs.create_confirmation(req10)   # 最坏情形：两个进程都"查不到"然后都建
n_attempts = len(st10.repairs.confirmations())
check("R19 同 plan 重复开单 → DB 唯一索引拦下、复用先到者（同一 request_id）",
      rid10a == rid10b, f"a={rid10a} b={rid10b}")
check("R19b repair_attempts 只有一条（没有重复开单）",
      n_attempts == 1, f"n={n_attempts}")
check("R19c 先到者保持 PENDING 且带计划（没有被后到者改写）",
      st10.repairs.get_confirmation(rid10a).status == C.STATUS_PENDING
      and st10.repairs.get_confirmation(rid10a).has_plan)
st10.close()

# ---------------------------------------------------------------------------
for d in TMPDIRS:
    shutil.rmtree(d, ignore_errors=True)

n_pass = sum(1 for _, c, _ in results if c)
print(f"\n===== {n_pass}/{len(results)} PASS =====")
sys.exit(0 if n_pass == len(results) else 1)
