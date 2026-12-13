"""Decision Explanation（V0.1 Milestone 4）——**纯投影，零新判定**。

本模块回答第二个问题：**"这个决定凭什么？"**

铁律：**解释只能复述 5D 真正评估过的条件，绝不补一条它没算过的理由。**
因此本模块**不重新决策、不重新打分、不推断意图**，只做三件事：

  1. **逐字透传**：`decision` / `context_verdict` / `repair_verdict` / `next_stage` /
     `reason_codes` 全部按原值输出；每条原因的文字直接取
     `core.decision.REASON_TEMPLATES` 的固定模板（不另写一套文案）。
  2. **标出它是哪条规则产生的**：`CODE_META` 把原因码映射回 5D 的规则
     （`C1`–`C8` 属上下文轴，`P1` 属修复轴，其余是 notices）。
     这张表是**静态对照表**，不是重新推导。
  3. **核对授权条件**：用 `DecisionResult` 里已有的字段，逐条核对修复轴授权（P1）要求的
     5 个条件 —— 这才是"为什么不是 AUTO_FIX"的**真实**答案
     （未满足的那一条就是答案）。字段缺失时标 `unknown` 并写进 `limits`，**不猜**。

**spec 示例里的两条原因没有实现**（它们不是 5D 的输入，写出来就是虚假原因）：
  - 「preconditions passed」——前置条件是 **5E 生成 / 5F 执行**阶段的事，5D 不评估；
  - 「previous verification succeeded」——"上一次修好过"是**历史统计**，5D 不读它
    （那是 Milestone 4 的 trust 层展示的东西，且**不参与**判定）。
  真实原因见 `T14` 的断言。

边界：纯函数。不 import Store、不读写文件、不起进程、无网络、无 LLM、不修改输入。
"""

from core import decision as D
from core import repair_plan as RP
from core import trust as T

# ---------------------------------------------------------------------------
# 解释的来源（如实标注"这份解释是从哪儿读出来的"）
# ---------------------------------------------------------------------------

SOURCE_DECISION_RESULT = "decision_result"   # 手里有完整的 DecisionResult
SOURCE_HOOK_LOG = "hook_log"                 # 只有 hook.log 的 pipeline 行（字段有缺）
SOURCE_PLAN_SNAPSHOT = "plan_snapshot"       # 只有确认请求里的计划快照（原因码没落库）

SOURCES = (SOURCE_DECISION_RESULT, SOURCE_HOOK_LOG, SOURCE_PLAN_SNAPSHOT)

# ---------------------------------------------------------------------------
# 轴归属 + 规则出处（静态对照表；T14d 断言它覆盖 decision.py 的全部原因码）
# ---------------------------------------------------------------------------

AXIS_REPAIR = "repair"      # 轴 2：允不允许进入修复链路
AXIS_CONTEXT = "context"    # 轴 1：往 Agent 上下文放不放东西
AXIS_NOTICE = "notice"      # 附加说明 / 审计提示，不是主因

#: 原因码 → (轴, decision.py 里的规则)
CODE_META = {
    "NOT_A_FAILURE": (AXIS_CONTEXT, "C1"),
    "UNSUPPORTED_TYPE": (AXIS_CONTEXT, "C2"),
    "EXPERIENCE_BACKED": (AXIS_CONTEXT, "C2 / C6 / C7"),
    "NEED_MORE_EVIDENCE": (AXIS_CONTEXT, "C6"),
    "POLICY_INVALID": (AXIS_CONTEXT, "C4"),
    "POLICY_RESTRICTED": (AXIS_CONTEXT, "C5"),
    "NO_EXPERIENCE_TO_INJECT": (AXIS_CONTEXT, "C3"),
    "FIRST_OCCURRENCE_LOW_CONFIDENCE": (AXIS_CONTEXT, "C8"),
    "POLICY_ALLOWS_AUTOFIX": (AXIS_REPAIR, "P1"),
    "CEILING_ASSERT": (AXIS_REPAIR, "P1（fail-safe 出口）"),
    "POLICY_IGNORED_BUILTIN": (AXIS_NOTICE, "notices"),
    "EXPERIENCE_CATEGORY_MISMATCH": (AXIS_NOTICE, "notices"),
    "POLICY_DOWNGRADED_BY_RISK_CAP": (AXIS_NOTICE, "notices"),
    "NO_CANDIDATES": (AXIS_NOTICE, "历史遗留码（当前规则表不产出）"),
    "NO_RULE_MATCHED": (AXIS_NOTICE, "历史遗留码（当前规则表不产出）"),
}

