#!/usr/bin/env python3
"""Step 5H 测试：最小 Pipeline（core/pipeline.py + adapters/codex/hook.py 接线）。

覆盖 H1–H14：
  H1  非失败事件 → IGNORE 终点
  H2  决策非 AUTO_FIX 的三种正当终点（IGNORE / SUGGEST / INJECT）
  H3  数据现状：真实 builtin 经验不带 policy → AUTO_FIX 不可达
  H4  **AUTO_FIX ≠ EXECUTE** + **READY ≠ CONFIRMED**：未确认 → 只到计划，零调用
  H5  confirmed=True 但没有执行环境 → 仍不执行
  H6  5E 非 READY → PLAN_REFUSED / PLAN_BLOCKED，链路到此为止
  H7  显式确认 + 执行环境 → 真的推进 5F → 5G → VERIFIED（证明接线不是死代码）
  H8  **EXECUTED ≠ VERIFIED**：执行成功但验证失败 → VERIFICATION_FAILED
  H9  5F 未成功执行 → 不进入 5G（无验证调用）
  H10 5F 已执行但没有验证环境 → NO_VERIFY_ENV，不验证
  H11 三条边界矩阵 + HOOK_CONFIRMED 恒定 False + stage/reason 值域封闭
  H12 pipeline 是纯编排：不 import Store / 不改输入 / 默认零副作用
  H13 Hook 端到端：既有注入行为不变 + 新增 pipeline 结论行 + 日志不含 raw 内容
  H14 fail-open：pipeline 内部抛错 → Hook 仍 exit 0 且仍注入
  H15 to_dict 六个可观测字段齐备、与 DecisionResult 一致、不引入 raw 内容
  H16 next_stage 与 decision 严格一一对应（SUGGEST 唯一 → display）
  H17 ★不变量：next_stage == "display" ⟺ context_verdict == "DISPLAY"
      （IGNORE/SILENT 绝不会被当成 display）
  H18 真实回放 NPM_ERROR / PORT_IN_USE 首现 → 日志可读出 SUGGEST/display，且不进 additionalContext
  H19 真实日志行恒含六字段，display 行必为 DISPLAY 轴 1
  H20 真实 Hook 路径 decision ⊆ {SUGGEST, INJECT}（IGNORE 不可达）

核心手段：以 spy 替换 `subprocess.run` 记录并伪造调用；需要"真实检查"的用例走 `spy_real`
（代理到原始函数）。所有临时目录都在系统 temp 下，隔离数据根用 RESOLUTION_ROOT。
"""

import copy
import importlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
from contextlib import contextmanager, redirect_stdout

HERE = os.path.dirname(os.path.abspath(__file__))
CODE_ROOT = os.path.abspath(os.path.join(HERE, ".."))
sys.path.insert(0, CODE_ROOT)

from core.fingerprint import analyze  # noqa: E402
from core import pipeline  # noqa: E402
from core import repair_plan as rp  # noqa: E402
from core.pipeline import (  # noqa: E402
    HOOK_CONFIRMED, NOTE_CODES, STAGES, PipelineResult, advance,
)

results = []


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f"  | {detail}" if detail and not ok else ""))


TMPDIRS = []


def _mkdir(prefix="rslv-5h-"):
    d = tempfile.mkdtemp(prefix=prefix)
    TMPDIRS.append(d)
    return d


def _write(path, text):
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


# ---------------------------------------------------------------------------
# 语料
# ---------------------------------------------------------------------------

CTX = {"cwd": "C:\\proj", "project_root": "C:\\proj", "virtual_env_set": True,
       "shell": "bash.exe", "python_version": "3.13.12", "node_version": "v22.22.2"}
PY_FAIL = ("Traceback (most recent call last):\n  File \"app.py\", line 1, in <module>\n"
           "    import requests\nModuleNotFoundError: No module named 'requests'\n")

A_PY_FAIL = analyze("Bash", {"command": "python app.py"}, PY_FAIL)
A_OK = analyze("Bash", {"command": "echo hi"}, "hi\n")
A_NPM = analyze("Bash", {"command": "npm install"}, "npm ERR! code E404\nnpm ERR! 404 Not Found\n")

# 真实分发的 builtin 经验：**不带 repair_policy**（8 条全都如此）
EXP_BUILTIN = {"id": "builtin-python-dep", "source": "builtin", "category": "dependency",
               "repair_policy": None}
# 合成的 local 经验：显式声明 auto_fix_candidate（这是 AUTO_FIX 的唯一来源）
EXP_FIX = {"id": "local-fix-5h", "source": "local", "category": "dependency",
           "repair_policy": {"mode": "auto_fix_candidate",
                             "required_preconditions": ["目标依赖已在声明文件中存在"]}}
