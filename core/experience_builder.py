"""经验学习闭环的构造层（V0.1 Milestone 2）——**纯函数，无 I/O，不 import Store**。

职责：把**一次已验证成功的修复记录**翻译成**一条可被 matcher 复用的本地经验**。
它不读库、不写库、不做判断之外的事；持久化归接线层（同 5F §10.3 / 5G §8 / 5H 的纪律）。

数据来源（一次 `VERIFIED` 之后，库里已有什么）
----------------------------------------------
    repair_attempts   id / created_at / session_id / **fingerprint** / strategy(=plan_id) /
                      status / notes(blob: 含 **plan 快照**)
    repair_results    attempt_id / **outcome** / verified_at / detail

    → 计划快照里就带着 category、action kind、target、preconditions、verification，
      所以"学到什么"完全来自**已经发生并被验证过的事实**，不需要任何推断或总结。

关于 `failure_type`（指令要求，但**无法入库**）
-----------------------------------------------
`experiences` 表的列是 id/source/category/title/common_causes/checks/hints/repair_policy/
created_at/updated_at，且 `validate_experience` 明确拒绝额外字段（`tests/test_serve.py` 的
S16 把"拒绝 failure_type"钉死了）。**所以本模块不写 `failure_type`**，理由不止于此：

  - **matcher 不需要它**：`CategoryMatcher.match_one(failure_type)` 先做
    `failure_type → TYPE_TO_CATEGORY → category`，再按 **category** 取经验。存 category 就够。
  - **它已经存下来了**：`repair_attempts.fingerprint` 形如 `PYTHON_DEP|requests`，
    首段就是 failure_type。它只用于**去重键与审计**，不重复塞进 experiences。

同理**不写** `confidence` / `状态字段` —— schema 不支持，且本模块不发明新语义。

★ 生成的经验必须带 `repair_policy`，否则**永远匹配不到**（这是实测出来的硬约束）
-------------------------------------------------------------------------------
`core.experience.selection_rank`（Milestone 2 **不得修改**）：

    rank 0  local 且 repair_policy 非 None      ← 只有这一档能压过 builtin
    rank 1  builtin                             ← 8 个 canonical 类别**全覆盖**
    rank 2  其余（含**未声明 policy 的 local**）

而 `match_one` 只取首条。实测：生成的 local 经验**不带 policy → rank 2 → 被 builtin 挡住**，
`match_one` 永远返回 builtin —— 经验入库了，但生产路径上**永远用不到**，闭环名义存在、实际断裂。

合法 `mode` 里只有两个能让它排在 rank 0：

    mode = "inject"               → rank 0，5D 判 **INJECT**（进上下文，**不授予修复权**）← 本版采用
    mode = "auto_fix_candidate"   → rank 0，5D 判 **AUTO_FIX**（**系统自我授予修复权**）

**本版取 `inject`**：它让"第二次能命中新经验"成立，同时**不把自动修复权交给系统自己**。
改成 `auto_fix_candidate` 只需改下面一个常量，但那等于"我们修成功过一次，从此系统自己认为
这一类可以自动修" —— 那是一个**安全性升级**，必须由人明确点头，不能作为一次成功修复的副作用。
"""

import hashlib
import json

from core.experience import TYPE_TO_CATEGORY
from core.repair_plan import INSTALL_KIND_BY_ECOSYSTEM

#: 构造层版本（写进审计与日志，便于日后区分口径）
BUILDER_VERSION = "M2-v1"

#: 经验 id 前缀（一眼能看出"这条是学出来的"，便于审计与人工清理）
EXPERIENCE_ID_PREFIX = "learned-"

#: ★ 生成的经验所携带的授权档位 —— 见模块头。改这一行 = 改变系统的授权语义。
LEARNED_POLICY_MODE = "inject"

#: `source` 恒为 local（学习产物是"本机积累"，不是分发默认）
LEARNED_SOURCE = "local"

#: 只从这一个结果出发学习。（FAILED / REFUSED / REJECTED / PRECONDITION_FAILED 一律不学）
LEARNABLE_OUTCOME = "VERIFIED"

