#!/usr/bin/env python3
"""V2.2 Doctor 测试：统一 Agent Doctor（**纯只读诊断**）。

Doctor 的存在意义
────────────────────────────────────────────────────────────────────────
"装好了吗 / 采集到底在不在工作" —— 这个问题今天只能靠人读 `status` 输出、或去翻
`~/.codex/hooks.json`。Doctor 把它变成**一条命令、一个人话结论**，而且**不碰任何东西**。

本文件的硬约束（比功能更重要）
────────────────────────────────────────────────────────────────────────
**只读**：不写 `hooks.json`、不写 `data/`、不产生 failure/event、不启动 Web、不起任何子进程。
一旦违反，下面 G1–G4 会直接把它挡住。

────────────────────────────────────────────────────────────────────────
契约（共 11 条）
────────────────────────────────────────────────────────────────────────
D1  每个 Agent 的结果**恰好**是约定的 13 个字段（不多不少、名字逐字一致）。
D2  `run_all()` 返回 `{"agents": {name: 结果…}, "summary": {…}}`；`check_agent(适配器)` 单查一个。
D3  第一阶段**只接 Codex**（`run_all()` 里恰好一个 agent，且 `agent_name == "codex"`）。
D4  Codex 九项检查都能给出结论：`config_path` / `hook_configured` / `script_path` /
     `script_exists` / `interpreter_exists` 都有明确取值，不允许恒为 None 蒙过去。
D5  `healthy` 是**布尔**，且 `reason` 是**人话**（非空、不是机器码、能指出下一步）。
D6  **hook.py 必须属于当前安装**：配置指向别处时 `healthy=False` 且 reason 说明。
D7  **配置指向正确版本**：`version` 给出本安装标识；指向别处时 reason 里能看出差异。
D8  **数据根可读** + **schema 正常** 会被检查；数据根不可读 / schema 异常 ⇒ `healthy=False` 且说明原因。
D9  **不依赖 Codex**：用一个**假适配器**（自己实现契约）跑 `check_agent`，照样拿到同样形状的结果
     —— 这是"以后加 Claude/Cursor 不用改 doctor"的证明。
D10 **只读可验证**：跑完 doctor，`~/.codex/hooks.json` 的 sha256 **逐字节不变**。
D11 doctor 遇到**读不到 / 解析失败**的宿主配置时**不抛异常**，如实报 `healthy=False`。

────────────────────────────────────────────────────────────────────────
架构护栏（共 5 条）
────────────────────────────────────────────────────────────────────────
G1 doctor **不 import core**（不依赖业务逻辑：指纹/判定/存储一律不碰）。
G2 doctor **不 import serve**（不牵进 Web，也不启动任何服务）。
G3 doctor **不起子进程、不写文件**：无 `subprocess`、无写模式 `open(`、无 `os.makedirs/remove`。
G4 doctor 里**不出现宿主专有协议**（`hooks.json` / `PostToolUse` / 注入字段名等）
   —— 那些知识属于**适配器**，不属于 doctor。
"""

import ast
import hashlib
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


def sha(path):
    if not os.path.isfile(path):
        return None
    d = hashlib.sha256()
    with open(path, "rb") as fh:
        for c in iter(lambda: fh.read(1 << 20), b""):
            d.update(c)
    return d.hexdigest()


HOOKS = os.path.join(os.path.expanduser("~"), ".codex", "hooks.json")
HOOKS_BEFORE = sha(HOOKS)

# ── 被测模块（先 import，红阶段会因为文件不存在而失败）──────────────────────
import adapters.doctor as doctor  # noqa: E402
from adapters import base  # noqa: E402

print("\n" + "=" * 78)
print("契约")
print("=" * 78)

# 每次检查都用**隔离数据根**，绝不碰真实数据根
TMP = tempfile.mkdtemp(prefix="rslv-doctor-")
os.makedirs(os.path.join(TMP, "data", "experiences"), exist_ok=True)
shutil.copy(os.path.join(CODE_ROOT, "data", "experiences", "builtin.jsonl"),
            os.path.join(TMP, "data", "experiences", "builtin.jsonl"))
open(os.path.join(TMP, "data", "experiences", "local.jsonl"), "w").close()
subprocess.run([sys.executable, os.path.join(CODE_ROOT, "cli.py"), "--root", TMP, "init"],
               capture_output=True, text=True, timeout=120)
DB = os.path.join(TMP, "resolution.db")
DB_BEFORE = (os.path.getsize(DB), int(os.path.getmtime(DB)), sha(DB))
os.environ["RESOLUTION_ROOT"] = TMP

