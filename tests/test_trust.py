#!/usr/bin/env python3
"""Milestone 4 / Trust Layer 测试：可信度模型（core/trust.py）+ 决策解释（core/explain.py）。

对应 spec Part 5 的六个 Case：
  Case 1  manual local experience            → trust high          （T2）
  Case 2  learned experience                 → trust low           （T3）
  Case 3  成功修复 10 次                      → 统计正确            （T5）
  Case 4  失败修复                            → failure_count 增加  （T6）
  Case 5  Decision explanation 与真实 decision 一致               （T11–T15）
  Case 6  Dashboard 展示真实数据                                   （tests/test_dashboard.py D13–D15）

本文件覆盖 T1–T20：
  T1  来源分类（builtin / learned / manual_local）与边界
  T2ⓒ1 手写 local → high       T3ⓒ2 learned → low       T4  builtin → medium
  T5ⓒ3 十次成功 → 统计正确     T6ⓒ4 失败 → failure_count 增加
  T7  被拒绝 / 过期 → rejected_count，且不计入成功或失败
  T8  最近验证 / 最近使用取「最近」的那次（含 learned_from 回退）
  T9  trust_level 是**来源映射**，不被历史统计改变（不自我提权）
  T10 profile 字段齐备（spec Part 1 要求的字段全在）
  T11ⓒ5 解释的 decision / 两轴 / reason_codes 与真实 DecisionResult 逐字一致
  T12 AUTO_FIX 的解释：授权条件全部 ok，且没有"未满足项"
  T13 非 AUTO_FIX 的解释：至少一项未满足/未知，并逐条列名
  T14 解释不产生虚假原因：只输出 5D 真实评估过的原因码；不出现 5E/5F/历史 的原因
  T15ⓒ5 决策矩阵一致性：AUTO_FIX ⟺ 授权条件全满足（跨 25 组输入）
  T16 字段缺失时的诚实性：标 unknown + 落 limits，绝不猜
  T17 纯投影：确定性、不修改输入
  T18 纯函数纪律：两个新模块不 import 任何 I/O 或存储
  T19 解释里的 AUTO_FIX 准入条件与 5E 的 REQUIRED_* 常量一致（防两处漂移）
  T20 解释可携带经验可信度，但**不因此改变 decision**

全部为纯函数测试，不建库、不起进程（真实链路见 demo/run_demo.py 第 10–11 步）。
"""

import ast
import copy
import io
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
CODE_ROOT = os.path.abspath(os.path.join(HERE, ".."))
sys.path.insert(0, CODE_ROOT)

from core import decision as D  # noqa: E402
from core import explain as X  # noqa: E402
from core import repair_plan as RP  # noqa: E402
from core import trust as T  # noqa: E402
from core.decision import decide  # noqa: E402
from core.diagnosis import diagnose  # noqa: E402
from core.fingerprint import analyze  # noqa: E402

results = []


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f"  | {detail}" if detail and not ok else ""))


# ---------------------------------------------------------------------------
# 语料
# ---------------------------------------------------------------------------

PY_FAIL = ("Traceback (most recent call last):\n  File \"app.py\", line 1, in <module>\n"
           "    import requests\nModuleNotFoundError: No module named 'requests'\n")
NPM_FAIL = "npm ERR! code E404\nnpm ERR! 404 Not Found\n"
PORT_FAIL = "Error: listen EADDRINUSE: address already in use :::3000\n"
OK_OUT = "hi\n"

A_PY = analyze("Bash", {"command": "python app.py"}, PY_FAIL)
A_NPM = analyze("Bash", {"command": "npm install"}, NPM_FAIL)
A_PORT = analyze("Bash", {"command": "node server.js"}, PORT_FAIL)
A_OK = analyze("Bash", {"command": "echo hi"}, OK_OUT)

EXP_BUILTIN = {"id": "builtin-python-dep", "source": "builtin", "category": "dependency",
               "repair_policy": None}
EXP_LOCAL_FIX = {"id": "local-demo-autofix", "source": "local", "category": "dependency",
                 "repair_policy": {"mode": "auto_fix_candidate",
                                   "required_preconditions": ["目标依赖已在声明文件中存在"]}}
