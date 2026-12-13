"""experiences 仓储：SQLite 上的 builtin（只读）与 local（CRUD）。"""

import datetime
import json
import secrets

# 选取次序的**唯一实现**来自 core.experience（只读复用，不在本层复制规则）
from core.experience import order_entries

from ..errors import StoreError
from ..validation import (
    CANONICAL_CATEGORIES,
    EDITABLE_EXP_FIELDS,
    IMMUTABLE_EXP_FIELDS,
    policy_from_column,
    policy_to_column,
    validate_experience,
)

__all__ = ["ExperienceRepo", "CategoryMatcher", "CANONICAL_CATEGORIES"]


def _today():
    """**仅用于 id 生成**（`local-YYYYMMDD-…`，见 `_gen_id`）。

    ⚠ 不要再用它打时间戳 —— 时间戳一律走 `_now()`（M7-P2-2）。
    """
    return datetime.date.today().isoformat()


def _now():
    """秒级时间戳（M7-P2-2：`created_at` / `updated_at` 精细化）。

    形态与系统里**既有**的时间戳约定**逐字符一致**：`repairs.py` 的
    `datetime.now().strftime("%Y-%m-%dT%H:%M:%S")`、`confirmation.now_iso()`、
    `migrations._utcnow_iso()`。这样不同来源的时间戳**长度相同、可直接字典序比较**
    （`trust.statistics()` 就是拿字符串比大小的），才谈得上"同日多次 refresh 可分辨"。

    此前这里用 `date.today().isoformat()`（**只有日期**，10 字符）⇒ 同日 refresh 写回的
    `updated_at` 与刷新前**完全相同**，刷新在库里不可见（M7-C6）。
    方向安全：只是把时间戳写得更细，**不参与任何判定**，也不改变"调用方显式给出的
    `created_at` 原样沿用"这条契约（冻结的 `builtin.jsonl` 仍写它自己的日期值）。
    """
    return datetime.datetime.now().strftime("%Y-%m-%dT%H:%M:%S")


