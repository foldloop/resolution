#!/usr/bin/env python3
"""V2.4-A 测试：Claude Code Adapter。

Claude 与已接入的那位宿主有**两处实质差异**，本文件全程围绕它们：
  ① **失败是独立事件**：`PostToolUseFailure`（工具失败时单独触发），而工具成功才走 `PostToolUse`
     —— 两条都必须进同一条统一链路，否则"失败"根本收不到。
  ② **工具结果是对象**：Bash 工具给的是 ``{stdout, stderr, interrupted, isImage}``，
     不是字符串 —— 必须归一成一段文本，否则指纹那一层拿不到错误文本、认不出失败。

架构隔离（本文件后半段的护栏）
────────────────────────────────────────────────────────────────────────
  · Claude 专属知识（配置在哪、条目长什么样、回注协议叫什么）**只能**出现在 Claude 适配器里；
  · `wiring` / `core` / `doctor` / `installer` 一律不得出现 Claude 专有字段、协议或路径；
  · 真实 `~/.claude/settings.json` 全程不被写（每个用例都在临时 HOME 下跑）。

────────────────────────────────────────────────────────────────────────
契约（共 15 条）
────────────────────────────────────────────────────────────────────────
L1  继承 `AgentAdapter`；三个必需方法都是**自己的实现**（不是继承的空壳）。
L2  `parse`：合法 JSON → 对象；空串 / 非法 JSON / `null` / `None` → `{}`（不抛）。
L3  `normalize`：`tool_response` 是**字符串**时逐字透传。
L4  `normalize`：`tool_response` 是**对象**（Bash 形状）⇒ 归一成含 stdout+stderr 的文本。
L5  `normalize`：身份字段缺失 ⇒ `None`（不猜、不编）。
L6  `wrap_injection`：按 Claude 的正式协议输出 `hookSpecificOutput.{hookEventName, additionalContext}`，
    且 **`hookEventName` 必须报本次真正触发的事件**（`PostToolUse` / `PostToolUseFailure`）。
L7  `wrap_injection`：键序保持、`ensure_ascii=False`（中文原样）；空文本 ⇒ `None`。
L8  `event_map`：两个通道都声明（result + failure）。
L9  **不自行判断 failure 的业务含义**：适配器不产出 is_failure / failure_type / fingerprint。
L10 永远 fail-open：`parse` / `normalize` / `wrap_injection` 遇畸形输入都不抛。
L11 `describe` / `locate_hook` / `build_entry` / `apply_config` 齐全，且 `apply_config`
    **只动属于我们自己的那一条**。
L12 **E2E·PostToolUse**：临时 HOME + 临时数据根，真实跑一次 hook ⇒ rc=0、注入送达、
    `failures`/`events` 入库、`hook.log` 有 `pipeline`+`first_seen` 且共用同一个 `match_id`。
L13 **E2E·PostToolUseFailure**：同样进链路（rc=0、注入送达、失败入库）。
L14 **注入去重**：同 session 再来一次 ⇒ 经验段不再重复注入（`experience_id=None`）。
L15 **用户已有其它 hooks 不被破坏**：装上我们之后，别人的条目逐字仍在。

────────────────────────────────────────────────────────────────────────
架构护栏（共 5 条）
────────────────────────────────────────────────────────────────────────
G1 `wiring.py` 里没有 Claude 专有字段 / 协议 / 路径。
G2 `core/` 不依赖 `adapters`（分层方向不可反转）。
G3 `doctor.py` / `installer.py` 里没有 Claude 专有配置结构（provider 接线除外）。
G4 真实 `~/.claude/settings.json` 全程未被写（不存在也必须仍然不存在）。
G5 Claude 适配器只依赖标准库 + `adapters.base`（不 import core / wiring / 其它适配器）。
"""

import ast
import json
import os
import shutil
import sqlite3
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

results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f"  | {detail}" if detail and not ok else ""))


def src_of(*p):
    with open(os.path.join(CODE_ROOT, *p), encoding="utf-8") as fh:
        return fh.read()


def imported(tree):
    out = []
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            out += [a.name for a in n.names]
        elif isinstance(n, ast.ImportFrom) and n.module:
            out.append(n.module)
            out += ["%s.%s" % (n.module, a.name) for a in n.names]
    return out


REAL_CLAUDE = os.path.join(os.path.expanduser("~"), ".claude", "settings.json")
_real_before = os.path.exists(REAL_CLAUDE)

from adapters import base  # noqa: E402
from adapters.claude_code.adapter import ClaudeAdapter  # noqa: E402
from adapters.claude_code import adapter as claude_mod  # noqa: E402