EXP_NOPOLICY = {"id": "local-nopolicy-5h", "source": "local", "category": "dependency"}

PY_ROOT = _mkdir()
_write(os.path.join(PY_ROOT, "requirements.txt"), "requests==2.31.0\n")


# ---------------------------------------------------------------------------
# spy
# ---------------------------------------------------------------------------

class Spy:
    def __init__(self, handler=None):
        self.calls = []
        self._handler = handler

    def __call__(self, argv, **kwargs):
        self.calls.append((list(argv), dict(kwargs)))
        i = len(self.calls) - 1
        if self._handler is None:
            return _completed(argv, 0)
        return self._handler(i, list(argv), dict(kwargs))

    @property
    def n(self):
        return len(self.calls)

    def argv(self, i=-1):
        return self.calls[i][0]


def _completed(argv, code, out=b"", err=b""):
    return subprocess.CompletedProcess(list(argv), code, stdout=out, stderr=err)


@contextmanager
def spy(handler=None):
    s = Spy(handler)
    original = subprocess.run
    subprocess.run = s
    try:
        yield s
    finally:
        subprocess.run = original


def _adv(**kw):
    """在 spy 下跑一次 advance，返回 (result, spy)。"""
    handler = kw.pop("handler", None)
    with spy(handler) as s:
        return advance(**kw), s


def _is_verify_call(argv):
    return "-c" in argv          # 5G 的 import 检查用 -c <snippet>


# ---------------------------------------------------------------------------
# H1–H3：决策层的正当终点（不生成计划）
# ---------------------------------------------------------------------------

r1, s1 = _adv(analysis=A_OK, context=CTX)
check("H1 非失败事件 → stage=decision / DECISION_IGNORE，零调用",
      r1.stage == "decision" and r1.stopped_reason == "DECISION_IGNORE" and s1.n == 0,
      f"{r1.stage}/{r1.stopped_reason}/n={s1.n}")

# SUGGEST：无 experience → ceiling_C=SUGGEST
r2a, s2a = _adv(analysis=A_PY_FAIL, context=CTX, experience=None)
# INJECT：builtin 经验（无 policy）→ ceiling_C=INJECT
r2b, s2b = _adv(analysis=A_PY_FAIL, context=CTX, experience=EXP_BUILTIN)
# INJECT：local 未声明 policy → 与 builtin 同权
r2c, s2c = _adv(analysis=A_PY_FAIL, context=CTX, experience=EXP_NOPOLICY)
check("H2a 决策 IGNORE / SUGGEST / INJECT 都是链路的正当终点（不再往下走）",
      (r1.stopped_reason, r2a.stopped_reason, r2b.stopped_reason, r2c.stopped_reason)
      == ("DECISION_IGNORE", "DECISION_SUGGEST", "DECISION_INJECT", "DECISION_INJECT"),
      f"{r1.decision_code}/{r2a.decision_code}/{r2b.decision_code}/{r2c.decision_code}")
check("H2b 三种终点都不生成计划、都不产生任何子进程调用",
      all(x.plan_outcome is None for x in (r1, r2a, r2b, r2c))
      and s1.n == s2a.n == s2b.n == s2c.n == 0)

check("H3 数据现状：真实 builtin 经验不带 repair_policy → 5D 走 builtin 分支，AUTO_FIX 不可达",
      EXP_BUILTIN["repair_policy"] is None
      and r2b.decision_code == "INJECT" and r2b.plan_outcome is None,
      f"builtin → {r2b.decision_code}")

# ---------------------------------------------------------------------------
# H4–H5：确认闸（AUTO_FIX ≠ EXECUTE / READY ≠ CONFIRMED）
# ---------------------------------------------------------------------------

r4, s4 = _adv(analysis=A_PY_FAIL, context=CTX, experience=EXP_FIX)   # confirmed 缺省 = False
check("H4a AUTO_FIX → 只产出 READY 计划（AUTO_FIX ≠ EXECUTE）",
      r4.decision_code == "AUTO_FIX" and r4.plan_status == "READY"
      and r4.plan_id is not None and r4.execution is None,
      f"{r4.decision_code}/{r4.plan_status}/{r4.plan_id}")
check("H4b READY ≠ CONFIRMED：无确认信号 → 停在 awaiting_confirmation，**零子进程调用**",
      r4.stage == "repair_plan" and r4.stopped_reason == "HUMAN_CONFIRMATION_REQUIRED"
      and r4.awaiting_confirmation and s4.n == 0 and r4.execution is None,
      f"{r4.stage}/{r4.stopped_reason}/n={s4.n}")

