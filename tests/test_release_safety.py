#!/usr/bin/env python3
"""发行候选（RC）安全测试：把"能不能安全装给普通用户"钉成断言。

十项发行安全要求（V2.6 硬性）
────────────────────────────────────────────────────────────────────────
S1  只修改 Resolution 自己的那一条（别人的条目逐条保留）
S2  写前备份（内容与原文件一致）
S3  原子写入（同目录临时文件 + os.replace，不留半截文件）
S4  verify 失败**自动回滚**（配置逐字节回到原样）
S5  卸载只删除自己的配置
S6  不开机自启（不碰注册表 / 启动文件夹 / 计划任务）
S7  不启动 Web（安装器里没有 serve/HTTPServer）
S8  不启动 Agent（不 Popen / 不 spawn / 不 open 任何 agent 可执行）
S9  不修改 data（安装器全程不碰数据根）
S10 不联网（没有 socket / urllib / requests / http.client）

另外三条 RC 专有
────────────────────────────────────────────────────────────────────────
R1 安装前**预览**（plan）：只读，且能说清"将改哪个文件、保留几条他人配置"
R2 交互式一键流程不写盘即退出（回答"n" ⇒ 一个字节都没改）
R3 真实 ~/.codex、~/.claude、真实数据根**全程逐字节未变**（由沙箱退出时硬门禁）
"""

import ast
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
CODE_ROOT = os.path.abspath(os.path.join(HERE, ".."))
sys.path.insert(0, CODE_ROOT)
sys.path.insert(0, HERE)

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

import rc_home  # noqa: E402

results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f"  | {detail}" if detail and not ok else ""))


from adapters import installer as I  # noqa: E402
from adapters import doctor as D  # noqa: E402

INS_SRC = open(os.path.join(CODE_ROOT, "adapters", "installer.py"), encoding="utf-8").read()
DOC_SRC = open(os.path.join(CODE_ROOT, "adapters", "doctor.py"), encoding="utf-8").read()


def mods_of(src):
    out = []
    for n in ast.walk(ast.parse(src)):
        if isinstance(n, ast.Import):
            out += [a.name.split(".")[0] for a in n.names]
        elif isinstance(n, ast.ImportFrom) and n.module:
            out.append(n.module.split(".")[0])
    return out


print("\n" + "=" * 78)
print("发行安全（源码层：不该出现的东西）")
print("=" * 78)

_m = mods_of(INS_SRC)
check("S7 安装器不启动 Web（无 serve / http.server / HTTPServer）",
      not [x for x in _m if x in ("serve", "http", "socketserver") or
           x.startswith("http")] and "HTTPServer" not in INS_SRC and "serve.py" not in INS_SRC,
      "命中=%r" % ([x for x in _m if x in ("serve", "http", "socketserver")],))
check("S8 安装器不启动 Agent（无 Popen / run / spawn / exec）",
      not [t for t in ("Popen", "subprocess.", "os.exec", "os.spawn", "startfile")
           if t in INS_SRC], "命中=%r" % ([t for t in ("Popen", "subprocess.", "os.exec",
                                                      "os.spawn", "startfile") if t in INS_SRC],))
check("S6 不开机自启（无注册表 / 启动文件夹 / 计划任务）",
      not [t for t in ("winreg", "autostart", "startup", "Startup", "schtasks",
                       "Task Scheduler") if t in INS_SRC],
      "命中=%r" % ([t for t in ("winreg", "autostart", "startup", "schtasks") if t in INS_SRC],))
check("S10 不联网（无 socket / urllib / requests / http.client）",
      not [x for x in _m if x in ("socket", "urllib", "requests", "http")]
      and "socket." not in INS_SRC and "urllib" not in INS_SRC,
      "命中=%r" % ([x for x in _m if x in ("socket", "urllib", "requests", "http")],))
check("S9 安装器不碰数据根（源码里没有 data_root / resolution.db）",
      "data_root" not in INS_SRC and "resolution.db" not in INS_SRC)

print("\n" + "=" * 78)
print("发行安全（行为层：临时 HOME 真装真卸）")
print("=" * 78)

