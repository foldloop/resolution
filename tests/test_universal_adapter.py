#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""M8 测试：Universal Agent Adapter（统一发现 / 安装 / 卸载 / 验证 / 状态）。

目的
────────────────────────────────────────────────────────────────────────
让 Resolution **不再依赖单一 Agent**：新增一个宿主 = **加一个 adapter 目录 + 在注册表登记一行**，
`core/`、`pipeline`、`decision`、`trust`、`schema`、网页一律**一行不改**。

本文件钉的是"统一接口"这件事本身
────────────────────────────────────────────────────────────────────────
M8 的统一接口**不改变既有 adapter 类的方法面**（X2 钉死 Codex/Claude 适配器
自身不得实现 install/uninstall/verify）——统一接口由**注册层包装**提供：

    adapters/registry.py
        UnifiedAdapter（统一门面）
            detect()   宿主在不在、能不能接
            status()   当前状态（四态：已连接/异常/未配置/未安装；含"未支持"）
            install()  走既有 installer（备份 → 原子写 → 验证 → 失败回滚）
            uninstall() 同上，只删我们那条
            verify()   只读确认当前是不是目标状态

    adapters/registry.py
        REGISTRY   宿主目录的唯一来源（名字 + 模块路径 + 属性名 + 是否可自动接入）
        discover() 按 REGISTRY 装载全部适配器（装载失败**不静默**，如实登记为不可用）
        get(name)  单个取回

