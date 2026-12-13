#!/usr/bin/env python3
"""Milestone 3 / Part 2 测试：Web Dashboard 完善（serve.py + repairs_view.py）。

覆盖 D1–D12：
  D1  /api/dashboard 四张指标卡齐备
  D2  四个数字与真实数据一致（捕获失败 / 成功修复 / 待确认 / 学到的经验）
  D3  /api/repairs 列出记录，每条带 Repair Timeline（七阶段 + 可选 Experience）
  D4  /api/repairs/<id> 单条含 timeline
  D5  /api/repairs/<不存在> → 404
  D6  /api/experiences 分 builtin / local / learned 三组
  D7  使用次数 = 被引用的修复请求数
  D8  最近验证：被引用且 VERIFIED → verified_use；学出来的经验未被引用过 → learned_from
  D9  GET 无副作用：已过期的 PENDING 在库里仍是 pending（不 sweep），只有显示层算 expired
  D10 既有端点形状不变（/api/overview、/api/experiences/builtin、/api/experiences/local）
  D11 页面挂载点齐备（指标卡 / Timeline / 经验分组）
  D12 serve.py 仍只用标准库

写操作全部在临时数据根上，正式工作区不被污染。
"""

import io
import json
import os
import shutil
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from dataclasses import asdict

HERE = os.path.dirname(os.path.abspath(__file__))
CODE_ROOT = os.path.abspath(os.path.join(HERE, ".."))
sys.path.insert(0, CODE_ROOT)

import serve  # noqa: E402
from core import confirmation as C  # noqa: E402
from core import experience_builder as E  # noqa: E402
from core.decision import decide  # noqa: E402
from core.diagnosis import diagnose  # noqa: E402
from core.fingerprint import analyze  # noqa: E402
from core.repair_plan import build_plan  # noqa: E402
from core.store import ResolutionStore  # noqa: E402

results = []


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f"  | {detail}" if detail and not ok else ""))


TMP = tempfile.mkdtemp(prefix="rslv-dash-")
def py_fail(mod="requests"):
    return ("Traceback (most recent call last):\n  File \"app.py\", line 1, in <module>\n"
            "    import %s\nModuleNotFoundError: No module named '%s'\n" % (mod, mod))


PY_FAIL = py_fail("requests")


def call(base, method, path):
    req = urllib.request.Request(base + path, method=method)
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")
        try:
            return e.code, json.loads(body)
        except Exception:
            return e.code, {"raw": body}


# ---------------------------------------------------------------- 造数据
def make_root():
    for sub in ("data/experiences", "data/failures", "data/events", "runtime"):
        os.makedirs(os.path.join(TMP, sub), exist_ok=True)
    shutil.copy(os.path.join(CODE_ROOT, "data", "experiences", "builtin.jsonl"),
                os.path.join(TMP, "data", "experiences", "builtin.jsonl"))
    io.open(os.path.join(TMP, "data", "experiences", "local.jsonl"), "w").close()
    return TMP


make_root()
store = ResolutionStore(TMP)
store.experiences.create_local({
    "category": "dependency", "title": "已声明依赖未安装",
    "common_causes": ["未安装"], "checks": ["确认声明"], "hints": ["只修已声明依赖"],
    "repair_policy": {"mode": "auto_fix_candidate",
                      "required_preconditions": ["目标依赖已在声明文件中存在"]}})

store.failures.upsert({
    "fingerprint": "PYTHON_DEP|requests", "failure_type": "PYTHON_DEP", "tool_name": "Bash",
    "signals": ["ModuleNotFoundError"], "evidence": "ModuleNotFoundError",
    "first_seen": "2026-10-01T09:00:00", "last_seen": "2026-10-01T09:10:00",
    "count": 3, "environment": "windows"})
store.failures.upsert({
    "fingerprint": "PORT_IN_USE|:3000", "failure_type": "PORT_IN_USE", "tool_name": "Bash",
    "signals": ["EADDRINUSE"], "evidence": "EADDRINUSE",
    "first_seen": "2026-10-01T09:20:00", "last_seen": "2026-10-01T09:20:00",
    "count": 1, "environment": "windows"})


def make_plan(mod="requests"):
    inf = analyze("Bash", {"command": "python app.py"}, py_fail(mod))
    exp = store.matcher.match_one("PYTHON_DEP")
    dec = decide(diagnose(inf, context={"project_root": "x"}), experience=exp, context=None)
    po = build_plan(dec)
    return dec, po.plan


