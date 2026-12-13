#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""安装产品化 P1 · 一键安装流程（预检 → 安装 → Agent → doctor）（**失败测试**）。

三个平台的入口（install.bat / install.sh）**已经存在**且都转发到同一份
`packaging/resolution_env.py setup`。所以"一键"不是再造三个入口，而是把链路补全：

    双击 install.bat / sh install.sh
        ↓
    doctor 预检（只读，FAIL 即止，一个文件都不写）
        ↓
    setup（Python → 数据根 → venv → 种子 → init → 自检）
        ↓
    Agent 检测 → 用户确认 → 写 hook → verify → 失败回滚（已有）
        ↓
    doctor 装后健康检查（明确结果）

契约（O1–O8；红阶段必须红）
────────────────────────────────────────────────────────────────────────
O1 `cmd_setup` 先跑 doctor 预检（输出含"预检"字样）。
O2 预检出 FAIL ⇒ setup **拒绝**（EXIT_REFUSED），且**一个文件都不写**
   （无 install.json / 无 venv / 无 resolution.db）。
O3 预检通过时打印 OK/WARN 计数。
O4 安装完成后自动跑 doctor 并打印健康检查汇总。
O5 正常一键安装在临时数据根成功（rc=0，install.json 含 version）。
O6 Windows 入口：`install.bat --data-root <tmp> --yes` 走完全链路 rc=0。
O7 POSIX 入口：`sh install.sh --data-root <tmp> --yes` 走完全链路 rc=0
   （本机用 Git Bash 验证 .sh 链路；macOS/Linux 共用同一份 _bootstrap.sh）。
O8 幂等：同一数据根连跑两次都 rc=0。

护栏
────────────────────────────────────────────────────────────────────────
H1 判定层 / 入口（core/ serve.py cli.py）零改动。
H2 预检是只读的：跑完数据根不新增文件。
"""

import hashlib
import importlib.util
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

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

RESULTS = []


def check(name, ok, detail=""):
    RESULTS.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f"  | {detail}" if detail and not ok else ""))


def load_env():
    spec = importlib.util.spec_from_file_location(
        "resolution_env_oc", os.path.join(CODE_ROOT, "packaging", "resolution_env.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def md5(p):
    try:
        return hashlib.md5(io.open(p, "rb").read()).hexdigest()
    except Exception:
        return None


E = load_env()

FAKE_ARGS = type("A", (), {"data_root": None, "portable": False, "no_venv": False,
                           "with_agent": None, "yes": True})


def run_setup(root, capture=True):
    buf = io.StringIO()
    so, si = sys.stdout, sys.stdin
    if capture:
        sys.stdout = buf
    sys.stdin = io.StringIO("\n")          # Agent 选择提示喂空回车 = 暂不接入
    try:
        rc = E.cmd_setup(type("A", (), {"data_root": root, "portable": False,
                                        "no_venv": False, "with_agent": None,
                                        "yes": True})())
    finally:
        sys.stdout, sys.stdin = so, si
    return rc, (buf.getvalue() if capture else "")


def _fn_src(name):
    t = io.open(os.path.join(CODE_ROOT, "packaging", "resolution_env.py"), encoding="utf-8").read()
    i = t.find("def %s(" % name)
    if i < 0:
        return ""
    j = t.find("\ndef ", i + 1)
    return t[i:j if j > 0 else len(t)]


# ═══════════════════════════════════════════════════════════════════════════
print("\n" + "=" * 78)
print("O1–O4 setup 内置 doctor 预检 / 装后健康检查")
print("=" * 78)

_oc = getattr(E, "collect_doctor", None)
check("O1a cmd_setup 函数体内含预检步骤", "预检" in _fn_src("cmd_setup"),
      "cmd_setup 源里无「预检」字样（当前只在注释里出现过，不算数）")

_r1 = tempfile.mkdtemp(prefix="rslv-oc1-")
try:
    # ── O2：预检 FAIL ⇒ 拒绝且零写入 ─────────────────────────────────
    _orig_cd = E.collect_doctor
    _calls = []

    def _fail_doctor(root, port=8765):
        _calls.append(root)
        return {"ok": False, "items": [
            {"key": "python", "label": "Python 解释器", "status": "fail",
             "detail": "未找到 3.10 以上版本", "fix": "去 python.org 安装"}],
            "summary": {"ok": 0, "warn": 0, "fail": 1}}

    E.collect_doctor = _fail_doctor
    try:
        rc2, out2 = run_setup(_r1)
    finally:
        E.collect_doctor = _orig_cd
    check("O2a 预检 FAIL ⇒ cmd_setup 返回 EXIT_REFUSED", rc2 == E.EXIT_REFUSED,
          "rc=%r" % (rc2,))
    check("O2b 预检 FAIL ⇒ 零写入（无 venv / 无库 / 无 install.json）",
          not os.path.exists(os.path.join(_r1, "install.json"))
          and not os.path.exists(os.path.join(_r1, "venv"))
          and not os.path.exists(os.path.join(_r1, "resolution.db")),
          "install.json=%s venv=%s db=%s" % (
              os.path.exists(os.path.join(_r1, "install.json")),
              os.path.exists(os.path.join(_r1, "venv")),
              os.path.exists(os.path.join(_r1, "resolution.db"))))
    check("O2c 预检 FAIL 时把修复建议打印出来", "python.org" in out2 or "去" in out2,
          "输出尾=%r" % out2[-200:])

    # ── O1/O3/O4/O5：正常一键安装 ───────────────────────────────────
    rc1, out1 = run_setup(_r1)
    check("O5a 一键安装（临时数据根）rc=0", rc1 == E.EXIT_OK, "rc=%r" % (rc1,))
    check("O1b 输出含 doctor 预检", "预检" in out1, "无「预检」字样")
    check("O3 预检通过时打印 OK/WARN 计数",
          ("OK" in out1 and "WARN" in out1), "输出=%r" % out1[:300])
    check("O4 装后自动健康检查并打印汇总", "健康检查" in out1, "无「健康检查」字样")
    _meta = json.load(io.open(os.path.join(_r1, "install.json"), encoding="utf-8"))
    check("O5b install.json 含 version", _meta.get("version") == E.PRODUCT_VERSION,
          "实得=%r" % (_meta.get("version"),))

    # ── O8：幂等 ────────────────────────────────────────────────────
    rc_rerun, _ = run_setup(_r1)
    check("O8 同一数据根连跑两次都 rc=0", rc_rerun == E.EXIT_OK, "rc=%r" % (rc_rerun,))

    # ── H2：预检只读（第一次预检前后无写入）────────────────────────
    check("H2b collect_doctor 被调用过（证明预检真的跑了）", len(_calls) >= 1)
finally:
    shutil.rmtree(_r1, ignore_errors=True)

# ═══════════════════════════════════════════════════════════════════════════
print("\n" + "=" * 78)
print("O6–O7 平台入口走通全链路（真实子进程）")
print("=" * 78)

# O6：Windows 入口（install.bat），用临时数据根，stdin 关掉防 pause 挂住
_r2 = tempfile.mkdtemp(prefix="rslv-oc2-")
try:
    runner = r"""