ALL = doctor.run_all()
CODEX = ALL["agents"].get("codex") or {}

# ── D1：字段形状 ─────────────────────────────────────────────────────────────
WANT = ("agent_name", "display_name", "installed", "config_path", "hook_supported",
        "hook_configured", "script_path", "script_exists", "interpreter_exists",
        "version", "data_root", "state", "healthy", "reason")
check("D1 每个 Agent 的结果恰好是约定的 14 个字段（V2.4-B 起多了 state）",
      tuple(CODEX.keys()) == WANT,
      "实得=%r" % (tuple(CODEX.keys()),))

# ── D2/D3：统一入口 ──────────────────────────────────────────────────────────
check("D2 run_all 返回 agents + summary；check_agent 可单查",
      isinstance(ALL.get("agents"), dict) and isinstance(ALL.get("summary"), dict)
      and callable(doctor.check_agent),
      "keys=%r" % (sorted(ALL),))
check("D3 已接入的宿主名单固定（含 Codex / Claude Code / WorkBuddy / Antigravity）",
      list(ALL["agents"]) == ["codex", "claude_code", "workbuddy", "antigravity"]
      and CODEX.get("agent_name") == "codex"
      and ALL["agents"]["claude_code"].get("agent_name") == "claude_code"
      and ALL["agents"]["workbuddy"].get("agent_name") == "workbuddy"
      and ALL["agents"]["antigravity"].get("agent_name") == "antigravity",
      "实得=%r" % (list(ALL["agents"]),))

# ── D4：九项检查都给出结论 ───────────────────────────────────────────────────
_checkable = ("config_path", "hook_configured", "script_path", "script_exists",
              "interpreter_exists")
_none_all = [k for k in _checkable if CODEX.get(k) is None]
check("D4 Codex 各项检查都有明确取值（不恒为 None 蒙过去）", not _none_all,
      "恒 None=%r" % (_none_all,))
check("D4b config_path 指向宿主配置文件，script_path 指向 hook 脚本",
      isinstance(CODEX.get("config_path"), str) and CODEX["config_path"].endswith(".json")
      and isinstance(CODEX.get("script_path"), str) and CODEX["script_path"].endswith("hook.py"),
      "config=%r script=%r" % (CODEX.get("config_path"), CODEX.get("script_path")))

# ── D5：healthy + 人话 reason ────────────────────────────────────────────────
_reason = CODEX.get("reason") or ""
check("D5 healthy 是布尔，reason 是非空人话（含下一步）",
      isinstance(CODEX.get("healthy"), bool) and len(_reason) >= 8
      and "错误" not in _reason[:2] and not _reason.startswith("ERR_"),
      "healthy=%r reason=%r" % (CODEX.get("healthy"), _reason))
check("D5b 本机 Codex 配置正常时，doctor 应判 healthy=True",
      CODEX.get("healthy") is True and CODEX.get("installed") is True
      and CODEX.get("hook_supported") is True and CODEX.get("hook_configured") is True
      and CODEX.get("script_exists") is True and CODEX.get("interpreter_exists") is True,
      "结果=%r" % ({k: CODEX.get(k) for k in
                    ("installed", "hook_supported", "hook_configured",
                     "script_exists", "interpreter_exists", "healthy")},))

# ── D6/D7：归属与版本 ────────────────────────────────────────────────────────
_our_hook = os.path.join(CODE_ROOT, "adapters", "codex", "hook.py")
_same = CODEX.get("script_path") and os.path.realpath(CODEX["script_path"]) == os.path.realpath(_our_hook)
check("D6 配置指向的 hook.py 属于当前安装（否则 healthy 必须为 False）",
      (_same is True) or CODEX.get("healthy") is False,
      "script_path=%r ours=%r" % (CODEX.get("script_path"), _our_hook))
check("D7 version 给出本安装标识（可只读解析的 git HEAD 或脚本摘要）",
      isinstance(CODEX.get("version"), str) and len(CODEX["version"]) >= 7,
      "version=%r" % (CODEX.get("version"),))

# ── D8：数据根与 schema ──────────────────────────────────────────────────────
check("D8 数据根可读 + schema 正常会被检查（此处应判通过）",
      CODEX.get("data_root") and os.path.isdir(CODEX["data_root"])
      and "schema" in _reason.lower() or CODEX.get("healthy") is True,
      "data_root=%r reason=%r" % (CODEX.get("data_root"), _reason))

