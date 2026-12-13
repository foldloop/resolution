#!/usr/bin/env python3
"""Step 5G 测试：Verifier（core/verifier.py）。

覆盖 V1–V26（依 docs/V0.1-Step5G-Verifier设计.md 第 9 节）：
  V1  非 READY / 不可读 plan        | V2  plan_version 错误
  V3  plan 被篡改（表驱动）          | V4  execution_result 不可读 / 结构异常
  V5  execution 身份与 plan 不一致   | V6  5F 未成功执行
  V7  handoff.required 非 True      | V8  验证类型不支持 / 生态不匹配
  V9  验证目标与计划目标不一致        | V10 verification 结构不合法
  V11 目标名重校验（表驱动）          | V12 环境非法
  V13 Python 未激活解释器            | V14 Python 真实验证通过
  V15 Python 真实验证失败            | V16 Python argv 固定 + 执行约束
  V17 Node 真实验证通过              | V18 Node 真实验证失败
  V19 Node argv 固定 + cwd 语义       | V20 VERIFIED 只能由实测产生
  V21 目标只能来自 plan              | V22 stdout/stderr 卫生
  V23 无 I/O 副作用                  | V24 不调用 Executor / 不重试 / 不提权
  V25 超时归 FAILED 而非 REFUSED      | V26 组合矩阵 + 白名单封闭

本层核心不变量（测试的主要锚点）：
  REFUSED  ⟺ 验证调用次数 0
  FAILED   ⟺ 验证调用次数 1 且未通过
  VERIFIED ⟺ 验证调用次数 1 且退出码 0

真实 subprocess 只用于 V14/V15/V17/V18/V19/V20/V21（只读 import / resolve，不安装任何东西）。
"""

import ast
import copy
import json
import os
import shutil
import subprocess
import sys
import tempfile
from contextlib import contextmanager

HERE = os.path.dirname(os.path.abspath(__file__))
CODE_ROOT = os.path.abspath(os.path.join(HERE, ".."))
sys.path.insert(0, CODE_ROOT)

from core.fingerprint import analyze  # noqa: E402
from core.diagnosis import diagnose  # noqa: E402
from core.decision import decide  # noqa: E402
from core.repair_plan import build_plan  # noqa: E402
from core import executor  # noqa: E402
from core import verifier  # noqa: E402
from core.verifier import (  # noqa: E402
    ALLOWED_CHECK_KINDS, DEFAULT_TIMEOUT_S, EXECUTION_FIELDS, NODE_RESOLVE_CHECK,
    NODE_RESOLVE_SNIPPET, PY_IMPORT_CHECK, PY_IMPORT_SNIPPET, SAFETY_BOOLS, STATUSES,
    compute_plan_id, verify,
)

results = []


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f"  | {detail}" if detail and not ok else ""))


# ---------------------------------------------------------------------------
# 语料与真实链路 5C → 5D → 5E → 5F
# ---------------------------------------------------------------------------

CTX = {"cwd": "C:\\proj", "project_root": "C:\\proj", "virtual_env_set": True,
       "shell": "bash.exe", "python_version": "3.13.12", "node_version": "v22.22.2"}
PY_FAIL = ("Traceback (most recent call last):\n  File \"app.py\", line 1, in <module>\n"
           "    import requests\nModuleNotFoundError: No module named 'requests'\n")
NODE_FAIL = ("node:internal/modules/cjs/loader:1078\n  throw err;\n"
             "Error: Cannot find module 'express'\n")
HUMAN_PRECONDS = ["目标依赖已在声明文件中存在", "当前环境已激活"]

TMPDIRS = []


def _mkdir():
    d = tempfile.mkdtemp(prefix="rslv-5g-")
    TMPDIRS.append(d)
    return d


def _write(path, text):
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


def real_decision(response, tool_input):
    diag = diagnose(analyze("Bash", tool_input, response), context=CTX)
    exp = {"id": "local-fix", "source": "local", "category": "dependency",
           "repair_policy": {"mode": "auto_fix_candidate",
                             "required_preconditions": list(HUMAN_PRECONDS)}}
    return decide(diag, experience=exp)


PY_ROOT = _mkdir()
_write(os.path.join(PY_ROOT, "requirements.txt"), "requests==2.31.0\n")
NODE_ROOT = _mkdir()
_write(os.path.join(NODE_ROOT, "package.json"),
       json.dumps({"name": "app", "dependencies": {"express": "^4.19.2"}}))
_write(os.path.join(NODE_ROOT, "package-lock.json"), json.dumps({
    "name": "app", "lockfileVersion": 3,
    "packages": {"": {"name": "app"}, "node_modules/express": {"version": "4.19.2"}},
    "dependencies": {"express": {"version": "4.19.2"}}}))

PY_PLAN_OUT = build_plan(real_decision(PY_FAIL, {"command": "python app.py"}))
NODE_PLAN_OUT = build_plan(real_decision(NODE_FAIL, {"command": "node index.js"}))
PLAN_PY, PLAN_NODE = PY_PLAN_OUT.plan, NODE_PLAN_OUT.plan
PV0, NV0 = PLAN_PY.to_dict(), PLAN_NODE.to_dict()


# ---------------------------------------------------------------------------
# spy（替换 subprocess.run）
# ---------------------------------------------------------------------------

class Spy:
    def __init__(self, handler=None):
        self.calls = []
        self._handler = handler

    def __call__(self, argv, **kwargs):
        self.calls.append((list(argv), dict(kwargs)))
        i = len(self.calls) - 1
        if self._handler is None:
            return _completed(argv, 0, b"", b"")
        return self._handler(i, list(argv), dict(kwargs))

    @property
    def n(self):
        return len(self.calls)

    def argv(self, i=-1):
        return self.calls[i][0]

    def kw(self, i=-1):
        return self.calls[i][1]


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


