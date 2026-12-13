#!/usr/bin/env python3
"""Step 4 测试：Resolution 本地管理后台（serve.py）。

S1-S24 覆盖：启动/绑定/页面/API/CRUD/导入导出原子性/写保护/坏数据容错/
         shutdown/与 Plugin 共存/无第三方依赖。

写操作全部在临时数据根上进行，正式工作目录不被污染。
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
CODE_ROOT = os.path.abspath(os.path.join(HERE, ".."))
sys.path.insert(0, CODE_ROOT)

import serve  # noqa: E402
from serve import Store, make_server, CANONICAL_CATEGORIES  # noqa: E402
from core.experience import TYPE_TO_CATEGORY  # noqa: E402

PY = sys.executable
results = []


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f"  | {detail}" if detail and not ok else ""))


# ---------------------------------------------------------------- HTTP 工具
def call(base, method, path, body=None, headers=None, raw_body=None):
    url = base + path
    data = None
    if raw_body is not None:
        data = raw_body.encode("utf-8")
    elif body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, method=method)
    hdrs = dict(headers or {})
    if body is not None and raw_body is None:
        hdrs.setdefault("Content-Type", "application/json")
    for k, v in hdrs.items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.status, r.read().decode("utf-8", errors="replace"), dict(r.headers)
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", errors="replace"), dict(e.headers)


ADMIN = {"X-Resolution-Admin": "1", "Content-Type": "application/json"}


def start(data_root):
    srv = make_server(0, data_root)
    th = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
    th.start()
    return srv, th, f"http://127.0.0.1:{srv.server_address[1]}"


# ---------------------------------------------------------------- 临时数据根
TMP = tempfile.mkdtemp(prefix="rslv-serve-test-")
for sub in ("data/experiences", "data/failures", "runtime"):
    os.makedirs(os.path.join(TMP, sub), exist_ok=True)
shutil.copy(os.path.join(CODE_ROOT, "data", "experiences", "builtin.jsonl"),
            os.path.join(TMP, "data", "experiences", "builtin.jsonl"))
open(os.path.join(TMP, "data", "experiences", "local.jsonl"), "w", encoding="utf-8").close()
with open(os.path.join(TMP, "data", "failures", "failures.jsonl"), "w", encoding="utf-8") as f:
    for i in (1, 2):
        f.write(json.dumps({
            "fingerprint": f"COMMAND_NOT_FOUND|test-fp-{i}", "failure_type": "COMMAND_NOT_FOUND",
            "tool_name": "Bash", "signals": ["CommandNotFoundException"], "evidence": f"ev{i}",
            "first_seen": "2026-09-22T10:00:00", "last_seen": "2026-09-22T10:00:00",
            "count": i, "environment": "windows",
        }, ensure_ascii=False) + "\n")

# ---------------------------------------------------------------- S1 / S2
srv_real, th_real, base_real = start(CODE_ROOT)
srv_tmp, th_tmp, base_tmp = start(TMP)

check("S1 serve.py 可以启动（真实数据根）", srv_real.server_address[1] > 0)

# S2：绑定地址必须是回环。用 AST 排除 docstring/注释后检查真实代码里没有 0.0.0.0
import ast as _ast  # noqa: E402
_t = _ast.parse(open(os.path.join(CODE_ROOT, "serve.py"), encoding="utf-8").read())
_literals = []
for _node in _ast.walk(_t):
    if isinstance(_node, _ast.Constant) and isinstance(_node.value, str):
        _literals.append(_node.value)
# 用节点身份排除模块 docstring（ast.get_docstring 会做 dedent，不能用值比较）
_doc_value = (_t.body[0].value.value
              if _t.body and isinstance(_t.body[0], _ast.Expr)
              and isinstance(_t.body[0].value, _ast.Constant) else None)
_code_literals = [s for s in _literals if s is not _doc_value]
import inspect as _inspect  # noqa: E402
_make_src = _inspect.getsource(serve.make_server)
check("S2 默认只绑定 127.0.0.1（代码中不出现 0.0.0.0）",
      srv_real.server_address[0] == "127.0.0.1" and serve.DEFAULT_HOST == "127.0.0.1"
      and serve.DEFAULT_PORT == 8765
      and not any("0.0.0.0" in s for s in _code_literals)
      and "DEFAULT_HOST" in _make_src,
      f"host={srv_real.server_address[0]} literals_hit={[s[:30] for s in _code_literals if '0.0.0.0' in s]}")

# ---------------------------------------------------------------- S3 / S4
st, body, hdrs = call(base_real, "GET", "/")
check("S3 GET / 返回 200 HTML", st == 200 and "Resolution Admin" in body
      and "text/html" in hdrs.get("Content-Type", ""), f"status={st}")

st, body, _ = call(base_real, "GET", "/api/overview")
ov = json.loads(body) if st == 200 else {}
check("S4 GET /api/overview 返回合法 JSON",
      st == 200 and isinstance(ov.get("counts"), dict) and isinstance(ov.get("paths"), dict)
      and isinstance(ov.get("hook"), dict) and isinstance(ov.get("version"), dict)
      and ov.get("canonical_categories") == CANONICAL_CATEGORIES and "warnings" in ov,
      f"status={st} body={body[:160]}")

# ---------------------------------------------------------------- S5
st, body, _ = call(base_real, "GET", "/api/experiences/builtin")
bi = json.loads(body) if st == 200 else {}
real_builtin = [json.loads(l) for l in open(os.path.join(CODE_ROOT, "data", "experiences", "builtin.jsonl"),
                                           encoding="utf-8") if l.strip()]
# Step 5A：DB 按 id 排序返回（JSONL 文件序不再有意义），按 id 集合+内容比较
got_by_id = {e["id"]: e for e in bi.get("items", [])}
check("S5 builtin API 返回当前 8 条 builtin experience",
      st == 200 and bi.get("count") == 8 and len(got_by_id) == 8
      and set(got_by_id) == {e["id"] for e in real_builtin}
      and all(got_by_id[e["id"]]["title"] == e["title"]
              and got_by_id[e["id"]]["category"] == e["category"]
              and got_by_id[e["id"]]["checks"] == e["checks"] for e in real_builtin),
      f"count={bi.get('count')}")

# ---------------------------------------------------------------- S6
st, body, _ = call(base_tmp, "GET", "/api/experiences/local")
lo = json.loads(body) if st == 200 else {}
check("S6 local API 能正确读取 local.jsonl（初始为空）",
      st == 200 and lo.get("count") == 0 and lo.get("items") == [], f"body={body[:120]}")

# ---------------------------------------------------------------- S7 创建
REC = {
    "category": "dependency", "title": "测试：依赖问题",
    "common_causes": ["原因 A", "原因 B"], "checks": ["检查解释器", "检查依赖树"],
    "hints": ["先确认当前环境"],
}
st, body, _ = call(base_tmp, "POST", "/api/experiences/local", body=REC, headers=ADMIN)
created = json.loads(body).get("created", {}) if st == 201 else {}
st_ok = st == 201 and created.get("source") == "local" and created.get("id") and created.get("created_at")
check("S7 创建 local experience 成功（source 自动为 local）", st_ok, f"status={st} body={body[:200]}")

REC2 = dict(REC, category="port_occupied", title="测试：端口占用")
st, body, _ = call(base_tmp, "POST", "/api/experiences/local", body=REC2, headers=ADMIN)
created2 = json.loads(body).get("created", {}) if st == 201 else {}
check("S7b 创建第二条成功", st == 201, f"status={st}")

# ---------------------------------------------------------------- S8 编辑
st, body, _ = call(base_tmp, "PUT", f"/api/experiences/local/{created['id']}",
                   body={"title": "测试：依赖问题（已编辑）", "hints": ["新的排查方向"]}, headers=ADMIN)
upd = json.loads(body).get("updated", {}) if st == 200 else {}
check("S8 编辑 local experience 成功（id/source/created_at 不变）",
      st == 200 and upd.get("title") == "测试：依赖问题（已编辑）" and upd.get("hints") == ["新的排查方向"]
      and upd.get("id") == created["id"] and upd.get("source") == "local"
      and upd.get("created_at") == created["created_at"], f"status={st} body={body[:200]}")

# 不可修改字段
st, body, _ = call(base_tmp, "PUT", f"/api/experiences/local/{created['id']}",
                   body={"id": "hacked", "title": "x"}, headers=ADMIN)
check("S8b 试图修改 id → 400 拒绝", st == 400 and "不可修改" in body, f"status={st} body={body[:160]}")

st, body, _ = call(base_tmp, "PUT", f"/api/experiences/local/{created['id']}",
                   body={"source": "builtin"}, headers=ADMIN)
check("S8c 试图修改 source → 400 拒绝", st == 400, f"status={st}")

# ---------------------------------------------------------------- S10 不存在的 id
st, body, _ = call(base_tmp, "PUT", "/api/experiences/local/no-such-id", body={"title": "x"}, headers=ADMIN)
check("S10a 编辑不存在的 ID → 404 且不崩溃", st == 404, f"status={st}")
st, body, _ = call(base_tmp, "DELETE", "/api/experiences/local/no-such-id", headers=ADMIN)
check("S10b 删除不存在的 ID → 404 且不崩溃", st == 404, f"status={st}")
st, body, _ = call(base_tmp, "GET", "/api/overview")
check("S10c 上述错误后 server 仍可用", st == 200)

# ---------------------------------------------------------------- S11 导出
st, body, hdrs = call(base_tmp, "GET", "/api/experiences/export")
lines = [l for l in body.split("\n") if l.strip()]
exported = [json.loads(l) for l in lines] if st == 200 else []
check("S11 export 返回完整 local experience JSONL",
      st == 200 and len(exported) == 2 and all(e["source"] == "local" for e in exported)
      and "attachment" in hdrs.get("Content-Disposition", ""),
      f"status={st} lines={len(exported)}")

# ---------------------------------------------------------------- S12 合法导入
IMP = [
    {"id": "local-import-1", "category": "git_state", "title": "导入：Git 状态",
     "common_causes": ["中间状态"], "checks": ["git status"], "hints": ["先看原文"],
     "source": "local", "created_at": "2026-09-22"},
    {"id": "local-import-2", "category": "permission", "title": "导入：权限",
     "common_causes": ["只读"], "checks": ["whoami"], "hints": ["先观察"],
     "source": "local", "created_at": "2026-09-22"},
]
imp_text = "\n".join(json.dumps(e, ensure_ascii=False) for e in IMP) + "\n"
st, body, _ = call(base_tmp, "POST", "/api/experiences/import", body={"jsonl": imp_text}, headers=ADMIN)
imp_res = json.loads(body) if st == 200 else {}
check("S12 合法 import 成功（追加）", st == 200 and imp_res.get("imported") == 2
      and imp_res.get("total") == 4, f"status={st} body={body[:200]}")

# ---------------------------------------------------------------- S17 source 归一
st, body, _ = call(base_tmp, "GET", "/api/experiences/local")
items = json.loads(body)["items"]
check("S17 import 后 source 为 local（全部 4 条）",
      all(e["source"] == "local" for e in items) and len(items) == 4)

def local_snapshot():
    """通过 API 取当前 local experiences 的稳定快照（Step 5A 起数据在 SQLite）。"""
    st, b, _ = call(base_tmp, "GET", "/api/experiences/local")
    return json.dumps(json.loads(b)["items"], sort_keys=True, ensure_ascii=False)


before = local_snapshot()

# ---------------------------------------------------------------- S13 非法导入原子性
bad_lines = [
    json.dumps(IMP[0], ensure_ascii=False),
    "{这不是合法 JSON",
    json.dumps(IMP[1], ensure_ascii=False),
]
st, body, _ = call(base_tmp, "POST", "/api/experiences/import",
                   body={"jsonl": "\n".join(bad_lines) + "\n"}, headers=ADMIN)
after = local_snapshot()
check("S13 非法 import 整体失败且不产生部分写入",
      st == 400 and "未写入任何内容" in body and before == after, f"status={st}")

# ---------------------------------------------------------------- S14 重复 ID
dup_text = json.dumps(dict(IMP[0], id="local-import-1"), ensure_ascii=False) + "\n"
st, body, _ = call(base_tmp, "POST", "/api/experiences/import", body={"jsonl": dup_text}, headers=ADMIN)
after = local_snapshot()
check("S14 重复 ID import 整体失败并报告冲突 id",
      st == 409 and "local-import-1" in body and before == after, f"status={st} body={body[:200]}")

# ---------------------------------------------------------------- S15 非法 category
bad_cat = json.dumps(dict(IMP[0], id="local-bad-cat", category="not_a_category"), ensure_ascii=False) + "\n"
st, body, _ = call(base_tmp, "POST", "/api/experiences/import", body={"jsonl": bad_cat}, headers=ADMIN)
check("S15 非法 category import 失败", st == 400 and "category" in body, f"status={st} body={body[:200]}")

# ---------------------------------------------------------------- S16 拒绝新匹配字段
for extra in ("match", "failure_type"):
    payload = dict(IMP[0], id=f"local-extra-{extra}")
    payload[extra] = {"type": "failure_type"} if extra == "match" else "COMMAND_NOT_FOUND"
    st, body, _ = call(base_tmp, "POST", "/api/experiences/import",
                       body={"jsonl": json.dumps(payload, ensure_ascii=False) + "\n"}, headers=ADMIN)
    check(f"S16 import 拒绝额外字段 {extra}", st == 400 and extra in body, f"status={st} body={body[:160]}")

# 创建接口同样拒绝额外字段
st, body, _ = call(base_tmp, "POST", "/api/experiences/local",
                   body=dict(REC, match={"type": "failure_type"}), headers=ADMIN)
check("S16c 创建接口也拒绝 match 字段", st == 400 and "match" in body, f"status={st}")

# ---------------------------------------------------------------- S20 写保护 / GET 无副作用
def failures_snapshot():
    st, b, _ = call(base_tmp, "GET", "/api/failures")
    return json.dumps(json.loads(b)["items"], sort_keys=True, ensure_ascii=False)


snap_before = (local_snapshot(), failures_snapshot())
for p in ("/", "/api/overview", "/api/experiences/builtin", "/api/experiences/local",
          "/api/experiences/export", "/api/failures", "/api/experiences/local/no-such-id"):
    call(base_tmp, "GET", p)
call(base_tmp, "POST", "/api/experiences/local", body=REC)          # 无管理头
call(base_tmp, "DELETE", "/api/failures")                            # 无管理头
snap_after = (local_snapshot(), failures_snapshot())
check("S20a 所有 GET 均无副作用", snap_before == snap_after)

st, body, _ = call(base_tmp, "POST", "/api/experiences/local", body=REC)
check("S20b POST 无管理头 → 403", st == 403 and "X-Resolution-Admin" in body, f"status={st}")
st, body, _ = call(base_tmp, "DELETE", "/api/failures")
check("S20c DELETE 无管理头 → 403", st == 403, f"status={st}")
st, body, _ = call(base_tmp, "POST", "/api/experiences/local", raw_body=json.dumps(REC),
                   headers={"X-Resolution-Admin": "1", "Content-Type": "text/plain"})
check("S20d 错误 Content-Type → 415", st == 415, f"status={st}")
check("S20e 写操作只走 POST/PUT/DELETE（GET 路由表中无写端点）",
      all(call(base_tmp, "GET", p)[0] in (200, 404) for p in
          ("/api/experiences/local/x", "/api/experiences/import", "/api/failures")))

# ---------------------------------------------------------------- S19 failures 清理
st, body, _ = call(base_tmp, "GET", "/api/failures")
fl = json.loads(body)
check("S18 failure API 可以读取（2 条）", st == 200 and fl["count"] == 2, f"count={fl.get('count')}")

st, body, _ = call(base_tmp, "DELETE", "/api/failures?fingerprint=COMMAND_NOT_FOUND%7Ctest-fp-2",
                   headers=ADMIN)
st2, body2, _ = call(base_tmp, "GET", "/api/failures")
check("S19a 清理单条 failure 生效", st == 200 and json.loads(body2)["count"] == 1,
      f"status={st} remaining={json.loads(body2)['count']}")

st, body, _ = call(base_tmp, "DELETE", "/api/failures", headers=ADMIN)
st2, body2, _ = call(base_tmp, "GET", "/api/failures")
check("S19b 清理全部 failures 生效（experiences 不受影响）",
      st == 200 and json.loads(body2)["count"] == 0
      and len(json.loads(call(base_tmp, "GET", "/api/experiences/local")[1])["items"]) == 4,
      f"status={st}")

st, body, _ = call(base_tmp, "DELETE", "/api/failures?fingerprint=nope", headers=ADMIN)
check("S19c 清理不存在的 failure → 404", st == 404, f"status={st}")

# ---------------------------------------------------------------- S23 与 Plugin 共存
hook = os.path.join(CODE_ROOT, "adapters", "codex", "hook.py")
env = {**os.environ, "RESOLUTION_ROOT": TMP}
ev = {
    "session_id": "serve-test-sess", "turn_id": "t1", "tool_use_id": "exec-1",
    "hook_event_name": "PostToolUse", "tool_name": "Bash",
    "tool_input": {"command": "this-command-does-not-exist-serve-test"},
    "tool_response": ("x : not recognized\r\n    + CategoryInfo : ObjectNotFound: (x:String) [], "
                      "CommandNotFoundException\r\n    + FullyQualifiedErrorId : CommandNotFoundException\r\n"),
}
p1 = subprocess.run([PY, hook, "inject"], input=json.dumps(ev).encode(), capture_output=True, env=env, timeout=90)
p2 = subprocess.run([PY, hook, "inject"], input=json.dumps(ev).encode(), capture_output=True, env=env, timeout=90)
check("S23 Web 写操作后 Plugin 仍正常（首败注入 + 二次命中历史）",
      p1.returncode == 0 and p2.returncode == 0 and len(p1.stdout) > 0 and b"Resolution" in p2.stdout,
      f"rc={p1.returncode}/{p2.returncode} out1={len(p1.stdout)} out2={len(p2.stdout)}")

# ---------------------------------------------------------------- S21 数据异常容错
# Step 5A：SQLite 是运行时存储。"坏 JSONL"的导入校验已由 S13 覆盖；
# 这里验证数据库文件损坏时的 fail-open：API 明确报错、页面可用、server 不崩。
st, body, _ = call(base_tmp, "GET", "/api/experiences/local")
ok_before = st == 200

TMPX = tempfile.mkdtemp(prefix="rslv-serve-corrupt-")
os.makedirs(os.path.join(TMPX, "data", "experiences"), exist_ok=True)
shutil.copy(os.path.join(CODE_ROOT, "data", "experiences", "builtin.jsonl"),
            os.path.join(TMPX, "data", "experiences", "builtin.jsonl"))
srv_x, th_x, base_x = start(TMPX)            # 先正常建库
st, _, _ = call(base_x, "GET", "/api/overview")
assert st == 200, "损坏实验的前置：正常库应可用"
srv_x.shutdown()
srv_x.server_close()
srv_x.store.close()  # 释放 SQLite 连接（WAL 文件句柄）
th_x.join(timeout=5)

dbp = os.path.join(TMPX, "resolution.db")
with open(dbp, "wb") as f:
    f.write(b"this is not a sqlite database at all")   # 破坏数据库
for suffix in ("-wal", "-shm"):
    if os.path.exists(dbp + suffix):
        os.unlink(dbp + suffix)

srv_x2, th_x2, base_x2 = start(TMPX)
st_page, _, _ = call(base_x2, "GET", "/")
st_api, body_api, _ = call(base_x2, "GET", "/api/overview")
st_w, body_w, _ = call(base_x2, "POST", "/api/experiences/local", body=REC, headers=ADMIN)
check("S21a 数据库损坏：页面仍可打开", st_page == 200, f"status={st_page}")
check("S21b 数据库损坏：API 明确报 503 而非崩溃/挂起",
      st_api == 503 and "数据存储不可用" in body_api, f"status={st_api} body={body_api[:140]}")
check("S21c 数据库损坏：写操作同样明确报错", st_w == 503, f"status={st_w} body={body_w[:140]}")
st_page2, _, _ = call(base_x2, "GET", "/")
check("S21d 报错后 server 仍存活", st_page2 == 200)
srv_x2.shutdown()
srv_x2.server_close()
srv_x2.store.close()
th_x2.join(timeout=5)
shutil.rmtree(TMPX, ignore_errors=True)
check("S21e 主数据根 API 依旧正常", ok_before and call(base_tmp, "GET", "/api/experiences/local")[0] == 200)

# ---------------------------------------------------------------- S9 删除
st, body, _ = call(base_tmp, "DELETE", f"/api/experiences/local/{created2['id']}", headers=ADMIN)
st2, body2, _ = call(base_tmp, "GET", "/api/experiences/local")
check("S9 删除 local experience 成功", st == 200 and json.loads(body2)["count"] == 3, f"status={st}")

# ---------------------------------------------------------------- S24 无第三方依赖
import ast  # noqa: E402
src = open(os.path.join(CODE_ROOT, "serve.py"), encoding="utf-8").read()
tree = ast.parse(src)
mods = set()
for node in ast.walk(tree):
    if isinstance(node, ast.Import):
        mods |= {a.name.split(".")[0] for a in node.names}
    elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
        mods.add(node.module.split(".")[0])
allow_local = {"core", "serve", "repairs_view", "adapters"}  # 均为项目内模块（adapters = 适配层）
third_party = sorted(m for m in mods
                     if m not in sys.stdlib_module_names and m not in allow_local)
check("S24 未引入第三方依赖（全部 stdlib 或项目内模块）", not third_party, f"第三方: {third_party}")

# ---------------------------------------------------------------- S22 shutdown
srv_real.shutdown()
srv_real.server_close()
srv_real.store.close()
th_real.join(timeout=5)
check("S22a shutdown() 后线程退出", not th_real.is_alive())

# 子进程：自己挑一个空闲端口（避免读管道阻塞），用 HTTP 轮询确认已起来
import socket  # noqa: E402
_s = socket.socket()
_s.bind(("127.0.0.1", 0))
free_port = _s.getsockname()[1]
_s.close()
out_path = os.path.join(TMP, "serve-out.txt")
with open(out_path, "wb") as fo:
    proc = subprocess.Popen([PY, os.path.join(CODE_ROOT, "serve.py"),
                             "--port", str(free_port), "--data-root", TMP],
                            stdout=fo, stderr=subprocess.STDOUT)

ok_http = False
for _ in range(60):  # 最多等 12 秒
    try:
        st, _, _ = call(f"http://127.0.0.1:{free_port}", "GET", "/api/overview")
        if st == 200:
            ok_http = True
            break
    except Exception:
        pass
    time.sleep(0.2)

proc.terminate()
try:
    proc.wait(timeout=10)
    exited = True
except subprocess.TimeoutExpired:
    proc.kill()
    proc.wait(timeout=5)
    exited = False

banner = open(out_path, encoding="utf-8", errors="replace").read()
ok_banner = ("Resolution admin listening on http://127.0.0.1:" in banner
             and f":{free_port}" in banner)
check("S22b 子进程方式启动/停止正常（127.0.0.1 绑定 + 可终止 + 横幅可读）",
      ok_http and exited and ok_banner,
      f"http={ok_http} exited={exited} banner={banner[:100]!r}")

srv_tmp.shutdown()
srv_tmp.server_close()
srv_tmp.store.close()
th_tmp.join(timeout=5)

# ---------------------------------------------------------------- canonical 一致性（不改 core）
check("S24b CANONICAL_CATEGORIES 与 core 的类型映射值集一致",
      set(CANONICAL_CATEGORIES) == set(TYPE_TO_CATEGORY.values()) and len(CANONICAL_CATEGORIES) == 8)

# ---------------------------------------------------------------- S25 hook_status 必须诚实
# 实测动机：工作区被改名后，~/.codex/hooks.json 里的命令指向一个**已不存在**的
# hook.py，而旧实现只做子串匹配（`"resolution" in cmd and "hook.py" in cmd`），
# 于是 `resolution status` 报"已配置"——用户以为采集在跑，其实什么都没捕获。
_hooks_dir = tempfile.mkdtemp(prefix="rslv-resolution-hooks-")
_real_hooks = serve.CODEX_HOOKS_PATH
_hooks_json = os.path.join(_hooks_dir, "hooks.json")
_missing = os.path.join(_hooks_dir, "gone", "hook.py")


def _write_hooks(script):
    with open(_hooks_json, "w", encoding="utf-8") as fh:
        json.dump({"hooks": {"PostToolUse": [{"hooks": [
            {"type": "command", "command": "%s %s inject" % (PY, script)}]}]}}, fh)


try:
    _write_hooks(_missing)
    serve.CODEX_HOOKS_PATH = _hooks_json
    st_missing = serve.hook_status()
    _write_hooks(hook)
    st_ok = serve.hook_status()
finally:
    serve.CODEX_HOOKS_PATH = _real_hooks
    shutil.rmtree(_hooks_dir, ignore_errors=True)

check("S25a 命令指向**不存在**的 hook.py → configured 必须是 False，且给出原因",
      st_missing.get("configured") is False and st_missing.get("reason"),
      f"{st_missing}")
check("S25b 原因里带上被检查的路径（让人自己能去修）",
      _missing in (st_missing.get("reason") or ""),
      f"reason={st_missing.get('reason')!r}")
check("S25c 命令指向**存在**的 hook.py → configured 仍为 True（没有误杀）",
      st_ok.get("configured") is True, f"{st_ok}")
check("S25d 两种情况都保留原始 command / mode / event，便于用户核对",
      (st_missing.get("resolution_hook") or {}).get("mode") == "inject"
      and (st_missing.get("resolution_hook") or {}).get("event") == "PostToolUse"
      and (st_ok.get("resolution_hook") or {}).get("mode") == "inject",
      f"{st_missing.get('resolution_hook')}")

shutil.rmtree(TMP, ignore_errors=True)

n_pass = sum(1 for _, c, _ in results if c)
print(f"\n===== {n_pass}/{len(results)} PASS =====")
sys.exit(0 if n_pass == len(results) else 1)