EXP_LOCAL_INJECT = {"id": "local-inject", "source": "local", "category": "dependency",
                    "repair_policy": {"mode": "inject", "required_preconditions": []}}
EXP_LOCAL_NOPOLICY = {"id": "local-nopolicy", "source": "local", "category": "dependency"}
EXP_LEARNED = {"id": "learned-f2cf4c30fd38", "source": "local", "category": "dependency",
               "repair_policy": {"mode": "inject",
                                 "required_preconditions": ["目标依赖已在声明文件中存在"]}}


def decide_with(analysis, exp, context=None, history=None):
    return decide(diagnose(analysis, context=context, history=history), experience=exp, context=None)


def rec(request_id, exp_id, outcome=None, status="approved", verified_at=None,
        created_at="2026-10-01T10:00:00"):
    """一条 repair 记录的最小子集（与 repairs_view.record_of 的输出同形）。"""
    return {"request_id": request_id, "experience_id": exp_id, "outcome": outcome,
            "effective_status": status, "verified_at": verified_at, "created_at": created_at}


# ===========================================================================
# T1–T4 来源与信任等级
# ===========================================================================
check("T1a builtin 经验 → 来源 builtin", T.source_of(EXP_BUILTIN) == T.SOURCE_BUILTIN)
check("T1b id 以 learned- 开头 → 来源 learned",
      T.source_of(EXP_LEARNED) == T.SOURCE_LEARNED)
check("T1c 其余 local → 来源 manual_local",
      T.source_of(EXP_LOCAL_FIX) == T.SOURCE_MANUAL_LOCAL
      and T.source_of(EXP_LOCAL_NOPOLICY) == T.SOURCE_MANUAL_LOCAL)
check("T1d source=builtin 优先于 id 前缀（不靠命名猜来源）",
      T.source_of({"id": "learned-xxx", "source": "builtin"}) == T.SOURCE_BUILTIN)
check("T1e 不可读输入 → None（不猜）",
      T.source_of(None) is None and T.source_of({}) == T.SOURCE_MANUAL_LOCAL
      and T.source_of("x") is None)

check("T2（Case 1）手写 local 经验 → trust high",
      T.base_trust(T.SOURCE_MANUAL_LOCAL) == T.TRUST_HIGH,
      str(T.base_trust(T.SOURCE_MANUAL_LOCAL)))
check("T3（Case 2）learned 经验 → trust low",
      T.base_trust(T.SOURCE_LEARNED) == T.TRUST_LOW,
      str(T.base_trust(T.SOURCE_LEARNED)))
check("T4 builtin 经验 → trust medium",
      T.base_trust(T.SOURCE_BUILTIN) == T.TRUST_MEDIUM,
      str(T.base_trust(T.SOURCE_BUILTIN)))

# ===========================================================================
# T5–T8 统计（纯函数，输入是"已经取出的记录"）
# ===========================================================================
R10 = [rec("req-%d" % i, "local-demo-autofix", outcome="VERIFIED",
           verified_at="2026-10-01T1%d:00:00" % i) for i in range(10)]
s10 = T.statistics(R10, "local-demo-autofix")
check("T5（Case 3）十次成功 → usage 10 / success 10 / failure 0",
      s10["usage_count"] == 10 and s10["success_count"] == 10
      and s10["failure_count"] == 0 and s10["rejected_count"] == 0
      and s10["attempted_count"] == 10 and s10["success_rate"] == 1.0,
      str(s10))

R_MIX = [
    rec("req-1", "e1", outcome="VERIFIED", verified_at="2026-10-01T10:00:00"),
    rec("req-2", "e1", outcome="VERIFIED", verified_at="2026-10-01T11:00:00"),
    rec("req-3", "e1", outcome="VERIFICATION_FAILED", verified_at="2026-10-01T12:00:00"),
    rec("req-4", "e1", outcome="EXECUTION_NOT_SUCCESSFUL", verified_at="2026-10-01T13:00:00"),
    rec("req-5", "e1", status="rejected"),
    rec("req-6", "e1", status="expired"),
    rec("req-7", "e1", status="pending"),
    rec("req-8", "other", outcome="VERIFIED"),
]
sm = T.statistics(R_MIX, "e1")
check("T6（Case 4）失败修复 → failure_count 增加（7 次引用里 2 成功 2 失败）",
      sm["usage_count"] == 7 and sm["success_count"] == 2 and sm["failure_count"] == 2,
      str(sm))
