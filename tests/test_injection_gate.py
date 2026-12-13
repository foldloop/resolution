#!/usr/bin/env python3
"""Step 5D-R4 接线测试：把 5D 的 `context_verdict` 接入现有两条注入路径。

覆盖 J1–J14：
  J1  闸门放行：`context_verdict == INJECT`（高置信首败）→ 照常注入
  J2  闸门抑制：`DISPLAY`（ambiguous/low 首败）→ 不注入，且不产生任何 stdout
  J3  闸门抑制：`DISPLAY`（diagnosed/medium 首败）→ 不注入
  J4  闸门在「重复」路径放行：低置信类靠 history≥1 升到 INJECT → 注入历史块
  J5  抑制不影响记录：仍写 first_seen 行、仍 upsert failures（计数照增）
  J6  record-only：即使 INJECT 也绝不注入
  J7  注入内容零改动：放行时 additionalContext 与 `build_injection` 直算结果逐字节一致
  J8  fail-open：pipeline 内部抛错（pres=None）→ 仍注入
  J9  fail-open：结果取不到 context_verdict（decision=None）→ 仍注入
  J10 闸门在 mapping 形态的结论上也生效（duck-typing）
  J11 **AUTO_FIX 必须继续允许注入**：`repair_verdict == ALLOW` ∧ `decision == AUTO_FIX`
      ∧ `context_verdict == INJECT` → 注入不得被拦
      （防止误用 `decision == "INJECT"` 当闸门 —— 那样 AUTO_FIX 档会被错杀）
  J12 fail-open 值域：只有明确 DISPLAY / SILENT 才抑制；None / 未知值 / 非法值一律放行
  J13 首败与重复共用同一份 **pre-upsert** 快照（注入里的"此前出现次数"与闸门所见的 history 一致）
  J14 预算与去重机制未被改动（≤3200 字符保守界；同 session 同经验仍只注入一次）

核心手段：J1–J7 走**独立子进程**驱动真 Hook（隔离 RESOLUTION_ROOT）；
J8–J13 在进程内把 `pipeline.advance_from_hook` 打桩成受控返回值。
"""

import importlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
from contextlib import redirect_stdout

HERE = os.path.dirname(os.path.abspath(__file__))
CODE_ROOT = os.path.abspath(os.path.join(HERE, ".."))
sys.path.insert(0, CODE_ROOT)

from core.fingerprint import analyze  # noqa: E402
from core.diagnosis import diagnose  # noqa: E402
from core.decision import decide  # noqa: E402
from core.experience import TYPE_TO_CATEGORY  # noqa: E402
from core.inject import build_injection  # noqa: E402
from core.pipeline import PipelineResult  # noqa: E402

results = []


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f"  | {detail}" if detail and not ok else ""))


TMPDIRS = []


def _mkdir(prefix="rslv-j-"):
    d = tempfile.mkdtemp(prefix=prefix)
    TMPDIRS.append(d)
    return d


def _fresh_root():
    """隔离数据根：带真实 builtin 经验 + 空 local。"""
    root = _mkdir()
    for sub in ("data/experiences", "data/failures", "data/events", "runtime"):
        os.makedirs(os.path.join(root, sub), exist_ok=True)
    shutil.copy(os.path.join(CODE_ROOT, "data", "experiences", "builtin.jsonl"),
                os.path.join(root, "data", "experiences", "builtin.jsonl"))
    open(os.path.join(root, "data", "experiences", "local.jsonl"), "w").close()
    return root


# ---------------------------------------------------------------------------
# 语料：各类别的真实错误输出格式
# ---------------------------------------------------------------------------

C = "\u65e0\u6cd5\u5c06\u201cX\u201d\u9879\u8bc6\u522b\u4e3a cmdlet\u3002"
CASES = {
    # diagnosed/high → 轴1 C7 → INJECT
    "cmd_not_found": ("foo-abc",
                      "foo-abc : " + C + "\n"
                      "+ CategoryInfo          : ObjectNotFound: (foo-abc:String) [], "
                      "CommandNotFoundException\n"
                      "+ FullyQualifiedErrorId : CommandNotFoundException\n"),
    # ambiguous/low → 轴1 C8（首现）→ DISPLAY
    "port_in_use": ("node server.js",
                    "Error: listen EADDRINUSE: address already in use :::3000\n"
                    "    at Server.setupListenHandle [as _listen2] (node:net:1940:16)\n"),
    # diagnosed/medium → 轴1 C8（首现）→ DISPLAY
    "npm_404": ("npm run build",
                "npm ERR! code E404\n"
                "npm ERR! 404 Not Found - GET https://registry.npmjs.org/express - Not found\n"),
}


