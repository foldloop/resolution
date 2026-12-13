"""Decision 层（V0.1 Step 5D）——把 DiagnosisResult 转成两个正交的处置结论。

严格实现 `docs/V0.1-Step5D-Decision设计.md`（**R4 两轴模型**已冻结）。

管  线：Diagnosis → Normalize → ┬─ 轴1 ContextVerdict（C1–C7）
                                └─ 轴2 RepairVerdict （P1–P2）
                                → DecisionResult → 派生 decision / next_stage

两  轴（5D-R4 核心）：
  轴 1  ContextVerdict : SILENT  <  DISPLAY  <  INJECT     往 Agent 上下文放不放东西
  轴 2  RepairVerdict  : DENY    <  ALLOW                  允不允许进入修复链路
  唯一蕴含方向：ALLOW ⟹ INJECT（反向不成立）
  两轴之间**不存在 min()**，轴 2 的 DENY **不得**把轴 1 压到 DISPLAY/SILENT。

  原因（R1/R2/R3 的历史问题）：旧口径把四档当成**一根阶梯**并用
  `ceiling = min(ceiling_A, ceiling_B, ceiling_C)` 封顶，但 `ceiling_B` 表达的是**执行风险**
  （越权 / 不可逆变更 / 改写 git 历史），而 `INJECT` 表达的是**上下文干预**
  （往 additionalContext 放排查方向，**不改变任何系统状态**）。用执行风险封顶上下文干预，
  会让 `risk == HIGH` 的输入永远到不了 INJECT —— 而权限不足 / Git 冲突 / 版本冲突
  恰恰是最需要排查方向的类别。R4 把两者拆开。

边  界：纯函数。无 I/O（不读文件 / 不写库 / 不起子进程 / 不打印）、无命令执行、无 LLM、
        无网络、不改输入对象、不依赖 Store。
        `ALLOW`（= 派生 decision 的 AUTO_FIX）**只表示"允许进入 5E 生成 RepairPlan"**，
        绝不表示执行修复。
        默认安装行为（5D-R2 口径不变）：**有 experience**（builtin，或 local 未声明 policy）
        → 可注入；**只有"无 experience"或"local policy 结构非法"** 才降为 DISPLAY。
        builtin 的 repair_policy 一律忽略 → **builtin 绝不产生 ALLOW**。

不变量：
  1. 轴 1：SILENT(0) < DISPLAY(1) < INJECT(2)；轴 2：DENY(0) < ALLOW(1)。两轴各自单调。
  2. **互不封顶**：轴 2 的 DENY 不改变轴 1 的结论；轴 1 的结论也不改变轴 2。
  3. 两轴各自的规则表 first-match-wins。
  4. `ALLOW ⟹ INJECT`；`INJECT ⟹ experience 可用`；`decision == AUTO_FIX ⟺ repair_verdict == ALLOW`。
  5. `decision ≤ ceiling` **只对 AUTO_FIX 档成立** —— legacy 三值 `ceiling` 已收窄为
     "修复轴的授权审计上限"（5E 依赖其字段与取值，见设计文档 §1.3），**不再**约束上下文轴。
  6. reasons 只由固定模板渲染，绝不回显证据原文 / 命令串 / 路径原文。
  7. reason_code 语义（R4）：轴 2 主因在前、轴 1 主因随后、notices 最后；同一 code 只出现一次。
     `RISK_CAP_HIGH` 与 `ELIGIBILITY_CEILING` 已随旧单阶梯口径一并删除
     （前者语义由 `POLICY_DOWNGRADED_BY_RISK_CAP` 承担，后者由
     `FIRST_OCCURRENCE_LOW_CONFIDENCE` 承担）。
"""

import hashlib
import json
from dataclasses import dataclass

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

DECISION_POLICY_VERSION = "5D-v1"
# 说明：R4 改变了规则表语义，按惯例应升 "5D-v2"；但该字段被 5E 的 fail-closed 版本协商
# 硬比对（core/repair_plan.py 的 ACCEPTED_POLICY_VERSION），升版会使 5E 拒绝一切输入，
# 而 5D-R4 明确不修改 5E。故本轮保持，协调升版列入后续项（设计文档 §3.4 / §7）。

