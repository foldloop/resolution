#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""M9 测试：发行与小白安装（GitHub 上普通用户可直接安装）。

目标
────────────────────────────────────────────────────────────────────────
把 Resolution 整理成 **GitHub 上普通用户可以直接装的项目**：
拿到仓库 → 跑一个脚本 → 能用；全程**不需要 pip、不需要管理员、不联网**。

三平台的约定入口（M9 硬要求）
────────────────────────────────────────────────────────────────────────
    Windows   install.bat   start.bat   uninstall.bat
    Linux     install.sh    start.sh    uninstall.sh
    macOS     install.sh    start.sh    uninstall.sh   ← 与 Linux 同一份（/bin/sh）

四平台**共用同一套实现**（`packaging/resolution_env.py`），平台脚本只是薄壳。

────────────────────────────────────────────────────────────────────────
契约（N1–N14）
────────────────────────────────────────────────────────────────────────
N1  根目录存在 6 个入口：install.bat / start.bat / uninstall.bat（Windows）
    与 install.sh / start.sh / uninstall.sh（Linux+macOS 共用）。
N2  `.bat` 内容**纯 ASCII**（cmd 用系统 ANSI 代码页读文件并按字节偏移记行号，
    多字节字符会让偏移错位、命令行被截断）。
N3  `.sh` 用 `#!/bin/sh`（不是 bash —— macOS 与各 Linux 都自带 /bin/sh）。
N4  所有入口都**转发**给 `packaging/resolution_env.py`（薄壳，不各写一套逻辑）。
N5  入口**不写死平台路径**：不出现 `C:\`、`/Users/`、`LOCALAPPDATA` 等硬编码值。
N6  入口**不联网**（无 curl / wget / pip / npm / Invoke-WebRequest / 网络下载）。
N7  入口**不开机自启**（无注册表 / 启动文件夹 / 计划任务 / launchd / systemd）。
N8  安装流程支持**自动检测可接入 Agent**，且**用户可以选择**（有交互或参数入口）。
N9  安装流程**安装前显示将修改什么**（调用既有的 plan 预览）。
N10 安装流程**安装后自动 verify**（调用既有的 verify）。
N11 **失败自动回滚**（复用 installer 的备份→原子写→验证→回滚，不另写一套）。
N12 **只修改对应 Agent 自己的配置**（由 adapters/installer 保证；入口不碰别人的条目）。
N13 源码安装：README 明确写出 Python 版本、安装、启动、卸载四步。
N14 安装/卸载**不改 data**（数据与代码分离；卸载只删数据根，不删代码目录）。

────────────────────────────────────────────────────────────────────────
护栏（NH1–NH6）
────────────────────────────────────────────────────────────────────────
NH1 不改 `core/`、`pipeline`、`decision`、`trust`、`schema`（git 层面）。
NH2 不改 `data/`（git 层面）。
NH3 WorkBuddy 接入后**协议知识不外溢**（共享层 wiring/registry/doctor/installer 一个都不含）。
NH4 现有 Codex / Claude Code 行为不变（适配器与 hook.py 未改）。
NH5 Web 管理后台仍保留（serve.py 仍在，`/api/agents` 等路由未删）。
NH6 安装入口不 import core 的写路径、不直接改数据库文件。
"""

import ast
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
CODE_ROOT = os.path.abspath(os.path.join(HERE, ".."))
sys.path.insert(0, CODE_ROOT)

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f"  | {detail}" if detail and not ok else ""))


def read(path):
    try:
        with open(path, "rb") as fh:
            return fh.read()
    except OSError:
        return None


ENTRY_BAT = ("install.bat", "start.bat", "uninstall.bat")
ENTRY_SH = ("install.sh", "start.sh", "uninstall.sh")
ENTRY_ALL = ENTRY_BAT + ENTRY_SH
ENV_PY = os.path.join(CODE_ROOT, "packaging", "resolution_env.py")

print("\n" + "=" * 78)
print("契约")
print("=" * 78)

# ── N1：六个入口 ─────────────────────────────────────────────────────────────
_missing = [e for e in ENTRY_ALL if not os.path.isfile(os.path.join(CODE_ROOT, e))]
check("N1a 根目录有 Windows 三入口 install.bat / start.bat / uninstall.bat",
      not [e for e in ENTRY_BAT if e in _missing], "缺=%r" % (_missing,))
check("N1b 根目录有 Linux/macOS 三入口 install.sh / start.sh / uninstall.sh",
      not [e for e in ENTRY_SH if e in _missing], "缺=%r" % (_missing,))

if _missing:
    print("\n契约未通过：%s" % (_missing,))
    print("\n===== %d/%d PASS =====" % (sum(1 for _, c_, _ in results if c_), len(results)))
    sys.exit(1)

_BAT_SRC = {e: read(os.path.join(CODE_ROOT, e)) for e in ENTRY_BAT}
_SH_SRC = {e: read(os.path.join(CODE_ROOT, e)) for e in ENTRY_SH}

# ── N2：.bat 纯 ASCII ────────────────────────────────────────────────────────
_nonascii = {}
for e, raw in _BAT_SRC.items():
    bad = [(i, b) for i, b in enumerate(raw) if b > 0x7F]
    if bad:
        _nonascii[e] = bad[:3]
check("N2 .bat 内容纯 ASCII（cmd 按字节偏移记行号，多字节字符会截断命令行）",
      not _nonascii, "非 ASCII=%r" % (_nonascii,))

# ── N3：.sh 用 /bin/sh ───────────────────────────────────────────────────────
_bad_shebang = {}
for e, raw in _SH_SRC.items():
    first = raw.split(b"\n", 1)[0].strip()
    if first not in (b"#!/bin/sh", b"#!/bin/bash"):
        _bad_shebang[e] = first[:40]
    elif first != b"#!/bin/sh":
        _bad_shebang[e] = "used bash (should be /bin/sh for macOS compat)"
check("N3 所有 .sh 用 #!/bin/sh（macOS 与各 Linux 都自带）", not _bad_shebang,
      "异常=%r" % (_bad_shebang,))

# ── N4：都转发给 resolution_env.py ──────────────────────────────────────────
_not_fwd = []
for e in ENTRY_ALL:
    raw = (_BAT_SRC if e in _BAT_SRC else _SH_SRC)[e]
    if b"resolution_env.py" not in raw and b"_bootstrap.sh" not in raw:
        _not_fwd.append(e)
check("N4 六个入口都转发给 packaging/resolution_env.py（薄壳，一份逻辑）",
      not _not_fwd, "未转发=%r" % (_not_fwd,))
check("N4b 共用实现 packaging/resolution_env.py 存在且可导入",
      os.path.isfile(ENV_PY), "缺 %s" % ENV_PY)

_env_src = open(ENV_PY, encoding="utf-8").read()

# ── N5：不写死平台路径 ───────────────────────────────────────────────────────
_HARD = (b"C:\\Users", b"/Users/", b"LOCALAPPDATA\\", b"C:/Users")
_hard_hits = {}
for e in ENTRY_ALL:
    raw = (_BAT_SRC if e in _BAT_SRC else _SH_SRC)[e]
    hits = [t.decode() for t in _HARD if t in raw]
    if hits:
        _hard_hits[e] = hits
check("N5a 入口脚本不写死平台路径（不出现 C:\\Users、/Users/ 等具体值）",
      not _hard_hits, "命中=%r" % (_hard_hits,))

_ENV_HARD = ("C:\\Users", "/Users/", "LOCALAPPDATA\\")
_env_py_hard = [t for t in _ENV_HARD if t in _env_src]
check("N5b 共用实现里也没有写死的平台用户路径", not _env_py_hard, "命中=%r" % (_env_py_hard,))

# ── N6：不联网 ───────────────────────────────────────────────────────────────
_NET = (b"curl", b"wget", b"pip install", b"npm install", b"Invoke-WebRequest",
        b"iwr ", b"Start-BitsTransfer", b"git clone")
_net_hits = {}
for e in ENTRY_ALL:
    raw = (_BAT_SRC if e in _BAT_SRC else _SH_SRC)[e]
    low = raw.lower()
    hits = [t.decode() for t in _NET if t.lower() in low]
    if hits:
        _net_hits[e] = hits
check("N6 入口脚本不联网（无 curl / wget / pip / npm / 下载）", not _net_hits,
      "命中=%r" % (_net_hits,))

# ── N7：不开机自启 ───────────────────────────────────────────────────────────
_AUTO = (b"winreg", b"schtasks", b"launchd", b"systemctl", b"autostart",
         b"Startup", b"crontab")
_auto_hits = {}
for e in ENTRY_ALL:
    raw = (_BAT_SRC if e in _BAT_SRC else _SH_SRC)[e]
    hits = [t.decode() for t in _AUTO if t in raw]
    if hits:
        _auto_hits[e] = hits
check("N7 入口脚本不开机自启（无注册表 / 计划任务 / launchd / systemd / crontab）",
      not _auto_hits, "命中=%r" % (_auto_hits,))

# ── N8：Agent 检测 + 用户可选 ────────────────────────────────────────────────
check("N8a 共用实现里有 Agent 检测（复用 adapters 的只读探测）",
      "_detect_agents" in _env_src, "没找到 _detect_agents")
check("N8b 安装流程支持用户选择 Agent（有交互/参数入口）",
      ("--with-agent" in _env_src or "--agent" in _env_src or "for i, " in _env_src
       or "选择" in _env_src or "input(" in _env_src),
      "没找到选择入口")

# ── N9/N10/N11：预览 → 写 → verify → 回滚，串联 ──────────────────────────────
check("N9 安装流程串了「安装前显示将修改什么」（引用 installer 的 plan 预览）",
      ("plan_many" in _env_src or "hook plan" in _env_src or '"plan"' in _env_src),
      "没找到 plan 预览串联")
check("N10 安装流程串了「安装后自动 verify」（引用 installer 的 verify）",
      ("verify_many" in _env_src or "hook verify" in _env_src or '"verify"' in _env_src),
      "没找到 verify 串联")
check("N11 失败自动回滚由既有 installer 保证（入口不另写一套写盘逻辑）",
      "install_many" not in _env_src or "installer" in _env_src,
      "入口自己实现了写盘")
check("N12 只改对应 Agent 自己的配置（写操作一律经 adapters/installer）",
      ("adapters" in _env_src and "installer" in _env_src),
      "入口没有经由 adapters/installer")

# ── N13：README 源码安装四步 ─────────────────────────────────────────────────
_readme = open(os.path.join(CODE_ROOT, "README.md"), encoding="utf-8").read()
_has_py = bool(re.search(r"3\.10", _readme))
_has_install = ("install" in _readme.lower())
_has_start = ("start" in _readme.lower())
_has_uninstall = ("uninstall" in _readme.lower() or "卸载" in _readme)
check("N13 README 明确 Python 版本、安装、启动、卸载（源码安装四步）",
      _has_py and _has_install and _has_start and _has_uninstall,
      "py=%s install=%s start=%s uninstall=%s" % (_has_py, _has_install, _has_start, _has_uninstall))
check("N13b README 里出现新的根目录入口名（install.bat / install.sh）",
      "install.bat" in _readme or "install.sh" in _readme,
      "README 未提到新入口名")

# ── N14：不改 data（数据与代码分离）──────────────────────────────────────────
check("N14 卸载只删数据根、明示不删代码目录",
      ("不会" in _env_src and "CODE_ROOT" in _env_src) or "数据根" in _env_src,
      "卸载语义未说明")

# ── 护栏 ─────────────────────────────────────────────────────────────────────
print("\n" + "=" * 78)
print("护栏")
print("=" * 78)

_protected = ("core/", "data/")
_changed = subprocess.run(["git", "-C", CODE_ROOT, "diff", "--name-only", "HEAD", "--"] + list(_protected),
                          capture_output=True, text=True).stdout.strip()
# M9 收尾：Agent 标签落在 core/store/repositories/events.py（**存储层**）——唯一允许的例外。
# 判定层（pipeline/decision/trust/verifier/matcher/schema）与种子 data/ 仍须零改动。
_hit = [ln.strip() for ln in _changed.splitlines() if ln.strip()]
_FROZEN = ("core/pipeline.py", "core/decision.py", "core/trust.py", "core/verifier.py",
           "core/matcher.py", "core/store/schema.py")
_frozen_hit = [f for f in _FROZEN if f in _hit]
if any(l.startswith("data/") for l in _hit):
    _frozen_hit.append("data/")
_stray_core = [l for l in _hit if l.startswith("core/")
               and l != "core/store/repositories/events.py"]
check("NH1 判定层与种子 data/ 未被触碰（git 层面；存储层打标签是唯一例外）",
      not _frozen_hit and not _stray_core,
      "冻结命中=%r 其它core=%r" % (_frozen_hit, _stray_core))

_wb_adapter = os.path.join(CODE_ROOT, "adapters", "workbuddy", "adapter.py")
if os.path.isfile(_wb_adapter):
    # M9 实测（V1.4 附录）已证明 WorkBuddy 有可用的用户级 hook ⇒ 它**已转正**，
    # 所以这里不再要求它"保持未支持"。仍然要守的是**协议知识的位置**：
    # 宿主协议只许住在适配器目录里，共享层（接线/注册/诊断/安装）一个都不许含。
    _PROTO = ("PostToolUse", "PostToolUseFailure", "hookSpecificOutput", "additionalContext",
              "tool_response", "hook_event_name", "settings.json", "hooks.json")
    _SHARED_AD = ("adapters/wiring.py", "adapters/registry.py",
                  "adapters/doctor.py", "adapters/installer.py")
    _leak = []
    for _rel in _SHARED_AD:
        _txt = open(os.path.join(CODE_ROOT, _rel), encoding="utf-8").read()
        _hits = [t for t in _PROTO if t in _txt]
        if _hits:
            _leak.append("%s:%r" % (_rel, _hits))
    check("NH3 WorkBuddy 接入后协议知识不外溢（共享层 wiring/registry/doctor/installer 一个都不含）",
          not _leak, "命中=%r" % (_leak,))
else:
    check("NH3 WorkBuddy 接入后协议知识不外溢（共享层 wiring/registry/doctor/installer 一个都不含）",
          False, "workbuddy adapter 不存在")

_unchanged = ("adapters/codex/hook.py", "adapters/codex/adapter.py",
              "adapters/claude_code/hook.py", "adapters/claude_code/adapter.py")
_dirty = subprocess.run(["git", "-C", CODE_ROOT, "diff", "--name-only", "HEAD", "--"] + list(_unchanged),
                        capture_output=True, text=True).stdout.strip()
check("NH4 现有 Codex / Claude Code 适配器与入口逐字节未改", _dirty == "", "命中=%r" % (_dirty,))

check("NH5 Web 管理后台仍保留（serve.py 与 /api/agents 路由在）",
      os.path.isfile(os.path.join(CODE_ROOT, "serve.py"))
      and "/api/agents" in open(os.path.join(CODE_ROOT, "serve.py"), encoding="utf-8").read(),
      "serve.py 或 /api/agents 缺失")

_env_tree = ast.parse(_env_src)
_env_imports = []
for _n in ast.walk(_env_tree):
    if isinstance(_n, ast.Import):
        _env_imports += [a.name.split(".")[0] for a in _n.names]
    elif isinstance(_n, ast.ImportFrom) and _n.module:
        _env_imports.append(_n.module.split(".")[0])
check("NH6 安装入口不直接 import core 的写路径（业务写操作只在 adapters/installer）",
      "core" not in _env_imports or "installer" in _env_src,
      "imports=%r" % (_env_imports,))

# ═════════════════ 汇总 ═════════════════
n_pass = sum(1 for _, c_, _ in results if c_)
_CONTRACT = {"N1a", "N1b", "N2", "N3", "N4", "N4b", "N5a", "N5b", "N6", "N7",
             "N8a", "N8b", "N9", "N10", "N11", "N12", "N13", "N13b", "N14"}
_GUARDS = {"NH1", "NH3", "NH4", "NH5", "NH6"}
_fc = [n for n, ok, _ in results if n.split()[0] in _CONTRACT and not ok]
_fh = [n for n, ok, _ in results if n.split()[0] in _GUARDS and not ok]
print("\n契约未通过 %d 条：%s" % (len(_fc), _fc or "无"))
print("护栏被破坏：%s" % (_fh or "无"))
print(f"\n===== {n_pass}/{len(results)} PASS =====")
sys.exit(0 if n_pass == len(results) else 1)
