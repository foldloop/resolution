#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""安装产品化 P0-1 · 独立 `doctor` 健康检查（**失败测试**）。

为什么要有它
────────────────────────────────────────────────────────────────────────
现状只有 `resolution_env.py check`：它回答"**能不能装**"（Python 在不在、入口文件齐不齐），
是**装之前**的一次性体检。缺的是产品化要的另外两件事：

1. **装之前的完整预检**：数据根**能不能写**、8765 **有没有被占**、三个 Agent 各自什么状态、
   系统与**架构**是什么 —— 这些今天要靠人工分别去查。
2. **装之后的健康检查**：`setup` 末尾的 `_verify_install` 只在装完那一刻跑一次；
   之后用户想随时问一句"现在到底正不正常"，**没有任何入口**。

所以新增 `doctor` 子命令：**只读**、**结构化**、**带修复建议**、**可机器读**（`--json`），
并让 preflight（装前）与 post-install health check（装后）**复用同一份实现**。

它必须与 `check` **并存**（`check` 是既有 CLI 契约，不动它）。

────────────────────────────────────────────────────────────────────────
契约（D1–D11；红阶段必须全红）
────────────────────────────────────────────────────────────────────────
D1  `doctor` 子命令已注册（`build_parser()` 能解析 `["doctor"]` 并绑定到 cmd_doctor）。
D2  `collect_doctor()` 返回结构化报告，含**9 类**检查项：
    platform / python / codebase / dataroot / runtime / database / port / agents / hookscript。
D3  状态只有三档 `ok` / `warn` / `fail`（**不得**出现别的值）。
D4  每个 `warn` / `fail` 项都必须带 `fix`（人能看懂的下一步），否则等于没检查。
D5  报告里**架构**（machine）被如实检测并输出 —— 产品要"自动识别系统与架构"。
D6  端口检查：端口被占用时该项**不是 ok**，且 detail 里说清"被占用"。
D7  报告里含**三个 Agent**（codex / claude_code / workbuddy），复用既有的 `_detect_agents`。
D8  **只读**：调用 `collect_doctor()` 前后，数据根与代码根**不新增、不修改、不删除任何文件**。
D9  退出码约定：无 fail → `EXIT_OK(0)`；有 fail → `EXIT_REFUSED(2)`。
D10 `--json` 的输出能被 `json.loads` 解析，且含 `ok` 与 `items`。
D11 既有的 `check` 子命令**行为不变**（仍注册、仍返回 EXIT_OK/EXIT_REFUSED）。