r5, s5 = _adv(analysis=A_PY_FAIL, context=CTX, experience=EXP_FIX, confirmed=True)
check("H5 confirmed=True 但未提供执行环境 → NO_EXECUTION_ENV，仍然零调用",
      r5.stopped_reason == "NO_EXECUTION_ENV" and r5.stage == "repair_plan"
      and s5.n == 0 and r5.execution is None,
      f"{r5.stage}/{r5.stopped_reason}/n={s5.n}")

# ---------------------------------------------------------------------------
# H6：5E 非 READY
# ---------------------------------------------------------------------------

# 真实链路里 5E 的 REFUSED / BLOCKED 都要求"决策是 AUTO_FIX 但计划条件不足"，
# 而 AUTO_FIX 当前只能由 local auto_fix_candidate 触发 —— 这里直接给 5E 打桩，
# 精确验证 pipeline 对"非 READY"的处理（不牵动 5E 自身的逻辑，它已由 P1–P18 覆盖）。
def _fake_plan_outcome(status):
    return rp.PlanOutcome(status=status, plan=None,
                          reason_codes=("ADMISSION_FAILED",),
                          reasons=(rp.REASON_TEMPLATES["ADMISSION_FAILED"],))


_orig_build_plan = pipeline.build_plan
try:
    pipeline.build_plan = lambda _d: _fake_plan_outcome("REFUSED")
    r6a, s6a = _adv(analysis=A_PY_FAIL, context=CTX, experience=EXP_FIX)
    pipeline.build_plan = lambda _d: _fake_plan_outcome("BLOCKED")
    r6b, s6b = _adv(analysis=A_PY_FAIL, context=CTX, experience=EXP_FIX)
finally:
    pipeline.build_plan = _orig_build_plan
check("H6 5E 非 READY → PLAN_REFUSED / PLAN_BLOCKED，链路到此为止，零调用",
      r6a.stopped_reason == "PLAN_REFUSED" and r6a.stage == "repair_plan"
      and r6b.stopped_reason == "PLAN_BLOCKED" and r6b.stage == "repair_plan"
      and s6a.n == 0 and s6b.n == 0 and r6a.execution is None,
      f"{r6a.stopped_reason}/{r6b.stopped_reason}/n={s6a.n}")

# ---------------------------------------------------------------------------
# H7–H10：确认之后才可能执行与验证
# ---------------------------------------------------------------------------

EXEC_ENV = {"project_root": PY_ROOT, "confirmed": True, "python_path": sys.executable}
VERIFY_ENV = {"project_root": PY_ROOT, "python_path": sys.executable}


def ok_all(i, argv, kw):
    return _completed(argv, 0)


r7, s7 = _adv(analysis=A_PY_FAIL, context=CTX, experience=EXP_FIX, confirmed=True,
              execution_env=EXEC_ENV, verify_env=VERIFY_ENV, handler=ok_all)
check("H7 显式确认 + 执行环境 → 真的推进 5F 再推进 5G → stage=verifier / VERIFIED"
      "（证明接线不是死代码；3 次调用 = 探测 + 安装 + 验证）",
      r7.stage == "verifier" and r7.stopped_reason == "VERIFIED"
      and r7.executed and r7.verification_status == "VERIFIED" and s7.n == 3
      and sum(1 for a, _ in s7.calls if _is_verify_call(a)) == 1,
      f"{r7.stage}/{r7.stopped_reason}/n={s7.n}/v={r7.verification_status}")


def verify_fails(i, argv, kw):
    if _is_verify_call(argv):
        return _completed(argv, 1, b"", b"ModuleNotFoundError: No module named 'requests'")
    return _completed(argv, 0)


r8, s8 = _adv(analysis=A_PY_FAIL, context=CTX, experience=EXP_FIX, confirmed=True,
              execution_env=EXEC_ENV, verify_env=VERIFY_ENV, handler=verify_fails)
check("H8 **EXECUTED ≠ VERIFIED**：执行成功但验证失败 → stage=verifier / VERIFICATION_FAILED",
      r8.stage == "verifier" and r8.stopped_reason == "VERIFICATION_FAILED"
      and r8.executed and r8.verification_status == "FAILED",
      f"{r8.stopped_reason}/exec={r8.executed}/v={r8.verification_status}")


def install_fails(i, argv, kw):
    if "install" in argv or "ci" in argv:
        return _completed(argv, 2, b"boom\n", b"err\n")
    return _completed(argv, 0)


r9, s9 = _adv(analysis=A_PY_FAIL, context=CTX, experience=EXP_FIX, confirmed=True,
              execution_env=EXEC_ENV, verify_env=VERIFY_ENV, handler=install_fails)
