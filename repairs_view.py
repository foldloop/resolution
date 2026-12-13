#!/usr/bin/env python3
"""Resolution 只读视图层（V0.1 Milestone 3）——CLI 与 Web Dashboard 共用。

为什么单独一层
--------------
Part 1（CLI）与 Part 2（Web Dashboard）需要**同一份**"这条修复现在走到哪一步了"
和"这条经验被用过几次"。若各写一遍，两边迟早会给出不同的答案。
本模块把这段**只读组织**集中到一处，两个入口都只是渲染它。

纪律（与 core/ 各层对齐）
------------------------
  - **零写入**：只调用仓储的既有只读方法（`confirmations` / `results_of` /
    `learning_record` / `experiences.get` / `failures.all` / `count`），
    不做任何状态转移、不 sweep、不落库。
  - **零判定**：不重新做诊断 / 决策 / 计划 / 确认判定。
    "学到的经验"这一项**不是**本层推断出来的——它是复用 Milestone 2 的
    `experience_builder.should_learn` + 确定性 id 反查出来的**既有事实**
    （库里真的存在这条 id 才算数）。
  - **不改 schema**：使用次数与最近验证都由 `repair_attempts` / `repair_results`
    里已有的数据派生，不新增列。
  - 只消费已经发生并可核对的数据，不产生新的语义。
"""

import datetime
import json
import os

from core import experience_builder as E
from core import explain as EX
from core import trust as T
from core import bounds as bounds_mod

#: 展示分组（与 spec Part 2 的三组一一对应）
GROUP_BUILTIN = "builtin"
GROUP_LOCAL = "local"
GROUP_LEARNED = "learned"
GROUPS = (GROUP_BUILTIN, GROUP_LOCAL, GROUP_LEARNED)

#: 链路七阶段（Repair Timeline）
STEP_ORDER = ("failure", "diagnosis", "decision", "repair_plan",
              "confirmation", "execution", "verification", "experience")

STEP_LABELS = {
    "failure": "Failure",
    "diagnosis": "Diagnosis",
    "decision": "Decision",
    "repair_plan": "RepairPlan",
    "confirmation": "Confirmation",
    "execution": "Execution",
    "verification": "Verification",
    "experience": "Experience",
}

#: 阶段状态（供前端着色；不代表任何新判定，只是把已有取值翻译成四种显示状态）
STATE_DONE = "done"
STATE_WAITING = "waiting"
STATE_SKIPPED = "skipped"
STATE_FAILED = "failed"


def now_iso():
    return datetime.datetime.now().strftime("%Y-%m-%dT%H:%M:%S")


def json_obj(raw):
    """DB 文本列 → dict（非法 / 非 object → {}）。"""
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def group_of(exp):
    """经验归组：builtin / local / learned（learned 是 local 的子集，用 id 前缀识别）。"""
    if isinstance(exp, dict) and exp.get("source") == "builtin":
        return GROUP_BUILTIN
    if E.is_learned(exp):
        return GROUP_LEARNED
    return GROUP_LOCAL


# ---------------------------------------------------------------------------
# 修复记录（Repair Timeline 的数据源）
# ---------------------------------------------------------------------------

def _plan_view(plan):
    """只取展示需要的几个字段（完整计划快照仍由 CLI 的 show 单独读取）。"""
    if not isinstance(plan, dict):
        return {}
    tgt = plan.get("target") if isinstance(plan.get("target"), dict) else {}
    acts = plan.get("actions") or []
    first = acts[0] if acts and isinstance(acts[0], dict) else {}
    ver = plan.get("verification") if isinstance(plan.get("verification"), dict) else {}
    return {
        "plan_id": plan.get("plan_id"),
        "category": plan.get("category"),
        "ecosystem": tgt.get("ecosystem"),
        "target_name": tgt.get("name"),
        "from_declaration": tgt.get("from_declaration"),
        "action_kind": first.get("kind"),
        "verification_kind": ver.get("kind"),
    }