def make_event(root, case, session):
    cmd, resp = CASES[case]
    return {
        "session_id": session, "turn_id": "t1", "tool_use_id": f"u-{case}",
        "transcript_path": os.path.join(root, "rollout.jsonl"),
        "cwd": root, "hook_event_name": "PostToolUse", "model": "gpt-5.6-sol",
        "permission_mode": "bypassPermissions", "tool_name": "Bash",
        "tool_input": {"command": cmd}, "tool_response": resp,
    }


def run_hook(root, event, mode="inject"):
    env = {**os.environ, "RESOLUTION_ROOT": root, "PYTHONDONTWRITEBYTECODE": "1"}
    p = subprocess.run(
        [sys.executable, os.path.join(CODE_ROOT, "adapters", "codex", "hook.py"), mode],
        input=json.dumps(event), capture_output=True, text=True,
        encoding="utf-8", errors="replace", env=env, cwd=CODE_ROOT, timeout=180)
    return p.returncode, (p.stdout or "")


def ctx_of(out):
    try:
        return json.loads(out)["hookSpecificOutput"]["additionalContext"]
    except Exception:
        return ""


def log_lines(root):
    p = os.path.join(root, "runtime", "hook.log")
    if not os.path.isfile(p):
        return []
    with open(p, encoding="utf-8", errors="replace") as fh:
        return [json.loads(x) for x in fh if x.strip()]


def expected_verdicts(case, history_count):
    """同一输入下 5D 的两轴结论（与 Hook 内部同源计算）。"""
    inf = analyze("Bash", {"command": CASES[case][0]}, CASES[case][1])
    ft = inf["inference"].get("failure_type")
    hist = None if history_count == 0 else {"count": history_count,
                                            "first_seen": "x", "last_seen": "y"}
    diag = diagnose(inf, context=None, history=hist)
    exp = _builtin_exp(ft)
    dec = decide(diag, experience=exp)
    return inf, diag, exp, dec


_BUILTIN = None


def _builtin_exp(failure_type):
    """按 category 取 builtin 经验（与 store.matcher.match_one 同语义）。"""
    global _BUILTIN
    if _BUILTIN is None:
        _BUILTIN = []
        with open(os.path.join(CODE_ROOT, "data", "experiences", "builtin.jsonl"),
                  encoding="utf-8") as fh:
            for line in fh:
                if line.strip():
                    _BUILTIN.append(json.loads(line))
    cat = TYPE_TO_CATEGORY.get(failure_type)
    for e in _BUILTIN:
        if e.get("category") == cat:
            return e
    return None


# ---------------------------------------------------------------------------
# J1–J7：子进程驱动真 Hook
# ---------------------------------------------------------------------------

# J1 放行
_r = _fresh_root()
_inf1, _d1, _e1, _dec1 = expected_verdicts("cmd_not_found", 0)
_rc1, _out1 = run_hook(_r, make_event(_r, "cmd_not_found", "j1"))
_c1 = ctx_of(_out1)
check("J1 轴1 == INJECT（高置信首败）→ 闸门放行，照常注入经验",
      _dec1.context_verdict == "INJECT" and _rc1 == 0 and bool(_c1) and "经验" in _c1,
      f"verdict={_dec1.context_verdict} rc={_rc1} 注入长度={len(_c1)}")

# J2 抑制（ambiguous/low 首败）
_r2 = _fresh_root()
_inf2, _d2, _e2, _dec2 = expected_verdicts("port_in_use", 0)
_rc2, _out2 = run_hook(_r2, make_event(_r2, "port_in_use", "j2"))
_l2 = [x for x in log_lines(_r2) if x.get("kind") == "first_seen"]
check("J2 轴1 == DISPLAY（ambiguous/low 首败）→ 闸门抑制，无任何 stdout",
      _dec2.context_verdict == "DISPLAY" and _rc2 == 0 and _out2.strip() == "",
      f"verdict={_dec2.context_verdict} rc={_rc2} stdout={_out2[:80]!r}")
