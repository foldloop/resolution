#!/usr/bin/env python3
"""Step 5E 测试：RepairPlan（core/repair_plan.py）。

覆盖 P1–P18（依 docs/V0.1-Step5E-RepairPlan设计.md 第 9 节）：
  P1 非 AUTO_FIX 拒绝 | P2 授权缺失/不自洽 | P3 版本不符 | P4 仅 dependency
  P5 Python / Node READY | P6 非声明依赖 | P7 非法 policy | P8 缺人工前置条件
  P9 无法定位目标 | P10 禁止动作（结构） | P11 verification 定义 | P12 plan_id 稳定性
  P13 全矩阵 fail-closed | P14 纯函数 / 无 I/O | P15 安全上限 | P16 动作数与确认
  P17 输出卫生 | P18 三态穷尽
"""

import builtins
import copy
import io
import json
import os
import subprocess
import sys
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import FrozenInstanceError, replace
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
CODE_ROOT = os.path.abspath(os.path.join(HERE, ".."))
sys.path.insert(0, CODE_ROOT)

from core.fingerprint import analyze  # noqa: E402
from core.diagnosis import diagnose  # noqa: E402
from core.decision import decide  # noqa: E402
from core.repair_plan import (  # noqa: E402
    ALLOWED_ACTION_KINDS, BLOCKED, ECOSYSTEM_BY_FAILURE_TYPE, MAX_ACTIONS,
    MAX_CHANGE_ACTIONS, NODE_INSTALL_FROM_LOCK, NODE_RESOLVE_CHECK, PLAN_VERSION,
    PY_INSTALL_FROM_DECLARATION, PY_IMPORT_CHECK, READY, REASON_CODES, REASON_TEMPLATES,
    REFUSED, RUNTIME_CHECK_KINDS, STATUSES, build_plan,
)

results = []


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f"  | {detail}" if detail and not ok else ""))


def is_frozen(obj, field):
    try:
        setattr(obj, field, "X")
        return False
    except (FrozenInstanceError, AttributeError):
        return True


# ---------------------------------------------------------------------------
# 语料与真实 5C → 5D → 5E 输入
# ---------------------------------------------------------------------------

CTX = {"cwd": "C:\\proj", "project_root": "C:\\proj", "virtual_env_set": True,
       "shell": "bash.exe", "python_version": "3.13.12", "node_version": "v22.22.2"}
PY_FAIL = ("Traceback (most recent call last):\n  File \"app.py\", line 1, in <module>\n"
           "    import requests\nModuleNotFoundError: No module named 'requests'\n")
NODE_FAIL = ("node:internal/modules/cjs/loader:1078\n  throw err;\n"
             "Error: Cannot find module 'express'\n")
NPM_E404 = "npm ERR! code E404\nnpm ERR! 404 Not Found\n"
HUMAN_PRECONDS = ["目标依赖已在声明文件中存在", "当前环境已激活"]


def policy(pre=HUMAN_PRECONDS):
    return {"mode": "auto_fix_candidate", "required_preconditions": list(pre)}


def real_decision(response, tool_input, exp_policy=None, exp_id="local-fix"):
    """真实链路：analyze → diagnose → decide。"""
    diag = diagnose(analyze("Bash", tool_input, response), context=CTX)
    exp = None if exp_policy is None else {"id": exp_id, "source": "local",
                                           "category": "dependency", "repair_policy": exp_policy}
    return decide(diag, experience=exp)


D_PY = real_decision(PY_FAIL, {"command": "python app.py"}, policy())
D_NODE = real_decision(NODE_FAIL, {"command": "node index.js"}, policy())
D_NOEXP = real_decision(PY_FAIL, {"command": "python app.py"}, None)
D_INJECT = real_decision(PY_FAIL, {"command": "python app.py"},
                         {"mode": "inject", "required_preconditions": ["x"]})
D_OK = real_decision("hi\n", {"command": "echo hi"}, policy())
D_NPM = real_decision(NPM_E404, {"command": "npm install"}, policy())

O_PY = build_plan(D_PY)
O_NODE = build_plan(D_NODE)
O_PY_DICT = build_plan(D_PY.to_dict())
PLAN = O_PY.plan
T = D_PY.to_dict()
BLOB = json.dumps(PLAN.to_dict(), ensure_ascii=False).lower()