@contextmanager
def spy_real():
    """记录调用**并真实执行**（用于「真实验证」用例：既有断言依据，又是真 subprocess）。"""
    original = subprocess.run
    s = Spy(handler=lambda i, argv, kw: original(argv, **kw))
    subprocess.run = s
    try:
        yield s
    finally:
        subprocess.run = original


def _v(plan, exe, env, handler=None, real=False):
    """一次 verify + 该次调用记录。`real=True` 时真实执行子进程（仅记录，不伪造结果）。"""
    with (spy_real() if real else spy(handler)) as s:
        return verify(plan, exe, env), s


def run_executor(plan, root, eco="python", confirmed=True):
    env = {"project_root": root, "confirmed": confirmed, "python_path": sys.executable}
    if eco == "node":
        env = {"project_root": root, "confirmed": confirmed, "npm_path": "npm"}
    with spy() as s:
        return executor.execute(plan, env), s


EV_PY, _S_PY = run_executor(PLAN_PY, PY_ROOT)
EV_NODE, _S_NODE = run_executor(PLAN_NODE, NODE_ROOT, "node")
EV_PY, EV_NODE = EV_PY.to_dict(), EV_NODE.to_dict()


# ---------------------------------------------------------------------------
# 篡改 / 合成工具
# ---------------------------------------------------------------------------

def deep(v):
    return copy.deepcopy(v)


def pforge(view, changes=None, recompute=True):
    v = deep(view)
    for path, value in (changes or {}).items():
        node = v
        parts = path.split(".")
        for p in parts[:-1]:
            node = node[p]
        node[parts[-1]] = value
    if recompute:
        v["plan_id"] = compute_plan_id(v)
    return v


def eforge(view, changes=None):
    v = deep(view)
    for path, value in (changes or {}).items():
        node = v
        parts = path.split(".")
        for p in parts[:-1]:
            node = node[p]
        node[parts[-1]] = value
    return v


def sync(pv, ev):
    """把 plan 与 execution 的身份 / 目标重新对齐（保持"合成但自洽"）。"""
    pv["plan_id"] = compute_plan_id(pv)
    ev["plan_id"] = pv["plan_id"]
    ev["decision_id"] = pv["decision_id"]
    ev["plan_version"] = pv["plan_version"]
    ev["target"] = pv["target"]["name"]
    ev["ecosystem"] = pv["target"]["ecosystem"]
    if isinstance(ev.get("verifier_handoff"), dict):
        ev["verifier_handoff"]["kind"] = pv["verification"]["kind"]
        ev["verifier_handoff"]["target"] = pv["verification"]["target"]
    return pv, ev


def pair(changes=None, base_pv=None, base_ev=None, recompute=True):
    """改 plan 并**同步** execution 身份 —— 只让目标闸门被触发。"""
    pv = pforge(base_pv if base_pv is not None else PV0, changes, recompute)
    ev = deep(base_ev if base_ev is not None else EV_PY)
    return sync(pv, ev)


def synthesize(target, eco="python", base_pv=None, base_ev=None):
    """合成一对完全自洽的 (plan, execution)：只改目标名。"""
    pv = deep(base_pv if base_pv is not None else (PV0 if eco == "python" else NV0))
    ev = deep(base_ev if base_ev is not None else (EV_PY if eco == "python" else EV_NODE))
    pv["target"]["name"] = target
    pv["verification"]["target"] = target
    return sync(pv, ev)


def py_env(root=None, **over):
    e = {"project_root": root or PY_ROOT, "python_path": sys.executable}
    e.update(over)
    return e


def node_env(root=None, **over):
    e = {"project_root": root or NODE_ROOT, "node_path": NODE_EXE}
    e.update(over)
    return e


def _find_node():
    for c in [r"C:\Users\海关\.workbuddy\binaries\node\versions\22.22.2\node.exe",
              shutil.which("node"), shutil.which("node.exe")]:
        if c and os.path.isfile(c):
            return c
    return None


NODE_EXE = _find_node()

# ---------------------------------------------------------------------------
# 前置 0
# ---------------------------------------------------------------------------

REAL = object()

check("前置0 真实 5E 计划 + 真实 5F 执行结果均可用（executed / success）",
      PY_PLAN_OUT.is_ready and NODE_PLAN_OUT.is_ready
      and EV_PY["status"] == "executed" and EV_PY["success"] is True
      and EV_NODE["status"] == "executed" and EV_NODE["verifier_handoff"]["required"] is True,
      f"{EV_PY['status']}/{EV_NODE['status']}")

check("前置0b 5G 独立复算 plan_id 与 5E 一致（canonical payload 对齐）",
      compute_plan_id(PV0) == PLAN_PY.plan_id and compute_plan_id(NV0) == PLAN_NODE.plan_id,
      f"{compute_plan_id(PV0)} vs {PLAN_PY.plan_id}")

check("前置0c 常量不变量：三态值域 / 两种检查 / 32 个执行结果字段 / 14 个计划字段",
      STATUSES == ("VERIFIED", "FAILED", "REFUSED")
      and ALLOWED_CHECK_KINDS == (PY_IMPORT_CHECK, NODE_RESOLVE_CHECK)
      and len(EXECUTION_FIELDS) == 32 and len(verifier.PLAN_FIELDS) == 14)

_R0, _S0 = _v(PV0, EV_PY, py_env())
check("前置0d 受控 spy 下 5G 对真实输入返回 VERIFIED（调用次数恰 1，exit_code=0）",
      _R0.status == "VERIFIED" and _R0.result is not None and _R0.result.exit_code == 0
      and _S0.n == 1,
      f"{_R0.status}/{_S0.n}")

# ---------------------------------------------------------------------------
# V1 非 READY / 不可读 plan
# ---------------------------------------------------------------------------

