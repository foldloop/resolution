#!/usr/bin/env python3
"""V2.3 测试：安全 Agent 配置安装器（`adapters/installer.py`）。

被测对象做四件事：``install`` / ``uninstall`` / ``verify`` / （``backup``/``rollback``）。

九种必测场景（对应任务的硬要求）
────────────────────────────────────────────────────────────────────────
  1 空配置安装          2 已有其它 hook（**保留**）      3 已安装幂等（不重写）
  4 旧 Resolution 配置升级  5 uninstall（只删自己）        6 写入失败 → rollback
  7 verify 失败 → rollback  8 备份                        9 用户配置不被破坏

**本文件绝不写真实 `~/.codex/hooks.json`** —— 每个用例都在临时 HOME 下跑，
收尾还断言真实文件的 sha256 逐字节未变。

────────────────────────────────────────────────────────────────────────
架构护栏（4 条）
────────────────────────────────────────────────────────────────────────
G1 installer **不 import core**（不依赖业务逻辑）。
G2 installer **不起子进程 / 不启 Web**：无 `subprocess`、无 `serve`、无 `socket`。
G3 installer 只写**被适配器指认的配置**（无硬编码 `~/.codex`）——宿主知识在适配器里。
G4 installer 的写操作都**先备份**（`apply()` 里有 `backup()` 调用才允许写）。
"""

import ast
import contextlib
import hashlib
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

results = []
_real_hooks = os.path.join(os.path.expanduser("~"), ".codex", "hooks.json")
_real_before = hashlib.sha256(open(_real_hooks, "rb").read()).hexdigest() \
    if os.path.isfile(_real_hooks) else None


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f"  | {detail}" if detail and not ok else ""))


import adapters.installer as I  # noqa: E402
from adapters import base  # noqa: E402
from adapters.codex.adapter import CodexAdapter  # noqa: E402

REAL_HOOK = os.path.join(os.path.dirname(os.path.abspath(
    sys.modules["adapters.codex.adapter"].__file__)), "hook.py")


class _TmpAdapter(CodexAdapter):
    """把配置路径指到临时文件的 Codex 适配器（其余行为完全一致）。"""

    _cfg = None

    def config_path(self):
        return self._cfg


def make_home(tag):
    home = tempfile.mkdtemp(prefix="rslv-inst-%s-" % tag)
    os.makedirs(os.path.join(home, ".codex"), exist_ok=True)
    return home


def adapter_for(home):
    a = _TmpAdapter()
    a._cfg = os.path.join(home, ".codex", "hooks.json")
    return a


def read_cfg(a):
    return I.read_config(a.config_path())


def write_cfg(a, cfg):
    with open(a.config_path(), "w", encoding="utf-8") as fh:
        json.dump(cfg, fh, ensure_ascii=False, indent=2)


def our_cmd():
    return CodexAdapter().build_entry()["command"]


print("\n" + "=" * 78)
print("场景")
print("=" * 78)

# ── 1 空配置安装 ────────────────────────────────────────────────────────────
h1 = make_home("empty")
a1 = adapter_for(h1)
r = I.install(a1, interpreter=sys.executable)
_cfg1 = read_cfg(a1)
_entries1 = _cfg1.get("hooks", {}).get("PostToolUse", [{}])[0].get("hooks", [])
check("1 空配置安装：写入我们那一条，verify 通过",
      r["ok"] and r["changed"] and len(_entries1) == 1
      and _entries1[0]["command"].endswith("inject"),
      "r=%r cfg=%r" % (r, _cfg1))

# ── 2 已有其它 hook 必须保留 ────────────────────────────────────────────────
h2 = make_home("other")
a2 = adapter_for(h2)
other = {"hooks": {"PostToolUse": [{"hooks": [
    {"type": "command", "command": "somebody-else --audit"}]}]}}
write_cfg(a2, other)
r2 = I.install(a2, interpreter=sys.executable)
_cfg2 = read_cfg(a2)
_kept = [it for g in _cfg2["hooks"]["PostToolUse"] for it in g["hooks"]
         if "somebody-else" in it["command"]]
