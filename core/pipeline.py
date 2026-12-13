"""Pipeline 层（V0.1 Step 5H）——把 5C → 5D → 5E → 5F → 5G 串成一条**最小**链路。

本层存在的全部理由，是让下面三条边界**不可混淆**：

  AUTO_FIX ≠ EXECUTE     5D 给出 `AUTO_FIX` 只表示"允许 5E 生成计划"，**绝不执行**。
  READY    ≠ CONFIRMED   5E 给出 `READY` 计划只表示"计划结构完备"；
                         Executor 仍需要**可信的人工确认信号**（`confirmed is True`）。
  EXECUTED ≠ VERIFIED    5F 的 `executed` 只表示"进程起来了、退出码 0"；
                         修复是否成立由 5G **独立**判定。

**确认闸（本层唯一的新增语义）**
--------------------------------
Hook **没有可信的人工确认信号**。因此接线层恒定以 `confirmed=False` 调用本层
（见常量 `HOOK_CONFIRMED`）。本层：

  - **绝不**自行把 `confirmed` 置为 True；
  - **绝不**因为"拿不到确认"就跳过诊断 / 决策 / 计划 —— 链路照常推进到
    `stage="repair_plan"` + `stopped_reason="HUMAN_CONFIRMATION_REQUIRED"` 为止，
    把"有一份 READY 计划在等人确认"这个事实如实回报出去；
  - 只有在调用方显式传入 `confirmed=True` **且**传入 `execution_env` 时，
    才会调用 5F；5F 若 `executed`，才继续调用 5G。

**Step 5H-R2：确认闸的"外层"**
-------------------------------
`confirmed` 是一个**进程内的布尔值** —— 它表达"此刻的调用者声明自己已获授权"，
但**留不下痕迹**。5H-R2 在接线层补了一层可持久、可审计的确认流程
（状态模型见 `core/confirmation.py`）：

    Hook：AUTO_FIX + READY 计划 → 生成 PENDING 确认请求（落库）→ 进程退出（**不执行**）
    人：  本地 CLI 把请求改成 APPROVED / REJECTED
    批准后：CLI 取出那份计划快照，以 `confirmed=True` 调 `execute_approved_plan()` → 5F → 5G

本层**不 import `core.store`、不碰确认请求的持久化**：那些属接线层。
本层新增的只有入口 2（`execute_approved_plan`），它服务的正是"闸门打开之后"那一步。

**边界（与 5C–5G 同款纪律）**
------------------------------
  - 本层是**纯编排**：不 import `core.store`、不写任何文件、不碰网络、无 LLM；
  - **不重写、不扩展**五个下游层：只按公开接口调用，不复制它们的判断逻辑；
  - **不改动**任何下游层的输入对象（5C–5G 各自的"输入不可变"承诺继续成立）；
  - 本层不做持久化 —— `repair_attempts` / `repair_results` 的落库仍属**接线层**
    （同 5F §10.3 / 5G §8 的跨文档精化）；5H-R2 的确认请求即由 `adapters/codex/hook.py`
    与 `confirm.py` 落在 `repair_attempts` 上。

**如实声明的当前限制**（不是本层缺陷，是数据现状）：
本仓库分发的 8 条 builtin 经验**均不带 `repair_policy`**，且 `local.jsonl` 为空，
因此 5D 走 `builtin` 分支（上限 INJECT）——**真实链路中 `AUTO_FIX` 当前不可达**，
即 5E/5F/5G 三个暂位在 Hook 现网里不会被推进。本层照实接线，不为此伪造 policy。
"""

from dataclasses import dataclass

from core.decision import decide
from core.diagnosis import diagnose
from core.executor import execute
from core.repair_plan import build_plan
from core.verifier import verify

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

#: 接线层的确认信号来源。
#: Hook 没有可信的人工确认通道 → **恒定 False**。
#: 本常量是"读数点"：任何"顺手把它改成 True"的行为都会同时改变语义与测试预期。
HOOK_CONFIRMED = False

# stage：链路推进到的**最深层**（已产出结果的层）
STAGE_DIAGNOSIS = "diagnosis"
STAGE_DECISION = "decision"
STAGE_REPAIR_PLAN = "repair_plan"
STAGE_EXECUTOR = "executor"
STAGE_VERIFIER = "verifier"
STAGES = (STAGE_DIAGNOSIS, STAGE_DECISION, STAGE_REPAIR_PLAN, STAGE_EXECUTOR, STAGE_VERIFIER)