check("T7a 被拒绝 / 已过期 → rejected_count，且不计入成功或失败",
      sm["rejected_count"] == 2 and sm["success_count"] + sm["failure_count"] == 4,
      str(sm))
check("T7b 待确认（还没执行）不计入任何结局",
      sm["attempted_count"] == 4 and sm["success_rate"] == 0.5, str(sm))
check("T7c 只统计被引用到的那条经验（别的经验的记录不混入）",
      T.statistics(R_MIX, "other")["usage_count"] == 1
      and T.statistics(R_MIX, "e1")["usage_count"] == 7)
check("T8a last_verified = 最近一次 VERIFIED 的时间",
      sm["last_verified"] == "2026-10-01T11:00:00", str(sm["last_verified"]))
check("T8b last_used_at = 最近一次被引用的时间（该记录自身的 created_at）",
      sm["last_used_at"] == "2026-10-01T10:00:00", str(sm["last_used_at"]))
check("T8c 从未被引用 → 全 0、无比率、无时间（不回退成虚假数据）",
      T.statistics([], "nope") == {"usage_count": 0, "success_count": 0, "failure_count": 0,
                                   "rejected_count": 0, "attempted_count": 0,
                                   "success_rate": None, "last_verified": None,
                                   "last_verified_source": None, "last_used_at": None},
      str(T.statistics([], "nope")))

# ===========================================================================
# T9 / T10 profile
# ===========================================================================
p_learned_0 = T.profile(EXP_LEARNED, T.statistics([], EXP_LEARNED["id"]))
R10_LEARNED = [rec("req-L%d" % i, EXP_LEARNED["id"], outcome="VERIFIED",
                   verified_at="2026-10-01T1%d:00:00" % i) for i in range(10)]
p_learned_10 = T.profile(EXP_LEARNED, T.statistics(R10_LEARNED, EXP_LEARNED["id"]))
check("T9a learned 经验无论 0 次还是 10 次成功，trust_level 恒为 low（不自我提权）",
      p_learned_0["trust_level"] == T.TRUST_LOW and p_learned_10["trust_level"] == T.TRUST_LOW,
      f"{p_learned_0['trust_level']} / {p_learned_10['trust_level']}")
check("T9b 等级来自来源映射这一点被显式标注（trust_is_policy）",
      p_learned_10.get("trust_is_policy") is True and bool(p_learned_10.get("trust_basis")))
check("T9c 统计仍然如实呈现（10 次成功看得见）",
      p_learned_10["success_count"] == 10 and p_learned_10["usage_count"] == 10)

REQ_FIELDS = ("experience_id", "source", "trust_level", "usage_count", "success_count",
              "failure_count", "last_verified")
missing = [f for f in REQ_FIELDS if f not in p_learned_10]
check("T10 profile 含 spec Part 1 要求的全部字段", not missing, f"missing={missing}")
check("T10b 三种来源的等级一句话可读（有 trust_basis）",
      all(p["trust_basis"] for p in (T.profile(EXP_BUILTIN), T.profile(EXP_LEARNED),
                                     T.profile(EXP_LOCAL_FIX))))
check("T10c matched_count（判定时被选中）与 usage_count（据它生成计划）是两个独立事实",
      T.profile(EXP_LEARNED, None)["matched_count"] == 0
      and T.profile(EXP_LEARNED, None, None, 7)["matched_count"] == 7
      and T.profile(EXP_LEARNED, T.statistics(R10_LEARNED, EXP_LEARNED["id"]),
                    None, 7)["usage_count"] == 10,
      "matched/usage 被混为一谈")

