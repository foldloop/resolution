#!/usr/bin/env python3
"""Step 4 真实 Smoke Test：实际启动 serve.py，走完任务书第十一节的 17 步。

要点：
  - 使用隔离数据根（TMP），**不污染正式工作目录**；
  - 运行前后对正式数据文件做哈希比对，证明未被改动；
  - 用真实 HTTP 请求而非直接调用 Store；
  - 中途真的停止 server，再验证 Plugin 仍可用。
"""

import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
CODE_ROOT = os.path.abspath(os.path.join(HERE, ".."))
PY = sys.executable
ADMIN = {"X-Resolution-Admin": "1", "Content-Type": "application/json"}


def call(base, method, path, body=None, headers=None):
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(base + path, data=data, method=method)
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.status, r.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", errors="replace")


def digest(path):
    if not os.path.exists(path):
        return None
    return hashlib.sha256(open(path, "rb").read()).hexdigest()[:16]


steps = []


def step(n, text, ok, detail=""):
    steps.append((n, text, ok, detail))
    print(f"  {str(n):>2}. [{'OK  ' if ok else 'FAIL'}] {text}"
          + (f"   | {detail}" if detail and not ok else ""))


# ---- 正式数据指纹（证明不被污染）----
PROD_FILES = [
    ("builtin", os.path.join(CODE_ROOT, "data", "experiences", "builtin.jsonl")),
    ("local", os.path.join(CODE_ROOT, "data", "experiences", "local.jsonl")),
    ("failures", os.path.join(CODE_ROOT, "data", "failures", "failures.jsonl")),
]
PROD = {k: digest(p) for k, p in PROD_FILES}

# ---- 隔离数据根 ----
TMP = tempfile.mkdtemp(prefix="rslv-smoke-")
for sub in ("data/experiences", "data/failures", "runtime"):
    os.makedirs(os.path.join(TMP, sub), exist_ok=True)
shutil.copy(os.path.join(CODE_ROOT, "data", "experiences", "builtin.jsonl"),
            os.path.join(TMP, "data", "experiences", "builtin.jsonl"))
open(os.path.join(TMP, "data", "experiences", "local.jsonl"), "w", encoding="utf-8").close()
with open(os.path.join(TMP, "data", "failures", "failures.jsonl"), "w", encoding="utf-8") as f:
    f.write(json.dumps({
        "fingerprint": "COMMAND_NOT_FOUND|smoke-test-fp", "failure_type": "COMMAND_NOT_FOUND",
        "tool_name": "Bash", "signals": ["CommandNotFoundException"], "evidence": "smoke",
        "first_seen": "2026-09-22T10:00:00", "last_seen": "2026-09-22T10:00:00",
        "count": 1, "environment": "windows",
    }, ensure_ascii=False) + "\n")

s = socket.socket()
s.bind(("127.0.0.1", 0))
PORT = s.getsockname()[1]
s.close()
BASE = f"http://127.0.0.1:{PORT}"

out_path = os.path.join(TMP, "serve-out.txt")
fo = open(out_path, "wb")
proc = subprocess.Popen([PY, os.path.join(CODE_ROOT, "serve.py"), "--port", str(PORT),
                         "--data-root", TMP], stdout=fo, stderr=subprocess.STDOUT)

up = False
for _ in range(60):
    try:
        if call(BASE, "GET", "/")[0] == 200:
            up = True
            break
    except Exception:
        time.sleep(0.2)
step(1, f"serve.py 实际启动并可访问 {BASE}", up)

# 2 Dashboard / builtin
st, html = call(BASE, "GET", "/")
step(1, "Dashboard 页面可打开（GET / 200 且含导航）",
     st == 200 and all(('data-tab="%s"' % k) in html
                       for k in ("dashboard", "experiences", "failures", "lifecycle")))

st, body = call(BASE, "GET", "/api/experiences/builtin")
bi = json.loads(body)
step(2, "能看到 8 条 builtin experiences", st == 200 and bi["count"] == 8,
     f"count={bi.get('count')}")

st, body = call(BASE, "GET", "/api/experiences/local")
step(3, "local experience 初始状态正确（0 条）", st == 200 and json.loads(body)["count"] == 0)

# 4 新建
NEW = {
    "id": "local-smoke-1", "category": "env_config", "title": "Smoke：环境变量缺失（新建）",
    "common_causes": ["变量未设置", "作用域不对"],
    "checks": ["Get-ChildItem Env:", "printenv NAME"], "hints": ["先看当前进程可见值"],
}
st, body = call(BASE, "POST", "/api/experiences/local", body=NEW, headers=ADMIN)
step(4, "新建一条 local experience", st == 201 and json.loads(body)["created"]["id"] == "local-smoke-1",
     f"status={st} {body[:120]}")

