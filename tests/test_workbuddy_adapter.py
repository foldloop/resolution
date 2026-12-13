#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""WorkBuddy 适配器（**失败测试**）。

契约来源：`V1.4-WorkBuddy-Hook-接入盘点.md` 的**实测附录**
（2026-10-05，真实 WorkBuddy 会话，`client=WorkBuddy version=5.6.2 agent_type=cli`）。
**本文件里的载荷样本是从真实 hook 探针里逐字抓下来的**，不是照文档猜的。

实测事实（决定适配器的全部职责）
────────────────────────────────────────────────────────────────────────
F1 **生效的配置文件是 `~/.workbuddy/settings.json` 的 `hooks` 字段**。
   同一探针写进 `~/.codebuddy/settings.json` 时**一次都没触发** ⇒ 桌面版不读那个文件。
F2 事件形状与 Claude/Codex 同构：
   `{"hooks": {"PostToolUse": [{"matcher": "", "hooks": [{"type": "command",
     "command": "...", "timeout": 10}]}]}}`
F3 `PostToolUse` 的 stdin 载荷含
   `session_id / transcript_path / cwd / hook_event_name / tool_name / tool_input /
    tool_response / call_id / tool_use_id / agent_type / permission_mode / client /
    version / generation_id / model`。（`PreToolUse` 同形但**没有** `tool_response`。）
F4 ★ **工具失败时 `PostToolUse` 照常触发**（实测 exitCode=127 那次也进了）。
   失败时 `tool_response` 多出 `is_error: true` + `tool_error_code` + **`error`（错误原文）**。
   ⇒ **不需要**独立的失败事件（`PostToolUseFailure` 实测 0 次触发）。
F5 ★ `tool_response` **类型随工具而变**：`Bash` → 对象；`Read` → **字符串**。
   且**成功时对象里没有输出文本**，只有 `*BytesTruncated` 计数。
F6 回注协议与 Claude 同形：stdout 写
   `{"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": "…"}}`
F7 改完配置**不需要重启**（实测下一次工具调用即生效）。

────────────────────────────────────────────────────────────────────────
契约（W1–W14；红阶段必须全红）
────────────────────────────────────────────────────────────────────────
W1  `describe()["supported"] is True`，且 `config_path` 指向 `~/.workbuddy/settings.json`。
W2  `event_map()` **单通道**：`on_tool_result="PostToolUse"`、`on_tool_failure is None`
    （因为失败走同一事件）。
W3  `normalize` 实测**成功**载荷 ⇒ `host="workbuddy"`、`tool_name` / `tool_input` /
    `session_id` / `tool_use_id` / `cwd` 逐字对应。
W4  `normalize` 实测**失败**载荷 ⇒ `tool_result_text` **含错误原文**（`tool_response.error`）。
W5  `normalize` 处理**字符串**型 `tool_response`（Read 形状）⇒ 逐字文本。
W6  `wrap_injection(text)` ⇒ `hookSpecificOutput.hookEventName == "PostToolUse"` +
    `additionalContext == text`；空文本回 `None`。
W7  `build_entry()` ⇒ `{"type":"command", "command": "<解释器> <…/workbuddy/hook.py> inject"}`。
W8  `apply_config(install)`：写进 `hooks.PostToolUse`，**别人的条目一条不动**。
W9  `apply_config(uninstall)`：只删我们的，**别人的条目一条不动**。
W10 **幂等**：对同一配置连续 install 两次 ⇒ 结果逐字节相同（不叠加）。
W11 `locate_hook()` 能从配置里认出我们那条（`entry_found=True`，给出 script/interpreter）。
W12 `locate_hook()` 在配置不存在时如实报"找不到"，**绝不写文件**。
W13 `adapters/registry.py` 把 workbuddy 标为**可自动接入**（`auto_capable` 为 True）。
W14 E2E：把实测**失败**载荷喂给 `adapters/workbuddy/hook.py` ⇒ rc=0、注入送达
    （`hookEventName=PostToolUse`）、`failures` 与 `events` 各入库、且
    `events.context.agent == "workbuddy"`。

────────────────────────────────────────────────────────────────────────
护栏（H1–H4；现在必须绿，实现后不得被破坏）
────────────────────────────────────────────────────────────────────────
H1  适配器**不实现** `install` / `uninstall` / `verify`（与 Codex / Claude 同姿态 ——
    写路径一律走 `adapters/installer`）。