#: 原因码 → 轴（由 CODE_META 派生，保证两表永不背离）
CODE_AXIS = {code: meta[0] for code, meta in CODE_META.items()}

# ---------------------------------------------------------------------------
# 修复轴授权的真实条件（= decision.py 的 P1；常量从 decision / repair_plan 只读复用）
# ---------------------------------------------------------------------------

REQUIRED_STATUS = "diagnosed"

#: (条件名, 要求值)。顺序 = P1 的书写顺序。
AUTH_CONDITIONS = (
    ("status", REQUIRED_STATUS),
    ("confidence", RP.REQUIRED_CONFIDENCE),
    ("risk", RP.REQUIRED_RISK),
    ("experience.source", RP.REQUIRED_POLICY_SOURCE),
    ("repair_policy.mode", RP.REQUIRED_POLICY_MODE),
)

#: 条件的字段出处（写清楚"从哪儿读的"，避免读者以为在猜）
CONDITION_FIELDS = {
    "status": "DecisionResult.status（hook.log 里同值的字段名是 diagnosis_status）",
    "confidence": "DecisionResult.confidence",
    "risk": "DecisionResult.risk",
    "experience.source": "experience.source（命中的经验条目）或 DecisionResult.policy_source",
    "repair_policy.mode": "DecisionResult.repair_policy.mode 或 experience.repair_policy.mode",
}

#: 决策档位的人话（固定描述，不含因果断言）
SUMMARY = {
    "AUTO_FIX": "允许进入修复链路（生成计划），并把经验注入 Agent 上下文；**本身不执行**任何动作。",
    "INJECT": "只把经验注入 Agent 上下文：给排查方向，不授权修复。",
    "SUGGEST": "只留给人查看：不注入 Agent 上下文，也不进入修复链路。",
    "IGNORE": "不采取任何动作：既不注入，也不生成计划。",
}
SUMMARY_UNKNOWN = "决策值不在四档值域内。"

LIMIT_NO_REASONS = "原因码没有随记录落库（只出现在 runtime/hook.log 的 pipeline 行）——本解释只能给出授权条件核对。"
LIMIT_DECISION_DERIVED = ("decision 未直接记录；由『存在 READY 计划』反推为 AUTO_FIX"
                          "（5E 只对该档生成计划）。")
LIMIT_VERDICTS_DERIVED = "两轴结论未随记录落库；由 ALLOW ⟹ INJECT 这一条不变量反推。"


def _get(node, name, default=None):
    """duck-typing 取值（DecisionResult / dict 都能读）。"""
    if node is None:
        return default
    if isinstance(node, dict):
        return node.get(name, default)
    return getattr(node, name, default)


def _str_or_none(v):
    return v if isinstance(v, str) and v else None


# ---------------------------------------------------------------------------
# 条件核对
# ---------------------------------------------------------------------------

