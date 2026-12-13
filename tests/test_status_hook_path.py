#!/usr/bin/env python3
"""V1.1 修复测试：`status` 把**被检查的那个 hook 脚本**打出来 + README 不再谎称"空闲页"。

背景（V1 真实使用阶段收集到的两项）
────────────────────────────────────────────────────────────────────────
① `hook_status()` 读的是**机器级** `~/.codex/hooks.json`，只校验"命令里的 `hook.py` 是否真的
   存在"。于是在一个**全新克隆**里 `status` 也报"已配置" —— 因为那条命令指向的是**另一处**
   存在的 `hook.py`。契约本身没错（`test_serve.py` S25 钉的就是"别谎报已配置"），
   但**呈现**缺了关键信息：用户看不到"到底在检查哪个脚本"，于是以为当前这份目录已经接上了。
   → 修法：已配置分支**追加被检查脚本的实际路径**（`resolution_hook.script_path` 本来就有）。

② README §十三 第 7 条曾写「`resolution.db` 有**空闲页**（135168 B vs 原始 131072 B，历史删行
   留下），需要时 `VACUUM` 回收」——**与实测不符**：`page_size=4096 / page_count=33 /
   freelist_count=0 / auto_vacuum=0`，135168 B 全部是**在用页**；没有空闲页 ⇒ `VACUUM` 无可回收。
   → 修法：改述为事实，**不引入任何 `VACUUM` 行为**。

────────────────────────────────────────────────────────────────────────
契约（共 5 条）
────────────────────────────────────────────────────────────────────────
C1 Hook 已配置时，`status` 输出必须包含**被检查脚本的实际路径**。
C2 该路径必须**逐字来自 hooks.json**（用另一处脚本交叉验证，防"拿 CODE_ROOT 拼一个"）。
C3 `hooks.json` 不存在 → 仍报"未检测到（<hooks.json 路径>）"，且**不**出现脚本行。
C4 指向**不存在**的脚本 → 仍报"**未生效**" + 原因里带该路径，且**不**出现"已配置"（守 S25）。
C5 `--json` 里 `hook.resolution_hook.script_path` 与 hooks.json 一致（展示改动不影响机器可读面）。

────────────────────────────────────────────────────────────────────────
护栏（共 2 条）
────────────────────────────────────────────────────────────────────────
H1 README **不再**声称 DB 有"空闲页"或需要 `VACUUM`（实测 `freelist_count=0`）。
H2 事实锚点：新建的数据根上 `PRAGMA freelist_count == 0` —— 支撑"没有空闲页"这一陈述。
"""

import argparse
import contextlib
import io
import json
import os
import shutil
import sqlite3
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
CODE_ROOT = os.path.abspath(os.path.join(HERE, ".."))
sys.path.insert(0, CODE_ROOT)

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

import cli      # noqa: E402
import serve    # noqa: E402

results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f"  | {detail}" if detail and not ok else ""))


def make_root():
    tmp = tempfile.mkdtemp(prefix="rslv-hookpath-")
    os.makedirs(os.path.join(tmp, "data", "experiences"), exist_ok=True)
    os.makedirs(os.path.join(tmp, "data", "failures"), exist_ok=True)
    shutil.copy(os.path.join(CODE_ROOT, "data", "experiences", "builtin.jsonl"),
                os.path.join(tmp, "data", "experiences", "builtin.jsonl"))
    open(os.path.join(tmp, "data", "experiences", "local.jsonl"), "w", encoding="utf-8").close()
    return tmp


def run_status(root, hooks_path, as_json=False):
    """在进程内跑一次 cmd_status，返回 stdout 文本。"""
    old_env = os.environ.get("RESOLUTION_ROOT")
    old_hooks = serve.CODEX_HOOKS_PATH
    os.environ["RESOLUTION_ROOT"] = root
    serve.CODEX_HOOKS_PATH = hooks_path
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            rc = cli.cmd_status(argparse.Namespace(json=as_json))
    finally:
        serve.CODEX_HOOKS_PATH = old_hooks
        if old_env is None:
            os.environ.pop("RESOLUTION_ROOT", None)
        else:
            os.environ["RESOLUTION_ROOT"] = old_env
    return rc, buf.getvalue()


def write_hooks(path, script):
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({"hooks": {"PostToolUse": [{"hooks": [
            {"type": "command", "command": "%s %s inject" % (sys.executable, script)}]}]}},
            fh, ensure_ascii=False)