# stopped_reason：链路停下的原因（固定模板；不含任何 raw 内容）
NOTE_TEMPLATES = {
    # 停在决策层（决策本身就不是 AUTO_FIX）
    "DECISION_IGNORE": "决策为 IGNORE：不注入、不生成计划。",
    "DECISION_SUGGEST": "决策为 SUGGEST：仅给人查看，不进入 Agent 上下文，不生成计划。",
    "DECISION_INJECT": "决策为 INJECT：注入已有经验（由既有注入通路完成），不生成计划。",
    "DECISION_UNKNOWN": "决策值不在四档值域内，停止推进。",
    # 停在计划层
    "PLAN_REFUSED": "5E 拒绝生成计划（准入失败），链路到此为止。",
    "PLAN_BLOCKED": "5E 因结构条件不足未能产出计划，链路到此为止。",
    # 停在确认闸
    "HUMAN_CONFIRMATION_REQUIRED": "计划 READY，但缺少可信的人工确认信号：不执行，等待确认。",
    "NO_EXECUTION_ENV": "计划 READY，但未提供执行环境：不执行。",
    # 停在执行层
    "EXECUTION_NOT_SUCCESSFUL": "5F 未成功执行（非 executed），不进入验证。",
    "NO_VERIFY_ENV": "5F 已执行，但未提供验证环境：不验证。",
    # 停在验证层
    "VERIFIED": "5G 判定修复成立。",
    "VERIFICATION_FAILED": "5G 判定修复未成立。",
    "VERIFICATION_REFUSED": "5G 拒绝验证（准入失败）。",
}
NOTE_CODES = tuple(NOTE_TEMPLATES)


# ---------------------------------------------------------------------------
# 结果结构
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class PipelineResult:
    """一次链路推进的完整、只读回报（不落库、不含 raw 内容）。

    下游各层的结果对象**原样透传**（不复制、不改写），
    便于接线层/管理页按需读取，也便于测试逐层断言。
    """

    stage: str
    stopped_reason: str
    diagnosis: object = None
    decision: object = None
    plan_outcome: object = None
    execution: object = None
    verification: object = None

    # ---- 常用派生（避免调用方重复写 getattr 链）----
    @property
    def note(self):
        return NOTE_TEMPLATES.get(self.stopped_reason, "")

    @property
    def decision_code(self):
        return _get(self.decision, "decision")

    @property
    def context_verdict(self):
        """轴 1（ContextVerdict）的权威结论：接线层据此决定是否注入。

        用两轴结论而非派生四档 `decision` 做判据：`ALLOW ⟹ INJECT`，
        派生档位在 AUTO_FIX 时是 `AUTO_FIX` 而非 `INJECT`，按 `decision` 判断会错杀。
        """
        return _get(self.decision, "context_verdict")

    @property
    def repair_verdict(self):
        """轴 2（RepairVerdict）的权威结论（供审计/展示，不参与注入判据）。"""
        return _get(self.decision, "repair_verdict")

    @property
    def diagnosis_id(self):
        return _get(self.diagnosis, "diagnosis_id")

    @property
    def decision_id(self):
        return _get(self.decision, "decision_id")

    @property
    def plan_id(self):
        plan = _get(self.plan_outcome, "plan")
        return _get(plan, "plan_id") if plan is not None else None

    @property
    def plan_status(self):
        return _get(self.plan_outcome, "status")

    @property
    def awaiting_confirmation(self):
        return self.stopped_reason == "HUMAN_CONFIRMATION_REQUIRED"

    @property
    def executed(self):
        return _get(self.execution, "status") == "executed"

    @property
    def verification_status(self):
        return _get(self.verification, "status")

    def to_dict(self):
        """只输出**标识与结论码**，不输出任何 raw 事件内容。

        `context_verdict` / `repair_verdict` / `next_stage` / `reason_codes` / `experience_id`
        五个字段让"两轴结论 + 路由 + 原因 + 是哪条经验"在 hook.log 里可直接读出 ——
        此前只有派生四档 `decision` 可见，导致 `SUGGEST`（轴 1 = DISPLAY，本次不注入）
        与 `IGNORE`（轴 1 = SILENT）在日志上不易区分、也看不出为什么。
        全部取自透传的 `DecisionResult`，**不新增任何判定**（日志只是投影，不改写结论）。

        Milestone 4：再加一个 `risk`（20 → 21 键）。理由同上一段 —— 它是**修复轴授权
        条件里唯一没被记下来的那一个**，缺了它，"为什么这份判定没到 AUTO_FIX"就有一项
        永远只能回答"本记录未记录"。同样逐字取自 `DecisionResult`，不新增判定。
        `status` 无需新增：`diagnosis_status` 与 `DecisionResult.status` 同值。
        """
        return {
            "stage": self.stage,
            "stopped_reason": self.stopped_reason,
            "diagnosis_id": self.diagnosis_id,
            "diagnosis_status": _get(self.diagnosis, "status"),
            "confidence": _get(self.diagnosis, "confidence"),
            "category": _get(self.diagnosis, "category"),
            "decision": self.decision_code,
            "next_stage": _get(self.decision, "next_stage"),
            "context_verdict": self.context_verdict,
            "repair_verdict": self.repair_verdict,
            "reason_codes": list(_get(self.decision, "reason_codes", ()) or ()),
            "experience_id": _get(self.decision, "experience_id"),
            "risk": _get(self.decision, "risk"),
            "decision_id": self.decision_id,
            "plan_status": self.plan_status,
            "plan_id": self.plan_id,
            "execution_status": _get(self.execution, "status"),
            "execution_id": _get(self.execution, "execution_id"),
            "verification_status": self.verification_status,
            "verification_id": _get(self.verification, "verification_id"),
            "awaiting_confirmation": self.awaiting_confirmation,
        }


