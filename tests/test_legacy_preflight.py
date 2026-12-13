#!/usr/bin/env python3
"""V0.1.1 修复测试（P1-2）：legacy JSONL 结构不合规时，**迁移前**校验失败。

问题（Freeze Audit · P1-2）
--------------------------
`data/events/fp-events.jsonl` 里一条"能解析成 JSON、但 `_meta.captured_at` 缺失"的记录，
会让 `core/store/seed.py` 的 `erepo.append(captured_at=None)` 撞上 `events.captured_at`
的 NOT NULL 约束 → `IntegrityError` 从 `seed_and_migrate` 逃出 → `cli.py init` rc=2。后果：

  - **部分迁移**：`experiences`(builtin) 与 `failures` 已入库，`events` 为 0，
    `legacy_events_migrated` 没写 ⇒ 下一次 `init` 必然再炸（**不可自愈**）；
  - **报错不可定位**：只说 `NOT NULL constraint failed: events.captured_at`，
    不说哪个文件、哪一行；
  - 同一类崩溃还有一条更隐蔽的：`wrapper` 不是 JSON 对象（如 `[]`）时
    `wrapper.get("_meta")` 抛 `AttributeError`。

本测试锁定的行为
----------------
  L1  校验发生在**任何数据写入之前** → 失败后业务表全空（无部分迁移）
  L2  错误**定位到文件 + 行号 + 原因**
  L3  修好文件后重跑即成功（可恢复）
  L4  三类"能解析但会让迁移中断"的记录都被拦下：
      events 缺 `_meta.captured_at` / `_meta` 不是对象 / 行不是 JSON 对象；
      failures 缺 `first_seen` 等 NOT NULL 列
  L5  **既有口径不变**：无法解析成 JSON 的行、`stdin_raw` 不是字符串的行、
     非 dict 的 failure 记录 —— 一律**跳过**（不是错误）
  L6  `_meta.captured_at` 为空字符串**不报错**（NOT NULL 允许空串）——
      校验口径按"真的会违反约束"来，不搞扩大化
  L7  校验只针对**本次真会迁移**的文件（已迁移过 / 目标表非空 → 不再校验）
  L8  `LegacyInputError.problems` 机器可读；消息最多列 5 条并给出总数
  L9  CLI `init` 的报错是**定位信息**而不是裸的 IntegrityError
"""

import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
CODE_ROOT = os.path.abspath(os.path.join(HERE, ".."))
sys.path.insert(0, CODE_ROOT)

from core.store import ResolutionStore                  # noqa: E402
from core.store.migrations import get_meta              # noqa: E402
from core.store.seed import LegacyInputError            # noqa: E402

PY = sys.executable
CLI = os.path.join(CODE_ROOT, "cli.py")

results = []
TMPDIRS = []


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print("  [%s] %s%s" % ("PASS" if ok else "FAIL", name,
                           ("  | " + str(detail)) if detail and not ok else ""))


def _mkdir(prefix="rslv-p1b-"):
    d = tempfile.mkdtemp(prefix=prefix)
    TMPDIRS.append(d)
    return d


def _ev(captured_at="2026-09-20T10:00:00", cmd="ls", **meta_extra):
    meta = {"mode": "inject"}
    if captured_at is not _OMIT:
        meta["captured_at"] = captured_at
    meta.update(meta_extra)
    inner = {"session_id": "legacy-s", "turn_id": "t1", "hook_event_name": "PostToolUse",
             "tool_name": "Bash", "tool_input": {"command": cmd},
             "tool_response": ("x : not recognized\r\n    + CategoryInfo : "
                               "ObjectNotFound: (x:String) [], CommandNotFoundException\r\n")}
    return json.dumps({"_meta": meta, "stdin_raw": json.dumps(inner, ensure_ascii=False)},
                      ensure_ascii=False)


_OMIT = object()

GOOD_FAIL = json.dumps({"fingerprint": "COMMAND_NOT_FOUND|good", "failure_type":
                        "COMMAND_NOT_FOUND", "signals": [], "first_seen": "2026-09-01T00:00:00",
                        "last_seen": "2026-09-02T00:00:00", "count": 1,
                        "environment": "windows"}, ensure_ascii=False)