def _row_to_exp(row):
    """行 → 与 JSONL 时代相同形状的 dict（列表字段反序列化）。

    `repair_policy` 同样反序列化：DB 列是 JSON 文本，接口层必须是 dict ——
    5D 的 `_project_policy` 只接受 dict（类型契约见 validation 模块头）。
    """
    common_causes = json.loads(row["common_causes"])
    checks = json.loads(row["checks"])
    hints = json.loads(row["hints"])
    if not (isinstance(common_causes, list) and isinstance(checks, list) and isinstance(hints, list)):
        raise ValueError("experience list fields must deserialize to JSON arrays")
    return {
        "id": row["id"],
        "source": row["source"],
        "category": row["category"],
        "title": row["title"],
        "common_causes": common_causes,
        "checks": checks,
        "hints": hints,
        "repair_policy": policy_from_column(row["repair_policy"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


class ExperienceRepo:
    def __init__(self, conn):
        self.conn = conn

    # ---- 查询 ----
    # 损坏行容错（M6 Part 10）：列表字段列（common_causes/checks/hints）是 JSON 文本，
    # 被外部直写破坏后 json.loads 会抛 —— 与 repairs.confirmations() 同一契约：
    # **跳过无法解析的行**，绝不让整表崩溃。方向安全：坏行永不参与匹配（= 无策略 =
    # 最保守），CLI/Web 仍能读回其余数据。原文不做破坏性改写。
    @staticmethod
    def _try_row_to_exp(row):
        try:
            return _row_to_exp(row)
        except Exception:
            return None

    def list(self, source=None):
        if source is None:
            cur = self.conn.execute(
                "SELECT * FROM experiences ORDER BY CASE source WHEN 'builtin' THEN 0 ELSE 1 END, id")
        else:
            cur = self.conn.execute(
                "SELECT * FROM experiences WHERE source = ? ORDER BY id", (source,))
        out = []
        for r in cur.fetchall():
            exp = self._try_row_to_exp(r)
            if exp is not None:
                out.append(exp)
        return out

    def get(self, exp_id):
        row = self.conn.execute("SELECT * FROM experiences WHERE id = ?", (exp_id,)).fetchone()
        return self._try_row_to_exp(row) if row else None

    def count(self, source=None):
        # 与 list() 共用 _try_row_to_exp 坏行过滤口径，避免计数与列表不一致
        return len(self.list(source=source))

    def builtin_count(self):
        return self.count("builtin")

    # ---- builtin：只读，仅初始化种子使用 ----
    def insert_builtin(self, entry):
        """种子插入。已存在同 id 时静默跳过（幂等）。"""
        now = entry.get("created_at") or _now()
        with self.conn:
            self.conn.execute(
                "INSERT OR IGNORE INTO experiences "
                "(id, source, category, title, common_causes, checks, hints, repair_policy, created_at, updated_at) "
                "VALUES (?, 'builtin', ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    entry["id"], entry["category"], entry["title"],
                    json.dumps(entry.get("common_causes") or [], ensure_ascii=False),
                    json.dumps(entry.get("checks") or [], ensure_ascii=False),
                    json.dumps(entry.get("hints") or [], ensure_ascii=False),
                    policy_to_column(entry.get("repair_policy")), now, now,
                ),
            )

    # ---- local CRUD ----
    def create_local(self, payload):
        if not isinstance(payload, dict):
            raise StoreError(400, "请求体必须是 JSON object")
        candidate = dict(payload)
        candidate["source"] = "local"
        candidate.setdefault("created_at", _now())
        if not candidate.get("id"):
            candidate["id"] = self._gen_id()

        norm, errors = validate_experience(candidate, f"id={candidate.get('id')}")
        if errors:
            raise StoreError(400, "校验失败", {"errors": errors})
        if self.get(norm["id"]) is not None:
            raise StoreError(409, f"id 已存在: {norm['id']}", {"conflict_ids": [norm["id"]]})

        with self.conn:
            self.conn.execute(
                "INSERT INTO experiences "
                "(id, source, category, title, common_causes, checks, hints, repair_policy, created_at, updated_at) "
                "VALUES (?, 'local', ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    norm["id"], norm["category"], norm["title"],
                    json.dumps(norm["common_causes"], ensure_ascii=False),
                    json.dumps(norm["checks"], ensure_ascii=False),
                    json.dumps(norm["hints"], ensure_ascii=False),
                    policy_to_column(norm.get("repair_policy")),
                    norm["created_at"], _now(),
                ),
            )
        return self.get(norm["id"])

    def update_local(self, exp_id, payload):
        if not isinstance(payload, dict):
            raise StoreError(400, "请求体必须是 JSON object")
        cur = self.get(exp_id)
        if cur is None or cur["source"] != "local":
            raise StoreError(404, f"未找到 local experience: {exp_id}")

        immut = [f for f in IMMUTABLE_EXP_FIELDS if f in payload and payload[f] != cur.get(f)]
        if immut:
            raise StoreError(400, f"以下字段不可修改: {immut}（id / source / created_at 创建后固定）")

        merged = dict(cur)
        merged.pop("updated_at", None)  # 系统管理字段，不参与校验
        for f in EDITABLE_EXP_FIELDS:
            if f in payload:
                merged[f] = payload[f]
        merged["source"] = "local"  # 防御：merge 来源含 builtin 字段名时也不改变 source
        # repair_policy 不在 EDITABLE_EXP_FIELDS 内 ⇒ 创建后不可改。它既不参与本次校验，
        # 也不被重写：直接沿用列内既有形态（dict 由 policy_to_column 重新序列化，
        # 其余遗留值逐字节保留）—— 避免把遗留脏值卷进"无关编辑"的校验里而阻断编辑。
        prev_policy = cur.get("repair_policy")
        merged.pop("repair_policy", None)
        norm, errors = validate_experience(merged, f"id={exp_id}")
        if errors:
            raise StoreError(400, "校验失败", {"errors": errors})

        with self.conn:
            self.conn.execute(
                "UPDATE experiences SET category = ?, title = ?, common_causes = ?, checks = ?, "
                "hints = ?, repair_policy = ?, updated_at = ? WHERE id = ? AND source = 'local'",
                (
                    norm["category"], norm["title"],
                    json.dumps(norm["common_causes"], ensure_ascii=False),
                    json.dumps(norm["checks"], ensure_ascii=False),
                    json.dumps(norm["hints"], ensure_ascii=False),
                    policy_to_column(prev_policy), _now(), exp_id,
                ),
            )
        return self.get(exp_id)

    def delete_local(self, exp_id):
        cur = self.get(exp_id)
        if cur is None or cur["source"] != "local":
            raise StoreError(404, f"未找到 local experience: {exp_id}")
        with self.conn:
            self.conn.execute("DELETE FROM experiences WHERE id = ? AND source = 'local'", (exp_id,))
        return {"deleted": exp_id, "remaining": self.count("local")}

    def _gen_id(self):
        existing = {e["id"] for e in self.list()}
        while True:
            candidate = "local-" + _today().replace("-", "") + "-" + secrets.token_hex(3)
            if candidate not in existing:
                return candidate

    def create_local_batch(self, entries):
        """原子批量插入 local 经验（导入用）：任一冲突 → 整体回滚。

        entries 必须已通过 validate_experience 校验。
        """
        existing = {e["id"] for e in self.list()}
        conflicts = sorted({e["id"] for e in entries} & existing)
        if conflicts:
            raise StoreError(409, "导入失败：id 与现有 local experience 冲突，未写入任何内容",
                             {"conflict_ids": conflicts})
        now = _now()
        try:
            with self.conn:  # 单事务：全插或全不插
                for e in entries:
                    self.conn.execute(
                        "INSERT INTO experiences "
                        "(id, source, category, title, common_causes, checks, hints, "
                        " repair_policy, created_at, updated_at) "
                        "VALUES (?, 'local', ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            e["id"], e["category"], e["title"],
                            json.dumps(e["common_causes"], ensure_ascii=False),
                            json.dumps(e["checks"], ensure_ascii=False),
                            json.dumps(e["hints"], ensure_ascii=False),
                            policy_to_column(e.get("repair_policy")),
                            e.get("created_at") or now, now,
                        ),
                    )
        except Exception as ex:
            raise StoreError(500, f"批量写入失败（已回滚）: {type(ex).__name__}: {ex}")
        return len(entries)