check("前置0 D_PY / D_NODE 为 AUTO_FIX 且授权通过",
      D_PY.decision == "AUTO_FIX" and D_NODE.decision == "AUTO_FIX"
      and D_PY.may_enter_repair_plan and D_NODE.may_enter_repair_plan,
      f"{D_PY.decision}/{D_NODE.decision}")
check("前置0b D_NOEXP / D_INJECT / D_OK / D_NPM 决策符合预期",
      (D_NOEXP.decision, D_INJECT.decision, D_OK.decision, D_NPM.decision)
      == ("SUGGEST", "INJECT", "IGNORE", "SUGGEST"),
      f"{D_NOEXP.decision}/{D_INJECT.decision}/{D_OK.decision}/{D_NPM.decision}")

# ---------------------------------------------------------------------------
# P1 非 AUTO_FIX 拒绝进入
# ---------------------------------------------------------------------------
for label, dec in (("IGNORE", D_OK), ("SUGGEST", D_NOEXP), ("INJECT", D_INJECT)):
    o = build_plan(dec)
    check(f"P1 {label} → REFUSED / plan=None / 指明准入失败",
          o.status == REFUSED and o.plan is None and o.reason_codes == ("ADMISSION_FAILED",)
          and o.reasons == (REASON_TEMPLATES["ADMISSION_FAILED"],),
          f"{o.status}/{o.reason_codes}")

# ---------------------------------------------------------------------------
# P2 授权缺失 / 证据不自洽
# ---------------------------------------------------------------------------
o_no_allowed = build_plan({**T, "repair_hint": {"allowed": False, "diagnosis_id": T["diagnosis_id"],
                                               "category": T["category"], "risk": T["risk"]}})
o_no_hint = build_plan({**T, "repair_hint": None})
o_inconsist = build_plan({**T, "repair_hint": {**T["repair_hint"], "risk": "high"}})
check("P2a repair_hint.allowed=False → REFUSED NOT_AUTHORIZED",
      o_no_allowed.status == REFUSED and "NOT_AUTHORIZED" in o_no_allowed.reason_codes
      and o_no_allowed.plan is None)
check("P2b repair_hint 缺失 → REFUSED（mapping 形态按定义重算授权）",
      o_no_hint.status == REFUSED and "NOT_AUTHORIZED" in o_no_hint.reason_codes)
check("P2c 授权证据与顶层字段不自洽（risk 篡改）→ REFUSED NOT_AUTHORIZED",
      o_inconsist.status == REFUSED and "NOT_AUTHORIZED" in o_inconsist.reason_codes)

# ---------------------------------------------------------------------------
# P3 版本不符
# ---------------------------------------------------------------------------
o_ver = build_plan({**T, "decision_policy_version": "5D-v0"})
check("P3 decision_policy_version != 5D-v1 → REFUSED POLICY_VERSION_MISMATCH",
      o_ver.status == REFUSED and o_ver.reason_codes == ("POLICY_VERSION_MISMATCH",)
      and o_ver.plan is None, f"{o_ver.reason_codes}")

# ---------------------------------------------------------------------------
# P4 只有 dependency 能生成
# ---------------------------------------------------------------------------
OTHER_CATS = ("permission", "env_config", "git_state", "path_not_found", "command_not_found",
              "port_occupied", "version_conflict", None)
not_refused = [c for c in OTHER_CATS
               if not (build_plan({**T, "category": c}).status == REFUSED
                       and "CATEGORY_NOT_SUPPORTED" in build_plan({**T, "category": c}).reason_codes)]
check("P4 非 dependency 类别（即使伪造成 AUTO_FIX）一律 REFUSED",
      not not_refused and len(OTHER_CATS) == 8, f"未拒绝: {not_refused}")