_bad = tempfile.mkdtemp(prefix="rslv-doctor-bad-")
os.makedirs(os.path.join(_bad, "data"), exist_ok=True)
open(os.path.join(_bad, "resolution.db"), "wb").write(b"not a sqlite file at all")
os.environ["RESOLUTION_ROOT"] = _bad
_bad_res = doctor.run_all()["agents"]["codex"]
os.environ["RESOLUTION_ROOT"] = TMP
_bad_reason = _bad_res.get("reason") or ""
check("D8b 数据库坏掉时 healthy=False 且 reason 点名 schema/数据根",
      _bad_res.get("healthy") is False and ("schema" in _bad_reason.lower()
                                             or "数据根" in _bad_reason or "数据库" in _bad_reason),
      "healthy=%r reason=%r" % (_bad_res.get("healthy"), _bad_reason))
check("D8b2 数据库坏掉时 state 归为「异常」（装了但用不了）",
      _bad_res.get("state") == doctor.STATE_BROKEN, "state=%r" % (_bad_res.get("state"),))

_miss = tempfile.mkdtemp(prefix="rslv-doctor-none-")
os.environ["RESOLUTION_ROOT"] = _miss
_miss_res = doctor.run_all()["agents"]["codex"]
os.environ["RESOLUTION_ROOT"] = TMP
check("D8c 数据根缺失时 healthy=False 且 reason 说明",
      _miss_res.get("healthy") is False and len(_miss_res.get("reason") or "") >= 8,
      "healthy=%r reason=%r" % (_miss_res.get("healthy"), _miss_res.get("reason")))

# ── D9：不依赖 Codex（统一接口的证明）────────────────────────────────────────
class _FakeAdapter(base.AgentAdapter):
    """假宿主：只实现契约，**不含任何 Codex 知识**。"""

    name = "fake-host"
    display_name = "假宿主"

    def describe(self):
        return {"host": self.name, "display_name": self.display_name,
                "config_path": "/nowhere/fake.json", "supported": True, "note": ""}

    def locate_hook(self):
        return {"config_path": "/nowhere/fake.json", "config_exists": False,
                "entry_found": False, "script_path": None, "interpreter": None}

    def parse(self, stdin_str, stdin_info=None):
        return {}

    def normalize(self, safe_obj):
        return base.AgentEvent(host=self.name)

    def wrap_injection(self, text):
        return None


try:
    _fake = doctor.check_agent(_FakeAdapter())
    _fake_ok = tuple(_fake.keys()) == WANT and _fake["agent_name"] == "fake-host"
except Exception as e:                                          # noqa: BLE001
    _fake_ok, _fake = False, "%s: %s" % (type(e).__name__, e)
check("D9 换一个只实现契约的假适配器，也能拿到同形状结果（doctor 不依赖 Codex）",
      _fake_ok, "实得=%r" % (_fake,))

# ── D12：四态归类（多 Agent Discovery 的核心）───────────────────────────────
_home2 = tempfile.mkdtemp(prefix="rslv-doctor-states-")


class _StateAdapter(base.AgentAdapter):
    """按构造参数扮演四种状态；配置路径都在临时 HOME 下。"""

    name = "state-probe"
    display_name = "状态探针"

    def __init__(self, cfg_rel, entry):
        self._cfg = os.path.join(_home2, cfg_rel)
        self._entry = entry
        self.d = os.path.dirname(self._cfg)
        if self.d and not os.path.isdir(self.d):
            os.makedirs(self.d, exist_ok=True)

    def describe(self):
        return {"host": self.name, "display_name": self.display_name,
                "config_path": self._cfg, "supported": True, "note": ""}

    def locate_hook(self):
        return {"config_path": self._cfg, "config_exists": os.path.isfile(self._cfg),
                "entry_found": self._entry, "script_path": None, "interpreter": None,
                "own_script": None, "reason": "" if self._entry else "没有 Resolution 的条目"}

    def parse(self, stdin_str, stdin_info=None):
        return {}

    def normalize(self, safe_obj):
        return base.AgentEvent(host=self.name)

    def wrap_injection(self, text):
        return None


_s_missing = doctor.check_agent(_StateAdapter("nope/hooks.json", False))
os.makedirs(os.path.join(_home2, "wired"), exist_ok=True)
with open(os.path.join(_home2, "wired", "hooks.json"), "w", encoding="utf-8") as _fh:
    json.dump({"hooks": {}}, _fh)
_s_unwired = doctor.check_agent(_StateAdapter("wired/hooks.json", False))
os.makedirs(os.path.join(_home2, "broken"), exist_ok=True)
with open(os.path.join(_home2, "broken", "hooks.json"), "w", encoding="utf-8") as _fh:
    json.dump({"hooks": {"PostToolUse": [{"hooks": [{"type": "command",
                                                     "command": "x /nope/hook.py inject"}]}]}}, _fh)