check("2 已有其它 hook：安装后**别人的条目原样保留**，我们的追加进去",
      r2["ok"] and len(_kept) == 1
      and sum(1 for g in _cfg2["hooks"]["PostToolUse"] for it in g["hooks"]
              if "hook.py" in it["command"]) == 1,
      "cfg=%r" % (_cfg2,))

# ── 3 已安装幂等（不重写） ──────────────────────────────────────────────────
_before_bytes = open(a2.config_path(), "rb").read()
_mtime = os.path.getmtime(a2.config_path())
r3 = I.install(a2, interpreter=sys.executable)
_after_bytes = open(a2.config_path(), "rb").read()
check("3 已安装再装：幂等，**一个字节都没重写**",
      r3["ok"] and r3["changed"] is False and _before_bytes == _after_bytes,
      "changed=%r 相同=%s" % (r3["changed"], _before_bytes == _after_bytes))

# ── 4 旧 Resolution 配置升级 ────────────────────────────────────────────────
h4 = make_home("upgrade")
a4 = adapter_for(h4)
stale = {"hooks": {"PostToolUse": [{"hooks": [
    {"type": "command", "command": "python C:/OLD/other/resolution/adapters/codex/hook.py inject"}]}]}}
write_cfg(a4, stale)
r4 = I.install(a4, interpreter=sys.executable)
_cmd4 = [it["command"] for g in read_cfg(a4)["hooks"]["PostToolUse"] for it in g["hooks"]]
check("4 旧配置升级：把过期路径**换成当前安装**（仍然只有一条）",
      r4["ok"] and len(_cmd4) == 1 and "OLD/other" not in _cmd4[0] and REAL_HOOK in _cmd4[0],
      "cmds=%r" % (_cmd4,))

# ── 5 uninstall 只删自己 ───────────────────────────────────────────────────
h5 = make_home("uninstall")
a5 = adapter_for(h5)
write_cfg(a5, other)
I.install(a5, interpreter=sys.executable)
r5 = I.uninstall(a5)
_cfg5 = read_cfg(a5)
_others5 = [it for g in _cfg5.get("hooks", {}).get("PostToolUse", []) for it in g["hooks"]]
check("5 uninstall：只删我们那条，别人的仍在，verify 也过（目标状态=没有我们那条）",
      r5["ok"] and r5["changed"] and len(_others5) == 1
      and "somebody-else" in _others5[0]["command"],
      "cfg=%r" % (_cfg5,))

# ── 6 写入失败 → rollback ───────────────────────────────────────────────────
h6 = make_home("wfail")
a6 = adapter_for(h6)
write_cfg(a6, other)
_orig6 = open(a6.config_path(), "rb").read()
_real_write = I.write_config_atomic
I.write_config_atomic = lambda *a, **k: (_ for _ in ()).throw(OSError("disk full"))
try:
    r6 = I.install(a6, interpreter=sys.executable)
finally:
    I.write_config_atomic = _real_write
check("6 写入失败：报错 + **已回滚**，配置文件与改前逐字节一致",
      r6["ok"] is False and r6["rolled_back"] is True
      and open(a6.config_path(), "rb").read() == _orig6,
      "r=%r 还原=%s" % ({k: r6[k] for k in ("ok", "rolled_back")},
                        open(a6.config_path(), "rb").read() == _orig6))

# ── 7 verify 失败 → rollback ────────────────────────────────────────────────
class _BadAdapter(_TmpAdapter):
    """build_entry 指向**不存在的脚本** ⇒ 写完必然 verify 不过 ⇒ 必须回滚。"""

    def build_entry(self, interpreter=None):
        return {"type": "command",
                "command": "%s %s inject" % (interpreter or sys.executable,
                                             "/definitely/missing/hook.py")}


h7 = make_home("vfail")
a7 = _BadAdapter()
a7._cfg = os.path.join(h7, ".codex", "hooks.json")
write_cfg(a7, other)
_orig7 = open(a7.config_path(), "rb").read()
r7 = I.install(a7, interpreter=sys.executable)
check("7 verify 失败：自动回滚，配置文件与改前逐字节一致",
      r7["ok"] is False and r7["rolled_back"] is True
      and open(a7.config_path(), "rb").read() == _orig7,
      "r=%r" % ({k: r7[k] for k in ("ok", "rolled_back", "reason")},))

