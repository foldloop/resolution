"""Resolution Store（Step 5A）：SQLite 是运行时唯一事实来源。

职责：
  - 集中管理连接（WAL / busy_timeout / 参数化 SQL / 短事务）；
  - schema 迁移（可重复执行）；
  - 新用户初始化（建库 + Seed builtin）与旧 JSONL 运行时数据一次性迁入；
  - 向 Hook / Web 提供仓储接口（failures 与 core.memory.FailureMemory 同语义，
    experiences 与 Web 的 CRUD 同语义）。

JSONL 从此只有两个角色：
  1. builtin 经验的 Seed 输入（data/experiences/builtin.jsonl，只读）；
  2. Import / Export 交换格式（Web 层负责序列化）。

JSONL 不再是运行时 canonical storage；Web 不再写 local.jsonl。
"""

import os
import threading
import time

from .database import (INIT_ATTEMPTS, INIT_BACKOFF, connect, is_transient_init_error,
                       warm_up_writes)
from .errors import SchemaVersionError, StoreError
from .migrations import (apply, classify_schema_version, get_meta, repair_structure,
                         STATE_OK, STATE_UNINITIALIZED)
from .repositories.events import EventRepo
from .repositories.experiences import CategoryMatcher, ExperienceRepo
from .repositories.failures import FailureRepo
from .repositories.repairs import RepairRepo
from .schema import SCHEMA_VERSION, expected_structure
from .seed import LegacyInputError, seed_and_migrate

__all__ = [
    "ResolutionStore", "StoreError", "LegacyInputError", "SchemaVersionError",
    "ExperienceRepo", "FailureRepo", "EventRepo", "RepairRepo", "CategoryMatcher",
]

# 类型映射从冻结的 core.experience 只读复用（不复制、不修改）
from core.experience import TYPE_TO_CATEGORY  # noqa: E402


class ResolutionStore:
    """门面：一个数据根一个实例。Hook / Web 各自持有（或经适配层持有）。"""

    def __init__(self, data_root):
        self.data_root = os.path.abspath(data_root)
        self.db_path = os.path.join(self.data_root, "resolution.db")
        self.seed_paths = {
            "builtin": os.path.join(self.data_root, "data", "experiences", "builtin.jsonl"),
            "failures": os.path.join(self.data_root, "data", "failures", "failures.jsonl"),
        }
        # 初始化序列的有界重试：多个 Hook 进程同时首开同一个**新建**库时，
        # 写语句（DDL / Seed 的 set_meta）可能瞬时得到
        # "attempt to write a readonly database"。Hook 是 fail-open 的，
        # 一次失败就是**一次事件静默丢失**（数据正确性），所以这里重试。
        # 每次重试都重开连接；迁移与 Seed 本身幂等（见 seed.py），重跑安全。
        # 重试耗尽 → 如实抛出（fail-closed）；非瞬时错误 → 立即抛出，不掩盖真 bug。
        self.conn = None
        #: M7 Step 3：本次打开**自动补齐**了什么（缺列/缺索引）。缺表与版本异常不在此列 ——
        #: 那两类只报不修（自动建表会掩盖"数据已经丢了"）。
        self.structure_repairs = []
        for attempt in range(INIT_ATTEMPTS):
            try:
                self.conn = connect(self.db_path)
                apply(self.conn)                     # 迁移：可重复执行（版本号不可用 → 拒绝打开）
                # 结构自检 + 只补列/索引（P2-2：不再只看版本号）。健康库上零写入。
                self.structure_repairs = repair_structure(self.conn)
                warm_up_writes(self.conn)             # 写侧预热：见 database.warm_up_writes
                seed_and_migrate(self.conn, self.data_root, self.seed_paths)
                break
            except Exception as e:
                self.close()
                if attempt == INIT_ATTEMPTS - 1 or not is_transient_init_error(e):
                    raise
                time.sleep(INIT_BACKOFF * (attempt + 1))

        self.experiences = ExperienceRepo(self.conn)
        self.failures = FailureRepo(self.conn)
        self.events = EventRepo(self.conn)
        self.repairs = RepairRepo(self.conn)
        self.matcher = CategoryMatcher(self.conn, TYPE_TO_CATEGORY)
        # 进程内串行化：Web 多线程共享同一连接（check_same_thread=False）时，
        # 用锁保证"一条业务操作 = 一组连续语句"，避免事务交叉。
        self.lock = threading.Lock()

    # ---- 元信息 ----
    def schema_version(self):
        return int(get_meta(self.conn, "schema_version", "0"))

    def meta(self, key, default=None):
        return get_meta(self.conn, key, default)

    def integrity_check(self):
        return self.conn.execute("PRAGMA integrity_check").fetchone()[0]

    def self_check(self):
        """结构自检（M7 Step 3）：**只读**，比对"版本号 vs 实际表/列/索引"。

        期望结构由 `schema.expected_structure()`（= 把 DDL 在内存库里重放）给出，
        因此**永不与迁移分叉**。返回：

            {
              "ok": bool,                       # 无缺失 且 版本号正常
              "version": {"state": "ok"|"uninitialized"|"future"|"corrupt",
                          "declared": ..., "expected": SCHEMA_VERSION},
              "missing_tables":  [...],
              "missing_columns": {表: [列, ...]},
              "missing_indexes": [索引名, ...],
              "counts": {"tables": n, "columns": n, "indexes": n},
            }

        ★ 它**只做诊断，不改判定、不改数据**：`decision` / matcher / 确认闸
          都不读这个结果（tests/test_schema_self_check.py 的 S24 钉住这一点）。
        ★ 版本号来自 `apply()` 的同一套分类；`future` / `corrupt` 两种状态下
          `ResolutionStore` 根本打不开（fail-closed），这里仍如实给出状态，
          便于 `status` / Web 在**其它**路径上也能读到。

        成本：O(表数)，与数据量无关（实测 6 张表 ≈ 0.3 ms）⇒ 可以挂在 hook 关键路径上。
        """
        expected = expected_structure()
        tables = {r["name"] for r in self.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            if not r["name"].startswith("sqlite_")}
        missing_tables = sorted(set(expected) - tables)
        missing_columns = {}
        missing_indexes = []
        n_cols = n_idx = 0
        for table, spec in expected.items():
            if table in missing_tables:
                continue          # 表都没了，列/索引一并跳过（只报表，不逐个报缺列）
            cols = {c["name"] for c in
                    self.conn.execute("PRAGMA table_info(%s)" % table).fetchall()}
            idxs = {i["name"] for i in
                    self.conn.execute("PRAGMA index_list(%s)" % table).fetchall()}
            n_cols += len(cols)
            n_idx += len(idxs)
            absent = sorted(set(spec["columns"]) - cols)
            if absent:
                missing_columns[table] = absent
            for iname in spec["indexes"]:
                if iname not in idxs:
                    missing_indexes.append(iname)
        state, declared = classify_schema_version(
            get_meta(self.conn, "schema_version", None), SCHEMA_VERSION)
        ok = (not missing_tables and not missing_columns and not missing_indexes
              and state in (STATE_OK, STATE_UNINITIALIZED))
        return {
            "ok": bool(ok),
            "version": {"state": state, "declared": declared,
                        "expected": SCHEMA_VERSION},
            "missing_tables": missing_tables,
            "missing_columns": missing_columns,
            "missing_indexes": sorted(missing_indexes),
            "counts": {"tables": len(tables), "columns": n_cols, "indexes": n_idx},
        }

    def close(self):
        try:
            self.conn.close()
        except Exception:
            pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
