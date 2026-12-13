#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""EventRepo.append 对**非字符串** `tool_response` 的兜底 —— （**失败测试**）。

问题来源（记录在案，非本轮新发现）
────────────────────────────────────────────────────────────────────────
`V2.4-A`（Claude Code 适配器）时实测到：

    `EventRepo.append` 把**非字符串**的 `tool_response` 直接绑进 INSERT
    ⇒ `sqlite3.ProgrammingError: type 'dict' is not supported`
    ⇒ **证据行落不了库**（失败计数 / 决策 / 注入都正常，只有 raw 事件丢了）。

当时按"**不改 core**"的约束，在适配器里把 `raw["tool_response"]` 一并文本化绕过，
并在 `2026-10-03` 记为待办：

    「`EventRepo.append` 对非字符串 `tool_response` 的兜底 stringify」

Codex 侧永远给字符串，所以这条路径只在"对象型结果"的宿主（Claude Bash 给
`{stdout, stderr, interrupted, isImage}`）或未来的新适配器上暴露 —— 一旦触发，
**整条证据行静默丢失**（`wiring` 是 fail-open）。

缺陷形态（`core/store/repositories/events.py`）：
    `tr_stored = head_tail(tr, limit) if isinstance(tr, str) else tr`
    —— `str` 会夹紧，**其它类型原样透传** ⇒ dict / list 直接撞 SQLite 绑定错误。
    对照同一函数里的 `tool_input`：`None → None`，否则 `json.dumps(..., default=str)`
    ⇒ 本测试要求 `tool_response` 与它**同口径**。

────────────────────────────────────────────────────────────────────────
契约（红阶段必须全红；共 6 条）
────────────────────────────────────────────────────────────────────────
C1 `tool_response` 是 **dict**（Bash 形状）⇒ `append` **不抛错**，返回新行 id。
C2 落库后 `tool_response` 列是**文本**，`json.loads` 能还原成等价 dict（内容不丢）。
C3 该事件行**确实入库**（`events` 计数 +1），且 `raw` 列仍是完整可解析的 JSON。
C4 `tool_response` 是 **list** ⇒ 同样不抛错且可还原。
C5 **超长** dict ⇒ 文本被夹紧到 ≤ `bounds.MAX_FIELD_BYTES`（与字符串同待遇）。
C6 **不可 JSON 序列化**的对象 ⇒ 不抛错（`default=str` 兜底），仍能落库。