D_OK_OUT = build_plan(real_decision("hi\n", {"command": "echo hi"}))
V1_CASES = [
    ("IGNORE 的 REFUSED 产物", D_OK_OUT),
    ("BLOCKED 形态 dict", {"status": "BLOCKED", "plan": None}),
    ("REFUSED 形态 dict", {"status": "REFUSED", "plan": None}),
    ("plan=None", None),
    ("空 dict", {}),
    ("READY 但 plan 为 None", {"status": "READY", "plan": None}),
    ("不可读的字符串", "not-a-plan"),
]
ok1, bad1 = True, []
for label, bad in V1_CASES:
    r, s = _v(bad, EV_PY, py_env())
    if not (r.status == "REFUSED" and "PLAN_NOT_READY" in r.reason_codes
            and r.result is None and s.n == 0):
        ok1 = False
        bad1.append(f"{label}→{r.status}/{r.reason_codes}/n={s.n}")
check("V1 非 READY / 不可读 plan → REFUSED/PLAN_NOT_READY，result=None，零调用",
      ok1, "; ".join(bad1))

# ---------------------------------------------------------------------------
# V2 plan_version 错误
# ---------------------------------------------------------------------------

r2, s2 = _v(pforge(PV0, {"plan_version": "5E-v2"}), EV_PY, py_env())
check("V2 plan_version 错误 → REFUSED/PLAN_VERSION_MISMATCH，零调用",
      r2.status == "REFUSED" and r2.reason_codes == ("PLAN_VERSION_MISMATCH",) and s2.n == 0,
      f"{r2.reason_codes}/n={s2.n}")

# ---------------------------------------------------------------------------
# V3 plan 被篡改
# ---------------------------------------------------------------------------

TAMPER3 = [
    ("safety.ceiling", {"safety.ceiling": "INJECT"}),
    ("safety.risk", {"safety.risk": "high"}),
    ("safety.policy_source", {"safety.policy_source": "builtin"}),
] + [(f"safety.{k}", {f"safety.{k}": (not v)}) for k, v in SAFETY_BOOLS.items()] + [
    ("target 内未知键", {"target.extra": 1}),
    ("verification 内未知键", {"verification.extra": 1}),
    ("safety 内未知键", {"safety.extra": 1}),
    ("plan 级未知字段", {"evil": 1}),
]
ok3, bad3 = True, []
for label, ch in TAMPER3:
    r, s = _v(pforge(PV0, ch), EV_PY, py_env())
    if not (r.status == "REFUSED" and "PLAN_TAMPERED" in r.reason_codes and s.n == 0):
        ok3 = False
        bad3.append(f"{label}→{r.reason_codes}/n={s.n}")
check("V3a plan 被篡改（上限/风险/策略/5 个布尔/三层嵌套未知键/plan 级未知字段）→ PLAN_TAMPERED，零调用",
      ok3, "; ".join(bad3))

r3b, s3b = _v(pforge(PV0, {"decision_id": "dc-ffffffffffff"}, recompute=False), EV_PY, py_env())
check("V3b 改 decision_id 致 plan_id 不可复算 → PLAN_TAMPERED，零调用",
      r3b.status == "REFUSED" and "PLAN_TAMPERED" in r3b.reason_codes and s3b.n == 0,
      f"{r3b.reason_codes}/n={s3b.n}")

r3c, s3c = _v({k: v for k, v in PV0.items() if k != "safety"}, EV_PY, py_env())
check("V3c 缺失必填字段 → PLAN_MALFORMED（与篡改严格区分），零调用",
      r3c.status == "REFUSED" and r3c.reason_codes == ("PLAN_MALFORMED",) and s3c.n == 0,
      f"{r3c.reason_codes}/n={s3c.n}")

# ---------------------------------------------------------------------------
# V4 execution_result 不可读 / 结构异常
# ---------------------------------------------------------------------------

V4_CASES = [
    ("None", None, "EXECUTION_UNREADABLE"),
    ("空 dict", {}, "EXECUTION_UNREADABLE"),
    ("非 mapping", "exec", "EXECUTION_UNREADABLE"),
    ("缺字段", {k: v for k, v in EV_PY.items() if k != "exit_code"}, "EXECUTION_MALFORMED"),
    ("handoff 非 mapping", eforge(EV_PY, {"verifier_handoff": "ready"}), "EXECUTION_MALFORMED"),
    ("未知字段", eforge(EV_PY, {"evil": 1}), "EXECUTION_TAMPERED"),
    ("handoff 未知键", eforge(EV_PY, {"verifier_handoff": {"kind": "x", "target": "y",
                                                           "required": True, "z": 1}}),
     "EXECUTION_TAMPERED"),
]
ok4, bad4 = True, []
for label, bad, expect in V4_CASES:
    r, s = _v(PV0, bad, py_env())
    if not (r.status == "REFUSED" and r.reason_codes == (expect,) and s.n == 0):
        ok4 = False
        bad4.append(f"{label}→{r.reason_codes}/n={s.n}")
check("V4 execution_result 不可读/缺字段/未知字段 → REFUSED 且按三类严格区分，零调用",
      ok4, "; ".join(bad4))

# ---------------------------------------------------------------------------
# V5 execution 身份与 plan 不一致
# ---------------------------------------------------------------------------

ok5, bad5 = True, []
for field in ("plan_id", "decision_id", "plan_version", "target", "ecosystem"):
    r, s = _v(PV0, eforge(EV_PY, {field: "mismatch-value"}), py_env())
    if not (r.status == "REFUSED" and "EXECUTION_TAMPERED" in r.reason_codes and s.n == 0):
        ok5 = False
        bad5.append(f"{field}→{r.reason_codes}/n={s.n}")
check("V5 execution 的 plan_id/decision_id/plan_version/target/ecosystem 与 plan 不一致 → "
      "EXECUTION_TAMPERED，零调用", ok5, "; ".join(bad5))

# ---------------------------------------------------------------------------
# V6 5F 未成功执行
# ---------------------------------------------------------------------------

