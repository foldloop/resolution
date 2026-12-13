#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""安装产品化 P0-2 · 版本记录与 `upgrade`（**失败测试**）。

为什么要有它
────────────────────────────────────────────────────────────────────────
审计发现的事实：**装出去的副本没有版本身份**。

- `serve.version_info()` 的版本**只来自 git**（`git rev-parse --short HEAD`）；
- 而**交付包不是 git 仓库** —— 实测在交付副本里它返回 `{'git_commit': None, 'source': None}`。
- `install.json` 记了 python / venv / mode / platform / code_root / agents，
  **唯独没有 `version`** ⇒ 无法回答"我装的是哪一版？"、"这个包比我装的新吗？"

于是用户只有两个选择：什么都不做（默默错过升级），或者卸载重装（**丢数据**）。
本阶段补上：**记录版本 → 读版本 → 比版本 → upgrade 幂等升级**。

三条不可越界的边界
────────────────────────────────────────────────────────────────────────
1. **不改现有语义**：`setup` / `check` / `doctor` 的行为与输出结构**不变**
   （`setup` 只是**多写一个字段**；`doctor` 只在报告**顶层**附带版本，items 结构不动）。
2. **不破坏用户资产**：`upgrade` **绝不删**数据根里的任何东西、不动数据库内容、
   不碰任何 Agent 配置文件。它只是把"幂等安装那三步"（venv / 种子 / init）重跑一遍。
3. **fail-safe**：`install.json` 是**最后**才写的，且写前先备份；
   任何一步失败都返回非 0 并**保留旧的 install.json**（不留半截 JSON）。

────────────────────────────────────────────────────────────────────────
契约（U1–U12；红阶段必须全红）
────────────────────────────────────────────────────────────────────────
U1  `PRODUCT_VERSION` 存在且是非空字符串（产品版本的**唯一来源**，不依赖 git）。
U2  `write_meta()` 写出的 `install.json` **含 `version` 字段**。
U3  `read_installed_version()` 能读出它；**旧版 install.json 没有 version 时返回 None**（向后兼容）。
U4  `compare_versions()` 正确：相等 / 升 / 降 / 位数不同（1.10 > 1.9）/ 非数字后缀容错。
U5  `upgrade` 子命令已注册（带 `--data-root` / `--port` / `--yes`）。
U6  `cmd_upgrade` **幂等**：连跑两次，install.json 内容一致、DB 字节不变。
U7  `upgrade` **保留用户数据**：数据根里的数据库与自造哨兵文件都还在、内容未变。
U8  `upgrade` **不动用户 Agent 配置**（`~/.codex/hooks.json` 逐字节不变）。
U9  版本相同时**不重复破坏性初始化**（DB 字节不变 —— 证明没有重跑迁移）。
U10 **fail-safe**：升级前先备份 install.json；中间步失败时返回非 0 且 install.json 仍是**旧的有效 JSON**。
U11 `doctor` 报告**顶层**附带产品版本与已装版本（items 结构不变）。
U12 `cmd_info` 输出里含版本号。

────────────────────────────────────────────────────────────────────────
护栏（H1–H3；现在必须绿）
────────────────────────────────────────────────────────────────────────
H1 `setup` / `check` / `doctor` 语义不变：doctor 的 items 仍 9 项、状态仍只三档。
H2 判定层与入口（core/ serve.py / cli.py）本阶段零改动。
H3 `upgrade` 不删数据根任何文件。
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


def md5(path):
    try:
        return hashlib.md5(io.open(path, "rb").read()).hexdigest()
    except Exception:
        return None