class CategoryMatcher:
    """SQLite 版类别匹配器。与 core.experience.ExperienceMatcher 同 API：
    category_of / match(failure_type, fingerprint=None) / match_one。

    复用冻结的 TYPE_TO_CATEGORY 映射（只读 import，不改 core）；
    **选取次序同样复用 `core.experience.order_entries`** —— 两个 matcher 必须共用同一条规则，
    否则 JSONL 版与 SQLite 版会分叉（测试走前者、生产走后者）。
    fingerprint 参数仅为 Phase 6 接口预留，当前实现忽略。
    """

    def __init__(self, conn, type_to_category):
        self.conn = conn
        self.type_to_category = type_to_category

    def category_of(self, failure_type):
        return self.type_to_category.get(failure_type)

    def _rows(self, category):
        # **选取顺序不在这里决定**：交给 order_entries 统一给出（见上方类注释）。
        cur = self.conn.execute(
            "SELECT * FROM experiences WHERE category = ?", (category,))
        # 坏行容错（M7-P1-3）：与 `ExperienceRepo.list()/get()` 走**同一个护栏**
        # （`_try_row_to_exp`，即 M6 Part 10 立的契约）。列里是解不开的 JSON 时
        # **跳过该行**，绝不因一条坏行让整个 category 的匹配失效 ——
        # 同层的 `repairs.confirmations()`（D10）与 JSONL 侧 `_load_jsonl()`（E13）
        # 本来就是"坏行跳过"，此前只有本方法是例外。
        # ★ 只包"行 → 对象"这一步：**query 自身的错误照旧抛出**（数据层不可用必须
        #   能被上层看见，不得悄悄退化成"无匹配"）。
        # 方向安全：坏行不参与匹配 = 无策略 = 最保守（不注入、不授权）。
        rows = []
        for r in cur.fetchall():
            exp = ExperienceRepo._try_row_to_exp(r)
            if exp is not None:
                rows.append(exp)
        return rows

    def match(self, failure_type, fingerprint=None):
        cat = self.category_of(failure_type)
        if not cat:
            return []
        return order_entries(self._rows(cat))

    def match_one(self, failure_type, fingerprint=None):
        """返回**选取规则下的最优匹配**（`match()` 首条），无匹配返回 None。"""
        m = self.match(failure_type, fingerprint)
        return m[0] if m else None
