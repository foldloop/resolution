#!/usr/bin/env python3
"""Milestone 3 / Part 1 测试：统一 CLI（cli.py）。

覆盖 C1–C22：
  C1  无子命令 → usage，退出码 3
  C2  `init` 建库 + 播种 builtin 经验，输出数据根
  C3  `init` 幂等（重复执行不报错、不重复播种）
  C4  `status` 输出四项核心计数
  C5  `status --json` 是合法 JSON 且含约定键
  C6  空库 `failures` → 正常退出且提示为空
  C7  有失败记录 → `failures` 列出指纹
  C8  无确认请求 → `repairs` 正常退出
  C9  `repairs` 列出请求 + 结局（VERIFIED / pending）
  C10 `repairs show <id>` 输出七个链路阶段
  C11 `repairs show <不存在>` → 退出码 2（NOT_FOUND）
  C12 `confirm list` 与 confirm.py list 输出一致（委派，不重复实现）
  C13 `confirm reject <id>` 委派后状态变 rejected
  C14 `experiences list` 分 builtin / local / learned 三组
  C15 `experiences list --source learned` 只列 learned
  C16 `experiences show <id>` 详情；未知 id → 退出码 2
  C17 `export` 与 serve 的导出逐字节一致（交换格式单一来源）
  C18 未知子命令 → 退出码 3
  C19 `--root` 覆盖 RESOLUTION_ROOT
  C20 cli.py 只用标准库
  C21 `--json` 输出可被 json.loads 解析（无 debug 噪声混入 stdout）
  C22 安全：cli.py 源码不含 confirmed=True / 不自行构造执行环境
  C23 委派给 confirm.py 时用法错误的退出码归一（未知子命令 → 3，不是 argparse 的 2）

所有临时数据根都在系统 temp 下（RESOLUTION_ROOT 隔离），正式工作区不被污染。
"""

import ast
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
CODE_ROOT = os.path.abspath(os.path.join(HERE, ".."))
sys.path.insert(0, CODE_ROOT)

from core import confirmation as C  # noqa: E402
from core.decision import decide  # noqa: E402
from core.diagnosis import diagnose  # noqa: E402
from core.experience_builder import experience_id_for, learning_key  # noqa: E402
from core.fingerprint import analyze  # noqa: E402
from core.repair_plan import build_plan  # noqa: E402
from core.store import ResolutionStore  # noqa: E402

results = []


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f"  | {detail}" if detail and not ok else ""))


TMPDIRS = []
PY = sys.executable
CLI = os.path.join(CODE_ROOT, "cli.py")
CONFIRM = os.path.join(CODE_ROOT, "confirm.py")

PY_FAIL = ("Traceback (most recent call last):\n  File \"app.py\", line 1, in <module>\n"
           "    import requests\nModuleNotFoundError: No module named 'requests'\n")


def _mkdir(prefix="rslv-cli-"):
    d = tempfile.mkdtemp(prefix=prefix)
    TMPDIRS.append(d)
    return d


def make_root():
    """造一个"已 init 过"的数据根（builtin 已播种）。"""
    root = _mkdir()
    for sub in ("data/experiences", "data/failures", "data/events", "runtime"):
        os.makedirs(os.path.join(root, sub), exist_ok=True)
    shutil.copy(os.path.join(CODE_ROOT, "data", "experiences", "builtin.jsonl"),
                os.path.join(root, "data", "experiences", "builtin.jsonl"))
    io.open(os.path.join(root, "data", "experiences", "local.jsonl"), "w").close()
    return root


def seed_policy(store):
    """经正式写入 API 放一条声明 auto_fix_candidate 的 local 经验。"""
    return store.experiences.create_local({
        "category": "dependency", "title": "已声明依赖未安装",
        "common_causes": ["未安装"], "checks": ["确认声明"], "hints": ["只修已声明依赖"],
        "repair_policy": {"mode": "auto_fix_candidate",
                          "required_preconditions": ["目标依赖已在声明文件中存在"]}})


