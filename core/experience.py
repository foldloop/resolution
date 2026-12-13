"""经验匹配器（V0.1 Step 2）。

分层原则（任务书第九节，不可混淆）：
  failures    = 机器观察到的事实（core/memory.py 自动维护）
  experiences = 人工沉淀的排查经验（本模块【只读】，绝不由 FailureMemory 自动生成）

匹配层：failure_type → category → 经验条目（V0.1 只做类别级匹配）。
同类别下的**选取次序**由本模块的 `order_entries()` 唯一定义（方案 C），
`ExperienceMatcher`（JSONL）与 `core.store` 的 `CategoryMatcher`（SQLite）**必须共用它**，
否则两个实现会分叉（测试走前者、生产走后者）。
fingerprint 级 local experience 匹配是 Phase 6 接口预留（match 的 fingerprint
参数保留但不实现），本版不做。

fail-open（任务书第十节）：文件缺失 / 坏行 / 任何异常都退化为"无匹配"，
绝不向调用方抛出 —— 经验系统不能成为 Agent 的新单点故障。
"""

import json
import os


# ---------------------------------------------------------------------------
# 同类别选取规则（方案 C）—— 唯一实现，两个 matcher 共用
# ---------------------------------------------------------------------------

#: 学出来的经验的 id 前缀（与 `core.experience_builder.EXPERIENCE_ID_PREFIX` 同值；
#: `tests/test_arbitration.py` 的 A20 断言两者一致，防止定义漂移）。
LEARNED_ID_PREFIX = "learned-"


def is_learned(entry):
    """这条经验是不是"系统学出来的"（按既有的 id 命名约定识别）。

    与 `core.experience_builder.is_learned` 同一判据、同一前缀常量（A20 断言一致）。
    这里不 import 后者，是为了避免 `experience ← experience_builder` 的循环依赖
    （后者已经 import 本模块的 TYPE_TO_CATEGORY）。
    """
    return isinstance(entry, dict) and str(entry.get("id") or "").startswith(LEARNED_ID_PREFIX)


def selection_rank(entry):
    """经验条目的选取次序（越小越优先）。**唯一实现，两个 matcher 共用。**

      0  **手写** local 且声明了 `repair_policy`   ← 用户显式配置的修复策略
      1  **学出来的**（`learned-*`）且声明了 policy ← 系统从成功修复沉淀的产物
      2  `builtin`                                ← 随安装分发的经典经验
      3  其余（未声明 policy 的 local、未知 source）

    ---- 为什么把 learned 从原来的 rank 0 里拆出来（Milestone 5 / R1）----
    旧规则只按"local ∧ policy ≠ None"分档，组内再按 `id` 升序；而 learned 的 id 是
    `learned-<hex>`，字典序**恒小于**手写的 `local-*`（`e` < `o`）⇒ 同类失败第二次起，
    学出来的经验会抢走**用户明确配置**的那条，5D 的修复轴随之从 `ALLOW` 掉回 `DENY`
    （`AUTO_FIX → INJECT`）。这是权限相关的排序缺陷；本层只回答"谁应该被选择"。

    ---- 为什么**没有**排成 `manual_local > builtin > learned` ----
    那是 Milestone 4 的**信任等级**（展示用），不是选择次序，两者不能混用：
      · builtin 覆盖全部 8 个 canonical 类别，而 local 的 category 同样被限制在这 8 类 ——
        若 builtin 压过 learned，learned 将**永远**选不中，M2 的学习闭环直接失效
        （spec Case 7「不存在手写 local → learned 可以正常被命中」也不可能成立）；
      · 这两种选择在**权限上完全等价**：builtin 的 policy 被 5D 忽略
        （`POLICY_IGNORED_BUILTIN`），learned 只带 `mode=inject` ⇒ 两者都是
        `context=INJECT / repair=DENY`，谁都不会变成 `AUTO_FIX`（A4b 逐字断言）。
    所以这里保持 builtin 与 learned 的**既有相对次序**不变，只把"手写 local"提到它们之上。

    ---- 为什么未声明 policy 的 local 仍在最后 ----
    它本来就不参与授权竞争（5D 判 `INJECT` / `DISPLAY`），而"**声明了**但结构非法"的 local
    仍留在 rank 0：让 5D 判 `POLICY_INVALID → DISPLAY`（最保守），
    而不是放 builtin 进来注入 —— "用户声明了却当没看见"是更危险的读法（A6 钉住）。
    """
    if entry.get("source") == "local" and entry.get("repair_policy") is not None:
        return 1 if is_learned(entry) else 0
    if entry.get("source") == "builtin":
        return 2
    return 3


def order_entries(entries):
    """按选取规则排序：`selection_rank` 升序，组内按 `id` 升序（确定性，不依赖文件/行序）。"""
    return sorted(entries, key=lambda e: (selection_rank(e), str(e.get("id") or "")))


# failure_type → 问题类别（experience category）。
# 纯数据声明，位于本模块而非 fingerprint.py（Step 1 已冻结，职责单一）。
# 覆盖 signatures/rules.json 当前产出的全部 13 个 failure_type，无歧义。
TYPE_TO_CATEGORY = {
    "COMMAND_NOT_FOUND": "command_not_found",
    "PATH_NOT_FOUND": "path_not_found",
    "FILE_NOT_FOUND": "path_not_found",
    "ITEM_NOT_FOUND": "path_not_found",
    "PYTHON_DEP": "dependency",
    "NODE_DEP": "dependency",
    "NPM_ERROR": "dependency",
    "VERSION_CONFLICT": "version_conflict",
    "PARAMETER_ERROR": "env_config",
    "PERMISSION_DENIED": "permission",
    "GIT_ERROR": "git_state",
    "GIT_CONFLICT": "git_state",
    "PORT_IN_USE": "port_occupied",
}


def _load_jsonl(path):
    """读取 JSONL，坏行跳过，文件缺失返回空列表。"""
    items = []
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue  # 坏行跳过，不阻塞
                if isinstance(obj, dict) and all(
                    (k not in obj or obj[k] is None or isinstance(obj[k], list))
                    for k in ("common_causes", "checks", "hints")
                ):
                    items.append(obj)
    except OSError:
        pass  # 文件不存在 → 无经验
    return items


class ExperienceMatcher:
    def __init__(self, data_root):
        exp_dir = os.path.join(data_root, "data", "experiences")
        self.builtin_path = os.path.join(exp_dir, "builtin.jsonl")
        self.local_path = os.path.join(exp_dir, "local.jsonl")

    def _entries(self):
        """builtin + local 的全部条目（**基础装载顺序**；选取次序由 `order_entries()` 决定）。"""
        builtin = _load_jsonl(self.builtin_path)
        local = _load_jsonl(self.local_path)
        for e in builtin:
            e.setdefault("source", "builtin")
        for e in local:
            e.setdefault("source", "local")
        return builtin + local

    def category_of(self, failure_type):
        return TYPE_TO_CATEGORY.get(failure_type)

    def match(self, failure_type, fingerprint=None):
        """返回该 failure_type 匹配的全部经验，**已按选取规则排序**（`order_entries`）。

        fingerprint 参数为 Phase 6 的 fingerprint 级 local experience 匹配
        接口预留，当前实现忽略它。
        """
        cat = self.category_of(failure_type)
        if not cat:
            return []
        return order_entries([e for e in self._entries() if e.get("category") == cat])

    def match_one(self, failure_type, fingerprint=None):
        """返回**选取规则下的最优匹配**（`match()` 首条），无匹配返回 None。"""
        m = self.match(failure_type, fingerprint)
        return m[0] if m else None
