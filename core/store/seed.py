"""初始化与种子（Step 5A / 迁移脱敏 Step 5B-R1）。

规则（任务书第二节）：
  - resolution.db 不存在 → 建库、建 schema、写 schema_meta、Seed 官方 builtin；
  - 已存在 → 不重复插 builtin、不覆盖 local、不删 failures/events/repairs；
  - builtin 内容来自现有 data/experiences/builtin.jsonl（Seed 输入，不重写内容）；
  - 旧 JSONL 运行时数据（failures/events）在首次建库时一次性迁入 SQLite，
    且**必须经过与运行时一致的 Redaction 边界**（复用 core.redaction，不复制逻辑）。
"""

import json
import os

from .. import redaction as redaction_mod  # 模块级引用：便于统一边界，也便于测试替换
from .errors import StoreError
from .migrations import get_meta, set_meta
from .repositories.experiences import ExperienceRepo
from .repositories.failures import FailureRepo
from .validation import policy_to_column


def _now():
    """秒级时间戳（M7-P2-2）：与本层 `experiences._now()` / `repairs` / `confirmation.now_iso()`
    同一形态（`%Y-%m-%dT%H:%M:%S`），保证不同来源的时间戳可直接字典序比较。

    只在种子条目**自带 `created_at`** 时才被绕过 —— 冻结的 `builtin.jsonl` 正是这种情况
    （8 条都写了自己的日期值，原样沿用，不被覆盖）。
    """
    import datetime
    return datetime.datetime.now().strftime("%Y-%m-%dT%H:%M:%S")


# ---------------------------------------------------------------------------
# 迁移前校验（V0.1.1：修 Freeze Audit · P1-2）
# ---------------------------------------------------------------------------
#
# 背景：legacy 迁移是"逐行读 → 脱敏 → INSERT"。既有实现只兜住了"无法解析成 JSON"的行
# （跳过），但**能解析、却缺少 NOT NULL 列所需值**的行会一路走到 INSERT 并抛
# `IntegrityError`。它不是瞬时错误 ⇒ 从 `seed_and_migrate` 逃出 `ResolutionStore.__init__`
# ⇒ `cli.py init` rc=2。后果有三，都不是"报个错"那么轻：
#
#   1) **部分迁移**：`experiences`(builtin) 与 `failures` 已入库、`events` 为 0，
#      且 `legacy_events_migrated` 没写 ⇒ 下次 `init` 必然再炸（**不可自愈**）；
#   2) **报错不可定位**：只说 `NOT NULL constraint failed: events.captured_at`，
#      不说哪个文件、哪一行；
#   3) 同类崩溃还有一条更隐蔽的：行是合法 JSON 但不是对象（如 `[1,2]`）时
#      `wrapper.get(...)` 抛 `AttributeError`。
#
# 修法：把这些行在**任何数据写入之前**挑出来，报成 `LegacyInputError`
# （含 文件 + 行号 + 原因）。库结构（`apply()` 建的空表）可能已经就位，
# 但**没有任何数据记录被写入**，用户改完数据重跑即可。
#
# ★ 口径刻意**不扩大化**：只拦"真的会让迁移中断"的行。
#   - 无法解析成 JSON 的行 / `stdin_raw` 不是字符串的行 / raw 解析后为空的行 /
#     没有 fingerprint 的 failure 记录 —— 一律照旧**跳过**（不是错误）；
#   - `captured_at` 为空字符串**不算问题**（NOT NULL 允许空串）。
#   这样既堵住了崩溃，也不改变既有的迁移口径与跳过计数语义。

#: 报错时最多列出多少条问题（避免一份坏文件刷屏；总数始终给出）。
MAX_REPORTED_LEGACY_PROBLEMS = 5