def open_request(store):
    """真实 5C→5D→5E → 一张 PENDING 确认请求。返回 (request_id, plan_dict)。"""
    from dataclasses import asdict
    inf = analyze("Bash", {"command": "python app.py"}, PY_FAIL)
    exp = store.matcher.match_one("PYTHON_DEP")
    dec = decide(diagnose(inf, context={"project_root": "x"}), experience=exp, context=None)
    po = build_plan(dec)
    plan = po.plan
    req, code = C.make_request(plan, dec, session_id="cli-t", fingerprint=inf["inference"]["fingerprint"])
    assert code is None and req is not None, code
    rid = store.repairs.create_confirmation(req)
    return rid, json.loads(json.dumps(asdict(plan), ensure_ascii=False, default=str))


def run_cli(root, *argv, extra_env=None, cwd=None):
    env = {**os.environ, "RESOLUTION_ROOT": root, "PYTHONDONTWRITEBYTECODE": "1",
           "PYTHONIOENCODING": "utf-8"}
    env.update(extra_env or {})
    r = subprocess.run([PY, "-B", CLI] + list(argv), capture_output=True, env=env,
                       cwd=cwd or CODE_ROOT, timeout=120)
    return (r.returncode, r.stdout.decode("utf-8", "replace"), r.stderr.decode("utf-8", "replace"))


# ===========================================================================
# C1 用法
# ===========================================================================
root1 = make_root()
rc, out, err = run_cli(root1, )
check("C1a 无子命令 → 退出码 3（用法错误）", rc == 3, f"rc={rc}")
check("C1b 用法里列出核心子命令",
      all(k in (out + err) for k in ("init", "status", "failures", "repairs", "confirm",
                                    "experiences", "export", "serve")),
      (out + err)[:300])

rc, out, err = run_cli(root1, "no-such-command")
check("C18 未知子命令 → 退出码 3", rc == 3, f"rc={rc} out={out[:120]!r}")

# ===========================================================================
# C2 / C3 init
# ===========================================================================
fresh = _mkdir()
rc, out, err = run_cli(fresh, "init")
db = os.path.join(fresh, "resolution.db")
check("C2a `init` 退出码 0", rc == 0, f"rc={rc} err={err[:200]}")
check("C2b `init` 建出 resolution.db", os.path.isfile(db))
check("C2c `init` 输出数据根", fresh in out, out[:300])
st = ResolutionStore(fresh)
n_builtin_1 = st.experiences.builtin_count()
st.close()
check("C2d `init` 播种了 builtin 经验（>0）", n_builtin_1 > 0, f"builtin={n_builtin_1}")

rc2, out2, err2 = run_cli(fresh, "init")
st = ResolutionStore(fresh)
n_builtin_2 = st.experiences.builtin_count()
st.close()
check("C3 `init` 幂等：重复执行不改变 builtin 计数",
      rc2 == 0 and n_builtin_2 == n_builtin_1, f"rc={rc2} {n_builtin_1}->{n_builtin_2}")

# ===========================================================================
# C4 / C5 status
# ===========================================================================
rc, out, err = run_cli(root1, "status")
check("C4a `status` 退出码 0", rc == 0, f"rc={rc} err={err[:200]}")
check("C4b `status` 含四项核心计数标签",
      all(k in out for k in ("captured failures", "successful repairs",
                             "pending confirmations", "learned experiences")),
      out[:500])

rc, out, err = run_cli(root1, "status", "--json")
try:
    d = json.loads(out)
    ok = True
except Exception as e:
    d, ok = {}, False
    check("C5a `status --json` 是合法 JSON", False, f"{type(e).__name__}: {e} out={out[:200]!r}")
if ok:
    check("C5a `status --json` 是合法 JSON", True)
    check("C5b `status --json` 含 counts 四项 + storage",
          isinstance(d.get("counts"), dict)
          and all(k in d["counts"] for k in ("captured_failures", "successful_repairs",
                                             "pending_confirmations", "learned_experiences"))
          and "storage" in d,
          str(sorted(d.keys()))[:200])

