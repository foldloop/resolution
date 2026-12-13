#!/usr/bin/env python3
"""M7 · P2-1 归因键 —— 三行日志共享 `match_id`（**失败测试**）。

范围（严格按只读分析的结案，**方案 B**）：**只加日志归因键**，且**只改 `adapters/codex/hook.py`**。
  * `pipeline` 行加 `match_id`（**刻意不加 `fingerprint`** —— 见下方 H13c 边界）
  * `first_seen` / `repeat_hit` 行加 `fingerprint` + `experience_id`
    （`experience_id` = **本次实际注入**的经验；未实际注入必须为 None）
  * 三行共用一个新增的 `match_id` = `sha1(session_id|turn_id|fingerprint)[:12]`
  * `match_id` **只在日志里**，不落库、不跨进程
  * `pass` 行**不加**这些键
  * fail-open：算不出来 → None，绝不阻断原流程

★ **为什么 pipeline 行不加 `fingerprint`（方案 B）**：`fingerprint` 内嵌**事件派生 token**
（如 `COMMAND_NOT_FOUND|<命令名>`），把它写进 pipeline 行就等于把 raw 事件内容写进"结论行"，
会打破既有 `tests/test_pipeline.py::H13c` 刻意钉住的日志卫生边界（"结论行只含标识与结论码"）。
M7-C1 的诉求是"命中事件**能与 failures 行 join**"，并**不要求在这一行 join** ——
用**同一个 `match_id`** 去兄弟时间线行取 `fingerprint` 即可，且**不动任何既有测试**。

**范围外**（本文件不涉及、实现也不许碰）：`core/pipeline.py` / `decision.py` / `trust.py` /
`serve.py` / `cli.py` / `repairs_view.py` / schema / 数据库字段 / M7-C3 / 类型错误 JSON / J14 / 计时断言 / VACUUM。

────────────────────────────────────────────────────────────────────────
为什么需要这三个键（立论，来自 M7-C1/C2 实测）
────────────────────────────────────────────────────────────────────────
* `pipeline` 行**无 `fingerprint`** ⇒ 命中事件无法与 `failures` 行 join，`matched_count` 无法按指纹归因。
  （方案 B 的解法：给 pipeline 行一个 `match_id`，用**同一 `match_id`** 去兄弟时间线行取 `fingerprint`
  再 join —— 既补上缺口，又不在结论行暴露事件派生内容。）
* `first_seen` / `repeat_hit` 行**无 `experience_id`** ⇒ "哪条经验真被注入"没有持久记录。
* 三行**没有共同的稳定标识**（实测只有 `at` / `turn_id` 这类偶然可配对的键），
  同一次判定的三行无法**无条件**配对。
* 注意语义差异：`pipeline` 行**已有**的 `experience_id` 取自 `DecisionResult`，
  意思是"**决策所依据**的经验"；本项为 `first_seen` / `repeat_hit` 加的是
  "**本次实际注入**的经验"。两者在"命中但被去重/被闸门挡下"时**不同**，不可混用。

────────────────────────────────────────────────────────────────────────
契约（红阶段必须全红；共 9 条）
────────────────────────────────────────────────────────────────────────
C1 `pipeline` 行含 `match_id`，且能**通过同一 `match_id`** 的 `first_seen|repeat_hit` 行取到
   **同一批** `fingerprint`（= 结论行不暴露指纹，但归因仍可 join）。
C2 `first_seen` 行的 `experience_id` = 本次**实际注入**的经验 id（该行 `exp_injected=True`）。
C3 `repeat_hit` 行：实际注入那次 `experience_id` = 注入的经验 id；**被去重那次为 None**（键仍存在）。
C4 同一次判定的 `pipeline` 行与 `first_seen|repeat_hit` 行**共享同一个 `match_id`**。
C5 不同次判定的 `match_id` **互不相同**。
   ★ 已实测的**已知限制**：`match_id` 只由 `session_id|turn_id|fingerprint` 决定 ⇒
   **同一 session、同一 turn 内重复同一指纹会碰撞**（两个不同判定算出同一个值），
   此时"无条件配对"退化为"同组 4 行"。本测试用**各自不同的 turn**造证据（对应
   每次判定一个 turn 的常规形态）；同 turn 重复的碰撞已如实登记，未在本文件里
   把它写成"期望行为"（那会等于把限制固化成契约）。
C6 `match_id` 形态：非空 `str`、长度 12、纯小写 hex。
C7 **未注入**（`record-only`）时 `experience_id` **键存在且值为 None**，且 `match_id` 仍在。
C8 新键是**追加**：三行的既有键集合**全部保留**（逐键比对基线）。
C9 三行可**无条件配对**（按 `match_id` 分组：每组恰好 1 条 pipeline + 1 条 first_seen|repeat_hit），
   且该组的 `fingerprint`（取自时间线行）能在 `failures` 表里查到（可 join）。

────────────────────────────────────────────────────────────────────────
护栏（现在必须绿，实现后不得被破坏；共 7 条）
────────────────────────────────────────────────────────────────────────
H1 每次失败事件仍恰好新增 1 条 `pipeline` 行（行数不变）。
H2 注入 stdout 的 `additionalContext` 与 `build_injection(...)` 同参数计算结果**逐字一致**。
H3 判定值不变：`decision` / `repair_verdict` / `context_verdict` / `stopped_reason` 不变。
H4 `repairs_view.matched_counts()` 的取值不变（⇒ `status` / Web 指标不变）。
H5 无新列 / 无新行：四张表的列名集合与行数与基线一致。
H6 `core/pipeline.py` / `decision.py` / `trust.py` / `serve.py` / `cli.py` / `repairs_view.py`
   源码里**不出现 `match_id`**；且 `pipeline.py` 的 `to_dict()` 里不出现 `fingerprint`。
H7 `match_id` 只在日志：四张表**没有** `match_id` 列，`events` 的**任何行值**里也不含它。
"""