class LegacyInputError(StoreError):
    """旧运行时数据（legacy JSONL）**迁移前**校验未通过。

    在任何数据写入之前抛出 ⇒ 库里不会留下"迁了一半"的中间态（`problems` 为空时不会构造）。
    `problems` 是机器可读的 `[(相对路径, 行号, 原因)]`，人类可读的定位信息在 `str(e)`。
    """

    def __init__(self, problems):
        self.problems = [(str(p), int(n), str(w)) for (p, n, w) in problems]
        super().__init__(400, self._build_message(), {"problems": self.problems})

    def _build_message(self):
        shown = self.problems[:MAX_REPORTED_LEGACY_PROBLEMS]
        lines = ["旧运行时数据（legacy JSONL）迁移前校验未通过 —— 本次未迁入任何数据记录。",
                 "下列记录会让迁移中途失败，请修正或删除它们后重跑 `resolution init`："]
        for path, lineno, why in shown:
            lines.append("  - %s 第 %d 行：%s" % (path, lineno, why))
        rest = len(self.problems) - len(shown)
        if rest > 0:
            # 刻意不用 "  - " 前缀：让"问题条目行"在文本里可被机械计数
            lines.append("  ...（共 %d 处问题，此处只列出前 %d 处）"
                         % (len(self.problems), len(shown)))
        return "\n".join(lines)


def legacy_events_path(data_root):
    """legacy 事件文件的位置（与迁移实现共用同一处定义，不重复拼接）。"""
    return os.path.join(data_root, "data", "events", "fp-events.jsonl")


def failures_will_migrate(conn, frepo):
    """本次打开时 `failures.jsonl` 是否**真的会被读入**（真会读 → 才需要校验）。"""
    return get_meta(conn, "legacy_failures_migrated") is None and frepo.count() == 0


def events_will_migrate(conn):
    """本次打开时 `fp-events.jsonl` 是否**真的会被读入**（真会读 → 才需要校验）。"""
    return (get_meta(conn, "legacy_events_migrated") is None
            and conn.execute("SELECT COUNT(*) AS n FROM events").fetchone()["n"] == 0)


def _rel_path(data_root, path):
    """报错里用相对路径（可读、可复制）；换成正斜杠，避免反斜杠在日志里难认。"""
    try:
        rel = os.path.relpath(path, data_root)
    except Exception:
        rel = path
    return str(rel).replace("\\", "/")


def _iter_json_lines(path):
    """逐行产出 `(行号, 解析结果 | None, 是否解析失败)`。空行不产出。"""
    with open(path, encoding="utf-8") as fh:
        for lineno, raw in enumerate(fh, 1):
            text = raw.strip()
            if not text:
                continue
            try:
                yield lineno, json.loads(text), False
            except Exception:
                yield lineno, None, True


def _failures_record_problem(rec):
    """该 failure 记录**真的会让迁移中断**吗？不是 → 返回 None（照旧跳过）。"""
    if not isinstance(rec, dict):
        return None                      # 非对象 → 迁移会跳过
    if not rec.get("fingerprint"):
        return None                      # 无指纹 → 迁移会跳过
    for col in ("failure_type", "first_seen", "last_seen"):
        if rec.get(col) is None:
            return "缺少 %s（failures.%s 是 NOT NULL 列，INSERT 会失败）" % (col, col)
    if "count" in rec and rec["count"] is None:
        return "count 为 null（failures.count 是 NOT NULL 列，INSERT 会失败）"
    return None


def _events_record_problem(wrapper):
    """该 legacy 事件行**真的会让迁移中断**吗？不是 → 返回 None（照旧跳过）。"""
    if not isinstance(wrapper, dict):
        return "该行不是 JSON 对象（是 %s），迁移无法读取 _meta" % type(wrapper).__name__
    meta = wrapper.get("_meta")
    if meta is not None and not isinstance(meta, dict):
        return "_meta 不是 JSON 对象（是 %s），迁移无法读取 captured_at" % type(meta).__name__
    if (meta or {}).get("captured_at") is None:
        return ("缺少 _meta.captured_at（events.captured_at 是 NOT NULL 列，"
                "INSERT 会失败；空字符串可以，null / 缺键不可以）")
    return None