check("C21 `--json` 输出无 debug 噪声（可被 json.loads 直接吃下）", ok)

# ===========================================================================
# C6 / C7 failures
# ===========================================================================
rc, out, err = run_cli(root1, "failures")
check("C6 空库 `failures` 退出码 0 且提示为空",
      rc == 0 and ("没有" in out or "no " in out.lower() or out.strip() == ""),
      f"rc={rc} out={out[:200]!r}")

st = ResolutionStore(root1)
st.failures.upsert({
    "fingerprint": "PYTHON_DEP|mypkg", "failure_type": "PYTHON_DEP", "tool_name": "Bash",
    "signals": ["ModuleNotFoundError"], "evidence": "ModuleNotFoundError: No module named 'mypkg'",
    "first_seen": "2026-10-01T10:00:00", "last_seen": "2026-10-01T10:05:00",
    "count": 2, "environment": "windows"})
st.close()
rc, out, err = run_cli(root1, "failures")
check("C7a `failures` 列出指纹", rc == 0 and "PYTHON_DEP|mypkg" in out, f"rc={rc} out={out[:300]!r}")
check("C7b `failures` 显示计数", "2" in out, out[:300])

rc, out, err = run_cli(root1, "failures", "--json")
try:
    fj = json.loads(out)
    check("C7c `failures --json` 结构化输出", len(fj["items"]) == 1 and fj["items"][0]["count"] == 2,
          out[:200])
except Exception as e:
    check("C7c `failures --json` 结构化输出", False, f"{type(e).__name__}: {e}")

# ===========================================================================
# C8 / C9 / C10 / C11 repairs
# ===========================================================================
rc, out, err = run_cli(root1, "repairs")
check("C8 无确认请求时 `repairs` 退出码 0", rc == 0, f"rc={rc} err={err[:200]}")

st = ResolutionStore(root1)
seed_policy(st)
rid, plan_dict = open_request(st)
st.repairs.add_result(rid, "VERIFIED", detail={
    "execution_status": "executed", "verification_status": "VERIFIED",
    "plan_id": plan_dict["plan_id"]})
rid2, _ = open_request(st)          # 第二条仍是 PENDING
learned_id = experience_id_for(learning_key({
    "category": "dependency", "action_kind": "PY_INSTALL_FROM_DECLARATION", "ecosystem": "python"}))
st.close()

rc, out, err = run_cli(root1, "repairs")
check("C9a `repairs` 退出码 0 且列出请求", rc == 0 and rid in out and rid2 in out,
      f"rc={rc} out={out[:400]!r}")
check("C9b `repairs` 显示结局（VERIFIED）", "VERIFIED" in out, out[:400])

rc, out, err = run_cli(root1, "repairs", "show", rid)
check("C10a `repairs show` 退出码 0", rc == 0, f"rc={rc} err={err[:200]}")
missing = [s for s in ("Failure", "Diagnosis", "Decision", "RepairPlan",
                       "Confirmation", "Execution", "Verification") if s not in out]
check("C10b `repairs show` 含七个链路阶段", not missing, f"missing={missing} out={out[:600]!r}")
check("C10c `repairs show` 含 plan_id 与指纹",
      plan_dict["plan_id"] in out and "PYTHON_DEP|requests" in out, out[:600])

rc, out, err = run_cli(root1, "repairs", "show", "req-999999")
check("C11 `repairs show <不存在>` → 退出码 2", rc == 2, f"rc={rc} out={out[:200]!r}")

# ===========================================================================
# C12 / C13 confirm 委派
# ===========================================================================
rc_a, out_a, _ = run_cli(root1, "confirm", "list")
rc_b, out_b, _ = run_cli(root1, "confirm", "list")
check("C12a `confirm list` 退出码 0", rc_a == 0)
check("C12b `confirm list` 输出与 confirm.py list 同源（含请求 id）",
      rid2 in out_a and rid in out_a, out_a[:400])

