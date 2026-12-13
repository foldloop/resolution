"""RepairPlan 层（V0.1 Step 5E）——把已授权的 AUTO_FIX 翻译成**结构化计划**，零执行。

严格实现 `docs/V0.1-Step5E-RepairPlan设计.md`（设计已冻结）。

管  线：DecisionResult → Admission Gate → Target Resolution → Structural Preconditions
        → RepairPlan 组装 → PlanOutcome（READY / BLOCKED / REFUSED）

边  界（纯函数）：
  - 只接收 5D 的 `DecisionResult`（或同字段 mapping），**不重新 Diagnosis / Decision**；
  - 无 I/O（不读文件 / 不写库 / 不起子进程 / 不打印）、无网络、无 SQLite、无 Hook、无 LLM、不改输入；
  - **不执行任何动作**：`AUTO_FIX ≠ 执行`，`RepairPlan ≠ 执行`；
  - 计划中**不存在命令串字段**（`argv_hint` 恒为 `None`），命令由未来 Executor 以 argv 列表映射；
  - 默认 fail-closed：任何不确定 → `BLOCKED` / `REFUSED`，且此时 `plan is None`。

三角色边界：5E = 生成计划；Executor（未来）= 执行；Verifier（未来）= 验证。本层不碰后两者。
"""

import hashlib
import json
from dataclasses import dataclass

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

PLAN_VERSION = "5E-v1"
ACCEPTED_POLICY_VERSION = "5D-v1"        # 5D 的 decision_policy_version

READY, BLOCKED, REFUSED = "READY", "BLOCKED", "REFUSED"
STATUSES = (READY, BLOCKED, REFUSED)

AUTO_FIX = "AUTO_FIX"
SUPPORTED_CATEGORY = "dependency"        # V0.1 唯一允许 AUTO_FIX 的 category
REQUIRED_RISK = "low"
REQUIRED_CONFIDENCE = "high"
REQUIRED_POLICY_SOURCE = "local"
REQUIRED_POLICY_MODE = "auto_fix_candidate"

PYTHON, NODE = "python", "node"
ECOSYSTEMS = (PYTHON, NODE)
ECOSYSTEM_BY_FAILURE_TYPE = {"PYTHON_DEP": PYTHON, "NODE_DEP": NODE}

PY_INSTALL_FROM_DECLARATION = "PY_INSTALL_FROM_DECLARATION"
NODE_INSTALL_FROM_LOCK = "NODE_INSTALL_FROM_LOCK"
INSTALL_KIND_BY_ECOSYSTEM = {PYTHON: PY_INSTALL_FROM_DECLARATION, NODE: NODE_INSTALL_FROM_LOCK}
ALLOWED_ACTION_KINDS = (PY_INSTALL_FROM_DECLARATION, NODE_INSTALL_FROM_LOCK)

PY_IMPORT_CHECK = "PY_IMPORT_CHECK"
NODE_RESOLVE_CHECK = "NODE_RESOLVE_CHECK"
VERIFICATION_KIND_BY_ECOSYSTEM = {PYTHON: PY_IMPORT_CHECK, NODE: NODE_RESOLVE_CHECK}

# 运行时前置条件的只读检查种类（由 Executor 执行确认；5E 只声明）
CHECK_HUMAN = "declared_condition"
CHECK_MANIFEST = "manifest_present"
CHECK_DECLARED_DEP = "declared_dependency_present"
CHECK_LOCKFILE = "lockfile_present"
CHECK_PM_AVAILABLE = "package_manager_available"
CHECK_ENV_ACTIVATED = "env_activated"
RUNTIME_CHECK_KINDS = (CHECK_HUMAN, CHECK_MANIFEST, CHECK_DECLARED_DEP,
                       CHECK_LOCKFILE, CHECK_PM_AVAILABLE, CHECK_ENV_ACTIVATED)

MAX_ACTIONS = 2
MAX_CHANGE_ACTIONS = 1

