"""events 仓储：原始证据层（hook 捕获的完整事件）。

canonical 存储从 fp-events.jsonl 迁移到 SQLite；JSONL 仅作为历史归档。
"""

import json

from ... import bounds


class EventRepo:
    def __init__(self, conn):
        self.conn = conn

    def append(self, raw, parsed=None, captured_at=None, mode=None, context=None,
               stdin_bytes=None, agent=None):
        """保存一条原始事件。raw 是脱敏后的事件（不解析、不改写语义）。

        context：Step 5B 的最小 runtime metadata（可为 None）。

        `agent`（M9 收尾）：**产生这条事件的宿主名**（codex / claude_code / workbuddy …）。
        共享数据根下用它做查询/展示/分类标签。落点是 `context` JSON 里的 `agent` 键
        —— **不扩 schema、不加列、不动 SCHEMA_VERSION**。
        为 None（历史数据 / 非适配器来源）时不写该键，读出来即 `None`。
        标签**只做分类**，绝不参与 pipeline / decision / trust / repair / injection。

        M7 Step 2 · 落库上限：三个文本列各自夹紧到 `bounds.MAX_FIELD_BYTES`，
        因此单条事件的落库总量恒 ≤ `MAX_STORED_BYTES`（实测原实现是输入的 2.00 倍 ——
        同一段填充被存进 `raw` 与 `tool_input`/`tool_response` 各一份）。

        `stdin_bytes`：**原始**输入字节数（可显式给出，用于"被截断过仍如实计数"）。
        为 None 时退回到 `len(raw)`，与旧行为逐字节一致。
        截断只影响这三个**纯展示/审计**列；`raw` 没有 JSON 解析型消费者
        （`repairs_view.json_obj` 对非法 JSON 返回 `{}`，本身即容错）。

        `tool_response` 的**兜底**：列类型是 `TEXT`，但宿主给的可能是对象
        （Claude 的 Bash 给 `{stdout, stderr, interrupted, isImage}`）。旧实现只对
        `str` 做夹紧、**其余类型原样透传** ⇒ `dict` / `list` 撞 SQLite 绑定错误，
        令**整条证据行静默丢失**（`wiring` 是 fail-open）。现与 `tool_input` 同口径：
        `None → None`、`str → 逐字透传（仅夹紧）`、**其它 → `json.dumps(..., default=str)` 再夹紧**。
        """
        p = parsed if isinstance(parsed, dict) else {}
        ti = p.get("tool_input")
        tr = p.get("tool_response")
        limit = bounds.MAX_FIELD_BYTES
        raw_stored = bounds.head_tail(raw if isinstance(raw, str) else "", limit)[0]
        ti_stored = (bounds.head_tail(json.dumps(ti, ensure_ascii=False, default=str), limit)[0]
                     if ti is not None else None)
        if tr is None:
            tr_stored = None
        elif isinstance(tr, str):
            tr_stored = bounds.head_tail(tr, limit)[0]      # 字符串逐字透传，只夹紧
        else:
            tr_stored = bounds.head_tail(
                json.dumps(tr, ensure_ascii=False, default=str), limit)[0]
        try:
            declared = int(stdin_bytes) if stdin_bytes is not None else None
        except (TypeError, ValueError):
            declared = None
        if declared is None:
            declared = len((raw or "").encode("utf-8", errors="replace"))
        # 标签并入 context（不扩 schema）：既有键一个不动，只多一个 agent 键。
        ctx = dict(context) if context else {}
        if agent:
            ctx["agent"] = str(agent)
        with self.conn:
            cur = self.conn.execute(
                "INSERT INTO events "
                "(captured_at, session_id, turn_id, tool_use_id, event_name, tool_name, mode, "
                " stdin_bytes, tool_input, tool_response, raw, context) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    captured_at, p.get("session_id"), p.get("turn_id"), p.get("tool_use_id"),
                    p.get("hook_event_name"), p.get("tool_name"), mode,
                    declared,
                    ti_stored, tr_stored, raw_stored,
                    json.dumps(ctx, ensure_ascii=False, default=str) if ctx else None,
                ),
            )
            return cur.lastrowid

    def recent(self, limit=50):
        cur = self.conn.execute(
            "SELECT id, captured_at, session_id, turn_id, tool_use_id, event_name, tool_name, mode, "
            "stdin_bytes, raw, context FROM events ORDER BY id DESC LIMIT ?",
            (int(limit),),
        )
        return [dict(r) for r in cur.fetchall()]

    def context_of(self, event_id):
        row = self.conn.execute("SELECT context FROM events WHERE id = ?", (event_id,)).fetchone()
        if row is None or not row["context"]:
            return None
        return json.loads(row["context"])

    def count(self):
        return self.conn.execute("SELECT COUNT(*) AS n FROM events").fetchone()["n"]
