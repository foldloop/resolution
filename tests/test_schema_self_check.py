#!/usr/bin/env python3
"""M7 Step 3 · 结构自检（Schema Self-Check）—— **失败测试**。

范围：只做"版本号 vs 实际结构"的检查与**可安全自动补齐**的修复。
**不扩 schema 版本**（`SCHEMA_VERSION` 必须仍是 3）、不碰 matcher / Decision / Executor /
Confirmation / Learning。

────────────────────────────────────────────────────────────────────────
四项定案（用户 2026-10-02 拍板）
────────────────────────────────────────────────────────────────────────
D1  "期望结构"由 `DDL_BY_VERSION` **重放**生成（不是手写清单）⇒ 永不与迁移分叉。
D2  **分档**：缺列 / 缺索引 → 自动补（幂等、纯加法）；缺表 / 版本异常 → **只报不修**
    （自动建表会掩盖"数据已经丢了"这个事实）。
D3  版本号：`999`（未来）→ **拒绝打开**并说清"库来自更新的版本"；
    `0` / `-1` / 缺行 → 视为**未初始化**，走正常建库；`abc` → 报"**版本号损坏**"
    （**不是**"数据层不可用"）。
D4  Hook 挂**轻量**自检：**只记录、不阻断**；`status` 与 Web 显示 `drift`。

────────────────────────────────────────────────────────────────────────
本测试要求的最小契约
────────────────────────────────────────────────────────────────────────
C1 `core.store.schema.expected_structure()` → `{表: {"columns": {列: 类型}, "indexes": [...]}}`，
   且**必须由 DDL 重放派生**（断言方式：临时改 `DDL_BY_VERSION` 后期望结构随之变化）。
C2 `ResolutionStore.self_check()` → 只读 dict，含
   `ok / version{state,declared,expected} / missing_tables / missing_columns / missing_indexes`。
C3 `self_check()` **只读**（调用前后 db 文件 sha256 不变）。
C4 `ResolutionStore.structure_repairs` 记录"这次自动补了什么"。
C5 版本号异常走**专用错误类型**（不是通用 `StoreError`/裸 Traceback），文案可区分三类。
C6 CLI `status`（文本与 `--json`）与 `serve.overview()` 必须暴露 drift。
C7 Hook 在漂移库上**仍 rc=0**（fail-open 不变），且日志里有 `stage=schema_drift`。

────────────────────────────────────────────────────────────────────────
期望（`31a3086` 上）：红灯 12 条 / 绿灯护栏 6 条
────────────────────────────────────────────────────────────────────────
"""

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
CODE_ROOT = os.path.abspath(os.path.join(HERE, ".."))
PY = sys.executable
sys.path.insert(0, CODE_ROOT)

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

from core.store import ResolutionStore                    # noqa: E402
from core.store import schema as schema_mod               # noqa: E402

results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f"  | {detail}" if detail and not ok else ""))


def make_root(with_init=True):
    tmp = tempfile.mkdtemp(prefix="rslv-selfcheck-")
    shutil.copytree(os.path.join(CODE_ROOT, "data"), os.path.join(tmp, "data"))
    if with_init:
        # ★ 必须用 root= 关键字：run_cli 的第一个 *args 是子命令，直接传位置参数
        #   会让临时目录被当成 init 的额外参数，而数据根仍指向**真实仓库**。
        run_cli("init", root=tmp)
    return tmp


