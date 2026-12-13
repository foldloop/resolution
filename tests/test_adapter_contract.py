#!/usr/bin/env python3
"""V2 第一阶段 C1 测试：Agent Adapter 契约（`adapters/base.py`）。

范围（与提交 `feat: add agent adapter contract` 一一对应）
────────────────────────────────────────────────────────────────────────
本阶段**只建立契约**，不改变任何现有运行逻辑：
- `adapters/base.py` 只**定义**统一事件（`AgentEvent`）、适配器契约（`AgentAdapter`）
  与注册表的最小结构；
- **不做 I/O**、**不 import `core/`**、**不含任何具体宿主的字段名**；
- `adapters/codex/hook.py` 一行不动，`adapters/wiring.py` 不存在。

────────────────────────────────────────────────────────────────────────
契约（共 7 条）
────────────────────────────────────────────────────────────────────────
C1 `AgentEvent` 的字段名与**顺序**逐条钉死（宿主无关的统一事件是所有适配器的共同输入）。
C2 `AgentEvent` 是 **frozen** dataclass，且默认值钉死（缺字段就是 `None`/`""`/`0`/`False`，
   **不猜、不填占位语义**）。
C3 `AgentAdapter` 的**抽象方法恰为三个**：`parse` / `normalize` / `wrap_injection`
   （不多不少 —— 多了会逼着实现者做本阶段不该做的事，少了则契约不完整）。
C4 "安装器阶段"的方法**已声明但不抽象**：`install` / `uninstall` / `verify` 抛
   `NotImplementedError`，`event_map` / `describe` 有默认返回（本阶段不做实现器）。
C5 缺任一必需方法的子类**无法实例化**（抽象契约真的有效，不是文档约定）。
C6 三个方法都实现后**可实例化**，且能构造出一个 `AgentEvent`。
C7 注册表：初始为空、`register` + `get` 可用、**未知名字抛 `LookupError`**（不返回 None 让人漏判）、
   **重复注册被拒**（不覆盖已登记的适配器）。

────────────────────────────────────────────────────────────────────────
护栏（共 4 条）
────────────────────────────────────────────────────────────────────────
H1 `adapters/base.py` **不 import `core/`**（AST 层面，不靠子串）。
H2 `adapters/base.py` **不做任何 I/O**：不 import `os`/`io`/`socket`/`subprocess`/`urllib`/
   `pathlib`/`http`，源码里也不出现打开文件、建连接、起进程的调用。
H3 `adapters/base.py` **不含任何宿主专有标识**（钩子事件名、注入字段名、配置文件名、宿主名）
   —— 证明"契约是通用的，具体协议留给适配器"。
H4 **现有链路未接线**：`adapters/codex/hook.py` 与 `core/*.py` 都没有 import 新契约
   （本次是纯新增，不改变正在跑的链路）。
"""

import ast
import dataclasses
import importlib.util
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
CODE_ROOT = os.path.abspath(os.path.join(HERE, ".."))
BASE_PY = os.path.join(CODE_ROOT, "adapters", "base.py")

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f"  | {detail}" if detail and not ok else ""))


# ── 载入契约模块（adapters/ 不是包，按文件路径加载）──────────────────────────
_spec = importlib.util.spec_from_file_location("adapter_base_contract", BASE_PY)
if _spec is None or not os.path.isfile(BASE_PY):
    print("  [FAIL] C0 `adapters/base.py` 存在且可导入 | 文件不存在: %s" % BASE_PY)
    print("\n===== 0/1 PASS =====")
    sys.exit(1)
base = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(base)
_SRC = open(BASE_PY, encoding="utf-8").read()
_TREE = ast.parse(_SRC)


def imported_modules(tree):
    """收集 import 的模块名。

    `import a.b` → ``a.b``；``from a import b`` → **同时**记 ``a`` 与 ``a.b``
    （只记 ``a`` 会漏掉 `from adapters import base` 这种写法）。
    相对导入记成 ``None``。
    """
    out = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                out.append(a.name)
        elif isinstance(node, ast.ImportFrom):
            out.append(node.module)                     # 相对导入时为 None
            if node.module:
                for a in node.names:
                    out.append("%s.%s" % (node.module, a.name))
    return out