_s_broken = doctor.check_agent(_StateAdapter("broken/hooks.json", True))
_states = [_s_missing.get("state"), _s_unwired.get("state"), _s_broken.get("state")]
check("D12 四态归类正确：未安装 / 未配置 / 异常（各宿主同一套说法）",
      _states == [doctor.STATE_MISSING, doctor.STATE_UNWIRED, doctor.STATE_BROKEN],
      "实得=%r（期望 未安装/未配置/异常）" % (_states,))
check("D12b state 与 healthy 口径一致（四态里只有「已连接」才 healthy）",
      all((_s.get("healthy") is (st == doctor.STATE_READY))
          for _s, st in ((_s_missing, _s_missing.get("state")),
                         (_s_unwired, _s_unwired.get("state")),
                         (_s_broken, _s_broken.get("state")),
                         (CODEX, CODEX.get("state")))),
      "实得=%r" % ([(s.get("state"), s.get("healthy")) for s in
                    (_s_missing, _s_unwired, _s_broken, CODEX)],))
check("D12c 汇总里按状态分组，四种状态都有名",
      set(doctor.run_all()["summary"]["states"]) ==
      {doctor.STATE_READY, doctor.STATE_BROKEN, doctor.STATE_UNWIRED, doctor.STATE_MISSING}
      and "by_state" in doctor.run_all()["summary"],
      "实得=%r" % (doctor.run_all()["summary"].get("states"),))

# ── D10：只读可验证 ──────────────────────────────────────────────────────────
check("D10a doctor 跑完，~/.codex/hooks.json 逐字节不变",
      sha(HOOKS) == HOOKS_BEFORE,
      "before=%s after=%s" % (str(HOOKS_BEFORE)[:12], str(sha(HOOKS))[:12]))
_now = (os.path.getsize(DB), int(os.path.getmtime(DB)), sha(DB))
check("D10b doctor 跑完，数据根 DB 的大小/修改时间/内容都没变（不写 data/）",
      _now == DB_BEFORE, "before=%r after=%r" % (DB_BEFORE[:2], _now[:2]))
try:
    _c = sqlite3.connect("file:" + DB.replace("\\", "/") + "?mode=ro", uri=True)
    _ev_n = _c.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    _fl_n = _c.execute("SELECT COUNT(*) FROM failures").fetchone()[0]
    _c.close()
except Exception:                                             # noqa: BLE001
    _ev_n = _fl_n = -1
check("D10d events/failures 行数不变（0 条新记录）",
      _ev_n == 0 and _fl_n == 0, "events=%s failures=%s" % (_ev_n, _fl_n))

# ── D11：读不到配置时不抛 ────────────────────────────────────────────────────
_fake_hooks = tempfile.mkdtemp(prefix="rslv-doctor-hj-")
_badjson = os.path.join(_fake_hooks, "hooks.json")
open(_badjson, "w", encoding="utf-8").write("{ this is not json")
_raised = None
try:
    _r = doctor.check_agent(_adapter_with := type("A", (base.AgentAdapter,), {
        "name": "broken-host", "display_name": "坏配置宿主",
        "describe": lambda self: {"host": self.name, "display_name": self.display_name,
                                  "config_path": _badjson, "supported": True, "note": ""},
        "locate_hook": lambda self: {"config_path": _badjson, "config_exists": True,
                                     "entry_found": False, "script_path": None,
                                     "interpreter": None, "reason": "解析失败"},
        "parse": lambda self, s, i=None: {},
        "normalize": lambda self, o: base.AgentEvent(host=self.name),
        "wrap_injection": lambda self, t: None,
    })())
    _ok11 = isinstance(_r, dict) and _r.get("healthy") is False
except Exception as e:                                          # noqa: BLE001
    _ok11, _raised = False, "%s: %s" % (type(e).__name__, e)
check("D11 配置读不到/解析失败时 doctor 不抛异常，如实报不健康",
      _ok11, "异常=%r" % (_raised,))

# ── 架构护栏 ─────────────────────────────────────────────────────────────────
print("\n" + "=" * 78)
print("架构护栏")
print("=" * 78)

_src = open(os.path.join(CODE_ROOT, "adapters", "doctor.py"), encoding="utf-8").read()
_tree = ast.parse(_src)


def mods(tree):
    out = []
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            out += [a.name for a in n.names]
        elif isinstance(n, ast.ImportFrom) and n.module:
            out.append(n.module)
    return out


_m = mods(_tree)
check("G1 doctor 不 import core（不依赖业务逻辑）",
      not [x for x in _m if x.split(".")[0] == "core"], "命中=%r" % (_m,))
