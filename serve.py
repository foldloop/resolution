#!/usr/bin/env python3
"""Resolution 本地管理后台（Step 4 / Step 5A）。

职责边界：
  工作端（adapters/codex/hook.py + core/）：观察、判定、注入、记录。**不依赖本文件**。
  管理端（本文件）：查看状态、管理 local experiences、查看/清理 failures、导入导出。

因此：
  浏览器关闭 → Plugin 正常；Web server 停止 → Plugin 正常。

数据（Step 5A 起）：SQLite（resolution.db）是运行时唯一事实来源。
  本文件通过 core.store.ResolutionStore 读写，**不再写任何 JSONL**；
  JSONL 只保留两个角色：builtin 经验的 Seed 输入、Import/Export 交换格式。

只用 Python 标准库。默认监听 127.0.0.1:8765（绝不 0.0.0.0）。

用法：
  python serve.py
  python serve.py --port 8765
  python serve.py --port 0          # 由系统分配端口（测试用），启动横幅会打印实际端口
"""

import argparse
import json
import os
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import repairs_view as V  # noqa: E402  (Milestone 3：只读视图层，CLI 与 Web 共用)
from core.store import ResolutionStore, StoreError  # noqa: E402  (Step 5A：SQLite 唯一运行时数据源)
from core.store.validation import CANONICAL_CATEGORIES  # noqa: E402  (单一来源，测试校验与 core 一致)

DEFAULT_HOST = "127.0.0.1"  # 硬编码：不提供监听 0.0.0.0 的选项
DEFAULT_PORT = 8765

ADMIN_HEADER = "X-Resolution-Admin"
ADMIN_HEADER_VALUE = "1"

CODEX_HOOKS_PATH = os.path.join(os.path.expanduser("~"), ".codex", "hooks.json")