def make_root(events_lines=None, failures_lines=None, with_legacy=True):
    root = _mkdir()
    for sub in ("data/experiences", "data/failures", "data/events", "runtime"):
        os.makedirs(os.path.join(root, sub), exist_ok=True)
    shutil.copy(os.path.join(CODE_ROOT, "data", "experiences", "builtin.jsonl"),
                os.path.join(root, "data", "experiences", "builtin.jsonl"))
    if with_legacy:
        ev = events_lines if events_lines is not None else [_ev(cmd="python app.py"), _ev(cmd="ls")]
        fa = failures_lines if failures_lines is not None else [GOOD_FAIL]
        with io.open(os.path.join(root, "data", "events", "fp-events.jsonl"), "w",
                     encoding="utf-8", newline="\n") as f:
            for ln in ev:
                f.write(ln + "\n")
        with io.open(os.path.join(root, "data", "failures", "failures.jsonl"), "w",
                     encoding="utf-8", newline="\n") as f:
            for ln in fa:
                f.write(ln + "\n")
    return root


def write_events(root, lines):
    with io.open(os.path.join(root, "data", "events", "fp-events.jsonl"), "w",
                 encoding="utf-8", newline="\n") as f:
        for ln in lines:
            f.write(ln + "\n")


def counts(root):
    c = sqlite3.connect(os.path.join(root, "resolution.db"))
    try:
        out = {}
        for t in ("experiences", "failures", "events"):
            out[t] = c.execute("SELECT COUNT(*) FROM %s" % t).fetchone()[0]
        out["meta"] = {k: v for k, v in
                       c.execute("SELECT key, value FROM schema_meta").fetchall()}
        return out
    finally:
        c.close()


