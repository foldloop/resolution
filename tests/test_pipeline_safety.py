#!/usr/bin/env python3
"""Step 5B 测试（二）：Context 边界、降级、并发、全链路泄漏与项目级搜索（E、I、J、H、L）。

唯一测试 secret 在源码中以拼接方式构造，**字面量不出现在任何文件中**，
这样 L 的"全项目搜索 0 命中"才有意义。
"""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading

HERE = os.path.dirname(os.path.abspath(__file__))
CODE_ROOT = os.path.abspath(os.path.join(HERE, ".."))
PY = sys.executable
sys.path.insert(0, CODE_ROOT)

import core.context as ctxmod  # noqa: E402
from core.context import collect_context, ALLOWED_ENV_KEYS  # noqa: E402
from core.redaction import redact_value, redact_string  # noqa: E402
from core.store import ResolutionStore  # noqa: E402

# 拼接构造：文件里不出现完整字面量
SECRET = "RESOLUTION" + "_" + "TEST_" + "SECRET" + "_" + "9f83a1"

results = []


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f"  | {detail}" if detail and not ok else ""))


def make_root(with_seed=True):
    tmp = tempfile.mkdtemp(prefix="rslv-5b-")
    os.makedirs(os.path.join(tmp, "data", "experiences"), exist_ok=True)
    if with_seed:
        shutil.copy(os.path.join(CODE_ROOT, "data", "experiences", "builtin.jsonl"),
                    os.path.join(tmp, "data", "experiences", "builtin.jsonl"))
    os.makedirs(os.path.join(tmp, "runtime"), exist_ok=True)
    return tmp


def scan_tree(root, needle):
    """递归扫描目录中所有可读文本文件，返回命中文件列表。"""
    hits = []
    for dirpath, _dirs, files in os.walk(root):
        for fn in files:
            p = os.path.join(dirpath, fn)
            try:
                with open(p, "rb") as f:
                    blob = f.read()
            except OSError:
                continue
            for enc in ("utf-8", "utf-16", "latin-1"):
                try:
                    if needle in blob.decode(enc, errors="ignore"):
                        hits.append(p)
                        break
                except Exception:
                    continue
    return hits


# ============================================================ E. 环境变量边界
tmp_e = make_root()
ctx = collect_context(cwd=tmp_e, cache_path=os.path.join(tmp_e, "runtime", "ctx.json"))
check("E1 context 不包含整张环境变量表",
      not any(k in ctx for k in ("environ", "env", "environment", "PATH", "path")),
      f"keys={sorted(ctx.keys())}")
check("E2 只保存 allowlist 键的布尔派生信息",
      all(f"{k.lower()}_set" in ctx for k in ALLOWED_ENV_KEYS)
      and all(isinstance(ctx[f"{k.lower()}_set"], bool) for k in ALLOWED_ENV_KEYS),
      f"keys={sorted(ctx.keys())}")
check("E3 context 中不出现系统 PATH 的值",
      all((os.environ.get("PATH") or "x") not in json.dumps(ctx, ensure_ascii=False) for _ in [0]))
check("E4 必需的 runtime metadata 字段齐备",
      all(k in ctx for k in ("project_root", "git_root", "shell", "python_version",
                             "node_version", "npm_version", "os", "collected_at")))
check("E5 context 自身过脱敏后无变化（纵深防御无损）", redact_value(ctx) == ctx)
shutil.rmtree(tmp_e, ignore_errors=True)