import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
CODE_ROOT = os.path.abspath(os.path.join(HERE, ".."))
PY = sys.executable
HOOK = os.path.join(CODE_ROOT, "adapters", "codex", "hook.py")
sys.path.insert(0, CODE_ROOT)

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

from core.inject import build_injection                 # noqa: E402
from core.store import ResolutionStore                  # noqa: E402
import repairs_view as V                                # noqa: E402

results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f"  | {detail}" if detail and not ok else ""))


FAIL_RESP = (
    "x : not recognized\r\n"
    "    + CategoryInfo : ObjectNotFound: (x:String) [], CommandNotFoundException\r\n"
    "    + FullyQualifiedErrorId : CommandNotFoundException\r\n"
)
EXPECTED_EXP = "builtin-command-not-found"     # COMMAND_NOT_FOUND 类别下唯一的 builtin

#: 实现前的既有键集合（写死为基线）—— C8 用它钉住"只加键、删改不了"
BASE_PIPELINE_KEYS = {
    "at", "awaiting_confirmation", "category", "confidence", "context_ok", "context_verdict",
    "decision", "decision_id", "diagnosis_id", "diagnosis_status", "execution_id",
    "execution_status", "experience_id", "kind", "mode", "next_stage", "plan_id", "plan_status",
    "reason_codes", "redaction_ok", "repair_verdict", "risk", "session_id", "stage",
    "stopped_reason", "tool_use_id", "turn_id", "verification_id", "verification_status",
}                                                  # 29 键（与 M7-C1 实测一致）
BASE_KIND_KEYS = {
    "at", "biz_ms", "context_ok", "count", "exp_injected", "fingerprint", "history_hit",
    "history_injected", "injection_allowed", "kind", "mode", "redaction_ok", "session_id",
    "tool_use_id", "turn_id",
}                                                  # 15 键


# ---------------------------------------------------------------------------
# 脚手架
# ---------------------------------------------------------------------------
def make_root():
    tmp = tempfile.mkdtemp(prefix="rslv-p21-")
    dst = os.path.join(tmp, "data", "experiences")
    os.makedirs(dst, exist_ok=True)
    os.makedirs(os.path.join(tmp, "data", "failures"), exist_ok=True)
    shutil.copy(os.path.join(CODE_ROOT, "data", "experiences", "builtin.jsonl"),
                os.path.join(dst, "builtin.jsonl"))
    open(os.path.join(dst, "local.jsonl"), "w", encoding="utf-8").close()
    return tmp