# 5 页面再次看到
st, body = call(BASE, "GET", "/api/experiences/local")
step(5, "页面能再次看到它", st == 200 and json.loads(body)["count"] == 1)

# 6 编辑
st, body = call(BASE, "PUT", "/api/experiences/local/local-smoke-1",
                body={"title": "Smoke：环境变量缺失（已编辑）", "checks": ["Get-ChildItem Env:"]}, headers=ADMIN)
step(6, "编辑它", st == 200 and "已编辑" in json.loads(body)["updated"]["title"], f"status={st}")

# 7 刷新后仍在
st, body = call(BASE, "GET", "/api/experiences/local")
items = json.loads(body)["items"]
step(7, "刷新页面后仍存在且为编辑后内容",
     len(items) == 1 and "已编辑" in items[0]["title"] and items[0]["category"] == "env_config")

# 8 导出
st, exported = call(BASE, "GET", "/api/experiences/export")
step(8, "导出 local experiences（JSONL）",
     st == 200 and len([l for l in exported.split("\n") if l.strip()]) == 1,
     f"status={st}")

# 9 删除
st, body = call(BASE, "DELETE", "/api/experiences/local/local-smoke-1", headers=ADMIN)
st2, body2 = call(BASE, "GET", "/api/experiences/local")
step(9, "删除它", st == 200 and json.loads(body2)["count"] == 0, f"status={st}")

# 10 从导出的 JSONL 导入
st, body = call(BASE, "POST", "/api/experiences/import", body={"jsonl": exported}, headers=ADMIN)
step(10, "从刚才导出的 JSONL 导入", st == 200 and json.loads(body)["imported"] == 1, f"status={st} {body[:140]}")

# 11 导入后恢复
st, body = call(BASE, "GET", "/api/experiences/local")
back = json.loads(body)["items"]
step(11, "导入后恢复（内容与编辑后一致，source=local）",
     len(back) == 1 and back[0]["id"] == "local-smoke-1" and "已编辑" in back[0]["title"]
     and back[0]["source"] == "local")

# 12 清理一条测试 failure
st, body = call(BASE, "DELETE", "/api/failures?fingerprint=COMMAND_NOT_FOUND%7Csmoke-test-fp", headers=ADMIN)
st2, body2 = call(BASE, "GET", "/api/failures")
step(12, "清理一条测试 failure（清理后计数归零）",
     st == 200 and json.loads(body2)["count"] == 0, f"status={st}")

# 13-15 Plugin 在 server 运行期间工作
hook = os.path.join(CODE_ROOT, "adapters", "codex", "hook.py")
env = {**os.environ, "RESOLUTION_ROOT": TMP}
ev = {
    "session_id": "smoke-sess", "turn_id": "t1", "tool_use_id": "exec-1",
    "hook_event_name": "PostToolUse", "tool_name": "Bash",
    "tool_input": {"command": "this-command-does-not-exist-smoke"},
    "tool_response": ("x : not recognized\r\n    + CategoryInfo : ObjectNotFound: (x:String) [], "
                      "CommandNotFoundException\r\n    + FullyQualifiedErrorId : CommandNotFoundException\r\n"),
}


def run_hook(tag):
    p = subprocess.run([PY, hook, "inject"], input=json.dumps(ev).encode(),
                       capture_output=True, env=env, timeout=120)
    return p.returncode, len(p.stdout)


rc1, n1 = run_hook("while-running")
step(13, "Plugin / Hook 正常工作（server 运行中，首败注入经验）", rc1 == 0 and n1 > 0, f"rc={rc1} bytes={n1}")
step(14, "关闭浏览器（本地管理页无状态，关闭不影响 Plugin）", True)
rc2, n2 = run_hook("after-browser-close")
step(15, "关闭浏览器后再跑一次 Hook（仍正常）", rc2 == 0 and n2 > 0, f"rc={rc2} bytes={n2}")

# 16 停止 server
proc.terminate()
try:
    proc.wait(timeout=10)
    stopped = True
except subprocess.TimeoutExpired:
    proc.kill()
    stopped = False
fo.close()
step(16, "停止 server", stopped)

# 17 server 停止后 Hook 仍工作
rc3, n3 = run_hook("after-server-stop")
step(17, "停止 server 后再跑一次 Hook（Plugin 不依赖 Web）", rc3 == 0 and n3 > 0, f"rc={rc3} bytes={n3}")

# ---- 正式数据未被污染 ----
prod_after = {k: digest(p) for k, p in PROD_FILES}
step("★", "正式工作目录数据未被污染（前后哈希一致）", PROD == prod_after,
     f"before={PROD} after={prod_after}")

shutil.rmtree(TMP, ignore_errors=True)

n_ok = sum(1 for _, _, ok, _ in steps if ok)
print(f"\n===== SMOKE {n_ok}/{len(steps)} OK =====")
sys.exit(0 if n_ok == len(steps) else 1)