check("J2b 被抑制时 hook.log 记下 injection_allowed=False（可审计）",
      len(_l2) == 1 and _l2[0].get("injection_allowed") is False
      and _l2[0].get("exp_injected") is False,
      f"{_l2[0] if _l2 else 'n/a'}")

# J3 抑制（diagnosed/medium 首败）
_r3 = _fresh_root()
_inf3, _d3, _e3, _dec3 = expected_verdicts("npm_404", 0)
_rc3, _out3 = run_hook(_r3, make_event(_r3, "npm_404", "j3"))
check("J3 轴1 == DISPLAY（diagnosed/medium 首败）→ 闸门抑制，无任何 stdout",
      _dec3.context_verdict == "DISPLAY" and _rc3 == 0 and _out3.strip() == "",
      f"verdict={_dec3.context_verdict} rc={_rc3} stdout={_out3[:80]!r}")

# J4 重复路径放行（低置信类靠 history≥1 升到 INJECT）
_r4 = _fresh_root()
_, _d4a, _, _dec4a = expected_verdicts("port_in_use", 0)
_, _d4b, _, _dec4b = expected_verdicts("port_in_use", 1)
_rc4a, _out4a = run_hook(_r4, make_event(_r4, "port_in_use", "j4"))
_rc4b, _out4b = run_hook(_r4, make_event(_r4, "port_in_use", "j4"))
_c4b = ctx_of(_out4b)
check("J4 首败被抑制、同 session 重复（history≥1 → INJECT）→ 闸门放行并注入历史块",
      _dec4a.context_verdict == "DISPLAY" and _dec4b.context_verdict == "INJECT"
      and _out4a.strip() == "" and "历史证据" in _c4b,
      f"首现={_dec4a.context_verdict} 再现={_dec4b.context_verdict} "
      f"首败stdout={_out4a[:60]!r} 重复含历史={'历史证据' in _c4b}")

# J5 抑制不影响记录
_l5 = log_lines(_r4)
_k5 = [x.get("kind") for x in _l5 if x.get("kind") in ("first_seen", "repeat_hit")]
check("J5 闸门抑制不影响记录：first_seen / repeat_hit 行照常写，failures 计数照增",
      _k5 == ["first_seen", "repeat_hit"]
      and [x.get("count") for x in _l5 if x.get("kind") in ("first_seen", "repeat_hit")] == [1, 2],
      f"kinds={_k5}")

# J6 record-only
_r6 = _fresh_root()
_rc6, _out6 = run_hook(_r6, make_event(_r6, "cmd_not_found", "j6"), mode="record-only")
_, _, _, _dec6 = expected_verdicts("cmd_not_found", 0)
check("J6 record-only：即使轴1 == INJECT 也绝不注入",
      _dec6.context_verdict == "INJECT" and _rc6 == 0 and _out6.strip() == "")

# J7 注入内容零改动
_r7 = _fresh_root()
_rc7, _out7 = run_hook(_r7, make_event(_r7, "cmd_not_found", "j7"))
_c7 = ctx_of(_out7)
_want7 = build_injection(None, _inf1["inference"]["fingerprint"], _e1)
check("J7 放行时 additionalContext 与 build_injection 直算结果逐字节一致（内容/预算未被改动）",
      _c7 == _want7 and bool(_want7),
      f"len(实际)={len(_c7)} len(期望)={len(_want7)}")

# ---------------------------------------------------------------------------
# J8–J13：进程内打桩 pipeline
# ---------------------------------------------------------------------------

HOOK_ROOT = _fresh_root()
os.environ["RESOLUTION_ROOT"] = HOOK_ROOT        # 必须在 import hook 之前设置
_hook = importlib.import_module("adapters.codex.hook")
# V2-C2：推进链路归 `adapters/wiring.py` 调用（hook.py 只剩通道）⇒ 打桩要打在接线层上。
_wiring = importlib.import_module("adapters.wiring")
_ORIG_ADVANCE = _wiring.pipeline.advance_from_hook