print("\n" + "=" * 78)
print("契约")
print("=" * 78)

# ── C1/C2：AgentEvent ───────────────────────────────────────────────────────
# 字段顺序按**语义分组**：原始证据 → 分析三要素 → 身份 → 宿主名 → 规模信息
WANT_FIELDS = ("raw", "tool_name", "tool_input", "tool_result_text",
               "session_id", "turn_id", "tool_use_id",
               "host", "cwd", "stdin_bytes", "truncated", "clamp_stats")
_got_fields = tuple(f.name for f in dataclasses.fields(base.AgentEvent))
check("C1 AgentEvent 字段名与顺序逐条钉死", _got_fields == WANT_FIELDS,
      "期望=%r 实得=%r" % (WANT_FIELDS, _got_fields))

check("C2 AgentEvent 是 frozen dataclass（适配层不能偷偷改事件）",
      dataclasses.is_dataclass(base.AgentEvent)
      and base.AgentEvent.__dataclass_params__.frozen is True,
      "is_dataclass=%s" % dataclasses.is_dataclass(base.AgentEvent))

_ev = base.AgentEvent()
_defaults = {"host": "", "raw": None, "tool_name": None, "tool_input": None,
             "tool_result_text": "", "session_id": None, "turn_id": None,
             "tool_use_id": None, "cwd": None, "stdin_bytes": 0,
             "truncated": False, "clamp_stats": None}
_bad_def = {k: v for k, v in _defaults.items() if getattr(_ev, k) != v}
check("C2b AgentEvent 默认值钉死（缺字段即 None/空，不猜）", not _bad_def,
      "不符=%r" % (_bad_def,))
try:
    _ev.host = "x"          # frozen 应当直接拒绝
    _frozen_ok = False
except Exception:
    _frozen_ok = True
check("C2c frozen 真的拦得住赋值", _frozen_ok, "普通赋值没有被拒绝")

# ── C3/C4：AgentAdapter 的方法面 ─────────────────────────────────────────────
_abs = tuple(sorted(base.AgentAdapter.__abstractmethods__))
check("C3 AgentAdapter 的抽象方法恰为 parse/normalize/wrap_injection",
      _abs == ("normalize", "parse", "wrap_injection"), "实得=%r" % (_abs,))

_declared = set()
for _n in dir(base.AgentAdapter):
    if not _n.startswith("_"):
        _declared.add(_n)
_need_declared = {"event_map", "describe", "locate_hook", "install", "uninstall", "verify"}
check("C4a 安装器阶段的方法已声明（event_map/describe/locate_hook/install/uninstall/verify）",
      _need_declared <= _declared, "缺=%r" % (sorted(_need_declared - _declared),))

try:
    base.AgentAdapter()
    _abstract_ok = False
except TypeError:
    _abstract_ok = True
check("C4b 抽象类本身不可实例化", _abstract_ok, "居然能实例化")

class _Concrete(base.AgentAdapter):
    """最小可用子类：只实现三个必需方法，其余全部继承默认实现。"""

    name = "concrete-probe"
    display_name = "最小探针"

    def parse(self, stdin_str, stdin_info=None):
        return {"ok": True}

    def normalize(self, safe_obj):
        return base.AgentEvent(host=self.name, tool_name="T",
                               tool_result_text=str(safe_obj or ""))

    def wrap_injection(self, text):
        return text


# 抽象类不能用 __new__ 绕过（C3 的抽象方法会拦住），所以用具体子类探默认实现
_probe = _Concrete()
_raises = {}
for _m in ("install", "uninstall", "verify"):
    try:
        getattr(_probe, _m)()
        _raises[_m] = "没有抛"
    except NotImplementedError:
        _raises[_m] = None
    except Exception as e:                                   # noqa: BLE001
        _raises[_m] = "%s: %s" % (type(e).__name__, e)