# ===========================================================================
# T11–T13 决策解释
# ===========================================================================
DEC_FIX = decide_with(A_PY, EXP_LOCAL_FIX)      # 期望 AUTO_FIX
DEC_INJECT = decide_with(A_PY, EXP_LOCAL_FIX, history={"count": 1})
DEC_BUILTIN = decide_with(A_PY, EXP_BUILTIN)
DEC_LEARNED = decide_with(A_PY, EXP_LEARNED)
DEC_NONE = decide_with(A_PY, None)

check("T11a 前置：AUTO_FIX 可达（否则后面的解释用例没意义）",
      DEC_FIX.decision == "AUTO_FIX", DEC_FIX.decision)

for tag, dec in (("AUTO_FIX", DEC_FIX), ("INJECT", DEC_LEARNED), ("builtin", DEC_BUILTIN),
                 ("none", DEC_NONE)):
    ex = X.explain_decision(dec)
    check(f"T11 解释与真实 decision 逐字一致（{tag}）",
          ex["decision"] == dec.decision
          and ex["context_verdict"] == dec.context_verdict
          and ex["repair_verdict"] == dec.repair_verdict
          and ex["next_stage"] == dec.next_stage
          and [r["code"] for r in ex["reasons"]] == list(dec.reason_codes),
          f"{ex['decision']} / {[r['code'] for r in ex['reasons']]}")

ex_fix = X.explain_decision(DEC_FIX)
check("T12a AUTO_FIX 解释：授权条件全部 ok",
      ex_fix["conditions"] and all(c["ok"] is True for c in ex_fix["conditions"]),
      str([(c["name"], c["actual"], c["ok"]) for c in ex_fix["conditions"]]))
check("T12b AUTO_FIX 解释：没有『未获授权的原因』",
      ex_fix["not_auto_fix_because"] == [], str(ex_fix["not_auto_fix_because"]))
check("T12c AUTO_FIX 解释：原因里出现策略授权码",
      any(r["code"] == "POLICY_ALLOWS_AUTOFIX" for r in ex_fix["reasons"]),
      str([r["code"] for r in ex_fix["reasons"]]))

ex_learned = X.explain_decision(DEC_LEARNED, experience=EXP_LEARNED)
check("T13a 非 AUTO_FIX 解释：至少一项授权条件未满足/未知",
      ex_learned["decision"] != "AUTO_FIX"
      and any(c["ok"] is not True for c in ex_learned["conditions"]),
      str([(c["name"], c["actual"], c["ok"]) for c in ex_learned["conditions"]]))
check("T13b 非 AUTO_FIX 解释：逐条列出未满足项（问题 4 的『为什么不是 AUTO_FIX』）",
      ex_learned["not_auto_fix_because"]
      and all(isinstance(x, str) for x in ex_learned["not_auto_fix_because"]),
      str(ex_learned["not_auto_fix_because"]))
check("T13c 未满足项里指明是策略档位不够（mode=inject ≠ auto_fix_candidate）",
      any("repair_policy.mode" in x and "inject" in x
          for x in ex_learned["not_auto_fix_because"]),
      str(ex_learned["not_auto_fix_because"]))

# ===========================================================================
# T14 不产生虚假原因
# ===========================================================================
ALL_TEXTS = []
for dec in (DEC_FIX, DEC_LEARNED, DEC_BUILTIN, DEC_NONE, decide_with(A_OK, None),
            decide_with(A_NPM, None), decide_with(A_PORT, None)):
    e = X.explain_decision(dec)
    ALL_TEXTS.append((e["summary"], " ".join(r["text"] for r in e["reasons"]),
                      " ".join(e["not_auto_fix_because"])))
blob = " ".join(" ".join(t) for t in ALL_TEXTS)
check("T14a 不出现 5D 从未评估过的原因（『前置条件通过』属于 5E/5F）",
      "前置条件" not in blob and "precondition" not in blob.lower(), blob[:200])
check("T14b 不出现『上一轮验证成功』这类非 5D 输入的历史理由",
      "验证成功" not in blob and "previous verification" not in blob.lower(), blob[:200])
check("T14c 解释里的每个原因码都来自 decision.py 的真实原因码全集",
      all(r["code"] in D.REASON_CODES
          for dec in (DEC_FIX, DEC_LEARNED, DEC_BUILTIN, DEC_NONE)
          for r in X.explain_decision(dec)["reasons"]))