# ---------------------------------------------------------------------------
# reason_codes 白名单（固定模板；不含任何 raw 内容）
# ---------------------------------------------------------------------------

REASON_TEMPLATES = {
    # REFUSED —— 准入失败
    "ADMISSION_FAILED": "该处置不是 AUTO_FIX，或输入不可读，拒绝生成计划。",
    "NOT_AUTHORIZED": "缺少有效的 5E 授权证据（repair_hint.allowed 或证据不自洽）。",
    "POLICY_VERSION_MISMATCH": "决策策略版本与 5E 期望不一致，拒绝生成计划。",
    "CATEGORY_NOT_SUPPORTED": "该类别不在 V0.1 自动修复范围内（仅 dependency）。",
    "RISK_CONFIDENCE_INSUFFICIENT": "风险等级或置信度不满足自动修复门槛。",
    "CEILING_MISMATCH": "硬上限或上限明细与 AUTO_FIX 不自洽，拒绝生成计划。",
    "POLICY_NOT_LOCAL_AUTOFIX": "修复策略不是本地经验的 auto_fix_candidate，拒绝生成计划。",
    "POLICY_INVALID": "修复策略结构非法（前置条件列表不合法），拒绝生成计划。",
    # BLOCKED —— 准入通过但结构条件不足
    "MISSING_IDS": "缺少 diagnosis_id 或 decision_id，无法建立可溯源的计划。",
    "NO_DECLARED_PRECONDITIONS": "本地经验未声明任何执行前置条件，视为未背书。",
    "NO_TARGET": "无法从证据中解析出目标依赖名，计划目标不明确。",
    "ECOSYSTEM_UNKNOWN": "无法判定依赖生态（仅支持 Python / Node 的缺失模块）。",
}
REASON_CODES = tuple(REASON_TEMPLATES)

# 固定的意图 / 判据文案（不允许自由文本）
INTENT_INSTALL = {
    PYTHON: "按现有依赖声明安装缺失依赖（不修改声明文件）",
    NODE: "按现有锁文件安装依赖树（不写声明文件）",
}
VERIFY_SUCCESS = {
    PYTHON: "目标模块可被 import（只读检查，独立进程，退出码 0）",
    NODE: "目标模块可被 resolve（只读检查，独立进程）",
}
VERIFY_FAILURE = {
    PYTHON: "仍无法 import 目标模块 → 判定为失败",
    NODE: "仍无法 resolve 目标模块 → 判定为失败",
}
ROLLBACK_MODE = {PYTHON: "none_needed", NODE: "restore_from_lock"}
ROLLBACK_NOTES = {
    PYTHON: "动作不修改依赖声明，通常无需回滚；如需还原由人工按现有声明重装。",
    NODE: "如需还原由人工按现有锁文件重装（V0.1 不自动回滚）。",
}
FAILURE_BEHAVIOR = {
    "on_precondition_failure": "abort_before_change",
    "on_execution_failure": "stop_no_retry",
    "on_verification_failure": "report_failure_no_retry",
    "partial_success": False,
    "escalate_privilege": False,
}


# ---------------------------------------------------------------------------
# 结果结构
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class RepairPlan:
    plan_id: str
    plan_version: str
    diagnosis_id: object
    decision_id: object
    category: str
    repair_policy: dict
    target: dict
    preconditions: tuple
    actions: tuple
    verification: dict
    rollback: dict
    failure_behavior: dict
    safety: dict
    evidence_refs: tuple = ()

    def to_dict(self):
        return {
            "plan_id": self.plan_id,
            "plan_version": self.plan_version,
            "diagnosis_id": self.diagnosis_id,
            "decision_id": self.decision_id,
            "category": self.category,
            "repair_policy": dict(self.repair_policy),
            "target": dict(self.target),
            "preconditions": [dict(p) for p in self.preconditions],
            "actions": [dict(a) for a in self.actions],
            "verification": dict(self.verification),
            "rollback": dict(self.rollback),
            "failure_behavior": dict(self.failure_behavior),
            "safety": dict(self.safety),
            "evidence_refs": list(self.evidence_refs),
        }