# ---- 轴 1：上下文轴 ----
SILENT = "SILENT"
DISPLAY = "DISPLAY"
INJECT = "INJECT"
CONTEXT_VERDICTS = (SILENT, DISPLAY, INJECT)
CONTEXT_RANK = {SILENT: 0, DISPLAY: 1, INJECT: 2}

# ---- 轴 2：修复轴 ----
DENY = "DENY"
ALLOW = "ALLOW"
REPAIR_VERDICTS = (DENY, ALLOW)
REPAIR_RANK = {DENY: 0, ALLOW: 1}

# ---- 派生投影：两轴 → 四档（5E 的 `decision == "AUTO_FIX"` 接口依赖它） ----
IGNORE = "IGNORE"
SUGGEST = "SUGGEST"
AUTO_FIX = "AUTO_FIX"
DECISIONS = (IGNORE, SUGGEST, INJECT, AUTO_FIX)
# 等级：仅用于**派生字段**的比较与审计（不再是本层的封顶刻度）
RANK = {IGNORE: 0, SUGGEST: 1, INJECT: 2, AUTO_FIX: 3}
CEILINGS = (SUGGEST, INJECT, AUTO_FIX)   # legacy 三值 ceiling 的取值域（5E 依赖）

LOW, MEDIUM, HIGH = "low", "medium", "high"

# category → risk（设计 1.2；risk 只供**轴 2** 使用）
RISK_BY_CATEGORY = {
    "dependency": LOW,
    "path_not_found": MEDIUM,
    "command_not_found": MEDIUM,
    "port_occupied": MEDIUM,
    "version_conflict": HIGH,
    "env_config": HIGH,
    "permission": HIGH,
    "git_state": HIGH,
}

# risk → legacy ceiling_B：**只用于审计字段 ceiling_parts**（5E 依赖），不再封顶 decision
RISK_CAP = {LOW: AUTO_FIX, MEDIUM: INJECT, HIGH: SUGGEST}

# 仅 local experience 的 repair_policy.mode 参与评分
POLICY_MODE_TO_CEILING = {
    "none": SUGGEST,
    "suggest": SUGGEST,
    "inject": INJECT,
    "auto_fix_candidate": AUTO_FIX,
}
POLICY_MODES = tuple(POLICY_MODE_TO_CEILING)
POLICY_KEYS = ("mode", "required_preconditions")   # 白名单投影：只此两键

# 轴 1 里"显式要求别推"的 mode（用户的明确意愿）
CONTEXT_RESTRICTING_MODES = ("none", "suggest")
# 轴 2 的授权 mode
REPAIR_AUTHORIZING_MODE = "auto_fix_candidate"

# decision → next_stage（严格一一对应）
NEXT_STAGE = {IGNORE: "none", SUGGEST: "display", INJECT: "inject", AUTO_FIX: "repair_plan"}

# 两轴 → 派生 decision
CONTEXT_TO_DECISION = {SILENT: IGNORE, DISPLAY: SUGGEST, INJECT: INJECT}

# supported_by 白名单：从 diagnosis.observed 投影的字段（排除 command / context 类事实）
SUPPORTED_BY_FIELDS = (
    "failure_type", "key_entity", "fingerprint", "rule",
    "exception", "fqid", "category", "npm_code", "exit_code",
)