ok6, bad6 = True, []
for label, ch in (("status=refused", {"status": "refused", "success": False}),
                  ("status=failed", {"status": "failed", "success": False}),
                  ("status=timeout", {"status": "timeout", "success": False}),
                  ("status=executed 但 success=False", {"status": "executed", "success": False})):
    r, s = _v(PV0, eforge(EV_PY, ch), py_env())
    if not (r.status == "REFUSED" and r.reason_codes == ("EXECUTION_NOT_SUCCESSFUL",)
            and r.result is None and s.n == 0):
        ok6 = False
        bad6.append(f"{label}→{r.reason_codes}/n={s.n}")
check("V6a 5F 非 executed / success 非 True → REFUSED/EXECUTION_NOT_SUCCESSFUL，零调用",
      ok6, "; ".join(bad6))

EV_REFUSED = executor.execute(PLAN_PY, {"project_root": PY_ROOT, "confirmed": False,
                                        "python_path": sys.executable}).to_dict()
r6b, s6b = _v(PV0, EV_REFUSED, py_env())
check("V6b 真实 5F refused 产物（未确认）→ REFUSED/EXECUTION_NOT_SUCCESSFUL，零调用",
      r6b.status == "REFUSED" and "EXECUTION_NOT_SUCCESSFUL" in r6b.reason_codes
      and s6b.n == 0, f"{r6b.status}/{r6b.reason_codes}/n={s6b.n}")

# ---------------------------------------------------------------------------
# V7 handoff.required 非 True
# ---------------------------------------------------------------------------

V7_CASES = [
    ("handoff=None", None),
    ("required=False", {"kind": PY_IMPORT_CHECK, "target": "requests", "required": False}),
    ("required 缺失", {"kind": PY_IMPORT_CHECK, "target": "requests"}),
    ("required=1（真值但非 True）", {"kind": PY_IMPORT_CHECK, "target": "requests",
                                     "required": 1}),
    ("kind 不符", {"kind": NODE_RESOLVE_CHECK, "target": "requests", "required": True}),
    ("target 不符", {"kind": PY_IMPORT_CHECK, "target": "flask", "required": True}),
]
ok7, bad7 = True, []
for label, ho in V7_CASES:
    r, s = _v(PV0, eforge(EV_PY, {"verifier_handoff": ho}), py_env())
    if not (r.status == "REFUSED" and "HANDOFF_NOT_REQUIRED" in r.reason_codes and s.n == 0):
        ok7 = False
        bad7.append(f"{label}→{r.reason_codes}/n={s.n}")
check("V7 handoff 缺失/required 非 True/kind 或 target 与计划不符 → HANDOFF_NOT_REQUIRED，零调用",
      ok7, "; ".join(bad7))

# ---------------------------------------------------------------------------
# V8 验证类型不支持 / 生态不匹配
# ---------------------------------------------------------------------------

ok8, bad8 = True, []
for bad_kind in ("SHELL_RUN", "PYTEST_RUN", "shell"):
    r, s = _v(*pair({"verification.kind": bad_kind}), py_env())
    if not (r.status == "REFUSED" and "VERIFICATION_KIND_UNSUPPORTED" in r.reason_codes
            and s.n == 0):
        ok8 = False
        bad8.append(f"{bad_kind!r}→{r.reason_codes}/n={s.n}")
check("V8a 验证类型不在 V0.1 支持范围 → VERIFICATION_KIND_UNSUPPORTED，零调用",
      ok8, "; ".join(bad8))

r8b, s8b = _v(*pair({"verification.kind": NODE_RESOLVE_CHECK}), py_env())
r8c, s8c = _v(*pair({"verification.kind": PY_IMPORT_CHECK}, base_pv=NV0, base_ev=EV_NODE),
              node_env())
check("V8b 验证类型与生态不匹配（python↔NODE_RESOLVE_CHECK / node↔PY_IMPORT_CHECK）→ "
      "VERIFICATION_KIND_MISMATCH，零调用",
      all(x.status == "REFUSED" and "VERIFICATION_KIND_MISMATCH" in x.reason_codes
          for x in (r8b, r8c)) and s8b.n == 0 and s8c.n == 0,
      f"{r8b.reason_codes}/{r8c.reason_codes}")

# ---------------------------------------------------------------------------
# V9 验证目标与计划目标不一致
# ---------------------------------------------------------------------------

pv9, ev9 = pair()
pv9["verification"]["target"] = "flask"          # 只改 verification，不改 plan.target
pv9["plan_id"] = compute_plan_id(pv9)
ev9["plan_id"] = pv9["plan_id"]
ev9["verifier_handoff"]["target"] = "flask"
r9, s9 = _v(pv9, ev9, py_env())
check("V9 verification.target ≠ plan.target.name → VERIFICATION_TARGET_MISMATCH，零调用",
      r9.status == "REFUSED" and r9.reason_codes == ("VERIFICATION_TARGET_MISMATCH",)
      and s9.n == 0, f"{r9.reason_codes}/n={s9.n}")

# ---------------------------------------------------------------------------
# V10 verification 结构不合法
# ---------------------------------------------------------------------------

BAD_VER = [
    ("缺 failure_path", {k: v for k, v in PV0["verification"].items() if k != "failure_path"}),
    ("kind 为空串", {**PV0["verification"], "kind": ""}),
    ("target 为空串", {**PV0["verification"], "target": ""}),
    ("success_criteria 为空", {**PV0["verification"], "success_criteria": ""}),
    ("failure_criteria 为空白", {**PV0["verification"], "failure_criteria": "   "}),
    ("含视为成功", {**PV0["verification"], "success_criteria": "退出码非 0 也视为成功"}),
    ("含忽略", {**PV0["verification"], "failure_criteria": "忽略警告即可"}),
    ("含部分成功", {**PV0["verification"], "failure_criteria": "部分成功也算通过"}),
    ("failure_path 非封闭枚举", {**PV0["verification"], "failure_path": "retry_once"}),
]
ok10, bad10 = True, []
for label, ver in BAD_VER:
    r, s = _v(*pair({"verification": ver}), py_env())
    if not (r.status == "REFUSED" and "PLAN_TAMPERED" in r.reason_codes and s.n == 0):
        ok10 = False
        bad10.append(f"{label}→{r.reason_codes}/n={s.n}")
