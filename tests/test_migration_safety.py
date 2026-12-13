#!/usr/bin/env python3
"""Step 5B-R1 测试：legacy JSONL 迁移必须经过 Redaction 边界（问题 A）。

覆盖：
  M1 legacy event 中的真实 secret 不落库，诊断信息保留
  M2 legacy failure 中的真实 secret 不落库，fingerprint/信号保留
  M3 Redaction 抛异常时跳过该条（绝不写 raw fallback）
  M4 无法解析的 legacy raw 被跳过（不写 raw）
  M5 触发条件 / 幂等 / 计数语义不变
  M6 迁移走的是同一 core.redaction 实现（无逻辑复制）

唯一测试 secret 以拼接方式构造，源码中不出现完整字面量。
"""

import importlib
import json
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
CODE_ROOT = os.path.abspath(os.path.join(HERE, ".."))
sys.path.insert(0, CODE_ROOT)

import core.redaction as R  # noqa: E402
from core.store import ResolutionStore  # noqa: E402
from core.store.migrations import get_meta  # noqa: E402

SECRET = "MIGR" + "_SECRET_" + "b52e7f"
results = []


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f"  | {detail}" if detail and not ok else ""))


def make_root(with_legacy=True, legacy_event_lines=None):
    tmp = tempfile.mkdtemp(prefix="rslv-mig-")
    os.makedirs(os.path.join(tmp, "data", "experiences"), exist_ok=True)
    os.makedirs(os.path.join(tmp, "data", "events"), exist_ok=True)
    os.makedirs(os.path.join(tmp, "data", "failures"), exist_ok=True)
    shutil.copy(os.path.join(CODE_ROOT, "data", "experiences", "builtin.jsonl"),
                os.path.join(tmp, "data", "experiences", "builtin.jsonl"))
    if with_legacy:
        with open(os.path.join(tmp, "data", "failures", "failures.jsonl"), "w", encoding="utf-8") as f:
            f.write(json.dumps({
                "fingerprint": "PYTHON_DEP|requests", "failure_type": "PYTHON_DEP",
                "tool_name": "Bash", "signals": ["ModuleNotFoundError"],
                "evidence": ("ModuleNotFoundError: No module named 'requests'\n"
                             f"API_KEY={SECRET}\n"
                             f"postgres://u:{SECRET}@h:5432/db\n"
                             f"Authorization: Bearer {SECRET}\n"),
                "first_seen": "2026-09-01T00:00:00", "last_seen": "2026-09-02T00:00:00",
                "count": 3, "environment": "windows",
            }, ensure_ascii=False) + "\n")

        def _ev(cmd, extra_input=None, resp=None):
            inner = {
                "session_id": "legacy-s", "turn_id": "t1", "tool_use_id": "exec-legacy",
                "hook_event_name": "PostToolUse", "tool_name": "Bash",
                "tool_input": dict({"command": cmd}, **(extra_input or {})),
                "tool_response": resp or ("x : not recognized\r\n    + CategoryInfo : "
                                          "ObjectNotFound: (x:String) [], CommandNotFoundException\r\n"
                                          "    + FullyQualifiedErrorId : CommandNotFoundException\r\n"),
            }
            return json.dumps({"_meta": {"captured_at": "2026-09-20T10:00:00", "mode": "inject",
                                         "stdin_bytes": 10},
                               "stdin_raw": json.dumps(inner, ensure_ascii=False)},
                              ensure_ascii=False)

        lines = legacy_event_lines if legacy_event_lines is not None else [
            _ev(f"python app.py --token {SECRET}",
                extra_input={"env": {"API_KEY": SECRET}, "list": [{"deep": {"refresh_token": SECRET}}]},
                resp=("ModuleNotFoundError: No module named 'requests'\n"
                      f"API_KEY={SECRET}\nsecret={SECRET}\n"
                      f"-----BEGIN PRIVATE KEY-----\n{SECRET}\n-----END PRIVATE KEY-----\n")),
            _ev("this-command-does-not-exist-legacy"),
        ]
        with open(os.path.join(tmp, "data", "events", "fp-events.jsonl"), "w", encoding="utf-8") as f:
            for ln in lines:
                f.write(ln + "\n")
    return tmp


def db_blob(rs):
    parts = []
    for tbl in ("events", "failures"):
        for row in rs.conn.execute(f"SELECT * FROM {tbl}").fetchall():
            parts.append(" ".join(str(v) for v in tuple(row)))
    return "\n".join(parts)


# ============================================================ M1 / M2
tmp = make_root()
rs = ResolutionStore(tmp)
blob = db_blob(rs)
check("M1 legacy event 的 secret 未落库（events 全列）", SECRET not in blob,
      f"命中列: {[c for c in blob.split() if SECRET in c][:1]}")
check("M1b legacy event 的 raw 已是脱敏后 JSON（非原文）",
      all(SECRET not in (r["raw"] or "")
          for r in rs.conn.execute("SELECT raw FROM events").fetchall()))
ev1 = rs.conn.execute("SELECT raw, tool_response, mode, captured_at FROM events ORDER BY id").fetchone()
check("M1c 诊断信息保留（异常文本 + 模块名）",
      "ModuleNotFoundError" in (ev1["tool_response"] or "") and "requests" in (ev1["tool_response"] or ""))
check("M1d 结构保留（session/mode/时间戳沿用 legacy 值）",
      ev1["mode"] == "inject" and ev1["captured_at"] == "2026-09-20T10:00:00"
      and '"session_id": "legacy-s"' in (ev1["raw"] or ""))