────────────────────────────────────────────────────────────────────────
护栏（现在必须绿，实现后不得被破坏；共 6 条）
────────────────────────────────────────────────────────────────────────
H1 `tool_response` 是**字符串**时**逐字透传**（不被 JSON 加引号 / 转义）。
H2 `tool_response` 为 `None` ⇒ 列是 **NULL**（不得变成 `"null"` 文本）。
H3 `tool_response` 键**缺失** ⇒ 列是 **NULL**。
H4 **超长字符串**仍被夹紧到 ≤ `MAX_FIELD_BYTES`（既有 M7 落库上限不得退化）。
H5 `events` 表**列集合不变**、`SCHEMA_VERSION` 仍是 3（不扩 schema）。
H6 `tool_input` 的既有行为不变：非 None ⇒ **JSON 文本**（不被本改动波及）。
"""

import json
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
CODE_ROOT = os.path.abspath(os.path.join(HERE, ".."))
sys.path.insert(0, CODE_ROOT)

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

from core import bounds                                          # noqa: E402
from core.store import ResolutionStore                            # noqa: E402
from core.store import schema as _schema                          # noqa: E402

results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f"  | {detail}" if detail and not ok else ""))


#: 既有基线：events 列集合（不得新增）
BASE_EVENT_COLUMNS = ["id", "captured_at", "session_id", "turn_id", "tool_use_id", "event_name",
                      "tool_name", "mode", "stdin_bytes", "tool_input", "tool_response", "raw",
                      "context"]

LIMIT = bounds.MAX_FIELD_BYTES          # 32 KB


def make_root():
    """临时数据根（**绝不触碰真实数据根**）。"""
    tmp = tempfile.mkdtemp(prefix="rslv-trfb-")
    dst = os.path.join(tmp, "data", "experiences")
    os.makedirs(dst, exist_ok=True)
    os.makedirs(os.path.join(tmp, "data", "failures"), exist_ok=True)
    shutil.copy(os.path.join(CODE_ROOT, "data", "experiences", "builtin.jsonl"),
                os.path.join(dst, "builtin.jsonl"))
    open(os.path.join(dst, "local.jsonl"), "w", encoding="utf-8").close()
    return tmp


class _Unserializable:
    """既有 `__str__`、又不是 JSON 原生类型 ⇒ 只有 `default=str` 能救。"""

    def __str__(self):
        return "OBJ_MARKER"


ROOT = make_root()
RS = ResolutionStore(ROOT)


def _count():
    return RS.conn.execute("SELECT COUNT(*) AS n FROM events").fetchone()["n"]


def _row(eid):
    return RS.conn.execute(
        "SELECT tool_response, tool_input, raw FROM events WHERE id = ?", (eid,)).fetchone()


def _try_append(parsed):
    """append 一条携带给定 parsed 的事件；返回 (eid, 异常)。"""
    before = _count()
    try:
        eid = RS.events.append("{}", parsed,
                               captured_at="2026-10-05T10:00:00", mode="inject")
        return eid, None, before
    except Exception as e:                                       # noqa: BLE001
        return None, e, before


# ═══════════════════════════════════════════════════════════════════════════
print("\n" + "=" * 78)
print("C1–C6 非字符串 tool_response 必须能落库（红阶段：全部失败）")
print("=" * 78)

# ── C1/C2/C3：dict（Claude Bash 形状）────────────────────────────────────────
BASH_OBJ = {"stdout": "some out", "stderr": "ModuleNotFoundError: nope",
            "interrupted": False, "isImage": False}
eid, err, before = _try_append({"tool_name": "Bash", "tool_response": BASH_OBJ})
check("C1 dict 型 tool_response ⇒ append 不抛错并返回行 id",
      err is None and isinstance(eid, int) and eid > 0,
      "err=%r eid=%r" % (err, eid))

if eid is not None:
    r = _row(eid)
    stored = r["tool_response"]
    check("C2 落库为**文本**且 json.loads 能还原成等价 dict",
          isinstance(stored, str) and json.loads(stored) == BASH_OBJ,
          "stored=%r" % (stored,))
    check("C3 该行确实入库（计数 +1）且 raw 仍是可解析 JSON",
          _count() == before + 1 and isinstance(r["raw"], str) and json.loads(r["raw"]) == {},
          "count=%d before=%d raw=%r" % (_count(), before, r["raw"]))
else:
    check("C2 落库为**文本**且 json.loads 能还原成等价 dict", False, "append 失败")
    check("C3 该行确实入库（计数 +1）且 raw 仍是可解析 JSON", False, "append 失败")

# ── C4：list ─────────────────────────────────────────────────────────────────
LIST_OBJ = [{"line": "a"}, {"line": "b"}]
eid4, err4, _ = _try_append({"tool_name": "Bash", "tool_response": LIST_OBJ})
check("C4 list 型 tool_response ⇒ 不抛错且可还原",
      err4 is None and eid4 is not None
      and json.loads(_row(eid4)["tool_response"]) == LIST_OBJ,
      "err=%r" % (err4,))

# ── C5：超长 dict 被夹紧 ─────────────────────────────────────────────────────
BIG_OBJ = {"big": "x" * (LIMIT * 4)}
eid5, err5, _ = _try_append({"tool_name": "Bash", "tool_response": BIG_OBJ})
if eid5 is not None:
    big_stored = _row(eid5)["tool_response"]
    check("C5 超长 dict 被夹紧到 ≤ MAX_FIELD_BYTES（与字符串同待遇）",
          isinstance(big_stored, str)
          and len(big_stored.encode("utf-8")) <= LIMIT,
          "len=%d limit=%d" % (len(big_stored.encode("utf-8")), LIMIT))
else:
    check("C5 超长 dict 被夹紧到 ≤ MAX_FIELD_BYTES（与字符串同待遇）", False, "err=%r" % (err5,))

# ── C6：不可 JSON 序列化的对象 ───────────────────────────────────────────────
eid6, err6, _ = _try_append({"tool_name": "Bash", "tool_response": _Unserializable()})
check("C6 不可 JSON 序列化的对象 ⇒ 不抛错（default=str 兜底）且落库",
      err6 is None and eid6 is not None and "OBJ_MARKER" in (_row(eid6)["tool_response"] or ""),
      "err=%r eid=%r" % (err6, eid6))

# ═══════════════════════════════════════════════════════════════════════════
print("\n" + "=" * 78)
print("H1–H6 护栏（现在必须绿；实现后不得被破坏）")
print("=" * 78)

# ── H1：字符串逐字透传 ───────────────────────────────────────────────────────
PLAIN = "ModuleNotFoundError: No module named 'requests'"
eidH1, errH1, _ = _try_append({"tool_name": "Bash", "tool_response": PLAIN})
check("H1 字符串 tool_response **逐字透传**（不加引号 / 不转义）",
      errH1 is None and _row(eidH1)["tool_response"] == PLAIN,
      "stored=%r" % (_row(eidH1)["tool_response"] if eidH1 else None,))

# ── H2：None → NULL ─────────────────────────────────────────────────────────
eidH2, errH2, _ = _try_append({"tool_name": "Bash", "tool_response": None})
check("H2 tool_response=None ⇒ 列是 NULL（不得变成 \"null\" 文本）",
      errH2 is None and _row(eidH2)["tool_response"] is None,
      "stored=%r" % (_row(eidH2)["tool_response"] if eidH2 else None,))

# ── H3：缺键 → NULL ─────────────────────────────────────────────────────────
eidH3, errH3, _ = _try_append({"tool_name": "Bash"})
check("H3 tool_response 键缺失 ⇒ 列是 NULL",
      errH3 is None and _row(eidH3)["tool_response"] is None,
      "stored=%r" % (_row(eidH3)["tool_response"] if eidH3 else None,))

# ── H4：超长字符串仍被夹紧（M7 上限不得退化）────────────────────────────────
HUGE_STR = "y" * (LIMIT * 4)
eidH4, errH4, _ = _try_append({"tool_name": "Bash", "tool_response": HUGE_STR})
_h4 = _row(eidH4)["tool_response"] if eidH4 else None
check("H4 超长字符串仍被夹紧到 ≤ MAX_FIELD_BYTES（M7 落库上限不退化）",
      errH4 is None and isinstance(_h4, str) and len(_h4.encode("utf-8")) <= LIMIT,
      "len=%s limit=%d" % (len(_h4.encode("utf-8")) if isinstance(_h4, str) else None, LIMIT))

# ── H5：列集合 / SCHEMA_VERSION 不变 ─────────────────────────────────────────
_cols = [c["name"] for c in RS.conn.execute("PRAGMA table_info(events)").fetchall()]
check("H5a events 表列集合不变（13 列，无新增）",
      _cols == BASE_EVENT_COLUMNS, "实得=%r" % (_cols,))
check("H5b SCHEMA_VERSION 仍是 3（不扩 schema）",
      _schema.SCHEMA_VERSION == 3, "got=%s" % (_schema.SCHEMA_VERSION,))

# ── H6：tool_input 行为不变（非 None ⇒ JSON 文本）───────────────────────────
TI_OBJ = {"command": "python app.py"}
eidH6, errH6, _ = _try_append({"tool_name": "Bash", "tool_input": TI_OBJ})
_ti = _row(eidH6)["tool_input"] if eidH6 else None
check("H6 tool_input 的既有行为不变（非 None ⇒ JSON 文本）",
      errH6 is None and isinstance(_ti, str) and json.loads(_ti) == TI_OBJ,
      "stored=%r" % (_ti,))

RS.close()

# ═════════════════════════════════════════════════════════════════════════
n_pass = sum(1 for _, c_, _ in results if c_)
print(f"\n===== {n_pass}/{len(results)} PASS =====")
sys.exit(0 if n_pass == len(results) else 1)