def _drive(event, mode="inject"):
    """在进程内跑一次 hook.main()，返回 (rc, stdout)。"""
    global _hook
    buf = io.StringIO()
    rc = None
    prev_stdin = sys.stdin
    try:
        sys.stdin = io.StringIO(json.dumps(event, ensure_ascii=False))
        with redirect_stdout(buf):
            rc = _hook.main()
    finally:
        sys.stdin = prev_stdin
        _wiring.pipeline.advance_from_hook = _ORIG_ADVANCE
    return rc, buf.getvalue()


def _patch(value=None, boom=False):
    if boom:
        def _raise(*a, **k):
            raise RuntimeError("injected pipeline failure")
        _wiring.pipeline.advance_from_hook = _raise
    else:
        _wiring.pipeline.advance_from_hook = lambda *a, **k: value


def _reset_root(root):
    for sub in ("data/failures", "runtime"):
        shutil.rmtree(os.path.join(root, sub), ignore_errors=True)
        os.makedirs(os.path.join(root, sub), exist_ok=True)


# J8 fail-open：pipeline 抛错
_reset_root(HOOK_ROOT)
_patch(boom=True)
_rc8, _out8 = _drive(make_event(HOOK_ROOT, "cmd_not_found", "j8"))
check("J8 fail-open：pipeline 内部抛错（pres=None）→ 仍注入、仍 exit 0",
      _rc8 == 0 and bool(ctx_of(_out8)),
      f"rc={_rc8} 注入={'additionalContext' in _out8}")

# J9 fail-open：取不到 context_verdict
_reset_root(HOOK_ROOT)
_patch(PipelineResult(stage="decision", stopped_reason="DECISION_INJECT", decision=None))
_rc9, _out9 = _drive(make_event(HOOK_ROOT, "port_in_use", "j9"))
check("J9 fail-open：结论对象取不到 context_verdict（decision=None）→ 仍注入",
      _rc9 == 0 and bool(ctx_of(_out9)),
      f"rc={_rc9} 注入={'additionalContext' in _out9}")

# J10 闸门在 mapping 形态上生效
_reset_root(HOOK_ROOT)
_patch(PipelineResult(stage="decision", stopped_reason="DECISION_SUGGEST",
                      decision={"context_verdict": "DISPLAY"}))
_rc10, _out10 = _drive(make_event(HOOK_ROOT, "cmd_not_found", "j10"))
check("J10 闸门对 mapping 形态的结论同样生效（DISPLAY → 抑制）",
      _rc10 == 0 and _out10.strip() == "", f"rc={_rc10} stdout={_out10[:80]!r}")

# J11 AUTO_FIX 必须继续允许注入
_reset_root(HOOK_ROOT)
_py_fail = ("Traceback (most recent call last):\n  File \"app.py\", line 1, in <module>\n"
            "    import requests\nModuleNotFoundError: No module named 'requests'\n")
_diag11 = diagnose(analyze("Bash", {"command": "python app.py"}, _py_fail), context=None)
_exp11 = {"id": "local-fix", "source": "local", "category": "dependency",
          "repair_policy": {"mode": "auto_fix_candidate", "required_preconditions": ["pip 可用"]}}
_dec11 = decide(_diag11, experience=_exp11)
_patch(PipelineResult(stage="repair_plan", stopped_reason="HUMAN_CONFIRMATION_REQUIRED",
                      diagnosis=_diag11, decision=_dec11))
_rc11, _out11 = _drive(make_event(HOOK_ROOT, "cmd_not_found", "j11"))
check("J11 AUTO_FIX 档不得被闸门错杀：repair_verdict=ALLOW ∧ decision=AUTO_FIX ∧ "
      "context_verdict=INJECT → 仍注入（证明判据是 context_verdict 而非 decision=='INJECT'）",
      _dec11.repair_verdict == "ALLOW" and _dec11.decision == "AUTO_FIX"
      and _dec11.context_verdict == "INJECT"
      and _rc11 == 0 and bool(ctx_of(_out11)),
      f"repair={_dec11.repair_verdict} decision={_dec11.decision} "
      f"context={_dec11.context_verdict} 注入={'additionalContext' in _out11}")