# ============================================================ I. Context 降级
orig_subprocess_run = ctxmod.subprocess.run
orig_platform_system = ctxmod.platform.system
orig_platform_release = ctxmod.platform.release
try:
    def boom(*a, **k):
        raise RuntimeError("probe failed")

    ctxmod.subprocess.run = boom
    ctxmod.platform.system = boom
    ctxmod.platform.release = boom
    tmp_i = make_root()
    degraded = collect_context(cwd=tmp_i, cache_path=None, use_cache=False)
    check("I1 所有探测失败时不抛异常",
      isinstance(degraded, dict))
    check("I2 探测失败字段降级为 None（git/node/npm/os）",
      degraded["git_root"] is None and degraded["node_version"] is None
      and degraded["npm_version"] is None and degraded["os"] is None,
      f"got { {k: degraded[k] for k in ('git_root','node_version','npm_version','os')} }")
    check("I3 存活字段仍可用（python_version / cwd / collected_at）",
      degraded["python_version"] and degraded["cwd"] and degraded["collected_at"])
    ctxmod.subprocess.run = orig_subprocess_run
    ctxmod.platform.system = orig_platform_system
    ctxmod.platform.release = orig_platform_release

    # 端到端：探测全失败时 event 仍完整走通（Context → Redaction → Fingerprint → Store）
    ev = {
        "session_id": "s-deg", "turn_id": "t1", "tool_use_id": "exec-deg",
        "hook_event_name": "PostToolUse", "tool_name": "Bash",
        "tool_input": {"command": "this-command-does-not-exist-degraded"},
        "tool_response": ("x : not recognized\r\n    + CategoryInfo : ObjectNotFound: (x:String) [], "
                          "CommandNotFoundException\r\n    + FullyQualifiedErrorId : CommandNotFoundException\r\n"),
    }
    env = {**os.environ, "RESOLUTION_ROOT": tmp_i, "PATH": ""}  # PATH 清空 → git/node/npm 全不可用
    p = subprocess.run([PY, os.path.join(CODE_ROOT, "adapters", "codex", "hook.py"), "inject"],
                       input=json.dumps(ev).encode(), capture_output=True, env=env, timeout=120)
    rs = ResolutionStore(tmp_i)
    n_ev, n_fa = rs.events.count(), rs.failures.count()
    ctx_row = rs.events.context_of(1) if n_ev else None
    rs.close()
    check("I4 降级环境下 event 未丢失（仍入库 / 指纹正常）",
          p.returncode == 0 and n_ev == 1 and n_fa == 1,
          f"rc={p.returncode} events={n_ev} failures={n_fa}")
    check("I5 降级字段以 None 形式持久化",
      isinstance(ctx_row, dict) and ctx_row.get("git_root") is None,
      f"context={json.dumps(ctx_row, ensure_ascii=False)[:160] if ctx_row else None}")
    shutil.rmtree(tmp_i, ignore_errors=True)
finally:
    ctxmod.subprocess.run = orig_subprocess_run
    ctxmod.platform.system = orig_platform_system
    ctxmod.platform.release = orig_platform_release

# ============================================================ J. 并发写入
tmp_j = make_root()
rs_j = ResolutionStore(tmp_j)
base_count = rs_j.events.count()
rs_j.close()

N = 12
errors = []


def worker(i):
    try:
        st = ResolutionStore(tmp_j)
        raw = json.dumps({"hook_event_name": "PostToolUse", "tool_name": "Bash",
                          "session_id": f"conc-{i}", "api_key": SECRET}, ensure_ascii=False)
        safe = redact_value(json.loads(raw))
        raw_text = json.dumps(safe, ensure_ascii=False)
        for _ in range(2):  # 每人 2 条 → 共 24 条
            st.events.append(raw_text, safe, captured_at="2026-09-24T00:00:00", mode="inject")
        st.close()
    except Exception as e:
        errors.append(f"{type(e).__name__}: {e}")


threads = [threading.Thread(target=worker, args=(i,)) for i in range(N)]
for t in threads:
    t.start()
for t in threads:
    t.join(timeout=60)

rs_j = ResolutionStore(tmp_j)
final_count = rs_j.events.count()
integrity = rs_j.integrity_check()
rows = rs_j.conn.execute("SELECT raw FROM events").fetchall()
leak = [r["raw"] for r in rows if SECRET in (r["raw"] or "")]
rs_j.close()

check(f"J1 {N} 线程并发写入无异常（无 database locked）", not errors, f"errors={errors[:2]}")
check("J2 event 数量正确（无丢失）", final_count == base_count + N * 2,
      f"base={base_count} final={final_count}")
check("J3 SQLite integrity 正常", integrity == "ok", f"integrity={integrity}")
check("J4 并发写入的 secret 全部脱敏", not leak, f"泄漏 {len(leak)} 条")
shutil.rmtree(tmp_j, ignore_errors=True)