def call(root, tool_use_id, session_id, mode="inject", turn_id="t1"):
    ev = {
        "session_id": session_id, "turn_id": turn_id, "tool_use_id": tool_use_id,
        "hook_event_name": "PostToolUse", "tool_name": "Bash",
        "tool_input": {"command": "p21-command-does-not-exist"},
        "tool_response": FAIL_RESP,
    }
    env = {**os.environ, "RESOLUTION_ROOT": root, "PYTHONIOENCODING": "utf-8"}
    env.pop("NODE_OPTIONS", None)
    r = subprocess.run([PY, HOOK, mode], input=json.dumps(ev).encode(),
                       capture_output=True, env=env, timeout=120)
    return r.returncode, r.stdout.decode("utf-8", "replace")


def rows_of(root):
    p = os.path.join(root, "runtime", "hook.log")
    if not os.path.isfile(p):
        return []
    with open(p, encoding="utf-8", errors="replace") as fh:
        return [json.loads(x) for x in fh if x.strip()]


def q1(root, sql, *args):
    c = sqlite3.connect("file:" + os.path.join(root, "resolution.db").replace("\\", "/") + "?mode=ro",
                        uri=True)
    try:
        return c.execute(sql, args).fetchone()
    finally:
        c.close()


def norm(p):
    with open(p, "rb") as fh:
        return fh.read().replace(b"\r\n", b"\n")


# ---------------------------------------------------------------------------
# 造证据：一棵树跑 3 次（首败注入经验 → 同 session 再命中被去重 → 换 session 再命中又注入）
# ---------------------------------------------------------------------------
print("\n" + "=" * 78)
print("造证据：同一数据根上跑 3 次失败事件 + 另起一棵树跑 record-only")
print("=" * 78)
ROOT = make_root()
_rc = []
_outs = []
for _i, (_u, _s, _t) in enumerate([("p21-1", "s1", "t1"), ("p21-2", "s1", "t2"),
                                   ("p21-3", "s2", "t3")], 1):
    _c, _o = call(ROOT, _u, _s, turn_id=_t)
    _rc.append(_c)
    _outs.append(_o)
    print("  第 %d 次 uuid=%s session=%s turn=%s exit=%d stdout=%dB"
          % (_i, _u, _s, _t, _c, len(_o)))

ROWS = rows_of(ROOT)
PIPE = [r for r in ROWS if r.get("kind") == "pipeline"]
KIND = [r for r in ROWS if r.get("kind") in ("first_seen", "repeat_hit")]
print("  pipeline 行 %d 条，first_seen|repeat_hit 行 %d 条" % (len(PIPE), len(KIND)))
print("  序列:", [r.get("kind") for r in ROWS])

ROOT_RO = make_root()                      # record-only：不注入任何东西
call(ROOT_RO, "p21-ro-1", "s-ro", mode="record-only", turn_id="t-ro")
ROWS_RO = rows_of(ROOT_RO)
FS_RO = [r for r in ROWS_RO if r.get("kind") == "first_seen"]

# ---------------------------------------------------------------------------
print("\n" + "=" * 78)
print("契约（红）")
print("=" * 78)
# C1 ★ 方案 B：pipeline 行**有 match_id、无 fingerprint**；指纹由**同一 match_id** 的时间线行给出
_pipe_mid = [r.get("match_id") for r in PIPE]
_kind_by_mid = {}
for r in KIND:
    _kind_by_mid.setdefault(r.get("match_id"), []).append(r.get("fingerprint"))
_c1_kind_fp = [f for v in _kind_by_mid.values() for f in v]
_c1_lookup_ok = (len(PIPE) == 3 and all(isinstance(m, str) and m for m in _pipe_mid)
                 and set(_pipe_mid) == set(_kind_by_mid)
                 and all(v for v in _kind_by_mid.values()))