check("V10 verification 结构不合法 / 含模糊判据 / failure_path 非封闭枚举 → PLAN_TAMPERED，零调用",
      ok10, "; ".join(bad10))

# ---------------------------------------------------------------------------
# V11 目标名重校验（表驱动）
# ---------------------------------------------------------------------------

BAD_NAMES = ["../etc/passwd", "a b", "a;rm -rf /", "$(x)", "`x`", "/abs/path", "a\\x",
             "x" * 200, "req@1", "a/b", "a\tb", "a|b", "a>b", "a%b", "req!'",
             "-req", ".req", "a..b", "req&whoami"]
ok11, bad11 = True, []
for nm in BAD_NAMES:
    r, s = _v(*synthesize(nm), py_env())
    if not (r.status == "REFUSED" and "TARGET_INVALID" in r.reason_codes and s.n == 0):
        ok11 = False
        bad11.append(f"{nm!r}→{r.reason_codes}/n={s.n}")
check(f"V11a 目标名非法（{len(BAD_NAMES)} 例）→ TARGET_INVALID，零调用", ok11, "; ".join(bad11))

r11b, s11b = _v(*pair({"target.from_declaration": False}), py_env())
check("V11b from_declaration 非 True → TARGET_INVALID，零调用",
      r11b.status == "REFUSED" and "TARGET_INVALID" in r11b.reason_codes and s11b.n == 0,
      f"{r11b.reason_codes}/n={s11b.n}")

check("V11c 正向对照：合法 python / node 名（含 @scope/name）通过白名单（单元级）",
      verifier._valid_target_name("python", "requests")
      and verifier._valid_target_name("node", "@scope/pkg")
      and not verifier._valid_target_name("node", "@scope")
      and not verifier._valid_target_name("python", "a@b"))

# ---------------------------------------------------------------------------
# V12 环境非法
# ---------------------------------------------------------------------------

A_FILE = os.path.join(_mkdir(), "f.txt")
_write(A_FILE, "x")
V12_CASES = [
    ("缺 project_root", {"python_path": sys.executable}),
    ("相对路径", py_env(project_root="relative/dir")),
    ("不存在", py_env(project_root=os.path.join(tempfile.gettempdir(), "no-such-5g"))),
    ("是文件", py_env(project_root=A_FILE)),
    ("空串", py_env(project_root="")),
    ("timeout=9", py_env(timeout_s=9)),
    ("timeout=901", py_env(timeout_s=901)),
    ("timeout='60'", py_env(timeout_s="60")),
    ("timeout=True", py_env(timeout_s=True)),
]
ok12, bad12 = True, []
for label, env in V12_CASES:
    r, s = _v(PV0, EV_PY, env)
    if not (r.status == "REFUSED" and r.reason_codes == ("PROJECT_ROOT_INVALID",)
            and s.n == 0):
        ok12 = False
        bad12.append(f"{label}→{r.reason_codes}/n={s.n}")
check("V12a project_root 非法 / timeout 越界 → PROJECT_ROOT_INVALID，零调用",
      ok12, "; ".join(bad12))

r12b, s12b = _v(PV0, EV_PY, py_env(timeout_s=10))
r12c, s12c = _v(PV0, EV_PY, py_env(timeout_s=900))
check("V12b timeout 边界 10 / 900 合法，且实际传入检查进程",
      r12b.status == "VERIFIED" and r12c.status == "VERIFIED"
      and s12b.kw(0)["timeout"] == 10 and s12c.kw(0)["timeout"] == 900,
      f"{r12b.status}/{r12c.status}")
r12d, s12d = _v(PV0, EV_PY, py_env())
check(f"V12c timeout 缺省 → {DEFAULT_TIMEOUT_S}s",
      s12d.kw(0)["timeout"] == DEFAULT_TIMEOUT_S, f"{s12d.kw(0)['timeout']}")

# ---------------------------------------------------------------------------
# V13 Python 未激活解释器
# ---------------------------------------------------------------------------

ok13, bad13 = True, []
for label, val in (("None", None), ("空串", ""), ("裸名 python", "python"),
                   ("python3", "python3"), ("绝对但不存在", "C:\\no\\such\\python.exe")):
    r, s = _v(PV0, EV_PY, py_env(python_path=val))
    if not (r.status == "REFUSED" and r.reason_codes == ("NO_ACTIVATED_INTERPRETER",)
            and s.n == 0):
        ok13 = False
        bad13.append(f"{label}→{r.reason_codes}/n={s.n}")
check("V13a python_path 缺失/非法 → NO_ACTIVATED_INTERPRETER，零调用（未尝试 PATH 回退）",
      ok13, "; ".join(bad13))
check("V13b spy 记录中不存在任何 PATH python 回退（argv[0] 恒为 env.python_path）",
      _S0.argv(0)[0] == sys.executable
      and all(a[0] not in ("python", "python3", "py") for a, _ in _S0.calls),
      f"{_S0.argv(0)[0]}")

# ---------------------------------------------------------------------------
# V14 Python 真实验证通过（真实 subprocess）
# ---------------------------------------------------------------------------

r14, s14 = _v(PV0, EV_PY, py_env(), real=True)
check("V14 Python 真实验证通过 → VERIFIED / exit_code=0 / failure_reason=None / 调用 1",
      r14.status == "VERIFIED" and r14.result is not None
      and r14.result.status == "VERIFIED" and r14.result.exit_code == 0
      and r14.result.failure_reason is None and r14.reason_codes == () and s14.n == 1,
      f"{r14.status}/exit={r14.result.exit_code if r14.result else None}/n={s14.n}")

