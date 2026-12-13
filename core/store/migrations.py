"""Schema 迁移（可重复执行）。

schema_meta 表记录 schema_version；apply() 按版本增量执行 DDL。
重复执行无副作用；后续新增表/列时追加 DDL_BY_VERSION[4] 等即可。

M7 Step 3 两处改动（都不扩版本号、不改任何判定语义）：

1. `apply()` 之前先**分类版本号**：
   - `> SCHEMA_VERSION`（来自更新的程序）→ 抛 `SchemaVersionError`，**拒绝打开**；
   - 不是整数 → 同样抛 `SchemaVersionError`（文案点名"版本号坏了"，而不是"库坏了"）；
   - `0` / 负数 / 行缺失 → 视为**未初始化**，按 `current = 0` 走全部版本（全新安装路径）。
   此前这三种情形一律静默：999 被接受且不迁移；`abc` 抛裸 ValueError 并被 CLI 兜成
   "数据层不可用"；缺行/0/-1 会把整库重建（幂等，但掩盖了"这库本来是坏的"）。

2. 新增 `repair_structure()`：**只补列与索引，且只在真的缺了时才写**。
   此前"补列"被关在版本号门里（`DDL_BY_VERSION[2]`），于是
   `schema_version=2` 且 `events.context` 真的不存在时，列**永远补不上**；
   而 `events.captured_at` 是 NOT NULL 无默认 ⇒ 之后每条事件 INSERT 失败被吞 ⇒
   **原始证据静默丢失**（实测：failures +1 而 events +0）。
   注意 `_dedupe_open_attempts` 是**改数据**的迁移，**仍然只由版本号门驱动**，不在这里跑。
"""

from .errors import SchemaVersionError
from .schema import (DDL_BY_VERSION, SCHEMA_META_DDL, SCHEMA_VERSION,
                     STRUCTURAL_MIGRATIONS, expected_structure)

__all__ = ["apply", "repair_structure", "classify_schema_version", "get_meta", "set_meta"]

#: 版本号的三种状态
STATE_OK = "ok"
STATE_UNINITIALIZED = "uninitialized"
STATE_FUTURE = "future"
STATE_CORRUPT = "corrupt"


def classify_schema_version(raw, supported=None):
    """把 `schema_meta.schema_version` 的原始值分类 → `(state, declared_or_None)`。

    | 原始值             | state         | 声明值    |
    |--------------------|---------------|-----------|
    | 缺失 / `None`      | uninitialized | None      |
    | `"3"`（== 支持版本）| ok            | 3         |
    | `"0"` / `"-1"`     | uninitialized | 0 / -1    |
    | `"999"`            | future        | 999       |
    | `"abc"`            | corrupt       | `"abc"`   |
    """
    if supported is None:
        supported = SCHEMA_VERSION
    if raw is None:
        return STATE_UNINITIALIZED, None
    if isinstance(raw, int):
        declared = raw
    else:
        try:
            declared = int(str(raw).strip())
        except (TypeError, ValueError):
            return STATE_CORRUPT, raw
    if declared > supported:
        return STATE_FUTURE, declared
    if declared < 1:
        # 0 / 负数：当作"还没初始化"，按全新安装路径走（apply 里 current 取 0）
        return STATE_UNINITIALIZED, declared
    return STATE_OK, declared


def apply(conn):
    """把数据库迁移到最新版本。可重复执行。

    版本号不可用（来自更新的程序 / 不是整数）→ 抛 `SchemaVersionError`（fail-closed：
    绝不在一个"读不懂"的库上继续写）。未初始化（含 0 / 负数 / 缺行）→ 按 0 处理。
    """
    conn.execute(SCHEMA_META_DDL)
    row = conn.execute(
        "SELECT value FROM schema_meta WHERE key = 'schema_version'"
    ).fetchone()
    raw = row["value"] if row else None
    state, declared = classify_schema_version(raw, SCHEMA_VERSION)
    if state == STATE_FUTURE:
        raise SchemaVersionError(STATE_FUTURE, declared, SCHEMA_VERSION)
    if state == STATE_CORRUPT:
        raise SchemaVersionError(STATE_CORRUPT, declared, SCHEMA_VERSION)
    current = declared if state == STATE_OK else 0

    for version in range(current + 1, SCHEMA_VERSION + 1):
        statements = DDL_BY_VERSION.get(version, [])
        with conn:  # 短事务：每个版本一个事务
            for item in statements:
                if callable(item):      # 条件性迁移（如 ADD COLUMN IF MISSING）
                    item(conn)
                else:
                    conn.execute(item)
            conn.execute(
                "INSERT INTO schema_meta (key, value) VALUES ('schema_version', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (str(version),),
            )
            conn.execute(
                "INSERT INTO schema_meta (key, value) VALUES ('migrated_at', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (_utcnow_iso(),),
            )