@dataclass(frozen=True)
class PlanOutcome:
    status: str
    plan: object = None                 # RepairPlan | None
    reason_codes: tuple = ()
    reasons: tuple = ()

    @property
    def is_ready(self):
        return self.status == READY and self.plan is not None

    def to_dict(self):
        return {
            "status": self.status,
            "plan": self.plan.to_dict() if self.plan is not None else None,
            "reason_codes": list(self.reason_codes),
            "reasons": list(self.reasons),
        }


def _outcome(status, codes, plan=None):
    codes = tuple(codes)
    return PlanOutcome(status=status, plan=plan, reason_codes=codes,
                       reasons=tuple(REASON_TEMPLATES[c] for c in codes))


# ---------------------------------------------------------------------------
# 只读取值（兼容 dataclass 与 mapping）
# ---------------------------------------------------------------------------

def _get(node, name, default=None):
    if node is None:
        return default
    if isinstance(node, dict):
        return node.get(name, default)
    return getattr(node, name, default)


def _str_or_none(v):
    return v if isinstance(v, str) and v else None


def _readable(decision):
    return isinstance(decision, dict) or (decision is not None and hasattr(decision, "decision"))


def _may_enter_repair_plan(d):
    """优先读 5D 的 may_enter_repair_plan（dataclass property）；mapping 形态则按定义重算。"""
    v = _get(d, "may_enter_repair_plan")
    if isinstance(v, bool):
        return v
    return (_str_or_none(_get(d, "decision")) == AUTO_FIX
            and bool((_get(d, "repair_hint") or {}).get("allowed")))


def _target_name(supported_by):
    """从 5D 的 supported_by（白名单投影）解析目标依赖名：kinds 形如 'key_entity=requests'。"""
    for entry in tuple(supported_by or ()):
        if isinstance(entry, str) and entry.startswith("key_entity="):
            name = entry.split("=", 1)[1].strip()
            if name:
                return name
    return None


# ---------------------------------------------------------------------------
# 准入闸 + 结构前置条件（10 项，任一不满足即 fail-closed）
# ---------------------------------------------------------------------------