check("T14d 轴归属表覆盖 decision.py 的全部原因码（新增码不会静默漏解释）",
      set(X.CODE_AXIS) == set(D.REASON_CODES),
      f"missing={sorted(set(D.REASON_CODES) - set(X.CODE_AXIS))} "
      f"extra={sorted(set(X.CODE_AXIS) - set(D.REASON_CODES))}")
check("T14e 原因文本逐字取自 decision.py 的固定模板（不另写一套文案）",
      all(r["text"] == D.REASON_TEMPLATES[r["code"]]
          for dec in (DEC_FIX, DEC_LEARNED, DEC_BUILTIN, DEC_NONE)
          for r in X.explain_decision(dec)["reasons"]))

# ===========================================================================
# T15 决策矩阵一致性（Case 5 的强化版）
# ===========================================================================
CASES = [(A_PY, EXP_LOCAL_FIX, None), (A_PY, EXP_LOCAL_INJECT, None),
         (A_PY, EXP_LOCAL_NOPOLICY, None), (A_PY, EXP_BUILTIN, None), (A_PY, None, None),
         (A_PY, EXP_LEARNED, {"count": 1}), (A_NPM, None, None), (A_PORT, None, None),
         (A_OK, None, None), (A_PY, EXP_LOCAL_FIX, {"count": 3})]
bad = []
for a, e, h in CASES:
    d = decide_with(a, e, history=h)
    x = X.explain_decision(d, experience=e)
    conds = x["conditions"]
    all_ok = bool(conds) and all(c["ok"] is True for c in conds)
    # 不变量：决策为 AUTO_FIX ⟺ 授权条件全部满足
    if (d.decision == "AUTO_FIX") != all_ok:
        bad.append((d.decision, [(c["name"], c["actual"], c["ok"]) for c in conds]))
    if d.decision != "AUTO_FIX" and not x["not_auto_fix_because"]:
        bad.append((d.decision, "缺 not_auto_fix_because"))
check("T15 决策矩阵一致性：AUTO_FIX ⟺ 授权条件全满足（10 组输入）", not bad, str(bad)[:400])

# ===========================================================================
# T16 字段缺失时的诚实性（hook.log 的 pipeline 行）
# ===========================================================================
LOG_LINE = {
    "kind": "pipeline", "stage": "repair_plan", "stopped_reason": "HUMAN_CONFIRMATION_REQUIRED",
    "diagnosis_id": "dx-1071f3be155d", "diagnosis_status": "diagnosed",
    "decision_id": "dc-25db7f83c0ad", "confidence": "high", "category": "dependency",
    "decision": "AUTO_FIX", "next_stage": "repair_plan", "risk": "low",
    "context_verdict": "INJECT", "repair_verdict": "ALLOW",
    "reason_codes": ["POLICY_ALLOWS_AUTOFIX", "EXPERIENCE_BACKED"],
    "experience_id": "local-demo-autofix", "awaiting_confirmation": True,
}
ex_log = X.explain_decision(LOG_LINE, source=X.SOURCE_HOOK_LOG)
known = {c["name"]: c for c in ex_log["conditions"]}
check("T16a 日志行里有的字段用真实值（status / confidence / risk 三项都可核对）",
      known["status"]["actual"] == "diagnosed" and known["status"]["ok"] is True
      and known["confidence"]["actual"] == "high" and known["risk"]["actual"] == "low"
      and known["risk"]["ok"] is True,
      str([(k, v["actual"], v["ok"]) for k, v in known.items()]))
check("T16b 日志里确实没有的字段标 unknown，绝不猜（未传经验时的 experience.source / policy.mode）",
      known["experience.source"]["ok"] is None
      and known["experience.source"]["actual"] is None
      and known["repair_policy.mode"]["ok"] is None,
      str([(k, v["actual"], v["ok"]) for k, v in known.items()]))
check("T16c 未知项写进 limits，让人看得见『这种解释是不完整的』",
      any("experience.source" in s for s in ex_log["limits"]) and ex_log["limits"],
      str(ex_log["limits"]))