check("H9 5F 未成功执行 → stage=executor / EXECUTION_NOT_SUCCESSFUL，且**不进入 5G**（无验证调用）",
      r9.stage == "executor" and r9.stopped_reason == "EXECUTION_NOT_SUCCESSFUL"
      and r9.verification is None
      and sum(1 for a, _ in s9.calls if _is_verify_call(a)) == 0,
      f"{r9.stopped_reason}/n={s9.n}/verify_calls="
      f"{sum(1 for a, _ in s9.calls if _is_verify_call(a))}")

r10, s10 = _adv(analysis=A_PY_FAIL, context=CTX, experience=EXP_FIX, confirmed=True,
                execution_env=EXEC_ENV, verify_env=None, handler=ok_all)
check("H10 5F 已执行但没有验证环境 → NO_VERIFY_ENV（不验证、不把 executed 当结论）",
      r10.stage == "executor" and r10.stopped_reason == "NO_VERIFY_ENV"
      and r10.executed and r10.verification is None,
      f"{r10.stage}/{r10.stopped_reason}/v={r10.verification_status}")

# ---------------------------------------------------------------------------
# H11：三条边界矩阵 + 封闭性
# ---------------------------------------------------------------------------

M = pipeline.PipelineResult
check("H11a HOOK_CONFIRMED 恒为 False（接线层从不自行确认）",
      HOOK_CONFIRMED is False)

# V2-C2：接线层已搬到 adapters/wiring.py ⇒ 扫描范围必须是**整个适配层**。
# 若仍只扫 adapters/codex/hook.py，代码一搬家这条护栏就变成"扫一个不再含那些代码的文件"，
# 断言永真、**静默失效** —— 那比没有护栏更危险。
_adapters_src = ""
for _dp, _dn, _fn in os.walk(os.path.join(CODE_ROOT, "adapters")):
    for _f in sorted(_fn):
        if _f.endswith(".py"):
            with open(os.path.join(_dp, _f), encoding="utf-8") as _fh:
                _adapters_src += _fh.read()
check("H11b 适配层源码里不存在 confirmed=True，也不构造 ExecEnv / VerifyEnv",
      "confirmed=True" not in _adapters_src and "confirmed = True" not in _adapters_src
      and "execution_env" not in _adapters_src and "verify_env" not in _adapters_src,
      "适配层出现 confirmed=True 或构造了执行/验证环境")

check("H11c 三条边界同时成立（同一批结果上交叉断言）",
      # AUTO_FIX ≠ EXECUTE：AUTO_FIX 且计划 READY，但没有任何执行
      (r4.decision_code == "AUTO_FIX" and r4.plan_status == "READY" and r4.execution is None)
      # READY ≠ CONFIRMED：READY 计划的默认结局就是"等确认"
      and r4.stopped_reason == "HUMAN_CONFIRMATION_REQUIRED"
      # EXECUTED ≠ VERIFIED：executed 与 VERIFIED 是两个独立判定
      and r7.executed and r7.verification_status == "VERIFIED" and r7.stopped_reason == "VERIFIED"
      and r8.executed and r8.verification_status == "FAILED")

check("H11d 值域封闭：stage ∈ STAGES；stopped_reason ∈ NOTE_CODES；"
      "VERIFIED 仅当 verification_status == VERIFIED",
      all((r.stage in STAGES and r.stopped_reason in NOTE_CODES)
          for r in (r1, r2a, r2b, r2c, r4, r5, r6a, r6b, r7, r8, r9, r10))
      and all((r.stopped_reason != "VERIFIED") or (r.verification_status == "VERIFIED")
              for r in (r1, r4, r7, r8, r9, r10)))

check("H11e PipelineResult 只读（frozen）且 to_dict 键集合稳定、无 raw 字段",
      set(r7.to_dict()) == set(r2a.to_dict())
      and len(r7.to_dict()) == 21
      and not any(k in r7.to_dict() for k in ("evidence", "command", "tool_response",
                                              "stdout_tail", "stderr_tail", "observed")),
      f"keys={len(r7.to_dict())}")

_RISK_VALUES = ("low", "medium", "high")
check("H11g M4：to_dict 增加 risk（逐字取自 DecisionResult，供决策解释核对授权条件）",
      r4.to_dict().get("risk") == r4.decision.risk
      and r4.to_dict().get("risk") in _RISK_VALUES,
      f"risk={r4.to_dict().get('risk')!r} decision.risk={r4.decision.risk!r}")

try:
    PipelineResult(stage="x", stopped_reason="VERIFIED").stage = "y"
    _frozen_ok = False
except Exception:
    _frozen_ok = True
check("H11f PipelineResult 赋值会被拒绝（frozen dataclass）", _frozen_ok)

# ---------------------------------------------------------------------------
# H12：纯编排
# ---------------------------------------------------------------------------