def _gate(d):
    """返回 (refuse_codes, blocked_codes)。两者皆空才允许继续组装计划。"""
    refuse, blocked = [], []

    # PREC_ADMISSION
    if not _readable(d) or _str_or_none(_get(d, "decision")) != AUTO_FIX:
        refuse.append("ADMISSION_FAILED")
        return refuse, blocked
    if not _may_enter_repair_plan(d):
        refuse.append("NOT_AUTHORIZED")

    # PREC_POLICY_VERSION
    if _str_or_none(_get(d, "decision_policy_version")) != ACCEPTED_POLICY_VERSION:
        refuse.append("POLICY_VERSION_MISMATCH")

    # PREC_CATEGORY
    if _str_or_none(_get(d, "category")) != SUPPORTED_CATEGORY:
        refuse.append("CATEGORY_NOT_SUPPORTED")

    # PREC_RISK_CONFIDENCE
    if (_str_or_none(_get(d, "risk")) != REQUIRED_RISK
            or _str_or_none(_get(d, "confidence")) != REQUIRED_CONFIDENCE):
        refuse.append("RISK_CONFIDENCE_INSUFFICIENT")

    # PREC_CEILING + 一致性校验（防篡改：授权证据与顶层字段必须自洽）
    parts = _get(d, "ceiling_parts") or {}
    if not isinstance(parts, dict):      # dataclass 形态为 ((name, value), ...) 只读元组
        try:
            parts = dict(parts)
        except (TypeError, ValueError):
            parts = {}
    ceiling = _str_or_none(_get(d, "ceiling"))
    hint = _get(d, "repair_hint") or {}
    if ceiling != AUTO_FIX or parts.get("risk_cap") != AUTO_FIX or parts.get("policy") != AUTO_FIX:
        refuse.append("CEILING_MISMATCH")
    elif (hint.get("diagnosis_id") not in (None, _get(d, "diagnosis_id"))
          or hint.get("category") not in (None, _str_or_none(_get(d, "category")))
          or hint.get("risk") not in (None, _str_or_none(_get(d, "risk")))):
        refuse.append("NOT_AUTHORIZED")

    # PREC_POLICY_LOCAL
    policy = _get(d, "repair_policy")
    if (_str_or_none(_get(d, "policy_source")) != REQUIRED_POLICY_SOURCE
            or not isinstance(policy, dict)
            or policy.get("mode") != REQUIRED_POLICY_MODE):
        refuse.append("POLICY_NOT_LOCAL_AUTOFIX")

    # 人工前置条件必须是非空的字符串列表（结构非法 → 拒绝，不猜测）
    pre = None
    if isinstance(policy, dict):
        pre = policy.get("required_preconditions")
        if not isinstance(pre, (list, tuple)) or not all(
                isinstance(x, str) and x.strip() for x in pre):
            refuse.append("POLICY_INVALID")

    # PREC_IDS
    if not _str_or_none(_get(d, "diagnosis_id")) or not _str_or_none(_get(d, "decision_id")):
        blocked.append("MISSING_IDS")

    # PREC_DECLARED_PRECONDITIONS（空列表 = 未背书）
    if isinstance(pre, (list, tuple)) and not pre:
        blocked.append("NO_DECLARED_PRECONDITIONS")

    # PREC_TARGET
    name = _target_name(_get(d, "supported_by"))
    if name is None:
        blocked.append("NO_TARGET")

    # PREC_ECOSYSTEM
    eco = ECOSYSTEM_BY_FAILURE_TYPE.get(_str_or_none(_get(d, "failure_type")))
    if eco is None:
        blocked.append("ECOSYSTEM_UNKNOWN")

    return refuse, blocked


# ---------------------------------------------------------------------------
# 计划组装
# ---------------------------------------------------------------------------

def _runtime_preconditions(eco, target, human):
    out = []
    for i, text in enumerate(human, 1):
        out.append({"id": "PREC_HUMAN_%02d" % i, "check_kind": CHECK_HUMAN,
                    "statement": text.strip(), "required": True, "origin": "experience"})
    if eco == PYTHON:
        out += [
            {"id": "PREC_MANIFEST", "check_kind": CHECK_MANIFEST, "required": True, "origin": "5e",
             "statement": "存在依赖声明文件（requirements.txt / pyproject.toml 等）"},
            {"id": "PREC_DECLARED_TARGET", "check_kind": CHECK_DECLARED_DEP, "target": target,
             "required": True, "origin": "5e",
             "statement": "目标依赖已在依赖声明中（只修已声明的依赖）"},
            {"id": "PREC_PM", "check_kind": CHECK_PM_AVAILABLE, "required": True, "origin": "5e",
             "statement": "包管理器可执行（只读探测）"},
            {"id": "PREC_ENV", "check_kind": CHECK_ENV_ACTIVATED, "required": True, "origin": "5e",
             "statement": "运行环境已激活（虚拟环境 / conda），避免安装到全局解释器"},
        ]
    else:
        out += [
            {"id": "PREC_LOCKFILE", "check_kind": CHECK_LOCKFILE, "required": True, "origin": "5e",
             "statement": "存在锁文件（package-lock.json / pnpm-lock.yaml / yarn.lock）"},
            {"id": "PREC_DECLARED_TARGET", "check_kind": CHECK_DECLARED_DEP, "target": target,
             "required": True, "origin": "5e",
             "statement": "目标依赖已在声明或锁文件中（只修已声明的依赖）"},
            {"id": "PREC_PM", "check_kind": CHECK_PM_AVAILABLE, "required": True, "origin": "5e",
             "statement": "包管理器可执行（只读探测）"},
        ]
    return tuple(out)