check("C1 pipeline 行含 match_id（无 fingerprint），且能用同一 match_id 从时间线行取到对应 fingerprint",
      _c1_lookup_ok and bool(_c1_kind_fp)
      and all("fingerprint" not in r for r in PIPE),
      "pipe_match_ids=%r kind_groups=%r pipeline 含 fingerprint=%r"
      % (_pipe_mid, _kind_by_mid, [r.get("kind") for r in PIPE if "fingerprint" in r]))

# C2
_fs = [r for r in KIND if r.get("kind") == "first_seen"]
check("C2 first_seen 行的 experience_id = 本次实际注入的经验（builtin-command-not-found）",
      len(_fs) == 1 and "experience_id" in _fs[0]
      and _fs[0].get("exp_injected") is True and _fs[0]["experience_id"] == EXPECTED_EXP,
      "rows=%r" % ([{k: r.get(k) for k in ("kind", "exp_injected", "experience_id")} for r in _fs],))

# C3 —— 一次判定两种情形：真注入 → 有 id；被去重 → 键在且为 None
_rh_in = [r for r in KIND if r.get("kind") == "repeat_hit" and r.get("exp_injected") is True]
_rh_no = [r for r in KIND if r.get("kind") == "repeat_hit" and r.get("exp_injected") is not True]
check("C3 repeat_hit 行：实际注入那次 experience_id=注入的经验 id；被去重那次**键在且为 None**",
      len(_rh_in) == 1 and "experience_id" in _rh_in[0]
      and _rh_in[0]["experience_id"] == EXPECTED_EXP
      and len(_rh_no) == 1 and "experience_id" in _rh_no[0] and _rh_no[0]["experience_id"] is None,
      "注入=%r 去重=%r"
      % ([{k: r.get(k) for k in ("exp_injected", "experience_id")} for r in _rh_in],
         [{k: r.get(k) for k in ("exp_injected", "experience_id")} for r in _rh_no]))

# C4 —— 配对：同一次判定两行同值（且不得是"全是 None 所以相等"的假绿）
_pm = [r.get("match_id") for r in PIPE]
_km = [r.get("match_id") for r in KIND]
check("C4 同一次判定的 pipeline 行与 first_seen|repeat_hit 行共享同一 match_id",
      all("match_id" in r for r in ROWS if r.get("kind") in ("pipeline", "first_seen", "repeat_hit"))
      and None not in _pm and set(_pm) == set(_km),
      "pipe=%r kind=%r" % (_pm, _km))

# C5
check("C5 不同次判定的 match_id 互不相同（3 次 → 3 个不同值）",
      len(PIPE) == 3 and len({r.get("match_id") for r in PIPE}) == 3,
      "match_ids=%r" % ([r.get("match_id") for r in PIPE],))

# C6
_bad6 = [m for m in _pm + _km if not (isinstance(m, str) and re.fullmatch(r"[0-9a-f]{12}", m))]
check("C6 match_id 形态：非空 str / 长度 12 / 纯小写 hex", not _bad6, "bad=%r" % (_bad6,))

# C7 ★ 必须检查"键存在且为 None"，不得用 .get() 造成假绿
check("C7 record-only（未注入）行的 experience_id **键存在且为 None**，且 match_id 仍在",
      len(FS_RO) == 1 and "experience_id" in FS_RO[0] and FS_RO[0]["experience_id"] is None
      and FS_RO[0].get("exp_injected") is not True and "match_id" in FS_RO[0],
      "row=%r keys=%r" % ({k: FS_RO[0].get(k) for k in ("exp_injected", "experience_id", "match_id")} if FS_RO else None,
                          sorted(FS_RO[0].keys()) if FS_RO else None))