def _actuals(view, experience):
    """把授权条件的"实际值"从**已有字段**里读出来；读不到就是 None（不猜）。"""
    exp = experience if isinstance(experience, dict) else {}
    policy = _get(view, "repair_policy")
    policy_mode = None
    if isinstance(policy, dict):
        policy_mode = _str_or_none(policy.get("mode"))
    if policy_mode is None:
        exp_policy = exp.get("repair_policy")
        if isinstance(exp_policy, dict):
            policy_mode = _str_or_none(exp_policy.get("mode"))
    # experience.source 优先取经验条目；没有条目时退回 5D 自己记录的 policy_source
    # （`_policy_ceiling` 的输出就来自经验来源：local / builtin / default，语义一一对应）
    exp_source = _str_or_none(exp.get("source")) or _str_or_none(_get(view, "policy_source"))
    return {
        # status 与 DecisionResult.status 同值（5D 的 status 就取自 diagnosis.status），
        # hook.log 里它叫 diagnosis_status —— 同一个值的两个名字，不是两次推断。
        "status": (_str_or_none(_get(view, "status"))
                   or _str_or_none(_get(view, "diagnosis_status"))),
        "confidence": _str_or_none(_get(view, "confidence")),
        "risk": _str_or_none(_get(view, "risk")),
        "experience.source": exp_source,
        "repair_policy.mode": policy_mode,
    }


def _conditions(view, experience):
    actuals = _actuals(view, experience)
    out = []
    for name, required in AUTH_CONDITIONS:
        actual = actuals.get(name)
        out.append({
            "name": name,
            "required": required,
            "actual": actual,
            "ok": None if actual is None else (actual == required),
            "from": CONDITION_FIELDS[name],
        })
    return out


def _unmet_text(name, required, actual):
    if actual is None:
        return "%s：需要 %s，本记录未记录该项（无法核对）" % (name, required)
    return "%s：需要 %s，实际 %s" % (name, required, actual)


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------

def explain_decision(view, experience=None, trust=None, source=None):
    """把一份**已经产生的**决策投影成可读解释（纯函数）。

    view       : `DecisionResult`（首选）或任何同字段的 mapping ——
                 例如 `runtime/hook.log` 里 `kind="pipeline"` 的那一行。
    experience : 命中的经验条目（可选）。用来补齐 `experience.source` / `policy.mode`
                 ——这两个字段在 hook.log 里没有。
    trust      : `core.trust.profile()` 的结果（可选）。只用于**展示**该经验的可信等级，
                 不参与任何判定（T20 断言带上它不改变解释的结论）。
    source     : 覆盖来源标注；默认按输入类型判断。

    返回 dict（键固定，便于 CLI / 页面直接渲染）。
    """
    if source is None:
        source = SOURCE_HOOK_LOG if isinstance(view, dict) else SOURCE_DECISION_RESULT

    decision = _str_or_none(_get(view, "decision"))
    codes = [c for c in (_get(view, "reason_codes") or ()) if isinstance(c, str)]

    reasons = []
    for code in codes:
        axis, rule = CODE_META.get(code, (AXIS_NOTICE, "未登记的码"))
        reasons.append({"code": code, "text": D.REASON_TEMPLATES.get(code, ""),
                        "axis": axis, "rule": rule})

    conditions = _conditions(view, experience)
    unmet = [_unmet_text(c["name"], c["required"], c["actual"])
             for c in conditions if c["ok"] is not True]
    limits = ["%s：需要 %s，但本记录未记录该项 —— 解释不完整（不是『条件不满足』）"
              % (c["name"], c["required"]) for c in conditions if c["ok"] is None]

    evidence = {}
    for field, val in (("decision", decision),
                       ("context_verdict", _str_or_none(_get(view, "context_verdict"))),
                       ("repair_verdict", _str_or_none(_get(view, "repair_verdict"))),
                       ("next_stage", _str_or_none(_get(view, "next_stage"))),
                       ("status", _str_or_none(_get(view, "status"))),
                       ("confidence", _str_or_none(_get(view, "confidence"))),
                       ("risk", _str_or_none(_get(view, "risk"))),
                       ("category", _str_or_none(_get(view, "category"))),
                       ("failure_type", _str_or_none(_get(view, "failure_type"))),
                       ("policy_source", _str_or_none(_get(view, "policy_source"))),
                       ("experience_id", _str_or_none(_get(view, "experience_id"))),
                       ("diagnosis_id", _str_or_none(_get(view, "diagnosis_id"))),
                       ("decision_id", _str_or_none(_get(view, "decision_id"))),
                       ("stage", _str_or_none(_get(view, "stage"))),
                       ("stopped_reason", _str_or_none(_get(view, "stopped_reason")))):
        if val is not None:
            evidence[field] = val
    hist = _get(view, "history_count")
    if isinstance(hist, int):
        evidence["history_count"] = hist
    if isinstance(experience, dict) and experience.get("id"):
        evidence["experience_source"] = T.source_of(experience)

    return {
        "source": source,
        "decision": decision,
        "context_verdict": _str_or_none(_get(view, "context_verdict")),
        "repair_verdict": _str_or_none(_get(view, "repair_verdict")),
        "next_stage": _str_or_none(_get(view, "next_stage")),
        "summary": SUMMARY.get(decision, SUMMARY_UNKNOWN),
        "reasons": reasons,
        "conditions": conditions,
        "not_auto_fix_because": unmet if decision != D.AUTO_FIX else [],
        "evidence": evidence,
        "evidence_fields": sorted(evidence),
        "limits": limits,
        "trust": trust,
        "derived_fields": [],
    }