def run_cli_init(root):
    env = {**os.environ, "RESOLUTION_ROOT": root, "PYTHONDONTWRITEBYTECODE": "1",
           "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}
    r = subprocess.run([PY, "-B", CLI, "--root", root, "init"], capture_output=True,
                       env=env, cwd=CODE_ROOT, timeout=300)
    return (r.returncode, r.stdout.decode("utf-8", "replace"),
            r.stderr.decode("utf-8", "replace"))


def expect_error(root, why_hint):
    """返回 LegacyInputError；不是它或没抛 → 返回 None（并把细节交给调用方打印）。"""
    try:
        st = ResolutionStore(root)
        st.close()
        return None
    except LegacyInputError as e:
        return e
    except Exception as e:               # noqa: BLE001
        print("        (预期 LegacyInputError，实际 %s: %s)" % (type(e).__name__, e))
        return None


# ===========================================================================
# L1 / L2 / L4a：events 缺 _meta.captured_at
# ===========================================================================
root = make_root(events_lines=[_ev(cmd="ok-1"), _ev(captured_at=_OMIT, cmd="bad"),
                               _ev(cmd="ok-2")])
err = expect_error(root, "缺 captured_at")
msg = str(err) if err else ""
c = counts(root)
check("L1a 缺 _meta.captured_at → 抛 LegacyInputError（不是 IntegrityError）", err is not None)
problems = getattr(err, "problems", None)
check("L2a 错误定位到文件（fp-events.jsonl）", "fp-events.jsonl" in msg, "msg=%r" % msg[:300])
check("L2b 错误定位到行号（第 2 行）", "第 2 行" in msg, "msg=%r" % msg[:300])
check("L2c 错误说明原因（captured_at / NOT NULL）",
      ("captured_at" in msg) and ("NOT NULL" in msg or "必填" in msg or "缺少" in msg),
      "msg=%r" % msg[:300])
check("L8a problems 机器可读：[(相对路径, 行号, 原因)]",
      isinstance(problems, list) and len(problems) == 1 and problems[0][1] == 2
      and "fp-events.jsonl" in problems[0][0] and isinstance(problems[0][2], str),
      "problems=%r" % (problems,))
check("L1b 迁移前校验 ⇒ 无部分迁移：业务表全空（experiences=0 / failures=0 / events=0）",
      c["experiences"] == 0 and c["failures"] == 0 and c["events"] == 0,
      "counts=%s" % {k: c[k] for k in ("experiences", "failures", "events")})
check("L1c 迁移标记一个都没写（legacy_*_migrated 不存在）",
      "legacy_events_migrated" not in c["meta"] and "legacy_failures_migrated" not in c["meta"],
      "meta keys=%s" % sorted(c["meta"]))
check("L1d builtin 也没被 seed（失败发生在所有写入之前）",
      c["meta"].get("seeded_builtin") is None, "seeded_builtin=%r" % c["meta"].get("seeded_builtin"))

# ===========================================================================
# L9 CLI init 的报错
# ===========================================================================
rc, o, e = run_cli_init(root)
blob = o + e
check("L9a CLI init 在坏 legacy 数据上 rc=2", rc == 2, "rc=%s" % rc)
check("L9b CLI 报错含文件与行号（可定位）",
      "fp-events.jsonl" in blob and "第 2 行" in blob, "out=%r err=%r" % (o[:200], e[:300]))
check("L9c CLI 报错不再是裸的 IntegrityError", "IntegrityError" not in blob, "blob=%r" % blob[:300])
check("L9d CLI 报错点明'未写入任何数据'", "未写入" in blob or "未迁入" in blob, "blob=%r" % blob[:300])

# ===========================================================================
# L3 修好即恢复
# ===========================================================================
write_events(root, [_ev(cmd="ok-1"), _ev(cmd="ok-2")])
st = ResolutionStore(root)
ev_n, fa_n, ex_n = st.events.count(), st.failures.count(), st.experiences.builtin_count()
meta_ok = (get_meta(st.conn, "legacy_events_migrated") == "2"
           and get_meta(st.conn, "legacy_failures_migrated") == "1")
st.close()
check("L3 修正后重跑即成功（events=2 / failures=1 / builtin=8，meta 正确）",
      ev_n == 2 and fa_n == 1 and ex_n == 8 and meta_ok,
      "events=%s failures=%s builtin=%s meta_ok=%s" % (ev_n, fa_n, ex_n, meta_ok))

# ===========================================================================
# L4b / L4c：_meta 不是对象 / 行不是 JSON 对象
# ===========================================================================
root_m = make_root(events_lines=[
    json.dumps({"_meta": "not-an-object", "stdin_raw": json.dumps({"tool_name": "Bash"})}),
])
err_m = expect_error(root_m, "_meta 非对象")
check("L4b _meta 不是 JSON 对象 → 拦下（原来是 AttributeError 崩）",
      err_m is not None and "_meta" in str(err_m), "msg=%r" % (str(err_m)[:200] if err_m else None))

root_l = make_root(events_lines=["[1, 2, 3]", _ev(cmd="ok")])
err_l = expect_error(root_l, "行不是对象")
check("L4c 行是合法 JSON 但不是对象（[]）→ 拦下（原来是 AttributeError 崩）",
      err_l is not None and "第 1 行" in str(err_l), "msg=%r" % (str(err_l)[:200] if err_l else None))

# ===========================================================================
# L4d：failures 缺 NOT NULL 列
# ===========================================================================
bad_fail = json.dumps({"fingerprint": "COMMAND_NOT_FOUND|bad", "failure_type":
                       "COMMAND_NOT_FOUND", "last_seen": "2026-09-02T00:00:00"}, ensure_ascii=False)
root_f = make_root(failures_lines=[GOOD_FAIL, bad_fail])
err_f = expect_error(root_f, "failures 缺 first_seen")
cf = counts(root_f)
check("L4d failures 缺 first_seen → 拦下并报错定位",
      err_f is not None and "failures.jsonl" in str(err_f) and "第 2 行" in str(err_f),
      "msg=%r" % (str(err_f)[:250] if err_f else None))
check("L4e failures 校验同样零写入（experiences/failures/events 全 0）",
      cf["experiences"] == 0 and cf["failures"] == 0 and cf["events"] == 0,
      "counts=%s" % {k: cf[k] for k in ("experiences", "failures", "events")})

# ===========================================================================
# L5 既有口径不变：可跳过的行仍然跳过（不是错误）
# ===========================================================================
root_s = make_root(events_lines=[
    "{ 这不是 JSON",                                     # 无法解析 → 跳过
    json.dumps({"_meta": {"captured_at": "2026-09-20T10:00:00"}, "stdin_raw": 12345}),  # 非字符串 → 跳过
    json.dumps({"_meta": {"captured_at": "2026-09-20T10:00:00"}, "stdin_raw": "not json"}),  # raw 不可解析 → 跳过
    _ev(cmd="ok"),                                       # 正常 → 迁移
], failures_lines=["坏行", json.dumps({"failure_type": "X"}), GOOD_FAIL])   # 第 2 行无指纹 → 跳过
err_s = expect_error(root_s, "不该报错")
st = ResolutionStore(root_s)
ev_n = st.events.count()
sk_ev = get_meta(st.conn, "legacy_events_redaction_skipped")
sk_fa = get_meta(st.conn, "legacy_failures_redaction_skipped")
fa_n = st.failures.count()
st.close()
check("L5a 可跳过的行不报错，且照旧被跳过（events=1）",
      err_s is None and ev_n == 1, "err=%s events=%s" % (bool(err_s), ev_n))
check("L5b 跳过计数语义逐字不变：只有 raw 不可解析那条计入 events（=1）；"
      "无法解析成 JSON 的行与 stdin_raw 非字符串的行不计入；failures 无指纹不计入（=0）",
      sk_ev == "1" and sk_fa == "0", "skipped=%s/%s" % (sk_ev, sk_fa))
check("L5c failures 只迁入有指纹的那条", fa_n == 1, "failures=%s" % fa_n)

# ===========================================================================
# L6 captured_at 空字符串不报错（不扩大化）
# ===========================================================================
root_e = make_root(events_lines=[_ev(captured_at="", cmd="ok")])
err_e = expect_error(root_e, "空串应通过")
st = ResolutionStore(root_e)
ev_e = st.events.count()
cap = st.conn.execute("SELECT captured_at FROM events").fetchone()["captured_at"]
st.close()
check("L6 captured_at 为空字符串 → 不报错、如实入库（不搞扩大化）",
      err_e is None and ev_e == 1 and cap == "", "err=%s events=%s cap=%r" % (bool(err_e), ev_e, cap))

# ===========================================================================
# L7 只校验"本次真会迁移"的文件
# ===========================================================================
root_ok = make_root()
st = ResolutionStore(root_ok)
st.close()
write_events(root_ok, [_ev(captured_at=_OMIT, cmd="bad")])      # 迁移后把文件弄坏
try:
    st2 = ResolutionStore(root_ok)
    err_after = None
    st2.close()
except LegacyInputError as ex:
    err_after = ex
check("L7a 已迁移过的根 + 后来被弄坏的 legacy 文件 → 仍可打开（不再校验）",
      err_after is None, "err=%r" % (str(err_after)[:200] if err_after else None))

# 目标表非空 + 迁移标记被清掉 → 不迁移 → 不校验
root_n = make_root()
st = ResolutionStore(root_n)
st.close()
c = sqlite3.connect(os.path.join(root_n, "resolution.db"))
with c:
    c.execute("DELETE FROM schema_meta WHERE key='legacy_events_migrated'")
c.close()
write_events(root_n, [_ev(captured_at=_OMIT, cmd="bad")])
try:
    st3 = ResolutionStore(root_n)
    err_ne = None
    ev_ne = st3.events.count()
    st3.close()
except LegacyInputError as ex:
    err_ne, ev_ne = ex, None
check("L7b events 表非空 + 标记被清 → 不触发迁移，也不校验（安全失败）",
      err_ne is None and ev_ne == 2, "err=%r ev=%s" % (str(err_ne)[:160] if err_ne else None, ev_ne))

# ===========================================================================
# L8b 多条坏记录：全部计数 + 消息最多列 5 条
# ===========================================================================
root_many = make_root(events_lines=[
    _ev(captured_at=_OMIT, cmd="bad-%d" % i) for i in range(7)
])
err_many = expect_error(root_many, "7 条坏记录")
msg_many = str(err_many) if err_many else ""
pl = getattr(err_many, "problems", [])
check("L8b 7 条坏记录 → problems 全长 7",
      len(pl) == 7 and [p[1] for p in pl] == list(range(1, 8)), "problems=%r" % (pl,))
check("L8c 消息最多列 5 条 + 给出总数 7",
      msg_many.count("  - ") == 5 and "7" in msg_many,
      "lines=%s" % msg_many.count("  - "))

for d in TMPDIRS:
    shutil.rmtree(d, ignore_errors=True)

n = sum(1 for _, ok, _ in results if ok)
print("\n===== %d/%d PASS =====" % (n, len(results)))
sys.exit(0 if n == len(results) else 1)