A = claude_mod.ADAPTER
ADAPTER_SRC = src_of("adapters", "claude_code", "adapter.py")
MNF = ("Traceback (most recent call last):\r\n  File \"app.py\", line 1, in <module>\r\n"
       "    import requests\r\nModuleNotFoundError: No module named 'requests'\r\n")

print("\n" + "=" * 78)
print("契约")
print("=" * 78)

# ── L1 ───────────────────────────────────────────────────────────────────────
check("L1 继承 AgentAdapter，三个必需方法都是自己的实现",
      issubclass(ClaudeAdapter, base.AgentAdapter)
      and all(m in vars(ClaudeAdapter)
              for m in ("parse", "normalize", "wrap_injection")),
      "抽象未实现=%r" % (sorted(base.AgentAdapter.__abstractmethods__
                                  - set(vars(ClaudeAdapter))),))

# ── L2 ───────────────────────────────────────────────────────────────────────
check("L2a parse：合法 JSON → 对象", A.parse('{"tool_name":"Bash"}') == {"tool_name": "Bash"})
_bad = [l for v, l in (("", "空串"), ("{oops", "非法"), ("null", "JSON null"), (None, "None"))
        if A.parse(v) != {}]
check("L2b parse：空串/非法/null/None 一律 → {}（不抛）", not _bad, "异常项=%r" % (_bad,))

# ── L3/L4：结果归一 ─────────────────────────────────────────────────────────
_s = A.normalize({"tool_name": "Bash", "tool_input": {"command": "python app.py"},
                  "tool_response": MNF, "session_id": "s1"})
check("L3 tool_response 是字符串 ⇒ 逐字透传", _s.tool_result_text == MNF,
      "实得=%r" % (_s.tool_result_text[:40],))
_obj = A.normalize({"tool_name": "Bash", "tool_input": {"command": "python app.py"},
                    "tool_response": {"stdout": "some out", "stderr": MNF,
                                      "interrupted": False, "isImage": False}})
check("L4 tool_response 是对象 ⇒ 归一成含 stdout+stderr 的文本（布尔字段不进文本）",
      "ModuleNotFoundError" in _obj.tool_result_text and "some out" in _obj.tool_result_text
      and "interrupted" not in _obj.tool_result_text and "False" not in _obj.tool_result_text,
      "实得=%r" % (_obj.tool_result_text[:80],))
_shape = A.normalize({"tool_response": {"nested": {"a": 1}}}).tool_result_text
check("L4b 其它形状也不丢内容（嵌套对象也归一成文本；None ⇒ 空串）",
      _shape != "" and A.normalize({"tool_response": None}).tool_result_text == "",
      "obj=%r" % (_shape,))
_raw_tr = A.normalize({"tool_response": {"stdout": "", "stderr": MNF}}).raw["tool_response"]
check("L4c raw 里的 tool_response 也已文本化（否则证据表那一列写不进去）",
      isinstance(_raw_tr, str) and "ModuleNotFoundError" in _raw_tr,
      "实得=%r" % (_raw_tr[:40],))

# ── L5：身份缺失 ─────────────────────────────────────────────────────────────
_ni = A.normalize({"tool_name": "Bash", "tool_response": "x"})
check("L5 身份字段缺失 ⇒ None（不猜不编）",
      _ni.session_id is None and _ni.turn_id is None and _ni.tool_use_id is None
      and _ni.cwd is None and _ni.host == "claude_code",
      "实得=%r" % ((_ni.session_id, _ni.turn_id, _ni.tool_use_id),))

# ── L6/L7：回注协议 ──────────────────────────────────────────────────────────
A.parse(json.dumps({"hook_event_name": "PostToolUse"}))
_w = A.wrap_injection("依赖缺失：包/模块在当前解释器或项目环境中不可用")
_o = json.loads(_w)
_h = _o["hookSpecificOutput"]
check("L6 wrap_injection 用 Claude 正式协议，hookEventName 报本次事件（PostToolUse）",
      set(_o) == {"hookSpecificOutput"} and set(_h) == {"hookEventName", "additionalContext"}
      and _h["hookEventName"] == "PostToolUse", "实得=%r" % (_o,))
A.parse(json.dumps({"hook_event_name": "PostToolUseFailure"}))
_h2 = json.loads(A.wrap_injection("文本"))["hookSpecificOutput"]
check("L6b hookEventName 随事件切换为 PostToolUseFailure（不串台）",
      _h2["hookEventName"] == "PostToolUseFailure", "实得=%r" % (_h2,))
