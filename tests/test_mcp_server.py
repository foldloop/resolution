"""MCP Server 基础协议与工具测试。"""

import io
import json
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from core import confirmation as C  # noqa: E402
from core.store import ResolutionStore  # noqa: E402

TMP_ROOT = tempfile.mkdtemp(prefix="rslv-mcp-")
os.environ["RESOLUTION_ROOT"] = TMP_ROOT

# 必须在设置 RESOLUTION_ROOT 之后导入 adapters.wiring / mcp_server
from adapters import mcp_server  # noqa: E402

passed = 0
failed = 0


def check(name, cond, detail=""):
    global passed, failed
    if cond:
        passed += 1
        print(f"[PASS] {name}")
    else:
        failed += 1
        print(f"[FAIL] {name}" + (f" :: {detail}" if detail else ""))


# 初始化空库与种子经验
store = ResolutionStore(TMP_ROOT)
store.close()

# 1. initialize + tools/list
init_resp = mcp_server.handle_request({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
check("M1 initialize 返回协议版本与 tools 能力",
      init_resp and init_resp["result"]["protocolVersion"] == mcp_server.PROTOCOL_VERSION
      and "tools" in init_resp["result"]["capabilities"])

notif_resp = mcp_server.handle_request({"jsonrpc": "2.0", "method": "notifications/initialized"})
check("M2 notifications/initialized 无响应", notif_resp is None)

list_resp = mcp_server.handle_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
tool_names = [t["name"] for t in list_resp["result"]["tools"]]
check("M3 tools/list 包含六个标准工具",
      tool_names == [
          "record_failure",
          "query_failure_memory",
          "list_pending_repairs",
          "approve_repair",
          "reject_repair",
          "manage_approval_policy",
      ],
      str(tool_names))

# 2. record_failure 首次与二次命中
err_sample = "ModuleNotFoundError: No module named 'requests'"
rec1 = mcp_server.handle_request({
    "jsonrpc": "2.0",
    "id": 3,
    "method": "tools/call",
    "params": {
        "name": "record_failure",
        "arguments": {
            "tool_name": "Bash",
            "command": "python app.py",
            "error_text": err_sample,
            "session_id": "mcp-s1",
        },
    },
})
p1 = json.loads(rec1["result"]["content"][0]["text"])
check("M4 record_failure 识别 PYTHON_DEP 并返回指纹",
      p1["ok"] is True and p1["failure_type"] == "PYTHON_DEP" and bool(p1["fingerprint"]),
      str(p1))

# 3. query_failure_memory 只读查询不递增计数
q1 = mcp_server.handle_request({
    "jsonrpc": "2.0",
    "id": 4,
    "method": "tools/call",
    "params": {
        "name": "query_failure_memory",
        "arguments": {"tool_name": "Bash", "command": "python app.py", "error_text": err_sample},
    },
})
pq1 = json.loads(q1["result"]["content"][0]["text"])
check("M5 query_failure_memory 命中历史计数=1 且返回引导文本",
      pq1["ok"] is True and pq1["history_count"] == 1 and bool(pq1["guidance"]),
      str(pq1))

# 4. 创建真实 PENDING 确认请求并验证 list_pending_repairs / approve_repair / reject_repair
st2 = ResolutionStore(TMP_ROOT)
req_a = st2.repairs.create_confirmation(C.ConfirmationRequest(
    request_id="",
    repair_plan_id="rp-mcp-test-a",
    experience_id="local-mcp-test",
    reason=C.REASON_AUTO_FIX_PLAN_READY,
    created_at=C.now_iso(),
    status=C.STATUS_PENDING,
    plan={
        "plan_version": "5E-v1",
        "category": "dependency",
        "target": {"ecosystem": "python", "name": "requests", "from_declaration": True},
        "actions": [{"kind": "PY_INSTALL_FROM_DECLARATION", "intent": "install", "requires_confirmation": True}],
    },
    fingerprint="PYTHON_DEP|requests",
))
req_b = st2.repairs.create_confirmation(C.ConfirmationRequest(
    request_id="",
    repair_plan_id="rp-mcp-test-b",
    experience_id="local-mcp-test",
    reason=C.REASON_AUTO_FIX_PLAN_READY,
    created_at=C.now_iso(),
    status=C.STATUS_PENDING,
    plan={
        "plan_version": "5E-v1",
        "category": "dependency",
        "target": {"ecosystem": "node", "name": "lodash", "from_declaration": True},
        "actions": [{"kind": "NODE_INSTALL_LOCKFILE", "intent": "install", "requires_confirmation": True}],
    },
    fingerprint="NODE_DEP|lodash",
))
st2.close()

rep = mcp_server.handle_request({
    "jsonrpc": "2.0",
    "id": 5,
    "method": "tools/call",
    "params": {"name": "list_pending_repairs", "arguments": {}},
})
prep = json.loads(rep["result"]["content"][0]["text"])
check("M6 list_pending_repairs 返回两条 PENDING 请求且含 target/actions 摘要",
      prep["ok"] is True and prep["count"] == 2
      and prep["items"][0]["target"] is not None and len(prep["items"][0]["actions"]) == 1,
      str(prep))

# 5. approve_repair 未传 human_confirmed=true 必须拒绝
deny_app = mcp_server.handle_request({
    "jsonrpc": "2.0",
    "id": 6,
    "method": "tools/call",
    "params": {
        "name": "approve_repair",
        "arguments": {"request_id": req_a, "project_root": TMP_ROOT, "human_confirmed": False},
    },
})
pdeny = json.loads(deny_app["result"]["content"][0]["text"])
check("M7 approve_repair 未获人工确认时 fail-closed 拒绝",
      deny_app["result"]["isError"] is True and pdeny["ok"] is False,
      str(pdeny))

# 6. approve_repair 传 human_confirmed=true + no_run=true 成功批准
ok_app = mcp_server.handle_request({
    "jsonrpc": "2.0",
    "id": 7,
    "method": "tools/call",
    "params": {
        "name": "approve_repair",
        "arguments": {
            "request_id": req_a,
            "project_root": TMP_ROOT,
            "human_confirmed": True,
            "no_run": True,
        },
    },
})
pok_app = json.loads(ok_app["result"]["content"][0]["text"])
check("M8 approve_repair 人工确认后成功转为 APPROVED",
      pok_app["ok"] is True and pok_app["exit_code"] == 0 and "APPROVED" in pok_app["stdout"],
      str(pok_app))

# 7. reject_repair 传 human_confirmed=true 成功拒绝
ok_rej = mcp_server.handle_request({
    "jsonrpc": "2.0",
    "id": 8,
    "method": "tools/call",
    "params": {
        "name": "reject_repair",
        "arguments": {"request_id": req_b, "human_confirmed": True},
    },
})
pok_rej = json.loads(ok_rej["result"]["content"][0]["text"])
check("M9 reject_repair 人工拒绝后成功转为 REJECTED",
      pok_rej["ok"] is True and pok_rej["exit_code"] == 0 and "REJECTED" in pok_rej["stdout"],
      str(pok_rej))

# 8. 三档授权：session 授权仅覆盖同 session + 同 project_root
st3 = ResolutionStore(TMP_ROOT)
def _mk_req(plan_id):
    return st3.repairs.create_confirmation(C.ConfirmationRequest(
        request_id="",
        repair_plan_id=plan_id,
        experience_id="local-mcp-test",
        reason=C.REASON_AUTO_FIX_PLAN_READY,
        created_at=C.now_iso(),
        status=C.STATUS_PENDING,
        plan={
            "plan_version": "5E-v1",
            "category": "dependency",
            "target": {"ecosystem": "python", "name": "requests", "from_declaration": True},
            "actions": [{"kind": "PY_INSTALL_FROM_DECLARATION", "intent": "install", "requires_confirmation": True}],
        },
        fingerprint="PYTHON_DEP|requests",
    ))

req_s1 = _mk_req("rp-mcp-sess-1")
req_s2 = _mk_req("rp-mcp-sess-2")
req_s3 = _mk_req("rp-mcp-sess-3")
req_p1 = _mk_req("rp-mcp-perm-1")
req_p2 = _mk_req("rp-mcp-perm-2")
req_p3 = _mk_req("rp-mcp-perm-3")
st3.close()

proj_a = os.path.join(TMP_ROOT, "proj_a")
proj_b = os.path.join(TMP_ROOT, "proj_b")
os.makedirs(proj_a, exist_ok=True)
os.makedirs(proj_b, exist_ok=True)

r_s1 = mcp_server.handle_request({
    "jsonrpc": "2.0", "id": 11, "method": "tools/call",
    "params": {"name": "approve_repair", "arguments": {
        "request_id": req_s1, "project_root": proj_a, "human_confirmed": True,
        "approval_scope": "session", "session_id": "conv-1", "no_run": True,
    }},
})
ps1 = json.loads(r_s1["result"]["content"][0]["text"])
r_s2 = mcp_server.handle_request({
    "jsonrpc": "2.0", "id": 12, "method": "tools/call",
    "params": {"name": "approve_repair", "arguments": {
        "request_id": req_s2, "project_root": proj_a, "human_confirmed": False,
        "session_id": "conv-1", "no_run": True,
    }},
})
ps2 = json.loads(r_s2["result"]["content"][0]["text"])
r_s3_other = mcp_server.handle_request({
    "jsonrpc": "2.0", "id": 13, "method": "tools/call",
    "params": {"name": "approve_repair", "arguments": {
        "request_id": req_s3, "project_root": proj_b, "human_confirmed": False,
        "session_id": "conv-1", "no_run": True,
    }},
})
check("M11 session 授权允许同会话同项目免重复询问，不同项目仍拒绝",
      ps1["ok"] is True and ps2["ok"] is True and ps2.get("authorized_by") == "policy:session"
      and r_s3_other["result"]["isError"] is True,
      f"ps1={ps1} ps2={ps2} other={r_s3_other}")

# 9. always_project 持久化授权，清掉内存 session 状态仍生效；revoke 后立即失效
r_p1 = mcp_server.handle_request({
    "jsonrpc": "2.0", "id": 14, "method": "tools/call",
    "params": {"name": "approve_repair", "arguments": {
        "request_id": req_p1, "project_root": proj_b, "human_confirmed": True,
        "approval_scope": "always_project", "no_run": True,
    }},
})
mcp_server._SESSION_TRUSTED_PROJECTS.clear()
r_p2 = mcp_server.handle_request({
    "jsonrpc": "2.0", "id": 15, "method": "tools/call",
    "params": {"name": "approve_repair", "arguments": {
        "request_id": req_p2, "project_root": proj_b, "human_confirmed": False, "no_run": True,
    }},
})
pp2 = json.loads(r_p2["result"]["content"][0]["text"])
check("M12 always_project 持久化信任在清掉会话缓存后仍生效",
      pp2["ok"] is True and pp2.get("authorized_by") == "policy:always_project",
      str(pp2))

pol_list = json.loads(mcp_server.handle_request({
    "jsonrpc": "2.0", "id": 16, "method": "tools/call",
    "params": {"name": "manage_approval_policy", "arguments": {"action": "list"}},
})["result"]["content"][0]["text"])
pol_rev = json.loads(mcp_server.handle_request({
    "jsonrpc": "2.0", "id": 17, "method": "tools/call",
    "params": {"name": "manage_approval_policy", "arguments": {"action": "revoke", "project_root": proj_b}},
})["result"]["content"][0]["text"])
r_p3 = mcp_server.handle_request({
    "jsonrpc": "2.0", "id": 18, "method": "tools/call",
    "params": {"name": "approve_repair", "arguments": {
        "request_id": req_p3, "project_root": proj_b, "human_confirmed": False, "no_run": True,
    }},
})
check("M13 manage_approval_policy 支持 list 与 revoke，撤销后重新拒绝未确认请求",
      pol_list["ok"] is True and len(pol_list["trusted_projects"]) == 1
      and pol_rev["revoked_persistent"] == 1 and r_p3["result"]["isError"] is True,
      f"list={pol_list} rev={pol_rev} p3={r_p3}")

# 10. serve_stdio 端到端行协议
buf_in = io.StringIO(
    json.dumps({"jsonrpc": "2.0", "id": 10, "method": "ping"}) + "\n"
    + "{broken json\n"
)
buf_out = io.StringIO()
mcp_server.serve_stdio(buf_in, buf_out)
lines = [json.loads(x) for x in buf_out.getvalue().strip().splitlines()]
check("M10 serve_stdio 正确响应 ping 并容错坏 JSON",
      len(lines) == 2 and lines[0]["result"] == {} and lines[1]["error"]["code"] == -32700,
      str(lines))

print(f"===== {passed}/{passed + failed} PASS =====")
sys.exit(0 if failed == 0 else 1)