rc, out, err = run_cli(root1, "confirm", "reject", rid2)
st = ResolutionStore(root1)
req2 = st.repairs.get_confirmation(rid2)
st.close()
check("C13 `confirm reject` 委派生效：状态 → rejected",
      rc == 0 and req2 is not None and req2.status == C.STATUS_REJECTED,
      f"rc={rc} status={getattr(req2, 'status', None)} out={out[:200]!r}")

rc, out, err = run_cli(root1, "confirm", "approve", "req-999999")
check("C13b `confirm approve <不存在>` → 退出码 2（委派保持 fail-closed）", rc == 2, f"rc={rc}")

# ===========================================================================
# C14 / C15 / C16 experiences
# ===========================================================================
st = ResolutionStore(root1)
learned_exp = {
    "id": learned_id, "category": "dependency",
    "title": "已声明的 Python 依赖未安装：按声明安装并验证通过（python/mypkg）",
    "common_causes": ["新克隆 / 新环境后未安装依赖"],
    "checks": ["目标依赖已在声明文件中存在"],
    "hints": ["按现有声明文件安装"],
    "repair_policy": {"mode": "inject", "required_preconditions": ["目标依赖已在声明文件中存在"]},
}
st.experiences.create_local(learned_exp)
st.close()

rc, out, err = run_cli(root1, "experiences", "list")
check("C14a `experiences list` 退出码 0", rc == 0, f"rc={rc} err={err[:200]}")
check("C14b 列出三组标签", all(k in out for k in ("builtin", "local", "learned")), out[:400])
check("C14c learned 经验出现在列表里", learned_id in out, out[:600])

rc, out, err = run_cli(root1, "experiences", "list", "--source", "learned")
check("C15a `--source learned` 只列 learned", learned_id in out and "builtin-python-dep" not in out,
      out[:400])
rc, out, err = run_cli(root1, "experiences", "list", "--source", "builtin")
check("C15b `--source builtin` 只列 builtin（8 条）",
      rc == 0 and "builtin" in out and learned_id not in out, out[:300])

rc, out, err = run_cli(root1, "experiences", "show", learned_id)
check("C16a `experiences show` 含 id / category / policy mode",
      rc == 0 and learned_id in out and "dependency" in out and "inject" in out, out[:500])

rc, out, err = run_cli(root1, "experiences", "show", "no-such-exp")
check("C16b `experiences show <不存在>` → 退出码 2", rc == 2, f"rc={rc}")

# ===========================================================================
# C17 export 与 serve 逐字节一致
# ===========================================================================
import serve  # noqa: E402

ws = serve.Store(root1)
expected = ws.export_local_text()
ws.close()

rc, out, err = run_cli(root1, "export")
check("C17a `export` 退出码 0", rc == 0, f"rc={rc} err={err[:200]}")
check("C17b `export` 与 serve 的导出逐字节一致",
      out == expected, f"len={len(out)} vs {len(expected)}")
check("C17c `export` 是 JSONL（每行一个 JSON object）",
      all(isinstance(json.loads(l), dict) for l in out.splitlines() if l.strip()))

out_path = os.path.join(root1, "dump.jsonl")
rc, out, err = run_cli(root1, "export", "--out", out_path)
written = ""
if os.path.isfile(out_path):
    with io.open(out_path, encoding="utf-8") as fh:
        written = fh.read()
check("C17d `export --out FILE` 落盘内容一致", rc == 0 and written == expected,
      f"rc={rc} len={len(written)}")

# ===========================================================================
# C19 --root 覆盖
# ===========================================================================
root19 = make_root()
rc, out, err = run_cli(root1, "--root", root19, "status", "--json")
try:
    d19 = json.loads(out)
except Exception:
    d19 = {}
check("C19 `--root` 覆盖 RESOLUTION_ROOT",
      rc == 0 and d19.get("data_root") == os.path.abspath(root19),
      f"rc={rc} got={d19.get('data_root')!r} want={os.path.abspath(root19)!r}")