# 固定模板：reason_code → 人类可读说明（不含任何 raw 内容）
REASON_TEMPLATES = {
    "NOT_A_FAILURE": "当前输入不是一次可诊断的失败，不采取任何动作。",
    "UNSUPPORTED_TYPE": "本阶段无该类别的诊断规则，无法形成候选原因。",
    "NEED_MORE_EVIDENCE": "证据不足，无法形成候选原因。",
    "POLICY_RESTRICTED": "本地经验显式要求不推送，仅留给人查看。",
    "POLICY_ALLOWS_AUTOFIX": "证据充分、风险低，且本地策略明确允许生成修复计划。",
    "EXPERIENCE_BACKED": "有经验条目支撑，提供可注入的排查方向。",
    "FIRST_OCCURRENCE_LOW_CONFIDENCE": "首次出现且置信度不足，先不打扰 Agent。",
    "NO_EXPERIENCE_TO_INJECT": "没有可用的经验内容（未命中 experience）。",
    "NO_CANDIDATES": "没有候选原因，不采取任何动作。",
    "NO_RULE_MATCHED": "没有规则命中，不采取任何动作。",
    "POLICY_DOWNGRADED_BY_RISK_CAP": "所请求的修复授权高于风险上限，已按风险上限降级。",
    "CEILING_ASSERT": "修复授权与审计上限不自洽，已 fail-safe 降级。",
    "EXPERIENCE_CATEGORY_MISMATCH": "经验类别与本次诊断不一致，已视为无经验处理。",
    "POLICY_INVALID": "修复策略结构非法，已退回最保守缺省。",
    "POLICY_IGNORED_BUILTIN": "内置经验的修复策略不参与决策（修复授权需本地经验背书）。",
}
REASON_CODES = tuple(REASON_TEMPLATES)

INJECT_TOKEN_BUDGET = 800


def _min_ceiling(a, b):
    return a if RANK[a] <= RANK[b] else b


# ---------------------------------------------------------------------------
# 结果结构
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class DecisionResult:
    decision_id: str
    decision_policy_version: str
    diagnosis_id: object
    fingerprint: object
    failure_type: object
    category: object
    # ---- 轴 1 / 轴 2（权威结论） ----
    context_verdict: str
    repair_verdict: str
    # ---- 派生投影（5E 依赖 decision 字面量） ----
    decision: str
    ceiling: str
    ceiling_parts: tuple            # ((name, value), ...) 只读；to_dict() 还原为 dict
    risk: str
    confidence: object
    status: object
    reason_codes: tuple = ()
    reasons: tuple = ()
    policy_source: str = "default"
    repair_policy: object = None    # {"mode","required_preconditions"} 或 None
    experience_id: object = None
    history_count: int = 0
    supported_by: tuple = ()
    next_stage: str = "none"
    inject_hint: object = None
    repair_hint: object = None

    # ---- 便捷查询（只读） ----
    @property
    def is_auto_fix(self):
        return self.decision == AUTO_FIX

    @property
    def may_inject(self):
        """轴 1 的结论：本次允许把经验放进 Agent 上下文。"""
        return self.context_verdict == INJECT

    @property
    def may_enter_repair_plan(self):
        """5E 的调用条件：ALLOW 且 repair_hint.allowed（等价于 decision == AUTO_FIX）。"""
        return self.decision == AUTO_FIX and bool((self.repair_hint or {}).get("allowed"))

    def to_dict(self):
        return {
            "decision_id": self.decision_id,
            "decision_policy_version": self.decision_policy_version,
            "diagnosis_id": self.diagnosis_id,
            "fingerprint": self.fingerprint,
            "failure_type": self.failure_type,
            "category": self.category,
            "context_verdict": self.context_verdict,
            "repair_verdict": self.repair_verdict,
            "decision": self.decision,
            "ceiling": self.ceiling,
            "ceiling_parts": dict(self.ceiling_parts),
            "risk": self.risk,
            "confidence": self.confidence,
            "status": self.status,
            "reason_codes": list(self.reason_codes),
            "reasons": list(self.reasons),
            "policy_source": self.policy_source,
            "repair_policy": dict(self.repair_policy) if self.repair_policy else None,
            "experience_id": self.experience_id,
            "history_count": self.history_count,
            "supported_by": list(self.supported_by),
            "next_stage": self.next_stage,
            "inject_hint": dict(self.inject_hint) if self.inject_hint else None,
            "repair_hint": dict(self.repair_hint) if self.repair_hint else None,
        }