────────────────────────────────────────────────────────────────────────
契约（M1–M10）
────────────────────────────────────────────────────────────────────────
M1  注册表 `REGISTRY` 存在，每项给出 (名字, 模块路径, 属性名)；**名字唯一**。
M2  `discover()` 装载出全部已登记宿主；每个返回 `UnifiedAdapter`。
M3  统一接口五方法齐备：`detect/install/uninstall/verify/status`，且都可调用（不抛 NotImplementedError）。
M4  `detect()` 如实回答"宿主在不在 / 能不能自动接入"，**只读**（不写任何文件）。
M5  `status()` 返回四态之一 + reason，且**跨宿主同一套词**。
M6  **WorkBuddy 必须在注册表里**，且已声明可自动接入（M9 实测转正）；状态仍须如实（不得假装已连接）。
M7  `UnifiedAdapter.install/uninstall/verify` 委托既有 `installer`（不另起一套写盘逻辑）。
M8  `REGISTRY` 是发现的**唯一来源**：doctor / installer / 网页都从它取名单（不再各写一份）。
M9  跨平台：注册表与统一门面**不出现 Windows 专属路径**（`C:\`、`AppData`、`%LOCALAPPDATA%` 等）。
M10 现有 Codex/Claude Code 宿主**行为不变**：两家的 `hook.py`、`adapter.py` 逐字节未改。

护栏
────────────────────────────────────────────────────────────────────────
H1  `adapters/base.py` 契约**未被改动**（抽象方法仍恰为 parse/normalize/wrap_injection）。
H2  `core/`、`pipeline`、`decision`、`trust`、`schema` 未被触碰（git 层面）。
H3  统一接口层不 import `core`（分层方向不可反转）。
H4  Codex/Claude 适配器**仍不实现** install/uninstall/verify（X2 的约束继续成立）。
H5  `adapters/registry.py` 不含任何宿主专有协议/字段名（只用中性词汇）。
H6  WorkBuddy 适配器若存在，也**不实现** install/uninstall/verify（与 H4 同姿态）。
"""

import ast
import hashlib
import os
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


def sha(p):
    if not os.path.isfile(p):
        return None
    with open(p, "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()


# ── 载入被测模块 ─────────────────────────────────────────────────────────────
REG_PY = os.path.join(CODE_ROOT, "adapters", "registry.py")

print("\n" + "=" * 78)
print("契约")
print("=" * 78)

if not os.path.isfile(REG_PY):
    check("M0 adapters/registry.py 存在（统一注册层的落点）", False, "文件不存在: %s" % REG_PY)
    print("\n契约未通过：M0")
    print("\n===== 0/%d PASS =====" % len(results))
    sys.exit(1)

from adapters import registry as REG  # noqa: E402

# ── M1：注册表结构 ───────────────────────────────────────────────────────────
_names = []
_shape_ok = True
for item in REG.REGISTRY:
    if isinstance(item, dict):
        nm = item.get("name")
    else:
        nm = getattr(item, "name", None)
    if not nm:
        # 允许 (name, module, attr[, can_auto]) 元组形状
        if isinstance(item, (tuple, list)) and len(item) >= 3:
            nm = item[0]
        else:
            _shape_ok = False
            continue
    _names.append(nm)
check("M1a 注册表 REGISTRY 每项都能取出宿主名", _shape_ok and bool(_names),
      "实得=%r" % (REG.REGISTRY,))
check("M1b 注册表里的宿主名唯一（不重复登记）",
      len(_names) == len(set(_names)), "实得=%r" % (_names,))

# ── M2：发现 ─────────────────────────────────────────────────────────────────
_loaded = REG.discover()
check("M2a discover() 装载出全部已登记宿主",
      isinstance(_loaded, dict) and set(_loaded) == set(_names),
      "期望=%r 实得=%r" % (sorted(_names), sorted(_loaded) if isinstance(_loaded, dict) else _loaded))
check("M2b 每个宿主返回统一门面（有 detect/status/install/uninstall/verify）",
      all(all(callable(getattr(a, m, None))
              for m in ("detect", "status", "install", "uninstall", "verify"))
          for a in _loaded.values()),
      "实得=%r" % ({k: type(v).__name__ for k, v in _loaded.items()},))

# ── M3：五方法都可用（不抛 NotImplementedError）──────────────────────────────
_problems = {}
for _n, _a in _loaded.items():
    for _m in ("detect", "status", "verify"):
        try:
            getattr(_a, _m)()
        except NotImplementedError:
            _problems.setdefault(_n, []).append(_m)
        except Exception:
            pass                    # 其它异常不算"未实现"（可能是环境问题）
check("M3 统一接口的只读三方法对每个宿主都可调用（不抛 NotImplementedError）",
      not _problems, "未实现=%r" % (_problems,))

# ── M4/M5：detect / status 形状与只读 ────────────────────────────────────────
_d = _loaded["codex"].detect()
check("M4 detect() 返回 {present, config_path, auto_supported, reason}（不猜、如实）",
      isinstance(_d, dict)
      and set(("present", "auto_supported", "reason")) <= set(_d),
      "实得=%r" % (_d,))

_states = {}
for _n, _a in _loaded.items():
    _s = _a.status()
    _states[_n] = _s.get("state") if isinstance(_s, dict) else None
check("M5 status() 每个宿主都带四态之一 + reason（跨宿主同一套词）",
      all(v in ("已连接", "异常", "未配置", "未安装", "未支持") for v in _states.values())
      and all(isinstance(_a.status().get("reason"), str)
              for _a in _loaded.values()),
      "实得=%r" % (_states,))

# ── M6：WorkBuddy 在册；M9 实测后**已转正**（可自动接入），状态仍须如实 ──────
check("M6a WorkBuddy 出现在注册表里（可被发现）", "workbuddy" in _names,
      "实得=%r" % (_names,))
if "workbuddy" in _loaded:
    _wb = _loaded["workbuddy"].status()
    _wb_d = _loaded["workbuddy"].detect()
    check("M6b WorkBuddy 已声明可自动接入（M9 实测转正），且状态仍如实报（不假装已连接）",
          _wb_d.get("auto_supported") is True
          and _wb.get("state") in ("已连接", "异常", "未配置", "未安装")
          and isinstance(_wb.get("reason"), str),
          "status=%r detect=%r" % (_wb, _wb_d))
else:
    check("M6b WorkBuddy 已声明可自动接入（M9 实测转正），且状态仍如实报（不假装已连接）", False,
          "workbuddy 未装载")

# ── M7：委托既有 installer（不另起写盘逻辑）──────────────────────────────────
_members = {m for m in dir(_loaded["codex"]) if not m.startswith("_")}
check("M7a 统一门面暴露 install/uninstall/verify（写路径的统一入口）",
      {"install", "uninstall", "verify"} <= _members, "实得=%r" % (sorted(_members),))
_reg_src = open(REG_PY, encoding="utf-8").read()
check("M7b 统一门面把写操作委托给既有 installer（源码里出现 installer 引用）",
      "installer" in _reg_src, "registry.py 里没有引用 installer")

# ── M8：REGISTRY 是唯一来源 ──────────────────────────────────────────────────
_doctor_src = open(os.path.join(CODE_ROOT, "adapters", "doctor.py"), encoding="utf-8").read()
_installer_src = open(os.path.join(CODE_ROOT, "adapters", "installer.py"), encoding="utf-8").read()
_serve_src = open(os.path.join(CODE_ROOT, "serve.py"), encoding="utf-8").read()
check("M8a doctor 的名单来自 registry（不再自带一张硬编码宿主表）",
      "registry" in _doctor_src, "doctor 没引用 registry")
check("M8b installer 的名单来自 registry",
      "registry" in _installer_src, "installer 没引用 registry")
check("M8c 网页的 Agent 名单经 doctor/registry 而来（不自己写死宿主名）",
      "registry" in _serve_src or "_agents_payload" in _serve_src,
      "serve 里既没引用 registry 也没有 _agents_payload")

# ── M9：跨平台（不写死 Windows）──────────────────────────────────────────────
_win_tokens = ("C:\\", "AppData", "LOCALAPPDATA", "APPDATA", "winreg", "Program Files")
_hits = [t for t in _win_tokens if t in _reg_src]
check("M9 registry.py 不写死 Windows 专属路径/机制（跨平台）", not _hits, "命中=%r" % (_hits,))

# ── M10：现有两家宿主未改 ────────────────────────────────────────────────────
_UNCHANGED = ("adapters/codex/hook.py", "adapters/codex/adapter.py",
              "adapters/claude_code/hook.py", "adapters/claude_code/adapter.py")
_dirty = subprocess.run(["git", "-C", CODE_ROOT, "diff", "--name-only", "HEAD", "--"] + list(_UNCHANGED),
                        capture_output=True, text=True).stdout.strip()
check("M10 现有 Codex/Claude Code 适配器与入口逐字节未改（git 层面）",
      _dirty == "", "命中=%r" % (_dirty,))

# ── 护栏 ─────────────────────────────────────────────────────────────────────
print("\n" + "=" * 78)
print("护栏")
print("=" * 78)

_BASE_PY = os.path.join(CODE_ROOT, "adapters", "base.py")
_base_src = open(_BASE_PY, encoding="utf-8").read()
_base_tree = ast.parse(_base_src)


def _abstract_names(cls_node):
    """取一个类里带 ``@abc.abstractmethod`` 的方法名（装饰器允许 Attribute 形式）。"""
    out = []
    for b in cls_node.body:
        if not isinstance(b, ast.FunctionDef):
            continue
        for dec in b.decorator_list:
            # ``@abc.abstractmethod``（Attribute）或 ``@abstractmethod``（Name）
            name = dec.attr if isinstance(dec, ast.Attribute) else getattr(dec, "id", None)
            if name == "abstractmethod":
                out.append(b.name)
    return out


_abs = None
for _node in ast.walk(_base_tree):
    if isinstance(_node, ast.ClassDef) and _node.name == "AgentAdapter":
        _abs = tuple(sorted(_abstract_names(_node)))
check("H1a base.py 契约的抽象方法仍恰为 parse/normalize/wrap_injection（未被 M8 改动）",
      _abs == ("normalize", "parse", "wrap_injection"), "实得=%r" % (_abs,))
check("H1b base.py 源码未出现 registry 依赖（契约仍不认识注册层）",
      "registry" not in _base_src, "base.py 引用了 registry")

_core_touch = subprocess.run(
    ["git", "-C", CODE_ROOT, "diff", "--name-only", "HEAD", "--",
     "core/", "data/", "adapters/wiring.py"],
    capture_output=True, text=True).stdout.strip()
# M9 收尾：共享数据根 + Agent 标签需要 wiring.py 把 event.host 落到 events.context，
# 并在 core/store/repositories/events.py 增一个 agent 参数 —— 这两处是**允许的**（接线层 +
# 存储层）。判定层（pipeline/decision/trust/verifier/matcher/schema）与种子 data/ 仍须零改动。
_hit = [ln.strip() for ln in _core_touch.splitlines() if ln.strip()]
_FROZEN = ("core/pipeline.py", "core/decision.py", "core/trust.py", "core/verifier.py",
           "core/matcher.py", "core/store/schema.py")
_frozen_hit = [f for f in _FROZEN if f in _hit]
if any(l.startswith("data/") for l in _hit):
    _frozen_hit.append("data/")
_stray_core = [l for l in _hit if l.startswith("core/")
               and l != "core/store/repositories/events.py"]
check("H2 判定层与种子 data/ 未被触碰（git 层面；接线层/存储层是允许的例外）",
      not _frozen_hit and not _stray_core,
      "冻结命中=%r 其它core=%r" % (_frozen_hit, _stray_core))

_reg_imports = []
for _node in ast.walk(ast.parse(_reg_src)):
    if isinstance(_node, ast.Import):
        _reg_imports += [a.name.split(".")[0] for a in _node.names]
    elif isinstance(_node, ast.ImportFrom) and _node.module:
        _reg_imports.append(_node.module.split(".")[0])
check("H3 registry.py 不 import core（分层方向不可反转）",
      "core" not in _reg_imports, "命中=%r" % (_reg_imports,))

_CX = os.path.join(CODE_ROOT, "adapters", "codex", "adapter.py")
_CC = os.path.join(CODE_ROOT, "adapters", "claude_code", "adapter.py")


def _own_methods(path):
    out = []
    for _node in ast.parse(open(path, encoding="utf-8").read()).body:
        if isinstance(_node, ast.ClassDef):
            out += [b.name for b in _node.body if isinstance(b, ast.FunctionDef)]
    return set(out)


_cx_own = _own_methods(_CX)
_cc_own = _own_methods(_CC)
check("H4a Codex 适配器仍不实现 install/uninstall/verify（X2 的约束继续成立）",
      not ({"install", "uninstall", "verify"} & _cx_own), "实得=%r" % (sorted(_cx_own),))
check("H4b Claude 适配器仍不实现 install/uninstall/verify", not ({"install", "uninstall", "verify"} & _cc_own),
      "实得=%r" % (sorted(_cc_own),))

# ★ 注册层的"已知宿主名单"**本来就该**写在这里（那是"装了哪些宿主"的接线，
#   与 doctor.PROVIDERS 同一姿势）。所以只钉两件事：
#   a) 注册层**不得**出现任何宿主的**协议/字段/配置文件名**（那是适配器的知识）；
#   b) 注册层不得出现 Windows 专属机制（已由 M9 覆盖）。
_PROTO_TOKENS = ("hookSpecificOutput", "additionalContext", "PostToolUse", "PostToolUseFailure",
                 "hooks.json", "settings.json", "tool_response", "hook_event_name",
                 "isImage", "transcript_path")
_reg_hits = sorted({t for t in _PROTO_TOKENS if t.lower() in _reg_src.lower()})
check("H5 registry.py 不含任何宿主的协议名/字段名（宿主名可作接线，协议知识留给适配器）",
      not _reg_hits, "命中=%r" % (_reg_hits,))

_WB_ADAPTER = os.path.join(CODE_ROOT, "adapters", "workbuddy", "adapter.py")
if os.path.isfile(_WB_ADAPTER):
    _wb_own = _own_methods(_WB_ADAPTER)
    check("H6 WorkBuddy 适配器也不实现 install/uninstall/verify（与既有两家同姿态）",
          not ({"install", "uninstall", "verify"} & _wb_own), "实得=%r" % (sorted(_wb_own),))
else:
    check("H6 WorkBuddy 适配器也不实现 install/uninstall/verify（与既有两家同姿态）", False,
          "adapters/workbuddy/adapter.py 不存在")

# ═════════════════ 汇总 ═════════════════
n_pass = sum(1 for _, c_, _ in results if c_)
_contract = {"M1a", "M1b", "M2a", "M2b", "M3", "M4", "M5", "M6a", "M6b", "M7a", "M7b",
             "M8a", "M8b", "M8c", "M9", "M10"}
_guards = {"H1a", "H1b", "H2", "H3", "H4a", "H4b", "H5", "H6"}
_fc = [n for n, ok, _ in results if n.split()[0] in _contract and not ok]
_fh = [n for n, ok, _ in results if n.split()[0] in _guards and not ok]
print("\n契约未通过 %d 条：%s" % (len(_fc), _fc or "无"))
print("护栏被破坏：%s" % (_fh or "无"))
print(f"\n===== {n_pass}/{len(results)} PASS =====")
sys.exit(0 if n_pass == len(results) else 1)
