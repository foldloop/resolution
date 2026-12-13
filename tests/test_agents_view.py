#!/usr/bin/env python3
"""V2.5 测试：Web 里的 Agent 管理（名单 / 多选装卸 / 健康 / 历史五项）。

范围
────────────────────────────────────────────────────────────────────────
`GET /api/agents`   只读：Agent 名单 + 统一状态（已连接/异常/未配置/未安装）+ 历史五项
`POST /api/agents`  写：`{action, agents[]}`，**多选**、逐个独立事务、需管理头

本文件**绝不写真实用户配置** —— 所有会写盘的用例都在 `USERPROFILE` 指向的临时目录下跑，
收尾断言真实 `~/.codex/hooks.json` / `~/.claude/settings.json` 逐字节未变。

**边界（V2.5 明令保持）**：不设开机自启、不启动任何 Agent、不启动 Web 才能让 Hook 工作、
不改 `core/` 与 `data/`、不做 Cursor / WorkBuddy。

────────────────────────────────────────────────────────────────────────
契约（共 12 条）
────────────────────────────────────────────────────────────────────────
V1  页面出现第 6 个 tab（Agent），且原五页仍在（纯追加）。
V2  `GET /api/agents` 200，含 agents / summary / history / version / data_root。
V3  每个 agent 条目带**统一状态**字段（四态之一）与 reason。
V4  历史五项齐全：failures / matched / injected / resolved / learned，且**如实标注口径**。
V5  `POST /api/agents` 无管理头 → **403**（不放宽既有写保护）。
V6  `POST` 参数非法（action 不对 / agents 非空数组）→ 4xx 且不写任何文件。
V7  多选接入：两个宿主各写一次、**各留各的备份**、别人的条目保留。
V8  幂等：再调一次 → changed=False、配置未变。
V9  关闭（uninstall）：只删我们那条，别人的仍在。
V10 独立事务：一个失败不影响另一个，失败的**已回滚**。
V11 写操作后返回的 agent 状态是**真实复查**的结果（不是回显请求）。
V12 不替你启动任何东西（无 Popen/subprocess/自启/注册表）。

护栏：H1 真实配置未变 / H2 core·data 未被触碰 / H3 页面无内联 JS 拼串 /
      H4 写入只经由 adapters.installer / H5 历史口径如实标注为 global。
"""

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import urllib.error
import urllib.request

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


REAL_CODEX = os.path.join(os.path.expanduser("~"), ".codex", "hooks.json")
REAL_CLAUDE = os.path.join(os.path.expanduser("~"), ".claude", "settings.json")
BEFORE = (sha(REAL_CODEX), sha(REAL_CLAUDE))

# ── 临时 HOME + 临时数据根（所有写盘都在这里）────────────────────────────────
HOME = tempfile.mkdtemp(prefix="v25-home-")
DATA = tempfile.mkdtemp(prefix="v25-data-")
os.makedirs(os.path.join(HOME, ".codex"), exist_ok=True)
os.makedirs(os.path.join(HOME, ".claude"), exist_ok=True)
os.makedirs(os.path.join(DATA, "data", "experiences"), exist_ok=True)
shutil.copy(os.path.join(CODE_ROOT, "data", "experiences", "builtin.jsonl"),
            os.path.join(DATA, "data", "experiences", "builtin.jsonl"))
open(os.path.join(DATA, "data", "experiences", "local.jsonl"), "w").close()
USER_CFG = {"hooks": {"PostToolUse": [{"hooks": [
    {"type": "command", "command": "vendor --audit"}]}]}}
for _sub, _name in ((".codex", "hooks.json"), (".claude", "settings.json")):
    with open(os.path.join(HOME, _sub, _name), "w", encoding="utf-8") as _fh:
        json.dump(USER_CFG, _fh, ensure_ascii=False, indent=2)