# ============================================================ H. 全链路泄漏测试
tmp_h = make_root()
hook = os.path.join(CODE_ROOT, "adapters", "codex", "hook.py")
ev_h = {
    "session_id": "leak-sess", "turn_id": "t1", "tool_use_id": "exec-leak",
    "hook_event_name": "PostToolUse", "tool_name": "Bash",
    "tool_input": {
        "command": f"deploy --token {SECRET}",
        "env": {"API_KEY": SECRET, "HOST": "example.com"},
        "args": ["--verbose", {"nested": {"deep_secret": SECRET}}],
        "url": f"https://user:{SECRET}@example.com:8443/api",
        "note": f"bare mention in text: {SECRET}",
    },
    "tool_response": (
        "ModuleNotFoundError: No module named 'requests'\n"
        f"secret={SECRET}\n"
        f"Authorization: Bearer {SECRET}\n"
        f"https://bob:{SECRET}@db.internal:5432/mydb\n"
        f"-----BEGIN RSA PRIVATE KEY-----\n{SECRET}\n-----END RSA PRIVATE KEY-----\n"
    ),
}
env_h = {**os.environ, "RESOLUTION_ROOT": tmp_h}
p1 = subprocess.run([PY, hook, "inject"], input=json.dumps(ev_h).encode(),
                    capture_output=True, env=env_h, timeout=120)
p2 = subprocess.run([PY, hook, "inject"], input=json.dumps(ev_h).encode(),
                    capture_output=True, env=env_h, timeout=120)

stdout_all = (p1.stdout + p2.stdout).decode("utf-8", errors="replace")
stderr_all = (p1.stderr + p2.stderr).decode("utf-8", errors="replace")

rs_h = ResolutionStore(tmp_h)
db_blob = []
for row in rs_h.conn.execute("SELECT * FROM events").fetchall():
    db_blob.append(" ".join(str(v) for v in tuple(row)))
for row in rs_h.conn.execute("SELECT * FROM failures").fetchall():
    db_blob.append(" ".join(str(v) for v in tuple(row)))
db_text = "\n".join(db_blob)
rs_h.close()

log_text = ""
logp = os.path.join(tmp_h, "runtime", "hook.log")
if os.path.exists(logp):
    log_text = open(logp, encoding="utf-8", errors="replace").read()

check("H1 SQLite 中不存在测试 secret", SECRET not in db_text)
check("H2 hook.log 中不存在测试 secret", SECRET not in log_text)
check("H3 hook stdout 中不存在测试 secret", SECRET not in stdout_all)
check("H4 hook stderr 中不存在测试 secret", SECRET not in stderr_all)
check("H5 数据根内所有文件都不含测试 secret",
      not scan_tree(tmp_h, SECRET), f"命中: {scan_tree(tmp_h, SECRET)}")
check("H6 指纹输入已脱敏（fingerprint 与 raw 中均不含 secret，且保留键名标记）",
      SECRET not in db_text and "<REDACTED_API_KEY>" in db_text
      and "secret=<REDACTED_SECRET>" in db_text,
      f"marker 形态不符")
check("H7 注入内容不含 secret（stdout 中的 additionalContext 亦干净）",
      SECRET not in stdout_all and len(p2.stdout) > 0)
check("H8 脱敏后仍保留诊断信息（DB 内可见异常文本）",
      "ModuleNotFoundError" in db_text and "requests" in db_text)
shutil.rmtree(tmp_h, ignore_errors=True)

# ============================================================ L. 项目级泄漏搜索
def project_scan(needle):
    hits = []
    for dirpath, dirs, files in os.walk(CODE_ROOT):
        dirs[:] = [d for d in dirs if d not in ("__pycache__", ".git")]
        for fn in files:
            p = os.path.join(dirpath, fn)
            try:
                with open(p, "rb") as f:
                    blob = f.read()
            except OSError:
                continue
            try:
                if needle in blob.decode("utf-8", errors="ignore"):
                    hits.append(os.path.relpath(p, CODE_ROOT))
            except Exception:
                continue
    return hits


hits = project_scan(SECRET)
check("L1 全项目工作目录文本搜索：0 命中", not hits, f"命中: {hits}")
check("L2 测试源码中也不存在该字面量（拼接构造）",
      SECRET not in open(os.path.abspath(__file__), encoding="utf-8").read())

n = sum(1 for _, c, _ in results if c)
print(f"\n===== {n}/{len(results)} PASS =====")
sys.exit(0 if n == len(results) else 1)