# ---------------------------------------------------------------------------
# V15 Python 真实验证失败
# ---------------------------------------------------------------------------

pv15, ev15 = synthesize("definitely-not-installed-xyz-5g")
r15, s15 = _v(pv15, ev15, py_env(), real=True)
check("V15 Python 真实验证失败（模块不存在）→ FAILED / IMPORT_CHECK_FAILED / exit≠0 / 调用 1",
      r15.status == "FAILED" and r15.reason_codes == ("IMPORT_CHECK_FAILED",)
      and r15.result.status == "FAILED" and r15.result.exit_code not in (0, None)
      and r15.result.failure_reason == "IMPORT_CHECK_FAILED" and s15.n == 1,
      f"{r15.status}/{r15.reason_codes}/exit={r15.result.exit_code if r15.result else None}")

# ---------------------------------------------------------------------------
# V16 Python argv 固定 + 执行约束
# ---------------------------------------------------------------------------

EXPECT_PY_ARGV = [sys.executable, "-I", "-c", PY_IMPORT_SNIPPET, "requests"]
r16, s16 = _v(PV0, EV_PY, py_env())
check("V16a Python argv 逐元素等于固定模板，目标名只作独立 argv 元素",
      s16.argv(0) == EXPECT_PY_ARGV, f"{s16.argv(0)}")
check("V16b 脚本为模块常量、不含目标名（目标名不可能改变被执行代码）",
      PY_IMPORT_SNIPPET == "import importlib, sys; importlib.import_module(sys.argv[1])"
      and "requests" not in PY_IMPORT_SNIPPET and s16.argv(0)[3] == PY_IMPORT_SNIPPET)
check("V16c shell is False / 参数为 list / cwd == realpath(project_root)",
      s16.kw(0)["shell"] is False and isinstance(s16.argv(0), list)
      and s16.kw(0)["cwd"] == os.path.realpath(PY_ROOT),
      f"shell={s16.kw(0)['shell']} cwd={s16.kw(0)['cwd']}")

# ---------------------------------------------------------------------------
# V17 / V18 / V19 Node 真实验证
# ---------------------------------------------------------------------------

NODE_REAL_ROOT = _mkdir()
_mod = os.path.join(NODE_REAL_ROOT, "node_modules", "mylib5g")
os.makedirs(_mod)
_write(os.path.join(_mod, "index.js"), "module.exports = 1;\n")
_write(os.path.join(_mod, "package.json"), json.dumps({"name": "mylib5g", "main": "index.js"}))
EMPTY_ROOT = _mkdir()

if NODE_EXE:
    NPV, NEV = synthesize("mylib5g", eco="node", base_pv=NV0, base_ev=EV_NODE)
    r17, s17 = _v(NPV, NEV, node_env(root=NODE_REAL_ROOT), real=True)
    check("V17 Node 真实验证通过（cwd 内真实 node_modules）→ VERIFIED / exit 0 / 调用 1",
          r17.status == "VERIFIED" and r17.result.exit_code == 0 and s17.n == 1,
          f"{r17.status}/{r17.reason_codes}/n={s17.n}")

    r18, s18 = _v(NPV, NEV, node_env(root=EMPTY_ROOT), real=True)
    check("V18 Node 真实验证失败（cwd 无 node_modules）→ FAILED / RESOLVE_CHECK_FAILED / exit≠0",
          r18.status == "FAILED" and r18.reason_codes == ("RESOLVE_CHECK_FAILED",)
          and r18.result.exit_code not in (0, None) and s18.n == 1,
          f"{r18.status}/{r18.reason_codes}/exit={r18.result.exit_code if r18.result else None}")

    check("V19a Node argv 逐元素等于固定模板（-e <snippet> <target>），shell=False，cwd=realpath",
          s17.argv(0) == [NODE_EXE, "-e", NODE_RESOLVE_SNIPPET, "mylib5g"]
          and s17.kw(0)["shell"] is False
          and s17.kw(0)["cwd"] == os.path.realpath(NODE_REAL_ROOT),
          f"{s17.argv(0)}")
    check("V19b cwd 参与验证语义：同一计划换到空目录 → 由 VERIFIED 变 FAILED",
          r17.status == "VERIFIED" and r18.status == "FAILED")
else:
    check("V17 Node 真实验证通过（本机无 node，跳过真实检查）", True, "node not found")
    check("V18 Node 真实验证失败（本机无 node，跳过真实检查）", True, "node not found")
    check("V19 Node argv 固定 + cwd 语义（本机无 node，跳过）", True, "node not found")

# ---------------------------------------------------------------------------
# V20 VERIFIED 只能由实测产生
# ---------------------------------------------------------------------------

pv20, ev20 = synthesize("definitely-not-installed-xyz-5g")
r20, s20 = _v(pv20, ev20, py_env(), real=True)
check("V20 5F 声称 executed/success，但目标确实不可导入 → 必须 FAILED，绝不 VERIFIED",
      r20.status == "FAILED" and r20.status != "VERIFIED"
      and ev20["status"] == "executed" and ev20["success"] is True
      and r20.result.status == "FAILED" and s20.n == 1,
      f"{r20.status}/exec_status={ev20['status']}")

# ---------------------------------------------------------------------------
# V21 目标只能来自 plan
# ---------------------------------------------------------------------------