os.environ["USERPROFILE"] = HOME            # ★ 宿主配置解析跟着 HOME 走
os.environ["HOMEDRIVE"] = ""
os.environ["HOMEPATH"] = ""
os.environ["RESOLUTION_ROOT"] = DATA
subprocess.run([sys.executable, os.path.join(CODE_ROOT, "cli.py"), "--root", DATA, "init"],
               capture_output=True, timeout=120)

import serve  # noqa: E402  （在设好 HOME / RESOLUTION_ROOT 之后再导入）

SRV = serve.ResolutionServer((serve.DEFAULT_HOST, 0), serve.Store(DATA))
PORT = SRV.server_address[1]
threading.Thread(target=SRV.serve_forever, kwargs={"poll_interval": 0.05},
                 daemon=True).start()
BASE = "http://127.0.0.1:%d" % PORT


def req(method, path, payload=None, admin=False):
    data = json.dumps(payload).encode() if payload is not None else None
    r = urllib.request.Request(BASE + path, data=data, method=method,
                               headers={"Content-Type": "application/json"})
    if admin:
        r.add_header("X-Resolution-Admin", "1")
    try:
        with urllib.request.urlopen(r, timeout=30) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode("utf-8") or "{}")


def cfg_path(host):
    sub, name = (".codex", "hooks.json") if host == "codex" else (".claude", "settings.json")
    return os.path.join(HOME, sub, name)


def cmds(host):
    d = json.load(open(cfg_path(host), encoding="utf-8"))
    out = []
    for ev, groups in (d.get("hooks") or {}).items():
        for g in groups or []:
            for it in g.get("hooks") or []:
                out.append((ev, it.get("command") or ""))
    return out


print("\n" + "=" * 78)
print("契约")
print("=" * 78)

check("V1 页面加了第 6 个 tab（Agent），原五页仍在",
      serve.PAGE_HTML.count('<button data-tab=') == 6
      and 'id="tab-agents"' in serve.PAGE_HTML
      and all(('data-tab="%s"' % t) in serve.PAGE_HTML
              for t in ("dashboard", "repairs", "experiences", "failures", "lifecycle")),
      "tabs=%d" % serve.PAGE_HTML.count('<button data-tab='))

_st, d = req("GET", "/api/agents")
check("V2 GET /api/agents 200 且含 agents/summary/history/version/data_root",
      _st == 200 and all(k in d for k in ("agents", "summary", "history", "version", "data_root"))
      and isinstance(d["agents"], list) and d["agents"], "status=%s keys=%r" % (_st, sorted(d)))
_states = {a["agent_name"]: a.get("state") for a in d["agents"]}
check("V3 每个 agent 都带统一状态（四态 + 「未支持」）+ reason（WorkBuddy 已转正，不再是占位）",
      {"codex", "claude_code", "workbuddy"} <= set(_states)
      and all(v in ("已连接", "异常", "未配置", "未安装", "未支持") for v in _states.values())
      and all(a.get("reason") for a in d["agents"]), "实得=%r" % (_states,))
_h = d.get("history") or {}
check("V4 历史五项齐全且如实标注口径（scope=global + 说明）",
      all(k in _h for k in ("failures", "matched", "injected", "resolved", "learned"))
      and _h.get("scope") == "global" and bool(_h.get("note")),
      "实得=%r" % ({k: _h.get(k) for k in ("scope", "failures", "matched", "injected",
                                          "resolved", "learned", "note")},))
_s5, _ = req("POST", "/api/agents", {"action": "install", "agents": ["codex"]})
check("V5 无管理头 → 403（不放宽既有写保护）", _s5 == 403, "status=%s" % _s5)
_ori_b = {h: open(cfg_path(h), "rb").read() for h in ("codex", "claude_code")}
_s6a, _ = req("POST", "/api/agents", {"action": "explode", "agents": ["codex"]}, admin=True)
_s6b, _ = req("POST", "/api/agents", {"action": "install", "agents": []}, admin=True)
check("V6 非法参数 → 4xx，且一个字节都没写",
      400 <= _s6a < 500 and 400 <= _s6b < 500
      and all(open(cfg_path(h), "rb").read() == _ori_b[h] for h in _ori_b),
      "status=%s/%s" % (_s6a, _s6b))

