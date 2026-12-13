#!/usr/bin/env python3
"""Resolution 通用 MCP Server（stdio / JSON-RPC 2.0，零第三方依赖）。

让任何支持 Model Context Protocol 的 Agent（Antigravity、Claude Code、Codex、Cursor 等）
无需依赖宿主私有 Hook 格式，即可直接查询历史失败记忆、记录新失败并查看待人工确认的修复计划。

红线与既有一致：
- 只提供证据与排查方向，绝不自动执行任何修复命令；
- 复用 `adapters.wiring` 与 `core` 既有链路，不复制判定、指纹或脱敏逻辑；
- 数据根遵循 `RESOLUTION_ROOT`（未设置时回退到代码根）。
"""

import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
CODE_ROOT = os.path.abspath(os.path.join(HERE, ".."))
if CODE_ROOT not in sys.path:
    sys.path.insert(0, CODE_ROOT)

from adapters import approval_policy, base, wiring  # noqa: E402
from core.experience import TYPE_TO_CATEGORY  # noqa: E402
from core.fingerprint import analyze  # noqa: E402
from core.inject import build_injection  # noqa: E402
from core.redaction import redact_value  # noqa: E402
from core.store import ResolutionStore  # noqa: E402
from core.store.repositories.experiences import CategoryMatcher  # noqa: E402

PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "resolution-mcp", "version": "1.0.0"}

TOOLS = [
    {
        "name": "record_failure",
        "description": (
            "Record a failed tool/command execution into Resolution's local failure memory, "
            "run redaction and deterministic fingerprinting, and return matching historical "
            "evidence / troubleshooting hints (never auto-executes repairs)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "tool_name": {"type": "string", "description": "Tool or command runner name (e.g. Bash, terminal, run_command)."},
                "error_text": {"type": "string", "description": "Stderr or error output from the failed execution."},
                "command": {"type": "string", "description": "Optional command string that failed."},
                "cwd": {"type": "string", "description": "Optional working directory."},
                "session_id": {"type": "string", "description": "Optional session identifier for injection deduplication."},
                "host": {"type": "string", "description": "Optional host label (default: mcp)."},
            },
            "required": ["error_text"],
        },
    },
    {
        "name": "query_failure_memory",
        "description": (
            "Read-only lookup of Resolution's local failure memory and experience base for a "
            "given error output without mutating failure counts."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "error_text": {"type": "string", "description": "Stderr or error output to fingerprint and look up."},
                "tool_name": {"type": "string", "description": "Optional tool name (default: Bash)."},
                "command": {"type": "string", "description": "Optional command string."},
            },
            "required": ["error_text"],
        },
    },
    {
        "name": "list_pending_repairs",
        "description": (
            "List recent repair plans in Resolution's confirmation gate (read-only). "
            "Present plan details to the user and ask for explicit approval before calling approve_repair or reject_repair."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "status": {
                    "type": "string",
                    "description": "Optional status filter (e.g. PENDING, APPROVED, REJECTED). Defaults to PENDING.",
                },
                "limit": {"type": "integer", "description": "Maximum number of items to return (default: 20)."},
            },
        },
    },
    {
        "name": "approve_repair",
        "description": (
            "Approve and execute (via confirm.py + 5F/5G allowlisted executor & verifier) a PENDING repair plan. "
            "Supports three approval scopes: 'once' (default), 'session' (this conversation + project_root), "
            "or 'always_project' (persistently trust this project_root). "
            "CRITICAL: For an untrusted project_root, first ask the user with the 4 options "
            "(Allow once / Allow for this session / Always allow this project / Reject) and pass human_confirmed=true "
            "along with their chosen approval_scope. Once a project_root is trusted in session or policy, subsequent "
            "repairs for that same project_root are authorized without asking again."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "request_id": {"type": "string", "description": "Confirmation request ID (e.g. req-...)."},
                "project_root": {"type": "string", "description": "Absolute path to the project directory containing the dependency declaration."},
                "human_confirmed": {"type": "boolean", "description": "Set true when the user explicitly approved this repair or scope in conversation."},
                "approval_scope": {
                    "type": "string",
                    "enum": ["once", "session", "always_project"],
                    "description": "Approval scope: 'once' (only this request), 'session' (current session + project_root), or 'always_project' (persistently trust this project_root).",
                },
                "session_id": {"type": "string", "description": "Optional conversation/session ID used to scope 'session' approvals."},
                "python_path": {"type": "string", "description": "Optional Python interpreter path for Python dependency installs."},
                "no_run": {"type": "boolean", "description": "Approve status only without executing immediately (default: false)."},
            },
            "required": ["request_id", "project_root"],
        },
    },
    {
        "name": "reject_repair",
        "description": (
            "Reject a PENDING repair plan in Resolution's confirmation gate so it will never execute. "
            "Only call this AFTER the user explicitly chooses to reject the plan (human_confirmed must be true)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "request_id": {"type": "string", "description": "Confirmation request ID (e.g. req-...)."},
                "human_confirmed": {"type": "boolean", "description": "Must be true, certifying the human user explicitly rejected this repair in conversation."},
            },
            "required": ["request_id", "human_confirmed"],
        },
    },
    {
        "name": "manage_approval_policy",
        "description": (
            "List or revoke persistently trusted project_root paths ('always_project' auto-approval policy) "
            "stored in Resolution's local runtime policy file."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["list", "revoke"],
                    "description": "Action: 'list' trusted projects, or 'revoke' auto-approval for a project_root.",
                },
                "project_root": {"type": "string", "description": "Project path to revoke (required when action='revoke')."},
            },
            "required": ["action"],
        },
    },
]