check("L7 键序保持 + ensure_ascii=False（中文原样）",
      list(_h2) == ["hookEventName", "additionalContext"]
      and "依赖缺失" in _w and "\\u" not in _w and A.wrap_injection("") is None
      and A.wrap_injection(None) is None, "实得=%r" % (_w[:60],))

# ── L8 ───────────────────────────────────────────────────────────────────────
_em = A.event_map()
check("L8 event_map：成功与失败两个通道都声明",
      _em.get("on_tool_result") == "PostToolUse"
      and _em.get("on_tool_failure") == "PostToolUseFailure", "实得=%r" % (_em,))

# ── L9：不得自行判定 ─────────────────────────────────────────────────────────
_verdict = [t for t in ("is_failure", "failure_type", "fingerprint", "PYTHON_DEP",
                        "ModuleNotFound", "analyze(") if t in ADAPTER_SRC]
check("L9 适配器不自行判断 failure 的业务含义（无判定词/无指纹）", not _verdict,
      "命中=%r" % (_verdict,))
_ev_fields = {f.name for f in __import__("dataclasses").fields(base.AgentEvent)}
check("L9b 统一事件里没有「是否失败」这类结论字段（结论只由 core 给）",
      not ({"is_failure", "failure_type", "fingerprint"} & _ev_fields),
      "字段=%r" % (sorted(_ev_fields),))

# ── L10 ──────────────────────────────────────────────────────────────────────
_exc = []
for lbl, fn in (("parse", lambda: A.parse("\x00{}")),
                ("normalize", lambda: A.normalize("not-a-dict")),
                ("normalize(None)", lambda: A.normalize(None)),
                ("wrap", lambda: A.wrap_injection(12345))):
    try:
        fn()
    except Exception as e:                                     # noqa: BLE001
        _exc.append((lbl, "%s: %s" % (type(e).__name__, e)))
check("L10 parse/normalize/wrap 遇畸形输入都不抛（fail-open）", not _exc, "异常=%r" % (_exc,))

# ── L11 ──────────────────────────────────────────────────────────────────────
_de = A.describe()
check("L11a describe/locate_hook/build_entry/apply_config 齐全",
      _de.get("host") == "claude_code" and _de.get("supported") is True
      and callable(getattr(A, "locate_hook", None))
      and callable(getattr(A, "build_entry", None))
      and callable(getattr(A, "apply_config", None)),
      "实得=%r" % (_de,))
other = {"hooks": {"PostToolUse": [{"hooks": [
    {"type": "command", "command": "other-vendor --audit"}]}]}}
_new, _acts = A.apply_config(other, "install")
_cmds = [it["command"] for g in _new["hooks"]["PostToolUse"] for it in g["hooks"]]
check("L11b apply_config(install) 只加我们自己的（两个事件都装），别人的逐字保留",
      len(_cmds) == 2 and "other-vendor --audit" in _cmds
      and any("hook.py" in c for c in _cmds)
      and set(_new["hooks"]) == {"PostToolUse", "PostToolUseFailure"},
      "实得=%r" % (_new,))
_un, _ = A.apply_config(_new, "uninstall")
_left = [it["command"] for g in _un.get("hooks", {}).get("PostToolUse", []) for it in g["hooks"]]
check("L11c apply_config(uninstall) 两个事件里都移除我们那条，别人的仍在",
      _left == ["other-vendor --audit"], "实得=%r" % (_un,))
_idem, _ = A.apply_config(_new, "install")
check("L11d apply_config 幂等：已是目标状态时返回等值配置",
      _idem == _new, "实得=%r" % (_idem,))

# ── E2E（L12/L13/L14/L15）────────────────────────────────────────────────────
print("-" * 78)
print("E2E（临时 HOME + 临时数据根，真实跑 hook 进程）")
home = tempfile.mkdtemp(prefix="claude-e2e-")
data = tempfile.mkdtemp(prefix="claude-data-")
os.makedirs(os.path.join(home, ".claude"), exist_ok=True)
os.makedirs(os.path.join(data, "data", "experiences"), exist_ok=True)
shutil.copy(os.path.join(CODE_ROOT, "data", "experiences", "builtin.jsonl"),
            os.path.join(data, "data", "experiences", "builtin.jsonl"))
open(os.path.join(data, "data", "experiences", "local.jsonl"), "w").close()
cfgp = os.path.join(home, ".claude", "settings.json")
with open(cfgp, "w", encoding="utf-8") as fh:
    json.dump(other, fh, ensure_ascii=False, indent=2)