def _get(node, name, default=None):
    """duck-typing 取值（下游结果同时可能是 dataclass 或 dict）。"""
    if node is None:
        return default
    if isinstance(node, dict):
        return node.get(name, default)
    return getattr(node, name, default)


def _result(stage, reason, **parts):
    return PipelineResult(stage=stage, stopped_reason=reason, **parts)


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------

def advance(analysis, *, context=None, experience=None, history=None,
            execution_env=None, verify_env=None, confirmed=False):
    """把一次失败的 `analyze()` 结果沿链路推进，停在**第一个不允许继续**的地方。

    analysis      : `core.fingerprint.analyze` 的完整结果（`{evidence, inference}`）
    context       : `core.context.collect_context` 的结果（可为 None）
    experience    : 命中的经验条目（`store.matcher.match_one` 的结果；可为 None）
    history       : 该指纹的历史记录（failures 表一行；**调用方在更新计数之前取**）
    execution_env : 传给 5F 的 `ExecEnv`；**仅在 confirmed=True 时才会被使用**
    verify_env    : 传给 5G 的 `VerifyEnv`；**仅在 5F 真的 executed 之后才会被使用**
    confirmed     : 人工确认信号。本层**不推断、不默认、不代填**；
                    接线层恒定传 `HOOK_CONFIRMED`（见模块头）

    **本函数不做任何 I/O**：所有 I/O 都发生在被它调用的 5F / 5G 内部，
    且只有在确认闸打开之后才会发生。
    """
    # ---- 1. 5C 诊断（纯函数）----
    diag = diagnose(analysis, context=context, experience=experience, history=history)

    # ---- 2. 5D 决策（纯函数）----
    dec = decide(diag, experience=experience, context=context)
    decision_code = _get(dec, "decision")

    # 决策非 AUTO_FIX：链路的正当终点（不是错误）。注入/建议由既有通路负责。
    if not _may_enter_repair_plan(dec):
        if decision_code in ("IGNORE", "SUGGEST", "INJECT"):
            return _result(STAGE_DECISION, f"DECISION_{decision_code}",
                           diagnosis=diag, decision=dec)
        return _result(STAGE_DECISION, "DECISION_UNKNOWN", diagnosis=diag, decision=dec)

    # ---- 3. 5E 计划（纯函数）— 只读 DecisionResult，仅产出计划，绝不执行 ----
    outcome = build_plan(dec)
    if not _get(outcome, "is_ready", False):
        plan = _get(outcome, "plan")
        if plan is not None:                      # 构造上不会发生，防御性兜底
            return _result(STAGE_REPAIR_PLAN, "PLAN_REFUSED",
                           diagnosis=diag, decision=dec, plan_outcome=outcome)
        status = _get(outcome, "status")
        reason = "PLAN_BLOCKED" if status == "BLOCKED" else "PLAN_REFUSED"
        return _result(STAGE_REPAIR_PLAN, reason,
                       diagnosis=diag, decision=dec, plan_outcome=outcome)

    plan = _get(outcome, "plan")

    # ---- 4. 确认闸：READY ≠ CONFIRMED（本层最重要的边界）----
    # 缺少可信确认信号 → 就停在这里。不执行、也不"替用户确认"。
    if confirmed is not True:
        return _result(STAGE_REPAIR_PLAN, "HUMAN_CONFIRMATION_REQUIRED",
                       diagnosis=diag, decision=dec, plan_outcome=outcome)
    if execution_env is None:
        return _result(STAGE_REPAIR_PLAN, "NO_EXECUTION_ENV",
                       diagnosis=diag, decision=dec, plan_outcome=outcome)

    # ---- 5–6. 执行 + 验证（唯一允许产生副作用的一段；仅在显式确认后到达）----
    return _execute_and_verify(plan, execution_env, verify_env,
                               diagnosis=diag, decision=dec, plan_outcome=outcome)