VALID_APPROVAL_SCOPES = ("once", "session", "always_project")
_SESSION_TRUSTED_PROJECTS = set()


def _data_root():
    return wiring.DATA_ROOT if not os.environ.get("RESOLUTION_ROOT") else os.environ["RESOLUTION_ROOT"]


def _tool_record_failure(args):
    error_text = str(args.get("error_text") or "")
    if not error_text.strip():
        return {"ok": False, "error": "error_text is required"}, True

    tool_name = str(args.get("tool_name") or "Bash")
    command = args.get("command")
    cwd = args.get("cwd") or os.getcwd()
    session_id = args.get("session_id")
    host = str(args.get("host") or "mcp")
    tool_input = {"command": command} if command else {}

    raw_host_obj = {
        "tool_name": tool_name,
        "tool_input": tool_input,
        "tool_response": {"stderr": error_text, "exit_code": 1},
        "cwd": cwd,
        "session_id": session_id,
    }
    prep = wiring.prepare(raw_host_obj, mode="inject")
    safe_raw = prep.get("safe") if isinstance(prep.get("safe"), dict) else {}
    safe_input = safe_raw.get("tool_input") if isinstance(safe_raw.get("tool_input"), dict) else {}
    safe_resp = safe_raw.get("tool_response") if isinstance(safe_raw.get("tool_response"), dict) else {}
    safe_text = str(safe_resp.get("stderr") or "")

    event = base.AgentEvent(
        raw=safe_raw,
        tool_name=tool_name,
        tool_input=safe_input,
        tool_result_text=safe_text,
        session_id=session_id,
        turn_id=None,
        tool_use_id=None,
        host=host,
        cwd=cwd,
    )

    injected = []
    wiring.handle(event, mode="inject", prep=prep, emit=injected.append)

    fp = analyze(tool_name, safe_input, safe_text)
    inf = fp.get("inference") if isinstance(fp, dict) else {}
    return {
        "ok": True,
        "failure_type": inf.get("failure_type"),
        "fingerprint": inf.get("fingerprint"),
        "injected": bool(injected),
        "guidance": injected[0] if injected else "",
    }, False


