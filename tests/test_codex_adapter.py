#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""V2 C3 测试：Codex Adapter 已完整落在 C1 契约上 + 架构分层扫描。

范围（对应提交 `refactor: finalize codex adapter contract`）
────────────────────────────────────────────────────────────────────────
"以后新增 Agent 只需要实现自己的 Adapter" 这句话，只有当下面三件事同时成立才算数：
  ① Codex Adapter **完整实现**契约（必需方法 + 声明方法都在，且行为正确）；
  ② 接线层 `wiring` **不认识任何具体宿主**（换宿主时它一行都不动）；
  ③ `core` **不认识适配层**（分层方向不可反转）。

────────────────────────────────────────────────────────────────────────
契约（共 12 条）
────────────────────────────────────────────────────────────────────────
X1  必需方法齐备：`parse` / `normalize` / `wrap_injection` 都真的被 Codex 适配器实现了
    （不是继承来的空实现）。
X2  声明方法齐备：`event_map` / `describe` 被实现；`install`/`uninstall`/`verify`
    仍走契约默认（抛 `NotImplementedError` —— 本阶段不做安装器）。
X3  `parse` 输入解析：合法 JSON → 对象；空串 / 非法 JSON / `None` → `{}`（**不抛**）。
X4  `normalize` 映射 `tool_name` / `tool_input` / `tool_result_text`。
X5  `normalize` 映射身份与位置：`session_id` / `turn_id` / `tool_use_id` / `cwd` / `host`。
X6  `normalize` 对畸形输入 fail-open：`None` / 非 dict / 字段类型不对 → 不抛，且缺字段就是 `None`/`""`。
X7  `wrap_injection` 的**协议形状**：`hookSpecificOutput` → `hookEventName` + `additionalContext`，
    `hookEventName` 恒为 `PostToolUse`。
X8  `wrap_injection` 的**键序**逐字保持（`hookEventName` 在前）。
X9  `wrap_injection` 的 `ensure_ascii=False`：中文原样出现，**不**被转成 `\uXXXX`。
X10 `wrap_injection` 空文本 / `None` → 返回 `None`（本次不注入）。
X11 `event_map` 如实声明：Codex 有统一通道、**没有**独立失败事件。
X12 `describe` 如实声明宿主身份，且不谎报"已支持"。