# 结论码（固定模板）
CODE_OK = "OK"
CODE_NO_RECORD = "NO_RECORD"
CODE_NOT_VERIFIED = "NOT_VERIFIED"
CODE_MALFORMED = "MALFORMED"
CODE_UNKNOWN_CATEGORY = "UNKNOWN_CATEGORY"
CODE_UNKNOWN_ACTION = "UNKNOWN_ACTION"
CODE_NO_TARGET = "NO_TARGET"
CODE_UNKNOWN_PLAN = "UNKNOWN_PLAN"
CODES = (CODE_OK, CODE_NO_RECORD, CODE_NOT_VERIFIED, CODE_MALFORMED,
         CODE_UNKNOWN_CATEGORY, CODE_UNKNOWN_ACTION, CODE_NO_TARGET, CODE_UNKNOWN_PLAN)

NOTE_TEMPLATES = {
    CODE_OK: "已从这次验证通过的修复中沉淀出一条本地经验。",
    CODE_NO_RECORD: "没有找到对应的修复记录，不生成经验。",
    CODE_NOT_VERIFIED: "这次修复没有验证通过（非 VERIFIED），不生成经验。",
    CODE_MALFORMED: "修复记录结构不完整，不生成经验。",
    CODE_UNKNOWN_CATEGORY: "记录里的类别不在 canonical 类别内，不生成经验。",
    CODE_UNKNOWN_ACTION: "记录里的动作类型不在 V0.1 支持的封闭枚举内，不生成经验。",
    CODE_NO_TARGET: "记录里没有可识别的目标，不生成经验。",
    CODE_UNKNOWN_PLAN: "记录里缺少计划快照，不生成经验。",
}

#: 已知类别 = 类型映射的值集（`tests/test_serve.py` 的 S24b 断言它与 canonical 8 类一致）
KNOWN_CATEGORIES = tuple(sorted(set(TYPE_TO_CATEGORY.values())))

#: V0.1 的 action kind 封闭枚举（单一事实来源仍在 5E，这里只做白名单投影）
KNOWN_ACTION_KINDS = tuple(sorted(set(INSTALL_KIND_BY_ECOSYSTEM.values())))

#: 记录里**必须**具备的键（缺任意一个 → 不学，fail-closed）
REQUIRED_RECORD_KEYS = ("outcome", "category", "action_kind", "ecosystem", "target_name")

# ---------------------------------------------------------------------------
# 文案模板（**固定模板 + 结构化取值**；不做任何"总结"或生成式改写）
# ---------------------------------------------------------------------------

TEMPLATES = {
    "PY_INSTALL_FROM_DECLARATION": {
        "title": "已声明的 Python 依赖未安装：按声明安装并验证通过",
        "common_causes": ["新克隆 / 新环境后未安装依赖", "虚拟环境被重建或切换"],
        "hint_action": "按现有声明文件安装（只修已声明的依赖，不改声明）",
        "hint_verify": "本机验证方式：导入目标模块",
    },
    "NODE_INSTALL_FROM_LOCK": {
        "title": "Node 依赖未按锁文件安装：按锁文件安装并验证通过",
        "common_causes": ["node_modules 缺失或与 package-lock.json 不一致", "新克隆后未安装"],
        "hint_action": "按 package-lock.json 安装（不改锁文件）",
        "hint_verify": "本机验证方式：解析目标模块",
    },
}

DEFAULT_TEMPLATE = {
    "title": "已验证通过的修复：{action_kind}",
    "common_causes": ["环境未就绪"],
    "hint_action": "执行动作：{action_kind}",
    "hint_verify": "本机验证方式：{verification_kind}",
}


# ---------------------------------------------------------------------------
# 判定：这次该不该学
# ---------------------------------------------------------------------------

def _get(node, name, default=None):
    if node is None:
        return default
    if isinstance(node, dict):
        return node.get(name, default)
    return getattr(node, name, default)


def should_learn(record):
    """返回 `(True/False, code)`。**只有 VERIFIED 才学**，且结构必须可读。

    不学的情形（对应指令 Step 3）：FAILED / REFUSED / REJECTED /
    PRECONDITION_FAILED / 未执行 / 任何非 VERIFIED 的结局。
    """
    if not isinstance(record, dict) or not record:
        return False, CODE_NO_RECORD
    outcome = _get(record, "outcome")
    if not isinstance(outcome, str) or not outcome:
        return False, CODE_MALFORMED
    if outcome != LEARNABLE_OUTCOME:
        return False, CODE_NOT_VERIFIED
    if not all(k in record for k in REQUIRED_RECORD_KEYS):
        return False, CODE_MALFORMED
    if record.get("category") not in KNOWN_CATEGORIES:
        return False, CODE_UNKNOWN_CATEGORY
    if record.get("action_kind") not in KNOWN_ACTION_KINDS:
        return False, CODE_UNKNOWN_ACTION
    name = record.get("target_name")
    if not isinstance(name, str) or not name.strip():
        return False, CODE_NO_TARGET
    if not isinstance(_get(record, "plan", {}), dict):
        return False, CODE_UNKNOWN_PLAN
    return True, CODE_OK