# ---------------------------------------------------------------------------
# P5 Python / Node 各一条 READY
# ---------------------------------------------------------------------------
check("P5a Python → python + PY_INSTALL_FROM_DECLARATION + PY_IMPORT_CHECK + 完整前置条件",
      O_PY.status == READY and PLAN.plan_version == PLAN_VERSION
      and PLAN.target == {"ecosystem": "python", "name": "requests", "from_declaration": True}
      and PLAN.actions[0]["kind"] == PY_INSTALL_FROM_DECLARATION
      and PLAN.verification["kind"] == PY_IMPORT_CHECK
      and {p["check_kind"] for p in PLAN.preconditions}
      == {"declared_condition", "manifest_present", "declared_dependency_present",
          "package_manager_available", "env_activated"}
      and {p["check_kind"] for p in PLAN.preconditions} <= set(RUNTIME_CHECK_KINDS),
      f"{O_PY.status}/{PLAN.actions[0]['kind']}/{PLAN.verification['kind']}")
check("P5b Node → node + NODE_INSTALL_FROM_LOCK + NODE_RESOLVE_CHECK + lockfile 前置",
      O_NODE.status == READY and O_NODE.plan.target["ecosystem"] == "node"
      and O_NODE.plan.target["name"] == "express"
      and O_NODE.plan.actions[0]["kind"] == NODE_INSTALL_FROM_LOCK
      and O_NODE.plan.verification["kind"] == NODE_RESOLVE_CHECK
      and any(p["check_kind"] == "lockfile_present" for p in O_NODE.plan.preconditions),
      f"{O_NODE.status}/{O_NODE.plan.actions[0]['kind']}")
check("P5c mapping 形态与 dataclass 形态产出完全一致", O_PY_DICT.to_dict() == O_PY.to_dict())
check("P5d 人工前置条件逐条转写（origin=experience，排在机器条件之前）",
      [p for p in PLAN.preconditions if p["origin"] == "experience"]
      == [{"id": "PREC_HUMAN_01", "check_kind": "declared_condition",
           "statement": HUMAN_PRECONDS[0], "required": True, "origin": "experience"},
          {"id": "PREC_HUMAN_02", "check_kind": "declared_condition",
           "statement": HUMAN_PRECONDS[1], "required": True, "origin": "experience"}])

# ---------------------------------------------------------------------------
# P6 非声明依赖
# ---------------------------------------------------------------------------
no_entity = build_plan({**T, "supported_by": [e for e in T["supported_by"]
                                              if not e.startswith("key_entity=")]})
check("P6a supported_by 无 key_entity → BLOCKED NO_TARGET / 零计划",
      no_entity.status == BLOCKED and no_entity.reason_codes == ("NO_TARGET",)
      and no_entity.plan is None, f"{no_entity.status}/{no_entity.reason_codes}")
check("P6b READY 计划必含 declared_dependency_present（只修已声明依赖的强制落点）",
      any(p["check_kind"] == "declared_dependency_present" and p["target"] == "requests"
          and p["required"] is True for p in PLAN.preconditions))

# ---------------------------------------------------------------------------
# P7 非法 repair_policy
# ---------------------------------------------------------------------------
pol_cases = {
    "policy_source=builtin": {**T, "policy_source": "builtin"},
    "policy_source=default": {**T, "policy_source": "default"},
    "mode=inject": {**T, "repair_policy": {"mode": "inject",
                                           "required_preconditions": HUMAN_PRECONDS}},
    "mode=none": {**T, "repair_policy": {"mode": "none",
                                         "required_preconditions": HUMAN_PRECONDS}},
    "repair_policy=None": {**T, "repair_policy": None},
}
bad_pol = {k: build_plan(v) for k, v in pol_cases.items()}
check("P7a 非 local / 非 auto_fix_candidate / policy 缺失 → REFUSED POLICY_NOT_LOCAL_AUTOFIX",
      all(o.status == REFUSED and "POLICY_NOT_LOCAL_AUTOFIX" in o.reason_codes
          and o.plan is None for o in bad_pol.values()),
      f"{ {k: list(v.reason_codes) for k, v in bad_pol.items()} }")

o_pre_str = build_plan({**T, "repair_policy": {"mode": "auto_fix_candidate",
                                               "required_preconditions": "not-a-list"}})
o_pre_bad = build_plan({**T, "repair_policy": {"mode": "auto_fix_candidate",
                                               "required_preconditions": ["ok", 42]}})
o_pre_blank = build_plan({**T, "repair_policy": {"mode": "auto_fix_candidate",
                                                 "required_preconditions": ["   "]}})