ROOT = make_root()
# ★ 所有临时路径的**目录名里都必须含 `resolution`**：`serve.hook_status()` 的识别条件是
#   命令里同时出现 `resolution` 与 `hook.py`，否则会被当成"没配 Resolution hook"。
#   同时它又不等于 CODE_ROOT ⇒ 输出里的路径不可能靠拼 CODE_ROOT 蒙对。
SANDBOX = tempfile.mkdtemp(prefix="resolution-hookcfg-")
HOOKS = os.path.join(SANDBOX, "hooks.json")
OTHER_HOOK = os.path.join(SANDBOX, "another-install", "hook.py")
MISSING = os.path.join(SANDBOX, "gone", "hook.py")
os.makedirs(os.path.dirname(OTHER_HOOK), exist_ok=True)
with open(OTHER_HOOK, "w", encoding="utf-8") as fh:
    fh.write("# 假的 hook.py：只用来让 hook_status 认为'文件存在'\n")

print("\n" + "=" * 78)
print("契约")
print("=" * 78)

write_hooks(HOOKS, OTHER_HOOK)
_rc, out = run_status(ROOT, HOOKS)
check("C1 Hook 已配置时，status 输出包含被检查脚本的实际路径",
      _rc == 0 and OTHER_HOOK in out,
      "rc=%r | 是否出现该路径=%s | 输出尾部=%r"
      % (_rc, OTHER_HOOK in out, out.strip().splitlines()[-4:]))

check("C2 该路径逐字来自 hooks.json（不是拿 CODE_ROOT 拼的）",
      OTHER_HOOK in out and os.path.join(CODE_ROOT, "adapters", "codex", "hook.py") not in out,
      "other=%s code_root_hook_in_out=%s"
      % (OTHER_HOOK, os.path.join(CODE_ROOT, "adapters", "codex", "hook.py") in out))

_rc2, out2 = run_status(ROOT, os.path.join(SANDBOX, "no-such-hooks.json"))
check("C3 hooks.json 不存在 → 报'未生效 + hooks.json 不存在'，且不出现脚本行",
      _rc2 == 0 and "未生效" in out2 and "hooks.json 不存在" in out2
      and OTHER_HOOK not in out2,
      "rc=%r 尾部=%r" % (_rc2, out2.strip().splitlines()[-3:]))

write_hooks(HOOKS, MISSING)
_rc3, out3 = run_status(ROOT, HOOKS)
check("C4 指向不存在的脚本 → 仍报'未生效'+原因带路径，且不出现'已配置'（守 S25）",
      _rc3 == 0 and "未生效" in out3 and MISSING in out3 and "已配置" not in out3,
      "rc=%r 尾部=%r" % (_rc3, out3.strip().splitlines()[-3:]))

write_hooks(HOOKS, OTHER_HOOK)
_rc4, out4 = run_status(ROOT, HOOKS, as_json=True)
try:
    _j = json.loads(out4)
    _sp = (_j.get("hook") or {}).get("resolution_hook", {}).get("script_path")
except Exception as e:                                               # noqa: BLE001
    _j, _sp = None, "解析失败: %s" % e
check("C5 --json 的 hook.resolution_hook.script_path 与 hooks.json 一致",
      _sp == OTHER_HOOK, "script_path=%r raw=%r" % (_sp, out4[:120]))

# ---------------------------------------------------------------------------
print("\n" + "=" * 78)
print("护栏")
print("=" * 78)

_readme = open(os.path.join(CODE_ROOT, "README.md"), encoding="utf-8").read()
check("H1 README 不再声称 DB 有'空闲页'或需要 VACUUM（实测 freelist_count=0）",
      "空闲页" not in _readme and "VACUUM" not in _readme,
      "含'空闲页'=%s 含'VACUUM'=%s" % ("空闲页" in _readme, "VACUUM" in _readme))

_c = sqlite3.connect("file:" + os.path.join(ROOT, "resolution.db").replace("\\", "/") + "?mode=ro",
                     uri=True)
try:
    _fs = _c.execute("PRAGMA freelist_count").fetchone()[0]
    _pc = _c.execute("PRAGMA page_count").fetchone()[0]
    _ps = _c.execute("PRAGMA page_size").fetchone()[0]
finally:
    _c.close()
check("H2 事实锚点：新建数据根 freelist_count == 0（没有空闲页可回收）",
      _fs == 0, "freelist=%s page_count=%s page_size=%s" % (_fs, _pc, _ps))

for _d in (ROOT, SANDBOX):
    shutil.rmtree(_d, ignore_errors=True)

# ═════════════════ 汇总 ═════════════════
n_pass = sum(1 for _, c_, _ in results if c_)
CONTRACT = {"C1", "C2", "C3", "C4", "C5"}
GUARDS = {"H1", "H2"}
_failed_c = [n for n, ok, _ in results if n.split()[0] in CONTRACT and not ok]
_failed_h = [n for n, ok, _ in results if n.split()[0] in GUARDS and not ok]
print("\n契约未通过 %d 条：%s" % (len(_failed_c), _failed_c or "无"))
print("护栏被破坏：%s" % (_failed_h or "无"))
print(f"\n===== {n_pass}/{len(results)} PASS =====")
sys.exit(0 if n_pass == len(results) else 1)