class ApiError(Exception):
    def __init__(self, status, message, extra=None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.extra = extra or {}


# ---------------------------------------------------------------------------
# 数据层：SQLite Store 适配器（Step 5A）
#
#   SQLite 是运行时唯一事实来源；JSONL 只剩两个角色：
#     1. builtin 经验的 Seed 输入（初始化时读一次）
#     2. Import / Export 交换格式
#
#   本适配器保持 Step 4 的接口形状（builtin()/local()/failures() 返回
#   (items, bad_lines)，CRUD/导入导出/清理同名同语义），Web API 语义不变。
# ---------------------------------------------------------------------------


def read_jsonl(path):
    """宽容读取（仅用于导入解析前的原文校验场景）。返回 (items, bad_line_numbers)。"""
    items, bad = [], []
    try:
        with open(path, encoding="utf-8") as f:
            for i, line in enumerate(f, 1):
                if not line.strip():
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    bad.append(i)
                    continue
                if isinstance(obj, dict):
                    items.append(obj)
                else:
                    bad.append(i)
    except (FileNotFoundError, OSError):
        return [], []
    return items, bad


class Store:
    """Web 数据层适配器：把 ResolutionStore（SQLite）映射为 Step 4 的接口形状。

    Store 不可用（如数据库文件损坏）时 fail-open：相关 API 返回 503 JSON，
    页面（GET /）仍然可用，server 不崩。
    """

    def __init__(self, data_root):
        self.data_root = data_root
        self.rs = None
        self.init_error = None
        self._open()

    def _open(self):
        try:
            self.rs = ResolutionStore(self.data_root)
            self.init_error = None
        except Exception as e:
            self.rs = None
            self.init_error = f"{type(e).__name__}: {e}"

    def _need(self):
        if self.rs is None:
            self._open()  # 可能是暂时性锁冲突，重试一次
            if self.rs is None:
                raise ApiError(503, f"数据存储不可用: {self.init_error}")
        return self.rs

    def close(self):
        """关闭底层 SQLite 连接（server 停止时调用；释放 WAL 文件句柄）。"""
        if self.rs is not None:
            try:
                self.rs.close()
            finally:
                self.rs = None

    def _run(self, fn, *args, **kwargs):
        """调用仓储方法：进程内锁串行化 + StoreError → ApiError。"""
        rs = self._need()
        try:
            with rs.lock:
                return fn(*args, **kwargs)
        except StoreError as e:
            raise ApiError(e.status, e.message, e.extra)

    def _view(self, fn, *args):
        """调用**只读视图**（repairs_view）并保持同一把锁下的快照一致性。

        视图层只用仓储的既有只读方法，不写库、不做状态转移；
        放在锁内是为了让"计数 + 明细"读到同一个时间点（与 overview 同款做法）。
        """
        rs = self._need()
        with rs.lock:
            return fn(rs, *args)

    def _paths(self):
        return {
            "data_root": self.data_root,
            "db": self.rs.db_path,
            "builtin": self.rs.seed_paths["builtin"],   # Seed 输入（只读）
            "local": os.path.join(self.data_root, "data", "experiences", "local.jsonl"),
            "failures": os.path.join(self.data_root, "data", "failures", "failures.jsonl"),
        }

    # ---- 读 ----
    def builtin(self):
        return self._run(self._need().experiences.list, "builtin"), []

    def local(self):
        return self._run(self._need().experiences.list, "local"), []

    def failures(self):
        return self._run(self._need().failures.all), []

    # ---- Milestone 3：Dashboard / Repair Timeline / Experience 分组 ----
    #   全部只消费**已经存在**的运行时数据（repair_attempts / repair_results /
    #   experiences / failures），不新增写入、不改 schema、不做任何新判定。
    def dashboard(self):
        return self._view(V.dashboard)

    def repairs(self):
        return self._view(V.repair_records)

    def repair(self, request_id):
        return self._view(V.repair_record, request_id)

    def experience_groups(self):
        return self._view(V.experience_groups)

    # ---- local CRUD（落 SQLite；local.jsonl 不再被写）----
    def create_local(self, payload):
        return self._run(self._need().experiences.create_local, payload)

    def update_local(self, exp_id, payload):
        return self._run(self._need().experiences.update_local, exp_id, payload)

    def delete_local(self, exp_id):
        return self._run(self._need().experiences.delete_local, exp_id)

    # ---- 导入 / 导出（JSONL ↔ SQLite）----
    def export_local_text(self):
        """导出为标准交换格式（Step 3 字段集 = REQUIRED_EXP_FIELDS）。

        刻意不含 repair_policy / updated_at：
          - updated_at 是 DB 系统管理字段，不在用户可提交字段内；
          - repair_policy 的**类型契约已闭合**（validation 层统一为 dict ↔ JSON 文本，
            导入已能接受 dict 形态，roundtrip 不再会断裂）。本交换格式仍按定义
            固定为 Step 3 的字段集，是否把 repair_policy 纳入属独立决定 → 本版维持不含。
        """
        from core.store.validation import REQUIRED_EXP_FIELDS
        items = self._run(self._need().experiences.list, "local")
        if not items:
            return ""
        lines = []
        for e in items:
            lines.append(json.dumps({k: e[k] for k in REQUIRED_EXP_FIELDS}, ensure_ascii=False))
        return "".join(l + "\n" for l in lines)

    def import_local(self, text):
        """原子导入：JSONL → 全量校验 → 单事务写入 SQLite；任何一条非法 → 全部失败。"""
        if not isinstance(text, str) or not text.strip():
            raise ApiError(400, "导入内容为空")
        lines = [l for l in text.split("\n") if l.strip()]
        if not lines:
            raise ApiError(400, "导入内容为空")

        from core.store.validation import validate_experience
        parsed, errors = [], []
        for i, ln in enumerate(lines, 1):
            try:
                obj = json.loads(ln)
            except Exception as e:
                errors.append(f"第 {i} 行: 非法 JSON（{type(e).__name__}）")
                continue
            norm, errs = validate_experience(obj, f"第 {i} 行")
            errors.extend(errs)
            if norm and not errs:
                parsed.append(norm)

        seen, dup_in_file = set(), set()
        for e in parsed:
            if e["id"] in seen:
                dup_in_file.add(e["id"])
            seen.add(e["id"])
        if dup_in_file:
            errors.append(f"导入文件内 id 重复: {sorted(dup_in_file)}")
        if errors:
            raise ApiError(400, "导入失败：整个文件未通过校验，未写入任何内容", {"errors": errors})

        rs = self._need()
        imported = self._run(rs.experiences.create_local_batch, parsed)
        return {"imported": imported, "total": rs.experiences.count("local"),
                "ids": [e["id"] for e in parsed]}

    # ---- failures ----
    def clear_failures(self, fingerprint=None):
        return self._run(self._need().failures.clear, fingerprint)

    # ---- overview ----
    def overview(self):
        rs = self._need()
        with rs.lock:  # 多个只读查询保持一致快照
            warnings = []
            if rs.meta("seeded_builtin") == "0":
                warnings.append({"issue": "builtin seed 缺失",
                                 "detail": f"未找到种子文件 {rs.seed_paths['builtin']}，experiences 为空"})
            legacy_n = rs.meta("legacy_failures_migrated")
            if legacy_n and legacy_n != "0":
                warnings.append({"issue": "legacy 迁移",
                                 "detail": f"已从 failures.jsonl 迁入 {legacy_n} 条历史记录"})
            # M7 Step 3：结构自检复用现成的 warnings 通道（不新增接口）
            try:
                drift = rs.self_check()
            except Exception as e:
                drift = None
                warnings.append({"issue": "结构自检不可用",
                                 "detail": f"{type(e).__name__}: {e}"})
            if drift is not None:
                if not drift.get("ok"):
                    warnings.append({"issue": "数据库结构漂移（DRIFT）",
                                     "detail": V.drift_line(drift, rs.structure_repairs),
                                     "missing_tables": drift.get("missing_tables") or [],
                                     "missing_columns": drift.get("missing_columns") or {},
                                     "missing_indexes": drift.get("missing_indexes") or []})
                elif rs.structure_repairs:
                    warnings.append({"issue": "已自动补齐结构",
                                     "detail": V.drift_line(drift, rs.structure_repairs)})
            result = {
                "counts": {
                    "builtin_experiences": rs.experiences.builtin_count(),
                    "local_experiences": rs.experiences.count("local"),
                    "failures": rs.failures.count(),
                },
                "paths": self._paths(),
                "canonical_categories": CANONICAL_CATEGORIES,
                "hook": hook_status(),
                "version": version_info(),
                "warnings": warnings,
                "storage": {"engine": "sqlite", "db": rs.db_path,
                            "schema_version": rs.schema_version(),
                            "drift": drift,
                            "repairs": [list(x) for x in (rs.structure_repairs or [])]},
            }
        return result


def hook_status():
    """读取 ~/.codex/hooks.json，报告现有 Hook 状态（不猜测）。

    只做子串匹配是不够的：实测中工作区被改名后，配置里的命令指向一个**已不存在**的
    `hook.py`，而旧实现照样报 `configured: True` —— 用户以为采集在跑，实际什么都没捕获
    （Codex 执行这条命令只会失败，不会打扰任何人）。所以这里**校验命令指向的文件是否真的在**，
    并把检查过的路径回填到 `reason` 里，让人能直接去修。
    """
    if not os.path.exists(CODEX_HOOKS_PATH):
        return {"configured": False, "hooks_file": CODEX_HOOKS_PATH, "reason": "hooks.json 不存在"}
    try:
        with open(CODEX_HOOKS_PATH, encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        return {"configured": None, "hooks_file": CODEX_HOOKS_PATH, "reason": f"读取失败: {type(e).__name__}"}

    events = data.get("hooks") or {}
    found = None
    for ev, groups in events.items():
        for g in groups or []:
            for h in (g or {}).get("hooks") or []:
                cmd = (h or {}).get("command") or ""
                if "resolution" in cmd.lower() and "hook.py" in cmd:
                    parts = cmd.replace('"', " ").split()
                    mode = parts[-1] if parts and parts[-1] in ("inject", "record-only") else None
                    script = next((p for p in parts if p.lower().endswith("hook.py")), None)
                    found = {"event": ev, "command": cmd, "mode": mode,
                             "script_path": script,
                             "script_exists": bool(script) and os.path.isfile(script)}
                    break
            if found:
                break
        if found:
            break
    out = {
        "configured": found is not None and found["script_exists"],
        "hooks_file": CODEX_HOOKS_PATH,
        "events_total": len(events),
        "resolution_hook": found,
    }
    if found is not None and not found["script_exists"]:
        out["reason"] = ("hooks.json 里配着 Resolution hook，但它指向的文件不存在：%s"
                         "（Codex 跑起来也不会报错，只是什么都捕获不到）"
                         % (found.get("script_path") or "解析不出脚本路径"))
    return out


def _agent_history(store):
    """Agent 相关五项指标 + **按来源标签的分布** —— **只读**。

    ★ M9 收尾（架构决定：不做数据隔离）：
      所有 Agent 共享**同一套**数据根，历史不再"全混在一起说不清是谁的"。
      每条新事件在落库时由 `adapters/wiring.py` 打上 `events.context.agent`
      = 产生它的适配器名（codex / claude_code / workbuddy …）。

      读取方式：`json_extract(context,'$.agent')` —— **零 schema 变更**
      （`events` 不加列、`SCHEMA_VERSION` 仍是 3）。历史无标签数据该表达式返回
      `None`，正好对应"来源不明，不猜"。

      `by_agent` 是**新增的分类视图**，不改动下面五项既有的**全局口径**数字
      （`scope="global"` 保持不变，页面照旧如实标注）。

    ★ M8 修复（三处"静默 0"）：
      1. `matched` / `learned` 一律走 ``store.experience_groups()`` —— 与 ``/api/experiences``
         **同一口径**（它内部经 ``_view`` 把**内层** ``ResolutionStore`` 交给视图层）。
         之前这里直接 ``V.experience_groups(store)`` 传的是**外层**适配器，属性缺失抛异常
         又被 ``except: pass`` 吞掉 ⇒ 命中数永远显示 0。
      2. `injected` 只读**当前数据根**（``ResolutionStore.data_root``，已解析为绝对路径）。
         之前会拿"代码目录"当候选数据根去猜，命中就 break ⇒ 数据根被 ``--data-root`` /
         ``RESOLUTION_ROOT`` 指走时，读到的是**别的库**的数字。
      3. `resolved` 走 ``store.dashboard()``（页面上"成功修复"的同一口径）。
         之前调用的 ``V.overview_counts`` **根本不存在** ⇒ 恒为 0。
      这些计算**不再吞异常**：真出问题就让它抛出去（由 handler 统一转 500），
      绝不"显示 0"骗人。
    """
    out = {"scope": "global", "note": "全局口径：所有 Agent 共享同一数据根",
           "failures": 0, "matched": 0, "injected": 0, "resolved": 0, "learned": 0}
    items, _bad = store.failures()
    out["failures"] = len(items)

    groups = store.experience_groups()          # 与 /api/experiences 同一口径
    out["matched"] = sum(int(e.get("matched_count") or 0) for g in groups.values() for e in g)
    out["learned"] = len(groups.get("learned") or [])

    dash = store.dashboard()                   # 与页面「成功修复」同一口径
    out["resolved"] = int((dash.get("counts") or {}).get("successful_repairs") or 0)

    # 注入次数：**只用**当前数据根（内层 store 的 data_root 是解析后的绝对路径）
    root = os.path.abspath(store._need().data_root)
    log = os.path.join(root, "runtime", "hook.log")
    if os.path.isfile(log):
        with open(log, encoding="utf-8") as fh:
            for line in fh:
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue                # 单行坏 JSON 是数据现实，容错并跳过
                if row.get("history_injected") or row.get("exp_injected"):
                    out["injected"] += 1

    # ── 按来源标签分类（只读；历史无标签的归到 "unknown"）──────────────────
    # json_extract 对"无 agent 键"与"NULL context"都返回 None ⇒ 合并成 unknown，
    # 语义与契约 A7 一致：来源不明就如实说不知道，绝不猜。
    out["by_agent"] = {"unknown": 0}
    cur = store._need().conn.execute(
        "SELECT json_extract(context, '$.agent') AS agent, COUNT(*) AS n "
        "FROM events GROUP BY json_extract(context, '$.agent')")
    for row in cur.fetchall():
        name = row["agent"] or "unknown"
        out["by_agent"][name] = out["by_agent"].get(name, 0) + int(row["n"])
    return out


def _agents_payload(store):
    """Agent 名单 + 状态/健康（来自 doctor，只读）+ 历史五项。

    名单的**唯一来源**是 `adapters/registry.py`（M8）：doctor 的 provider 表由它派生，
    本函数不自己写死任何宿主名。`auto_supported` 让页面能区分"还没接入"与"装不上"。
    """
    from adapters import approval_policy as _ap
    from adapters import doctor
    from adapters import registry as _reg
    rep = doctor.run_all()
    keep = ("agent_name", "display_name", "state", "healthy", "reason",
            "config_path", "hook_configured", "script_path", "script_exists",
            "interpreter_exists")
    agents = []
    for name, r in rep["agents"].items():
        item = {k: r.get(k) for k in keep}
        item["auto_supported"] = bool(_reg.auto_capable(name))
        if not item["auto_supported"] and item.get("state") != "已连接":
            item["state"] = "未支持"
        agents.append(item)
    trusted_projects = _ap.load_policy(store.data_root).get("trusted_projects", [])
    return {"agents": agents, "summary": rep["summary"],
            "version": rep["summary"]["version"],
            "data_root": rep["summary"]["data_root"],
            "history": _agent_history(store),
            "trusted_projects": trusted_projects}


def version_info():
    """版本信息只来自可靠来源（git）。拿不到就返回 None，不凭空造版本号。"""
    try:
        out = subprocess.run(
            ["git", "-C", HERE, "rev-parse", "--short", "HEAD"],
            capture_output=True, text=True, timeout=5,
        )
        if out.returncode == 0 and out.stdout.strip():
            return {"git_commit": out.stdout.strip(), "source": "git rev-parse --short HEAD"}
    except Exception:
        pass
    return {"git_commit": None, "source": None}


# ---------------------------------------------------------------------------
# HTTP 层
# ---------------------------------------------------------------------------

class ResolutionAdminHandler(BaseHTTPRequestHandler):
    server_version = "ResolutionAdmin"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    # --- 基础输出 ---
    def _send(self, status, body, ctype="application/json; charset=utf-8", extra_headers=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False)
        raw = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(raw)

    def _json(self, status, obj):
        self._send(status, obj)

    def _error(self, err):
        if isinstance(err, ApiError):
            payload = {"error": err.message, "status": err.status}
            payload.update(err.extra)
            self._json(err.status, payload)
        else:
            self._json(500, {"error": f"{type(err).__name__}: {err}"})

    # --- 读取请求体 ---
    def _body_text(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        if n <= 0:
            return ""
        return self.rfile.read(n).decode("utf-8", errors="replace")

    def _body_json(self):
        text = self._body_text()
        if not text.strip():
            raise ApiError(400, "请求体为空")
        try:
            return json.loads(text)
        except Exception as e:
            raise ApiError(400, f"请求体不是合法 JSON: {type(e).__name__}")

    # --- 写操作守卫：自定义管理头 + JSON Content-Type ---
    def _require_admin(self):
        if self.headers.get(ADMIN_HEADER) != ADMIN_HEADER_VALUE:
            raise ApiError(403, f"缺少管理请求头 {ADMIN_HEADER}: {ADMIN_HEADER_VALUE}")
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype != "application/json":
            raise ApiError(415, "写操作要求 Content-Type: application/json")
        return True

    @property
    def store(self):
        return self.server.store

    def log_message(self, fmt, *args):  # 静默，避免污染 Agent 终端
        pass

    # --- GET（只读，绝无副作用）---
    def do_GET(self):
        try:
            u = urlparse(self.path)
            path = u.path.rstrip("/") or "/"
            if path == "/":
                return self._send(200, PAGE_HTML, "text/html; charset=utf-8")
            if path == "/api/overview":
                return self._json(200, self.store.overview())
            if path == "/api/dashboard":
                return self._json(200, self.store.dashboard())
            if path == "/api/repairs":
                items = self.store.repairs()
                return self._json(200, {"count": len(items), "items": items})
            if path.startswith("/api/repairs/"):
                rid = unquote(path[len("/api/repairs/"):])
                rec = self.store.repair(rid)
                if rec is None:
                    return self._json(404, {"error": f"没有这条确认请求: {rid}"})
                return self._json(200, rec)
            if path == "/api/experiences":
                groups = self.store.experience_groups()
                return self._json(200, {"counts": {g: len(groups[g]) for g in groups},
                                        "groups": groups})
            if path == "/api/experiences/builtin":
                items, bad = self.store.builtin()
                return self._json(200, {"count": len(items), "bad_lines": bad, "items": items})
            if path == "/api/experiences/local":
                items, bad = self.store.local()
                return self._json(200, {"count": len(items), "bad_lines": bad, "items": items})
            if path == "/api/experiences/export":
                text = self.store.export_local_text()
                return self._send(200, text, "application/x-ndjson; charset=utf-8",
                                  {"Content-Disposition": 'attachment; filename="resolution-local-experiences.jsonl"'})
            if path == "/api/failures":
                items, bad = self.store.failures()
                return self._json(200, {"count": len(items), "bad_lines": bad, "items": items})
            if path == "/api/agents":
                return self._json(200, _agents_payload(self.store))
            return self._json(404, {"error": f"未知路径: {path}"})
        except Exception as e:
            return self._error(e)

    # --- POST ---
    def do_POST(self):
        try:
            self._require_admin()
            u = urlparse(self.path)
            path = u.path.rstrip("/")
            payload = self._body_json()
            if path == "/api/experiences/local":
                created = self.store.create_local(payload)
                return self._json(201, {"created": created})
            if path == "/api/experiences/import":
                text = payload.get("jsonl")
                if text is None:
                    text = payload.get("content")
                if not isinstance(text, str):
                    raise ApiError(400, "请求体需包含 jsonl 字段（JSONL 文本）")
                return self._json(200, self.store.import_local(text))
            if path == "/api/agents":
                action = payload.get("action")
                if action == "revoke_project":
                    proj = str(payload.get("project_root") or "").strip()
                    if not proj:
                        raise ApiError(400, "缺少 project_root")
                    from adapters import approval_policy as _ap
                    revoked = _ap.revoke_project(self.store.data_root, proj)
                    trusted = _ap.load_policy(self.store.data_root).get("trusted_projects", [])
                    return self._json(200, {"ok": True, "action": action,
                                            "revoked": revoked, "trusted_projects": trusted})
                names = payload.get("agents")
                if action not in ("install", "uninstall"):
                    raise ApiError(400, "action 只能是 install、uninstall 或 revoke_project")
                if not isinstance(names, list) or not names:
                    raise ApiError(400, "agents 必须是非空数组（可多选）")
                from adapters import installer as _INS      # 惰性导入：只写操作才加载
                fn = _INS.install_many if action == "install" else _INS.uninstall_many
                rep = fn([str(x) for x in names])
                # 写完立刻回报真实状态（不猜）：各宿主独立事务，失败只回滚自己
                return self._json(200 if rep["ok"] else 207,
                                  {"action": action, "results": rep["results"],
                                   "ok": rep["ok"], "succeeded": rep["succeeded"],
                                   "failed": rep["failed"], "backups": rep["backups"],
                                   "agents": _agents_payload(self.store)["agents"]})
            return self._json(404, {"error": f"未知路径: {path}"})
        except Exception as e:
            return self._error(e)

    # --- PUT ---
    def do_PUT(self):
        try:
            self._require_admin()
            u = urlparse(self.path)
            path = u.path.rstrip("/")
            prefix = "/api/experiences/local/"
            if not path.startswith(prefix):
                return self._json(404, {"error": f"未知路径: {path}"})
            exp_id = unquote(path[len(prefix):])
            if not exp_id:
                raise ApiError(400, "缺少 id")
            payload = self._body_json()
            updated = self.store.update_local(exp_id, payload)
            return self._json(200, {"updated": updated})
        except Exception as e:
            return self._error(e)

    # --- DELETE ---
    def do_DELETE(self):
        try:
            self._require_admin()
            u = urlparse(self.path)
            path = u.path.rstrip("/")
            if path == "/api/failures":
                fp = (parse_qs(u.query).get("fingerprint") or [None])[0]
                return self._json(200, self.store.clear_failures(fp))
            prefix = "/api/experiences/local/"
            if path.startswith(prefix):
                exp_id = unquote(path[len(prefix):])
                if not exp_id:
                    raise ApiError(400, "缺少 id")
                return self._json(200, self.store.delete_local(exp_id))
            return self._json(404, {"error": f"未知路径: {path}"})
        except Exception as e:
            return self._error(e)


class ResolutionServer(ThreadingHTTPServer):
    daemon_threads = True
    # ★ 必须是 False（P1 修复）：Windows 上 `SO_REUSEADDR` 的语义**不是**"TIME_WAIT 里也能绑"，
    #   而是**允许两个 socket 同时绑同一地址** ⇒ 第二个实例会**静默抢绑**同一端口、
    #   不报任何错：用户以为只开了一个，实际两个进程并存，新连接可能被另一进程接管
    #   （于是页面看到的是**另一个数据根**的数据）。设成 False 后，端口被占用时
    #   `bind` 直接抛 `OSError`（Windows: WSAEADDRINUSE）⇒ `main()` 报明确错误并非 0 退出。
    #   代价：Unix 上内核处于 TIME_WAIT 时重启会短暂失败 —— 本服务只监听回环、
    #   且实测 Windows 上强杀后可**立即**重启（见 `tests/test_serve_port_conflict.py` C6）。
    allow_reuse_address = False

    def __init__(self, addr, store):
        self.store = store
        super().__init__(addr, ResolutionAdminHandler)


def make_server(port=DEFAULT_PORT, data_root=None):
    """创建 server（供测试与 main 共用）。host 恒为 127.0.0.1。"""
    root = data_root or os.environ.get("RESOLUTION_ROOT") or HERE
    return ResolutionServer((DEFAULT_HOST, port), Store(root))


def main(argv=None):
    ap = argparse.ArgumentParser(description="Resolution 本地管理后台（只监听 127.0.0.1）")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT,
                    help=f"监听端口（默认 {DEFAULT_PORT}；0 = 由系统分配）")
    ap.add_argument("--data-root", default=None, help="Resolution 数据根（默认取 RESOLUTION_ROOT 或本目录）")
    args = ap.parse_args(argv)

    # P1：端口被占用 ⇒ **明确失败**（不是静默抢绑、也不是裸 Traceback）。
    # 退出码沿用 README 已声明的集合：0 成功 / 2 拒绝 / 3 用法错误 —— 这里属"拒绝"。
    try:
        srv = make_server(args.port, args.data_root)
    except OSError as e:
        print(f"启动失败：无法监听 127.0.0.1:{args.port} —— 该端口已被占用（{e}）", file=sys.stderr)
        print("若已有 Resolution 管理后台在运行，直接用它即可；否则换一个端口："
              f"python cli.py serve --port <其它端口>", file=sys.stderr)
        return 2

    host, port = srv.server_address[0], srv.server_address[1]
    # flush：stdout 被管道/文件重定向时也能立即看到横幅（测试与 CI 依赖这一行）
    print(f"Resolution admin listening on http://{host}:{port}  (data-root: {srv.store.data_root})",
          flush=True)
    print("Ctrl+C 停止。插件工作链路不依赖本服务。", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nshutting down ...", flush=True)
    finally:
        srv.server_close()
        if getattr(srv, "store", None) is not None:
            srv.store.close()
    return 0


# ---------------------------------------------------------------------------
# 单页管理界面（原生 JS，无框架）
# ---------------------------------------------------------------------------

PAGE_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Resolution Admin 管理后台</title>
<style>
  :root {
    --bg: #f4f6f9;
    --surface: #ffffff;
    --surface-2: #f8fafc;
    --border: #e2e8f0;
    --border-soft: #eef2f6;
    --text: #0f172a;
    --text-2: #334155;
    --muted: #64748b;
    --accent: #2563eb;
    --accent-hover: #1d4ed8;
    --accent-soft: #eff6ff;
    --ok-bg: #ecfdf5;
    --ok-fg: #047857;
    --ok-bd: #a7f3d0;
    --warn-bg: #fffbeb;
    --warn-fg: #b45309;
    --warn-bd: #fde68a;
    --bad-bg: #fef2f2;
    --bad-fg: #b91c1c;
    --bad-bd: #fecaca;
    --tag-bg: #f1f5f9;
    --tag-fg: #334155;
    --code-bg: #f1f5f9;
    --shadow-sm: 0 1px 2px rgba(15, 23, 42, 0.04), 0 1px 3px rgba(15, 23, 42, 0.03);
    --shadow-md: 0 4px 12px rgba(15, 23, 42, 0.06);
    --radius: 10px;
  }
  @media (prefers-color-scheme: dark) {
    :root {
      --bg: #0b1120;
      --surface: #111827;
      --surface-2: #1e293b;
      --border: #263244;
      --border-soft: #1e293b;
      --text: #f1f5f9;
      --text-2: #cbd5e1;
      --muted: #94a3b8;
      --accent: #3b82f6;
      --accent-hover: #60a5fa;
      --accent-soft: rgba(59, 130, 246, 0.14);
      --ok-bg: rgba(16, 185, 129, 0.14);
      --ok-fg: #34d399;
      --ok-bd: rgba(16, 185, 129, 0.35);
      --warn-bg: rgba(245, 158, 11, 0.14);
      --warn-fg: #fbbf24;
      --warn-bd: rgba(245, 158, 11, 0.35);
      --bad-bg: rgba(239, 68, 68, 0.14);
      --bad-fg: #f87171;
      --bad-bd: rgba(239, 68, 68, 0.35);
      --tag-bg: #1e293b;
      --tag-fg: #cbd5e1;
      --code-bg: #1e293b;
      --shadow-sm: 0 1px 3px rgba(0, 0, 0, 0.35);
      --shadow-md: 0 6px 18px rgba(0, 0, 0, 0.45);
    }
  }
  * { box-sizing: border-box; }
  body {
    font: 14px/1.6 -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif;
    margin: 0;
    color: var(--text);
    background: var(--bg);
    -webkit-font-smoothing: antialiased;
  }
  header {
    padding: 16px max(20px, calc((100vw - 1120px) / 2));
    background: var(--surface);
    border-bottom: 1px solid var(--border-soft);
    display: flex;
    gap: 14px;
    align-items: center;
    flex-wrap: wrap;
  }
  header h1 {
    font-size: 18px;
    margin: 0;
    font-weight: 700;
    letter-spacing: -0.01em;
    display: inline-flex;
    align-items: center;
    gap: 8px;
  }
  header h1::before {
    content: "";
    width: 10px;
    height: 10px;
    border-radius: 3px;
    background: var(--accent);
    box-shadow: 0 0 0 3px var(--accent-soft);
    display: inline-block;
  }
  header .meta {
    color: var(--muted);
    font-size: 12px;
    font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  }
  nav {
    padding: 8px max(20px, calc((100vw - 1120px) / 2)) 10px;
    display: flex;
    gap: 6px;
    background: var(--surface);
    border-bottom: 1px solid var(--border);
    position: sticky;
    top: 0;
    z-index: 10;
    overflow-x: auto;
  }
  nav button {
    border: 1px solid transparent;
    background: transparent;
    color: var(--muted);
    padding: 7px 14px;
    cursor: pointer;
    border-radius: 8px;
    font-size: 13px;
    font-weight: 500;
    transition: background .15s ease, color .15s ease;
    white-space: nowrap;
  }
  nav button:hover {
    background: var(--surface-2);
    color: var(--text);
  }
  nav button.active {
    background: var(--accent-soft);
    color: var(--accent);
    border-color: transparent;
    font-weight: 600;
  }
  main {
    max-width: 1120px;
    margin: 0 auto;
    padding: 22px 20px 72px;
  }
  main h3 {
    font-size: 15px;
    font-weight: 600;
    margin: 22px 0 10px;
    color: var(--text);
  }
  main h3:first-child { margin-top: 4px; }
  section { display: none; }
  section.active { display: block; }
  code {
    font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
    font-size: 12px;
    background: var(--code-bg);
    color: var(--text-2);
    padding: 2px 6px;
    border-radius: 5px;
  }
  .cards, .metrics {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(200px, 1fr));
    gap: 14px;
  }
  .card, .metric {
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    padding: 16px 18px;
    box-shadow: var(--shadow-sm);
    transition: transform .15s ease, box-shadow .15s ease;
  }
  .metric:hover {
    transform: translateY(-1px);
    box-shadow: var(--shadow-md);
  }
  .card .n, .metric .n {
    font-size: 28px;
    font-weight: 700;
    line-height: 1.2;
    font-variant-numeric: tabular-nums;
    letter-spacing: -0.02em;
    color: var(--text);
  }
  .card .k, .metric .k {
    color: var(--text-2);
    font-size: 13px;
    font-weight: 500;
    margin-top: 4px;
  }
  .metric .d {
    color: var(--muted);
    font-size: 11.5px;
    margin-top: 2px;
  }
  table {
    border-collapse: separate;
    border-spacing: 0;
    width: 100%;
    background: var(--surface);
    font-size: 13px;
    border: 1px solid var(--border);
    border-radius: var(--radius);
    overflow: hidden;
    box-shadow: var(--shadow-sm);
  }
  th, td {
    border-bottom: 1px solid var(--border-soft);
    padding: 10px 12px;
    text-align: left;
    vertical-align: middle;
  }
  tr:last-child td { border-bottom: none; }
  tbody tr:hover td, table tr:not(:first-child):hover td { background: var(--surface-2); }
  th {
    background: var(--surface-2);
    font-weight: 600;
    font-size: 12px;
    color: var(--muted);
    border-bottom: 1px solid var(--border);
  }
  pre {
    white-space: pre-wrap;
    word-break: break-all;
    margin: 8px 0;
    font-size: 12px;
    background: var(--surface-2);
    padding: 10px 12px;
    border-radius: 8px;
    border: 1px solid var(--border-soft);
  }
  .exp {
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    padding: 14px 18px;
    margin-bottom: 12px;
    box-shadow: var(--shadow-sm);
  }
  .exp h4 {
    margin: 0 0 8px;
    font-size: 14.5px;
    font-weight: 600;
    display: flex;
    align-items: center;
    flex-wrap: wrap;
    gap: 6px;
  }
  .exp ul { margin: 6px 0 10px; padding-left: 20px; color: var(--text-2); }
  .exp li { margin: 2px 0; }
  .exp details {
    margin-top: 10px;
    background: var(--surface-2);
    border: 1px solid var(--border-soft);
    border-radius: 8px;
    padding: 8px 12px;
  }
  .exp details > summary { cursor: pointer; font-size: 12.5px; font-weight: 500; color: var(--text-2); }
  .tag {
    display: inline-block;
    background: var(--tag-bg);
    color: var(--tag-fg);
    border-radius: 999px;
    padding: 2px 9px;
    font-size: 11.5px;
    font-weight: 500;
    margin: 2px 6px 2px 0;
  }
  button {
    font-family: inherit;
    font-size: 12.5px;
    font-weight: 500;
    padding: 6px 13px;
    cursor: pointer;
    border-radius: 7px;
    border: 1px solid var(--border);
    background: var(--surface);
    color: var(--text);
    transition: background .15s ease, border-color .15s ease, opacity .15s ease;
  }
  button:hover { background: var(--surface-2); border-color: var(--muted); }
  button[type="submit"], #ag-install {
    background: var(--accent);
    color: #fff;
    border-color: var(--accent);
  }
  button[type="submit"]:hover, #ag-install:hover {
    background: var(--accent-hover);
    border-color: var(--accent-hover);
  }
  button[data-del], button[data-clear], button[data-del-proj] {
    color: var(--bad-fg);
    border-color: var(--bad-bd);
    background: var(--bad-bg);
  }
  button[data-del]:hover, button[data-clear]:hover, button[data-del-proj]:hover { opacity: 0.85; }
  form {
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    padding: 16px 18px;
    margin: 12px 0 16px;
    box-shadow: var(--shadow-sm);
  }
  label { display: block; margin: 8px 0 4px; font-size: 12px; font-weight: 500; color: var(--text-2); }
  input[type=text], select, textarea {
    width: 100%;
    padding: 8px 10px;
    border: 1px solid var(--border);
    border-radius: 7px;
    background: var(--surface-2);
    color: var(--text);
    font: inherit;
    transition: border-color .15s ease, box-shadow .15s ease;
  }
  input[type=text]:focus, select:focus, textarea:focus {
    outline: none;
    border-color: var(--accent);
    box-shadow: 0 0 0 3px var(--accent-soft);
  }
  textarea { height: 74px; resize: vertical; }
  .row { display: flex; gap: 14px; flex-wrap: wrap; }
  .row > div { flex: 1; min-width: 200px; }
  .msg { margin: 10px 0; padding: 10px 14px; border-radius: 8px; font-size: 13px; display: none; }
  .msg.ok { display: block; background: var(--ok-bg); color: var(--ok-fg); border: 1px solid var(--ok-bd); }
  .msg.err { display: block; background: var(--bad-bg); color: var(--bad-fg); border: 1px solid var(--bad-bd); white-space: pre-wrap; }
  .muted { color: var(--muted); font-size: 12.5px; }
  #trust-dist, #overview-detail, #recent-repairs {
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    padding: 14px 18px;
    box-shadow: var(--shadow-sm);
    color: var(--text-2);
  }
  /* Repair Timeline */
  .tl { margin-top: 12px; padding-left: 4px; }
  .tl-step {
    display: flex;
    align-items: baseline;
    gap: 10px;
    padding: 4px 0 4px 14px;
    border-left: 2px solid var(--border);
    position: relative;
  }
  .tl-step:last-child { border-left-color: transparent; }
  .tl-dot {
    width: 9px;
    height: 9px;
    border-radius: 50%;
    background: var(--muted);
    position: absolute;
    left: -5.5px;
    top: 9px;
    box-shadow: 0 0 0 3px var(--surface);
  }
  .tl-label { width: 98px; flex: none; font-size: 12px; font-weight: 500; color: var(--muted); }
  .tl-value { font-size: 12.5px; word-break: break-all; color: var(--text-2); }
  .tl-done .tl-dot { background: #10b981; }
  .tl-waiting .tl-dot { background: #f59e0b; }
  .tl-skipped .tl-dot { background: var(--border); }
  .tl-failed .tl-dot { background: #ef4444; }
  .tl-waiting .tl-value { color: var(--warn-fg); }
  .tl-failed .tl-value { color: var(--bad-fg); }
  .grp { margin: 8px 0 20px; }
  .grp h4 { margin: 0 0 8px; font-size: 14px; font-weight: 600; color: var(--text); }
  /* Milestone 4：可信度 + 决策解释 */
  .trust {
    display: inline-block;
    border-radius: 999px;
    padding: 2px 9px;
    font-size: 11.5px;
    font-weight: 600;
    margin-right: 4px;
  }
  .trust-high, .trust-ok { background: var(--ok-bg); color: var(--ok-fg); border: 1px solid var(--ok-bd); }
  .trust-medium, .trust-warn { background: var(--warn-bg); color: var(--warn-fg); border: 1px solid var(--warn-bd); }
  .trust-low, .trust-bad { background: var(--bad-bg); color: var(--bad-fg); border: 1px solid var(--bad-bd); }
  details.explain {
    margin-top: 10px;
    background: var(--surface-2);
    border: 1px solid var(--border-soft);
    border-radius: 8px;
    padding: 8px 12px;
  }
  details.explain > summary { cursor: pointer; font-size: 12.5px; font-weight: 500; color: var(--text-2); }
  .cond { font-size: 12px; padding: 2px 0; color: var(--text-2); }
  .cond-mark { display: inline-block; width: 52px; font-size: 11.5px; font-weight: 600; }
  .cond-ok .cond-mark { color: var(--ok-fg); }
  .cond-no .cond-mark { color: var(--bad-fg); }
  .cond-unknown .cond-mark { color: var(--muted); }
  .reason { font-size: 12px; padding: 2px 0; color: var(--text-2); }
  .limit { font-size: 11.5px; color: var(--warn-fg); }
  /* M7 前端阶段：经验生命周期（只读） */
  .lc-bar {
    display: flex;
    gap: 12px;
    align-items: center;
    margin: 8px 0 14px;
    flex-wrap: wrap;
    background: var(--surface);
    padding: 10px 14px;
    border-radius: var(--radius);
    border: 1px solid var(--border);
  }
  .lc-bar label { margin: 0; display: inline-flex; align-items: center; gap: 8px; }
  .lc-bar select { width: auto; display: inline-block; padding: 5px 10px; }
  .lc-state {
    display: inline-block;
    border-radius: 999px;
    padding: 2px 9px;
    font-size: 11.5px;
    font-weight: 500;
    margin-left: 4px;
    vertical-align: middle;
  }
  .st-never { background: var(--tag-bg); color: var(--muted); }
  .st-stale { background: var(--warn-bg); color: var(--warn-fg); }
  .st-ok { background: var(--ok-bg); color: var(--ok-fg); }
</style>
</head>
<body>
<header>
  <h1>Resolution Admin 管理后台</h1>
  <span class="meta" id="hdr-meta"></span>
</header>
<nav>
  <button data-tab="dashboard" class="active">概览</button>
  <button data-tab="repairs">修复</button>
  <button data-tab="experiences">经验</button>
  <button data-tab="failures">失败</button>
  <button data-tab="lifecycle">生命周期</button>
  <button data-tab="agents">Agent</button>
</nav>
<main>
  <section id="tab-dashboard" class="active">
    <h3>概览</h3>
    <div class="metrics" id="cards"></div>
    <h3>经验可信度分布</h3>
    <div id="trust-dist" class="muted">加载中...</div>
    <h3>最近决策（来自 runtime/hook.log 的真实判定）</h3>
    <div id="recent-decisions" class="muted">加载中...</div>
    <h3>最近修复</h3>
    <div id="recent-repairs" class="muted">加载中...</div>
    <h3>状态</h3>
    <div id="overview-detail" class="muted">加载中...</div>
  </section>

  <section id="tab-repairs">
    <div id="rep-msg" class="msg"></div>
    <p class="muted">
      Repair Timeline（修复时间线）：Failure（失败）→ Diagnosis（诊断）→ Decision（决策）
      → RepairPlan（修复计划）→ Confirmation（人工确认）→ Execution（执行）→ Verification（独立验证）。
      这里<b>只读展示</b>已发生的事实；批准与执行请用本地 CLI：
      <code>resolution confirm approve &lt;request_id&gt; --project-root &lt;项目目录&gt;</code>
    </p>
    <div id="repair-list"></div>
  </section>

  <section id="tab-experiences">
    <div id="exp-msg" class="msg"></div>
    <div class="grp">
      <h4>学出来的（learned · 从成功修复中学到）<span class="muted" id="exp-counts"></span></h4>
      <div id="learned-list"></div>
    </div>
    <div class="grp">
      <h4>本地经验（local · 可编辑）</h4>
      <div>
        <button onclick="exportLocal()">导出本地经验（JSONL）</button>
        <label style="display:inline-block;margin-left:8px">导入 JSONL：
          <input type="file" id="impFile" accept=".jsonl,.txt,application/x-ndjson" onchange="importLocal(this)">
        </label>
      </div>
      <form id="expForm" onsubmit="return saveLocal(event)">
        <div class="row">
          <div>
            <label>id（创建后不可修改；留空自动生成）</label>
            <input type="text" id="f-id" placeholder="local-...">
          </div>
          <div>
            <label>category（8 个 canonical 之一）</label>
            <select id="f-category"></select>
          </div>
        </div>
        <label>title（标题）</label>
        <input type="text" id="f-title">
        <div class="row">
          <div><label>common_causes（一行一条）</label><textarea id="f-causes"></textarea></div>
          <div><label>checks（一行一条）</label><textarea id="f-checks"></textarea></div>
          <div><label>hints（一行一条）</label><textarea id="f-hints"></textarea></div>
        </div>
        <p>
          <button type="submit" id="exp-submit">创建</button>
          <button type="button" onclick="resetForm()">重置</button>
          <span class="muted" id="exp-form-note"></span>
        </p>
      </form>
      <div id="local-list"></div>
    </div>
    <div class="grp">
      <h4>内置经验（builtin · 只读 · 随分发提供）</h4>
      <div id="builtin-list"></div>
    </div>
  </section>

  <section id="tab-failures">
    <div id="fail-msg" class="msg"></div>
    <p>
      <button onclick="clearFailures()">清理全部失败记录（failures）</button>
      <span class="muted">（需要二次确认；只影响 failures 失败记录，绝不删除 experiences 经验）</span>
    </p>
    <div id="failure-list"></div>
  </section>

  <section id="tab-lifecycle">
    <p class="muted">
      经验的一生（<b>只读</b>）：把每条经验的既有事实按时间线读回来 —— 学来/刷新的时刻（秒级）、
      被命中次数、进过几次确认闸、结局、溯源与策略状态。全部字段直读 SQLite 与
      <code>runtime/hook.log</code>，本视图<b>不新增统计口径、不发明任何分数</b>。
      批准与执行仍在本地 CLI。
    </p>
    <div class="lc-bar">
      <label>筛选
        <select id="lc-filter" onchange="renderLifecycle()">
          <option value="all">全部</option>
          <option value="refreshed">刷新过（updated_at ≠ created_at）</option>
          <option value="never_matched">从未被命中</option>
          <option value="policy_issue">策略缺失或非法</option>
          <option value="learned">learned（学出来的）</option>
        </select>
      </label>
      <span class="muted" id="lc-count"></span>
    </div>
    <div id="lifecycle-list"></div>
  </section>

  <section id="tab-agents">
    <div id="ag-msg" class="msg"></div>
    <p class="muted">
      这里管理<b>哪个 Agent 被 Resolution 接入</b>：勾选后可一次装/卸多个。
      每次改动都会<b>先备份</b>该 Agent 的配置、<b>写完立刻验证</b>，验证不过就<b>自动还原</b>；
      你的其它配置条目一律保留。<b>不会</b>替你启动 Agent，也<b>不会</b>设置开机自启 ——
      采集由 Agent 自己触发，<b>本页面关掉也照常工作</b>。
    </p>
    <p>
      <button id="ag-install" data-ag="install">装入选中的（接入）</button>
      <button id="ag-uninstall" data-ag="uninstall">卸掉选中的（关闭）</button>
      <button id="ag-refresh" data-ag="refresh">重新检查</button>
      <span class="muted" id="ag-note"></span>
    </p>
    <div id="ag-list"></div>
    <h3>采集历史</h3>
    <p class="muted" id="ag-hist-note"></p>
    <div class="metrics" id="ag-history"></div>
    <h3>已信任项目（始终允许免确认）</h3>
    <p class="muted">在 Agent 对话中选择「始终允许此项目」后，对应目录会列在这里；可随时一键撤销。</p>
    <div id="ag-trusted"></div>
  </section>
</main>
<script>
const ADMIN = { "Content-Type": "application/json", "X-Resolution-Admin": "1" };

function msg(id, text, ok) {
  const el = document.getElementById(id);
  el.className = "msg " + (ok ? "ok" : "err");
  el.textContent = text;
}

async function api(method, path, body) {
  const opt = { method: method, headers: ADMIN };
  if (body !== undefined) opt.body = JSON.stringify(body);
  const r = await fetch(path, opt);
  const t = await r.text();
  let d;
  try { d = JSON.parse(t); } catch (e) { d = { error: t }; }
  if (!r.ok) {
    let m = d.error || ("HTTP " + r.status);
    if (d.errors) m += "  " + d.errors.join("  |  ");
    if (d.conflict_ids) m += "  冲突 id: " + d.conflict_ids.join(", ");
    throw new Error(m);
  }
  return d;
}

document.querySelectorAll("nav button").forEach(function (b) {
  b.onclick = function () {
    document.querySelectorAll("nav button").forEach(function (x) { x.classList.remove("active"); });
    document.querySelectorAll("section").forEach(function (x) { x.classList.remove("active"); });
    b.classList.add("active");
    document.getElementById("tab-" + b.dataset.tab).classList.add("active");
    if (b.dataset.tab === "experiences") { loadExperiences(); }
    if (b.dataset.tab === "failures") { loadFailures(); }
    if (b.dataset.tab === "repairs") { loadRepairs(); }
    if (b.dataset.tab === "dashboard") { loadOverview(); }
    if (b.dataset.tab === "lifecycle") { loadLifecycle(); }
    if (b.dataset.tab === "agents") { loadAgents(); }
  };
});

const esc = function (s) { return String(s === undefined || s === null ? "" : s)
  .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
  .replace(/"/g, "&quot;").replace(/'/g, "&#39;"); };
// P4：带参数的按钮**不再**把值拼进 `onclick="fn('值')"` 这样的 JS 字面量里——那条路需要
// **JS 级**转义（把 `'` 写成 `&#39;` 会解码回一个裸引号 ⇒ 处理器变语法错误、按钮静默失效）。
// 改成写进 `data-*` 属性：`esc()` 管的是 **HTML 上下文**（HTML 解析器先按源码字符切分属性
// 边界、再做实体解码 ⇒ 解出来的引号不会重新终结属性），再由下面那一个委托监听取值调用。
const asList = function (arr) { return "<ul>" + (arr || []).map(function (x) { return "<li>" + esc(x) + "</li>"; }).join("") + "</ul>"; };

function renderTimeline(steps) {
  if (!steps || !steps.length) { return ""; }
  return "<div class='tl'>" + steps.map(function (s) {
    return "<div class='tl-step tl-" + esc(s.state) + "'>" +
      "<span class='tl-dot'></span>" +
      "<span class='tl-label'>" + esc(s.label) + "</span>" +
      "<code class='tl-value'>" + esc(s.value) + "</code></div>";
  }).join("") + "</div>";
}

function trustBadge(level) {
  if (!level) { return ""; }
  const zh = { high: "高", medium: "中", low: "低" }[String(level).toLowerCase()] || "";
  return "<span class='trust trust-" + esc(level) + "'>可信 " + esc(zh) +
    "（" + esc(String(level).toUpperCase()) + "）</span>";
}
function explainHtml(ex, open) {
  if (!ex) { return ""; }
  let h = "<details class='explain'" + (open ? " open" : "") + "><summary>为什么是这个决策（Decision · 来源 " +
    esc(ex.source) + "）</summary>";
  h += "<div><b>" + esc(ex.decision) + "</b> —— " + esc(ex.summary) + "</div>";
  h += "<div class='muted'>轴 1 上下文 = " + esc(ex.context_verdict) + " · 轴 2 修复 = " + esc(ex.repair_verdict) + "</div>";
  if ((ex.reasons || []).length) {
    h += "<div class='muted'>5D 真实判定过的原因</div>" + ex.reasons.map(function (r) {
      return "<div class='reason'><span class='tag'>" + esc(r.axis) + "</span>" + esc(r.text) +
        " <span class='muted'>← 规则 " + esc(r.rule) + "</span></div>";
    }).join("");
  }
  if ((ex.conditions || []).length) {
    h += "<div class='muted'>修复授权条件核对（AUTO_FIX 需要全部满足）</div>" + ex.conditions.map(function (c) {
      const mark = c.ok === true ? "OK" : (c.ok === false ? "未满足" : "未记录");
      const cls = c.ok === true ? "cond-ok" : (c.ok === false ? "cond-no" : "cond-unknown");
      return "<div class='cond " + cls + "'><span class='cond-mark'>" + mark + "</span><code>" +
        esc(c.name) + "</code> 需要 <b>" + esc(c.required) + "</b> · 实际 <b>" +
        esc(c.actual === null || c.actual === undefined ? "-" : c.actual) + "</b></div>";
    }).join("");
  }
  if ((ex.not_auto_fix_because || []).length) {
    h += "<div class='muted'>因此没到 AUTO_FIX</div>" + asList(ex.not_auto_fix_because);
  }
  if (ex.trust) {
    h += "<div class='muted'>依据经验的可信度：" + trustBadge(ex.trust.trust_level) +
      esc(ex.trust.trust_basis || "") + "</div>";
  }
  h += (ex.limits || []).map(function (s) { return "<div class='limit'>⚠ " + esc(s) + "</div>"; }).join("");
  return h + "</details>";
}
function repairCard(r) {
  const tags = "<span class='tag'>" + esc(r.effective_status) + "</span>" +
    (r.outcome ? "<span class='tag'>" + esc(r.outcome) + "</span>" : "") +
    (r.category ? "<span class='tag'>" + esc(r.category) + "</span>" : "") +
    (r.experience_trust ? trustBadge(r.experience_trust.trust_level) : "");
  return "<div class='exp'><h4>" + esc(r.request_id) + " " + tags + "</h4>" +
    "<div class='muted'>" + esc(r.created_at) + " · " + esc(r.fingerprint || "-") +
    (r.target_name ? (" · " + esc(r.ecosystem || "") + "/" + esc(r.target_name)) : "") + "</div>" +
    renderTimeline(r.steps) +
    explainHtml(r.decision_explanation, false) + "</div>";
}
async function loadRepairs() {
  const d = await api("GET", "/api/repairs");
  const el = document.getElementById("repair-list");
  el.innerHTML = d.items.length
    ? d.items.map(repairCard).join("")
    : "<p class='muted'>还没有修复记录。当一次失败被判为 AUTO_FIX 并生成 READY 计划时，这里会出现一张待确认的单子。</p>";
}

async function loadOverview() {
  const d = await api("GET", "/api/dashboard");
  const c = d.counts;
  document.getElementById("cards").innerHTML =
    card(c.captured_failures, "捕获失败", "failures 表") +
    card(c.successful_repairs, "成功修复", "5G 判定 VERIFIED") +
    card(c.pending_confirmations, "待确认", "等你批准，不会自动执行") +
    card(c.learned_experiences, "学习经验", "learned-* 经验");
  document.getElementById("trust-dist").innerHTML =
    trustBadge("high") + " " + c.trust_high + " 条（手写 local）　" +
    trustBadge("medium") + " " + c.trust_medium + " 条（builtin）　" +
    trustBadge("low") + " " + c.trust_low + " 条（learned）" +
    "<div class='muted'>等级来自<b>来源</b>（谁写的），不由成功次数自动提升 —— 这是策略，不是统计推断。</div>";
  const dl = d.recent_decisions || [];
  document.getElementById("recent-decisions").innerHTML = dl.length
    ? dl.map(function (row) {
        const ex = row.explanation || {};
        const unmet = (ex.not_auto_fix_because || []);
        return "<div class='exp'><h4>" + esc(ex.decision) + " " +
          (ex.trust ? trustBadge(ex.trust.trust_level) : "") +
          "<span class='muted'>" + esc(row.at || "-") + "</span></h4>" +
          "<div class='muted'>轴1 " + esc(ex.context_verdict) + " · 轴2 " + esc(ex.repair_verdict) +
          (ex.evidence && ex.evidence.experience_id ? (" · 经验 " + esc(ex.evidence.experience_id)) : "") + "</div>" +
          explainHtml(ex, false) + "</div>";
      }).join("")
    : "<span class='muted'>还没有决策记录（Hook 每判定一次失败会往 runtime/hook.log 写一行）。</span>";
  document.getElementById("recent-repairs").innerHTML = (d.recent_repairs || []).length
    ? d.recent_repairs.slice(0, 5).map(function (r) {
        return "<div class='muted'>" + esc(r.request_id) + " · " + esc(r.effective_status) +
          " · " + esc(r.outcome || "-") + "</div>";
      }).join("")
    : "<span class='muted'>还没有修复记录。</span>";

  const o = await api("GET", "/api/overview");
  const h = o.hook || {};
  const rh = h.resolution_hook;
  document.getElementById("overview-detail").innerHTML =
    "<p><b>Adapter / Hook：</b>" +
      (h.configured ? ("已配置 · 事件 " + esc(rh.event) + " · mode " + esc(rh.mode)) :
       ("<b>未生效</b> (" + esc(h.reason || "hooks.json 里没有 Resolution hook") + ")")) +
      "<br><span class='muted'>" + esc(h.hooks_file) + "</span></p>" +
    "<p><b>存储：</b>SQLite（运行时唯一事实来源）<br><span class='muted'>" + esc((o.storage || {}).db || "") +
      " · schema v" + esc((o.storage || {}).schema_version || "?") + "</span></p>" +
    "<p><b>数据目录：</b>" + esc(o.paths.data_root) +
      "<br><span class='muted'>Seed 输入: " + esc(o.paths.builtin) +
      "<br>交换格式(不再运行时写入): " + esc(o.paths.local) +
      "<br>" + esc(o.paths.failures) + "</span></p>" +
    "<p><b>版本：</b>" + (o.version.git_commit ? esc(o.version.git_commit) : "不可用（" + esc(o.version.source || "无可靠来源") + "）") + "</p>" +
    "<p><b>canonical categories：</b>" + o.canonical_categories.map(function (x) { return "<span class='tag'>" + esc(x) + "</span>"; }).join("") + "</p>" +
    (o.warnings.length ? "<p class='muted'>警告：" + esc(JSON.stringify(o.warnings)) + "</p>" : "");
  window.__cats = o.canonical_categories;
}
function card(n, k, d) {
  if (Array.isArray(n)) {
    return n.map(function (x) { return card(x[0], x[1], x[2]); }).join("");
  }
  return "<div class='metric'><div class='n'>" + esc(n) + "</div><div class='k'>" + esc(k) +
    "</div><div class='d'>" + esc(d || "") + "</div></div>";
}

function expHtml(e, editable, open) {
  const verdicts = "命中 " + (e.matched_count || 0) + " 次　据它生成计划 " + (e.usage_count || 0) +
    " 次　成功 " + (e.success_count || 0) + " / 失败 " + (e.failure_count || 0) +
    " / 被拒 " + (e.rejected_count || 0);
  const stats = "<div><span class='muted'>" + verdicts +
    "　最近验证 " + esc(e.last_verified || "-") +
    (e.last_verified_source === "learned_from" ? "（来自产出它的那次修复）" : "") +
    "　最近使用 " + esc(e.last_used_at || "-") + "</span></div>";
  return "<div class='exp'><h4>" + trustBadge(e.trust_level) + esc(e.title) + "</h4>" +
    "<div><span class='tag'>" + esc(e.id) + "</span><span class='tag'>" + esc(e.category) +
    "</span><span class='tag'>" + esc(e.source || "") + "</span>" +
    "<span class='tag'>" + esc(e.group || "") + "</span>" +
    "<span class='tag'>策略=" + esc((e.repair_policy || {}).mode || "none") + "</span>" +
    "<span class='muted'>创建 " + esc(e.created_at || "") + " · 更新 " + esc(e.updated_at || "-") + "</span></div>" +
    stats +
    "<div class='muted'>" + esc(e.trust_basis || "") + "</div>" +
    "<details" + (open ? " open" : "") + "><summary>详情</summary>" +
    "<b>common_causes</b>" + asList(e.common_causes) +
    "<b>checks</b>" + asList(e.checks) +
    "<b>hints</b>" + asList(e.hints) +
    "</details>" +
    (editable ? `<p><button data-edit="${esc(e.id)}">编辑</button> ` +
      `<button data-del="${esc(e.id)}">删除</button></p>` : "") +
    "</div>";
}

window.__local = [];
async function loadExperiences() {
  const overview = await api("GET", "/api/overview");
  const cats = overview.canonical_categories;
  window.__cats = cats;
  const sel = document.getElementById("f-category");
  if (!sel.options.length) {
    sel.innerHTML = cats.map(function (c) { return "<option value='" + esc(c) + "'>" + esc(c) + "</option>"; }).join("");
  }
  const d = await api("GET", "/api/experiences");
  const g = d.groups || { builtin: [], local: [], learned: [] };
  window.__local = (g.local || []).concat(g.learned || []);
  document.getElementById("exp-counts").textContent =
    "　共 " + ((g.learned || []).length + (g.local || []).length + (g.builtin || []).length) +
    " 条（学出来的 " + ((g.learned || []).length) + " / 本地 " + ((g.local || []).length) +
    " / 内置 " + ((g.builtin || []).length) + "）";
  document.getElementById("learned-list").innerHTML = (g.learned || []).length
    ? g.learned.map(function (e) { return expHtml(e, true, false); }).join("")
    : "<p class='muted'>还没有学出来的经验：任何一次 5G 判定为 VERIFIED 的修复都会自动沉淀一条（learned-*）。</p>";
  document.getElementById("local-list").innerHTML = (g.local || []).length
    ? g.local.map(function (e) { return expHtml(e, true, false); }).join("")
    : "<p class='muted'>当前没有 local experience。</p>";
  document.getElementById("builtin-list").innerHTML =
    (g.builtin || []).map(function (e) { return expHtml(e, false, false); }).join("");
}

window.__editing = null;
function lines(v) { return v.split("\\n").map(function (s) { return s.trim(); }).filter(Boolean); }
function fillForm(e) {
  document.getElementById("f-id").value = e.id;
  document.getElementById("f-id").disabled = true;
  document.getElementById("f-category").value = e.category;
  document.getElementById("f-title").value = e.title;
  document.getElementById("f-causes").value = (e.common_causes || []).join("\\n");
  document.getElementById("f-checks").value = (e.checks || []).join("\\n");
  document.getElementById("f-hints").value = (e.hints || []).join("\\n");
  document.getElementById("exp-submit").textContent = "保存修改";
  document.getElementById("exp-form-note").textContent = "编辑中：" + e.id + "（id / source / created_at 不可修改）";
  window.__editing = e.id;
}
function editLocal(id) {
  const e = window.__local.find(function (x) { return x.id === id; });
  if (e) fillForm(e);
}
function resetForm() {
  document.getElementById("expForm").reset();
  document.getElementById("f-id").disabled = false;
  document.getElementById("exp-submit").textContent = "创建";
  document.getElementById("exp-form-note").textContent = "";
  window.__editing = null;
}

async function saveLocal(ev) {
  ev.preventDefault();
  const payload = {
    category: document.getElementById("f-category").value,
    title: document.getElementById("f-title").value.trim(),
    common_causes: lines(document.getElementById("f-causes").value),
    checks: lines(document.getElementById("f-checks").value),
    hints: lines(document.getElementById("f-hints").value),
  };
  const idv = document.getElementById("f-id").value.trim();
  try {
    if (window.__editing) {
      await api("PUT", "/api/experiences/local/" + encodeURIComponent(window.__editing), payload);
      msg("exp-msg", "已保存修改：" + window.__editing, true);
    } else {
      if (idv) payload.id = idv;
      const r = await api("POST", "/api/experiences/local", payload);
      msg("exp-msg", "已创建：" + r.created.id, true);
    }
    resetForm();
    await loadExperiences();
  } catch (e) {
    msg("exp-msg", "失败：" + e.message, false);
  }
  return false;
}

async function delLocal(id) {
  if (!confirm("确认删除 local experience：" + id + "？")) return;
  try {
    await api("DELETE", "/api/experiences/local/" + encodeURIComponent(id));
    msg("exp-msg", "已删除：" + id, true);
    await loadExperiences();
  } catch (e) {
    msg("exp-msg", "失败：" + e.message, false);
  }
}

function exportLocal() { window.location = "/api/experiences/export"; }

async function importLocal(input) {
  const f = input.files[0];
  if (!f) return;
  const text = await f.text();
  if (!confirm("将追加导入 " + f.name + " 中的 local experiences？（同 id 冲突会使整个导入失败）")) return;
  try {
    const r = await api("POST", "/api/experiences/import", { jsonl: text });
    msg("exp-msg", "导入成功：" + r.imported + " 条，当前共 " + r.total + " 条", true);
    await loadExperiences();
  } catch (e) {
    msg("exp-msg", "导入失败（未写入任何内容）：" + e.message, false);
  } finally {
    input.value = "";
  }
}

async function loadFailures() {
  const d = await api("GET", "/api/failures");
  if (!d.items.length) {
    document.getElementById("failure-list").innerHTML = "<p class='muted'>当前没有 failure 记录。</p>";
    return;
  }
  let h = "<table><tr><th>失败类型（failure_type）</th><th>指纹（fingerprint）</th><th>次数</th><th>首次出现</th><th>最近出现</th><th>操作</th></tr>";
  d.items.forEach(function (f) {
    h += "<tr><td>" + esc(f.failure_type) + "</td><td><code>" + esc(f.fingerprint) + "</code></td><td>" +
      esc(f.count) + "</td><td>" + esc(f.first_seen) + "</td><td>" + esc(f.last_seen) +
      `</td><td><button data-clear="${esc(f.fingerprint)}">清理</button></td></tr>`;
  });
  document.getElementById("failure-list").innerHTML = h + "</table>";
}

async function clearOne(fp) {
  if (!confirm("确认清理这条 failure 记录？")) return;
  if (!confirm("再次确认：清理后该条历史证据将不可恢复。继续？")) return;
  try {
    await api("DELETE", "/api/failures?fingerprint=" + encodeURIComponent(fp));
    msg("fail-msg", "已清理 1 条 failure", true);
    await loadFailures();
  } catch (e) { msg("fail-msg", "失败：" + e.message, false); }
}

async function clearFailures() {
  if (!confirm("确认清理全部 failures 历史记录？")) return;
  if (!confirm("再次确认：全部 failure 历史将被清空且不可恢复。experiences 不受影响。继续？")) return;
  try {
    const r = await api("DELETE", "/api/failures");
    msg("fail-msg", "已清理 " + r.cleared + " 条 failure 记录", true);
    await loadFailures();
  } catch (e) { msg("fail-msg", "失败：" + e.message, false); }
}

// ===========================================================================
// M7 前端阶段：经验的一生（只读）
//   数据全部来自既有的 /api/experiences（experience_groups 已把每条的
//   trust.profile + matched_count + learned_from 一并给出）——**不新增任何 API**。
// ===========================================================================
window.__lc = [];

function lcPolicy(e) {
  const p = e.repair_policy;
  if (p === null || p === undefined) {
    return { state: "none", text: "未声明策略（与 builtin 同权：不会授权修复）" };
  }
  if (typeof p !== "object") {
    return { state: "bad", text: "策略列不是对象（遗留脏值，按最保守处理）：" + String(p).slice(0, 60) };
  }
  if (p.mode === "auto_fix_candidate") {
    return { state: "fix", text: "auto_fix_candidate（满足全部前置条件时可生成修复计划）" };
  }
  if (p.mode === "inject") {
    return { state: "inject", text: "inject（只注入提示，永不生成计划）" };
  }
  return { state: "bad", text: "mode 非法：" + String(p.mode) + "（最保守处理：不授权）" };
}

function lcSteps(e) {
  const pol = lcPolicy(e);
  const neverRefresh = !e.updated_at || e.updated_at === e.created_at;
  const matched = e.matched_count || 0;
  const used = e.usage_count || 0;
  const ok = e.success_count || 0;
  const bad = e.failure_count || 0;
  const rej = e.rejected_count || 0;
  const steps = [
    { label: "学来 / 创建",
      value: String(e.created_at || "-") + (e.group === "learned" ? "　（学出来的）" : ""),
      state: "done" },
    { label: "最近刷新",
      value: neverRefresh ? "从未刷新（与创建同刻）" : String(e.updated_at),
      state: neverRefresh ? "skipped" : "done" },
    { label: "被命中",
      value: matched + " 次（判定时选中它，来自 runtime/hook.log）",
      state: matched > 0 ? "done" : "skipped" },
    { label: "进过确认闸",
      value: used + " 次（据它生成了修复计划）",
      state: used > 0 ? "done" : "skipped" },
    { label: "最近使用",
      value: e.last_used_at ? String(e.last_used_at) : "未被引用过",
      state: e.last_used_at ? "done" : "skipped" },
    { label: "最近验证",
      value: e.last_verified
        ? String(e.last_verified) + (e.last_verified_source === "learned_from" ? "　（来自产出它的那次修复）" : "")
        : "没有 VERIFIED 记录",
      state: e.last_verified ? "done" : "skipped" },
    { label: "结局",
      value: "成功 " + ok + " / 失败 " + bad + " / 被拒 " + rej +
             "　成功率 " + (e.success_rate === null || e.success_rate === undefined
                            ? "-（还没有结局）" : e.success_rate),
      state: bad > 0 ? "failed" : (ok > 0 ? "done" : "skipped") },
    { label: "策略",
      value: pol.text,
      state: pol.state === "bad" ? "failed" : (pol.state === "none" ? "skipped" : "waiting") },
  ];
  if (e.learned_from) {
    steps.splice(1, 0, { label: "溯源", value: "由请求 " + e.learned_from + " 学来", state: "done" });
  }
  return steps;
}

function lcVerdict(e) {
  const pol = lcPolicy(e);
  if (pol.state === "bad") { return { cls: "st-stale", text: "策略非法（最保守）" }; }
  if ((e.matched_count || 0) === 0) { return { cls: "st-never", text: "从未被命中" }; }
  if ((e.failure_count || 0) > 0) { return { cls: "st-stale", text: "有失败结局" }; }
  if ((e.success_count || 0) > 0) { return { cls: "st-ok", text: "有成功结局" }; }
  return { cls: "st-never", text: "只被注入过" };
}

function lcCard(e) {
  const v = lcVerdict(e);
  return "<div class='exp'><h4>" + trustBadge(e.trust_level) + esc(e.title) +
    "<span class='lc-state " + v.cls + "'>" + esc(v.text) + "</span></h4>" +
    "<div><span class='tag'>" + esc(e.id) + "</span><span class='tag'>" + esc(e.category) +
    "</span><span class='tag'>" + esc(e.source || "") + "</span>" +
    "<span class='tag'>" + esc(e.group || "") + "</span></div>" +
    "<div class='muted'>" + esc(e.trust_basis || "") + "</div>" +
    renderTimeline(lcSteps(e)) + "</div>";
}

function lcMatch(e) {
  const f = document.getElementById("lc-filter").value;
  if (f === "refreshed") { return !!e.updated_at && e.updated_at !== e.created_at; }
  if (f === "never_matched") { return (e.matched_count || 0) === 0; }
  if (f === "policy_issue") { const s = lcPolicy(e).state; return s === "none" || s === "bad"; }
  if (f === "learned") { return e.group === "learned" || !!e.learned_from; }
  return true;
}

function renderLifecycle() {
  const all = window.__lc || [];
  const items = all.filter(lcMatch);
  document.getElementById("lc-count").textContent =
    "　显示 " + items.length + " / " + all.length + " 条（按最近活动倒序）";
  document.getElementById("lifecycle-list").innerHTML = items.length
    ? items.map(lcCard).join("")
    : "<p class='muted'>没有符合筛选条件的经验。</p>";
}

async function loadLifecycle() {
  const d = await api("GET", "/api/experiences");
  const g = d.groups || { builtin: [], local: [], learned: [] };
  const all = (g.learned || []).concat(g.local || []).concat(g.builtin || []);
  // 按"最近活动"倒序。created_at / updated_at 都是**秒级同形**字符串（M7-P2-2），
  // 所以可以直接按字典序比较 —— 这正是时间戳精细化换来的能力。
  all.sort(function (a, b) {
    const ka = String(a.updated_at || a.created_at || "");
    const kb = String(b.updated_at || b.created_at || "");
    if (ka === kb) { return String(a.id).localeCompare(String(b.id)); }
    return ka < kb ? 1 : -1;
  });
  window.__lc = all;
  renderLifecycle();
}

// P4：带参数按钮的**唯一**入口 —— 值走 `data-*`（已由 esc() 转义），不拼进 JS 字面量。
document.addEventListener("click", function (ev) {
  const el = ev.target;
  const b = (el && el.closest) ? el.closest("button[data-edit],button[data-del],button[data-clear]") : null;
  if (!b) { return; }
  if (b.dataset.edit !== undefined) { editLocal(b.dataset.edit); }
  else if (b.dataset.del !== undefined) { delLocal(b.dataset.del); }
  else if (b.dataset.clear !== undefined) { clearOne(b.dataset.clear); }
});

const AG_STATES = { "已连接": "ok", "异常": "bad", "未配置": "warn", "未安装": "warn", "未支持": "warn" };

function agCard(a) {
  const note = a.auto_supported === false ? "（尚未接入）" : "";
  return `<div class="exp">
    <h4><input type="checkbox" data-ag-pick value="${esc(a.agent_name)}"> ${esc(a.display_name)}（${esc(a.agent_name)}）${esc(note)}</h4>
    <p>状态：<b class="trust trust-${esc(AG_STATES[a.state] || "")}">${esc(a.state || "?")}</b></p>
    <p class="muted">${esc(a.reason || "")}</p>
    <p class="muted">配置：<code>${esc(a.config_path || "-")}</code>　脚本：<code>${esc(a.script_path || "-")}</code></p>
  </div>`;
}

async function loadAgents() {
  const msg = document.getElementById("ag-msg");
  msg.textContent = "正在检查…";
  let d;
  try {
    d = await api("GET", "/api/agents");
  } catch (e) {
    msg.textContent = "读取失败：" + esc(e && e.message ? e.message : e);
    return;
  }
  const items = d.agents || [];
  renderAgents(items);           // 走 renderAgents：重新检查后**保留已勾选**
  renderTrustedProjects(d.trusted_projects || []);
  const h = d.history || {};
  document.getElementById("ag-hist-note").textContent =
    (h.note || "") + "（数据根 " + (d.data_root || "") + "，本机安装 " + (d.version || "") + "）";
  document.getElementById("ag-history").innerHTML = card([
    [h.failures, "已捕获失败", "failures 表"],
    [h.matched, "经验命中", "判定时被选中"],
    [h.injected, "注入次数", "hook.log 实际回注"],
    [h.resolved, "已解决", "5G 判定 VERIFIED"],
    [h.learned, "新经验", "从成功修复中学到"]
  ]);
  msg.textContent = "";
  document.getElementById("ag-note").textContent =
    "已连接 " + ((d.summary || {}).healthy || 0) + " / " + ((d.summary || {}).total || 0);
}

function renderAgents(list) {
  const box = document.getElementById("ag-list");
  if (!list || !list.length) {
    box.innerHTML = "<p class='muted'>没有可管理的 Agent。</p>";
    return;
  }
  const keep = Array.from(document.querySelectorAll("[data-ag-pick]"))
    .filter(function (x) { return x.checked; })
    .map(function (x) { return x.value; });
  box.innerHTML = list.map(agCard).join("");
  keep.forEach(function (n) {
    const el = box.querySelector('[data-ag-pick][value="' + n + '"]');
    if (el) { el.checked = true; }
  });
}

async function agAct(action) {
  const msg = document.getElementById("ag-msg");
  if (action === "refresh") {
    msg.textContent = "正在重新检查…";
    await loadAgents();
    msg.textContent = "已重新检查。";
    return;
  }
  const picked = Array.from(document.querySelectorAll("[data-ag-pick]"))
    .filter(function (x) { return x.checked; })
    .map(function (x) { return x.value; });
  if (!picked.length) { msg.textContent = "先勾选至少一个 Agent。"; return; }
  msg.textContent = "正在处理…";
  try {
    const r = await api("POST", "/api/agents", { action: action, agents: picked });
    const bad = (r.failed || []).join("、");
    msg.textContent = (r.ok ? "完成：" : "部分完成（失败：" + bad + "）：")
      + "成功 " + ((r.succeeded || []).join("、") || "无");
    renderAgents(r.agents || []);
    document.getElementById("ag-note").textContent = msg.textContent;
  } catch (e) {
    msg.textContent = "操作失败：" + esc(e && e.message ? e.message : e);
  }
}

function renderTrustedProjects(list) {
  const box = document.getElementById("ag-trusted");
  if (!box) { return; }
  if (!list || !list.length) {
    box.innerHTML = "<p class='muted'>当前没有永久免确认的项目（在 Agent 对话授权时选「始终允许此项目」后会出现在这里）。</p>";
    return;
  }
  box.innerHTML = list.map(function (p) {
    const root = p.project_root || p.normalized_root || "";
    return `<div class="exp">
      <h4><code>${esc(root)}</code> <span class="trust trust-ok">始终允许</span></h4>
      <p class="muted">授权时间：${esc(p.granted_at || "-")}</p>
      <p><button data-del-proj="${esc(root)}">撤销免确认</button></p>
    </div>`;
  }).join("");
}

async function revokeTrustedProject(projectRoot) {
  if (!confirm("确认撤销该项目的永久免确认权限？\\n" + projectRoot)) return;
  const msg = document.getElementById("ag-msg");
  try {
    const r = await api("POST", "/api/agents", { action: "revoke_project", project_root: projectRoot });
    renderTrustedProjects(r.trusted_projects || []);
    msg.className = "msg ok";
    msg.textContent = "已撤销免确认：" + projectRoot;
  } catch (e) {
    msg.className = "msg err";
    msg.textContent = "撤销失败：" + esc(e && e.message ? e.message : e);
  }
}

document.addEventListener("click", function (ev) {
  const b = ev.target && ev.target.closest ? ev.target.closest("[data-ag]") : null;
  if (b) { agAct(b.dataset.ag); return; }
  const rp = ev.target && ev.target.closest ? ev.target.closest("[data-del-proj]") : null;
  if (rp) { revokeTrustedProject(rp.dataset.delProj); }
});

loadOverview();
</script>
</body>
</html>
"""


if __name__ == "__main__":
    sys.exit(main())