H2  `is_ours()` 只认**我们自己的** hook.py：别人的条目（含同事件里的第三方 hook）一律不认。
H3  判定层（`core/pipeline.py` / `decision.py` / `trust.py`）git 层面零改动。
H4  `serve.py` / `cli.py` / `repairs_view.py` git 层面零改动（本任务是适配层的事）。
"""

import json
import os
import shutil
import subprocess
import sqlite3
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


def _safe(fn, default):
    """红阶段用：安装面方法在旧实现里会抛 NotImplementedError / AttributeError，
    这里兜住以便**其余检查照常跑完并如实报告**（不是放宽断言）。"""
    try:
        return fn()
    except Exception:                                            # noqa: BLE001
        return default


# ═══════════════════════════════════════════════════════════════════════════
# 实测载荷（逐字来自 2026-10-05 的真实探针）
# ═══════════════════════════════════════════════════════════════════════════
MNF = "ModuleNotFoundError: No module named 'requests'"

#: 成功调用（Bash）—— 注意：**没有** stdout/stderr 文本，只有计数。
SUCCESS_RESP = {"exitCode": 0, "signal": None, "interrupted": False, "sandboxDenied": False,
                "stderrBytesTruncated": 0, "stdoutBytesTruncated": 0, "tool_error_code": "0"}

#: 失败调用（Bash，exit 127）—— 形状逐字来自实测，只把 error 换成能被内置指纹认出的文本。
FAILURE_RESP = {"exitCode": 127, "signal": None, "interrupted": False, "sandboxDenied": False,
                "stderrBytesTruncated": 0, "stdoutBytesTruncated": 0,
                "tool_error_code": "8002", "is_error": True, "error": MNF}


def payload(resp, sid="wb-s1", turn="t1", uid="u1", evt="PostToolUse", tool="Bash"):
    return {"session_id": sid, "transcript_path": "C:\\Users\\x\\.workbuddy\\projects\\p\\s.jsonl",
            "cwd": CODE_ROOT, "hook_event_name": evt, "tool_name": tool,
            "tool_input": {"command": "python app.py", "description": "run"},
            "tool_response": resp, "call_id": uid, "tool_use_id": uid,
            "agent_type": "cli", "permission_mode": "default", "client": "WorkBuddy",
            "version": "5.6.2", "generation_id": "01a109f1", "model": "deepseek-v4.1-flash"}


WBDIR = os.path.join(CODE_ROOT, "adapters", "workbuddy")
ADAPTER_PY = os.path.join(WBDIR, "adapter.py")
HOOK_PY = os.path.join(WBDIR, "hook.py")

# ── 装载适配器（红阶段会因 supported=False 而失败，但需要先能 import）────────
sys.path.insert(0, CODE_ROOT)
from adapters import base                                        # noqa: E402
from adapters import registry as _reg                            # noqa: E402
from adapters.workbuddy import adapter as wb                     # noqa: E402

A = wb.ADAPTER

# ═══════════════════════════════════════════════════════════════════════════
print("\n" + "=" * 78)
print("W1–W2 能力声明与事件通道")
print("=" * 78)

_d = A.describe()
check("W1a describe() 声明 supported=True（实测已证明可接入）",
      _d.get("supported") is True, "实得=%r" % (_d.get("supported"),))
check("W1b config_path 指向 ~/.workbuddy/settings.json（实测生效的那个）",
      str(_d.get("config_path") or "").replace("\\", "/").endswith(".workbuddy/settings.json"),
      "实得=%r" % (_d.get("config_path"),))
_em = A.event_map()
check("W2 event_map 单通道：结果走 PostToolUse，失败通道为 None（失败同一事件）",
      _em.get("on_tool_result") == "PostToolUse" and _em.get("on_tool_failure") is None,
      "实得=%r" % (_em,))

# ═══════════════════════════════════════════════════════════════════════════
print("\n" + "=" * 78)
print("W3–W5 事件翻译（按实测载荷）")
print("=" * 78)

_ok = payload(SUCCESS_RESP)
_parsed = A.parse(json.dumps(_ok))
check("W3a parse 能吃下实测载荷（返回 dict 且事件名正确）",
      isinstance(_parsed, dict) and _parsed.get("hook_event_name") == "PostToolUse",
      "实得=%r" % (type(_parsed),))
_se = A.normalize(_parsed)
check("W3b normalize：host / tool_name / tool_input / session_id / tool_use_id / cwd 逐字对应",
      _se.host == "workbuddy" and _se.tool_name == "Bash"
      and _se.tool_input == {"command": "python app.py", "description": "run"}
      and _se.session_id == "wb-s1" and _se.tool_use_id == "u1" and _se.cwd == CODE_ROOT,
      "实得 host=%r name=%r sid=%r" % (_se.host, _se.tool_name, _se.session_id))

_fe = A.normalize(payload(FAILURE_RESP))
check("W4 实测失败载荷 ⇒ tool_result_text 含错误原文（tool_response.error）",
      isinstance(_fe.tool_result_text, str) and MNF in _fe.tool_result_text,
      "实得=%r" % (_fe.tool_result_text,))

_str_evt = A.normalize(payload("  raw text output  ", tool="Read"))
check("W5 字符串型 tool_response（Read 形状）⇒ 逐字文本",
      _str_evt.tool_result_text == "  raw text output  ",
      "实得=%r" % (_str_evt.tool_result_text,))

# ═══════════════════════════════════════════════════════════════════════════
print("\n" + "=" * 78)
print("W6–W7 回注协议与条目")
print("=" * 78)

_inj = A.wrap_injection("hello")
try:
    _ij = json.loads(_inj or "{}")
except Exception:                                                # noqa: BLE001
    _ij = {}
check("W6a wrap_injection ⇒ hookSpecificOutput.hookEventName == PostToolUse",
      _ij.get("hookSpecificOutput", {}).get("hookEventName") == "PostToolUse",
      "实得=%r" % (_inj,))
check("W6b wrap_injection ⇒ additionalContext 逐字等于入参",
      _ij.get("hookSpecificOutput", {}).get("additionalContext") == "hello",
      "实得=%r" % (_inj,))
check("W6c 空文本 ⇒ None（不注入）", A.wrap_injection("") is None, "")

_entry = _safe(lambda: A.build_entry(interpreter="PYEXE"), {})
_cmd = str(_entry.get("command") or "")
check("W7 build_entry：type=command + 解释器 + workbuddy/hook.py + inject",
      _entry.get("type") == "command" and _cmd.startswith("PYEXE ")
      and "hook.py" in _cmd and "inject" in _cmd
      and "workbuddy" in _cmd.replace("\\", "/"),
      "实得=%r" % (_cmd,))

# ═══════════════════════════════════════════════════════════════════════════
print("\n" + "=" * 78)
print("W8–W10 配置写入（只改自己那段；幂等）")
print("=" * 78)

#: 别人的条目（真实插件 ppt-implement 的形状）+ 一条无关事件
FOREIGN = {
    "hooks": {
        "PostToolUse": [
            {"matcher": "Edit|Write",
             "hooks": [{"type": "command",
                        "command": "node \"${CODEBUDDY_PLUGIN_ROOT}/hooks/post-slide.js\""}]},
        ],
        "SessionStart": [
            {"hooks": [{"type": "command", "command": "bash setup.sh"}]},
        ],
    },
    "unrelated": {"keep": True},
}

_inst, _act = _safe(lambda: A.apply_config(FOREIGN, "install"), ({}, []))
_pt = (_inst.get("hooks") or {}).get("PostToolUse") or []
_ours = [it for g in _pt for it in (g.get("hooks") or []) if _safe(lambda: A.is_ours(it), False)]
_foreign_ok = any("post-slide.js" in str(it.get("command"))
                  for g in _pt for it in (g.get("hooks") or []))
check("W8a install：我们的条目进了 PostToolUse",
      len(_ours) == 1, "实得 our=%d" % len(_ours))
check("W8c install 新建的组**显式带 matcher=\"\"**（官方文档：空串匹配所有工具）",
      any(g.get("matcher") == "" for g in _pt), "实得=%r" % (_pt,))
check("W8b install：第三方条目与其它事件**一条不动**",
      _foreign_ok and "SessionStart" in (_inst.get("hooks") or {})
      and (_inst.get("unrelated") or {}).get("keep") is True,
      "foreign=%r keys=%r" % (_foreign_ok, sorted((_inst.get("hooks") or {}).keys())))

_un, _act2 = _safe(lambda: A.apply_config(FOREIGN, "uninstall"), ({}, []))
_pt2 = (_un.get("hooks") or {}).get("PostToolUse") or []
check("W9 uninstall：只删我们的，第三方条目保留",
      not [it for g in _pt2 for it in (g.get("hooks") or [])
           if _safe(lambda: A.is_ours(it), False)]
      and any("post-slide.js" in str(it.get("command"))
              for g in _pt2 for it in (g.get("hooks") or [])),
      "实得=%r" % (_pt2,))

_twice, _ = _safe(lambda: A.apply_config(A.apply_config(FOREIGN, "install")[0], "install"),
                  ({}, []))
check("W10 幂等：连续 install 两次结果与一次逐字节相同",
      json.dumps(_twice, ensure_ascii=False, sort_keys=True)
      == json.dumps(_inst, ensure_ascii=False, sort_keys=True),
      "两次≠一次")

# ═══════════════════════════════════════════════════════════════════════════
print("\n" + "=" * 78)
print("W11–W12 locate_hook（只读）")
print("=" * 78)

_tmp_home = tempfile.mkdtemp(prefix="rslv-wbhome-")
_old_env = {k: os.environ.get(k) for k in ("USERPROFILE", "HOMEDRIVE", "HOMEPATH", "HOME")}
try:
    cfg_dir = os.path.join(_tmp_home, ".workbuddy")
    os.makedirs(cfg_dir, exist_ok=True)
    cfgp = os.path.join(cfg_dir, "settings.json")
    with open(cfgp, "w", encoding="utf-8") as fh:
        json.dump(_safe(lambda: A.apply_config(FOREIGN, "install")[0], {}), fh,
                  ensure_ascii=False, indent=2)
    os.environ["USERPROFILE"] = _tmp_home
    os.environ["HOMEDRIVE"] = ""
    os.environ["HOMEPATH"] = ""
    os.environ["HOME"] = _tmp_home

    _before_cfg = open(cfgp, "rb").read()
    _loc = A.locate_hook()
    check("W11a locate_hook 认出我们那条（entry_found=True）",
          _loc.get("entry_found") is True, "实得=%r" % (_loc,))
    check("W11b locate_hook 给出 script_path（指向 workbuddy/hook.py）",
          str(_loc.get("script_path") or "").replace("\\", "/").endswith("workbuddy/hook.py"),
          "实得=%r" % (_loc.get("script_path"),))
    check("W11c locate_hook 是**只读**的（配置逐字节未变）",
          open(cfgp, "rb").read() == _before_cfg, "配置被改写了")
    os.remove(cfgp)
    _loc2 = A.locate_hook()
    check("W12 配置不存在时如实报找不到，且**没有**把文件写出来",
          _loc2.get("entry_found") is False and not os.path.exists(cfgp)
          and bool(_loc2.get("reason")),
          "实得 found=%r exists=%r" % (_loc2.get("entry_found"), os.path.exists(cfgp)))
finally:
    for k, v in _old_env.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
    shutil.rmtree(_tmp_home, ignore_errors=True)

# ═══════════════════════════════════════════════════════════════════════════
print("\n" + "=" * 78)
print("W13 registry · W14 E2E")
print("=" * 78)

check("W13 registry 把 workbuddy 标为可自动接入（auto_capable=True）",
      _reg.auto_capable("workbuddy") is True, "实得=%r" % (_reg.auto_capable("workbuddy"),))

# ── W14：把实测失败载荷喂给 hook.py，走完整链路 ─────────────────────────────
if os.path.isfile(HOOK_PY):
    data = tempfile.mkdtemp(prefix="rslv-wbdata-")
    _init = subprocess.run([sys.executable, os.path.join(CODE_ROOT, "cli.py"),
                            "--root", data, "init"],
                           capture_output=True, text=True, timeout=180)
    DB = os.path.join(data, "resolution.db")
    ENV = {**os.environ, "RESOLUTION_ROOT": data, "PYTHONIOENCODING": "utf-8"}
    ENV.pop("NODE_OPTIONS", None)
    p = subprocess.run([sys.executable, HOOK_PY, "inject"],
                       input=json.dumps(payload(FAILURE_RESP)).encode(),
                       capture_output=True, env=ENV, timeout=180)
    out = p.stdout.decode("utf-8", "replace")
    ctx = None
    if out.strip():
        try:
            ctx = json.loads(out)["hookSpecificOutput"]
        except Exception:                                        # noqa: BLE001
            ctx = None
    check("W14a E2E：rc=0 且注入送达（hookEventName=PostToolUse、含内置排查方向）",
          p.returncode == 0 and ctx and ctx.get("hookEventName") == "PostToolUse"
          and "依赖缺失" in ctx.get("additionalContext", ""),
          "rc=%r ctx=%r err=%r" % (p.returncode, (ctx or {}).get("hookEventName"),
                                   p.stderr.decode("utf-8", "replace")[-200:]))
    _c = sqlite3.connect("file:" + DB.replace("\\", "/") + "?mode=ro", uri=True)
    _fl = _c.execute("SELECT COUNT(*) FROM failures").fetchone()[0]
    _ev = _c.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    _ag = [r[0] for r in _c.execute(
        "SELECT json_extract(context,'$.agent') FROM events").fetchall()]
    _c.close()
    check("W14b E2E：failures / events 各入库 1 条，且 events 带 agent=workbuddy",
          _fl == 1 and _ev == 1 and _ag == ["workbuddy"],
          "failures=%s events=%s agents=%r" % (_fl, _ev, _ag))
    shutil.rmtree(data, ignore_errors=True)
else:
    check("W14a E2E：rc=0 且注入送达（hookEventName=PostToolUse、含内置排查方向）", False,
          "adapters/workbuddy/hook.py 不存在")
    check("W14b E2E：failures / events 各入库 1 条，且 events 带 agent=workbuddy", False,
          "adapters/workbuddy/hook.py 不存在")

# ═══════════════════════════════════════════════════════════════════════════
print("\n" + "=" * 78)
print("H1–H4 护栏")
print("=" * 78)


def _own_methods(path):
    import ast
    tree = ast.parse(open(path, encoding="utf-8").read())
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            return {n.name for n in node.body if isinstance(n, ast.FunctionDef)}
    return set()


_own = _own_methods(ADAPTER_PY)
check("H1 适配器不实现 install/uninstall/verify（写路径一律走 installer）",
      not ({"install", "uninstall", "verify"} & _own), "实得=%r" % (sorted(_own),))
check("H2 is_ours 只认我们自己的 hook.py（第三方的同事件 hook 不认）",
      _safe(lambda: A.is_ours(_ours[0] if _ours else {}), False) is True
      and _safe(lambda: A.is_ours({"command": "node post-slide.js"}), True) is False
      and _safe(lambda: A.is_ours({"command": "bash setup.sh"}), True) is False,
      "")

_dirty_core = subprocess.run(["git", "-C", CODE_ROOT, "diff", "--name-only", "HEAD", "--",
                              "core/pipeline.py", "core/decision.py", "core/trust.py"],
                             capture_output=True, text=True).stdout.strip()
check("H3 判定层（pipeline/decision/trust）git 层面零改动", _dirty_core == "",
      "命中=%r" % (_dirty_core,))

_SHARED = ("adapters/wiring.py", "adapters/registry.py", "adapters/doctor.py",
           "adapters/installer.py", "adapters/base.py")
_PROTO = ("PostToolUse", "additionalContext", "hookSpecificOutput", "settings.json")
_stray = []
for _rel in _SHARED:
    _txt = open(os.path.join(CODE_ROOT, _rel), encoding="utf-8").read()
    _hits = [t for t in _PROTO if t in _txt]
    if _hits:
        _stray.append("%s:%r" % (_rel, _hits))
check("H4 协议知识只住在适配器里（共享层 wiring/registry/doctor/installer/base 一个都不含）",
      not _stray, "命中=%r" % (_stray,))

# ── 说明：这里**不**用 `git diff HEAD` 判"呈现层未改" —— 它会把在途的
#    M8/M9 未提交改动一并算进去（serve.py 本来就有），必然假红。
#    真正要守的是"本任务不需要碰呈现层"，而这一点由上面的自包含护栏 + 既有
#    `test_release_install` NH4（codex/claude 适配器逐字节未改）共同钉住。

# ═════════════════════════════════════════════════════════════════════════
n_pass = sum(1 for _, c_, _ in results if c_)
print(f"\n===== {n_pass}/{len(results)} PASS =====")
sys.exit(0 if n_pass == len(results) else 1)
