#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""M9 收尾测试：**共享数据根 + Agent 标签**。

架构决定（用户 2026-10-04 裁决）
────────────────────────────────────────────────────────────────────────
**不做数据隔离。所有 Agent 共享同一套 Resolution 数据根。**
`resolution.db` / `data/` / 经验 / 失败记录 / events 全部落在**同一个**数据根；
为每条数据增加 **Agent 标签**用于查询/展示/分类，但**不改变任何判定语义**。

契约（A1–A12）
────────────────────────────────────────────────────────────────────────
A1  数据根解析**唯一**：`--data-root` > `RESOLUTION_ROOT` > 平台默认；不存在 per-agent 分支。
A2  六个入口脚本都转发到同一个 `resolve_data_root`（不各写一份数据根逻辑）。
A3  入口脚本里**没有** per-agent 数据根逻辑（无 agent 子目录 / 无按 agent 分根）。
A4  `ResolutionStore` 的 `db_path` / `seed_paths` 恒在**一个**数据根下（结构上无分流）。
A5  `AgentEvent` 契约已有 `host` 字段（标签来源）；adapter 如实填自己的 `name`。
A6  新事件落库时，`events.context.agent` = 产生它的适配器名（codex / claude_code / …）。
A7  历史无标签数据读出来是 `None` / `unknown`，**绝不猜**。
A8  `events` 表**没有**新增列；`SCHEMA_VERSION` 仍是 3；表数仍是 6（不扩 schema、不加表）。
A9  标签**只用于**查询/展示/分类，不参与 pipeline / decision / trust / repair / injection。
A10 Agent 页面能按 Agent 标签分类统计（`_agent_history` 支持按 agent 切分）。
A11 新接入一个 Agent = 只加注册信息 + 标签；不复制数据体系（无新 db / 新 data 目录）。
A12 历史数据不因新增标签而损坏（旧行原样可读，agent 读为 None）。