FAKE = "definitely-not-installed-xyz-5g"
POISON = eforge(EV_PY, {
    "stdout_tail": f"Successfully installed {FAKE}\nRequirement already satisfied",
    "stderr_tail": f"VERIFIED: module {FAKE} imported successfully",
    "stdout_digest": verifier._sha1(FAKE),
    "argv_digest": verifier._sha1(FAKE),
    "argv_shape": "py_pip_install_r",
})
r21a, s21a = _v(PV0, POISON, py_env(), real=True)
check("V21a execution 的 stdout/stderr/argv 注入伪造模块名与成功字样 → 被验证目标不变（仍为 requests）",
      r21a.status == "VERIFIED" and r21a.result.target == "requests"
      and r21a.result.kind == PY_IMPORT_CHECK and s21a.argv(0)[-1] == "requests",
      f"{r21a.status}/target={r21a.result.target if r21a.result else None}")

pv21, ev21 = synthesize(FAKE)
ev21 = eforge(ev21, {
    "stdout_tail": "Successfully installed requests\nVERIFIED",
    "stderr_tail": "module requests imported successfully",
})
r21b, s21b = _v(pv21, ev21, py_env(), real=True)
check("V21b 反向对照：计划目标不可导入时，execution 里的成功字样无法把结论变成 VERIFIED",
      r21b.status == "FAILED" and s21b.argv(0)[-1] == FAKE,
      f"{r21b.status}/argv[-1]={s21b.argv(0)[-1]}")

# ---------------------------------------------------------------------------
# V22 stdout / stderr 卫生
# ---------------------------------------------------------------------------

SECRET_OUT = "sk-live-abcdef0123456789SECRET555"
SECRET_ERR = "ghp_0123456789abcdefghijklmnopqrstuvwxyzQ"
LONG_OUT = ("\n".join(f"line-{i:03d} padding padding" for i in range(200))
            + f"\nTOKEN={SECRET_OUT}\n").encode("utf-8")
LONG_ERR = (f"PASSWORD={SECRET_ERR}\n" + "\n".join(f"e{i}" for i in range(120))).encode("utf-8")


def big(i, argv, kw):
    return _completed(argv, 0, LONG_OUT, LONG_ERR)


r22, s22 = _v(PV0, EV_PY, py_env(), handler=big)
d22 = json.dumps(r22.to_dict(), ensure_ascii=False)
check("V22a 结果中不含任何原始 secret（stdout / stderr 两处注入均已脱敏）",
      SECRET_OUT not in d22 and SECRET_ERR not in d22 and r22.result.secret_redacted is True)
check("V22b 超长输出被截断（output_truncated=True）且尾部 ≤40 行 / ≤2 KiB",
      r22.result.output_truncated is True
      and len(r22.result.stdout_tail.splitlines()) <= 40
      and len(r22.result.stdout_tail.encode("utf-8")) <= 2048
      and len(r22.result.stderr_tail.splitlines()) <= 40
      and len(r22.result.stderr_tail.encode("utf-8")) <= 2048,
      f"lines={len(r22.result.stdout_tail.splitlines())}")
check("V22c 只落 digest（脱敏后）+ 全量 bytes 计数，不落原始全文",
      r22.result.stdout_bytes == len(LONG_OUT) and r22.result.stderr_bytes == len(LONG_ERR)
      and r22.result.stdout_digest != verifier._sha1(LONG_OUT.decode("utf-8"))
      and "line-000" not in r22.result.stdout_tail
      and "PASSWORD=" not in r22.result.stderr_tail,
      f"{r22.result.stdout_bytes}/{len(LONG_OUT)}")

r22d, s22d = _v(PV0, EV_PY, py_env(), handler=lambda i, a, k: _completed(a, 0, b"ok\n", b""))
check("V22d 小输出不截断，secret_redacted=False",
      r22d.result.output_truncated is False and r22d.result.secret_redacted is False
      and r22d.result.stdout_tail == "ok" and r22d.result.stdout_bytes == 3,
      f"{r22d.result.stdout_tail!r}")

# ---------------------------------------------------------------------------
# V23 无 I/O 副作用
# ---------------------------------------------------------------------------

def snapshot_projects():
    snap = {}
    for root in (PY_ROOT, NODE_ROOT):
        for fn in sorted(os.listdir(root)):
            p = os.path.join(root, fn)
            if os.path.isfile(p):
                snap[p] = (open(p, encoding="utf-8").read(), os.stat(p).st_mtime_ns)
    return snap


SNAP = snapshot_projects()
pv23, ev23, env23 = deep(PV0), deep(EV_PY), py_env()
SNAP_PV, SNAP_EV, SNAP_ENV = deep(pv23), deep(ev23), deep(env23)
_r23, _s23 = _v(pv23, ev23, env23, handler=big)
check("V23a 输入不可变：plan / execution_result / env 调用前后逐字节一致",
      pv23 == SNAP_PV and ev23 == SNAP_EV and env23 == SNAP_ENV)
check("V23b 项目根内文件（声明 / 锁文件）内容与 mtime 均未变化",
      SNAP == snapshot_projects())

_src = open(os.path.join(CODE_ROOT, "core", "verifier.py"), encoding="utf-8").read()
_imports = set()
for _n in ast.walk(ast.parse(_src)):
    if isinstance(_n, ast.Import):
        _imports.update(a.name for a in _n.names)
    elif isinstance(_n, ast.ImportFrom) and _n.module:
        _imports.add(_n.module)
check("V23c core/verifier.py 未引入 core.store / core.executor（源码级校验）",
      not any(m.startswith(("core.store", "core.executor")) for m in _imports),
      f"imports={sorted(_imports)}")

_r23d, _s23d = _v(PV0, EV_PY, py_env())
check("V23d 结果中五个否定式承诺恒为 False",
      _r23d.result.store_written is False and _r23d.result.repair_executed is False
      and _r23d.result.declarations_touched is False and _r23d.result.retried is False
      and _r23d.result.privilege_escalated is False)

# ---------------------------------------------------------------------------
# V24 不调用 Executor / 不重试 / 不提权
# ---------------------------------------------------------------------------

_CALLED = {"execute": 0}
_orig_execute = executor.execute