_s7, r7 = req("POST", "/api/agents", {"action": "install",
                                      "agents": ["codex", "claude_code"]}, admin=True)
_cx, _cc = cmds("codex"), cmds("claude_code")
check("V7 多选接入：两个宿主各写一次、**各留各的备份**、别人的条目保留",
      _s7 == 200 and r7["ok"] and set(r7["succeeded"]) == {"codex", "claude_code"}
      and len(r7["backups"]) == 2
      and any("codex" in c and "hook.py" in c for _e, c in _cx)
      and any("claude_code" in c and "hook.py" in c for _e, c in _cc)
      and all(any("vendor --audit" == c for _e, c in x) for x in (_cx, _cc)),
      "codex=%r claude=%r" % (_cx, _cc))
_ori = {h: open(cfg_path(h), "rb").read() for h in ("codex", "claude_code")}
_s8, r8 = req("POST", "/api/agents", {"action": "install",
                                      "agents": ["codex", "claude_code"]}, admin=True)
check("V8 幂等：再调一次两个都 changed=False、配置未变",
      _s8 == 200 and all(not v.get("changed") for v in r8["results"].values())
      and all(open(cfg_path(h), "rb").read() == _ori[h] for h in _ori),
      "实得=%r" % ({k: v.get("changed") for k, v in r8["results"].items()},))
_s9, r9 = req("POST", "/api/agents", {"action": "uninstall",
                                      "agents": ["codex", "claude_code"]}, admin=True)
check("V9 关闭：只删我们那条，别人的仍在",
      _s9 == 200 and r9["ok"]
      and all(any("vendor --audit" == c for _e, c in cmds(h)) for h in ("codex", "claude_code"))
      and not any("hook.py" in c for h in ("codex", "claude_code") for _e, c in cmds(h)),
      "codex=%r claude=%r" % (cmds("codex"), cmds("claude_code")))

# ── V10：独立事务 ────────────────────────────────────────────────────────────
from adapters.codex.adapter import CodexAdapter as _CX  # noqa: E402
from adapters.claude_code.adapter import ClaudeAdapter as _CC  # noqa: E402
from adapters import installer as _INS  # noqa: E402


class _GoodCX(_CX):
    def config_path(self):
        return cfg_path("codex")


class _BadCC(_CC):
    def build_entry(self, interpreter=None):
        return {"type": "command",
                "command": "%s /nope/missing/hook.py inject" % (interpreter or sys.executable)}


_ori_cc = open(cfg_path("claude_code"), "rb").read()   # ★ 比"回滚那个"的配置
_real_load = _INS.load_adapters
_INS.load_adapters = lambda names=None: {"codex": _GoodCX(), "claude_code": _BadCC()}
try:
    _s10, r10 = req("POST", "/api/agents", {"action": "install",
                                            "agents": ["codex", "claude_code"]}, admin=True)
finally:
    _INS.load_adapters = _real_load
check("V10 独立事务：一个失败不影响另一个，失败的已回滚（配置回到原样）",
      _s10 == 207 and r10["failed"] == ["claude_code"] and r10["succeeded"] == ["codex"]
      and r10["results"]["claude_code"]["rolled_back"] is True
      and open(cfg_path("claude_code"), "rb").read() == _ori_cc
      and any("hook.py" in c for _e, c in cmds("codex")),
      "实得=%r claude=%r" % ({k: (v["ok"], v.get("rolled_back")) for k, v in r10["results"].items()},
                            cmds("claude_code")))

_st2, d2 = req("GET", "/api/agents")
_by = {a["agent_name"]: a for a in d2["agents"]}
check("V11 写操作后返回的 agent 状态是**真实复查**（不是回显请求）",
      _by.get("codex", {}).get("state") == "已连接"
      and _by.get("claude_code", {}).get("state") != "已连接",
      "实得=%r" % ({k: v.get("state") for k, v in _by.items()},))