# C8 —— 既有键一个不删 **且** 新键都到位（"只加键"的完整表述；方案 B：pipeline 新键只有 match_id）
_miss8 = []
for r in ROWS:
    if r.get("kind") == "pipeline":
        if not BASE_PIPELINE_KEYS <= set(r):
            _miss8.append(("pipeline 缺既有键", sorted(BASE_PIPELINE_KEYS - set(r))))
        if "match_id" not in r:
            _miss8.append(("pipeline 缺新键", ["match_id"]))
        if "fingerprint" in r:
            _miss8.append(("pipeline 混入 fingerprint（破坏 H13c 边界）", ["fingerprint"]))
    if r.get("kind") in ("first_seen", "repeat_hit"):
        if not BASE_KIND_KEYS <= set(r):
            _miss8.append((r.get("kind") + " 缺既有键", sorted(BASE_KIND_KEYS - set(r))))
        if not {"experience_id", "match_id"} <= set(r):
            _miss8.append((r.get("kind") + " 缺新键", sorted({"experience_id", "match_id"} - set(r))))
check("C8 新键是**追加**：既有键一个不删（pipeline 29 / kind 15），pipeline 只加 match_id、时间线行加 experience_id+match_id",
      not _miss8, "缺失/多余=%r" % (_miss8,))

# C9
_groups = {}
for r in ROWS:
    k = r.get("kind")
    if k in ("pipeline", "first_seen", "repeat_hit"):
        _groups.setdefault(r.get("match_id"), []).append(k)
_pair_ok = (len(_groups) == 3
            and all(frozenset(v) in (frozenset(("pipeline", "first_seen")),
                                     frozenset(("pipeline", "repeat_hit")))
                    for v in _groups.values()))
_sql_ok = True
try:
    for _m in _groups:
        # 方案 B：指纹取自**同一 match_id 的时间线行**（pipeline 行按设计不含 fingerprint）
        _fp = [r.get("fingerprint") for r in ROWS
               if r.get("match_id") == _m and r.get("kind") in ("first_seen", "repeat_hit")]
        if not _fp or not _fp[0] or q1(ROOT, "SELECT 1 FROM failures WHERE fingerprint = ?", _fp[0]) is None:
            _sql_ok = False
except Exception as e:                                       # noqa: BLE001
    _sql_ok = "%s: %s" % (type(e).__name__, e)
check("C9 三行可**无条件配对**（每组恰好 1 条 pipeline + 1 条时间线行），且 fingerprint 可在 failures 表查到",
      _pair_ok and _sql_ok is True, "groups=%r sql=%r" % (_groups, _sql_ok))

# ---------------------------------------------------------------------------
print("\n" + "=" * 78)
print("护栏（现在必须绿）")
print("=" * 78)

check("H1 每次失败事件仍恰好新增 1 条 pipeline 行（3 次 → 3 条）",
      len(PIPE) == 3 and [r.get("kind") for r in ROWS] ==
      ["pipeline", "first_seen", "pipeline", "repeat_hit", "pipeline", "repeat_hit"],
      "序列=%r" % ([r.get("kind") for r in ROWS],))

_st = ResolutionStore(ROOT)
try:
    _exp = _st.matcher.match_one("COMMAND_NOT_FOUND")
finally:
    _st.close()
_fp1 = [r.get("fingerprint") for r in ROWS if r.get("kind") == "first_seen"][0]
_want = build_injection(None, _fp1, _exp)
_got = json.loads(_outs[0])["hookSpecificOutput"]["additionalContext"]
check("H2 注入文本与 build_injection(...) 同参数结果**逐字一致**（内容未被加键影响）",
      bool(_got) and _got == _want, "got=%r want=%r" % (_got[:160], _want[:160]))

check("H3 判定值不变（decision=INJECT / repair=DENY / context=INJECT / stopped=DECISION_INJECT）",
      PIPE and all(r.get("decision") == "INJECT" and r.get("repair_verdict") == "DENY"
                   and r.get("context_verdict") == "INJECT"
                   and r.get("stopped_reason") == "DECISION_INJECT" for r in PIPE),
      str([{k: r.get(k) for k in ("decision", "repair_verdict", "context_verdict", "stopped_reason")}
           for r in PIPE]))