def _derived_learned_id(store, request_id, outcome):
    """这条请求**真的**产出了哪条经验（库里存在才算）—— 复用 Milestone 2 的既有结论。"""
    if outcome != E.LEARNABLE_OUTCOME:
        return None
    record = store.repairs.learning_record(request_id)
    ok, _code = E.should_learn(record)
    if not ok:
        return None
    candidate = E.experience_id_for(E.learning_key(record))
    return candidate if store.experiences.get(candidate) is not None else None


def _step(stage, value, state):
    return {"stage": stage, "label": STEP_LABELS[stage], "value": value, "state": state}


def build_steps(rec):
    """把一条记录翻译成 Repair Timeline（Failure → … → Verification）。

    每一步都只映射**已经存在的字段**；取不到就如实标 `skipped`，
    绝不用"看起来合理"的值补齐。
    """
    conf = rec["effective_status"]
    if conf == "pending":
        conf_state = STATE_WAITING
    elif conf == "approved":
        conf_state = STATE_DONE
    elif conf in ("rejected", "expired"):
        conf_state = STATE_SKIPPED
    else:
        conf_state = STATE_FAILED

    ex = rec["execution_status"]
    if ex == "executed":
        ex_state = STATE_DONE
    elif ex:
        ex_state = STATE_FAILED
    elif conf == "pending":
        ex_state = STATE_WAITING
    else:
        ex_state = STATE_SKIPPED

    vf = rec["verification_status"]
    if vf == "VERIFIED":
        vf_state = STATE_DONE
    elif vf:
        vf_state = STATE_FAILED
    elif ex == "executed" or conf == "pending":
        # 已执行但还没验证结果 / 还没批准执行 —— 两种都是"链路尚未走完"，一律 awaiting
        vf_state = STATE_WAITING
    else:
        vf_state = STATE_SKIPPED

    steps = [
        _step("failure", rec["fingerprint"], STATE_DONE if rec["fingerprint"] else STATE_SKIPPED),
        _step("diagnosis", rec["diagnosis_id"], STATE_DONE if rec["diagnosis_id"] else STATE_SKIPPED),
        _step("decision", rec["decision_id"], STATE_DONE if rec["decision_id"] else STATE_SKIPPED),
        _step("repair_plan", rec["plan_id"], STATE_DONE if rec["plan_id"] else STATE_SKIPPED),
        _step("confirmation", conf, conf_state),
        _step("execution", ex or "not_run", ex_state),
        _step("verification", vf or "not_run", vf_state),
    ]
    if rec["learned_experience_id"]:
        steps.append(_step("experience", rec["learned_experience_id"], STATE_DONE))
    return steps


def record_of(store, req, stats=None, experience=None):
    """一条确认请求 + 执行结果 → 展示记录（只读）。

    Milestone 4 追加两项（都只消费已有数据）：
      `experience_trust`      授权这条修复的经验的可信度档案（来源 / 等级 / 成功失败次数）
      `decision_explanation`  从**计划快照**重建的授权链（为什么这份计划能被生成）
    """
    results = store.repairs.results_of(req.request_id)
    last = results[-1] if results else {}
    detail = json_obj(last.get("detail"))
    plan = req.plan if req.has_plan else {}
    pv = _plan_view(plan)
    outcome = last.get("outcome")

    rec = {
        "request_id": req.request_id,
        "status": req.status,
        "effective_status": req.effective_status(),
        "has_plan": bool(req.has_plan),
        "plan_id": req.repair_plan_id,
        "diagnosis_id": req.diagnosis_id,
        "decision_id": req.decision_id,
        "experience_id": req.experience_id,
        "fingerprint": req.fingerprint,
        "session_id": req.session_id,
        "created_at": req.created_at,
        "reason": req.reason,
        "category": pv.get("category"),
        "ecosystem": pv.get("ecosystem"),
        "target_name": pv.get("target_name"),
        "action_kind": pv.get("action_kind"),
        "verification_kind": pv.get("verification_kind"),
        "outcome": outcome,
        "verified_at": last.get("verified_at"),
        "execution_status": detail.get("execution_status"),
        "execution_failure_reason": detail.get("execution_failure_reason"),
        "verification_status": detail.get("verification_status"),
        "result_count": len(results),
        "learned_experience_id": _derived_learned_id(store, req.request_id, outcome),
    }
    rec["steps"] = build_steps(rec)

    # ---- Milestone 4：可信度 + 决策解释（只读投影，不改变任何判定）----
    if experience is None and req.experience_id:
        experience = store.experiences.get(req.experience_id)
    if stats is None:
        stats = experience_stats(store)
    slot = stats.get(req.experience_id) or {}
    rec["experience_trust"] = (T.profile(experience, slot, slot.get("learned_from"),
                                        slot.get("matched_count"))
                               if experience is not None else None)
    rec["decision_explanation"] = EX.explain_from_plan_snapshot(
        {**rec, "plan": plan}, experience=experience, trust=rec["experience_trust"])
    return rec