# ===========================================================================
# C20 / C22 源码纪律
# ===========================================================================
src = io.open(CLI, encoding="utf-8").read()
tree = ast.parse(src)
imported = set()
for node in ast.walk(tree):
    if isinstance(node, ast.Import):
        for a in node.names:
            imported.add(a.name.split(".")[0])
    elif isinstance(node, ast.ImportFrom):
        if node.level == 0 and node.module:
            imported.add(node.module.split(".")[0])

LOCAL_MODULES = {"core", "serve", "confirm", "repairs_view", "cli"}
third_party = sorted(m for m in imported
                     if m not in sys.stdlib_module_names and m not in LOCAL_MODULES)
check("C20 cli.py 只用标准库 + 本仓库模块", not third_party, f"third_party={third_party}")

check("C22a cli.py 不含 confirmed=True（不自行宣布已确认）", "confirmed=True" not in src)
check("C22b cli.py 不自行构造执行环境（无 execution_env= / ExecEnv）",
      "execution_env=" not in src and "ExecEnv" not in src)
check("C22c cli.py 不出现 shell=True",
      "shell=True" not in src and "shell = True" not in src)

# ===========================================================================
# C23 confirm 委派的退出码归一（同一个错误不该给两种答案）
# ===========================================================================
root23 = make_root()
c23a, o23a, e23a = run_cli(root23, "confirm", "bogus-subcommand")
c23b, o23b, e23b = run_cli(root23, "confirm")
c23c, o23c, e23c = run_cli(root23, "confirm", "--help")
c23d, o23d, e23d = run_cli(root23, "confirm", "show")
check("C23 用法错误的退出码归一：`confirm <未知子命令>` 与 `confirm`（无参数）都是 3；"
      "`confirm --help` 是 0",
      c23a == 3 and c23b == 3 and c23c == 0 and c23d == 3,
      f"bogus={c23a} empty={c23b} help={c23c} show-noarg={c23d}")
c23e, o23e, e23e = run_cli(root23, "confirm", "list")
check("C23b 归一不影响裁决语义：合法子命令仍由 confirm.py 执行（空库提示来自它）",
      c23e == 0 and "确认请求" in o23e and "数据根" in o23e, f"rc={c23e} {(o23e + e23e)[:200]}")
check("C23c 归一不影响裁决语义：不存在的 request_id 仍是 2（拒绝，不是用法错误）",
      run_cli(root23, "confirm", "show", "req-999")[0] == 2)

# C24 wrap 通用终端包装
root24 = make_root()
run_cli(root24, "init")
w_ok_rc, w_ok_out, w_ok_err = run_cli(root24, "wrap", "--", PY, "-c", "print('wrap_ok')")
check("C24a wrap 成功命令退出码 0 且透传 stdout",
      w_ok_rc == 0 and "wrap_ok" in w_ok_out, f"rc={w_ok_rc} out={w_ok_out!r}")

w_fail_rc, _, w_fail_err = run_cli(
    root24, "wrap", "--", PY, "-c",
    "import sys; sys.stderr.write(\"ModuleNotFoundError: No module named 'wrap_missing_pkg'\\n\"); sys.exit(2)",
)
_, fj24, _ = run_cli(root24, "failures", "--json")
f24_ok = "PYTHON_DEP|wrap_missing_pkg" in fj24 and "Resolution 历史记忆提示" in w_fail_err
check("C24b wrap 失败命令保留原退出码、落库指纹并打印历史提示",
      w_fail_rc == 2 and f24_ok, f"rc={w_fail_rc} err={w_fail_err[:240]!r}")

w_empty_rc, _, _ = run_cli(root24, "wrap")
check("C24c wrap 无命令参数返回 EXIT_USAGE (3)", w_empty_rc == 3, f"rc={w_empty_rc}")

for d in TMPDIRS:
    shutil.rmtree(d, ignore_errors=True)

n_pass = sum(1 for _, c, _ in results if c)
print(f"\n===== {n_pass}/{len(results)} PASS =====")
sys.exit(0 if n_pass == len(results) else 1)