_hooked = subprocess.run([sys.executable, os.path.join(CODE_ROOT, "cli.py"), "--root", data, "init"],
                         capture_output=True, text=True, timeout=120)
DB = os.path.join(data, "resolution.db")
E2E_ENV = {**os.environ, "USERPROFILE": home, "HOMEDRIVE": "", "HOMEPATH": "",
           "RESOLUTION_ROOT": data, "PYTHONIOENCODING": "utf-8"}
E2E_ENV.pop("NODE_OPTIONS", None)
HOOK_PY = os.path.join(CODE_ROOT, "adapters", "claude_code", "hook.py")


def fire(event_name, sid, turn, uid, response, tool="Bash"):
    ev = {"session_id": sid, "turn_id": turn, "tool_use_id": uid, "hook_event_name": event_name,
          "cwd": CODE_ROOT, "tool_name": tool,
          "tool_input": {"command": "python app.py"}, "tool_response": response}
    p = subprocess.run([sys.executable, HOOK_PY, "inject"], input=json.dumps(ev).encode(),
                       capture_output=True, env=E2E_ENV, timeout=120)
    out = p.stdout.decode("utf-8", "replace")
    ctx = None
    if out.strip():
        try:
            ctx = json.loads(out)["hookSpecificOutput"]
        except Exception:                                      # noqa: BLE001
            ctx = None
    return p.returncode, ctx


rc1, c1 = fire("PostToolUse", "cs1", "t1", "u1", MNF)
check("L12 E2E·PostToolUse：rc=0、注入送达（hookEventName 正确）",
      rc1 == 0 and c1 and c1["hookEventName"] == "PostToolUse"
      and "依赖缺失" in c1["additionalContext"],
      "rc=%r ctx=%r" % (rc1, (c1 or {}).get("hookEventName")))
_c = sqlite3.connect("file:" + DB.replace("\\", "/") + "?mode=ro", uri=True)
_fl = _c.execute("SELECT COUNT(*) FROM failures").fetchone()[0]
_ev = _c.execute("SELECT COUNT(*) FROM events").fetchone()[0]
_c.close()
check("L12b E2E：failures/events 各入库 1 条", _fl == 1 and _ev == 1,
      "failures=%s events=%s" % (_fl, _ev))
_rows = [json.loads(x) for x in open(os.path.join(data, "runtime", "hook.log"), encoding="utf-8")
          if x.strip()]
_kinds = [r.get("kind") for r in _rows if r.get("kind")]
_ids = {r.get("match_id") for r in _rows if r.get("match_id")}
check("L12c E2E：hook.log 出 pipeline+first_seen 且共用同一个 match_id",
      _kinds == ["pipeline", "first_seen"] and len(_ids) == 1
      and all(r.get("injection_allowed") is True for r in _rows if "injection_allowed" in r),
      "实得=%r ids=%r" % (_kinds, _ids))

rc2, c2 = fire("PostToolUse", "cs1", "t2", "u2", MNF)
_r2 = [json.loads(x) for x in open(os.path.join(data, "runtime", "hook.log"), encoding="utf-8")
       if x.strip()]
_rh = [r for r in _r2 if r.get("kind") == "repeat_hit"]
_c = sqlite3.connect("file:" + DB.replace("\\", "/") + "?mode=ro", uri=True)
_count_before = _c.execute("SELECT count FROM failures WHERE fingerprint=?",
                           ("PYTHON_DEP|requests",)).fetchone()[0]
_ev_before = _c.execute("SELECT COUNT(*) FROM events").fetchone()[0]
_c.close()
check("L14 注入去重：同 session 第二次只带历史证据（experience_id=None）",
      rc2 == 0 and c2 and "历史证据" in c2["additionalContext"]
      and _rh and _rh[-1].get("experience_id") is None,
      "ctx=%r row=%r" % ((c2 or {}).get("additionalContext", "")[:20], _rh[-1] if _rh else None))

rc3, c3 = fire("PostToolUseFailure", "cs2", "t1", "u3",
               {"stdout": "", "stderr": MNF, "interrupted": False})
_c = sqlite3.connect("file:" + DB.replace("\\", "/") + "?mode=ro", uri=True)
_fl3 = _c.execute("SELECT count FROM failures WHERE fingerprint=?",
                  ("PYTHON_DEP|requests",)).fetchone()[0]