def repair_records(store, limit=None):
    """全部确认请求（含已裁决）→ 展示记录列表，新到旧。"""
    stats = experience_stats(store)                    # 一次统计，供每条记录复用
    exps = {e["id"]: e for e in store.experiences.list()}
    out = []
    for req in store.repairs.confirmations(limit=limit):
        out.append(record_of(store, req, stats=stats, experience=exps.get(req.experience_id)))
    return out


def repair_record_ex(store, request_id):
    """单条 + **诊断原因**：`(记录 | None, 结论码)`。

    行不在 → `NOT_FOUND`；行在但记录非法 → `MALFORMED` / `UNKNOWN_STATUS`。
    与 `repair_record` 共用仓储同一套校验，只多给一个原因码（见
    仓储 `get_confirmation_ex`）—— 用来避免把"记录被改坏"报成"没有这条请求"。
    """
    req, code = store.repairs.get_confirmation_ex(request_id)
    if req is None:
        return None, code
    stats = experience_stats(store)
    experience = store.experiences.get(req.experience_id) if req.experience_id else None
    return record_of(store, req, stats=stats, experience=experience), code


def repair_record(store, request_id):
    """单条；不存在返回 None（不猜）。"""
    return repair_record_ex(store, request_id)[0]


# ---------------------------------------------------------------------------
# 经验使用统计与可信度（Milestone 4 / Part 1–2）
# ---------------------------------------------------------------------------

def _light_records(store):
    """统计用的**最小记录**：只取 trust.statistics 需要的五个字段。

    与 `record_of()` 分开是为了不把"渲染用"的开销（步骤链、学到经验反查）卷进统计。
    """
    out = []
    for req in store.repairs.confirmations():
        results = store.repairs.results_of(req.request_id)
        last = results[-1] if results else {}
        out.append({
            "request_id": req.request_id,
            "experience_id": req.experience_id,
            "outcome": last.get("outcome"),
            "effective_status": req.effective_status(),
            "verified_at": last.get("verified_at"),
            "created_at": req.created_at,
        })
    return out


def _pipeline_rows(data_root, max_bytes=None):
    """读 `runtime/hook.log` 里 `kind="pipeline"` 的行（只含标识与结论码），新到旧。

    M7 Step 2：`hook.log` 是 append-only 且**永不轮转**，原实现每次调用都**全文扫描**
    （实测 50 000 行 0.184 s，100 万行 ≈ 3.7 s；而 `experiences show` / `repairs show`
    / dashboard 每次都会走到这里）。现在只读**末尾** `max_bytes` 字节。

    口径变化（如实声明）：`matched_count` / `cli decisions` 变成**最近窗口内**的计数，
    只可能**少算**，绝不会多算。
    """
    path = os.path.join(data_root, "runtime", "hook.log")
    rows = []
    for line in bounds_mod.read_tail_lines(path, max_bytes):
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except (ValueError, TypeError):
            continue
        if isinstance(obj, dict) and obj.get("kind") == "pipeline":
            rows.append(obj)
    rows.reverse()
    return rows