DEC, PLAN = make_plan()
PLAN_DICT = json.loads(json.dumps(asdict(PLAN), ensure_ascii=False, default=str))


def open_req(created_at=None, mod=None):
    # M6 schema v3：同一 plan 至多一条 PENDING（DB 唯一索引兜底并发开单竞态）。
    # 显示层夹具需要多条独立记录，因此每条请求用**不同失败样本**（不同 plan_id）。
    dec, plan = (DEC, PLAN) if mod is None else make_plan(mod)
    req, code = C.make_request(plan, dec, created_at=created_at,
                               session_id="dash-t", fingerprint="PYTHON_DEP|requests")
    assert code is None
    return store.repairs.create_confirmation(req)


RID_DONE = open_req()        # 会被批准并 VERIFIED → 沉淀经验
RID_PENDING = open_req(mod="rq2")     # 保持待确认
RID_EXPIRED = open_req(created_at="2020-01-01T00:00:00", mod="rq3")   # 已过期但库里仍是 pending

store.repairs.set_confirmation_status(RID_DONE, C.STATUS_APPROVED)
store.repairs.add_result(RID_DONE, "VERIFIED", detail={
    "execution_status": "executed", "verification_status": "VERIFIED",
    "plan_id": PLAN_DICT["plan_id"]}, verified_at="2026-10-01T11:00:00")

# 通过正式学习路径沉淀经验（Milestone 2 的既有逻辑，不自己造 id）
rec = store.repairs.learning_record(RID_DONE)
ok, code = E.should_learn(rec)
assert ok, code
LEARNED, _ = E.build_experience(rec)
store.experiences.create_local(LEARNED)
LEARNED_ID = LEARNED["id"]

# 再开一条引用该 learned 经验的请求（制造"使用次数 / 最近验证"）
import dataclasses  # noqa: E402

DEC2, PLAN2 = make_plan("rq4")
PLAN2_DICT = json.loads(json.dumps(asdict(PLAN2), ensure_ascii=False, default=str))
req2, _ = C.make_request(PLAN2, DEC2, session_id="dash-t2", fingerprint="PYTHON_DEP|requests")
req2 = dataclasses.replace(req2, experience_id=LEARNED_ID)
RID_USED = store.repairs.create_confirmation(req2)
store.repairs.set_confirmation_status(RID_USED, C.STATUS_APPROVED)
store.repairs.add_result(RID_USED, "VERIFIED", detail={
    "execution_status": "executed", "verification_status": "VERIFIED",
    "plan_id": PLAN2_DICT["plan_id"]}, verified_at="2026-10-01T12:00:00")

# 真实格式的决策记录（hook.log 的 pipeline 行）—— 由生产代码生成，不手写字段
from core import pipeline as PL  # noqa: E402

_ANALYSIS = analyze("Bash", {"command": "python app.py"}, PY_FAIL)
_LEARNED_ENTRY = store.experiences.get(LEARNED_ID)
for _exp, _hist in ((None, None), (_LEARNED_ENTRY, {"count": 1})):
    # 顺序有意义：decision_log 是"新到旧"，所以命中 learned 的那条写在最后 → 排在第一条
    _res = PL.advance(_ANALYSIS, context=None, experience=_exp, history=_hist)
    with io.open(os.path.join(TMP, "runtime", "hook.log"), "a", encoding="utf-8",
                 newline="\n") as _fh:
        _fh.write(json.dumps({"kind": "pipeline", "at": "2026-10-01T11:20:00",
                              "mode": "inject", "session_id": "dash-t",
                              **_res.to_dict()}, ensure_ascii=False) + "\n")

store.close()

# ---------------------------------------------------------------- 起服务
srv = serve.make_server(0, TMP)
BASE = "http://127.0.0.1:%d" % srv.server_address[1]
th = threading.Thread(target=srv.serve_forever, daemon=True)
th.start()

# ===========================================================================
# D1 / D2
# ===========================================================================
st, dash = call(BASE, "GET", "/api/dashboard")
check("D1a /api/dashboard 200", st == 200, f"status={st}")
c = dash.get("counts") or {}
check("D1b 四张指标卡齐备",
      all(k in c for k in ("captured_failures", "successful_repairs",
                           "pending_confirmations", "learned_experiences")),
      str(sorted(c.keys()))[:200])