────────────────────────────────────────────────────────────────────────
护栏（H1–H3；现在必须绿，实现后不得被破坏）
────────────────────────────────────────────────────────────────────────
H1 `doctor` 只碰 `packaging/`，**不 import 判定层**（core.pipeline / decision / trust / repair）。
H2 `doctor` **零写盘**：跑完数据库、hook 配置文件逐字节不变。
H3 只用**标准库**（不引入第三方依赖），与"运行时零依赖"的既有承诺一致。
"""

import hashlib
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
CODE_ROOT = os.path.abspath(os.path.join(HERE, ".."))
sys.path.insert(0, CODE_ROOT)

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

RESULTS = []


def check(name, ok, detail=""):
    RESULTS.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f"  | {detail}" if detail and not ok else ""))


REQUIRED_KEYS = ("platform", "python", "codebase", "dataroot", "runtime",
                 "database", "port", "agents", "hookscript")
ALLOWED_STATUS = ("ok", "warn", "fail")


def md5(path):
    try:
        return hashlib.md5(io.open(path, "rb").read()).hexdigest()
    except Exception:
        return None


def tree_fingerprint(root):
    """目录指纹：{相对路径: md5}，用来证明 doctor 真的没写盘。"""
    out = {}
    for dp, dn, fn in os.walk(root):
        dn[:] = [d for d in dn if d != "__pycache__"]
        for f in fn:
            if f.endswith(".pyc"):
                continue
            p = os.path.join(dp, f)
            out[os.path.relpath(p, root).replace("\\", "/")] = md5(p)
    return out


# ═══════════════════════════════════════════════════════════════════════════
print("\n" + "=" * 78)
print("D1 · doctor 子命令已注册")
print("=" * 78)

env_mod = None
try:
    import importlib.util
    _spec = importlib.util.spec_from_file_location(
        "resolution_env_under_test",
        os.path.join(CODE_ROOT, "packaging", "resolution_env.py"))
    env_mod = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(env_mod)
except Exception as e:                                             # noqa: BLE001
    check("D1a resolution_env.py 可作为模块导入", False, "%s: %s" % (type(e).__name__, e))

if env_mod is not None:
    check("D1a resolution_env.py 可作为模块导入", True)
    _ap = env_mod.build_parser()

    def _parse(argv):
        """argparse 失败会 sys.exit —— 捕获它，红阶段好把后续检查也跑完。"""
        try:
            return _ap.parse_args(argv), None
        except SystemExit as e:                                   # noqa: BLE001
            return None, e

    _ns, _err = _parse(["doctor"])
    check("D1b parser 认识 doctor 子命令", _ns is not None and getattr(_ns, "cmd", None) == "doctor",
          "实得 cmd=%r（argparse 退出码 %r）" % (None if _ns is None else getattr(_ns, "cmd", None),
                                                getattr(_err, "code", None)))
    check("D1c doctor 绑定了处理函数",
          _ns is not None and callable(getattr(_ns, "func", None)))
    _ns_j, _ = _parse(["doctor", "--json"])
    check("D1d doctor 支持 --json（机器可读，给诊断包用）",
          _ns_j is not None and getattr(_ns_j, "json", None) is True,
          "实得 json=%r" % (None if _ns_j is None else getattr(_ns_j, "json", None)))

    # ── D2/D3/D4/D5：结构化报告 ──────────────────────────────────────────
    _tmp = tempfile.mkdtemp(prefix="rslv-doc-")
    _has_collect = hasattr(env_mod, "collect_doctor")
    _has_cmd = hasattr(env_mod, "cmd_doctor")
    check("D2a 提供 collect_doctor() 作为可测的结构化入口", _has_collect)
    check("D2b 提供 cmd_doctor() 作为 CLI 入口", _has_cmd)

    def _collect(root, port=8765):
        if not _has_collect:
            return {"items": []}
        try:
            return env_mod.collect_doctor(root, port=port)
        except TypeError:
            return env_mod.collect_doctor(root)

    def _run_doctor():
        if not _has_cmd:
            return None
        return env_mod.cmd_doctor(
            type("A", (), {"data_root": _tmp, "port": 8765, "json": False})())

    try:
        _before = tree_fingerprint(_tmp)
        _rep = _collect(_tmp)
        _after = tree_fingerprint(_tmp)

        _items = _rep.get("items") or []
        _keys = [it.get("key") for it in _items]
        _missing = [k for k in REQUIRED_KEYS if k not in _keys]
        check("D2 报告含 9 类检查项（platform/python/codebase/dataroot/runtime/database/port/agents/hookscript）",
              not _missing, "缺=%r 实得=%r" % (_missing, _keys))

        _bad = sorted({it.get("status") for it in _items} - set(ALLOWED_STATUS))
        check("D3 状态只有 ok/warn/fail 三档", not _bad, "越界值=%r" % (_bad,))

        _no_fix = [it.get("key") for it in _items
                   if it.get("status") in ("warn", "fail") and not str(it.get("fix") or "").strip()]
        check("D4 每个 warn/fail 项都带修复建议（fix）", not _no_fix, "缺 fix=%r" % (_no_fix,))

        _plat = next((it for it in _items if it.get("key") == "platform"), {})
        _blob = json.dumps(_plat, ensure_ascii=False)
        import platform as _pf
        check("D5a platform 项如实报告系统", _pf.system().lower() in _blob.lower(),
              "实得=%r" % (_plat.get("detail"),))
        check("D5b platform 项如实报告**架构**（machine）",
              _pf.machine().lower() in _blob.lower(),
              "实得=%r 期望含 %s" % (_plat.get("detail"), _pf.machine()))

        _port_item = next((it for it in _items if it.get("key") == "port"), {})
        check("D6a 端口项存在且带 detail", bool(str(_port_item.get("detail") or "").strip()),
              "实得=%r" % (_port_item,))

        _agents_item = next((it for it in _items if it.get("key") == "agents"), {})
        _ablob = json.dumps(_agents_item, ensure_ascii=False)
        _amiss = [a for a in ("codex", "claude_code", "workbuddy") if a not in _ablob]
        check("D7 agents 项含 codex / claude_code / workbuddy 三个宿主", not _amiss, "缺=%r" % (_amiss,))

        # ── D6b：端口真被占用时必须报出来 ────────────────────────────────
        _s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        _s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        _s.bind(("127.0.0.1", 0))
        _busy_port = _s.getsockname()[1]
        _s.listen(1)
        try:
            _rep2 = _collect(_tmp, port=_busy_port)
            _p2 = next((it for it in _rep2.get("items") or [] if it.get("key") == "port"), {})
            _d2 = str(_p2.get("detail") or "")
            check("D6b 端口被占用 ⇒ 该项非 ok 且说明被占用",
                  _p2.get("status") != "ok" and ("占用" in _d2 or "占用" in str(_p2.get("fix") or "")),
                  "status=%r detail=%r" % (_p2.get("status"), _d2))
        finally:
            _s.close()

        # ── D8：只读 ─────────────────────────────────────────────────────
        _grew = sorted(set(_after) - set(_before))
        _changed = sorted(k for k in set(_before) & set(_after) if _before[k] != _after[k])
        check("D8a collect_doctor 不在数据根新增任何文件", not _grew, "新增=%r" % (_grew,))
        check("D8b collect_doctor 不修改数据根已有文件", not _changed, "变更=%r" % (_changed,))

        # ── D9：退出码 ───────────────────────────────────────────────────
        _has_fail = any(it.get("status") == "fail" for it in _items)
        _rc = _run_doctor()
        check("D9a 存在 fail 项时 cmd_doctor 返回 EXIT_REFUSED(2)",
              (not _has_fail and _rc == env_mod.EXIT_OK) or (_has_fail and _rc == env_mod.EXIT_REFUSED),
              "has_fail=%r rc=%r" % (_has_fail, _rc))

        # ── D10：--json ──────────────────────────────────────────────────
        _buf = io.StringIO()
        _so, _si = sys.stdout, sys.stdin
        sys.stdout = _buf
        try:
            env_mod.cmd_doctor(type("A", (), {"data_root": _tmp, "port": 8765, "json": True})()) if _has_cmd else None
        finally:
            sys.stdout = _so
        try:
            _j = json.loads(_buf.getvalue())
            _okj = isinstance(_j, dict) and "ok" in _j and "items" in _j
        except Exception as e:                                      # noqa: BLE001
            _okj, _j = False, "%s" % e
        check("D10 --json 输出可被 json.loads 解析且含 ok/items", _okj, "实得=%r" % (_j,))

        # ── D11：check 行为不变 ──────────────────────────────────────────
        _ns_chk, _chk_err = _parse(["check"])
        check("D11a 既有 check 子命令仍在且绑定处理函数",
              getattr(_ns_chk, "cmd", None) == "check" and callable(getattr(_ns_chk, "func", None)))
        _buf2 = io.StringIO()
        _so2 = sys.stdout
        sys.stdout = _buf2
        try:
            _rc_chk = env_mod.cmd_check(type("A", (), {"data_root": _tmp, "portable": False})())
        finally:
            sys.stdout = _so2
        check("D11b check 仍返回 EXIT_OK/EXIT_REFUSED 之一",
              _rc_chk in (env_mod.EXIT_OK, env_mod.EXIT_REFUSED), "rc=%r" % (_rc_chk,))
        check("D11c check 输出里仍含它原有的体检项",
              "Python" in _buf2.getvalue() and "操作系统" in _buf2.getvalue())
    finally:
        shutil.rmtree(_tmp, ignore_errors=True)

# ═══════════════════════════════════════════════════════════════════════════
print("\n" + "=" * 78)
print("H1–H3 护栏")
print("=" * 78)

if env_mod is not None:
    _src = io.open(os.path.join(CODE_ROOT, "packaging", "resolution_env.py"), encoding="utf-8").read()
    _body = _src[_src.find("def collect_doctor("):] if "def collect_doctor(" in _src else ""
    _forbidden = [m for m in ("from core", "import core", "core.pipeline", "core.decision",
                              "core.trust", "core.repair") if m in _body]
    check("H1 doctor 的实现体不 import 判定层（core.*）", not _forbidden, "命中=%r" % (_forbidden,))
    check("H1b doctor 只用标准库",
          all(m not in _body for m in ("import requests", "import yaml", "import tomli")),
          "")

_frozen = ("core/pipeline.py", "core/decision.py", "core/trust.py",
           "core/inject.py", "core/repair_plan.py", "serve.py", "cli.py")
_dirty = subprocess.run(["git", "-C", CODE_ROOT, "diff", "--name-only", "HEAD", "--"] + list(_frozen),
                        capture_output=True, text=True).stdout.strip()
_extra = [x for x in _dirty.splitlines() if x and x != "serve.py"]
check("H2 本次改动不碰判定层/入口（git 层面；serve.py 的既有改动不算）",
      not _extra, "命中=%r" % (_extra,))

_cfg = os.path.expanduser("~/.codex/hooks.json")
_before_cfg = md5(_cfg) if os.path.isfile(_cfg) else None
if env_mod is not None:
    _t = tempfile.mkdtemp(prefix="rslv-doc2-")
    try:
        if _has_collect:
            env_mod.collect_doctor(_t)
    finally:
        shutil.rmtree(_t, ignore_errors=True)
_after_cfg = md5(_cfg) if os.path.isfile(_cfg) else None
check("H3 doctor 不改用户的 hook 配置文件", _before_cfg == _after_cfg,
      "%s → %s" % (_before_cfg, _after_cfg))

# ═══════════════════════════════════════════════════════════════════════════
n_pass = sum(1 for _, c_, _ in RESULTS if c_)
print(f"\n===== {n_pass}/{len(RESULTS)} PASS =====")
sys.exit(0 if n_pass == len(RESULTS) else 1)
