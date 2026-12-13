"""Experience Trust 模型（V0.1 Milestone 4）——**纯函数，无 I/O**。

本模块回答一个问题：**"这条经验凭什么被相信？"**

三个来源，三个等级
------------------
    来源            识别方式                        信任等级   依据
    --------------  ------------------------------  ---------  --------------------------------
    manual_local    experiences.source = 'local'    high       由**人**显式写入并背书
                    且 id 不以 learned- 开头
    builtin         experiences.source = 'builtin'  medium     随分发的通用建议，未经本机验证
    learned         id 以 learned- 开头             low        系统从一次成功修复自动沉淀，无人工复核

**等级是「来源映射」，不是统计推断**（`trust_is_policy = True` 显式标注这一点）：

  - 它是**策略**：值得信的排序由"谁写的"决定，而不是"它成功过几次"；
  - 因此**不会**因为一条 learned 经验成功 10 次就升到 medium/high ——
    那等于让系统用历史给自己提权（本阶段明令禁止"提升 AUTO_FIX 权限"）；
  - 历史统计（成功 / 失败 / 被拒）**如实并列展示**，由人来看，不参与评级。

本阶段 trust **不接入任何判定**：`core.decision` / `core.experience`（matcher）都不读它。
它只回答"该信到什么程度"，不改"能不能修"。真实数据因此可以支撑将来那个决定的裁决
（见交付报告的 R1）；但那是另一个决定，需要明确点头才能做。

`experience` 表**未改动**，`resolution.db` **未改 schema**：全部指标由既有数据现算
（`repair_attempts.notes` 里的 `experience_id` + `repair_results.outcome`）。
"""

from core.experience_builder import EXPERIENCE_ID_PREFIX, is_learned

# ---------------------------------------------------------------------------
# 来源
# ---------------------------------------------------------------------------

SOURCE_MANUAL_LOCAL = "manual_local"
SOURCE_BUILTIN = "builtin"
SOURCE_LEARNED = "learned"
SOURCES = (SOURCE_MANUAL_LOCAL, SOURCE_BUILTIN, SOURCE_LEARNED)

# ---------------------------------------------------------------------------
# 信任等级
# ---------------------------------------------------------------------------

TRUST_HIGH = "high"
TRUST_MEDIUM = "medium"
TRUST_LOW = "low"
TRUST_LEVELS = (TRUST_HIGH, TRUST_MEDIUM, TRUST_LOW)
TRUST_RANK = {TRUST_LOW: 0, TRUST_MEDIUM: 1, TRUST_HIGH: 2}

#: ★ 来源 → 等级。改这张表 = 改变"谁的经验更值得信"这条策略。
BASE_TRUST = {
    SOURCE_MANUAL_LOCAL: TRUST_HIGH,
    SOURCE_BUILTIN: TRUST_MEDIUM,
    SOURCE_LEARNED: TRUST_LOW,
}

#: 等级的一句人话依据（固定模板；不生成、不总结）
TRUST_BASIS = {
    SOURCE_MANUAL_LOCAL: "由人显式写入的本地经验：本机有人为它背过书。",
    SOURCE_BUILTIN: "随分发的内置经验：通用建议，没有在本机被验证过。",
    SOURCE_LEARNED: "由系统从一次成功修复自动沉淀：没有经过人工复核。",
}

#: 统计口径常量（写清"什么算成功/失败/被拒"，避免各处理解不同）
OUTCOME_VERIFIED = "VERIFIED"
STATUS_REJECTED = "rejected"
STATUS_EXPIRED = "expired"


def source_of(exp):
    """经验 → 来源（`manual_local` / `builtin` / `learned`）。

    `source` 字段优先于 id 命名（不靠名字猜来源）；输入不可读 → `None`（不猜）。
    """
    if exp is None or not isinstance(exp, dict):
        return None
    if exp.get("source") == "builtin":
        return SOURCE_BUILTIN
    if is_learned(exp):                      # 复用 M2 的判定，不重复写前缀规则
        return SOURCE_LEARNED
    return SOURCE_MANUAL_LOCAL


def base_trust(source):
    """来源 → 等级；未知来源 → `None`（不猜）。"""
    return BASE_TRUST.get(source)


def trust_rank(level):
    """等级 → 可比较的整数；未知 → -1（供将来做 tie-break 时使用，本阶段不参与判定）。"""
    return TRUST_RANK.get(level, -1)


# ---------------------------------------------------------------------------
# 统计（输入是"已经取出的记录"，本函数不查库）
# ---------------------------------------------------------------------------

EMPTY_STATS = {
    "usage_count": 0,
    "success_count": 0,
    "failure_count": 0,
    "rejected_count": 0,
    "attempted_count": 0,
    "success_rate": None,
    "last_verified": None,
    "last_verified_source": None,
    "last_used_at": None,
}