def preflight_legacy(data_root, paths, *, need_failures, need_events):
    """迁移前校验：只检查**本次真会被读入**的文件；有问题 → `LegacyInputError`。

    `need_failures` / `need_events` 由 `failures_will_migrate()` /
    `events_will_migrate()` 给出，与迁移块用的是同一组判据（不会各判各的）。

    **必须在任何数据写入之前调用**（见 `seed_and_migrate` 第 0 步），
    这样失败时库不会停在"迁了一半"的状态。
    """
    problems = []
    if need_failures:
        path = paths.get("failures")
        if path and os.path.exists(path):
            rel = _rel_path(data_root, path)
            for lineno, rec, parse_failed in _iter_json_lines(path):
                if parse_failed:
                    continue                     # 照旧跳过，不是错误
                why = _failures_record_problem(rec)
                if why:
                    problems.append((rel, lineno, why))
    if need_events:
        path = legacy_events_path(data_root)
        if os.path.exists(path):
            rel = _rel_path(data_root, path)
            for lineno, wrapper, parse_failed in _iter_json_lines(path):
                if parse_failed:
                    continue                     # 照旧跳过，不是错误
                why = _events_record_problem(wrapper)
                if why:
                    problems.append((rel, lineno, why))
    if problems:
        raise LegacyInputError(problems)