check("C4c install/uninstall/verify 本阶段只声明、未实现（抛 NotImplementedError）",
      all(v is None for v in _raises.values()), "异常=%r" % (_raises,))
_em = getattr(_probe, "event_map", None)
_de = getattr(_probe, "describe", None)
check("C4d event_map / describe 有可用默认返回（本阶段不实现也能被探测）",
      isinstance(_em(), dict) and isinstance(_de(), dict),
      "event_map=%r describe=%r" % (_em() if _em else None, _de() if _de else None))

# ── C5/C6：契约有效性 ─────────────────────────────────────────────────────────
class _Partial(base.AgentAdapter):
    """故意只实现一个必需方法 —— 契约应当拦住它。"""

    name = "partial-probe"

    def parse(self, stdin_str, stdin_info=None):
        return {}


try:
    _Partial()
    _partial_ok = False
except TypeError:
    _partial_ok = True
check("C5 缺方法的子类无法实例化（抽象契约真的有效）", _partial_ok, "居然能实例化")

try:
    _built = _probe.normalize({"x": 1})
    _full_ok = (isinstance(_probe, base.AgentAdapter)
                and isinstance(_built, base.AgentEvent)
                and _built.host == "concrete-probe"
                and _built.tool_result_text == "{'x': 1}")
except Exception as e:                                       # noqa: BLE001
    _full_ok = False
    _built = "%s: %s" % (type(e).__name__, e)
check("C6 实现三个方法后可实例化，且能构造 AgentEvent", _full_ok, "实得=%r" % (_built,))

# ── C7：注册表 ───────────────────────────────────────────────────────────────
try:
    _empty = list(base.known()) == []
except Exception as e:                                       # noqa: BLE001
    _empty = False
check("C7a 注册表初始为空（本阶段不登记任何具体宿主）", _empty,
      "known()=%r" % (list(base.known()),))
try:
    base.register(_probe)
    base.register(_probe)          # 第二次应被拒
    _dup_ok = False
except Exception:                                              # noqa: BLE001
    _dup_ok = True
check("C7b 重复注册被拒（不覆盖已登记的适配器）", _dup_ok, "重复注册没有被拒绝")
try:
    _got = base.get("concrete-probe")
    _get_ok = _got.name == "concrete-probe"
except Exception as e:                                       # noqa: BLE001
    _get_ok = False
    _got = e
check("C7c get(name) 能取回刚登记的适配器", _get_ok, "实得=%r" % (_got,))
try:
    base.get("no-such-agent")
    _miss_ok = False
except LookupError:
    _miss_ok = True
except Exception as e:                                       # noqa: BLE001
    _miss_ok = False
    print("     （未知名字抛的是 %s，不是 LookupError）" % type(e).__name__)
check("C7d 未知名字抛 LookupError（不返回 None 让人漏判）", _miss_ok, "没有抛 LookupError")

# ── 护栏 ─────────────────────────────────────────────────────────────────────
print("\n" + "=" * 78)
print("护栏")
print("=" * 78)

_mods = imported_modules(_TREE)
_core_imports = [m for m in _mods if m and (m == "core" or m.startswith("core."))]
check("H1 base.py 不 import core/", not _core_imports, "命中=%r" % (_core_imports,))

_IO_MODULES = ("os", "io", "socket", "subprocess", "urllib", "pathlib", "http", "shutil", "tempfile")
_io_hits = [m for m in _mods if m and m.split(".")[0] in _IO_MODULES]
check("H2a base.py 不 import 任何 I/O 相关模块", not _io_hits, "命中=%r" % (_io_hits,))

_IO_CALLS = ("open(", "socket.socket", "subprocess.", "urllib.request", "os.environ",
             "os.path", "Path(", "requests.", "http.client")
_io_calls = [c for c in _IO_CALLS if c in _SRC]
check("H2b base.py 源码里不出现文件/网络/进程 I/O 调用", not _io_calls, "命中=%r" % (_io_calls,))