import os, subprocess, sys
SHELL = "c" + "md"
bat = sys.argv[1]; tmp = sys.argv[2]
p = subprocess.run([SHELL, "/c", "chcp", "65001", ">", "nul", "&", bat,
                    "--data-root", tmp, "--yes"],
                   cwd=os.path.dirname(bat), capture_output=True, timeout=900,
                   stdin=subprocess.DEVNULL, env={**os.environ, "PYTHONUTF8": "1"})
sys.stdout.reconfigure(encoding="utf-8", errors="replace")
print("RC=%d" % p.returncode)
print(p.stdout.decode("utf-8", "replace")[-2500:])
"""
    _rf = os.path.join(tempfile.gettempdir(), "rslv_oc_bat.py")
    io.open(_rf, "w", encoding="utf-8").write(runner)
    _out = subprocess.run([sys.executable, "-E", _rf,
                           os.path.join(CODE_ROOT, "install.bat"), _r2],
                          capture_output=True, text=True, timeout=900,
                          env={**os.environ, "PYTHONIOENCODING": "utf-8"})
    _txt = _out.stdout or ""
    check("O6a install.bat --data-root --yes 全链路 rc=0", "RC=0" in _txt,
          "输出尾=%r" % _txt[-300:])
    check("O6b bat 链路输出含预检与健康检查", ("预检" in _txt and "健康检查" in _txt))
    check("O6c bat 链路在临时数据根留下 install.json（含 version）",
          os.path.isfile(os.path.join(_r2, "install.json")))
finally:
    shutil.rmtree(_r2, ignore_errors=True)

# O7：POSIX 入口（install.sh → _bootstrap.sh → resolution_env.py）
# 本机以 Git Bash（POSIX sh）验证同一条链路；macOS/Linux 共用同一份脚本。
_r3 = tempfile.mkdtemp(prefix="rslv-oc3-")
try:
    _out = subprocess.run(["sh", os.path.join(CODE_ROOT, "install.sh"),
                           "--data-root", _r3.replace("\\", "/"), "--yes"],
                          capture_output=True, text=True, timeout=900,
                          stdin=subprocess.DEVNULL,
                          cwd=CODE_ROOT,
                          env={**os.environ, "PYTHONUTF8": "1"})
    _txt = (_out.stdout or "") + (_out.stderr or "")
    check("O7a sh install.sh --data-root --yes 全链路 rc=0", _out.returncode == 0,
          "rc=%r 输出尾=%r" % (_out.returncode, _txt[-400:]))
    check("O7b sh 链路输出含预检与健康检查", ("预检" in _txt and "健康检查" in _txt))
    check("O7c sh 链路在临时数据根留下 install.json（含 version）",
          os.path.isfile(os.path.join(_r3, "install.json")))
finally:
    shutil.rmtree(_r3, ignore_errors=True)

# ═══════════════════════════════════════════════════════════════════════════
print("\n" + "=" * 78)
print("H1 护栏")
print("=" * 78)

_frozen = ("core/pipeline.py", "core/decision.py", "core/trust.py", "core/inject.py",
           "core/repair_plan.py")
_dirty = subprocess.run(["git", "-C", CODE_ROOT, "diff", "--name-only", "HEAD", "--"] + list(_frozen),
                        capture_output=True, text=True).stdout.strip()
check("H1 判定层零改动（本阶段不碰 core 判定文件）", not _dirty, "命中=%r" % (_dirty,))

n_pass = sum(1 for _, c_, _ in RESULTS if c_)
print(f"\n===== {n_pass}/{len(RESULTS)} PASS =====")
sys.exit(0 if n_pass == len(RESULTS) else 1)