def _plan_id(payload):
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "rp-" + hashlib.sha1(canonical.encode("utf-8")).hexdigest()[:12]


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------

def build_plan(decision):
    """DecisionResult → PlanOutcome（纯函数，零执行，fail-closed）。

    READY 之外一律 `plan is None`（不存在半成品计划）。
    """
    d = decision
    refuse, blocked = _gate(d)
    if refuse:
        return _outcome(REFUSED, refuse)
    if blocked:
        return _outcome(BLOCKED, blocked)

    category = _str_or_none(_get(d, "category"))
    failure_type = _str_or_none(_get(d, "failure_type"))
    eco = ECOSYSTEM_BY_FAILURE_TYPE[failure_type]
    target = _target_name(_get(d, "supported_by"))
    policy = _get(d, "repair_policy")
    human = list(policy.get("required_preconditions") or [])
    diagnosis_id = _str_or_none(_get(d, "diagnosis_id"))
    decision_id = _str_or_none(_get(d, "decision_id"))

    repair_policy = {"mode": policy.get("mode"),
                     "required_preconditions": list(human)}
    target_view = {"ecosystem": eco, "name": target, "from_declaration": True}
    preconditions = _runtime_preconditions(eco, target, human)
    actions = ({
        "kind": INSTALL_KIND_BY_ECOSYSTEM[eco],
        "target": target,
        "intent": INTENT_INSTALL[eco],
        "changes_state": True,
        "touches_declarations": False,
        "requires_confirmation": True,
        "argv_hint": None,
    },)
    verification = {
        "kind": VERIFICATION_KIND_BY_ECOSYSTEM[eco],
        "target": target,
        "success_criteria": VERIFY_SUCCESS[eco],
        "failure_criteria": VERIFY_FAILURE[eco],
        "failure_path": FAILURE_BEHAVIOR["on_verification_failure"],
    }
    rollback = {"mode": ROLLBACK_MODE[eco], "automatic": False, "requires_human": True,
                "notes": ROLLBACK_NOTES[eco]}
    failure_behavior = dict(FAILURE_BEHAVIOR)
    # 安全快照：与输入逐字一致（供审计与防篡改比对）
    safety = {
        "decision_id": decision_id,
        "diagnosis_id": diagnosis_id,
        "ceiling": _str_or_none(_get(d, "ceiling")),
        "risk": _str_or_none(_get(d, "risk")),
        "policy_source": _str_or_none(_get(d, "policy_source")),
        "no_command_strings": True,
        "single_change_action": True,
        "declarations_read_only": True,
        "privilege_escalation": False,
        "git_operations": False,
    }
    evidence_refs = list(tuple(_get(d, "supported_by") or ()))
    exp_id = _str_or_none(_get(d, "experience_id"))
    if exp_id:
        evidence_refs.append("experience:" + exp_id)

    payload = {
        "plan_version": PLAN_VERSION,
        "diagnosis_id": diagnosis_id,
        "decision_id": decision_id,
        "category": category,
        "target": target_view,
        "preconditions": [dict(p) for p in preconditions],
        "actions": [dict(a) for a in actions],
        "verification": verification,
    }
    plan = RepairPlan(
        plan_id=_plan_id(payload),
        plan_version=PLAN_VERSION,
        diagnosis_id=diagnosis_id,
        decision_id=decision_id,
        category=category,
        repair_policy=repair_policy,
        target=target_view,
        preconditions=preconditions,
        actions=actions,
        verification=verification,
        rollback=rollback,
        failure_behavior=failure_behavior,
        safety=safety,
        evidence_refs=tuple(evidence_refs),
    )
    return _outcome(READY, (), plan)