# J12 fail-open 值域
_reset_root(HOOK_ROOT)
_blocked, _allowed = [], []
for _v in ("DISPLAY", "SILENT"):
    _reset_root(HOOK_ROOT)
    _patch(PipelineResult(stage="decision", stopped_reason="DECISION_SUGGEST",
                          decision={"context_verdict": _v}))
    _rc, _o = _drive(make_event(HOOK_ROOT, "cmd_not_found", f"j12-{_v}"))
    _blocked.append((_v, _o.strip() == ""))
for _v in ("INJECT", None, "X_UNKNOWN", "", 123):
    _reset_root(HOOK_ROOT)
    _patch(PipelineResult(stage="decision", stopped_reason="DECISION_INJECT",
                          decision={"context_verdict": _v}))
    _rc, _o = _drive(make_event(HOOK_ROOT, "cmd_not_found", f"j12-{_v}"))
    _allowed.append((_v, bool(ctx_of(_o))))
check("J12 fail-open 值域：只有明确 DISPLAY/SILENT 抑制；INJECT / None / 未知值 / 非法值一律放行",
      all(b[1] for b in _blocked) and all(a[1] for a in _allowed),
      f"抑制组={_blocked} 放行组={_allowed}")

# J13 首败与重复共用同一份 pre-upsert 快照
_r13 = _fresh_root()
_, _, _, _dec13a = expected_verdicts("port_in_use", 0)
_rc13a, _out13a = run_hook(_r13, make_event(_r13, "port_in_use", "j13"))
_rc13b, _out13b = run_hook(_r13, make_event(_r13, "port_in_use", "j13"))
_c13b = ctx_of(_out13b)
_l13 = [x for x in log_lines(_r13) if x.get("kind") == "repeat_hit"]
check("J13 重复注入用的是 pre-upsert 快照：注入注明「此前出现次数: 1」，而落库计数已为 2",
      "此前出现次数: 1" in _c13b and len(_l13) == 1 and _l13[0].get("count") == 2
      and _l13[0].get("injection_allowed") is True,
      f"含快照计数={'此前出现次数: 1' in _c13b} 落库count="
      f"{_l13[0].get('count') if _l13 else 'n/a'}")

# J14 预算与去重未变
_r14 = _fresh_root()
_rc14a, _out14a = run_hook(_r14, make_event(_r14, "cmd_not_found", "j14"))
_rc14b, _out14b = run_hook(_r14, make_event(_r14, "cmd_not_found", "j14"))
_c14a, _c14b = ctx_of(_out14a), ctx_of(_out14b)
# 同 session 内换一个指纹但命中同一类别经验 → 经验段被 dedup 抑制，且首败路径无历史块 → 无注入
_ev14 = dict(make_event(_r14, "cmd_not_found", "j14"))
_ev14["tool_input"] = {"command": "foo-other"}
_ev14["tool_response"] = CASES["cmd_not_found"][1].replace("foo-abc", "foo-other")
_rc14c, _out14c = run_hook(_r14, _ev14)
_c14c = ctx_of(_out14c)
_l14c = [x for x in log_lines(_r14) if x.get("kind") == "first_seen"]
check("J14 预算与去重机制未被改动：注入 ≤3200 字符；同 session 同经验仍只注入一次"
      "（第二个指纹命中同一经验 → dedup 抑制，首败路径无历史块 → 完全无注入）",
      all(len(x) <= 3200 for x in (_c14a, _c14b, _c14c))
      and "经验" in _c14a and "历史证据" in _c14b
      and _out14c.strip() == "" and "经验" not in _c14b
      and len(_l14c) == 2 and _l14c[1].get("exp_injected") is False,
      f"长度={[len(_c14a), len(_c14b), len(_c14c)]} "
      f"三次含经验={'经验' in _c14a},{'经验' in _c14b},{'经验' in _c14c} "
      f"第三次stdout={_out14c[:60]!r}")

# ---------------------------------------------------------------------------
n_pass = sum(1 for _, ok, _ in results if ok)
print(f"\n===== {n_pass}/{len(results)} PASS =====")
sys.exit(0 if n_pass == len(results) else 1)