check("D2a captured_failures = 2", c.get("captured_failures") == 2, str(c))
check("D2b successful_repairs = 2（两条 VERIFIED）", c.get("successful_repairs") == 2, str(c))
check("D2c pending_confirmations = 1（只算显示为 pending 的）",
      c.get("pending_confirmations") == 1, str(c))
check("D2d learned_experiences = 1", c.get("learned_experiences") == 1, str(c))
check("D2e 经验构成：builtin 8 / local 1（learned 不计入 local）",
      c.get("builtin_experiences") == 8 and c.get("local_experiences") == 1, str(c))

# ===========================================================================
# D3 / D4 / D5
# ===========================================================================
st, rp = call(BASE, "GET", "/api/repairs")
check("D3a /api/repairs 200 且列出全部请求", st == 200 and rp.get("count") == 4,
      f"status={st} count={rp.get('count')}")
items = {r["request_id"]: r for r in rp.get("items", [])}
done = items.get(RID_DONE) or {}
labels = [s["label"] for s in done.get("steps", [])]
check("D3b 每条带 Repair Timeline（七阶段）",
      all(x in labels for x in ("Failure", "Diagnosis", "Decision", "RepairPlan",
                                "Confirmation", "Execution", "Verification")),
      str(labels))
check("D3c VERIFIED 的记录多出 Experience 一步",
      "Experience" in labels and done.get("learned_experience_id") == LEARNED_ID,
      f"labels={labels} learned={done.get('learned_experience_id')}")
check("D3d 待确认记录的 Execution/Verification 标为 waiting",
      [s["state"] for s in (items.get(RID_PENDING) or {}).get("steps", [])
       if s["stage"] in ("execution", "verification")] == ["waiting", "waiting"],
      str((items.get(RID_PENDING) or {}).get("steps")))
check("D3e 已过期记录显示 effective_status=expired（未改写库）",
      (items.get(RID_EXPIRED) or {}).get("effective_status") == "expired",
      str(json.dumps(items.get(RID_EXPIRED), ensure_ascii=False)[:300]))

st, one = call(BASE, "GET", "/api/repairs/" + RID_DONE)
check("D4a /api/repairs/<id> 200 且含 timeline", st == 200 and len(one.get("steps", [])) >= 7,
      f"status={st}")
check("D4b 单条含 plan_id / fingerprint / outcome",
      one.get("plan_id") == PLAN_DICT["plan_id"] and one.get("outcome") == "VERIFIED",
      json.dumps({k: one.get(k) for k in ("plan_id", "outcome")})[:200])

st, nf = call(BASE, "GET", "/api/repairs/req-999999")
check("D5 /api/repairs/<不存在> → 404", st == 404, f"status={st} {nf}")

# ===========================================================================
# D6 / D7 / D8
# ===========================================================================
st, ex = call(BASE, "GET", "/api/experiences")
check("D6a /api/experiences 200 且三组齐备", st == 200 and set(ex.get("groups") or {})
      == {"builtin", "local", "learned"}, f"status={st} {str(sorted((ex.get('groups') or {}).keys()))}")
g = ex.get("groups") or {}
check("D6b 分组计数正确（builtin 8 / local 1 / learned 1）",
      ex.get("counts") == {"builtin": 8, "local": 1, "learned": 1}, str(ex.get("counts")))
check("D6c 每条经验带 group / created_at / usage_count / last_verified",
      all(all(k in e for k in ("group", "created_at", "usage_count", "last_verified"))
          for grp in g.values() for e in grp), "缺字段")

by_id = {e["id"]: e for grp in g.values() for e in grp}
seed = next(e for e in g["local"] if e["id"] != LEARNED_ID)
lrn = by_id.get(LEARNED_ID) or {}
check("D7a 被三条请求引用的 local 经验 usage_count = 3",
      seed.get("usage_count") == 3, str(seed.get("usage_count")))
check("D7b learned 经验 usage_count = 1（只被引用一次）", lrn.get("usage_count") == 1,
      str(lrn.get("usage_count")))
check("D8a 两条经验的 last_verified 各自等于各自最近一次 VERIFIED 的时间",
      seed.get("last_verified") == "2026-10-01T11:00:00"
      and lrn.get("last_verified") == "2026-10-01T12:00:00"
      and seed.get("last_verified_source") == "verified_use"
      and lrn.get("last_verified_source") == "verified_use",
      f"seed={seed.get('last_verified')} lrn={lrn.get('last_verified')}")