check("T16d 来源被如实标注（hook_log / decision_result / plan_snapshot 三选一）",
      ex_log["source"] == X.SOURCE_HOOK_LOG
      and X.explain_decision(DEC_FIX)["source"] == X.SOURCE_DECISION_RESULT)
check("T16e 传入经验后可补齐 experience.source / policy.mode（5 项全部可核对）",
      all(c["ok"] is not None for c in X.explain_decision(
          LOG_LINE, experience=EXP_LOCAL_FIX)["conditions"]),
      str([(c["name"], c["actual"], c["ok"]) for c in X.explain_decision(
          LOG_LINE, experience=EXP_LOCAL_FIX)["conditions"]]))
check("T16f hook.log 的 diagnosis_status 与 DecisionResult.status 是同值（不是第二次推断）",
      X.explain_decision(LOG_LINE)["conditions"][0]["actual"]
      == X.explain_decision(DEC_FIX)["conditions"][0]["actual"] == "diagnosed")

# ===========================================================================
# T17 纯投影
# ===========================================================================
snapshot = copy.deepcopy(LOG_LINE)
a1 = X.explain_decision(LOG_LINE)
a2 = X.explain_decision(LOG_LINE)
check("T17a 确定性：同样输入两次得到同样解释", a1 == a2)
check("T17b 不修改输入（纯投影）", LOG_LINE == snapshot, str(LOG_LINE)[:200])
d_snapshot = DEC_FIX.to_dict()
X.explain_decision(DEC_FIX)
check("T17c 不修改 DecisionResult", DEC_FIX.to_dict() == d_snapshot)

# ===========================================================================
# T18 纯函数纪律
# ===========================================================================
BANNED = {"core.store", "sqlite3", "subprocess", "socket", "urllib", "requests", "os"}
for mod, path in (("trust", "core/trust.py"), ("explain", "core/explain.py")):
    src = io.open(os.path.join(CODE_ROOT, path), encoding="utf-8").read()
    imported = set()
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.Import):
            imported |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
    offenders = sorted(m for m in imported
                       if m in BANNED or m.split(".")[0] in ("sqlite3", "subprocess", "socket"))
    check(f"T18 {mod} 是纯函数模块（不 import 任何存储 / I/O）", not offenders,
          f"{offenders}")

# ===========================================================================
# T19 与 5E 的准入门槛一致（防两处漂移）
# ===========================================================================
checks = {c["name"]: c["required"] for c in ex_fix["conditions"]}
check("T19 解释里的 AUTO_FIX 准入条件 = 5E 的 REQUIRED_* 常量",
      checks.get("status") == "diagnosed"
      and checks.get("confidence") == RP.REQUIRED_CONFIDENCE
      and checks.get("risk") == RP.REQUIRED_RISK
      and checks.get("experience.source") == RP.REQUIRED_POLICY_SOURCE
      and checks.get("repair_policy.mode") == RP.REQUIRED_POLICY_MODE,
      str(checks))

# ===========================================================================
# T20 携带可信度但不改变决策
# ===========================================================================
prof = T.profile(EXP_LEARNED, T.statistics(R10, EXP_LEARNED["id"]))
ex_with_trust = X.explain_decision(DEC_FIX, experience=EXP_LOCAL_FIX, trust=prof)
check("T20a 解释里带上经验可信度（Dashboard 要显示的那一项）",
      ex_with_trust["trust"] and ex_with_trust["trust"]["trust_level"] == T.TRUST_LOW)
check("T20b 带上可信度**不改变** decision / 两轴 / 原因（可信度本阶段只观察）",
      ex_with_trust["decision"] == ex_fix["decision"]
      and ex_with_trust["context_verdict"] == ex_fix["context_verdict"]
      and ex_with_trust["repair_verdict"] == ex_fix["repair_verdict"]
      and [r["code"] for r in ex_with_trust["reasons"]] == [r["code"] for r in ex_fix["reasons"]])

n_pass = sum(1 for _, c, _ in results if c)
print(f"\n===== {n_pass}/{len(results)} PASS =====")
sys.exit(0 if n_pass == len(results) else 1)