def run_cli(*args, root=None):
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env.pop("NODE_OPTIONS", None)
    if root:
        env["RESOLUTION_ROOT"] = os.path.abspath(root)
    p = subprocess.run([PY, os.path.join(CODE_ROOT, "cli.py")] + list(args),
                       cwd=CODE_ROOT, env=env,
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return p.returncode, p.stdout.decode("utf-8", "replace"), p.stderr.decode("utf-8", "replace")


def run_hook(root, payload=None):
    env = dict(os.environ)
    env["RESOLUTION_ROOT"] = os.path.abspath(root)
    env["PYTHONIOENCODING"] = "utf-8"
    env.pop("NODE_OPTIONS", None)
    ev = payload or json.dumps({
        "hook_event_name": "PostToolUse", "tool_name": "Bash",
        "tool_input": {"command": "python app.py"},
        "tool_response": "ModuleNotFoundError: No module named 'requests'",
        "cwd": "."}, ensure_ascii=False)
    p = subprocess.run([PY, os.path.join(CODE_ROOT, "adapters", "codex", "hook.py"), "inject"],
                       cwd=CODE_ROOT, env=env, input=ev.encode("utf-8"),
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return p.returncode, p.stdout.decode("utf-8", "replace"), p.stderr.decode("utf-8", "replace")


def db_of(root):
    return os.path.join(root, "resolution.db")


def sql(root, stmt, *bindings):
    """在数据根的库上执行一条 SQL（可带绑定参数），提交。"""
    c = sqlite3.connect(db_of(root))
    try:
        c.execute(stmt, bindings) if bindings else c.execute(stmt)
        c.commit()
    finally:
        c.close()


def cols_of(root, table):
    c = sqlite3.connect(db_of(root))
    try:
        return {r[1] for r in c.execute("PRAGMA table_info(%s)" % table)}
    finally:
        c.close()


def idxs_of(root, table):
    c = sqlite3.connect(db_of(root))
    try:
        return {r[1] for r in c.execute("PRAGMA index_list(%s)" % table)}
    finally:
        c.close()


def sha(path):
    return hashlib.sha256(open(path, "rb").read()).hexdigest()


def has_drift_word(text):
    return ("DRIFT" in text) or ("结构自检" in text)


# ═══════════════════════════════════════════════════════════════════
# 组 0 · 期望结构由 DDL 重放派生（D1）
# ═══════════════════════════════════════════════════════════════════
print("== 组 0 · 期望结构由 DDL_BY_VERSION 重放派生 ==")
exp = None
try:
    exp = schema_mod.expected_structure()
except Exception as e:
    print(f"  （schema.expected_structure 尚不存在：{type(e).__name__}: {e}）")

check("S1 expected_structure() 给出 6 表 + 每表列 + 索引，且与真实新建库一致",
      isinstance(exp, dict) and set(exp) == {
          "schema_meta", "experiences", "failures", "events",
          "repair_attempts", "repair_results"}
      and all("columns" in v and "indexes" in v for v in exp.values())
      and "context" in (exp or {}).get("events", {}).get("columns", {}),
      f"tables={sorted(exp) if isinstance(exp, dict) else exp}")

# 证明"重放"而非"手写清单"：临时给 v1 DDL 加一列，期望结构必须跟着变
replay_ok = None
try:
    before = set(schema_mod.expected_structure()["events"]["columns"])
    schema_mod.DDL_BY_VERSION[1].append("ALTER TABLE events ADD COLUMN replay_probe TEXT")
    schema_mod.expected_structure(refresh=True)
    after = set(schema_mod.expected_structure()["events"]["columns"])
    replay_ok = ("replay_probe" in after) and ("replay_probe" not in before)
except Exception as e:
    replay_ok = "error: %s: %s" % (type(e).__name__, str(e)[:80])
finally:
    if isinstance(replay_ok, bool) and replay_ok and \
            "ALTER TABLE events ADD COLUMN replay_probe TEXT" in schema_mod.DDL_BY_VERSION[1]:
        schema_mod.DDL_BY_VERSION[1].remove(
            "ALTER TABLE events ADD COLUMN replay_probe TEXT")
        try:
            schema_mod.expected_structure(refresh=True)
        except Exception:
            pass
check("S2 期望结构确由 DDL 重放派生（改 DDL ⇒ 期望结构随之变化，不是手写清单）",
      replay_ok is True, f"replay_ok={replay_ok}")
print()

# ═══════════════════════════════════════════════════════════════════
# 组 1 · self_check 基本契约
# ═══════════════════════════════════════════════════════════════════
print("== 组 1 · self_check 契约 ==")
root = make_root()
st = ResolutionStore(root)
sc = None
try:
    sc = st.self_check()
except Exception as e:
    print(f"  （ResolutionStore.self_check 尚不存在：{type(e).__name__}: {e}）")
check("S3 健康库 self_check() → ok=True 且无任何缺失项",
      isinstance(sc, dict) and sc.get("ok") is True
      and not sc.get("missing_tables") and not sc.get("missing_columns")
      and not sc.get("missing_indexes"),
      f"sc={sc}")
check("S4 self_check() 含 version 子结构（state/declared/expected）",
      isinstance(sc, dict) and isinstance(sc.get("version"), dict)
      and {"state", "declared", "expected"} <= set(sc["version"]),
      f"version={None if not isinstance(sc, dict) else sc.get('version')}")
check("S5 健康库的 version.state == 'ok'（既不是 future 也不是 uninitialized）",
      isinstance(sc, dict) and (sc.get("version") or {}).get("state") == "ok",
      f"state={None if not isinstance(sc, dict) else (sc.get('version') or {}).get('state')}")
before_sha = sha(db_of(root))
try:
    st.self_check()
except Exception:
    pass
after_sha = sha(db_of(root))
st.close()
check("S6 self_check() 是**只读**的（调用前后 db 文件 sha256 不变）",
      before_sha == after_sha, f"{before_sha[:12]} → {after_sha[:12]}")
print()

# ═══════════════════════════════════════════════════════════════════
# 组 2 · 缺列 / 缺索引 → 自动补（D2 上半）
# ═══════════════════════════════════════════════════════════════════
print("== 组 2 · 缺列 / 缺索引 自动补 ==")
root = make_root()
sql(root, "ALTER TABLE events DROP COLUMN context")
check("S7 前置：events.context 已被删掉", "context" not in cols_of(root, "events"),
      f"cols={sorted(cols_of(root, 'events'))}")
st = ResolutionStore(root)
fixed = list(getattr(st, "structure_repairs", []) or [])
try:
    sc2 = st.self_check()
except Exception as e:
    sc2 = {"error": "%s: %s" % (type(e).__name__, e)}
st.close()
check("S8 缺列被**自动补齐**（关掉 P2-2：不再只看版本号）",
      "context" in cols_of(root, "events"), f"cols={sorted(cols_of(root, 'events'))}")
check("S9 自动补了什么被记录（structure_repairs 含 events.context）",
      any("context" in str(x) for x in fixed), f"repairs={fixed}")
check("S10 补齐后 self_check() → ok=True", isinstance(sc2, dict) and sc2.get("ok") is True,
      f"sc={sc2}")

root = make_root()
sql(root, "DROP INDEX IF EXISTS uq_pending_attempt_per_plan")
check("S11 前置：唯一索引已被删掉",
      "uq_pending_attempt_per_plan" not in idxs_of(root, "repair_attempts"))
st = ResolutionStore(root)
fixed2 = list(getattr(st, "structure_repairs", []) or [])
try:
    sc3 = st.self_check()
except Exception as e:
    sc3 = {"error": "%s: %s" % (type(e).__name__, e)}
st.close()
check("S12 缺索引被**自动补齐**（并发兜底恢复）",
      "uq_pending_attempt_per_plan" in idxs_of(root, "repair_attempts"),
      f"idx={sorted(idxs_of(root, 'repair_attempts'))}")
check("S13 补齐后 self_check() → ok=True（索引也在检查范围内）",
      isinstance(sc3, dict) and sc3.get("ok") is True, f"sc={sc3}")

# 补不了的（NOT NULL 列）必须**如实上报**而不是崩
root = make_root()
sql(root, "ALTER TABLE experiences DROP COLUMN title")
opened = None
try:
    st = ResolutionStore(root)
    opened = st.self_check()
    st.close()
except Exception as e:
    opened = {"error": "%s: %s" % (type(e).__name__, e)}
check("S14 补不了的 NOT NULL 缺列：打开不崩，且如实报 missing_columns",
      isinstance(opened, dict) and not opened.get("error")
      and "title" in (opened.get("missing_columns") or {}).get("experiences", []),
      f"opened={opened}")
print()

# ═══════════════════════════════════════════════════════════════════
# 组 3 · 缺表 / 版本异常 → 只报不修（D2 下半 + D3）
# ═══════════════════════════════════════════════════════════════════
print("== 组 3 · 缺表 / 版本异常 只报不修 ==")
root = make_root()
sql(root, "DROP TABLE events")
st = ResolutionStore(root)
try:
    sc4 = st.self_check()
except Exception as e:
    sc4 = {"error": "%s: %s" % (type(e).__name__, e)}
st.close()
c = sqlite3.connect(db_of(root))
have_events = bool(c.execute(
    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='events'").fetchone())
c.close()
check("S15 缺表**不被自动重建**（只报不修：不掩盖数据已丢）",
      have_events is False and isinstance(sc4, dict)
      and "events" in (sc4.get("missing_tables") or []),
      f"have_events={have_events} missing={None if not isinstance(sc4, dict) else sc4.get('missing_tables')}")

for raw, label, must_contain, must_not in (
    ("999", "未来版本", "更新的版本", "数据层不可用"),
    ("abc", "版本号损坏", "版本号", "数据层不可用"),
):
    r = make_root()
    sql(r, "UPDATE schema_meta SET value=? WHERE key='schema_version'", raw)
    rc, so, se = run_cli("status", root=r)
    err = (se + so)
    check("S16 schema_version=%r（%s）→ 拒绝打开且文案准确" % (raw, label),
          rc != 0 and must_contain in err and must_not not in err,
          f"rc={rc} out={err.strip()[:140]!r}")

for raw, label in (("0", "0"), ("-1", "-1"), (None, "缺行")):
    r = make_root()
    if raw is None:
        sql(r, "DELETE FROM schema_meta WHERE key='schema_version'")
    else:
        sql(r, "UPDATE schema_meta SET value=? WHERE key='schema_version'", raw)
    rc, so, se = run_cli("status", root=r)
    ok = False
    detail = ""
    try:
        st = ResolutionStore(r)
        sc17 = st.self_check()
        have = {t["name"] for t in
                st.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        st.close()
        ok = sc17.get("ok") is True and len(have & {
            "schema_meta", "experiences", "failures", "events",
            "repair_attempts", "repair_results"}) == 6
        detail = "ok=%s tables=%d" % (sc17.get("ok"), len(have))
    except Exception as e:
        detail = "%s: %s" % (type(e).__name__, str(e)[:60])
    # ★ 版本号 `0 / -1 / 缺行` 是**瞬时输入状态**：`apply()` 会按全新安装跑完并把它规范成 3，
    #   所以可观测的终态是 `ok`。D3 真正要求的是"能打开 + 按全新安装建库 + status rc=0"。
    check("S17 schema_version=%s → 视为**未初始化**：能打开、走全新安装建库、status rc=0" % label,
          rc == 0 and ok, f"rc={rc} {detail} err={se.strip()[:80]!r}")
print()

# ═══════════════════════════════════════════════════════════════════
# 组 4 · drift 暴露面（D4 后半：status / Web / Hook）
# ═══════════════════════════════════════════════════════════════════
print("== 组 4 · drift 暴露面 ==")
root = make_root()
sql(root, "DROP TABLE events")
rc, so, se = run_cli("status", root=root)
check("S18 cli status 文本显式报 DRIFT（不静默）", has_drift_word(so + se),
      f"stdout={so.strip()[:160]!r}")
rc, so, se = run_cli("status", "--json", root=root)
drift_json = None
try:
    drift_json = (json.loads(so).get("storage") or {}).get("drift")
except Exception:
    pass
check("S19 cli status --json 的 storage.drift 暴露缺失表",
      isinstance(drift_json, dict) and "events" in (drift_json.get("missing_tables") or []),
      f"drift={drift_json}")

root = make_root()
sql(root, "DROP TABLE events")
ov_warnings = None
try:
    import serve
    # 正确用法：Store 适配器自己开库，overview() 是它的方法（不要用 __new__ 造半初始化对象）
    ov_warnings = (serve.Store(root).overview() or {}).get("warnings")
except Exception as e:
    ov_warnings = "error: %s: %s" % (type(e).__name__, str(e)[:80])
check("S20 serve.overview() 的 warnings 里出现 drift（复用现成告警通道）",
      isinstance(ov_warnings, list) and any("drift" in json.dumps(w, ensure_ascii=False).lower()
                                             or "结构" in json.dumps(w, ensure_ascii=False)
                                             for w in ov_warnings),
      f"warnings={ov_warnings}")

root = make_root()
sql(root, "DROP TABLE events")
rc, so, se = run_hook(root)
drift_logged = False
logp = os.path.join(root, "runtime", "hook.log")
if os.path.exists(logp):
    for ln in open(logp, encoding="utf-8"):
        try:
            if json.loads(ln).get("stage") == "schema_drift":
                drift_logged = True
        except Exception:
            pass
check("S21 Hook 在漂移库上**仍 rc=0**（fail-open 不阻断）", rc == 0,
      f"rc={rc} stderr={se.strip()[:120]!r}")
check("S22 Hook 把漂移**记进日志**（stage=schema_drift），只记录不阻断", drift_logged,
      "runtime/hook.log 里没有 stage=schema_drift")
print()

# ═══════════════════════════════════════════════════════════════════
# 组 5 · 护栏（当前应为绿，实现后必须仍绿）
# ═══════════════════════════════════════════════════════════════════
print("== 组 5 · 护栏 ==")
check("S23 SCHEMA_VERSION 仍是 3（**不扩 schema 版本**）",
      schema_mod.SCHEMA_VERSION == 3, f"= {schema_mod.SCHEMA_VERSION}")

# 漂移不得影响判定：同一事件在健康库与缺 events 表的库上，pipeline 判定必须一致
def decision_of(root):
    run_hook(root)
    out = {}
    p = os.path.join(root, "runtime", "hook.log")
    if os.path.exists(p):
        for ln in open(p, encoding="utf-8"):
            try:
                o = json.loads(ln)
            except Exception:
                continue
            if o.get("kind") == "pipeline":
                out = {"decision": o.get("decision"),
                       "reason_codes": sorted(o.get("reason_codes") or []),
                       "experience_id": o.get("experience_id")}
    return out

r_healthy = make_root()
d_healthy = decision_of(r_healthy)
r_drift = make_root()
sql(r_drift, "DROP TABLE events")
d_drift = decision_of(r_drift)
check("S24 漂移**不改变判定**：健康库与缺表库的 decision/reason_codes 逐项相同",
      bool(d_healthy) and d_healthy == d_drift, f"健康={d_healthy} 漂移={d_drift}")

r_init = make_root(with_init=False)
rc, so, se = run_cli("init", root=r_init)
ok_fresh = False
try:
    st = ResolutionStore(r_init)
    try:
        ok_fresh = st.self_check().get("ok") is True
    except Exception:
        ok_fresh = False
    st.close()
except Exception:
    pass
check("S25 全新安装（无 db 文件）仍然建库成功且 self_check ok",
      rc == 0 and ok_fresh, f"rc={rc} ok={ok_fresh} err={se.strip()[:120]!r}")
print()

# ═══════════════════════════════════════════════════════════════════
# 汇总
# ═══════════════════════════════════════════════════════════════════
n_pass = sum(1 for _, c, _ in results if c)
CONTRACT = {"S1", "S2", "S3", "S4", "S5", "S6", "S8", "S9", "S10", "S12", "S13",
            "S14", "S15", "S16", "S17", "S18", "S19", "S20", "S21", "S22", "S25"}
GUARDS = {"S7", "S11", "S23", "S24"}
implemented = hasattr(schema_mod, "expected_structure")
print("阶段判定：%s" % ("实现后" if implemented else "实现前（红阶段）"))
print("契约 %d 条未实现：%s"
      % (len(CONTRACT), [n for n, ok, _ in results if n.split()[0] in CONTRACT and not ok] or "无"))
print("护栏被破坏：%s"
      % ([n for n, ok, _ in results if n.split()[0] in GUARDS and not ok] or "无"))
print(f"\n===== {n_pass}/{len(results)} PASS =====")
sys.exit(0 if n_pass == len(results) else 1)