_pipe_src = open(os.path.join(CODE_ROOT, "core", "pipeline.py"), encoding="utf-8").read()
import ast as _ast  # noqa: E402

_pipe_imports = set()
for _n in _ast.walk(_ast.parse(_pipe_src)):
    if isinstance(_n, _ast.Import):
        _pipe_imports.update(a.name for a in _n.names)
    elif isinstance(_n, _ast.ImportFrom) and _n.module:
        _pipe_imports.add(_n.module)
check("H12a core/pipeline.py 不 import Store、不 import 网络/LLM、只用 stdlib + 五个下游层",
      not any(m.startswith("core.store") for m in _pipe_imports)
      and _pipe_imports <= {"dataclasses", "core.decision", "core.diagnosis",
                            "core.executor", "core.repair_plan", "core.verifier"},
      f"imports={sorted(_pipe_imports)}")

_a12 = copy.deepcopy(A_PY_FAIL)
_e12 = copy.deepcopy(EXP_FIX)
_h12 = {"fingerprint": "COMMAND_NOT_FOUND|x", "count": 3}
_snap = (copy.deepcopy(_a12), copy.deepcopy(_e12), copy.deepcopy(_h12))
_adv(analysis=_a12, context=CTX, experience=_e12, history=_h12)
check("H12b 输入不可变：analysis / experience / history 调用前后逐字节一致",
      (_a12, _e12, _h12) == _snap)

with spy() as _s12:
    _r12 = pipeline.advance_from_hook(A_PY_FAIL, data_root=PY_ROOT, context=CTX,
                                      experience=EXP_FIX)
check("H12c advance_from_hook（Hook 专用入口）恒定停在确认闸，零子进程调用、"
      "且不构造执行/验证环境（execution / verification 均为 None）",
      _r12.stopped_reason == "HUMAN_CONFIRMATION_REQUIRED" and _s12.n == 0
      and _r12.execution is None and _r12.verification is None,
      f"{_r12.stopped_reason}/n={_s12.n}")

# ---------------------------------------------------------------------------
# H13：Hook 端到端（既有行为不变 + 新增 pipeline 结论行）
# ---------------------------------------------------------------------------

HOOK_ROOT = _mkdir("rslv-5h-hook-")
for _sub in ("data/experiences", "data/failures", "runtime"):
    os.makedirs(os.path.join(HOOK_ROOT, _sub), exist_ok=True)
shutil.copy(os.path.join(CODE_ROOT, "data", "experiences", "builtin.jsonl"),
            os.path.join(HOOK_ROOT, "data", "experiences", "builtin.jsonl"))
open(os.path.join(HOOK_ROOT, "data", "experiences", "local.jsonl"), "w").close()

EVENT = {
    "session_id": "5h-e2e-1", "turn_id": "t1", "tool_use_id": "exec-5h-1",
    "hook_event_name": "PostToolUse", "cwd": HOOK_ROOT, "tool_name": "Bash",
    "tool_input": {"command": "this-command-does-not-exist-gamma"},
    "tool_response": (
        "this-command-does-not-exist-gamma : \u65e0\u6cd5\u5c06\u201cthis-command-does-not-exist-gamma\u201d"
        "\u9879\u8bc6\u522b\u4e3a cmdlet\u3002\r\n"
        "    + CategoryInfo          : ObjectNotFound: (this-command-does-not-exist-gamma:String) [], "
        "CommandNotFoundException\r\n"
        "    + FullyQualifiedErrorId : CommandNotFoundException\r\n"),
}
_env = {**os.environ, "RESOLUTION_ROOT": HOOK_ROOT}
_outs = []
for _i in (1, 2):
    _ev = dict(EVENT, session_id=f"5h-e2e-{_i}")
    _p = subprocess.run([sys.executable, os.path.join(CODE_ROOT, "adapters", "codex", "hook.py"),
                         "inject"],
                        input=json.dumps(_ev), capture_output=True, text=True,
                        encoding="utf-8", errors="replace", env=_env, cwd=CODE_ROOT)
    _outs.append((_p.returncode, _p.stdout or ""))

def _ctx_of(out):
    try:
        return json.loads(out)["hookSpecificOutput"]["additionalContext"]
    except Exception:
        return ""


_c1, _c2 = _ctx_of(_outs[0][1]), _ctx_of(_outs[1][1])
check("H13a 既有注入行为不变：首败注入经验、重复注入历史，且 exit 均为 0",
      _outs[0][0] == 0 and _outs[1][0] == 0
      and "经验" in _c1 and "历史证据" not in _c1
      and "历史证据" in _c2,
      f"rc={_outs[0][0]}/{_outs[1][0]} 首败含经验={'经验' in _c1} 重复含历史={'历史证据' in _c2}")