check("P7b required_preconditions 结构非法（非列表 / 含非字符串 / 空白）→ REFUSED POLICY_INVALID",
      all(o.status == REFUSED and "POLICY_INVALID" in o.reason_codes and o.plan is None
          for o in (o_pre_str, o_pre_bad, o_pre_blank)),
      f"{list(o_pre_str.reason_codes)}/{list(o_pre_bad.reason_codes)}/{list(o_pre_blank.reason_codes)}")

# ---------------------------------------------------------------------------
# P8 缺人工前置条件
# ---------------------------------------------------------------------------
o_empty_pre = build_plan({**T, "repair_policy": {"mode": "auto_fix_candidate",
                                                 "required_preconditions": []}})
check("P8 required_preconditions 为空 → BLOCKED NO_DECLARED_PRECONDITIONS / 零计划",
      o_empty_pre.status == BLOCKED
      and o_empty_pre.reason_codes == ("NO_DECLARED_PRECONDITIONS",)
      and o_empty_pre.plan is None, f"{o_empty_pre.status}/{o_empty_pre.reason_codes}")

# ---------------------------------------------------------------------------
# P9 无法定位目标
# ---------------------------------------------------------------------------
o_npm = build_plan({**T, "failure_type": "NPM_ERROR"})
o_future = build_plan({**T, "failure_type": "SOME_FUTURE_TYPE"})
check("P9a NPM_ERROR / 未知 failure_type → BLOCKED ECOSYSTEM_UNKNOWN / 零计划",
      o_npm.status == BLOCKED and "ECOSYSTEM_UNKNOWN" in o_npm.reason_codes
      and o_future.status == BLOCKED and "ECOSYSTEM_UNKNOWN" in o_future.reason_codes
      and o_npm.plan is None and o_future.plan is None
      and "NPM_ERROR" not in ECOSYSTEM_BY_FAILURE_TYPE,
      f"{list(o_npm.reason_codes)}/{list(o_future.reason_codes)}")
o_no_ids = build_plan({**T, "decision_id": None, "diagnosis_id": None,
                       "repair_hint": {**T["repair_hint"], "diagnosis_id": None}})
check("P9b 缺 diagnosis_id / decision_id（且授权证据自洽）→ BLOCKED MISSING_IDS",
      o_no_ids.status == BLOCKED and "MISSING_IDS" in o_no_ids.reason_codes,
      f"{o_no_ids.status}/{list(o_no_ids.reason_codes)}")

# ---------------------------------------------------------------------------
# P10 禁止动作（结构性断言）
# ---------------------------------------------------------------------------
# 注意：不把 "|" / ">" 列为危险串——证据里的 fingerprint（如 PYTHON_DEP|requests）
# 属 5D 白名单投影，是合法内容；只检查真正的命令构造与危险动作语义。
FORBIDDEN = ("shell", "sudo", "runas", "rm ", "del ", "chmod", "git push", "commit",
             "--save", "&&", "||", "$(", "-rf", "uninstall", "curl ", "wget ")
forbidden_hits = [f for f in FORBIDDEN if f in BLOB]
check("P10a actions 为封闭 kind + argv_hint 恒 None + 不触碰声明 + 必须确认",
      all(a["kind"] in ALLOWED_ACTION_KINDS and a["argv_hint"] is None
          and a["touches_declarations"] is False and a["requires_confirmation"] is True
          for a in PLAN.actions) and len(ALLOWED_ACTION_KINDS) == 2)
check("P10b 计划 JSON 不含任何命令串 / 危险构造", not forbidden_hits, f"命中: {forbidden_hits}")
check("P10c 计划不含可执行命令字段（无 command / shell / argv 实值）",
      not any(k in json.dumps(PLAN.to_dict()) for k in ('"command"', '"shell"', '"argv":',
                                                        '"cmd":', '"script":'))
      and PLAN.actions[0]["argv_hint"] is None)

# ---------------------------------------------------------------------------
# P11 verification 定义
# ---------------------------------------------------------------------------
VAGUE = ("视为成功", "忽略", "部分成功", "optional", "可跳过")
v = PLAN.verification
check("P11a verification 判据明确、target 与安装目标一致、含 failure_path",
      v["kind"] == PY_IMPORT_CHECK and v["target"] == PLAN.target["name"]
      and v["failure_path"] == "report_failure_no_retry"
      and bool(v["success_criteria"]) and bool(v["failure_criteria"]))