_HOST_TOKENS = ("hookSpecificOutput", "additionalContext", "additional_context",
                "tool_response", "tool_output", "PostToolUse", "postToolUse",
                "hooks.json", "settings.json", "codex", "claude", "cursor",
                "workbuddy", "opencode", "gemini")
_low = _SRC.lower()
_host_hits = sorted({t for t in _HOST_TOKENS if t.lower() in _low})
check("H3 base.py 不含任何宿主专有标识（事件名/注入字段/配置文件名/宿主名）",
      not _host_hits, "命中=%r" % (_host_hits,))

# H4（V2-C2 起改为**分层方向**断言）：C2 之后 hook.py **应当** import 契约与接线层，
# 原"未接线"断言已被本次改动推翻。现在钉的是不能被破坏的两条方向：
#   ① `core/` **不得**依赖 `adapters.*`（core 永远不认识宿主，也不认识适配层）；
#   ② 适配层**必须**按契约接线（base 不依赖 core；接线层与宿主入口都依赖 base）。
_core_dep = []
for _n in sorted(os.listdir(os.path.join(CODE_ROOT, "core"))):
    if not _n.endswith(".py"):
        continue
    _f = os.path.join(CODE_ROOT, "core", _n)
    try:
        _t = ast.parse(open(_f, encoding="utf-8").read())
    except Exception:                                         # noqa: BLE001
        continue
    for _m in imported_modules(_t):
        if _m and _m.split(".")[0] == "adapters":
            _core_dep.append((_n, _m))
check("H4a core/ 不依赖 adapters（分层方向不可反转）", not _core_dep, "命中=%r" % (_core_dep,))

# ★ V2-C3 修正：H4b 原来断言"宿主入口**文本上** import 契约"。C3 把入口里那个**没用到的**
#   `from adapters import base` 清掉（它只是为了"看起来接上了"），断言就翻脸了 ——
#   说明断言抓错了东西。真实要求是**结构式**的：适配器类必须是契约的子类、接线层必须引用契约。
#   入口本身**不需要**直接 import 契约（它只用 ADAPTER 实例与 wiring）。
_wiring_uses = any((_m or "").endswith("base") for _m in
                   imported_modules(ast.parse(open(os.path.join(CODE_ROOT, "adapters", "wiring.py"),
                                                 encoding="utf-8").read())))
check("H4b 接线层引用契约（adapters/wiring.py 用了 AgentEvent/base）",
      _wiring_uses, "wiring 没有引用契约")

_sub = []
for _rel in ("adapters/codex/adapter.py",):
    _f = os.path.join(CODE_ROOT, _rel.replace("/", os.sep))
    if not os.path.isfile(_f):
        _sub.append((_rel, "文件不存在"))
        continue
    for _n in [x for x in ast.parse(open(_f, encoding="utf-8").read()).body
               if isinstance(x, ast.ClassDef)]:
        _bases = [ast.unparse(b) for b in _n.bases]
        if not any(b.split(".")[-1] == "AgentAdapter" for b in _bases):
            _sub.append((_rel, "%s 的基类=%r" % (_n.name, _bases)))
check("H4c 宿主适配器类继承自契约（结构式，不靠入口的 import 充数）", not _sub, "异常=%r" % (_sub,))

# ═════════════════ 汇总 ═════════════════
n_pass = sum(1 for _, c_, _ in results if c_)
CONTRACT = {"C1", "C2", "C2b", "C2c", "C3", "C4a", "C4b", "C4c", "C4d", "C5", "C6",
            "C7a", "C7b", "C7c", "C7d"}
GUARDS = {"H1", "H2a", "H2b", "H3", "H4a", "H4b", "H4c"}
_failed_c = [n for n, ok, _ in results if n.split()[0] in CONTRACT and not ok]
_failed_h = [n for n, ok, _ in results if n.split()[0] in GUARDS and not ok]
print("\n契约未通过 %d 条：%s" % (len(_failed_c), _failed_c or "无"))
print("护栏被破坏：%s" % (_failed_h or "无"))
print(f"\n===== {n_pass}/{len(results)} PASS =====")
sys.exit(0 if n_pass == len(results) else 1)