def load_env():
    spec = importlib.util.spec_from_file_location(
        "resolution_env_upg", os.path.join(CODE_ROOT, "packaging", "resolution_env.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def make_installed(root):
    """造一个"已安装"的数据根：真跑 cli.py init（有真库、真种子）。"""
    os.makedirs(os.path.join(root, "data", "experiences"), exist_ok=True)
    os.makedirs(os.path.join(root, "data", "failures"), exist_ok=True)
    p = subprocess.run([sys.executable, os.path.join(CODE_ROOT, "cli.py"), "--root", root, "init"],
                       capture_output=True, text=True, timeout=300)
    return p


def snapshot(root):
    out = {}
    for dp, dn, fn in os.walk(root):
        dn[:] = [d for d in dn if d != "__pycache__"]
        for f in fn:
            if f.endswith(".pyc"):
                continue
            q = os.path.join(dp, f)
            out[os.path.relpath(q, root).replace("\\", "/")] = md5(q)
    return out


E = load_env()

# ═══════════════════════════════════════════════════════════════════════════
print("\n" + "=" * 78)
print("U1–U4 版本常量 / 记录 / 读取 / 比较")
print("=" * 78)

_pv = getattr(E, "PRODUCT_VERSION", None)
check("U1a 提供 PRODUCT_VERSION（产品版本唯一来源，不依赖 git）",
      isinstance(_pv, str) and _pv.strip(), "实得=%r" % (_pv,))
check("U1b PRODUCT_VERSION 长得像版本号（点分数字）",
      bool(_pv) and all(p.isdigit() for p in str(_pv).split(".") if p), "实得=%r" % (_pv,))

_riv = getattr(E, "read_installed_version", None)
check("U1c 提供 read_installed_version()", callable(_riv))
_cv = getattr(E, "compare_versions", None)
check("U1d 提供 compare_versions()", callable(_cv))

if callable(_cv):
    _cases = [("1.0.0", "1.0.0", 0), ("1.0.1", "1.0.0", 1), ("1.0.0", "1.0.1", -1),
              ("1.10.0", "1.9.0", 1), ("2.0", "10.0", -1), ("1.0.0-beta", "1.0.0", 0)]
    _bad = []
    for a, b, want in _cases:
        try:
            got = _cv(a, b)
        except Exception as e:                                   # noqa: BLE001
            got = "raise:%s" % e
        if got != want:
            _bad.append("%s vs %s ⇒ %r（期望 %d）" % (a, b, got, want))
    check("U4 compare_versions 比较正确（相等/升降/位数/非数字后缀）", not _bad, "错=%r" % (_bad,))

# ═══════════════════════════════════════════════════════════════════════════
print("\n" + "=" * 78)
print("U2–U3 install.json 的 version 字段（向后兼容）")
print("=" * 78)

_r1 = tempfile.mkdtemp(prefix="rslv-upg1-")
try:
    make_installed(_r1)
    # 旧版 install.json：**没有** version 键
    with io.open(os.path.join(_r1, "install.json"), "w", encoding="utf-8") as fh:
        json.dump({"platform": "windows", "code_root": CODE_ROOT}, fh)
    check("U3a 旧版 install.json（无 version）⇒ read_installed_version 返回 None",
          callable(_riv) and _riv(_r1) is None, "实得=%r" % (_riv(_r1) if callable(_riv) else "?"))

    E.write_meta(_r1, python=sys.executable, mode="installed")
    _got = _riv(_r1) if callable(_riv) else None
    _meta = json.load(io.open(os.path.join(_r1, "install.json"), encoding="utf-8"))
    check("U2a write_meta 后 install.json 含 version 字段",
          "version" in _meta, "实得键=%r" % (sorted(_meta.keys()),))
    check("U2b read_installed_version 读出的值等于 PRODUCT_VERSION",
          bool(_pv) and _got == _pv, "实得=%r 期望=%r" % (_got, _pv))
    _need = ("platform", "code_root", "python", "mode", "version")
    check("U2c 既有字段一个没少（向后兼容）",
          all(k in _meta for k in _need), "缺=%r" % ([k for k in _need if k not in _meta],))
finally:
    shutil.rmtree(_r1, ignore_errors=True)

# ═══════════════════════════════════════════════════════════════════════════
print("\n" + "=" * 78)
print("U5 upgrade 子命令注册")
print("=" * 78)

_ap = E.build_parser()


def _parse(argv):
    try:
        return _ap.parse_args(argv), None
    except SystemExit as e:                                     # noqa: BLE001
        return None, e


_u, _e = _parse(["upgrade"])
check("U5a parser 认识 upgrade 子命令",
      _u is not None and getattr(_u, "cmd", None) == "upgrade",
      "实得=%r" % (None if _u is None else getattr(_u, "cmd", None),))
check("U5b upgrade 绑定了处理函数", _u is not None and callable(getattr(_u, "func", None)))
_sub = next((a for a in _ap._actions
            if hasattr(a, "_name_parser_map") or hasattr(a, "name_parser_map")), None)
_upg_parser = ((getattr(_sub, "_name_parser_map", None) or getattr(_sub, "name_parser_map", None)) or {}).get("upgrade") \
    if _sub else None
check("U5c upgrade **没有**需要确认的破坏性步骤（故不需要 --yes 这类开关）",
      _upg_parser is not None and not any(a.required for a in _upg_parser._actions),
      "实得必填参数=%r" % ([a.dest for a in _upg_parser._actions if a.required]
                            if _upg_parser else "no-subparser",))
_cu, _ = _parse(["check"])
check("U5d 既有 check 子命令不受影响", _cu is not None and callable(getattr(_cu, "func", None)))

# ═══════════════════════════════════════════════════════════════════════════
print("\n" + "=" * 78)
print("U6–U10 upgrade 的幂等 / 保数据 / fail-safe")
print("=" * 78)

_has_cmd = hasattr(E, "cmd_upgrade")
check("U6a 提供 cmd_upgrade()", _has_cmd)

_cfg = os.path.expanduser("~/.codex/hooks.json")
_cfg_before = md5(_cfg) if os.path.isfile(_cfg) else None

if _has_cmd:
    _r2 = tempfile.mkdtemp(prefix="rslv-upg2-")
    try:
        make_installed(_r2)
        _sentinel = os.path.join(_r2, "USER-DATA-SENTINEL.txt")
        with io.open(_sentinel, "w", encoding="utf-8") as fh:
            fh.write("用户自己的数据，不能动")
        E.write_meta(_r2, python=sys.executable, mode="installed")

        _db = os.path.join(_r2, "resolution.db")
        _db_before = md5(_db)
        _snap_before = snapshot(_r2)

        def _run_upg():
            return E.cmd_upgrade(type("A", (), {"data_root": _r2, "port": 8765})())

        _buf = io.StringIO()
        _so = sys.stdout
        sys.stdout = _buf
        try:
            _rc1 = _run_upg()
            _json1 = json.load(io.open(os.path.join(_r2, "install.json"), encoding="utf-8"))
            _m1 = io.open(os.path.join(_r2, "install.json"), encoding="utf-8").read()
            _rc2b = _run_upg()                       # 第二次：验证幂等
            _m2 = io.open(os.path.join(_r2, "install.json"), encoding="utf-8").read()
        finally:
            sys.stdout = _so

        check("U6a upgrade 正常返回 EXIT_OK", _rc1 == E.EXIT_OK, "rc=%r" % (_rc1,))
        check("U6b upgrade 幂等：连跑两次 install.json 内容一致",
              _m1 == _m2, "第一次≠第二次")
        check("U6c upgrade 幂等：两次都返回 EXIT_OK", _rc2b == E.EXIT_OK, "第二次 rc=%r" % (_rc2b,))

        check("U7a 用户数据：自造文件仍在", os.path.isfile(_sentinel))
        check("U7b 用户数据：数据库仍在", os.path.isfile(_db))
        _db_after = md5(_db)
        check("U9 版本相同 ⇒ 不重复破坏性初始化（DB 字节不变）", _db_after == _db_before,
              "前=%s 后=%s" % (_db_before, _db_after))
        _snap_after = snapshot(_r2)
        _gone = sorted(set(_snap_before) - set(_snap_after))
        _changed = sorted(k for k in set(_snap_before) & set(_snap_after)
                          if _snap_before[k] != _snap_after[k])
        check("U7c upgrade 不删数据根任何文件", not _gone, "消失=%r" % (_gone,))
        check("U7d upgrade 只改 install.json（其它文件字节不变）",
              set(_changed) <= {"install.json"}, "变更=%r" % (_changed,))
        check("U2c-bis upgrade 后 version 字段正确", _json1.get("version") == _pv,
              "实得=%r" % (_json1.get("version"),))

        _backups = [f for f in os.listdir(_r2) if f.startswith("install.json") and f != "install.json"]
        check("U10a upgrade 写 install.json 前留了备份", bool(_backups), "实得=%r" % (_backups,))

        # ── fail-safe：中间步失败 ⇒ 旧 install.json 仍是有效 JSON ──────────
        _orig_init = E._run_init
        try:
            E._run_init = lambda *a, **k: type("R", (), {"returncode": 1, "stdout": "", "stderr": "boom"})()
            _buf2 = io.StringIO()
            _so2 = sys.stdout
            sys.stdout = _buf2
            try:
                _rc_fail = _run_upg()
            finally:
                sys.stdout = _so2
        finally:
            E._run_init = _orig_init
        _still = None
        try:
            _still = json.load(io.open(os.path.join(_r2, "install.json"), encoding="utf-8"))
        except Exception as e:                                    # noqa: BLE001
            _still = "解析失败：%s" % e
        check("U10b 中间步失败 ⇒ upgrade 返回 EXIT_REFUSED（非 0）",
              _rc_fail == E.EXIT_REFUSED, "rc=%r" % (_rc_fail,))
        check("U10c 中间步失败 ⇒ install.json 仍是**旧的有效 JSON**（不留半状态）",
              isinstance(_still, dict), "实得=%r" % (_still,))
    finally:
        shutil.rmtree(_r2, ignore_errors=True)

_cfg_after = md5(_cfg) if os.path.isfile(_cfg) else None
check("U8 upgrade 不动用户 Agent 配置（hooks.json 逐字节不变）", _cfg_before == _cfg_after,
      "%s → %s" % (_cfg_before, _cfg_after))

# ═══════════════════════════════════════════════════════════════════════════
print("\n" + "=" * 78)
print("U11–U12 版本对外可见")
print("=" * 78)

_r3 = tempfile.mkdtemp(prefix="rslv-upg3-")
try:
    _rep = E.collect_doctor(_r3)
    check("U11a doctor 报告顶层附带 product_version",
          bool(_pv) and _rep.get("product_version") == _pv,
          "实得=%r（PRODUCT_VERSION=%r）" % (_rep.get("product_version"), _pv))
    check("U11b doctor 报告顶层附带 installed_version（未装时为 None）",
          "installed_version" in _rep, "实得=%r" % sorted(_rep.keys()))
    check("U11c doctor 的 items 结构未变（仍 9 项、状态仍三档）",
          len(_rep.get("items") or []) == 9
          and all(it["status"] in ("ok", "warn", "fail") for it in _rep["items"]),
          "items=%d" % len(_rep.get("items") or []))

    _buf3 = io.StringIO()
    _so3 = sys.stdout
    sys.stdout = _buf3
    try:
        E.cmd_info(type("A", (), {"data_root": _r3, "portable": False})())
    finally:
        sys.stdout = _so3
    check("U12 cmd_info 输出里含版本号", str(_pv) in _buf3.getvalue(),
          "输出=%r" % _buf3.getvalue()[:200])
finally:
    shutil.rmtree(_r3, ignore_errors=True)

# ═══════════════════════════════════════════════════════════════════════════
print("\n" + "=" * 78)
print("H1–H3 护栏")
print("=" * 78)

_src = io.open(os.path.join(CODE_ROOT, "packaging", "resolution_env.py"), encoding="utf-8").read()
_body = _src[_src.find("def cmd_upgrade("):] if "def cmd_upgrade(" in _src else ""
check("H1a upgrade 的实现体不 import 判定层（core.*）",
      not [m for m in ("from core", "import core", "core.pipeline", "core.decision", "core.trust")
           if m in _body], "")
check("H1b upgrade 不用第三方依赖",
      all(m not in _body for m in ("import requests", "import yaml", "import tomli")), "")

_frozen = ("core/pipeline.py", "core/decision.py", "core/trust.py", "core/inject.py",
           "core/repair_plan.py", "serve.py", "cli.py")
_dirty = subprocess.run(["git", "-C", CODE_ROOT, "diff", "--name-only", "HEAD", "--"] + list(_frozen),
                        capture_output=True, text=True).stdout.strip()
_extra = [x for x in _dirty.splitlines() if x and x != "serve.py"]
check("H2 本阶段不碰判定层与入口（serve.py 的既有改动不算）", not _extra, "命中=%r" % (_extra,))

_r4 = tempfile.mkdtemp(prefix="rslv-upg4-")
try:
    if _has_cmd:
        # 最坏情况：数据根里**只有**用户自己的东西，没有 venv、没有库（半装 / 损坏场景）。
        # 断言 upgrade 依然**不删用户数据**，且 install.json 是有效 JSON。
        _sent4 = os.path.join(_r4, "我的重要数据.txt")
        with io.open(_sent4, "w", encoding="utf-8") as fh:
            fh.write("升级绝不能碰它")
        _b4 = set(snapshot(_r4))
        _buf4 = io.StringIO()
        _so4 = sys.stdout
        sys.stdout = _buf4
        try:
            E.cmd_upgrade(type("A", (), {"data_root": _r4, "port": 8765})())
        finally:
            sys.stdout = _so4
        _gone4 = sorted(_b4 - set(snapshot(_r4)))
        check("H3 最坏情况（无 venv 无库）也不删用户数据",
              os.path.isfile(_sent4) and not _gone4,
              "用户文件还在=%s 消失=%r" % (os.path.isfile(_sent4), _gone4))
        _ok4 = False
        try:
            _ok4 = isinstance(json.load(io.open(os.path.join(_r4, "install.json"),
                                             encoding="utf-8")), dict)
        except Exception:                                       # noqa: BLE001
            _ok4 = False
        check("H3b 升级后 install.json 是有效 JSON（不留半截）", _ok4)
finally:
    shutil.rmtree(_r4, ignore_errors=True)

# ═══════════════════════════════════════════════════════════════════════════
n_pass = sum(1 for _, c_, _ in RESULTS if c_)
print(f"\n===== {n_pass}/{len(RESULTS)} PASS =====")
sys.exit(0 if n_pass == len(RESULTS) else 1)