vague_hits = [w for w in VAGUE if w in json.dumps(v, ensure_ascii=False)]
check("P11b verification 文本无模糊判据", not vague_hits, f"命中: {vague_hits}")
check("P11c failure_behavior 明确否认部分成功与提权补救",
      PLAN.failure_behavior == {"on_precondition_failure": "abort_before_change",
                                "on_execution_failure": "stop_no_retry",
                                "on_verification_failure": "report_failure_no_retry",
                                "partial_success": False, "escalate_privilege": False})
check("P11d rollback 不自动、需人工",
      PLAN.rollback["automatic"] is False and PLAN.rollback["requires_human"] is True
      and PLAN.rollback["mode"] == "none_needed"
      and O_NODE.plan.rollback["mode"] == "restore_from_lock")

# ---------------------------------------------------------------------------
# P12 plan_id 稳定性
# ---------------------------------------------------------------------------
d_hist = replace(D_PY, history_count=D_PY.history_count + 7)
o_hist = build_plan(d_hist)
check("P12a 同输入 → 同 plan_id（dataclass / mapping 一致）+ 格式 rp-<12hex>",
      O_PY.plan.plan_id == build_plan(D_PY).plan.plan_id == O_PY_DICT.plan.plan_id
      and PLAN.plan_id.startswith("rp-") and len(PLAN.plan_id) == 15,
      f"{PLAN.plan_id}")
check("P12b 改 decision_id → plan_id 变化",
      build_plan({**T, "decision_id": "dc-000000000000"}).plan.plan_id != PLAN.plan_id)
check("P12c 改 history_count（同一处置）→ plan_id 不变",
      o_hist.plan.plan_id == PLAN.plan_id and d_hist.decision_id == D_PY.decision_id)
check("P12d 不同 ecosystem → 不同 plan_id", O_NODE.plan.plan_id != PLAN.plan_id)

# ---------------------------------------------------------------------------
# P13 全矩阵 fail-closed（真实 5D 输出的 864 组合）
# ---------------------------------------------------------------------------
ALL_CATS = ("dependency", "path_not_found", "command_not_found", "port_occupied",
            "version_conflict", "env_config", "permission", "git_state", "unknown_cat")
EXPS = (None,
        {"id": "b", "source": "builtin", "category": "dependency"},
        {"id": "l-bare", "source": "local", "category": "dependency"},
        {"id": "l-fix", "source": "local", "category": "dependency", "repair_policy": policy()})

MATRIX = []
for cat in ALL_CATS:
    for status in ("diagnosed", "ambiguous", "insufficient_evidence", "unsupported"):
        for conf in ("high", "medium", "low"):
            for exp in EXPS:
                for hist in (0, 1):
                    real = decide({"diagnosis_id": "dx-m", "decision_id": "dc-m",
                                   "failure_type": "PYTHON_DEP", "category": cat, "status": status,
                                   "confidence": conf, "history_count": hist,
                                   "candidates": ({"cause": "c"},)},
                                  experience=exp)
                    MATRIX.append({**real.to_dict(),
                                   "supported_by": ("key_entity=requests",)})

READY_CASES = [(i, build_plan(i)) for i in MATRIX]
readies = [(i, o) for i, o in READY_CASES if o.status == READY]


def expected_ready(i):
    return (i.get("decision") == "AUTO_FIX"
            and (i.get("repair_hint") or {}).get("allowed") is True
            and i.get("decision_policy_version") == "5D-v1"
            and i.get("category") == "dependency"
            and i.get("risk") == "low" and i.get("confidence") == "high"
            and i.get("ceiling") == "AUTO_FIX"
            and i.get("policy_source") == "local"
            and (i.get("repair_policy") or {}).get("mode") == "auto_fix_candidate"
            and bool((i.get("repair_policy") or {}).get("required_preconditions"))
            and any(str(e).startswith("key_entity=") for e in (i.get("supported_by") or ())))


mismatch = [(i.get("category"), i.get("decision"), o.status)
            for i, o in READY_CASES if (o.status == READY) != expected_ready(i)]
check("P13a READY ⟺ 准入 + 结构条件全部满足（864 组合穷尽，无反例）",
      not mismatch and len(READY_CASES) == 864, f"反例={mismatch[:3]} 规模={len(READY_CASES)}")