# ---------------------------------------------------------------------------
# Normalize（只读快照，不写回输入）
# ---------------------------------------------------------------------------

def _get(node, name, default=None):
    """同时兼容 dataclass（DiagnosisResult）与普通 mapping。"""
    if node is None:
        return default
    if isinstance(node, dict):
        return node.get(name, default)
    return getattr(node, name, default)


def _str_or_none(v):
    return v if isinstance(v, str) and v else None


def _is_failure(diag):
    if diag is None:
        return False
    if _str_or_none(_get(diag, "failure_type")) is None:
        return False
    # 5C 对"非失败"给出的正是这条规则；按规则名精确识别，不猜测
    if _get(diag, "rule_id") == "unsupported.not-a-failure":
        return False
    return True


def _project_policy(policy, notices):
    """repair_policy 白名单投影：只保留 mode + required_preconditions。

    结构非法 → 返回 None 并记 POLICY_INVALID（调用方退回最保守缺省）。
    """
    if policy is None:
        return None
    if not isinstance(policy, dict):
        notices.append("POLICY_INVALID")
        return None
    mode = policy.get("mode")
    if mode not in POLICY_MODE_TO_CEILING:
        notices.append("POLICY_INVALID")
        return None
    raw = policy.get("required_preconditions")
    if raw is None:
        pre = []
    elif isinstance(raw, (list, tuple)):
        pre = []
        for item in raw:
            if not isinstance(item, str) or not item.strip():
                notices.append("POLICY_INVALID")
                return None
            pre.append(item.strip())
    else:
        notices.append("POLICY_INVALID")
        return None
    return {"mode": mode, "required_preconditions": pre}


def _normalize(diagnosis, experience, context):
    """只读快照。

    返回 (diag, is_failure, risk, exp_effective, policy_view, policy_present, notices)。
    policy_present 用于区分"没声明 policy"（→ 可注入，与 builtin 同权）与
    "声明了但结构非法"（→ 退回最保守）。
    """
    diag = diagnosis if (diagnosis is not None and (isinstance(diagnosis, dict)
                                                    or hasattr(diagnosis, "status"))) else None
    notices = []

    is_failure = _is_failure(diag)

    status = _str_or_none(_get(diag, "status"))
    category = _str_or_none(_get(diag, "category"))
    exp = experience if isinstance(experience, dict) else None

    # 经验类别必须与诊断一致，否则一律视为无经验（绝不注入不相关经验）
    if exp is not None and category is not None:
        exp_cat = _str_or_none(exp.get("category"))
        if exp_cat is not None and exp_cat != category:
            notices.append("EXPERIENCE_CATEGORY_MISMATCH")
            exp = None

    # 只有 local experience 的 repair_policy 会被投影；builtin 的 policy 一律忽略
    policy_view, policy_present = None, False
    if exp is not None and exp.get("source") == "local":
        raw_policy = exp.get("repair_policy")
        policy_present = raw_policy is not None
        policy_view = _project_policy(raw_policy, notices)
    elif exp is not None and exp.get("repair_policy") is not None:
        notices.append("POLICY_IGNORED_BUILTIN")

    if not is_failure:
        risk = HIGH  # 无诊断 ⇒ 视为高风险（fail-safe）
    elif status in ("insufficient_evidence", "unsupported"):
        risk = HIGH  # 证据不足 / 无规则覆盖 ⇒ 执行侧一律视为高风险（fail-safe）
    else:
        risk = RISK_BY_CATEGORY.get(category, HIGH)   # 未知类别 → 高风险

    return diag, is_failure, risk, exp, policy_view, policy_present, notices


# ---------------------------------------------------------------------------
# legacy 三段 Ceiling —— **只产出审计字段**（ceiling / ceiling_parts）
#   语义已收窄为"修复轴的授权审计上限"：用于解释"为什么没能升到 ALLOW"，
#   不再封顶 decision（那是 R1/R2/R3 旧单阶梯口径的做法）。
#   core/repair_plan.py 直接校验 ceiling 与 ceiling_parts 的取值，故必须原样保留。
# ---------------------------------------------------------------------------