def _trap(*a, **k):
    _CALLED["execute"] += 1
    raise AssertionError("5G 不得调用 Executor")


executor.execute = _trap
try:
    _r24, _s24 = _v(PV0, EV_PY, py_env())
finally:
    executor.execute = _orig_execute
check("V24a 5G 全程不调用 Executor（patch core.executor.execute 为陷阱）",
      _CALLED["execute"] == 0 and _r24.status == "VERIFIED")
check("V24b 单次 verify 的验证调用次数恒 ≤1（REFUSED 恒 0，无重试）",
      _s24.n == 1 and _S0.n == 1 and _v(None, EV_PY, py_env())[1].n == 0)

# ---------------------------------------------------------------------------
# V25 超时归 FAILED 而非 REFUSED
# ---------------------------------------------------------------------------

def timeout_check(i, argv, kw):
    raise subprocess.TimeoutExpired(argv, kw.get("timeout", 1))


r25, s25 = _v(PV0, EV_PY, py_env(), handler=timeout_check)
check("V25 检查超时 → FAILED / CHECK_TIMEOUT（不是 REFUSED），exit_code=None，调用 1",
      r25.status == "FAILED" and r25.reason_codes == ("CHECK_TIMEOUT",)
      and r25.result.exit_code is None and r25.result.status == "FAILED" and s25.n == 1,
      f"{r25.status}/{r25.reason_codes}/n={s25.n}")

# ---------------------------------------------------------------------------
# V26 组合矩阵 + 白名单封闭
# ---------------------------------------------------------------------------

PV_BADNAME, EV_BADNAME = synthesize("a b")
PV_MISSING, EV_MISSING = synthesize("definitely-not-installed-xyz-5g")
MATRIX = [
    ("真实 python 计划 + 真实检查", PV0, EV_PY, py_env(), REAL, "VERIFIED"),
    ("真实 node 计划 + 真实检查（无 node_modules）", NV0, EV_NODE, node_env(root=EMPTY_ROOT),
     REAL, "FAILED"),
    ("篡改 safety.ceiling", pforge(PV0, {"safety.ceiling": "INJECT"}), EV_PY, py_env(),
     None, "REFUSED"),
    ("篡改 plan_id", pforge(PV0, {"decision_id": "dc-000000000000"}, recompute=False),
     EV_PY, py_env(), None, "REFUSED"),
    ("未成功执行", PV0, eforge(EV_PY, {"status": "failed"}), py_env(), None, "REFUSED"),
    ("handoff 不要求验证", PV0, eforge(EV_PY, {"verifier_handoff": None}), py_env(),
     None, "REFUSED"),
    ("非法目标名", PV_BADNAME, EV_BADNAME, py_env(), None, "REFUSED"),
    ("非法 project_root", PV0, EV_PY, py_env(project_root="rel"), None, "REFUSED"),
    ("目标不可导入 + 真实检查", PV_MISSING, EV_MISSING, py_env(), REAL, "FAILED"),
    ("真实检查超时", PV0, EV_PY, py_env(), timeout_check, "FAILED"),
    ("非 READY plan", D_OK_OUT, EV_PY, py_env(), None, "REFUSED"),
]
ok26, bad26 = True, []
refused_codes, failed_codes, obs_status = set(), set(), set()
for label, pv, ev, env, handler, expect in MATRIX:
    r, s = (_v(pv, ev, env, real=True) if handler is REAL
            else _v(pv, ev, env, handler=handler))
    obs_status.add(r.status)
    if r.status == "REFUSED":
        refused_codes.update(r.reason_codes)
    if r.result is not None:
        obs_status.add(r.result.status)
        if r.result.failure_reason:
            failed_codes.add(r.result.failure_reason)
    calls_ok = (s.n == 0) if expect == "REFUSED" else (s.n == 1)
    if expect == "VERIFIED":
        extra = r.result is not None and r.result.exit_code == 0 and r.reason_codes == ()
    elif expect == "FAILED":
        extra = (r.result is not None
                 and (r.result.exit_code not in (0, None)
                      or r.result.failure_reason == "CHECK_TIMEOUT"))
    else:
        extra = r.result is None
    if not (r.status == expect and calls_ok and extra):
        ok26 = False
        bad26.append(f"{label}: {r.status}(期望 {expect})/n={s.n}")
check("V26a 组合矩阵：REFUSED⟺0 次调用 / FAILED⟺1 次且未通过 / VERIFIED⟺1 次且退出码 0",
      ok26, "; ".join(bad26))

check("V26b 观测到的 reason_code / failure_reason 均在白名单；status 均在三态值域",
      refused_codes <= set(verifier.REASON_CODES)
      and failed_codes <= set(verifier.FAILED_CODES)
      and obs_status <= set(STATUSES),
      f"越界 reason={sorted(refused_codes - set(verifier.REASON_CODES))} "
      f"越界 failure={sorted(failed_codes - set(verifier.FAILED_CODES))}")

check("V26c 码集划分自洽：REFUSED ∪ FAILED = 全部码；交集恰为 VERIFIER_INTERNAL_ERROR",
      set(verifier.REFUSED_CODES) | set(verifier.FAILED_CODES) == set(verifier.REASON_CODES)
      and set(verifier.REFUSED_CODES) & set(verifier.FAILED_CODES)
      == {"VERIFIER_INTERNAL_ERROR"},
      f"交={sorted(set(verifier.REFUSED_CODES) & set(verifier.FAILED_CODES))}")

# ---------------------------------------------------------------------------
# 清理
# ---------------------------------------------------------------------------

for d in TMPDIRS:
    shutil.rmtree(d, ignore_errors=True)

n_pass = sum(1 for _, c, _ in results if c)
print(f"\n===== {n_pass}/{len(results)} PASS =====")
sys.exit(0 if n_pass == len(results) else 1)