check("D8b builtin 经验从未被引用 → usage_count 全 0",
      all(e["usage_count"] == 0 for e in g["builtin"]), "builtin 被误计")

# ===========================================================================
# D9 GET 无副作用
# ===========================================================================
call(BASE, "GET", "/api/dashboard")
call(BASE, "GET", "/api/repairs/" + RID_EXPIRED)
st2 = ResolutionStore(TMP)
again = st2.repairs.get_confirmation(RID_EXPIRED)
st2.close()
check("D9 GET 不 sweep：库里过期的 PENDING 仍是 pending（显示层才算 expired）",
      again is not None and again.status == C.STATUS_PENDING,
      f"status={getattr(again, 'status', None)}")

# ===========================================================================
# D10 既有端点形状不变
# ===========================================================================
st, ov = call(BASE, "GET", "/api/overview")
check("D10a /api/overview 仍可用且含 counts/paths/storage/version/warnings",
      st == 200 and all(k in ov for k in ("counts", "paths", "storage", "version", "warnings"))
      and ov["counts"].get("builtin_experiences") == 8,
      f"status={st} keys={sorted(ov.keys())[:12]}")
st, lb = call(BASE, "GET", "/api/experiences/builtin")
check("D10b /api/experiences/builtin 形状不变（count/items）",
      st == 200 and lb.get("count") == 8 and len(lb.get("items", [])) == 8, f"status={st}")
st, ll = call(BASE, "GET", "/api/experiences/local")
check("D10c /api/experiences/local 形状不变（count/items）",
      st == 200 and ll.get("count") == 2, f"status={st} {ll.get('count')}")
st, fr = call(BASE, "GET", "/api/failures")
check("D10d /api/failures 形状不变", st == 200 and fr.get("count") == 2, f"status={st}")

# ===========================================================================
# D11 页面挂载点
# ===========================================================================
st, html = None, None
try:
    with urllib.request.urlopen(BASE + "/", timeout=20) as r:
        html = r.read().decode("utf-8", "replace")
        st = r.status
except Exception as e:
    check("D11a GET / 200", False, str(e))
check("D11a GET / 200 且是 HTML",
      st == 200 and "<html" in html and "</html>" in html, f"status={st}")
check("D11b 新增 Repairs 标签与挂载点",
      'data-tab="repairs"' in html and 'id="tab-repairs"' in html, "缺 Repairs 标签")
check("D11c Dashboard 指标卡挂载点", 'id="cards"' in html and "card(" in html)
check("D11d Repair Timeline 渲染函数存在", "renderTimeline" in html or "timeline" in html)
check("D11e Experience 分组渲染（learned 组）", "learned" in html)

# ===========================================================================
# D13–D16 Milestone 4：Trust Layer 在 Dashboard 里的真实数据
#   （对应 spec Part 5 的 Case 6）
# ===========================================================================
st, ex4 = call(BASE, "GET", "/api/experiences")
g4 = ex4.get("groups") or {}
by4 = {e["id"]: e for grp in g4.values() for e in grp}
manual = by4[next(e["id"] for e in g4["local"])]
check("D13a 手写 local 经验 trust=high / learned trust=low / builtin trust=medium",
      manual.get("trust_level") == "high"
      and by4.get(LEARNED_ID, {}).get("trust_level") == "low"
      and all(e.get("trust_level") == "medium" for e in g4["builtin"]),
      str({k: by4[k].get("trust_level") for k in list(by4)[:4]}))
check("D13b 每条经验带来源与成功/失败/被拒计数",
      all(all(k in e for k in ("source", "group", "success_count", "failure_count",
                               "rejected_count", "attempted_count", "last_verified",
                               "trust_basis", "trust_is_policy"))
          for grp in g4.values() for e in grp), "缺字段")
check("D13c 统计与真实数据一致（learned 被引用 1 次且 VERIFIED）",
      by4[LEARNED_ID].get("usage_count") == 1
      and by4[LEARNED_ID].get("success_count") == 1
      and by4[LEARNED_ID].get("failure_count") == 0
      and by4[LEARNED_ID].get("success_rate") == 1.0
      and by4[LEARNED_ID].get("last_verified") == "2026-10-01T12:00:00",
      str({k: by4[LEARNED_ID].get(k) for k in ("usage_count", "success_count",
                                               "failure_count", "success_rate",
                                               "last_verified")}))