def _eligibility_ceiling(status, confidence):
    """ceiling_A ← status + confidence（设计 1.2）。"""
    if status == "diagnosed":
        if confidence == HIGH:
            return AUTO_FIX
        if confidence == MEDIUM:
            return INJECT
        return SUGGEST            # 低置信/缺失：保守（fail-safe 方向）
    if status == "ambiguous":
        return INJECT             # 候选不唯一，但经验正好用于消歧
    if status == "insufficient_evidence":
        return SUGGEST
    return SUGGEST                # unsupported / 未知 status


def _policy_ceiling(exp, policy_view, policy_present, risk_cap, notices):
    """ceiling_C ← experience（5D-R2 口径）。

    无 experience                       → SUGGEST（default）
    builtin experience（policy 忽略）    → INJECT （builtin）
    local 无 repair_policy              → INJECT （local）——与 builtin 同权
    local repair_policy 非法            → SUGGEST（default，POLICY_INVALID，最保守）
    local mode = none / suggest         → SUGGEST（local）
    local mode = inject                 → INJECT （local）
    local mode = auto_fix_candidate     → AUTO_FIX（local）
    """
    if exp is None:
        return SUGGEST, "default"
    if exp.get("source") == "local":
        if policy_view is None:
            if policy_present:
                return SUGGEST, "default"   # 声明了却非法 → 退回最保守
            return INJECT, "local"          # 未声明 policy → 与 builtin 同权
        ceiling, source = POLICY_MODE_TO_CEILING[policy_view["mode"]], "local"
        if RANK[ceiling] > RANK[risk_cap]:
            # 只有"声明的策略"被风险封顶压制时才记审计项；缺省层级不算策略请求
            notices.append("POLICY_DOWNGRADED_BY_RISK_CAP")
        return ceiling, source
    return INJECT, "builtin"                # builtin：policy 一律忽略，只提供 INJECT


# ---------------------------------------------------------------------------
# 轴 1：ContextVerdict（C1–C7，first-match-wins）
# ---------------------------------------------------------------------------

def _context_verdict(diag, is_failure, exp, status, confidence, history_count,
                     policy_view, policy_invalid, eligibility_ok):
    """往 Agent 上下文放不放东西。**不看 risk / category。**

    返回 (verdict, primary_code, notices)。

      C1 diagnosis 缺失 / 非失败                        → SILENT
      C2 status == unsupported                          → 可用经验则 INJECT ★，否则 SILENT
      C3 无可用经验                                      → DISPLAY
      C4 声明了 repair_policy 但结构非法                  → DISPLAY（不可信，fail-safe 不上调）
      C5 local mode ∈ {none, suggest}                   → DISPLAY（用户显式要求别推）
      C6 status == insufficient_evidence                 → INJECT ★
      C7 资格允许 ∧（高置信 ∨ 已出现过）                  → INJECT
      C8 其余（首现 ∧ 非高置信）                          → DISPLAY

    `eligibility_ok`：来自 `ceiling_A`（status + confidence）。资格上限**只把上下文压到
    DISPLAY，绝不压到 SILENT**。

    C2 / C6 是本轴相对旧口径**唯一**的语义放宽点：5C 给不出候选原因
    （`unsupported` / `insufficient_evidence`）时，经验是本层能提供的唯一方向来源，
    旧口径把"诊断能力不足"误读成"不值得提"。注意 C2 保留"有规则外原因时仍 SILENT"的出口，
    C6 仍受 C4/C5 的显式压制约束。
    """
    if diag is None or not is_failure:
        return SILENT, "NOT_A_FAILURE", []
    if status == "unsupported":
        # 本阶段无该类别的诊断规则 ⇒ 唯一可用的方向来源就是经验；无经验或被显式压制则无话可说
        suppressed = policy_invalid or (
            policy_view is not None and policy_view["mode"] in CONTEXT_RESTRICTING_MODES)
        if exp is not None and not suppressed:
            return INJECT, "EXPERIENCE_BACKED", ["UNSUPPORTED_TYPE"]
        return SILENT, "UNSUPPORTED_TYPE", []
    if exp is None:
        return DISPLAY, "NO_EXPERIENCE_TO_INJECT", []
    if policy_invalid:
        return DISPLAY, "POLICY_INVALID", []
    if policy_view is not None and policy_view["mode"] in CONTEXT_RESTRICTING_MODES:
        return DISPLAY, "POLICY_RESTRICTED", []
    if status == "insufficient_evidence":
        return INJECT, "EXPERIENCE_BACKED", ["NEED_MORE_EVIDENCE"]
    if eligibility_ok and (confidence == HIGH or history_count >= 1):
        return INJECT, "EXPERIENCE_BACKED", []
    return DISPLAY, "FIRST_OCCURRENCE_LOW_CONFIDENCE", []