_srv_src = open(os.path.join(CODE_ROOT, "serve.py"), encoding="utf-8").read()
_ag_part = _srv_src[_srv_src.find("def _agents_payload"):_srv_src.find("def version_info")]
_bad = [t for t in ("Popen", "subprocess", "autostart", "startup", "Start-Process",
                    "winreg", "startfile") if t in _ag_part]
check("V12 Agent 管理不启动任何东西（无 Popen/subprocess/自启/注册表）", not _bad, "命中=%r" % (_bad,))

# ---- V13~V16：M8 暴露的三个"静默 0"必须修掉，且不许再吞异常 --------------------
import subprocess  # noqa: E402
import json as _json  # noqa: E402

_TB = ("Traceback (most recent call last):\r\n  File \"app.py\", line 1, in <module>\r\n"
       "    import m8_no_such_pkg_probe\r\nModuleNotFoundError: No module named 'm8_no_such_pkg_probe'\r\n")
# 真跑两次 hook（只写**隔离**数据根；hook 不碰任何宿主配置）⇒ 造出真实的 failure/命中/注入
for _t, _u in (("m8t1", "m8u1"), ("m8t2", "m8u2")):
    _ev = {"session_id": "m8-test", "turn_id": _t, "tool_use_id": _u,
           "hook_event_name": "PostToolUse", "cwd": CODE_ROOT, "tool_name": "Bash",
           "tool_input": {"command": "python -c 'import m8_no_such_pkg_probe'"},
           "tool_response": _TB}
    subprocess.run([sys.executable, os.path.join(CODE_ROOT, "adapters", "codex", "hook.py"), "inject"],
                   input=_json.dumps(_ev).encode("utf-8"), capture_output=True,
                   env={**os.environ, "RESOLUTION_ROOT": DATA, "PYTHONIOENCODING": "utf-8"},
                   timeout=120)


def _log_rows(root):
    p = os.path.join(root, "runtime", "hook.log")
    if not os.path.isfile(p):
        return []
    out = []
    with open(p, encoding="utf-8") as fh:
        for line in fh:
            if line.strip():
                try:
                    out.append(_json.loads(line))
                except Exception:                              # noqa: BLE001
                    pass
    return out


_rows = _log_rows(DATA)
_inj_here = sum(1 for r in _rows if r.get("history_injected") or r.get("exp_injected"))
_st13, _ag = req("GET", "/api/agents")
_st13b, _exp = req("GET", "/api/experiences")
_st13c, _dash = req("GET", "/api/dashboard")
_dep = [x for g in _exp["groups"].values() for x in g if x["id"] == "builtin-python-dep"][0]
_h = _ag["history"]
check("V13 Agent 页 matched 与 /api/experiences 同一口径（不再是静默 0）",
      _h["matched"] == _dep["matched_count"] and _h["matched"] > 0,
      "agents=%r experiences=%r" % (_h["matched"], _dep["matched_count"]))
check("V14 注入次数读的是**当前数据根**（隔离根 %d 条），不是主库" % _inj_here,
      _h["injected"] == _inj_here and _inj_here > 0,
      "agents=%r 本根=%r" % (_h["injected"], _inj_here))
check("V14b Agent 页 learned 与 /api/experiences 同一口径",
      _h["learned"] == len(_exp["groups"].get("learned") or []),
      "agents=%r experiences=%r" % (_h["learned"], len(_exp["groups"].get("learned") or [])))
check("V15 resolved 与页面「成功修复」同一口径（/api/dashboard）",
      _h["resolved"] == _dash["counts"]["successful_repairs"],
      "agents=%r dashboard=%r" % (_h["resolved"], _dash["counts"]["successful_repairs"]))