def matched_counts(data_root, max_bytes=None):
    """`{experience_id: 次数}` —— Hook 判定时**选中**它的次数（含只注入、不生成计划的情形）。

    这是 `usage_count`（据它生成计划）之外的**另一个事实**，两者口径不同，刻意分开呈现：
    只带 `mode=inject` 的经验会一直被命中，却永远不产生 confirmation ⇒ usage_count 恒为 0。

    M7 Step 2：只读日志末尾 `max_bytes` 字节（默认 `bounds.MAX_LOG_BYTES`），
    避免日志无限增长后每次查询都变成全量扫描。
    """
    out = {}
    for row in _pipeline_rows(data_root, max_bytes=max_bytes):
        eid = row.get("experience_id")
        if eid:
            out[eid] = out.get(eid, 0) + 1
    return out


def experience_stats(store):
    """`{experience_id: 统计}` —— 全部由既有数据现算（`repair_results` + 确认记录），不复制数据。

    统计口径见 `core.trust.statistics` 的 docstring。额外补两项**溯源**：
      `learned_from`        学出来的经验是由哪一条请求产出的（用于"最近验证"回退）
      `source_request_id`   同上，保持 Milestone 3 的字段名兼容
      `matched_count`       Hook 判定时选中它的次数（来自 runtime/hook.log）
    """
    light = _light_records(store)
    matched = matched_counts(store.data_root)
    ids = set(matched)
    for r in light:
        if r["experience_id"]:
            ids.add(r["experience_id"])

    out = {}
    for eid in ids:
        out[eid] = T.statistics(light, eid)

    for eid, n in matched.items():
        out.setdefault(eid, T.statistics([], eid))["matched_count"] = n

    # 学出来的经验：把"产出它的那次修复"也记进溯源（不改统计口径）
    for r in light:
        if r["outcome"] != E.LEARNABLE_OUTCOME:
            continue
        learned_id = _derived_learned_id(store, r["request_id"], r["outcome"])
        if not learned_id:
            continue
        slot = out.setdefault(learned_id, T.statistics([], learned_id))
        slot["learned_from"] = r["request_id"]
        slot["source_request_id"] = r["request_id"]
        if slot["last_verified"] is None and r["verified_at"]:
            slot["last_verified"] = r["verified_at"]
            slot["last_verified_source"] = "learned_from"
    return out


def experience_trust(store, experience_id):
    """单条经验的可信度档案（spec Part 1 的输入 experience_id → 输出 JSON）；不存在 → None。"""
    exp = store.experiences.get(experience_id)
    if exp is None:
        return None
    stats = experience_stats(store).get(experience_id) or {}
    return T.profile(exp, stats, stats.get("learned_from"), stats.get("matched_count"))


def experience_groups(store):
    """按 builtin / local / learned 分组，补上使用次数、最近验证与**可信度等级**。"""
    stats = experience_stats(store)
    groups = {g: [] for g in GROUPS}
    for exp in store.experiences.list():
        s = stats.get(exp["id"]) or {}
        item = dict(exp)
        item["group"] = group_of(exp)
        item.update(T.profile(exp, s, s.get("learned_from"), s.get("matched_count")))
        item["source_request_id"] = s.get("source_request_id")
        groups[item["group"]].append(item)
    return groups


# ---------------------------------------------------------------------------
# 决策解释记录（Milestone 4 / Part 3 —— 从 runtime/hook.log 读**已发生**的判定）
# ---------------------------------------------------------------------------