check("H4 repairs_view.matched_counts() 不变（3 条 pipeline 行 → 该经验命中 3 次）",
      V.matched_counts(ROOT) == {EXPECTED_EXP: 3}, "counts=%r" % (V.matched_counts(ROOT),))

_BASE_COLS = {
    "experiences": ["id", "source", "category", "title", "common_causes", "checks", "hints",
                    "repair_policy", "created_at", "updated_at"],
    "failures": ["fingerprint", "failure_type", "tool_name", "signals", "evidence", "first_seen",
                 "last_seen", "count", "environment"],
    "repair_attempts": ["id", "created_at", "session_id", "fingerprint", "strategy", "status", "notes"],
    "events": ["id", "captured_at", "session_id", "turn_id", "tool_use_id", "event_name", "tool_name",
               "mode", "stdin_bytes", "tool_input", "tool_response", "raw", "context"],
}
_c = sqlite3.connect("file:" + os.path.join(ROOT, "resolution.db").replace("\\", "/") + "?mode=ro",
                     uri=True)
try:
    _cols = {t: [d[1] for d in _c.execute("PRAGMA table_info(%s)" % t).fetchall()]
             for t in _BASE_COLS}
    _n = {t: _c.execute("SELECT COUNT(*) FROM %s" % t).fetchone()[0]
          for t in ("experiences", "failures", "repair_attempts", "events")}
finally:
    _c.close()
check("H5 四张表**无新列**且行数不变（events=3 / failures=1 / experiences=8 / repair_attempts=0）",
      _cols == _BASE_COLS and _n == {"events": 3, "failures": 1, "experiences": 8,
                                     "repair_attempts": 0},
      "cols_diff=%r rows=%r"
      % ({t: (_cols[t], _BASE_COLS[t]) for t in _BASE_COLS if _cols[t] != _BASE_COLS[t]}, _n))

_OTHER = ["core/pipeline.py", "core/decision.py", "core/trust.py", "serve.py", "cli.py",
          "repairs_view.py"]
_touched = [f for f in _OTHER if "match_id" in norm(os.path.join(CODE_ROOT, f)).decode("utf-8")]
_psrc = norm(os.path.join(CODE_ROOT, "core", "pipeline.py")).decode("utf-8")
_tod = _psrc.split("def to_dict")[1].split("def ")[0] if "def to_dict" in _psrc else ""
check("H6 六个冻结文件源码里不出现 match_id，且 pipeline.py 的 to_dict() 里不出现 fingerprint",
      not _touched and "fingerprint" not in _tod,
      "touched=%r to_dict 含 fingerprint=%r" % (_touched, "fingerprint" in _tod))

_c = sqlite3.connect("file:" + os.path.join(ROOT, "resolution.db").replace("\\", "/") + "?mode=ro",
                     uri=True)
try:
    _has_col = any("match_id" in [d[1] for d in _c.execute("PRAGMA table_info(%s)" % t).fetchall()]
                   for t in _BASE_COLS)
    _raws = [r[0] or "" for r in _c.execute("SELECT raw FROM events").fetchall()]
finally:
    _c.close()
check("H7 match_id 只在日志：四表无该列，且 events 的任何行值里都不含它",
      not _has_col and not any("match_id" in x for x in _raws),
      "列命中=%r raw 命中=%r" % (_has_col, [x[:80] for x in _raws if "match_id" in x]))

# ═════════════════ 汇总 ═════════════════
n_pass = sum(1 for _, c_, _ in results if c_)
CONTRACT = {"C1", "C2", "C3", "C4", "C5", "C6", "C7", "C8", "C9"}
GUARDS = {"H1", "H2", "H3", "H4", "H5", "H6", "H7"}
_failed_c = [n for n, ok, _ in results if n.split()[0] in CONTRACT and not ok]
_failed_h = [n for n, ok, _ in results if n.split()[0] in GUARDS and not ok]
print("\n契约未通过 %d 条：%s" % (len(_failed_c), _failed_c or "无"))
print("护栏被破坏：%s" % (_failed_h or "无"))
print(f"\n===== {n_pass}/{len(results)} PASS =====")
sys.exit(0 if n_pass == len(results) else 1)