check("M1e 六类标记齐全（键名/URL/Bearer/PEM/inline/CLI）",
      all(m in blob for m in ("<REDACTED_API_KEY>", "<REDACTED_PASSWORD>", "<REDACTED_TOKEN>",
                              "<REDACTED_PRIVATE_KEY>", "<REDACTED_SECRET>")))

frec = rs.conn.execute("SELECT * FROM failures").fetchone()
fblob = " ".join(str(v) for v in tuple(frec))
check("M2 legacy failure 的 secret 未落库", SECRET not in fblob)
check("M2b fingerprint 与信号保留（迁移不改变判定信息）",
      frec["fingerprint"] == "PYTHON_DEP|requests" and frec["failure_type"] == "PYTHON_DEP"
      and json.loads(frec["signals"]) == ["ModuleNotFoundError"])
check("M2c count / 时间戳等非敏感字段不变",
      frec["count"] == 3 and frec["first_seen"] == "2026-09-01T00:00:00"
      and frec["last_seen"] == "2026-09-02T00:00:00" and frec["environment"] == "windows")
check("M2d evidence 保留诊断、去掉凭证",
      "ModuleNotFoundError" in (frec["evidence"] or "") and SECRET not in (frec["evidence"] or ""))

# ============================================================ M5 触发条件 / 幂等 / 计数
check("M5 计数语义不变（2 events / 1 failure）",
      rs.events.count() == 2 and rs.failures.count() == 1,
      f"events={rs.events.count()} failures={rs.failures.count()}")
check("M5b meta 计数与跳过计数写入",
      get_meta(rs.conn, "legacy_events_migrated") == "2"
      and get_meta(rs.conn, "legacy_failures_migrated") == "1"
      and get_meta(rs.conn, "legacy_events_redaction_skipped") == "0"
      and get_meta(rs.conn, "legacy_failures_redaction_skipped") == "0")
rs.close()

rs2 = ResolutionStore(tmp)
check("M5c 幂等：重开不重复迁移", rs2.events.count() == 2 and rs2.failures.count() == 1)
check("M5d 幂等：重开不再改动 meta",
      get_meta(rs2.conn, "legacy_events_migrated") == "2")
rs2.close()
shutil.rmtree(tmp, ignore_errors=True)

# 触发条件：无 legacy 文件时计数为 0（不因新逻辑变化）
tmp_n = make_root(with_legacy=False)
rs_n = ResolutionStore(tmp_n)
check("M5e 无 legacy 文件 → 计数 0、事件表为空",
      rs_n.events.count() == 0 and get_meta(rs_n.conn, "legacy_events_migrated") == "0"
      and get_meta(rs_n.conn, "legacy_failures_migrated") == "0")
rs_n.close()
shutil.rmtree(tmp_n, ignore_errors=True)

# ============================================================ M4 无法解析的 raw 被跳过
tmp_u = make_root(legacy_event_lines=[
    json.dumps({"_meta": {"captured_at": "x", "mode": "inject"},
                "stdin_raw": "this is not json at all " + SECRET}, ensure_ascii=False),
    json.dumps({"_meta": {"captured_at": "y", "mode": "inject"},
                "stdin_raw": json.dumps({"tool_name": "Bash", "tool_input": {"command": "ls"}})},
               ensure_ascii=False),
])
rs_u = ResolutionStore(tmp_u)
check("M4 无法解析的 legacy raw 被跳过（未写 raw）",
      rs_u.events.count() == 1 and SECRET not in db_blob(rs_u),
      f"events={rs_u.events.count()}")
check("M4b 跳过计数可查", get_meta(rs_u.conn, "legacy_events_redaction_skipped") == "1")
rs_u.close()
shutil.rmtree(tmp_u, ignore_errors=True)

# ============================================================ M3 Redaction 异常 → 跳过，不写 raw
tmp_e = make_root()
orig = R.redact_event


def boom(_obj):
    raise RuntimeError("redaction failed")


R.redact_event = boom  # seed 通过 core.redaction 模块属性调用 → 可被替换
try:
    rs_e = ResolutionStore(tmp_e)
    leaked = db_blob(rs_e)
    check("M3 Redaction 异常：不写任何 raw fallback（events/failures 均为空）",
          rs_e.events.count() == 0 and rs_e.failures.count() == 0, 
          f"events={rs_e.events.count()} failures={rs_e.failures.count()}")
    check("M3b 库中无 secret、无原始内容", SECRET not in leaked and "ModuleNotFoundError" not in leaked)
    check("M3c 跳过计数写入（events=2, failures=1）",
          get_meta(rs_e.conn, "legacy_events_redaction_skipped") == "2"
          and get_meta(rs_e.conn, "legacy_failures_redaction_skipped") == "1")
    rs_e.close()
finally:
    R.redact_event = orig
shutil.rmtree(tmp_e, ignore_errors=True)

# ============================================================ M6 复用同一实现（无逻辑复制）
import inspect  # noqa: E402
seed_src = inspect.getsource(importlib.import_module("core.store.seed"))
check("M6 seed.py 复用 core.redaction（模块引用 + 调用 redact_event）",
      "redaction_mod.redact_event" in seed_src and "import redaction" in seed_src)
rules_in_seed = [t for t in ("_PEM_RE", "_URL_CRED_RE", "_INLINE_KV_RE", "_TOKEN_FMT_RE",
                             "re.compile", "BEGIN PRIVATE KEY") if t in seed_src]
check("M6b seed.py 未复制任何 Redaction 规则实现", not rules_in_seed, f"发现: {rules_in_seed}")

n = sum(1 for _, c, _ in results if c)
print(f"\n===== {n}/{len(results)} PASS =====")
sys.exit(0 if n == len(results) else 1)
