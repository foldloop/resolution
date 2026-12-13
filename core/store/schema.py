"""Schema 定义（Step 5A，版本 1）。

六张表：schema_meta / experiences / failures / events / repair_attempts / repair_results。
JSON 列（common_causes/checks/hints/signals/detail）存 TEXT，由仓储层负责序列化。

repair_attempts / repair_results 本步骤只建表，不实现业务（禁止提前做 Auto-Fix）。

M7 Step 3：新增 `expected_structure()` —— **把本文件的 DDL 在内存库里重放一遍**，
得到"全新安装后应有的结构"。它是"期望结构"的**唯一事实来源**：
不手写清单（会与迁移分叉），也不另外维护（会与本文件分叉）。
`ResolutionStore.self_check()` 与 `migrations.repair_structure()` 都基于它。
"""

import re
import sqlite3

SCHEMA_VERSION = 3

#: `schema_meta` 自身由 `migrations.apply()` 建（不是任何版本的 DDL），
#: 这里给出唯一一份定义，让真实建库与"内存重放"走同一条路径。
SCHEMA_META_DDL = (
    "CREATE TABLE IF NOT EXISTS schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
)

#: 从 `CREATE [UNIQUE] INDEX` 语句里取出索引名（只认本文件自己写的 DDL）。
_INDEX_NAME_RE = re.compile(
    r"CREATE\s+(?:UNIQUE\s+)?INDEX\s+(?:IF\s+NOT\s+EXISTS\s+)?([A-Za-z_][A-Za-z0-9_]*)",
    re.IGNORECASE,
)

#: 进程内缓存（期望结构是常量；重放一次约 0.3 ms，但没必要每次开库都重放）。
_EXPECTED = None


def _dedupe_open_attempts(conn):
    """v3 前置清理：历史竞态可能给同一 plan 留下多条 open 单。

    只保留**最新**一条为 open，其余如实落成 expired —— 只收紧、绝不把任何
    请求变活（与 sweep_expired 同方向）。清理后才能建部分唯一索引。
    """
    rows = conn.execute(
        "SELECT id, strategy FROM repair_attempts "
        "WHERE status IN ('pending', 'approved') ORDER BY id").fetchall()
    latest = {}
    for r in rows:
        latest[r["strategy"]] = r["id"]      # 后写的覆盖先写的 → 留下最新 id
    for r in rows:
        if latest.get(r["strategy"]) != r["id"]:
            conn.execute("UPDATE repair_attempts SET status = 'expired' WHERE id = ?",
                         (r["id"],))


def _add_open_attempt_unique_index(conn):
    """v3：同一 plan 至多一条 **PENDING** 确认单。

    hook 的"先查后建"（find_open_confirmation → create_confirmation）是跨进程
    读-改-写，两个并发 Hook 可同时读到"没有 open 单"然后各开一张 PENDING
    （实测 9-7/9-13 重复开单）。唯一索引是 DB 层的硬兜底：后来者 INSERT 撞
    IntegrityError，由仓储层复用先到者的请求（幂等语义与 find_open_confirmation 一致）。

    范围刻意**只限 pending**：approved（已执行）与新建 PENDING 共存是产品语义
    （"一次批准只兑现一次；失败重新触发会开出新的请求"），不得拦截。
    """
    conn.execute("DROP INDEX IF EXISTS uq_open_attempt_per_plan")   # 清理开发期旧版索引
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_pending_attempt_per_plan "
        "ON repair_attempts(strategy) WHERE status = 'pending'"
    )


def _add_events_context(conn):
    """v2：events 增加可空 context 列（Step 5B 的 Context 落点）。

    只做加法（nullable），不动任何既有列与既有数据；重复执行安全
    （SQLite 的 ADD COLUMN 不支持 IF NOT EXISTS，故先查 pragma）。
    """
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(events)").fetchall()}
    if "context" not in cols:
        conn.execute("ALTER TABLE events ADD COLUMN context TEXT")


#: **结构补差**用的迁移集合（M7 Step 3）：幂等、纯结构（补列 / 建索引）。
#: 刻意**不含** `_dedupe_open_attempts` —— 它改数据，必须继续只由版本号门驱动。
STRUCTURAL_MIGRATIONS = (_add_events_context, _add_open_attempt_unique_index)