st, d4 = call(BASE, "GET", "/api/dashboard")
c4 = d4.get("counts") or {}
check("D14a 可信度分布计数正确（8 medium + 1 high + 1 low）",
      c4.get("trust_high") == 1 and c4.get("trust_medium") == 8 and c4.get("trust_low") == 1,
      str({k: c4.get(k) for k in ("trust_high", "trust_medium", "trust_low")}))
dec4 = d4.get("recent_decisions") or []
check("D14b 最近决策来自 hook.log，且带完整解释", len(dec4) == 2
      and all("explanation" in r for r in dec4), f"n={len(dec4)}")
first_ex = (dec4[0] or {}).get("explanation") or {}
check("D14c 第一条决策（命中 learned）解释与真实判定一致：INJECT / DENY / 未满足项是策略档位",
      first_ex.get("decision") == "INJECT" and first_ex.get("repair_verdict") == "DENY"
      and any("repair_policy.mode" in s for s in first_ex.get("not_auto_fix_because") or []),
      json.dumps(first_ex, ensure_ascii=False)[:300])
check("D14d 解释里的经验可信度也是 low（数据一致）",
      (first_ex.get("trust") or {}).get("trust_level") == "low",
      str(first_ex.get("trust")))
check("D14e 5 个授权条件全部可核对（hook.log 有 status/confidence/risk，经验补上来源与档位）",
      len(first_ex.get("conditions") or []) == 5
      and all(c.get("ok") is not None for c in first_ex["conditions"]),
      str([(c["name"], c["actual"], c["ok"]) for c in first_ex.get("conditions") or []]))

st, one4 = call(BASE, "GET", "/api/repairs/" + RID_DONE)
check("D15a 修复记录带授权经验的可信度", (one4.get("experience_trust") or {}).get("trust_level")
      == "high", str(one4.get("experience_trust")))
ex_plan = one4.get("decision_explanation") or {}
check("D15b 修复记录带『计划为什么能被生成』的解释（来源 plan_snapshot）",
      ex_plan.get("source") == "plan_snapshot" and ex_plan.get("decision") == "AUTO_FIX",
      json.dumps(ex_plan, ensure_ascii=False)[:200])
check("D15c 计划快照里能核对的授权条件为真（risk/policy.mode），未落库的如实标注",
      {c["name"]: c["ok"] for c in ex_plan.get("conditions") or []}.get("risk") is True
      and {c["name"]: c["ok"] for c in ex_plan.get("conditions") or []}.get("repair_policy.mode") is True
      and any("status" in s for s in ex_plan.get("limits") or []),
      str({c["name"]: c["ok"] for c in ex_plan.get("conditions") or []}) + str(ex_plan.get("limits")))
check("D15d 解释显式声明了哪些字段是反推的（不假装是原始记录）",
      set(ex_plan.get("derived_fields") or []) >= {"decision", "context_verdict", "repair_verdict"})

check("D16 页面含可信度徽章与决策解释渲染",
      "trustBadge" in html and "explainHtml" in html and "trust-dist" in html
      and "recent-decisions" in html)

# ===========================================================================
# D12 只用标准库
# ===========================================================================
import ast  # noqa: E402

src = io.open(os.path.join(CODE_ROOT, "serve.py"), encoding="utf-8").read()
imported = set()
for node in ast.walk(ast.parse(src)):
    if isinstance(node, ast.Import):
        for a in node.names:
            imported.add(a.name.split(".")[0])
    elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
        imported.add(node.module.split(".")[0])
LOCAL = {"core", "serve", "confirm", "repairs_view", "cli", "adapters"}  # adapters = 本仓库的适配层
third = sorted(m for m in imported if m not in sys.stdlib_module_names and m not in LOCAL)
check("D12 serve.py 只用标准库 + 本仓库模块", not third, f"third_party={third}")

srv.shutdown()
srv.server_close()
srv.store.close()
th.join(timeout=5)

shutil.rmtree(TMP, ignore_errors=True)

n_pass = sum(1 for _, c, _ in results if c)
print(f"\n===== {n_pass}/{len(results)} PASS =====")
sys.exit(0 if n_pass == len(results) else 1)