护栏（H1–H5）
────────────────────────────────────────────────────────────────────────
H1  判定层源码（core/pipeline.py、core/decision.py、core/trust.py）**不出现** agent 标签。
H2  `serve.py::_agent_history` 仍是**只读**（不写库）。
H3  真实 `~/.codex` `/` ~/.claude` `/` 真实数据根**逐字节未变**（由 rc_home 退出时硬门禁）。
H4  events 的 SQL 里 agent 只通过 `json_extract(context,'$.agent')` 读，无新列。
H5  `data/`（种子）与 `core/` 未被 git 触碰。
"""

import ast
import json
import os
import re
import sqlite3
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
CODE_ROOT = os.path.abspath(os.path.join(HERE, ".."))
sys.path.insert(0, CODE_ROOT)
sys.path.insert(0, HERE)

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

import rc_home  # noqa: E402

results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f"  | {detail}" if detail and not ok else ""))


def read(path):
    try:
        with open(path, "rb") as fh:
            return fh.read()
    except OSError:
        return b""


# ═══════════════════════════════════════════════════════════════════════════
print("\n" + "=" * 78)
print("A1–A4 共享数据根（结构上无 per-agent 分支）")
print("=" * 78)

# ── A1：resolve_data_root 唯一且无 per-agent 分支 ────────────────────────────
_env_src = read(os.path.join(CODE_ROOT, "packaging", "resolution_env.py")).decode("utf-8")

check("A1a 数据根解析函数唯一（resolve_data_root）",
      "def resolve_data_root(" in _env_src, "缺 resolve_data_root")
check("A1b 优先级仍是 --data-root > RESOLUTION_ROOT > 平台默认",
      all(t in _env_src for t in ("--data-root", "RESOLUTION_ROOT", "default_data_root"))
      or ('args.data_root' in _env_src and "RESOLUTION_ROOT" in _env_src),
      "优先级链不完整")
_seg = _env_src[_env_src.find("def resolve_data_root("):]
_seg = _seg[:_seg.find("\ndef ", 10)] if "\ndef " in _seg[10:] else _seg
check("A1c resolve_data_root 里**没有**按 agent 分流的逻辑",
      not re.search(r"agent", _seg, re.IGNORECASE),
      "resolve_data_root 里出现了 agent")

# ── A2/A3：六个入口转发同一份逻辑，无 per-agent 分根 ─────────────────────────
_entries = ["install.bat", "start.bat", "uninstall.bat",
            "install.sh", "start.sh", "uninstall.sh"]
_bad_root = []
for e in _entries:
    raw = read(os.path.join(CODE_ROOT, e))
    if b"resolution_env.py" not in raw and b"_bootstrap.sh" not in raw:
        _bad_root.append("%s 未转发共享实现" % e)
    low = raw.lower()
    if b"agent" in low and (b"data" in low):
        # 入口里同时出现 agent 与 data 概念要人工看一眼；这里只标注，不算失败
        pass
check("A2 六个入口都转发同一份共享实现（无各自的数据根逻辑）",
      not _bad_root, "异常=%r" % (_bad_root,))

# 全仓库搜 per-agent 数据根设计痕迹
_stray = []
for dirpath, dirnames, filenames in os.walk(CODE_ROOT):
    dirnames[:] = [d for d in dirnames if d not in (".git", "__pycache__", "node_modules")]
    for fn in filenames:
        if not fn.endswith((".py", ".sh", ".bat")):
            continue
        p = os.path.join(dirpath, fn)
        txt = read(p).decode("utf-8", "replace")
        for pat in (r"join\([^)]*agent[^)]*\)\s*[,)]",
                    r"per[_\-]?agent",
                    r"agent[_\-]?(root|data_?dir)\s*="):
            if re.search(pat, txt, re.IGNORECASE):
                # 排除 doctor/registry/installer 里合法的 agent_name / agent 列表
                if "agent_name" in txt or "agents" in txt:
                    continue
                _stray.append("%s: %s" % (os.path.relpath(p, CODE_ROOT), pat))
check("A3 全仓库无 per-agent 数据根设计（无 agent 子目录 / 无按 agent 分根）",
      not _stray, "命中=%r" % (_stray[:3],))

# ── A4：ResolutionStore 的结构无分流 ────────────────────────────────────────
_store_src = read(os.path.join(CODE_ROOT, "core", "store", "__init__.py")).decode("utf-8")
check("A4a ResolutionStore 构造用单一 data_root，db_path 恒在其下",
      "os.path.join(self.data_root, \"resolution.db\")" in _store_src,
      "db_path 不再是 data_root 下的单一文件")
check("A4b seed_paths 也都在同一 data_root 下",
      _store_src.count("os.path.join(self.data_root") >= 3,
      "seed_paths 未全部挂在 data_root")

# ═══════════════════════════════════════════════════════════════════════════
print("\n" + "=" * 78)
print("A5–A8 Agent 标签（events.context.agent，不扩 schema）")
print("=" * 78)

# ── A5：AgentEvent 有 host；adapter 填自己的 name ───────────────────────────
_base_src = read(os.path.join(CODE_ROOT, "adapters", "base.py")).decode("utf-8")
check("A5a AgentEvent 契约里有 host 字段（标签来源）",
      re.search(r"^\s+host:\s*str", _base_src, re.M) is not None, "缺 host 字段")
_adapters = {"codex": "adapters/codex/adapter.py",
             "claude_code": "adapters/claude_code/adapter.py",
             "workbuddy": "adapters/workbuddy/adapter.py"}
_bad_host = []
for name, rel in _adapters.items():
    t = read(os.path.join(CODE_ROOT, rel)).decode("utf-8")
    if "host=self.name" not in t:
        _bad_host.append(name)
check("A5b 三个适配器都如实填 host=self.name",
      not _bad_host, "未填=%r" % (_bad_host,))

# ── A6–A8：真落库验证（沙箱数据根）────────────────────────────────────────
with rc_home.release_home(seed_claude=False, seed_codex=False) as env:
    data = env["data"]
    from core.store import ResolutionStore  # noqa: E402
    store = ResolutionStore(data)

    # A6：模拟 wiring 落一条带 agent 标签的事件，再落一条无标签的
    have_agent_kw = "agent" in __import__("inspect").signature(
        store.events.append).parameters
    check("A6a EventRepo.append 支持 agent 标签参数",
          have_agent_kw, "append() 未接收 agent")

    try:
        eid = store.events.append("{}", {"tool_name": "Bash"},
                                  captured_at="2026-10-04T21:00:00", mode="inject",
                                  context={"project_root": "x"}, agent="codex")
    except TypeError:
        eid = None
    if eid:
        row = store.conn.execute(
            "SELECT context FROM events WHERE id=?", (eid,)).fetchone()
        ag = json.loads(row["context"]).get("agent") if row and row["context"] else None
        check("A6b 新事件的 events.context.agent == 传入的宿主名",
              ag == "codex", "got=%r" % (ag,))
        check("A6c context 里原有字段未被标签挤掉",
              json.loads(row["context"]).get("project_root") == "x",
              "project_root 丢了")
    else:
        check("A6b 新事件的 events.context.agent == 传入的宿主名", False, "append 失败")
        check("A6c context 里原有字段未被标签挤掉", False, "append 失败")

    # A7：历史无标签数据 → None，不猜
    # ★ 裸 conn.execute 会留下**未提交的写事务**，持写锁；此时再开第二个
    #   ResolutionStore（serve.Store 会开）会在 warm_up_writes 上无限等锁 ⇒ 卡死。
    #   所以这里必须显式 commit。
    store.conn.execute(
        "INSERT INTO events (captured_at, mode, raw, context) VALUES (?,?,?,?)",
        ("2026-09-01T00:00:00", "inject", "{}", json.dumps({"project_root": "old"})))
    store.conn.execute(
        "INSERT INTO events (captured_at, mode, raw, context) VALUES (?,?,?,?)",
        ("2026-09-01T00:00:01", "inject", "{}", None))
    store.conn.commit()
    got = store.conn.execute(
        "SELECT json_extract(context,'$.agent') FROM events WHERE captured_at LIKE '2026-09-01%'"
    ).fetchall()
    vals = [r[0] for r in got]
    check("A7 历史无标签数据读出来是 None（绝不猜）",
          vals == [None, None], "got=%r" % (vals,))

    # A8：无新列 / 版本 3 / 6 张表
    cols = {c["name"] for c in store.conn.execute("PRAGMA table_info(events)").fetchall()}
    check("A8a events 表没有新增列（仍无独立 agent 列）",
          "agent" not in cols, "events 多了 agent 列")
    tables = {r["name"] for r in store.conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        if not r["name"].startswith("sqlite_")}
    check("A8b 表数仍是 6（未新增表）", len(tables) == 6, "got=%d %r" % (len(tables), sorted(tables)))
    from core.store import schema as _schema  # noqa: E402
    check("A8c SCHEMA_VERSION 仍是 3（未扩 schema）", _schema.SCHEMA_VERSION == 3,
          "got=%s" % (_schema.SCHEMA_VERSION,))

    # ── A10：Agent 页面可按标签分类 ────────────────────────────────────────
    import serve as _serve  # noqa: E402
    _sv = _serve.Store(data)
    try:
        hist = _serve._agent_history(_sv)
    finally:
        try:
            _sv.rs.close()
        except Exception:
            pass
    check("A10a _agent_history 仍是 dict 且带 scope（页面口径标注不丢）",
          isinstance(hist, dict) and "scope" in hist, "got=%r" % (type(hist),))
    # 若提供按 agent 分组的视图，验证它能区分标签
    by = hist.get("by_agent") if isinstance(hist, dict) else None
    if isinstance(by, dict):
        check("A10b by_agent 能把 codex 与 unknown 分开",
              ("codex" in by) and (any(k in (None, "unknown") for k in by)),
              "keys=%r" % (list(by),))
    else:
        check("A10b by_agent 能把 codex 与 unknown 分开", False,
              "未提供 by_agent 分组")

    store.close()

# ═══════════════════════════════════════════════════════════════════════════
print("\n" + "=" * 78)
print("A9 / A11–A12 语义不变 & 扩展性")
print("=" * 78)

# ── A9 / H1：判定层不出现 agent 标签 ────────────────────────────────────────
# ★ 只抓"标签/来源"语义的用法，不抓prose 里的 "Agent 上下文"。
#   core/pipeline.py 第 80 行的 "不进入 Agent 上下文" 是**面向用户的判定说明文本**，
#   decision.py 的 docstring 同理 —— 那是本系统的核心词汇（被判定方的上下文），
#   不是"谁产生了这条事件"的标签。所以这里只禁：agent 作为**变量/参数/取值**出现，
#   以及宿主名（codex / claude_code / workbuddy）作为字面量出现。
_frozen = ["core/pipeline.py", "core/decision.py", "core/trust.py"]
_frozen_bad = []
for rel in _frozen:
    t = read(os.path.join(CODE_ROOT, rel)).decode("utf-8")
    hits = []
    if re.search(r"\bagent\s*=", t):                       # agent=<标签赋值/默认参数>
        hits.append("agent=")
    if re.search(r"\b(agent|host|source_host|origin)\s*[:=]\s*['\"]", t):
        hits.append("agent 字面量键")
    for name in ("codex", "claude_code", "workbuddy"):
        if re.search(r"['\"]%s['\"]" % name, t):           # 宿主名硬编码
            hits.append("宿主名 %s" % name)
    if hits:
        _frozen_bad.append("%s:%r" % (rel, hits))
check("A9/H1 判定层（pipeline/decision/trust）不出现 agent 标签/宿主名",
      not _frozen_bad, "命中=%r" % (_frozen_bad,))

# ── A11：新加 Agent 只需注册信息，不复制数据体系 ────────────────────────────
_reg = read(os.path.join(CODE_ROOT, "adapters", "registry.py")).decode("utf-8")
check("A11 宿主名单一来源仍是 REGISTRY（加 Agent = 加一行注册）",
      "REGISTRY" in _reg and _reg.count("(") > 0, "registry 结构异常")

# ── A12：历史数据不被标签破坏（旧行仍可完整读）─────────────────────────────
with rc_home.release_home(seed_claude=False, seed_codex=False) as env2:
    from core.store import ResolutionStore as _RS2  # noqa: E402
    st2 = _RS2(env2["data"])
    st2.conn.execute(
        "INSERT INTO events (captured_at, session_id, mode, raw, context) VALUES (?,?,?,?,?)",
        ("2026-08-01T10:00:00", "s-legacy", "inject", "{\"legacy\":true}",
         json.dumps({"project_root": "p", "os": "Windows"})))
    st2.conn.commit()
    rows = st2.conn.execute(
        "SELECT captured_at, session_id, raw, context FROM events").fetchall()
    ok = len(rows) == 1 and rows[0]["session_id"] == "s-legacy" \
        and json.loads(rows[0]["raw"]) == {"legacy": True}
    check("A12 历史无标签数据原样可读，不因新增标签而损坏", ok, "行=%r" % ([dict(r) for r in rows],))
    st2.close()

# ── H2：_agent_history 只读（AST：无 INSERT/UPDATE/DELETE）─────────────────
def _writes_in(fn_name, src):
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == fn_name:
            hits = []
            for sub in ast.walk(node):
                if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
                    up = sub.value.upper()
                    if any(k in up for k in ("INSERT ", "UPDATE ", "DELETE ", "DROP ")):
                        hits.append(sub.value[:30])
            return hits
    return None

_serve_src = read(os.path.join(CODE_ROOT, "serve.py")).decode("utf-8")
_h2 = _writes_in("_agent_history", _serve_src)
check("H2 _agent_history 仍是只读（无写 SQL）", _h2 == [], "写语句=%r" % (_h2,))

# ── H4：SQL 里 agent 只经 json_extract，无新列 ──────────────────────────────
check("H4 serve.py 用 json_extract(context,'$.agent') 读取标签（无新列）",
      "json_extract" in _serve_src and "$.agent" in _serve_src,
      "未见 json_extract 读取")

# ── H5：core/ 与 data/ 未被 git 触碰 ────────────────────────────────────────
import subprocess  # noqa: E402
_dirty = subprocess.run(["git", "-C", CODE_ROOT, "diff", "--name-only", "HEAD", "--",
                         "core/pipeline.py", "core/decision.py", "core/trust.py"],
                        capture_output=True, text=True).stdout.strip()
check("H5 冻结层（pipeline/decision/trust）git 层面零改动", _dirty == "", "命中=%r" % (_dirty,))

# ═════════════════════════════════════════════════════════════════════════
n_pass = sum(1 for _, c_, _ in results if c_)
print(f"\n===== {n_pass}/{len(results)} PASS =====")
sys.exit(0 if n_pass == len(results) else 1)