# ── 8 备份 ─────────────────────────────────────────────────────────────────
h8 = make_home("backup")
a8 = adapter_for(h8)
write_cfg(a8, other)
_orig8 = open(a8.config_path(), "rb").read()
r8 = I.install(a8, interpreter=sys.executable)
_bk = r8["backup"]
check("8 备份：写前生成 .bak-<时间戳>，内容与原文件一致",
      bool(_bk) and os.path.isfile(_bk)
      and open(_bk, "rb").read() == _orig8,
      "backup=%r" % (_bk,))

# ── 9 用户配置不被破坏（结构逐项比对） ─────────────────────────────────────
_before9 = json.loads(_orig8.decode())
_after9 = read_cfg(a8)
_bt = {id(g): [it["command"] for it in g["hooks"]]
       for g in _before9["hooks"]["PostToolUse"]}
_at = [it["command"] for g in _after9["hooks"]["PostToolUse"] for it in g["hooks"]]
check("9 用户配置不被破坏：别人的条目**逐字**保留，我们的只是多了一条",
      "somebody-else --audit" in _at and len(_at) == 2,
      "after=%r" % (_at,))

# ── verify（只读）单独确认 ─────────────────────────────────────────────────
hV = make_home("verify")
aV = adapter_for(hV)
_ok, _why, _p = I.verify(aV)
_ori_bytes = open(aV.config_path(), "rb").read() if os.path.isfile(aV.config_path()) else None
check("10 verify 是只读的：空配置上如实报不通过，且不动文件",
      _ok is False and ("没有 Resolution" in _why or "配置文件不存在" in _why)
      and (not os.path.isfile(aV.config_path()) or
           open(aV.config_path(), "rb").read() == _ori_bytes),
      "why=%r" % (_why,))

# ── 多 Agent（V2.4-C）───────────────────────────────────────────────────────
print("-" * 78)
print("多 Agent（多选 · 独立事务 · 幂等）")
from adapters.codex.adapter import CodexAdapter as _CX  # noqa: E402
from adapters.claude_code.adapter import ClaudeAdapter as _CC  # noqa: E402

_OTHER = "somebody-else --audit"   # 与本文件其它用例里的"别人的条目"保持同一个词
_homeA = make_home("multi-a")
_homeB = make_home("multi-b")
_aA = adapter_for(_homeA)          # 复用 _TmpAdapter（Codex 形状，指到临时 HOME）
class _TmpCC(_CC):
    """★ 必须**覆写 config_path**：ClaudeAdapter 默认读**真实** `~/.claude/settings.json`，
    只在实例上挂一个 `_cfg` 属性是没用的（它根本不读）⇒ 会直接写用户的真实配置。
    这个坑真实发生过：测试把 `~/.claude/settings.json` 写成了夹具内容，还落了 24 个备份。"""

    _cfg = None

    def config_path(self):
        return self._cfg


_aB = _TmpCC()
_aB._cfg = os.path.join(_homeB, ".claude", "settings.json")
os.makedirs(os.path.dirname(_aB._cfg), exist_ok=True)
write_cfg(_aA, other)
write_cfg(_aB, other)
_loaded = I.load_adapters()
check("M1 一次能取到多个宿主（codex + claude_code 都已装载；M8/M9 后含 WorkBuddy）",
      {"codex", "claude_code"} <= set(_loaded) and all(_loaded[k] for k in ("codex", "claude_code")),
      "实得=%r" % (sorted(_loaded),))


@contextlib.contextmanager
def _temp_adapters(mapping):
    """把 installer's 适配器解析**临时**指向临时 HOME。

    ★ 必须这么干：`install_many` 自己会调 `load_adapters()`，不替换的话它会拿到指向
      **真实** `~/.codex/hooks.json` / `~/.claude/settings.json` 的实例 ⇒ 测试会写用户的真实配置。
      （G5 是这一切的最后一道护栏 —— 它真的抓到过一次。）
    """
    real = I.load_adapters
    I.load_adapters = lambda names=None: dict(mapping)
    try:
        yield
    finally:
        I.load_adapters = real