def _execute_and_verify(plan, execution_env, verify_env, **parts):
    """第 5–6 步：5F 执行 → 5G 验证。

    **调用方必须先过确认闸** —— 本函数自身不做确认判定，它只是"闸门之后的动作"，
    被 `advance()` 与 `execute_approved_plan()` 共用，避免两处各写一遍编排。
    """
    execution = execute(plan, execution_env)
    if _get(execution, "status") != "executed":
        return _result(STAGE_EXECUTOR, "EXECUTION_NOT_SUCCESSFUL",
                       execution=execution, **parts)

    # EXECUTED ≠ VERIFIED：执行与验证是两次独立判定，验证可能 FAILED
    if verify_env is None:
        return _result(STAGE_EXECUTOR, "NO_VERIFY_ENV", execution=execution, **parts)

    verification = verify(plan, execution, verify_env)
    v_status = _get(verification, "status")
    reason = {"VERIFIED": "VERIFIED",
              "FAILED": "VERIFICATION_FAILED"}.get(v_status, "VERIFICATION_REFUSED")
    return _result(STAGE_VERIFIER, reason, execution=execution,
                   verification=verification, **parts)


# ---------------------------------------------------------------------------
# 入口 2：已获人工批准的既定计划（Step 5H-R2 确认闸的执行侧）
# ---------------------------------------------------------------------------

def execute_approved_plan(plan, *, confirmed=False, execution_env=None, verify_env=None,
                          diagnosis=None, decision=None, plan_outcome=None):
    """从**已经生成好、并且已经被人批准**的计划出发，只走 5F → 5G。

    与 `advance()` 的分工：`advance()` 从一次失败的分析结果出发走完 5C→5G；
    本函数则用于"确认闸打开之后" —— 计划在等人确认期间已经落库，
    批准时手里只有这份计划，**没有**当时的 `analysis`（也不该为了重放它去存原始事件）。

    确认判据与 `advance()` **完全同一条**：`confirmed is True`。
    本层不推断、不默认、不代填，**不存在任何"计划已批准所以自动为真"的分支** ——
    批准这一事实由接线层用 `core.confirmation.runnable()` 判定后**显式传参**表达，
    本层只做第二道 fail-closed 检查（传了 False / 没传执行环境 → 一律不执行）。
    """
    parts = {}
    if diagnosis is not None:
        parts["diagnosis"] = diagnosis
    if decision is not None:
        parts["decision"] = decision
    if plan_outcome is not None:
        parts["plan_outcome"] = plan_outcome

    if plan is None:
        return _result(STAGE_REPAIR_PLAN, "PLAN_REFUSED", **parts)
    if confirmed is not True:
        return _result(STAGE_REPAIR_PLAN, "HUMAN_CONFIRMATION_REQUIRED", **parts)
    if execution_env is None:
        return _result(STAGE_REPAIR_PLAN, "NO_EXECUTION_ENV", **parts)
    return _execute_and_verify(plan, execution_env, verify_env, **parts)


def _may_enter_repair_plan(decision):
    """优先读 5D 的 `may_enter_repair_plan`；mapping 形态按定义重算（与 5E 同款）。"""
    v = _get(decision, "may_enter_repair_plan")
    if isinstance(v, bool):
        return v
    hint = _get(decision, "repair_hint") or {}
    return (_get(decision, "decision") == "AUTO_FIX"
            and bool(_get(hint, "allowed")))


# ---------------------------------------------------------------------------
# 接线层便捷入口（Hook 用）
# ---------------------------------------------------------------------------

def advance_from_hook(analysis, *, data_root=None, context=None, experience=None,
                      history=None):
    """Hook 专用入口：**恒定** `confirmed=HOOK_CONFIRMED`，且**不构造执行环境**。

    这是"READY ≠ CONFIRMED"在接线层的落点：
    Hook 拿不到可信人工确认 → 既不传 `confirmed=True`，也不构造 `ExecEnv`/`VerifyEnv`。
    因此 5F / 5G 在 Hook 路径上**不可能**被推进。

    `data_root` 仅用于如实记录（本层不读写任何文件）。
    """
    return advance(analysis, context=context, experience=experience,
                   history=history, execution_env=None, verify_env=None,
                   confirmed=HOOK_CONFIRMED)