_fl3_all = _c.execute("SELECT COUNT(*) FROM failures").fetchone()[0]
_ev3 = _c.execute("SELECT COUNT(*) FROM events").fetchone()[0]
_c.close()
# ★ failures 是**按指纹聚合**的 ⇒ 同一指纹再来一次只加 count、不加行数；
#   所以这里比的是"该指纹的计数 +1"与"events 行数 +1"，不是"failures 行数 +1"。
check("L13 E2E·PostToolUseFailure：同样进链路（rc=0、注入送达、事件名正确、计数增加）",
      rc3 == 0 and c3 and c3["hookEventName"] == "PostToolUseFailure"
      and "依赖缺失" in c3["additionalContext"]
      and _fl3 == _count_before + 1 and _ev3 == _ev_before + 1,
      "rc=%r 该指纹计数=%r(前=%r) events=%r(前=%r) 行数=%r"
      % (rc3, _fl3, _count_before, _ev3, _ev_before, _fl3_all))

check("L15 临时 HOME 里用户已有其它 hooks 不被破坏（我们没改过那个文件）",
      json.load(open(cfgp, encoding="utf-8")) == other,
      "实得=%r" % (json.load(open(cfgp, encoding="utf-8")),))

shutil.rmtree(home, ignore_errors=True)
shutil.rmtree(data, ignore_errors=True)

# ── 架构护栏 ─────────────────────────────────────────────────────────────────
print("\n" + "=" * 78)
print("架构护栏")
print("=" * 78)

# ★ `tool_use_id` / `session_id` 是**统一事件**字段（另一位宿主也在用），**不算** Claude 专有。
_CLAUDE = ("claude", "Claude", "settings.json", "PostToolUseFailure", "hookSpecificOutput",
           "additionalContext", "transcript_path", "permission_mode", "scratchpad_dir",
           "prompt_id", "agent_type", "isImage")
_w = src_of("adapters", "wiring.py")
check("G1 wiring.py 里没有 Claude 专有字段/协议/路径",
      not [t for t in _CLAUDE if t in _w],
      "命中=%r" % ([t for t in _CLAUDE if t in _w],))
_core_dep = []
for n in sorted(os.listdir(os.path.join(CODE_ROOT, "core"))):
    if n.endswith(".py"):
        _core_dep += [("core/" + n, m) for m in imported(ast.parse(src_of("core", n)))
                      if m and m.split(".")[0] == "adapters"]
check("G2 core/ 不依赖 adapters", not _core_dep, "命中=%r" % (_core_dep,))
_g3 = []
for name in ("doctor.py", "installer.py"):
    s = src_of("adapters", name)
    prov = set()
    for n in ast.parse(s).body:
        if isinstance(n, ast.Assign) and any(getattr(x, "id", "") in ("PROVIDERS", "PROVIDER")
                                             for x in n.targets):
            prov = set(range(n.lineno,
                             max([(getattr(x, "end_lineno", 0) or 0) for x in ast.walk(n)] or [0]) + 1))
    outside = "\n".join(ln for i, ln in enumerate(s.splitlines(), 1) if i not in prov)
    _g3 += [(name, t) for t in (".claude", "settings.json", "PostToolUseFailure",
                                 "claude_code") if t in outside]
check("G3 doctor.py / installer.py 没有 Claude 专有配置结构（provider 接线除外）",
      not _g3, "命中=%r" % (_g3,))
check("G4 真实 ~/.claude/settings.json 全程未被写",
      os.path.exists(REAL_CLAUDE) == _real_before,
      "before=%s after=%s" % (_real_before, os.path.exists(REAL_CLAUDE)))
_mods = [m for m in imported(ast.parse(ADAPTER_SRC)) if m]
# `from adapters import base` 会同时产出 "adapters"（命名空间）与 "adapters.base" —— 两者都合法
_ALLOWED = {"json", "os", "sys", "adapters", "adapters.base"}
_ok_deps = [m for m in _mods if m not in _ALLOWED]
check("G5 Claude 适配器只依赖标准库 + adapters.base（不碰 core / wiring / 其它适配器）",
      not _ok_deps, "实得=%r" % (_mods,))

# ═════════════════ 汇总 ═════════════════
n_pass = sum(1 for _, c_, _ in results if c_)
_fc = [n for n, ok, _ in results if not ok and not n.startswith("G")]
_fg = [n for n, ok, _ in results if not ok and n.startswith("G")]
print("\n契约未通过：%s" % (_fc or "无"))
print("护栏未通过：%s" % (_fg or "无"))
print(f"\n===== {n_pass}/{len(results)} PASS =====")
sys.exit(0 if n_pass == len(results) else 1)