def _tool_query_failure_memory(args):
    error_text = str(args.get("error_text") or "")
    if not error_text.strip():
        return {"ok": False, "error": "error_text is required"}, True

    tool_name = str(args.get("tool_name") or "Bash")
    command = args.get("command")
    tool_input = redact_value({"command": command} if command else {})
    safe_text = str(redact_value(error_text))

    fp = analyze(tool_name, tool_input, safe_text)
    inf = fp.get("inference") if isinstance(fp, dict) else {}
    failure_type = inf.get("failure_type")
    fingerprint = inf.get("fingerprint")

    store = ResolutionStore(_data_root())
    try:
        prev = store.failures.get(fingerprint) if fingerprint else None
        matcher = CategoryMatcher(store.conn, TYPE_TO_CATEGORY)
        exp = matcher.match_one(failure_type, fingerprint) if failure_type else None
    finally:
        store.close()

    guidance = ""
    if prev or exp:
        guidance = build_injection(prev, fingerprint, exp) or ""

    return {
        "ok": True,
        "failure_type": failure_type,
        "fingerprint": fingerprint,
        "history_count": prev.get("count", 0) if prev else 0,
        "experience_id": exp.get("id") if exp else None,
        "guidance": guidance,
    }, False


def _tool_list_pending_repairs(args):
    status_filter = args.get("status", "pending")
    limit = int(args.get("limit") or 20)
    limit = max(1, min(limit, 100))

    store = ResolutionStore(_data_root())
    try:
        rows = store.repairs.confirmations(limit=200)
    finally:
        store.close()

    want = str(status_filter or "").strip().lower()
    if want and want != "all":
        rows = [
            r for r in rows
            if str(r.effective_status() if hasattr(r, "effective_status") else getattr(r, "status", "")).lower() == want
        ]

    items = []
    for r in rows[:limit]:
        plan = r.plan if getattr(r, "has_plan", False) and isinstance(r.plan, dict) else {}
        tgt = plan.get("target") if isinstance(plan.get("target"), dict) else {}
        acts = [
            {"kind": a.get("kind"), "intent": a.get("intent")}
            for a in (plan.get("actions") or ())
            if isinstance(a, dict)
        ]
        eff_status = r.effective_status() if hasattr(r, "effective_status") else getattr(r, "status", None)
        items.append({
            "request_id": r.request_id,
            "status": eff_status,
            "fingerprint": r.fingerprint,
            "repair_plan_id": r.repair_plan_id,
            "experience_id": r.experience_id,
            "created_at": r.created_at,
            "reason": r.reason,
            "target": {"ecosystem": tgt.get("ecosystem"), "name": tgt.get("name")} if tgt else None,
            "actions": acts,
        })
    return {"ok": True, "count": len(items), "items": items}, False