check("P13b READY 计划全部满足安全不变量", bool(readies)
      and all(o.plan.category == "dependency" and o.plan.safety["risk"] == "low"
              and o.plan.safety["ceiling"] == "AUTO_FIX"
              and len(o.plan.actions) <= MAX_ACTIONS for _, o in readies),
      f"READY 数量={len(readies)}")
check("P13c 非 READY 一律零计划（无半成品计划）",
      all(o.plan is None for _, o in READY_CASES if o.status != READY))
# 本矩阵所有行都带 key_entity 且（命中 local policy 时）前置条件非空 → 矩阵内不会出现 BLOCKED；
# BLOCKED 由"结构条件不足"的专门用例产出（P6a / P8 / P9a），两态分别验证。
matrix_statuses = {o.status for _, o in READY_CASES}
check("P13d 矩阵产出 READY/REFUSED；BLOCKED 由结构条件不足用例产出",
      matrix_statuses == {READY, REFUSED}
      and {no_entity.status, o_empty_pre.status, o_npm.status} == {BLOCKED},
      f"矩阵={sorted(matrix_statuses)} BLOCKED 用例={[no_entity.status, o_empty_pre.status, o_npm.status]}")

# ---------------------------------------------------------------------------
# P14 纯函数 / 无 I/O
# ---------------------------------------------------------------------------
def _boom(*a, **k):
    raise AssertionError("build_plan 不允许任何 I/O")


snap_cls, snap_dict = copy.deepcopy(D_PY), copy.deepcopy(D_PY.to_dict())
buf_out, buf_err = io.StringIO(), io.StringIO()
with mock.patch.object(builtins, "open", _boom), \
        mock.patch.object(subprocess, "run", _boom), \
        mock.patch.object(subprocess, "Popen", _boom), \
        mock.patch.object(os, "system", _boom), \
        redirect_stdout(buf_out), redirect_stderr(buf_err):
    o_noio = build_plan(D_PY)
    o_noio_dict = build_plan(D_PY.to_dict())
check("P14a 禁用 open/subprocess 后仍可生成计划（无 I/O）",
      o_noio.to_dict() == O_PY.to_dict() and o_noio_dict.to_dict() == O_PY.to_dict())
check("P14b 不产生 stdout / stderr", buf_out.getvalue() == "" and buf_err.getvalue() == "")
check("P14c 输入对象未被修改（dataclass 与 mapping 双形态）",
      D_PY == snap_cls and D_PY.to_dict() == snap_dict)
check("P14d 结果对象为 frozen dataclass（PlanOutcome 与 RepairPlan）",
      is_frozen(o_noio, "status") and is_frozen(PLAN, "plan_id"))

# ---------------------------------------------------------------------------
# P15 安全上限
# ---------------------------------------------------------------------------
check("P15a safety 快照与输入逐字一致（ceiling / decision_id / risk / policy_source）",
      PLAN.safety["ceiling"] == D_PY.ceiling and PLAN.safety["decision_id"] == D_PY.decision_id
      and PLAN.safety["risk"] == D_PY.risk and PLAN.safety["policy_source"] == D_PY.policy_source)
o_tamper = build_plan({**T, "ceiling": "INJECT",
                       "ceiling_parts": {"eligibility": "AUTO_FIX", "risk_cap": "INJECT",
                                         "policy": "AUTO_FIX"}})
check("P15b 上限快照被篡改（ceiling=INJECT）→ REFUSED CEILING_MISMATCH / 零计划",
      o_tamper.status == REFUSED and "CEILING_MISMATCH" in o_tamper.reason_codes
      and o_tamper.plan is None)
escalation_marks = [k for k in ("force", "override", "bypass", "auto_approve", "escalate\": true")
                    if k in json.dumps(PLAN.to_dict(), ensure_ascii=False).lower()]
check("P15c 计划不存在可提升等级的字段（唯一 escalate 类键是否定式声明）",
      not escalation_marks
      and PLAN.failure_behavior.get("escalate_privilege") is False,
      f"命中: {escalation_marks}")
check("P15d 计划不含提权 / git / 删除语义",
      PLAN.safety["privilege_escalation"] is False and PLAN.safety["git_operations"] is False
      and PLAN.safety["declarations_read_only"] is True and PLAN.safety["no_command_strings"] is True)