_agsrc = open(os.path.join(CODE_ROOT, "serve.py"), encoding="utf-8").read()
_agfn = _agsrc[_agsrc.find("def _agent_history("):_agsrc.find("def _agents_payload(")]
check("V16 三个指标都不许再被 except Exception: pass 静默吞掉",
      _agfn.count("except Exception") == 0 and "os.path.dirname(os.path.abspath(__file__))" not in _agfn,
      "except 出现 %d 次；把代码目录当数据根=%s"
      % (_agfn.count("except Exception"),
         "os.path.dirname(os.path.abspath(__file__))" in _agfn))

print("\n" + "=" * 78)
print("护栏")
print("=" * 78)

check("H1 真实 ~/.codex/hooks.json 与 ~/.claude/settings.json 全程未变",
      (sha(REAL_CODEX), sha(REAL_CLAUDE)) == BEFORE,
      "before=%r after=%r" % (tuple(str(x)[:8] for x in BEFORE),
                              (str(sha(REAL_CODEX))[:8], str(sha(REAL_CLAUDE))[:8])))
_changed = subprocess.run(["git", "-C", CODE_ROOT, "diff", "--name-only", "HEAD", "--",
                           "core/", "data/"], capture_output=True, text=True).stdout.strip()
# M9 收尾：Agent 标签落在 core/store/repositories/events.py（**存储层**）——
# 这是允许的唯一例外。判定层与种子数据必须继续**逐字节零改动**。
_FROZEN = ("core/pipeline.py", "core/decision.py", "core/trust.py", "core/verifier.py",
           "core/matcher.py", "core/store/schema.py")
_hit = [ln.strip() for ln in _changed.splitlines() if ln.strip()]
_frozen_hit = [f for f in _FROZEN if f in _hit]
if any(l.startswith("data/") for l in _hit):
    _frozen_hit.append("data/")
_stray_core = [l for l in _hit if l.startswith("core/")
               and l != "core/store/repositories/events.py"]
check("H2 判定层与种子 data/ 未被触碰（git 层面；存储层打标签是唯一例外）",
      not _frozen_hit and not _stray_core,
      "冻结命中=%r 其它core=%r" % (_frozen_hit, _stray_core))
_js = serve.PAGE_HTML.split("<script>", 1)[1].split("</script>", 1)[0]
_inline = [t for t in ('onclick="editLocal(', "onclick='editLocal(") if t in _js]
check("H3 页面没有把值拼进内联 JS 字符串（data-* 委托）", not _inline, "命中=%r" % (_inline,))
check("H4 Agent 写入只经由 adapters.installer（Web 不自己改配置）",
      "json.dump" not in _ag_part and "from adapters import installer" in _srv_src,
      "片段里出现了直接写配置的迹象" if "json.dump" in _ag_part else "")
check("H5 历史口径如实标注（scope=global + 明确说明共享数据根）",
      _h.get("scope") == "global" and "共享" in str(_h.get("note", "")),
      "实得=%r" % ({k: _h.get(k) for k in ("scope", "note")},))
check("H5b 历史按来源标签分类（by_agent；历史无标签归 unknown，不假装知道）",
      isinstance(_h.get("by_agent"), dict) and "unknown" in _h["by_agent"],
      "实得=%r" % (_h.get("by_agent"),))

SRV.shutdown()
SRV.server_close()
shutil.rmtree(HOME, ignore_errors=True)
shutil.rmtree(DATA, ignore_errors=True)
os.environ.pop("RESOLUTION_ROOT", None)

n_pass = sum(1 for _, c_, _ in results if c_)
_fc = [n for n, ok, _ in results if not ok and not n.startswith("H")]
_fh = [n for n, ok, _ in results if not ok and n.startswith("H")]
print("\n契约未通过：%s" % (_fc or "无"))
print("护栏未通过：%s" % (_fh or "无"))
print(f"\n===== {n_pass}/{len(results)} PASS =====")
sys.exit(0 if n_pass == len(results) else 1)