────────────────────────────────────────────────────────────────────────
架构扫描（6 条护栏）
────────────────────────────────────────────────────────────────────────
H1 `core/` **不得** import `adapters.*`（分层方向不可反转）。
H2 `wiring` **不得** import 任何具体宿主适配器（换宿主时它必须一动不动）。
H3 `wiring` 里**不得**出现宿主专有协议/字段名（事件名、注入字段名、宿主字段名）。
H4 **非 Codex 的适配层文件**里不得硬编码 Codex 字段名（`tool_response` 等）。
H5 `hook.py` 保持**纯入口**：不得出现任何业务符号（指纹/注入/落库/脱敏/链路推进）。
H6 适配层只有三个 `.py` 层次（`base` / `wiring` / `<宿主>/`），没有第四个"业务层"混进来。
"""

import ast
import importlib
import importlib.util
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
CODE_ROOT = os.path.abspath(os.path.join(HERE, ".."))
ADAPTERS = os.path.join(CODE_ROOT, "adapters")
sys.path.insert(0, CODE_ROOT)

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f"  | {detail}" if detail and not ok else ""))


def src_of(*parts):
    with open(os.path.join(CODE_ROOT, *parts), encoding="utf-8") as fh:
        return fh.read()


def tree_of(*parts):
    return ast.parse(src_of(*parts))


def imported(tree):
    out = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            out += [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                out.append(node.module)
                out += ["%s.%s" % (node.module, a.name) for a in node.names]
    return out


base = importlib.import_module("adapters.base")
wiring = importlib.import_module("adapters.wiring")
codex = importlib.import_module("adapters.codex.adapter")
A = codex.ADAPTER
CLA = codex.CodexAdapter

print("\n" + "=" * 78)
print("契约")
print("=" * 78)

# ── X1/X2：方法面 ────────────────────────────────────────────────────────────
_own = {n for n in ("parse", "normalize", "wrap_injection", "event_map", "describe")
        if n in vars(CLA)}
check("X1 必需方法都被 Codex 适配器实现（不是继承的空实现）",
      _own >= {"parse", "normalize", "wrap_injection"}, "实得=%r" % (sorted(_own),))
_declared = {"event_map", "describe"} <= _own
_inherited = not ({"install", "uninstall", "verify"} & _own)
try:
    A.install()
    _stub_ok = False
except NotImplementedError:
    _stub_ok = True
check("X2 声明方法已实现，且 install/uninstall/verify 仍走契约默认（本阶段不做安装器）",
      _declared and _inherited and _stub_ok,
      "declared=%s inherited=%s stub=%s" % (_declared, _inherited, _stub_ok))

# ── X3：输入解析 ─────────────────────────────────────────────────────────────
_ok = A.parse('{"tool_name":"Bash"}')
check("X3a parse：合法 JSON → 对象", _ok == {"tool_name": "Bash"}, "实得=%r" % (_ok,))
_bad = [(A.parse(s), lbl) for s, lbl in (("", "空串"), ("{oops", "非法 JSON"),
                                        ("null", "JSON null"), (None, "None"))]
_bad = [(r, l) for r, l in _bad if r != {}]
check("X3b parse：空串/非法 JSON/null/None 一律 → {}，不抛异常", not _bad, "异常项=%r" % (_bad,))

# ── X4/X5：字段映射 ──────────────────────────────────────────────────────────
_payload = {"tool_name": "Bash",
            "tool_input": {"command": "python app.py", "timeout": 120},
            "tool_response": "ModuleNotFoundError: No module named 'requests'",
            "session_id": "s-1", "turn_id": "t-1", "tool_use_id": "u-1",
            "cwd": "C:/proj", "extra_key": "会被原样带进 raw"}
_ev = A.normalize(_payload)
check("X4 normalize 映射 tool_name / tool_input / tool_result_text",
      _ev.tool_name == "Bash" and _ev.tool_input == _payload["tool_input"]
      and _ev.tool_result_text == _payload["tool_response"],
      "实得=%r" % ((_ev.tool_name, _ev.tool_input, _ev.tool_result_text),))
check("X5 normalize 映射 session/turn/tool_use/cwd/host，且 raw 原样保留",
      (_ev.session_id, _ev.turn_id, _ev.tool_use_id, _ev.cwd, _ev.host)
      == ("s-1", "t-1", "u-1", "C:/proj", "codex")
      and _ev.raw == _payload,
      "实得=%r" % ((_ev.session_id, _ev.turn_id, _ev.tool_use_id, _ev.cwd, _ev.host),))

# ── X6：fail-open ────────────────────────────────────────────────────────────
_mal = []
for obj, lbl in ((None, "None"), ("not-a-dict", "字符串"), ({}, "空对象"),
                 ({"tool_input": "不是 dict"}, "tool_input 类型不对"),
                 ({"tool_response": None}, "tool_response 为 None")):
    try:
        e = A.normalize(obj)
        if not isinstance(e, base.AgentEvent):
            _mal.append((lbl, "返回类型 %r" % type(e).__name__))
    except Exception as ex:                                    # noqa: BLE001
        _mal.append((lbl, "%s: %s" % (type(ex).__name__, ex)))
_e_none = A.normalize(None)
check("X6 normalize 对畸形输入 fail-open（不抛、且返回 AgentEvent）", not _mal, "异常项=%r" % (_mal,))
check("X6b normalize 缺字段时是 None/空串，不猜不填",
      _e_none.tool_name is None and _e_none.tool_result_text == ""
      and _e_none.session_id is None,
      "实得=%r" % ((_e_none.tool_name, _e_none.tool_result_text, _e_none.session_id),))

# ── X7/X8/X9/X10：注入协议 ───────────────────────────────────────────────────
_w = A.wrap_injection("依赖缺失：包/模块在当前解释器或项目环境中不可用")
_obj = json.loads(_w)
_hooks = _obj["hookSpecificOutput"]
check("X7 wrap_injection 协议形状：hookSpecificOutput → hookEventName + additionalContext",
      set(_obj) == {"hookSpecificOutput"} and set(_hooks) == {"hookEventName", "additionalContext"}
      and _hooks["hookEventName"] == "PostToolUse",
      "实得=%r" % (_obj,))
check("X8 wrap_injection 键序逐字保持（hookEventName 在 additionalContext 之前）",
      list(_hooks) == ["hookEventName", "additionalContext"], "实得=%r" % (list(_hooks),))
check("X9 wrap_injection 使用 ensure_ascii=False（中文原样，不转 \\uXXXX）",
      "依赖缺失" in _w and "\\u" not in _w, "实得=%r" % (_w[:60],))
check("X10 wrap_injection 空文本/None → None（本次不注入）",
      A.wrap_injection("") is None and A.wrap_injection(None) is None,
      "实得=%r" % ((A.wrap_injection(""), A.wrap_injection(None)),))

# ── X11/X12：能力声明 ────────────────────────────────────────────────────────
_em = A.event_map()
check("X11 event_map 如实声明（有统一通道、无独立失败事件）",
      _em.get("on_tool_result") == "PostToolUse" and _em.get("on_tool_failure") is None,
      "实得=%r" % (_em,))
_de = A.describe()
# V2.2 起适配器**会**声明自己的配置路径并如实标 supported=True（它确实能定位 hook），
# 所以这里不再钉死 False，改钉"**不谎报**"：声称支持 ⇒ 必须给出配置路径。
_claim_ok = (not _de.get("supported")) or bool(_de.get("config_path"))
check("X12 describe 如实声明宿主身份，且不谎报（声称支持必给出 config_path）",
      _de.get("host") == "codex" and _de.get("display_name") == "Codex" and _claim_ok,
      "实得=%r" % (_de,))

# ── 架构扫描 ─────────────────────────────────────────────────────────────────
print("\n" + "=" * 78)
print("架构扫描")
print("=" * 78)

_core_dep = []
for _n in sorted(os.listdir(os.path.join(CODE_ROOT, "core"))):
    if not _n.endswith(".py"):
        continue
    for _m in imported(tree_of("core", _n)):
        if _m and _m.split(".")[0] == "adapters":
            _core_dep.append((_n, _m))
check("H1 core/ 不 import adapters（分层方向不可反转）", not _core_dep, "命中=%r" % (_core_dep,))

_w_mods = imported(tree_of("adapters", "wiring.py"))
_w_host = [m for m in _w_mods if m and m.split(".")[0] == "adapters" and "codex" in m]
check("H2 wiring 不 import 任何具体宿主适配器", not _w_host, "命中=%r" % (_w_host,))

_HOST_TOKENS = ("hookSpecificOutput", "additionalContext", "additional_context",
                "PostToolUse", "postToolUse", "tool_response", "hooks.json", "settings.json",
                "codex", "claude", "cursor", "workbuddy", "opencode", "gemini")
_w_src = src_of("adapters", "wiring.py")
_w_hits = sorted({t for t in _HOST_TOKENS if t.lower() in _w_src.lower()})
check("H3 wiring 里既不出现宿主专有协议/字段名，也不点名任何宿主（含注释与文档串）",
      not _w_hits, "命中=%r" % (_w_hits,))

# ★ V2.4 起有多个宿主：各宿主适配器读自己的字段名是对的；而**统一事件**的词汇
#   （tool_name / tool_input / tool_result_text / session_id …）是**中性契约名**，
#   共享层用它们完全正常。这条护栏钉的是：共享层不许出现**宿主原始事件**的字段名。
_shared = ("base.py", "wiring.py", "doctor.py", "installer.py")
_HOST_RAW = ("tool_response", "hook_event_name", "transcript_path", "permission_mode",
             "isImage", "PostToolUseFailure", "hookSpecificOutput", "additionalContext",
             "settings.json", "hooks.json")
_noncodex_hits = []
for _rel in _shared:
    _s = src_of("adapters", _rel)
    for _t in _HOST_RAW:
        if _t in _s:
            _noncodex_hits.append((_rel, _t))
check("H4 共享层（契约/接线/诊断/安装）不出现任何宿主的原始字段名/协议名", not _noncodex_hits,
      "命中=%r" % (_noncodex_hits,))

_h_src = src_of("adapters", "codex", "hook.py")
_biz = [t for t in ("build_injection", "ResolutionStore", "redact_event", "redact_value",
                    "analyze", "InjectionDedup", "matcher", "failures", "upsert",
                    "advance_from_hook", "clamp_event_fields")
        if t in _h_src]
check("H5 hook.py 是纯入口（不含任何业务符号）", not _biz, "命中=%r" % (_biz,))

_files = sorted(os.path.relpath(os.path.join(_dp, _f), ADAPTERS).replace("\\", "/")
                for _dp, _dn, _fn in os.walk(ADAPTERS) for _f in _fn if _f.endswith(".py"))
# 契约 + 注册层 + 接线层 + 诊断层 + 安装层 + 每个宿主目录（每个宿主只允许 __init__/adapter/hook 三类）
_want = sorted(["base.py", "registry.py", "wiring.py", "doctor.py", "installer.py",
                "codex/__init__.py", "codex/adapter.py", "codex/hook.py",
                "claude_code/__init__.py", "claude_code/adapter.py", "claude_code/hook.py",
                "workbuddy/__init__.py", "workbuddy/adapter.py", "workbuddy/hook.py"])
check("H6 适配层只有契约 + 注册 + 接线 + 诊断 + 安装 + 各宿主目录（没有第四个业务层混进来）",
      _files == _want, "实得=%r 期望=%r" % (_files, _want))

# ═════════════════ 汇总 ═════════════════
n_pass = sum(1 for _, c_, _ in results if c_)
CONTRACT = {"X1", "X2", "X3a", "X3b", "X4", "X5", "X6", "X6b", "X7", "X8", "X9",
            "X10", "X11", "X12"}
GUARDS = {"H1", "H2", "H3", "H4", "H5", "H6"}
_fc = [n for n, ok, _ in results if n.split()[0] in CONTRACT and not ok]
_fh = [n for n, ok, _ in results if n.split()[0] in GUARDS and not ok]
print("\n契约未通过 %d 条：%s" % (len(_fc), _fc or "无"))
print("架构扫描未通过：%s" % (_fh or "无"))
print(f"\n===== {n_pass}/{len(results)} PASS =====")
sys.exit(0 if n_pass == len(results) else 1)