# ---------------------------------------------------------------------------
# P16 动作数量与确认
# ---------------------------------------------------------------------------
change_actions = [a for a in PLAN.actions if a["changes_state"]]
check("P16 变更型动作 ≤ 1、actions ≤ 2、且必须人工确认",
      len(PLAN.actions) <= MAX_ACTIONS and len(change_actions) <= MAX_CHANGE_ACTIONS
      and change_actions and all(a["requires_confirmation"] is True for a in change_actions))

# ---------------------------------------------------------------------------
# P17 输出卫生
# ---------------------------------------------------------------------------
RAW_MARKERS = ("Traceback", "ModuleNotFoundError", "python app.py", "node index.js", "C:\\proj",
               "import requests", "npm ERR", "E404", "express'")
raw_hits = [m for m in RAW_MARKERS if m in json.dumps(PLAN.to_dict(), ensure_ascii=False)]
check("P17a 计划中无 raw event 文本", not raw_hits, f"命中: {raw_hits}")
check("P17b reasons 全部来自固定模板",
      all(r in set(REASON_TEMPLATES.values())
          for o in (O_PY, O_NODE, o_no_allowed, o_npm, o_empty_pre) for r in o.reasons))
check("P17c evidence_refs 只含 supported_by 与 experience 引用",
      all(e in D_PY.supported_by or e.startswith("experience:") for e in PLAN.evidence_refs)
      and PLAN.evidence_refs[-1] == "experience:local-fix", f"{PLAN.evidence_refs}")
check("P17d 序列化字段集合固定（与设计一致）",
      set(PLAN.to_dict()) == {"plan_id", "plan_version", "diagnosis_id", "decision_id", "category",
                              "repair_policy", "target", "preconditions", "actions", "verification",
                              "rollback", "failure_behavior", "safety", "evidence_refs"})

# ---------------------------------------------------------------------------
# P18 三态穷尽
# ---------------------------------------------------------------------------
EDGE_INPUTS = [None, "str", 42, {}, {"decision": None}, {"decision": "AUTO_FIX"}, T,
               {**T, "repair_hint": None}, {**T, "supported_by": None},
               {**T, "failure_type": "NPM_ERROR"}, D_PY, D_OK, D_NPM, O_PY.plan]
edge = [build_plan(x) for x in EDGE_INPUTS]
check("P18a 任意输入 status ∈ {READY, BLOCKED, REFUSED}",
      all(o.status in STATUSES for o in edge), f"{[o.status for o in edge]}")
check("P18b 非 READY ⇔ plan is None（不存在半成品计划）",
      all((o.plan is None) == (o.status != READY) for o in edge)
      and all((o.plan is None) == (o.status != READY) for _, o in READY_CASES))
check("P18c reason_codes 全在白名单内，且非 READY 时非空",
      all(set(o.reason_codes) <= set(REASON_CODES) for o in edge + [x for _, x in READY_CASES])
      and all(o.reason_codes for o in edge if o.status != READY))
check("P18d READY 时 reason_codes / reasons 为空且 is_ready=True",
      O_PY.reason_codes == () and O_PY.reasons == () and O_PY.is_ready is True)

o_risk = build_plan({**T, "risk": "medium",
                     "repair_hint": {**T["repair_hint"], "risk": "medium"}})
ALL_OUTCOMES = edge + [x for _, x in READY_CASES] + [
    o_no_allowed, o_inconsist, o_ver, o_tamper, o_risk, o_pre_str, o_pre_bad, o_pre_blank,
    o_empty_pre, no_entity, o_npm, o_future, o_no_ids, o_hist, *bad_pol.values(),
]
produced = {c for o in ALL_OUTCOMES for c in o.reason_codes}
check("P18e reason_codes 白名单无死码：全部 code 都有可达路径",
      produced == set(REASON_CODES),
      f"未产出={sorted(set(REASON_CODES) - produced)} 越界={sorted(produced - set(REASON_CODES))}")

# ---------------------------------------------------------------------------
n_pass = sum(1 for _, c, _ in results if c)
print(f"\n===== {n_pass}/{len(results)} PASS =====")
sys.exit(0 if n_pass == len(results) else 1)