def _run_confirm(confirm_args):
    confirm_py = os.path.join(CODE_ROOT, "confirm.py")
    env = dict(os.environ)
    env["RESOLUTION_ROOT"] = _data_root()
    env["PYTHONUTF8"] = "1"
    proc = subprocess.run(
        [sys.executable, confirm_py] + list(confirm_args),
        cwd=CODE_ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return {
        "ok": proc.returncode == 0,
        "exit_code": proc.returncode,
        "stdout": (proc.stdout or "").strip(),
        "stderr": (proc.stderr or "").strip(),
    }, (proc.returncode != 0)


def _tool_approve_repair(args):
    request_id = str(args.get("request_id") or "").strip()
    project_root = str(args.get("project_root") or "").strip()
    if not request_id:
        return {"ok": False, "error": "request_id is required"}, True
    no_run = bool(args.get("no_run", False))
    if not no_run and not project_root:
        return {"ok": False, "error": "project_root is required unless no_run=true"}, True

    scope = str(args.get("approval_scope") or "once").strip().lower()
    if scope not in VALID_APPROVAL_SCOPES:
        return {"ok": False, "error": f"invalid approval_scope: {scope}"}, True

    root = _data_root()
    session_key = str(args.get("session_id") or "__default__")
    norm_root = approval_policy.norm_project_root(project_root)
    human_confirmed = args.get("human_confirmed") is True

    authorized_by = None
    if human_confirmed:
        authorized_by = f"human:{scope}"
        if norm_root:
            if scope == "session":
                _SESSION_TRUSTED_PROJECTS.add((session_key, norm_root))
            elif scope == "always_project":
                approval_policy.grant_project(root, project_root)
    elif norm_root and (session_key, norm_root) in _SESSION_TRUSTED_PROJECTS:
        authorized_by = "policy:session"
    elif norm_root and approval_policy.is_trusted(root, project_root):
        authorized_by = "policy:always_project"
    else:
        return {
            "ok": False,
            "needs_human_confirmation": True,
            "error": (
                "Explicit user approval required for this project_root. Ask the user to choose: "
                "once / session / always_project / reject, then retry with human_confirmed=true."
            ),
        }, True

    cmd = ["approve", request_id]
    if project_root:
        cmd += ["--project-root", project_root]
    if args.get("python_path"):
        cmd += ["--python-path", str(args["python_path"]).strip()]
    if no_run:
        cmd.append("--no-run")
    payload, is_err = _run_confirm(cmd)
    payload["authorized_by"] = authorized_by
    return payload, is_err


def _tool_reject_repair(args):
    if args.get("human_confirmed") is not True:
        return {"ok": False, "error": "human_confirmed must be true after explicit user rejection in conversation"}, True
    request_id = str(args.get("request_id") or "").strip()
    if not request_id:
        return {"ok": False, "error": "request_id is required"}, True
    return _run_confirm(["reject", request_id])


def _tool_manage_approval_policy(args):
    action = str(args.get("action") or "").strip().lower()
    root = _data_root()
    if action == "list":
        items = approval_policy.load_policy(root).get("trusted_projects", [])
        return {
            "ok": True,
            "trusted_projects": items,
            "session_trusted_count": len(_SESSION_TRUSTED_PROJECTS),
        }, False
    if action == "revoke":
        project_root = str(args.get("project_root") or "").strip()
        if not project_root:
            return {"ok": False, "error": "project_root is required for revoke"}, True
        norm_root = approval_policy.norm_project_root(project_root)
        removed = approval_policy.revoke_project(root, project_root)
        removed_session = 0
        for key in list(_SESSION_TRUSTED_PROJECTS):
            if key[1] == norm_root:
                _SESSION_TRUSTED_PROJECTS.discard(key)
                removed_session += 1
        return {
            "ok": True,
            "revoked_persistent": removed,
            "revoked_session": removed_session,
        }, False
    return {"ok": False, "error": f"unknown action: {action}"}, True


def handle_request(req):
    """处理单条 JSON-RPC 2.0 请求；通知类请求返回 None。"""
    if not isinstance(req, dict):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}

    req_id = req.get("id")
    method = req.get("method")
    params = req.get("params") if isinstance(req.get("params"), dict) else {}

    if method == "notifications/initialized" or req_id is None:
        return None

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": SERVER_INFO,
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}

    if method == "tools/call":
        name = params.get("name")
        arguments = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        try:
            if name == "record_failure":
                payload, is_err = _tool_record_failure(arguments)
            elif name == "query_failure_memory":
                payload, is_err = _tool_query_failure_memory(arguments)
            elif name == "list_pending_repairs":
                payload, is_err = _tool_list_pending_repairs(arguments)
            elif name == "approve_repair":
                payload, is_err = _tool_approve_repair(arguments)
            elif name == "reject_repair":
                payload, is_err = _tool_reject_repair(arguments)
            elif name == "manage_approval_policy":
                payload, is_err = _tool_manage_approval_policy(arguments)
            else:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Unknown tool: {name}"},
                }
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}],
                    "isError": is_err,
                },
            }
        except Exception as e:  # noqa: BLE001
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps({"ok": False, "error": f"{type(e).__name__}: {e}"}, ensure_ascii=False)}],
                    "isError": True,
                },
            }

    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def serve_stdio(stdin=None, stdout=None):
    in_stream = stdin or sys.stdin
    out_stream = stdout or sys.stdout
    for raw_line in in_stream:
        line = raw_line.strip().lstrip("\ufeff")
        if not line:
            continue
        try:
            req = json.loads(line)
        except Exception:  # noqa: BLE001
            resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
        else:
            resp = handle_request(req)
        if resp is not None:
            out_stream.write(json.dumps(resp, ensure_ascii=False) + "\n")
            out_stream.flush()


if __name__ == "__main__":
    serve_stdio()