def explain_from_log_line(line, experience=None, trust=None):
    """解释 `runtime/hook.log` 里的一行真实判定记录（字段有缺，如实标注）。"""
    return explain_decision(line, experience=experience, trust=trust, source=SOURCE_HOOK_LOG)


def explain_from_plan_snapshot(record, experience=None, trust=None):
    """从**确认请求里的计划快照**重建"这份计划为什么能被生成"（授权链）。

    计划里存着 `safety.risk` / `safety.policy_source` / `repair_policy.mode` / `category`，
    足以核对 5 个授权条件里的 3 个；`status` / `confidence` **没有落库** → 如实标 unknown。
    `decision` 与两轴由不变量反推，并在 `derived_fields` + `limits` 里显式声明。
    """
    plan = record.get("plan") if isinstance(record, dict) else None
    if not isinstance(plan, dict) or not plan:
        return None
    safety = plan.get("safety") if isinstance(plan.get("safety"), dict) else {}
    target = plan.get("target") if isinstance(plan.get("target"), dict) else {}

    view = {
        "decision": D.AUTO_FIX,             # 反推（见 LIMIT_DECISION_DERIVED）
        "context_verdict": D.INJECT,        # ALLOW ⟹ INJECT（不变量）
        "repair_verdict": D.ALLOW,
        "next_stage": D.NEXT_STAGE[D.AUTO_FIX],
        "risk": _str_or_none(safety.get("risk")),
        "policy_source": _str_or_none(safety.get("policy_source")),
        "category": _str_or_none(plan.get("category")),
        "experience_id": _str_or_none((record or {}).get("experience_id")),
        "diagnosis_id": _str_or_none(plan.get("diagnosis_id")),
        "decision_id": _str_or_none(plan.get("decision_id")),
        "reason_codes": [],                 # 未落库 → 不编
    }
    out = explain_decision(view, experience=experience, trust=trust,
                           source=SOURCE_PLAN_SNAPSHOT)
    out["limits"] = [LIMIT_NO_REASONS, LIMIT_DECISION_DERIVED, LIMIT_VERDICTS_DERIVED] + out["limits"]
    out["derived_fields"] = ["decision", "context_verdict", "repair_verdict", "next_stage"]
    out["plan_id"] = _str_or_none(plan.get("plan_id"))
    out["target"] = "%s/%s" % (target.get("ecosystem"), target.get("name")) \
        if target.get("ecosystem") and target.get("name") else None
    return out


__all__ = [
    "SOURCE_DECISION_RESULT", "SOURCE_HOOK_LOG", "SOURCE_PLAN_SNAPSHOT", "SOURCES",
    "AXIS_REPAIR", "AXIS_CONTEXT", "AXIS_NOTICE", "CODE_META", "CODE_AXIS",
    "AUTH_CONDITIONS", "CONDITION_FIELDS", "SUMMARY",
    "explain_decision", "explain_from_log_line", "explain_from_plan_snapshot",
]