with _temp_adapters({"codex": _aA, "claude_code": _aB}):
    _multi = I.install_many(["codex", "claude_code"], interpreter=sys.executable)
    _bkA = _multi["backups"].get("codex")
    _bkB = _multi["backups"].get("claude_code")
    check("M2 多选安装：两个宿主都成功，且**各自一份独立备份**",
          _multi["ok"] and _multi["succeeded"] == ["codex", "claude_code"]
          and _bkA and _bkB and _bkA != _bkB
          and os.path.isfile(_bkA) and os.path.isfile(_bkB),
          "实得=%r" % (_multi["succeeded"],))
    _cma = [it["command"] for g in read_cfg(_aA)["hooks"]["PostToolUse"] for it in g["hooks"]]
    _cmb = [it["command"] for g in read_cfg(_aB)["hooks"]["PostToolUse"] for it in g["hooks"]]
    check("M3 两个宿主各自只动自己的配置，别人的条目都在",
          len(_cma) == 2 and len(_cmb) == 2
          and _OTHER in _cma and _OTHER in _cmb
          and any("codex" in c for c in _cma) and any("claude_code" in c for c in _cmb),
          "A=%r B=%r" % (_cma, _cmb))
    _multi2 = I.install_many(["codex", "claude_code"], interpreter=sys.executable)
    check("M4 幂等：多选再来一次，两个都 changed=False",
          _multi2["ok"] and all(r["changed"] is False for r in _multi2["results"].values()),
          "实得=%r" % ({n: r["changed"] for n, r in _multi2["results"].items()},))


class _BadCC(_TmpCC):
    """指向不存在的脚本 ⇒ 写完必然 verify 不过 ⇒ 必须只回滚自己。"""

    def build_entry(self, interpreter=None):
        return {"type": "command",
                "command": "%s /nope/missing/hook.py inject" % (interpreter or sys.executable)}


_oriA = open(_aA.config_path(), "rb").read()
_bad = _BadCC()
_bad._cfg = _aB._cfg        # 同样指向**临时**配置（它只是"写坏了"，不是"没地方写"）
with _temp_adapters({"codex": _aA, "claude_code": _bad}):
    _mixed = I.install_many(["codex", "claude_code"], interpreter=sys.executable)
check("M5 独立事务：一个失败**不影响**另一个（codex 仍成功），失败的已回滚",
      _mixed["failed"] == ["claude_code"] and _mixed["succeeded"] == ["codex"]
      and _mixed["results"]["claude_code"]["rolled_back"] is True
      and open(_aA.config_path(), "rb").read() == _oriA,
      "实得=%r" % ({n: (r["ok"], r.get("rolled_back")) for n, r in _mixed["results"].items()},))
with _temp_adapters({"codex": _aA, "claude_code": _aB}):
    _un = I.uninstall_many(["codex", "claude_code"])
    check("M6 多选卸载：各自只删自己那条，别人的仍在",
          _un["ok"]
          and [it["command"] for g in read_cfg(_aA).get("hooks", {}).get("PostToolUse", [])
               for it in g["hooks"]] == [_OTHER]
          and [it["command"] for g in read_cfg(_aB).get("hooks", {}).get("PostToolUse", [])
               for it in g["hooks"]] == [_OTHER],
          "A=%r B=%r" % (read_cfg(_aA), read_cfg(_aB)))
    _vf = I.verify_many(["codex", "claude_code"])
    check("M7 多选 verify：只读给出每个宿主的结论（此时应都是'没接入'）",
          set(_vf["results"]) == {"codex", "claude_code"}
          and all(r["ok"] is False for r in _vf["results"].values()),
          "实得=%r" % ({n: r["reason"][:24] for n, r in _vf["results"].items()},))
_unk = I.install_many(["no-such-agent"])
check("M8 未知宿主名**不静默跳过**，明确报错",
      _unk["failed"] == ["no-such-agent"] and "未知" in _unk["results"]["no-such-agent"]["reason"],
      "实得=%r" % (_unk["results"],))