def drift_line(drift, repairs=None):
    """把 `self_check()` / `structure_repairs` 拼成**一行**人话（CLI `status` 与 Web 共用）。

    纯展示：**不做任何判定、不改任何数据**（与 `repairs_view` 其余部分同一纪律）。
    """
    drift = drift or {}
    parts = []
    if drift.get("missing_tables"):
        parts.append("缺表 " + "、".join(drift["missing_tables"]))
    if drift.get("missing_columns"):
        parts.append("缺列 " + "；".join(
            "%s.%s" % (t, c) for t, cols in sorted(drift["missing_columns"].items())
            for c in cols))
    if drift.get("missing_indexes"):
        parts.append("缺索引 " + "、".join(drift["missing_indexes"]))
    if parts:
        return "**DRIFT** —— " + "；".join(parts) + "（缺表只报不修：请勿据此认为数据已丢）"
    if repairs:
        return "已自动补齐 " + "、".join(
            str(x[1]) if isinstance(x, (list, tuple)) and len(x) > 1 else str(x)
            for x in repairs)
    v = drift.get("version") or {}
    if v.get("state") == "uninitialized":
        return "OK（版本号缺失或为 0，已按全新安装初始化 · schema v%s）" % v.get("expected", "?")
    counts = drift.get("counts") or {}
    return "OK（%s 表 / %s 列 / %s 索引 · schema v%s）" % (
        counts.get("tables", 0), counts.get("columns", 0), counts.get("indexes", 0),
        v.get("expected", "?"))


def decision_log(data_root, store=None, limit=None):
    """读 `runtime/hook.log` 的 `kind="pipeline"` 行 → 逐条给出决策解释。

    这是**唯一**持久化了真实决策的地方（Hook 路径每判一次写一行，只含标识与结论码）。
    字段比 DecisionResult 少（`policy_source` / `repair_policy` 没落库）——解释会如实标注
    "本记录未记录该项"，**绝不补猜**（见 core/explain 的 limits）。
    """
    rows = _pipeline_rows(data_root)
    if isinstance(limit, int) and limit > 0:
        rows = rows[:limit]

    out = []
    for row in rows:
        experience = None
        trust = None
        eid = row.get("experience_id")
        if eid and store is not None:
            experience = store.experiences.get(eid)
            if experience is not None:
                trust = experience_trust(store, eid)
        out.append({
            "at": row.get("at"),
            "mode": row.get("mode"),
            "session_id": row.get("session_id"),
            "turn_id": row.get("turn_id"),
            "explanation": EX.explain_from_log_line(row, experience=experience, trust=trust),
        })
    return out



# ---------------------------------------------------------------------------
# Dashboard 汇总
# ---------------------------------------------------------------------------

def dashboard(store, recent=10, decisions=5):
    """指标卡数据 —— 全部是对既有表的一次计数，不做任何推断。

    Milestone 4 追加：经验按**可信等级**的分布，以及最近几条决策解释
    （后者读 `runtime/hook.log`，是唯一持久化了真实决策的地方）。
    """
    records = repair_records(store)
    groups = experience_groups(store)
    all_exps = [e for g in GROUPS for e in groups[g]]
    counts = {
        "captured_failures": store.failures.count(),
        "successful_repairs": sum(1 for r in records if r["outcome"] == "VERIFIED"),
        "pending_confirmations": sum(1 for r in records if r["effective_status"] == "pending"),
        "learned_experiences": len(groups[GROUP_LEARNED]),
        "builtin_experiences": len(groups[GROUP_BUILTIN]),
        "local_experiences": len(groups[GROUP_LOCAL]),
        "total_confirmations": len(records),
        "rejected_or_expired": sum(1 for r in records
                                   if r["effective_status"] in ("rejected", "expired")),
        "failed_repairs": sum(1 for r in records
                              if r["outcome"] and r["outcome"] != "VERIFIED"),
        # ---- Milestone 4：可信度分布 ----
        "trust_high": sum(1 for e in all_exps if e.get("trust_level") == T.TRUST_HIGH),
        "trust_medium": sum(1 for e in all_exps if e.get("trust_level") == T.TRUST_MEDIUM),
        "trust_low": sum(1 for e in all_exps if e.get("trust_level") == T.TRUST_LOW),
    }
    return {
        "counts": counts,
        "generated_at": now_iso(),
        "recent_repairs": records[:recent],
        "recent_decisions": decision_log(store.data_root, store=store, limit=decisions),
    }