# 每个版本的 DDL。元素可以是 SQL 字符串，或 callable(conn)（用于条件性迁移）。
DDL_BY_VERSION = {
    1: [
        """
        CREATE TABLE IF NOT EXISTS experiences (
            id            TEXT PRIMARY KEY,
            source        TEXT NOT NULL CHECK (source IN ('builtin', 'local')),
            category      TEXT NOT NULL,
            title         TEXT NOT NULL,
            common_causes TEXT NOT NULL DEFAULT '[]',
            checks        TEXT NOT NULL DEFAULT '[]',
            hints         TEXT NOT NULL DEFAULT '[]',
            repair_policy TEXT,
            created_at    TEXT NOT NULL,
            updated_at    TEXT NOT NULL
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_experiences_cat ON experiences(category, source)",
        """
        CREATE TABLE IF NOT EXISTS failures (
            fingerprint  TEXT PRIMARY KEY,
            failure_type TEXT NOT NULL,
            tool_name    TEXT,
            signals      TEXT NOT NULL DEFAULT '[]',
            evidence     TEXT,
            first_seen   TEXT NOT NULL,
            last_seen    TEXT NOT NULL,
            count        INTEGER NOT NULL DEFAULT 1,
            environment  TEXT
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_failures_type ON failures(failure_type)",
        """
        CREATE TABLE IF NOT EXISTS events (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            captured_at  TEXT NOT NULL,
            session_id   TEXT,
            turn_id      TEXT,
            tool_use_id  TEXT,
            event_name   TEXT,
            tool_name    TEXT,
            mode         TEXT,
            stdin_bytes  INTEGER,
            tool_input   TEXT,
            tool_response TEXT,
            raw          TEXT NOT NULL
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_events_session ON events(session_id, captured_at)",
        """
        CREATE TABLE IF NOT EXISTS repair_attempts (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL,
            session_id TEXT,
            fingerprint TEXT,
            strategy   TEXT,
            status     TEXT NOT NULL DEFAULT 'pending',
            notes      TEXT
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS repair_results (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            attempt_id INTEGER NOT NULL REFERENCES repair_attempts(id),
            outcome    TEXT,
            verified_at TEXT,
            detail     TEXT
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_repair_results_attempt ON repair_results(attempt_id)",
    ],
    2: [
        _add_events_context,
    ],
    3: [
        _dedupe_open_attempts,
        _add_open_attempt_unique_index,
    ],
}

EXPECTED_TABLES = {
    "schema_meta", "experiences", "failures", "events",
    "repair_attempts", "repair_results",
}


# ---------------------------------------------------------------------------
# M7 Step 3 · 期望结构（由 DDL 重放派生）
# ---------------------------------------------------------------------------


def expected_structure(refresh=False):
    """把 `SCHEMA_META_DDL` + `DDL_BY_VERSION[1..SCHEMA_VERSION]` 在内存库里重放一遍。

    返回 `{表名: {"columns": {列名: 定义}, "indexes": [索引名], "index_ddl": {名: DDL}}}`，
    其中列定义 = `{"type", "notnull", "default", "pk"}`。

    ★ 为什么要带 `notnull` / `default`（而不是只记类型）：
      `ALTER TABLE ADD COLUMN` 若只写类型，会把 `NOT NULL` **静默丢掉** ——
      补出来的列"看起来对"，约束却没了。宁可**补不了就如实上报**（见
      `migrations.repair_structure`），也不悄悄把库改弱。

    ★ 为什么用重放而不是手写清单：
      手写清单会与迁移**分叉** —— 迁移加了列而清单没加（或反过来），自检就会持续误报，
      而误报的告警等于没有告警。这里让两者**物理同源**。

    ★ 顺带产出 `index_ddl`：由 SQL 字符串创建的索引缺失时**重建原语句**；
      由 callable（条件性迁移）创建的索引没有语句可重放，交给
      `STRUCTURAL_MIGRATIONS` 重跑（它本身就是幂等的）。

    结果按进程缓存（`refresh=True` 强制重算；测试用它证明"确实来自 DDL"）。
    """
    global _EXPECTED
    if _EXPECTED is not None and not refresh:
        return _EXPECTED
    conn = sqlite3.connect(":memory:")
    try:
        conn.row_factory = sqlite3.Row
        conn.execute(SCHEMA_META_DDL)
        index_ddl = {}
        for version in sorted(DDL_BY_VERSION):
            for item in DDL_BY_VERSION[version]:
                if callable(item):
                    item(conn)            # 条件性迁移（补列 / 建索引）对空表是安全的
                else:
                    conn.execute(item)
                    m = _INDEX_NAME_RE.search(item)
                    if m:
                        index_ddl[m.group(1)] = item
        out = {}
        rows = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        for r in rows:
            name = r["name"]
            if name.startswith("sqlite_"):        # sqlite_sequence / autoindex 内部表
                continue
            cols = {}
            for c in conn.execute("PRAGMA table_info(%s)" % name).fetchall():
                cols[c["name"]] = {
                    "type": (c["type"] or "").upper(),
                    "notnull": bool(c["notnull"]),
                    "default": c["dflt_value"],
                    "pk": bool(c["pk"]),
                }
            idxs = [i["name"] for i in conn.execute("PRAGMA index_list(%s)" % name).fetchall()
                    if not i["name"].startswith("sqlite_")]
            out[name] = {"columns": cols, "indexes": sorted(idxs),
                         "index_ddl": {n: index_ddl[n] for n in idxs if n in index_ddl}}
        _EXPECTED = out
        return out
    finally:
        conn.close()