def seed_and_migrate(conn, data_root, paths):
    """种子 + 旧数据迁移。可重复执行（幂等）。"""
    repo = ExperienceRepo(conn)
    frepo = FailureRepo(conn)

    # ---- 0. 迁移前校验（**必须早于任何写入**；V0.1.1 修 Freeze Audit · P1-2）----
    # 只校验"本次真会被读入"的 legacy 文件（判据与下面两个迁移块完全一致）。
    # 不合格 → LegacyInputError（含 文件 + 行号 + 原因），此时**尚未写入任何数据记录**，
    # 因此不会留下"迁了一半"的不可自愈状态。
    need_failures = failures_will_migrate(conn, frepo)
    need_events = events_will_migrate(conn)
    preflight_legacy(data_root, paths, need_failures=need_failures, need_events=need_events)

    # ---- 1. Seed builtin（仅在没有任何 builtin 行时执行；幂等）----
    if repo.builtin_count() == 0:
        seed_path = paths["builtin"]
        entries = []
        if os.path.exists(seed_path):
            with open(seed_path, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue  # Seed 文件坏行跳过（Seed 是我们自己的文件，正常无坏行）
                    if isinstance(obj, dict) and obj.get("id") and obj.get("category"):
                        entries.append(obj)
        if entries:
            with conn:  # BEGIN IMMEDIATE 语义的短事务，防并发双种子
                # 事务内复查，双进程同时初始化时后到者放弃。
                # 注意：这里内联 INSERT（不用 repo.insert_builtin，它自带事务会提前提交，
                # 破坏"复查+插入"的原子性）
                n = conn.execute(
                    "SELECT COUNT(*) AS n FROM experiences WHERE source = 'builtin'"
                ).fetchone()["n"]
                if n == 0:
                    for e in entries:
                        now = e.get("created_at") or _now()
                        conn.execute(
                            "INSERT OR IGNORE INTO experiences "
                            "(id, source, category, title, common_causes, checks, hints, "
                            " repair_policy, created_at, updated_at) "
                            "VALUES (?, 'builtin', ?, ?, ?, ?, ?, ?, ?, ?)",
                            (
                                e["id"], e["category"], e["title"],
                                json.dumps(e.get("common_causes") or [], ensure_ascii=False),
                                json.dumps(e.get("checks") or [], ensure_ascii=False),
                                json.dumps(e.get("hints") or [], ensure_ascii=False),
                                policy_to_column(e.get("repair_policy")), now, now,
                            ),
                        )
            set_meta(conn, "seeded_builtin", "1")
            set_meta(conn, "seed_source", os.path.basename(seed_path))
            set_meta(conn, "seeded_builtin_count", str(len(entries)))
        else:
            set_meta(conn, "seeded_builtin", "0")
            set_meta(conn, "seed_source", "")
    else:
        # 已有库：绝不重复插入 builtin
        if get_meta(conn, "seeded_builtin") is None:
            set_meta(conn, "seeded_builtin", "1")

    # ---- 2. 旧 JSONL 运行时数据一次性迁入（仅首次、仅在目标表为空时）----
    # 迁移数据与运行时走同一条 Redaction 边界；Redaction 失败 → 跳过该条，
    # 绝不把未经脱敏的 raw 内容作为 fallback 写库。触发条件/幂等/计数语义不变。
    skipped_failures = 0
    if need_failures:
        legacy = paths["failures"]
        if os.path.exists(legacy):
            migrated = 0
            with open(legacy, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except Exception:
                        continue
                    if isinstance(rec, dict) and rec.get("fingerprint"):
                        if _failures_record_problem(rec):
                            # 防御：preflight 之后文件仍可能被别的进程改写。
                            # 同一判据再判一次 ⇒ 单行数据绝不可能把迁移打死（宁可少迁）。
                            skipped_failures += 1
                            continue
                        try:
                            safe_rec = redaction_mod.redact_event(rec)
                        except Exception:
                            skipped_failures += 1
                            continue  # 无安全 fallback：宁可不迁，也不写 raw
                        frepo.upsert(safe_rec)
                        migrated += 1
            set_meta(conn, "legacy_failures_migrated", str(migrated))
            set_meta(conn, "legacy_failures_redaction_skipped", str(skipped_failures))
        else:
            set_meta(conn, "legacy_failures_migrated", "0")
    elif get_meta(conn, "legacy_failures_migrated") is None:
        # 本次不迁移（failures 表里已有数据）：与旧实现一致，如实记 0
        set_meta(conn, "legacy_failures_migrated", "0")

    skipped_events = 0
    if need_events:
        legacy = legacy_events_path(data_root)
        if os.path.exists(legacy):
            from .repositories.events import EventRepo
            erepo = EventRepo(conn)
            migrated = 0
            with open(legacy, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        wrapper = json.loads(line)
                    except Exception:
                        continue
                    if _events_record_problem(wrapper):
                        # 防御：同 `_failures_record_problem` —— 见上面的说明
                        skipped_events += 1
                        continue
                    meta = wrapper.get("_meta") or {}
                    raw = wrapper.get("stdin_raw")
                    if not isinstance(raw, str):
                        continue
                    try:
                        parsed = json.loads(raw)
                    except Exception:
                        parsed = {}
                    if not isinstance(parsed, dict) or not parsed:
                        # 无法解析 → 无法保证脱敏覆盖，跳过（绝不写 raw）
                        skipped_events += 1
                        continue
                    try:
                        safe_ev = redaction_mod.redact_event(parsed)
                        safe_raw = json.dumps(safe_ev, ensure_ascii=False, default=str)
                    except Exception:
                        skipped_events += 1
                        continue
                    erepo.append(safe_raw, safe_ev,
                                 captured_at=meta.get("captured_at"), mode=meta.get("mode"))
                    migrated += 1
            set_meta(conn, "legacy_events_migrated", str(migrated))
            set_meta(conn, "legacy_events_redaction_skipped", str(skipped_events))
        else:
            set_meta(conn, "legacy_events_migrated", "0")
    elif get_meta(conn, "legacy_events_migrated") is None:
        # 本次不迁移（events 表里已有数据）：与旧实现一致，如实记 0
        set_meta(conn, "legacy_events_migrated", "0")