def repair_structure(conn):
    """补齐**缺失的列与索引**，返回 `[(kind, detail)]`（只记真正动了的）。

    ★ 分档（M7 Step 3 定案 D2）：
      - 缺**列** → `ALTER TABLE ADD COLUMN`（幂等、纯加法）
      - 缺**索引** → 优先用 `expected_structure()` 记下的**原 DDL** 重建；
        由条件性迁移创建的索引（无语句可重放）→ 重跑 `schema.STRUCTURAL_MIGRATIONS`
      - 缺**表** → **不建**。自动建表会掩盖"数据已经丢了"这个事实。
      - **补不了的列如实跳过**，留给 `self_check()` 报告。典型：`NOT NULL` 且无默认值的列
        （如 `events.captured_at`、`experiences.title`）—— SQLite 在表非空时拒绝添加，
        而**绝不能**退化成"加一个可空列"，那会把约束悄悄改弱。

    健康库上**零写入**（先比对再动手）。`_dedupe_open_attempts` 是改数据的迁移，
    **不在这里跑**（它只由 `apply()` 的版本号门驱动）。
    """
    fixed = []
    expected = expected_structure()
    tables = {r["name"] for r in
              conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
              if not r["name"].startswith("sqlite_")}

    def index_names(table):
        return {i["name"] for i in
                conn.execute("PRAGMA index_list(%s)" % table).fetchall()}

    need_callable_fallback = False
    for table, spec in expected.items():
        if table not in tables:
            continue                       # 缺表 → 不建（D2）
        cols = {c["name"] for c in
                conn.execute("PRAGMA table_info(%s)" % table).fetchall()}
        for name, cdef in spec["columns"].items():
            if name in cols:
                continue
            if cdef.get("notnull") and cdef.get("default") is None:
                continue                   # 加了会丢 NOT NULL → 不补，如实上报
            frag = cdef.get("type") or "TEXT"
            if cdef.get("default") is not None:
                frag += " NOT NULL DEFAULT %s" % cdef["default"]
            try:
                with conn:
                    conn.execute("ALTER TABLE %s ADD COLUMN %s %s" % (table, name, frag))
            except Exception:
                continue
            fixed.append(("column", "%s.%s" % (table, name)))
        present = index_names(table)
        for iname in spec["indexes"]:
            if iname in present:
                continue
            ddl = (spec.get("index_ddl") or {}).get(iname)
            if not ddl:
                need_callable_fallback = True   # 由条件性迁移创建的 → 下面统一重跑
                continue
            try:
                with conn:
                    conn.execute(ddl)
            except Exception:
                continue
            fixed.append(("index", iname))

    if need_callable_fallback:
        # 只在确有缺失时重跑（它们本身幂等）；跑完再比一次，只记真正补上的
        before = {t: index_names(t) for t in expected if t in tables}
        try:
            for migrate in STRUCTURAL_MIGRATIONS:
                migrate(conn)
        except Exception:
            pass
        for table in expected:
            if table not in tables:
                continue
            for iname in expected[table]["indexes"]:
                if iname not in before.get(table, set()) and iname in index_names(table):
                    fixed.append(("index", iname))
    return fixed


def get_meta(conn, key, default=None):
    row = conn.execute("SELECT value FROM schema_meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def set_meta(conn, key, value):
    with conn:
        conn.execute(
            "INSERT INTO schema_meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, str(value)),
        )


def _utcnow_iso():
    import datetime
    return datetime.datetime.now().strftime("%Y-%m-%dT%H:%M:%S")