# ---------------------------------------------------------------------------
# 轴 2：RepairVerdict（P1–P2，first-match-wins）
# ---------------------------------------------------------------------------

def _repair_verdict(status, confidence, risk, exp, policy_view, ceiling):
    """允不允许进入修复链路。**不看 history_count。**

    P1 status == diagnosed ∧ confidence == high ∧ risk == low
       ∧ experience 为 local ∧ mode == auto_fix_candidate   → ALLOW
    P2 其余                                                  → DENY

    # 与旧 R3 等价性：旧 R3 额外要求 ceiling == AUTO_FIX，而该条件由 P1 自身四项必然推出
    # （high → ceiling_A = AUTO_FIX；low risk → ceiling_B = AUTO_FIX；
    #   local + auto_fix_candidate → ceiling_C = AUTO_FIX）。

    返回 (verdict, primary_code|None, notices)。
    """
    if (status == "diagnosed" and confidence == HIGH and risk == LOW
            and exp is not None and exp.get("source") == "local"
            and policy_view is not None
            and policy_view["mode"] == REPAIR_AUTHORIZING_MODE):
        if ceiling != AUTO_FIX:            # 构造性不可达，保留为 fail-safe 出口
            return DENY, None, ["CEILING_ASSERT"]
        return ALLOW, "POLICY_ALLOWS_AUTOFIX", []
    return DENY, None, []


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------