with open(os.path.join(HOOK_ROOT, "runtime", "hook.log"), encoding="utf-8") as _fh:
    _lines = [json.loads(x) for x in _fh if x.strip()]
_pipe_lines = [x for x in _lines if x.get("kind") == "pipeline"]
check("H13b Hook 每次都新增一条 pipeline 结论行，且 stage/reason 落在值域内",
      len(_pipe_lines) == 2
      and all(x["stage"] in STAGES and x["stopped_reason"] in NOTE_CODES
              for x in _pipe_lines),
      f"pipeline 行数={len(_pipe_lines)}")

check("H13c pipeline 日志只含标识与结论码，不含 raw 事件内容",
      all("this-command-does-not-exist-gamma" not in json.dumps(x, ensure_ascii=False)
          and "CategoryInfo" not in json.dumps(x, ensure_ascii=False)
          and "FullyQualifiedErrorId" not in json.dumps(x, ensure_ascii=False)
          for x in _pipe_lines),
      f"样例={json.dumps(_pipe_lines[0], ensure_ascii=False)[:120] if _pipe_lines else 'n/a'}")

check("H13d 真实分发数据下决策为 INJECT（builtin 无 policy → AUTO_FIX 不可达），"
      "即 Hook 路径上 5F/5G 不会被推进",
      all(x["decision"] == "INJECT" and x["execution_status"] is None
          and x["verification_status"] is None and x["awaiting_confirmation"] is False
          for x in _pipe_lines),
      f"{[x['decision'] for x in _pipe_lines]}")

check("H13e Hook 没有新增任何注入（pipeline 不写 stdout）",
      all("diagnosis_id" not in _outs[i][1] and "stopped_reason" not in _outs[i][1]
          for i in (0, 1)))

# ---------------------------------------------------------------------------
# H14：fail-open（pipeline 内部抛错不得影响 Hook）
# ---------------------------------------------------------------------------

os.environ["RESOLUTION_ROOT"] = HOOK_ROOT          # 必须在 import hook 之前设置
_hook = importlib.import_module("adapters.codex.hook")
# V2-C2：推进链路归 `adapters/wiring.py` 调用（hook.py 只剩通道）⇒ 打桩要打在接线层上。
_wiring = importlib.import_module("adapters.wiring")

_orig_advance = _wiring.pipeline.advance_from_hook


def _boom(*a, **k):
    raise RuntimeError("injected pipeline failure")


_wiring.pipeline.advance_from_hook = _boom
_buf = io.StringIO()
_rc14 = None
try:
    sys.stdin = io.StringIO(json.dumps(dict(EVENT, session_id="5h-e2e-failopen")))
    with redirect_stdout(_buf):
        _rc14 = _hook.main()
finally:
    _wiring.pipeline.advance_from_hook = _orig_advance

_out14 = _buf.getvalue()
with open(os.path.join(HOOK_ROOT, "runtime", "hook.log"), encoding="utf-8") as _fh:
    _lines14 = [json.loads(x) for x in _fh if x.strip()]
_err14 = [x for x in _lines14 if x.get("stage") == "pipeline"]

check("H14 pipeline 内部异常 → Hook 仍 exit 0、仍正常注入，且日志记下异常类型（不含内容）",
      _rc14 == 0 and "additionalContext" in _out14
      and len(_err14) == 1 and _err14[0].get("err") == "RuntimeError"
      and "injected pipeline failure" not in json.dumps(_err14, ensure_ascii=False),
      f"rc={_rc14} injected={'additionalContext' in _out14} err_lines={len(_err14)}")

# ---------------------------------------------------------------------------
# H15–H20：SUGGEST → display 在 hook.log 中的可观测性
#   目标：让 pipeline 日志行同时可读出两轴结论、派生档位、路由与原因，
#         从而 `SUGGEST → display` 成为**可观测**结果（此前只有派生 decision 可见）。
#   边界：**只增可观测性，不改任何行为** —— additionalContext / 记录 / 去重 / 预算全不动。
# ---------------------------------------------------------------------------

#: 本组要求的六个可观测字段
_OBS = ("context_verdict", "repair_verdict", "decision", "next_stage",
        "reason_codes", "experience_id")
_NEXT_STAGE_OF = {"IGNORE": "none", "SUGGEST": "display", "INJECT": "inject",
                  "AUTO_FIX": "repair_plan"}
#: 四档决策各取一个真实样本（IGNORE / SUGGEST / INJECT 来自 H1–H2，AUTO_FIX 来自 H4）
_BY_DECISION = {"IGNORE": r1, "SUGGEST": r2a, "INJECT": r2b, "AUTO_FIX": r4}