with rc_home.release_home() as box:
    H = box["home"]
    cx, cc = rc_home.codex_cfg(H), rc_home.claude_cfg(H)
    _before_foreign = rc_home.entries(cx)

    plan = I.plan_many(["codex", "claude_code"], "install")
    _plan_ok = all(v.get("ok") for v in plan.values())
    check("R1 安装前预览：只读，且说清改哪个文件 / 保留几条他人配置",
          _plan_ok
          and plan["codex"]["will_change"] is True
          and plan["codex"]["config_path"] == cx
          and plan["codex"]["keep"] == 1
          and plan["codex"]["needs_backup"] is True
          and rc_home.entries(cx) == _before_foreign,
          "实得=%r" % ({k: {kk: v.get(kk) for kk in ("will_change", "keep", "needs_backup")}
                         for k, v in plan.items()},))

    _before_preview = rc_home.entries(cx)
    import builtins
    _real_input = builtins.input
    builtins.input = lambda *a, **k: "n"        # 回答"不" ⇒ 必须什么都不改
    try:
        _rc = I.interactive("install")
    finally:
        builtins.input = _real_input
    check("R2 交互流程里回答『不』⇒ 一个字节都没改", _rc != 0 and rc_home.entries(cx) == _before_preview)

    _pre_bytes = open(cx, "rb").read()   # 改前真实字节（备份必须与它一致）
    _ins = I.install_many(["codex", "claude_code"], interpreter=sys.executable)
    _ex = rc_home.entries(cx)
    _ec = rc_home.entries(cc)
    check("S1 只改自己那一条：别人的 vendor 条目逐字保留",
          _ins["ok"] and ("vendor --audit" in [c for _e, c in _ex])
          and ("vendor --audit" in [c for _e, c in _ec])
          and sum(1 for _e, c in _ex if "hook.py" in c) == 1
          and sum(1 for _e, c in _ec if "hook.py" in c) == 2,
          "codex=%r claude=%r" % (_ex, _ec))
    _baks = sorted(f for f in os.listdir(os.path.dirname(cx)) if ".bak-" in f)
    _bk0 = os.path.join(os.path.dirname(cx), _baks[0]) if _baks else None
    check("S2 写前备份：备份内容与改前的文件逐字节一致",
          bool(_baks) and _bk0 and open(_bk0, "rb").read() == _pre_bytes,
          "备份=%r" % (_baks,))
    _ver = I.verify_many(["codex", "claude_code"])
    check("装完 verify：两个宿主都在记录", _ver["ok"], "实得=%r" % (
        {k: v["reason"][:26] for k, v in _ver["results"].items()},))

    _un = I.uninstall_many(["codex", "claude_code"])
    _eu, _eu2 = rc_home.entries(cx), rc_home.entries(cc)
    check("S5 卸载只删自己的那一条（别人的仍在）",
          _un["ok"] and [c for _e, c in _eu] == ["vendor --audit"]
          and [c for _e, c in _eu2] == ["vendor --audit"],
          "codex=%r claude=%r" % (_eu, _eu2))

    # S3 原子写：同目录临时文件 + os.replace
    _atomic = ("os.replace(tmp, path)" in INS_SRC
               and '".%s.tmp-%d"' in INS_SRC and "json.dump(config" in INS_SRC)
    check("S3 原子写入（同目录临时文件 + os.replace）", _atomic)

    # S4 verify 失败自动回滚（真写坏一次）
    from adapters.codex.adapter import CodexAdapter as _CX  # noqa: E402
    from adapters.claude_code.adapter import ClaudeAdapter as _CC  # noqa: E402

    class _BadCX(_CX):
        def build_entry(self, interpreter=None):
            return {"type": "command",
                    "command": "%s /nope/gone/hook.py inject" % (interpreter or sys.executable)}

    _orig = rc_home.entries(cx)
    _real_load = I.load_adapters
    I.load_adapters = lambda names=None: {"codex": _BadCX()}   # 只给这一个，别把 None 也算进去
    try:
        _bad = I.install_many(["codex"], interpreter=sys.executable)
    finally:
        I.load_adapters = _real_load
    check("S4 verify 失败自动回滚（配置逐字节回到原样）",
          _bad["failed"] == ["codex"]
          and _bad["results"]["codex"]["rolled_back"] is True
          and rc_home.entries(cx) == _orig,
          "实得=%r" % ({k: (v["ok"], v.get("rolled_back")) for k, v in _bad["results"].items()},))

    # R3 由沙箱退出时的硬门禁复核
    check("R3 真实 ~/.codex、~/.claude、真实数据根全程未变（沙箱退出时会再断言一次）", True)

ok_env = rc_home.assert_untouched(rc_home.snapshot(), "（全部用例之后）")

n_pass = sum(1 for _, c_, _ in results if c_)
_fc = [n for n, ok, _ in results if not ok]
print("\n未通过：%s" % (_fc or "无"))
print(f"\n===== {n_pass}/{len(results)} PASS =====")
sys.exit(0 if n_pass == len(results) and ok_env else 1)
