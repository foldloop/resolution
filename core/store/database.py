"""SQLite 连接管理（Step 5A）。

集中管理连接参数：WAL、busy_timeout、短事务、参数化 SQL。
调用方不直接拼 SQL 字符串——所有查询都在 repositories/ 里参数化。
"""

import os
import sqlite3
import time

BUSY_TIMEOUT_MS = 5000

#: 连接初始化 PRAGMA 的有界重试：多个 Hook 进程同时首开同一库时，PRAGMA 阶段
#: 可能撞上瞬时 OperationalError（实测 "attempt to write a readonly database"，
#: WAL -shm 并发初始化窗口）。失败 → Hook fail-open → **事件记录丢失**（数据正确性）。
#: 重试是瞬时的、有界的；若持续失败（如只读文件系统）仍如实抛出。
_PRAGMA_RETRIES = 6
_PRAGMA_BACKOFF = 0.05

#: init 序列（connect + 迁移 + Seed）的**有界**重试。与 PRAGMA 重试同一根因、不同层次：
#: 多个进程同时首开同一个**新建**库时，失败可能落在 Seed/迁移的**普通写语句**上
#: （实测 seed.py 的 `set_meta(...)`），而不是 PRAGMA —— 上面的 PRAGMA 重试覆盖不到。
#: 每次重试都**关闭并重开连接**，避免失败那次连接的残留状态被复用。
#: 重试耗尽仍如实抛出（fail-closed）；非瞬时错误不重试。
INIT_ATTEMPTS = 5
INIT_BACKOFF = 0.08

#: 归为"瞬时"的错误标记（小写子串匹配）。只收**并发初始化窗口**已知会出现的这几种，
#: 不扩大解释范围 —— 其他 OperationalError 一律立即抛出，避免掩盖真 bug。
_TRANSIENT_INIT_MARKERS = (
    "attempt to write a readonly database",
    "database is locked",
    "database table is locked",
)


def is_transient_init_error(exc):
    """该异常是否属于"并发首开同一库"已知的瞬时错误（决定要不要重试）。"""
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    msg = str(exc).lower()
    return any(marker in msg for marker in _TRANSIENT_INIT_MARKERS)


#: connect() / schema 就绪后的"写侧预热"重试。
#: 实测（本轮发布审计，12 线程同构并发）表明这个瞬时错误**不只出现在 PRAGMA 阶段**，
#: 也会出现在 `events.append` 的 INSERT 上 —— 即窗口期内**任意一条写语句**都可能撞上。
#: 所以在 schema 建好后、进入业务写之前，先做一次**语义中性**的写（`value = value`）
#: 把窗口走完并在这里重试；此后业务写语句不再需要各自处理这个窗口。
_WARMUP_RETRIES = 8
_WARMUP_BACKOFF = 0.05


def warm_up_writes(conn):
    """用一次语义中性的写事务，把"并发首开窗口"在本函数内走完。

    仅在 schema 已就绪（`schema_meta` 存在）后调用。
    瞬时错误 → 有界重试；非瞬时错误 / 重试耗尽 → 如实抛出（不吞、不掩盖真 bug）。
    """
    last = None
    for i in range(_WARMUP_RETRIES):
        try:
            with conn:  # 短事务：一条 no-op UPDATE（value = value）后立即提交
                conn.execute(
                    "UPDATE schema_meta SET value = value WHERE key = 'schema_version'")
            return
        except sqlite3.OperationalError as e:
            last = e
            if not is_transient_init_error(e) or i == _WARMUP_RETRIES - 1:
                raise
            time.sleep(_WARMUP_BACKOFF * (i + 1))
    raise last


def _exec_pragma(conn, pragma):
    last = None
    for i in range(_PRAGMA_RETRIES):
        try:
            return conn.execute(pragma).fetchone()
        except sqlite3.OperationalError as e:
            last = e
            time.sleep(_PRAGMA_BACKOFF * (i + 1))
    raise last


def connect(db_path):
    """打开（必要时创建）Resolution 数据库连接。

    - WAL：允许 Hook（短进程）与 Web（常驻）并发读写；
    - busy_timeout：写冲突时等待而非立刻报错（**先于** journal_mode 设置，
      让 WAL 初始化本身也有等待窗口，而不是 0 超时硬撞）；
    - check_same_thread=False：Web 是多线程 HTTP 服务，连接由创建线程之外的
      线程使用；并发安全由 ResolutionStore.lock（进程内串行化）+ SQLite 自身
      串行模式共同保证；
    - 默认 isolation（Python sqlite3 隐式事务），短事务用 `with conn:` 提交。
    """
    d = os.path.dirname(os.path.abspath(db_path))
    os.makedirs(d, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=BUSY_TIMEOUT_MS / 1000.0,
                           check_same_thread=False)
    conn.row_factory = sqlite3.Row
    _exec_pragma(conn, f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
    _exec_pragma(conn, "PRAGMA journal_mode=WAL")
    _exec_pragma(conn, "PRAGMA foreign_keys=ON")
    _exec_pragma(conn, "PRAGMA synchronous=NORMAL")
    return conn