check("H15a to_dict() 六个可观测字段齐备 —— 四档决策全覆盖（含 IGNORE / SUGGEST）",
      set(_BY_DECISION) == {"IGNORE", "SUGGEST", "INJECT", "AUTO_FIX"}
      and all(set(_OBS) <= set(r.to_dict()) for r in _BY_DECISION.values()),
      f"缺={ {d: sorted(set(_OBS) - set(r.to_dict())) for d, r in _BY_DECISION.items()} }")

check("H15b 六字段与透传的 DecisionResult 逐字一致（日志只是投影，不改写结论）",
      all(r.to_dict().get("context_verdict") == r.decision.context_verdict
          and r.to_dict().get("repair_verdict") == r.decision.repair_verdict
          and r.to_dict().get("decision") == r.decision.decision
          and r.to_dict().get("next_stage") == r.decision.next_stage
          and r.to_dict().get("reason_codes") == list(r.decision.reason_codes)
          and r.to_dict().get("experience_id") == r.decision.experience_id
          for r in _BY_DECISION.values()),
      f"样例={ {d: r.to_dict().get('next_stage') for d, r in _BY_DECISION.items()} }")

check("H15c 新增字段只带枚举 / 标识，不引入任何 raw 内容（沿用 H13c 的卫生标准）",
      not any(tok in json.dumps(r.to_dict(), ensure_ascii=False)
              for r in _BY_DECISION.values()
              for tok in ("Traceback", "ModuleNotFoundError", "app.py",
                          "CategoryInfo", "FullyQualifiedErrorId",
                          "ObjectNotFound", "this-command")),
      f"exp_id={ {d: r.to_dict().get('experience_id') for d, r in _BY_DECISION.items()} }")

check("H16 next_stage 与 decision 严格一一对应；SUGGEST 是唯一映射到 display 的档位",
      all(r.to_dict().get("next_stage") == _NEXT_STAGE_OF[r.to_dict().get("decision")]
          for r in _BY_DECISION.values())
      and [k for k, v in _NEXT_STAGE_OF.items() if v == "display"] == ["SUGGEST"]
      and r2a.to_dict().get("next_stage") == "display"
      and r2a.stopped_reason == "DECISION_SUGGEST",
      f"SUGGEST→{r2a.to_dict().get('next_stage')}")

check("H17a SUGGEST 的轴 1 必为 DISPLAY；IGNORE 的轴 1 必为 SILENT（两档不可互换）",
      r2a.to_dict().get("context_verdict") == "DISPLAY"
      and r1.to_dict().get("context_verdict") == "SILENT"
      and r2b.to_dict().get("context_verdict") == "INJECT",
      f"{r1.to_dict().get('context_verdict')}/{r2a.to_dict().get('context_verdict')}/"
      f"{r2b.to_dict().get('context_verdict')}")

check("H17b IGNORE / SILENT 绝不会被当成 display（next_stage 恒为 none）",
      r1.to_dict().get("decision") == "IGNORE"
      and r1.to_dict().get("next_stage") == "none"
      and r1.to_dict().get("next_stage") != "display",
      f"{r1.to_dict().get('decision')}→{r1.to_dict().get('next_stage')}")

check("H17c ★不变量：next_stage == 'display' ⟺ context_verdict == 'DISPLAY'"
      "（SILENT 与 INJECT 都不会得到 display；AUTO_FIX 走 repair_plan 也不算 display）",
      all((r.to_dict().get("next_stage") == "display")
          == (r.to_dict().get("context_verdict") == "DISPLAY")
          for r in _BY_DECISION.values()),
      f"{ {d: (r.to_dict().get('context_verdict'), r.to_dict().get('next_stage')) for d, r in _BY_DECISION.items()} }")


# ---- 真实 Hook 回放：两个可产出 SUGGEST（轴 1 = DISPLAY）的真实失败形态 ----

def _fresh_root(tag):
    d = _mkdir(f"rslv-5h-obs-{tag}-")
    for sub in ("data/experiences", "data/failures", "runtime"):
        os.makedirs(os.path.join(d, sub), exist_ok=True)
    shutil.copy(os.path.join(CODE_ROOT, "data", "experiences", "builtin.jsonl"),
                os.path.join(d, "data", "experiences", "builtin.jsonl"))
    open(os.path.join(d, "data", "experiences", "local.jsonl"), "w").close()
    return d


def _run_hook_at(root, event):
    env = {**os.environ, "RESOLUTION_ROOT": root}
    p = subprocess.run([sys.executable, os.path.join(CODE_ROOT, "adapters", "codex", "hook.py"),
                        "inject"],
                       input=json.dumps(event), capture_output=True, text=True,
                       encoding="utf-8", errors="replace", env=env, cwd=CODE_ROOT)
    return p.returncode, (p.stdout or "")