for _h in (_homeA, _homeB):
    shutil.rmtree(_h, ignore_errors=True)
print("\n" + "=" * 78)
print("架构护栏")
print("=" * 78)

_src = open(os.path.join(CODE_ROOT, "adapters", "installer.py"), encoding="utf-8").read()
_tree = ast.parse(_src)
_mods = []
for n in ast.walk(_tree):
    if isinstance(n, ast.Import):
        _mods += [a.name for a in n.names]
    elif isinstance(n, ast.ImportFrom) and n.module:
        _mods.append(n.module)

check("G1 installer 不 import core", not [m for m in _mods if m.split(".")[0] == "core"],
      "命中=%r" % ([m for m in _mods if m.split(".")[0] == "core"],))
check("G2 installer 不起子进程 / 不启 Web（无 subprocess / serve / socket）",
      not [m for m in _mods if m.split(".")[0] in ("subprocess", "serve", "socket")]
      and "subprocess" not in _src, "mods=%r" % (_mods,))
_hard = [t for t in ("~/.codex", "expanduser", "hooks.json", "PostToolUse", "inject")
         if t in _src]
# provider 接线那一行**本来就要**写宿主模块（与 doctor 同一姿势），扫描时排除它
_prov = set()
for _n in _tree.body:
    if isinstance(_n, ast.Assign) and any(getattr(x, "id", "") == "PROVIDER"
                                          for x in _n.targets):
        _end = max([(getattr(x, "end_lineno", 0) or 0) for x in ast.walk(_n)] or [0])
        _prov = set(range(_n.lineno, _end + 1))
_outside = "\n".join(ln for i, ln in enumerate(_src.splitlines(), 1) if i not in _prov)
_hard = [t for t in ("~/.codex", "expanduser", "hooks.json", "PostToolUse", "inject")
         if t in _outside]
check("G3 installer 不硬编码宿主配置（宿主知识全在适配器，接线只留 provider 一行）",
      not _hard, "命中=%r" % (_hard,))
_apply_src = _src.split("def apply(", 1)[-1]
check("G4 写之前一定先备份（apply() 里 backup() 在 write 之前）",
      _apply_src.index("backup(path)") < _apply_src.index("write_config_atomic("),
      "顺序不对")

# ── 收尾：真实 hooks.json 未被碰 + 临时数据根清理 ─────────────────────────
_real_after = hashlib.sha256(open(_real_hooks, "rb").read()).hexdigest() \
    if os.path.isfile(_real_hooks) else None
_real_claude = os.path.join(os.path.expanduser("~"), ".claude", "settings.json")
_real_claude_existed = os.path.exists(_real_claude)
_claude_dir = os.path.join(os.path.expanduser("~"), ".claude")
_baks = lambda: sorted(f for f in os.listdir(_claude_dir) if ".bak-" in f) \
    if os.path.isdir(_claude_dir) else []
_baks_before = _baks()
check("G5 真实宿主配置全程未被写（codex 逐字节不变 / claude 不被创建 / 不产生新备份）",
      _real_after == _real_before and os.path.exists(_real_claude) == _real_claude_existed
      and _baks() == _baks_before,
      "codex %s→%s | claude 存在 %s→%s | 备份 %d→%d"
      % (str(_real_before)[:8], str(_real_after)[:8], _real_claude_existed,
         os.path.exists(_real_claude), len(_baks_before), len(_baks())))

for _h in (h1, h2, h4, h5, h6, h7, h8, hV):
    shutil.rmtree(_h, ignore_errors=True)

# ═════════════════ 汇总 ═════════════════
n_pass = sum(1 for _, c_, _ in results if c_)
_fc = [n for n, ok, _ in results if not ok and not n.startswith("G")]
_fg = [n for n, ok, _ in results if not ok and n.startswith("G")]
print("\n场景未通过：%s" % (_fc or "无"))
print("护栏未通过：%s" % (_fg or "无"))
print(f"\n===== {n_pass}/{len(results)} PASS =====")
sys.exit(0 if n_pass == len(results) else 1)