def statistics(records, experience_id):
    """一条经验的使用统计 —— 纯函数，只数**已经取出的记录**。

    `records`：与 `repairs_view.record_of()` 同形的 dict 列表（可含多条经验）。
    只统计 `experience_id` 与入参相等的那部分。

    口径（与 5G / 确认闸的语义一一对应，不新增定义）：
      usage_count     该经验被**引用**过多少次（"5D 依据哪条经验给出这次处置"）
      success_count   引用它的请求里，结局为 `VERIFIED` 的次数（5G 独立验证成立）
      failure_count   引用它的请求里，**已执行/已验证但结论不是 VERIFIED** 的次数
                      （执行未成功、验证失败或验证被拒）
      rejected_count  引用它的请求**没有执行**的次数（被拒绝 / 已过期）
      attempted_count success + failure（有结局的那些），用于算成功率
      success_rate    success / attempted；**还没产生过结局时为 None**（不用 0 冒充）
      last_verified   最近一次 VERIFIED 的时间；学出来的经验若还没被引用过，
                      退回"产出它的那次修复"的验证时间（`last_verified_source=learned_from`）
      last_used_at    最近一次被引用的（请求创建）时间
    """
    out = dict(EMPTY_STATS)
    if not experience_id or not records:
        return out

    for r in records:
        if not isinstance(r, dict) or r.get("experience_id") != experience_id:
            continue
        out["usage_count"] += 1

        created = r.get("created_at")
        if created and (out["last_used_at"] is None or created > out["last_used_at"]):
            out["last_used_at"] = created

        outcome = r.get("outcome")
        status = r.get("effective_status") or r.get("status")
        ts = r.get("verified_at")

        if outcome == OUTCOME_VERIFIED:
            out["success_count"] += 1
            if ts and (out["last_verified"] is None or ts > out["last_verified"]):
                out["last_verified"] = ts
                out["last_verified_source"] = "verified_use"
        elif outcome:
            out["failure_count"] += 1
        elif status in (STATUS_REJECTED, STATUS_EXPIRED):
            out["rejected_count"] += 1
        # 其余（pending / approved 但还没执行）不计入任何结局

    out["attempted_count"] = out["success_count"] + out["failure_count"]
    if out["attempted_count"]:
        out["success_rate"] = round(out["success_count"] / out["attempted_count"], 4)
    return out


def profile(exp, stats=None, learned_from=None, matched_count=None):
    """经验 → 可信度档案（spec Part 1 的输出形状）。

    返回 dict：
      experience_id / source / trust_level / trust_basis / trust_is_policy
      + `statistics()` 的全部字段
      + `matched_count`（Hook 判定时**选中**它的次数，来自 runtime/hook.log）
      + `learned_from`（学出来的经验的来源请求 id，若有）

    `usage_count` 与 `matched_count` 是两个**不同**的事实，不要混为一谈：
      matched_count  5D/经验匹配层在判定时选中了它（含只注入、不生成计划的情形）
      usage_count    据它**生成了修复计划**（进入确认闸，落 `repair_attempts`）的次数
    只给 `inject` 的经验可以一直被命中，却**永远**不会让 usage_count 增长 ——
    这是真实的口径差异，不该用一个数字含糊掉。
    """
    src = source_of(exp)
    level = base_trust(src)
    stat = dict(EMPTY_STATS)
    if isinstance(stats, dict):
        stat.update({k: v for k, v in stats.items() if k in EMPTY_STATS})
    return {
        "experience_id": (exp or {}).get("id") if isinstance(exp, dict) else None,
        "source": src,
        "trust_level": level,
        "trust_rank": trust_rank(level),
        "trust_basis": TRUST_BASIS.get(src),
        # ★ 显式声明"等级是策略而非统计推断"，避免被误读成"成功多了就升级"
        "trust_is_policy": True,
        "matched_count": int(matched_count) if isinstance(matched_count, int) else 0,
        "learned_from": learned_from,
        **stat,
    }


def note(source):
    """来源的一句人话（供 CLI / 页面直接展示）。"""
    return TRUST_BASIS.get(source, "")


__all__ = [
    "SOURCE_MANUAL_LOCAL", "SOURCE_BUILTIN", "SOURCE_LEARNED", "SOURCES",
    "TRUST_HIGH", "TRUST_MEDIUM", "TRUST_LOW", "TRUST_LEVELS", "TRUST_RANK",
    "BASE_TRUST", "TRUST_BASIS", "EMPTY_STATS", "EXPERIENCE_ID_PREFIX",
    "source_of", "base_trust", "trust_rank", "statistics", "profile", "note",
]