# ---------------------------------------------------------------------------
# 去重键 / id
# ---------------------------------------------------------------------------

def learning_key(record):
    """去重键 = `category | action_kind | ecosystem`。

    刻意**不含目标包名** —— 否则每换一个包就长出一条新经验（`requests`、`urllib3`、
    `charset_normalizer`… 会迅速膨胀）。指令要的是"同一类失败 + 同一类修复策略 → 同一条经验"。
    也不含时间 / history / session —— 同一个学习结论必须永远得到同一个 id。
    """
    return "|".join([str(_get(record, "category") or ""),
                     str(_get(record, "action_kind") or ""),
                     str(_get(record, "ecosystem") or "")])


def experience_id_for(key):
    """确定性 id：`learned-<key 的 sha1 前 12 位>`。

    确定性本身即去重：**同一个学习结论永远算出同一个 id**，
    于是"已有等价经验就不要重复创建"退化成一次 `get(id)` 判断（指令 Step 4）。
    """
    digest = hashlib.sha1(key.encode("utf-8")).hexdigest()[:12]
    return EXPERIENCE_ID_PREFIX + digest


# ---------------------------------------------------------------------------
# 构造
# ---------------------------------------------------------------------------

def _clean_list(values):
    out = []
    for v in values or ():
        if not isinstance(v, str):
            v = _get(v, "statement")          # 允许直接传 precondition 对象
        if isinstance(v, str) and v.strip() and v.strip() not in out:
            out.append(v.strip())
    return out


def build_experience(record, *, created_at=None):
    """把一次 VERIFIED 修复记录构造成一条**本地经验**（纯函数）。

    返回 `(experience_dict, CODE_OK)` 或 `(None, code)`。

    产出的字典**只含 `experiences` 表已支持的字段**：
    `id / source / category / title / common_causes / checks / hints / repair_policy / created_at`。
    **不含** `failure_type` / `confidence` / 任何状态字段（schema 不支持，见模块头）。

    `checks` 直接取自计划里**真实通过的那些前置条件**的 `statement` —— 这是全篇唯一
    "不是模板"的内容，也是这条经验相对 builtin 的增量价值所在。
    """
    ok, code = should_learn(record)
    if not ok:
        return None, code

    action_kind = record["action_kind"]
    tpl = TEMPLATES.get(action_kind, DEFAULT_TEMPLATE)
    target_name = record["target_name"].strip()
    ecosystem = record["ecosystem"]
    verification_kind = _get(record, "verification_kind") or "UNKNOWN_CHECK"

    title = "%s（%s/%s）" % (tpl["title"], ecosystem, target_name)
    common_causes = list(tpl["common_causes"])

    checks = _clean_list(record.get("preconditions"))
    if not checks:
        # 前置条件缺失时**不留空**：checks 是经验的主体，空列表等于一条无用经验
        checks = ["（本次记录未包含前置条件明细）"]

    hints = [
        tpl["hint_action"],
        "%s：%s" % (tpl["hint_verify"], target_name),
        "本机最近一次验证：%s（plan %s）" % (record.get("verified_at") or "",
                                            record.get("plan_id") or ""),
    ]
    hints = [h for h in hints if h and not h.endswith("plan )")]

    key = learning_key(record)
    exp = {
        "id": experience_id_for(key),
        "source": LEARNED_SOURCE,
        "category": record["category"],
        "title": title,
        "common_causes": common_causes,
        "checks": checks,
        "hints": hints,
        # ★ 必须是"非 None 的合法 policy"才能被 match_one 选中（见模块头）
        "repair_policy": {"mode": LEARNED_POLICY_MODE,
                          "required_preconditions": _clean_list(record.get("preconditions"))},
    }
    if created_at:
        exp["created_at"] = created_at
    return exp, CODE_OK


def is_learned(exp):
    """这条经验是不是本模块学出来的（用于审计 / 测试 / 人工区分）。"""
    return isinstance(exp, dict) and str(exp.get("id") or "").startswith(EXPERIENCE_ID_PREFIX)


def note(code):
    return NOTE_TEMPLATES.get(code, "")


def dumps(exp):
    return json.dumps(exp, ensure_ascii=False, sort_keys=True)