check("G2 doctor 不 import serve（不牵进 Web）",
      not [x for x in _m if x.split(".")[0] == "serve"], "命中=%r" % (_m,))
_WRITE_TOKENS = ("makedirs", "os.remove", "os.rename", "rmtree", "shutil",
                 "subprocess", "socket", "os.putenv", "setenv")
_write = [t for t in _WRITE_TOKENS if t in _src]
# 写模式的 open() 用 AST 精确判定（子串扫 `open(` 会把**只读**打开也误判）
for _n in ast.walk(_tree):
    if isinstance(_n, ast.Call) and isinstance(_n.func, ast.Name) and _n.func.id == "open":
        _mode = None
        if len(_n.args) >= 2 and isinstance(_n.args[1], ast.Constant):
            _mode = _n.args[1].value
        for _kw in _n.keywords:
            if _kw.arg == "mode" and isinstance(_kw.value, ast.Constant):
                _mode = _kw.value.value
        if isinstance(_mode, str) and set(_mode) & set("wax+"):
            _write.append("open(mode=%r) @line %d" % (_mode, _n.lineno))
# 唯一的 .write( 允许是 sys.stdout（CLI 要打印结论）；写到别处就是写文件
for _n in ast.walk(_tree):
    if isinstance(_n, ast.Call) and isinstance(_n.func, ast.Attribute) and _n.func.attr == "write":
        _recv = ast.unparse(_n.func.value)
        if _recv != "sys.stdout":
            _write.append(".write() 写到 %s @line %d" % (_recv, _n.lineno))
# 打开数据库必须是**只读**连接（mode=ro），否则"只读诊断"就是空话
_ro = ("mode=ro" in _src)
for _n in ast.walk(_tree):
    if isinstance(_n, ast.Call) and ast.unparse(_n.func) == "sqlite3.connect":
        _arg = ast.unparse(_n.args[0]) if _n.args else ""
        if "mode=ro" not in _arg:
            _write.append("sqlite3 非只读连接：%s" % _arg[:40])
check("G3 doctor 不起子进程、不写文件（无写模式 open / 无 subprocess / 数据库只读连 / 只往 stdout 打印）",
      not _write and _ro, "命中=%r 只读连接=%s" % (_write, _ro))

# provider 表**本来就要**写宿主模块（那是"装了哪些宿主"的接线），扫描时排除它；
# 表**之外**再出现宿主名，就说明宿主知识漏进了 doctor。
_prov_lines = set()
for _n in _tree.body:
    if isinstance(_n, ast.Assign) and any(
            isinstance(_t, ast.Name) and _t.id == "PROVIDERS" for _t in _n.targets):
        _end = max([(getattr(x, "end_lineno", 0) or 0) for x in ast.walk(_n)] or [0]) \
            or getattr(_n, "end_lineno", _n.lineno)
        _prov_lines = set(range(_n.lineno, _end + 1))
_lines = [ln for i, ln in enumerate(_src.splitlines(), 1) if i not in _prov_lines]
_src_outside = "\n".join(_lines)
_HOSTY = ("hooks.json", "PostToolUse", "hookSpecificOutput", "additionalContext",
          "tool_response", "settings.json", "claude", "cursor", "workbuddy", "codex")
_hits = sorted({t for t in _HOSTY if t.lower() in _src_outside.lower()})
check("G4 宿主专有知识只允许出现在 provider 表里（表之外 doctor 不认识任何宿主）",
      not _hits, "命中=%r" % (_hits,))

# ═════════════════ 汇总 ═════════════════
for _d in (TMP, _bad, _miss, _fake_hooks):
    shutil.rmtree(_d, ignore_errors=True)
os.environ.pop("RESOLUTION_ROOT", None)

n_pass = sum(1 for _, c_, _ in results if c_)
CONTRACT = {"D1", "D2", "D3", "D4", "D4b", "D5", "D5b", "D6", "D7", "D8", "D8b", "D8c",
            "D9", "D10a", "D10b", "D10c", "D10d", "D11"}
GUARDS = {"G1", "G2", "G3", "G4"}
_fc = [n for n, ok, _ in results if n.split()[0] in CONTRACT and not ok]
_fg = [n for n, ok, _ in results if n.split()[0] in GUARDS and not ok]
print("\n契约未通过 %d 条：%s" % (len(_fc), _fc or "无"))
print("架构护栏未通过：%s" % (_fg or "无"))
print(f"\n===== {n_pass}/{len(results)} PASS =====")
sys.exit(0 if n_pass == len(results) else 1)