def decide(diagnosis, experience=None, context=None):
    """把一次诊断转成两个正交结论 + 四档派生投影（纯函数，无 I/O）。

    diagnosis : core.diagnosis.DiagnosisResult（或同字段 mapping）
    experience: 命中的经验条目（builtin / local；可为 None）
    context   : runtime context 快照（只读传入，本版规则不读取其内容，保留为输入位）
    """
    (diag, is_failure, risk, exp, policy_view, policy_present,
     notices) = _normalize(diagnosis, experience, context)

    status = _str_or_none(_get(diag, "status"))
    confidence = _str_or_none(_get(diag, "confidence"))
    category = _str_or_none(_get(diag, "category"))
    experience_id = _str_or_none(exp.get("id")) if exp is not None else None
    try:
        history_count = int(_get(diag, "history_count") or 0)
    except (TypeError, ValueError):
        history_count = 0

    # 声明了 repair_policy 但无法投影（结构非法）→ fail-safe：不可信的授权不上调打扰等级
    policy_invalid = bool(exp is not None and policy_present and policy_view is None)

    # ---- legacy 审计上限（不再封顶 decision；5E 依赖其取值）----
    ceiling_a = _eligibility_ceiling(status, confidence)
    risk_cap = RISK_CAP.get(risk, SUGGEST)
    ceiling_c, policy_source = _policy_ceiling(exp, policy_view, policy_present, risk_cap, notices)
    ceiling = _min_ceiling(_min_ceiling(ceiling_a, risk_cap), ceiling_c)
    ceiling_parts = (("eligibility", ceiling_a), ("risk_cap", risk_cap), ("policy", ceiling_c))

    # ---- 轴 1：上下文轴（不看 risk）----
    # 资格上限只把上下文压到 DISPLAY（绝不压到 SILENT），且 C5 刻意不受它约束。
    eligibility_ok = RANK[ceiling_a] >= RANK[INJECT]
    context_verdict, ctx_code, ctx_notices = _context_verdict(
        diag, is_failure, exp, status, confidence, history_count,
        policy_view, policy_invalid, eligibility_ok)

    # ---- 轴 2：修复轴（不看 history）----
    repair_verdict, rep_code, rep_notices = _repair_verdict(
        status, confidence, risk, exp, policy_view, ceiling)

    # ---- 派生投影：两轴 → 四档（5E 的 decision=="AUTO_FIX" 接口）----
    if repair_verdict == ALLOW:
        decision = AUTO_FIX
    else:
        decision = CONTEXT_TO_DECISION[context_verdict]

    # ---- reason_codes：轴 2 主因在前，轴 1 主因随后，notices 最后（去重保序）----
    codes = [c for c in (rep_code, ctx_code) if c]
    codes.extend(ctx_notices)
    codes.extend(rep_notices)
    reason_codes = tuple(dict.fromkeys(tuple(codes) + tuple(notices)))

    # ---- supported_by：从 observed 白名单投影（排除 command / context 类事实） ----
    supported_by = []
    for item in tuple(_get(diag, "observed") or ()):
        if not isinstance(item, dict):
            continue
        if item.get("origin") not in ("evidence", "inference"):
            continue
        field = item.get("field")
        value = item.get("value")
        if field in SUPPORTED_BY_FIELDS and isinstance(value, str) and value:
            supported_by.append(f"{field}={value}")

    # ---- 交接物：非对应档位时必须为 None（禁止隐式动作）----
    inject_hint = None
    if decision == INJECT:
        inject_hint = {
            "experience_id": experience_id,
            "token_budget": INJECT_TOKEN_BUDGET,
            "dedup_material": {"diagnosis_id": _str_or_none(_get(diag, "diagnosis_id")),
                               "experience_id": experience_id},
        }
    repair_hint = None
    if decision == AUTO_FIX:
        repair_hint = {
            "allowed": True,
            "diagnosis_id": _str_or_none(_get(diag, "diagnosis_id")),
            "category": category,
            "risk": risk,
        }

    # ---- decision_id：内容寻址；含两轴结论，不含 history_count 精确值 ----
    payload = {
        "policy_version": DECISION_POLICY_VERSION,
        "diagnosis_id": _str_or_none(_get(diag, "diagnosis_id")),
        "context_verdict": context_verdict,
        "repair_verdict": repair_verdict,
        "decision": decision,
        "ceiling": ceiling,
        "risk": risk,
        "reason_codes": list(reason_codes),
        "policy_source": policy_source,
        "policy_mode": (policy_view or {}).get("mode"),
    }
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    decision_id = "dc-" + hashlib.sha1(canonical.encode("utf-8")).hexdigest()[:12]

    return DecisionResult(
        decision_id=decision_id,
        decision_policy_version=DECISION_POLICY_VERSION,
        diagnosis_id=_str_or_none(_get(diag, "diagnosis_id")),
        fingerprint=_str_or_none(_get(diag, "fingerprint")),
        failure_type=_str_or_none(_get(diag, "failure_type")),
        category=category,
        context_verdict=context_verdict,
        repair_verdict=repair_verdict,
        decision=decision,
        ceiling=ceiling,
        ceiling_parts=ceiling_parts,
        risk=risk,
        confidence=confidence,
        status=status,
        reason_codes=reason_codes,
        reasons=tuple(REASON_TEMPLATES[c] for c in reason_codes),
        policy_source=policy_source,
        repair_policy=dict(policy_view) if policy_view else None,
        experience_id=experience_id,
        history_count=history_count,
        supported_by=tuple(supported_by),
        next_stage=NEXT_STAGE[decision],
        inject_hint=inject_hint,
        repair_hint=repair_hint,
    )