def _pipe_lines_of(root):
    with open(os.path.join(root, "runtime", "hook.log"), encoding="utf-8") as fh:
        recs = [json.loads(x) for x in fh if x.strip()]
    return [x for x in recs if x.get("kind") == "pipeline"]


def _obs_event(root, tag, command, response):
    return {
        "session_id": f"obs-{tag}", "turn_id": "t1", "tool_use_id": f"u-{tag}",
        "hook_event_name": "PostToolUse", "cwd": root, "tool_name": "Bash",
        "tool_input": {"command": command}, "tool_response": response,
    }


# 两个真实形态：NPM_ERROR（diagnosed/medium）与 PORT_IN_USE（ambiguous/low）
# —— 二者都是"有经验但证据不足"，故首现走 DISPLAY/SUGGEST，再现升为 INJECT。
_REPLAY = (
    ("npm", "NPM_ERROR", "npm ci",
     "npm ERR! code E404\nnpm ERR! 404 Not Found - GET https://registry.npmjs.org/foo\n",
     "builtin-python-dep"),
    ("port", "PORT_IN_USE", "node server.js",
     "Error: listen EADDRINUSE: address already in use :::3000\n",
     "builtin-port-occupied"),
)

_obs_rows = []
for _tag, _ft, _cmd, _resp, _exp_id in _REPLAY:
    _root = _fresh_root(_tag)
    _rcs, _outs = [], []
    for _n in (1, 2):
        _ev = _obs_event(_root, f"{_tag}-{_n}", _cmd, _resp)
        _rc, _o = _run_hook_at(_root, _ev)
        _rcs.append(_rc)
        _outs.append(_o)
    _pl = _pipe_lines_of(_root)
    _obs_rows.append((_ft, _exp_id, _rcs, _outs, _pl))

    _first, _second = (_pl + [None, None])[0], (_pl + [None, None])[1]
    check(f"H18[{_ft}] 首现 → 日志行可读出 SUGGEST/display（six 字段齐备、原因与经验可追溯）",
          _first is not None
          and _first.get("decision") == "SUGGEST"
          and _first.get("context_verdict") == "DISPLAY"
          and _first.get("repair_verdict") == "DENY"
          and _first.get("next_stage") == "display"
          and list(_first.get("reason_codes") or []) == ["FIRST_OCCURRENCE_LOW_CONFIDENCE"]
          and _first.get("experience_id") == _exp_id
          and set(_OBS) <= set(_first),
          f"行={json.dumps(_first, ensure_ascii=False)[:200] if _first else 'n/a'}")

    check(f"H18[{_ft}] SUGGEST 不进入 additionalContext（stdout 完全为空）",
          _rcs[0] == 0 and _outs[0].strip() == ""
          and "additionalContext" not in _outs[0],
          f"rc={_rcs[0]} stdout={_outs[0][:80]!r}")

    check(f"H18[{_ft}] 再现 → 升为 INJECT/inject 并恢复注入（对照：可观测性不干扰原行为）",
          _second is not None
          and _second.get("decision") == "INJECT"
          and _second.get("context_verdict") == "INJECT"
          and _second.get("next_stage") == "inject"
          and _rcs[1] == 0 and "additionalContext" in _outs[1],
          f"行={json.dumps(_second, ensure_ascii=False)[:160] if _second else 'n/a'}")

check("H19 真实回放中 pipeline 行恒含六个可观测字段，且 display 行必为 DISPLAY 轴 1",
      all(set(_OBS) <= set(x) for _, _, _, _, _pl in _obs_rows for x in _pl)
      and all((x.get("next_stage") == "display") == (x.get("context_verdict") == "DISPLAY")
              for _, _, _, _, _pl in _obs_rows for x in _pl),
      f"行数={[len(_pl) for _, _, _, _, _pl in _obs_rows]}")

check("H20 真实 Hook 路径上 decision 只能取 SUGGEST / INJECT —— IGNORE 不可达，"
      "故 SILENT 被当成 display 在接线层不可能发生",
      {x.get("decision") for _, _, _, _, _pl in _obs_rows for x in _pl} <= {"SUGGEST", "INJECT"}
      and all(x.get("next_stage") != "display" or x.get("context_verdict") == "DISPLAY"
              for _, _, _, _, _pl in _obs_rows for x in _pl),
      f"decisions={sorted({x.get('decision') for _, _, _, _, _pl in _obs_rows for x in _pl})}")

# ---------------------------------------------------------------------------
# 清理
# ---------------------------------------------------------------------------

for d in TMPDIRS:
    shutil.rmtree(d, ignore_errors=True)

n_pass = sum(1 for _, c, _ in results if c)
print(f"\n===== {n_pass}/{len(results)} PASS =====")
sys.exit(0 if n_pass == len(results) else 1)
