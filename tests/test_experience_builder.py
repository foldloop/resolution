#!/usr/bin/env python3
"""Milestone 2 测试：经验学习闭环（core/experience_builder.py + repairs.learning_record + confirm.py）。

覆盖 L1–L13：
  L1  should_learn：**只有 VERIFIED 才学**（FAILED / REFUSED / REJECTED / PRECONDITION_FAILED / 空 全不学）
  L2  结构非法一律不学：缺字段 / 未知 category / 未知 action / 无目标
  L3  产出的经验**只含 experiences 表支持的字段**（不含 failure_type / confidence / 状态字段）
  L4  id 确定性 + 不含目标名（换一个包 → 同一 id，不膨胀）
  L5  **Case 1**：真实 VERIFIED → 生成经验并入库
  L6  **Case 2**：修复未通过（VERIFICATION_FAILED）→ 不生成经验
  L7  **Case 3**：重复成功修复 → 不产生重复经验（同一 id，条数不变，action=refreshed）
  L8  **Case 4**：学习产物可被 matcher 选中（**M5 后：手写的 local 优先于它**）；
      **不带 policy 的 local 命不中**（把硬约束钉死）
  L9  安全性：生成的经验 mode=inject → 5D 判 INJECT，**不授予 AUTO_FIX 权限**
  L10 真实链路（子进程）：hook → 待确认 → approve → run → VERIFIED → 经验入库
  L11 二次匹配：手写 local 在时命中它（M5 仲裁）；移除后命中 learned-* 且只判 INJECT
  L12 未通过验证的修复经 CLI 执行后同样不学习
  L13 生成的记录能通过 validate_experience（schema 合法，可被导入导出）
"""

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager, redirect_stdout

HERE = os.path.dirname(os.path.abspath(__file__))
CODE_ROOT = os.path.abspath(os.path.join(HERE, ".."))
sys.path.insert(0, CODE_ROOT)

from core import experience_builder as E  # noqa: E402
from core import confirmation as C  # noqa: E402
from core.decision import decide  # noqa: E402
from core.diagnosis import diagnose  # noqa: E402
from core.experience import selection_rank  # noqa: E402
from core.fingerprint import analyze  # noqa: E402
from core.store import ResolutionStore  # noqa: E402
from core.store.validation import validate_experience  # noqa: E402

import requests  # noqa: E402

results = []


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f"  | {detail}" if detail and not ok else ""))


TMPDIRS = []
PY = sys.executable
HOOK = os.path.join(CODE_ROOT, "adapters", "codex", "hook.py")
CONFIRM = os.path.join(CODE_ROOT, "confirm.py")
REQ_VER = requests.__version__


def _mkdir(prefix="rslv-m2-"):
    d = tempfile.mkdtemp(prefix=prefix)
    TMPDIRS.append(d)
    return d


# confirm.py 在 import 时就从 RESOLUTION_ROOT 推导审计日志路径 —— 必须先指到隔离目录
_AUDIT_ROOT = _mkdir("rslv-m2-audit-")
os.environ["RESOLUTION_ROOT"] = _AUDIT_ROOT
import confirm as confirm_cli  # noqa: E402


class Spy:
    def __init__(self, handler=None):
        self.calls = []
        self._handler = handler

    def __call__(self, argv, **kwargs):
        self.calls.append((list(argv), dict(kwargs)))
        if self._handler is None:
            return subprocess.CompletedProcess(list(argv), 0, stdout=b"", stderr=b"")
        return self._handler(len(self.calls) - 1, list(argv), dict(kwargs))

    @property
    def n(self):
        return len(self.calls)


@contextmanager
def spy(handler=None):
    s = Spy(handler)
    original = subprocess.run
    subprocess.run = s
    try:
        yield s
    finally:
        subprocess.run = original


# ---------------------------------------------------------------------------
# 环境
# ---------------------------------------------------------------------------

PY_FAIL = ("Traceback (most recent call last):\n  File \"app.py\", line 1, in <module>\n"
           "    import requests\nModuleNotFoundError: No module named 'requests'\n")


def make_root():
    root = _mkdir()
    for sub in ("data/experiences", "data/failures", "data/events", "runtime"):
        os.makedirs(os.path.join(root, sub), exist_ok=True)
    shutil.copy(os.path.join(CODE_ROOT, "data", "experiences", "builtin.jsonl"),
                os.path.join(root, "data", "experiences", "builtin.jsonl"))
    io.open(os.path.join(root, "data", "experiences", "local.jsonl"), "w").close()
    proj = os.path.join(root, "proj")
    os.makedirs(proj, exist_ok=True)
    io.open(os.path.join(proj, "requirements.txt"), "w", encoding="utf-8").write(
        "requests==%s\n" % REQ_VER)
    return root, proj


def seed_policy(store):
    return store.experiences.create_local({
        "category": "dependency", "title": "已声明依赖未安装",
        "common_causes": ["未安装"], "checks": ["确认声明"], "hints": ["只修已声明依赖"],
        "repair_policy": {"mode": "auto_fix_candidate",
                          "required_preconditions": ["目标依赖已在声明文件中存在"]}})


def event_of(proj):
    return {
        "session_id": "m2", "turn_id": "t1", "tool_use_id": "u1",
        "transcript_path": os.path.join(proj, "rollout.jsonl"), "cwd": proj,
        "hook_event_name": "PostToolUse", "model": "gpt-5.6-sol",
        "permission_mode": "bypassPermissions", "tool_name": "Bash",
        "tool_input": {"command": "python app.py"}, "tool_response": PY_FAIL,
    }


def run_hook(root, proj):
    env = {**os.environ, "RESOLUTION_ROOT": root, "PYTHONDONTWRITEBYTECODE": "1"}
    r = subprocess.run([PY, "-B", HOOK, "inject"], input=json.dumps(event_of(proj)).encode("utf-8"),
                       capture_output=True, env=env, cwd=CODE_ROOT, timeout=180)
    return r.returncode


def run_cli(root, *argv):
    env = {**os.environ, "RESOLUTION_ROOT": root, "PYTHONDONTWRITEBYTECODE": "1"}
    r = subprocess.run([PY, "-B", CONFIRM] + list(argv), capture_output=True,
                       env=env, cwd=CODE_ROOT, timeout=300)
    # M7 P1-2：confirm 的**拒绝信息改走 stderr** ⇒ 这里返回 stdout+stderr 的合并流。
    # 断言判据一字未动；唯一的缺席断言针对 `已沉淀本地经验`（成功输出，仍在 stdout）。
    return r.returncode, r.stdout.decode("utf-8", "replace") + r.stderr.decode("utf-8", "replace")


def prepare_approved(root, proj):
    """开单（真实 hook）→ 批准（真实状态转移），返回 request_id。"""
    st = ResolutionStore(root)
    seed_policy(st)
    rid = st.repairs.confirmations()[0].request_id if st.repairs.confirmations() else None
    st.close()
    if rid is None:
        run_hook(root, proj)
        st = ResolutionStore(root)
        rid = st.repairs.confirmations()[0].request_id
        req = st.repairs.get_confirmation(rid)
        ap, _ = C.approve(req)
        st.repairs.set_confirmation_status(rid, ap.status)
        st.close()
    return rid


def learned(store):
    return [e for e in store.experiences.list("local") if E.is_learned(e)]


# ===========================================================================
# L1 / L2：该不该学
# ===========================================================================
BASE_REC = {"outcome": "VERIFIED", "category": "dependency",
            "action_kind": "PY_INSTALL_FROM_DECLARATION", "ecosystem": "python",
            "target_name": "requests", "plan_id": "rp-x", "verified_at": "2026-10-01T10:00:00",
            "preconditions": ["目标依赖已在依赖声明中"], "verification_kind": "PY_IMPORT_CHECK",
            "plan": {"plan_id": "rp-x"}}

check("L1a 只有 VERIFIED 才学；FAILED / REFUSED / REJECTED / PRECONDITION_FAILED 全部不学",
      E.should_learn(BASE_REC) == (True, E.CODE_OK)
      and all(E.should_learn(dict(BASE_REC, outcome=o)) == (False, E.CODE_NOT_VERIFIED)
              for o in ("FAILED", "REFUSED", "REJECTED", "PRECONDITION_FAILED",
                        "VERIFICATION_FAILED", "EXECUTION_NOT_SUCCESSFUL")),
      f"{E.should_learn(dict(BASE_REC, outcome='FAILED'))}")

check("L1a2 outcome 缺失 / 空串 / 非字符串 → 记录非法（MALFORMED），不是'非 VERIFIED'",
      all(E.should_learn(dict(BASE_REC, outcome=v)) == (False, E.CODE_MALFORMED)
          for v in ("", None, 0, ["VERIFIED"])),
      f"{E.should_learn(dict(BASE_REC, outcome=''))}")

check("L1b 空记录 / 非 dict → NO_RECORD（不是异常）",
      E.should_learn(None) == (False, E.CODE_NO_RECORD)
      and E.should_learn({}) == (False, E.CODE_NO_RECORD)
      and E.should_learn("VERIFIED") == (False, E.CODE_NO_RECORD))

check("L2 结构非法一律不学：缺字段 / 未知 category / 未知 action / 无目标",
      E.should_learn({k: v for k, v in BASE_REC.items() if k != "action_kind"})
      == (False, E.CODE_MALFORMED)
      and E.should_learn(dict(BASE_REC, category="not_a_category")) == (False, E.CODE_UNKNOWN_CATEGORY)
      and E.should_learn(dict(BASE_REC, action_kind="SHELL_RUN")) == (False, E.CODE_UNKNOWN_ACTION)
      and E.should_learn(dict(BASE_REC, target_name="  ")) == (False, E.CODE_NO_TARGET))

# ===========================================================================
# L3 / L4 / L13：产出形状
# ===========================================================================
exp, code = E.build_experience(BASE_REC)
ALLOWED = {"id", "source", "category", "title", "common_causes", "checks", "hints",
           "repair_policy", "created_at"}
check("L3 产出的经验只含 experiences 表支持的字段 —— 不含 failure_type / confidence / 任何状态字段",
      code == E.CODE_OK and set(exp) <= ALLOWED
      and not ({"failure_type", "confidence", "status", "fingerprint"} & set(exp)),
      f"keys={sorted(exp)}")

check("L3b checks 直接取自**计划里真实通过的前置条件**（不是模板），且 hints 记下验证方式与时间",
      exp["checks"] == ["目标依赖已在依赖声明中"]
      and any("导入目标模块" in h for h in exp["hints"])
      and any("2026-10-01T10:00:00" in h for h in exp["hints"]),
      f"checks={exp['checks']}")

check("L4 id 确定性：同结论同 id；**不含目标包名** —— 换一个包仍算出同一个 id（不膨胀）",
      E.build_experience(dict(BASE_REC, target_name="urllib3"))[0]["id"] == exp["id"]
      and E.build_experience(BASE_REC)[0]["id"] == exp["id"]
      and exp["id"].startswith(E.EXPERIENCE_ID_PREFIX))

norm, errs = validate_experience(dict(exp, created_at="2026-10-01"))
check("L13 生成的记录能通过 validate_experience（schema 合法，可被导入导出）",
      not errs and norm["source"] == "local" and norm["category"] == "dependency",
      f"errs={errs}")

# ===========================================================================
# L5 Case 1：真实 VERIFIED → 生成经验
# ===========================================================================
root1, proj1 = make_root()
rid1 = prepare_approved(root1, proj1)
st1 = ResolutionStore(root1)
rec1 = st1.repairs.learning_record(rid1)
check("L5a learning_record 从 plan 快照 + repair_results 还原出完整记录（含 failure_type）",
      rec1 is not None and rec1["category"] == "dependency"
      and rec1["action_kind"] == "PY_INSTALL_FROM_DECLARATION"
      and rec1["target_name"] == "requests" and rec1["failure_type"] == "PYTHON_DEP"
      and rec1["outcome"] is None,          # 还没执行过，所以还没有 outcome
      f"{rec1 and {k: rec1[k] for k in ('category','action_kind','failure_type','outcome')}}")

check("L5b 记录里 outcome 为空（未执行）→ 不学（**只有 VERIFIED 才学**）",
      E.should_learn(rec1) == (False, E.CODE_MALFORMED)
      or E.should_learn(rec1) == (False, E.CODE_NOT_VERIFIED),
      f"{E.should_learn(rec1)}")

before1 = len(st1.experiences.list("local"))
rc, out = run_cli(root1, "run", rid1, "--project-root", proj1)
after1 = ResolutionStore(root1)
m2 = learned(after1)
check("L5c Case1：真实 run → VERIFIED → **生成经验并入库**（stdout 明确报出经验 id）",
      rc == 0 and "VERIFIED" in out and len(m2) == 1
      and m2[0]["id"] in out and "已沉淀本地经验" in out,
      f"rc={rc} learned={[e['id'] for e in m2]}")
learned_id = m2[0]["id"] if m2 else None
check("L5d 生成的经验 source=local、category=dependency、mode=inject",
      bool(m2) and m2[0]["source"] == "local" and m2[0]["category"] == "dependency"
      and (m2[0].get("repair_policy") or {}).get("mode") == E.LEARNED_POLICY_MODE,
      f"{m2[0].get('repair_policy') if m2 else None}")
st1.close()

# ===========================================================================
# L6 Case 2 / L12：未通过验证 → 不生成
# ===========================================================================
root2, proj2 = make_root()
rid2 = prepare_approved(root2, proj2)
st2 = ResolutionStore(root2)


def verify_fails(i, argv, kw):
    if any("importlib" in str(a) for a in argv):
        return subprocess.CompletedProcess(list(argv), 1, stdout=b"",
                                           stderr=b"ModuleNotFoundError: No module named 'requests'")
    return subprocess.CompletedProcess(list(argv), 0, stdout=b"", stderr=b"")


with spy(verify_fails), redirect_stdout(io.StringIO()):
    rc2 = confirm_cli._execute(st2, st2.repairs.get_confirmation(rid2), proj2, PY)
rec2 = st2.repairs.learning_record(rid2)
check("L6 Case2：EXECUTED 但 VERIFICATION_FAILED → 不生成经验（结局不是 VERIFIED）",
      rc2 == 2 and rec2 is not None and rec2["outcome"] == "VERIFICATION_FAILED"
      and learned(st2) == [] and E.should_learn(rec2)[1] == E.CODE_NOT_VERIFIED,
      f"outcome={rec2 and rec2['outcome']} learned={len(learned(st2))}")

# 被拒绝的请求：连执行都没有，更不会有经验
rid2b = st2.repairs.create_confirmation(
    C.make_request(st2.repairs.get_confirmation(rid2).plan,
                   type("D", (), {"experience_id": None, "decision_id": None,
                                  "diagnosis_id": None})())[0])
st2.repairs.set_confirmation_status(rid2b, C.STATUS_REJECTED)
rc2b, out2b = run_cli(root2, "run", rid2b, "--project-root", proj2)
check("L12 REJECTED 的请求经 CLI run → 拒绝执行，且不产生任何经验",
      rc2b == 2 and "NOT_APPROVED" in out2b and learned(st2) == [],
      f"rc={rc2b}")
st2.close()

# ===========================================================================
# L7 Case 3：重复成功 → 不产生重复经验
# ===========================================================================
root3, proj3 = make_root()
rid3 = prepare_approved(root3, proj3)
st3 = ResolutionStore(root3)
rc3a, _ = run_cli(root3, "run", rid3, "--project-root", proj3)
st3 = ResolutionStore(root3)
n_after_first = len(learned(st3))
first = learned(st3)[0]
# 再执行一次同一条请求 —— V0.1 冻结语义（M6 P1 修复，R17）：**一条计划最多执行一次**。
# 第二次 run 必须被 ALREADY_EXECUTED 闸拒绝：无第二次结果行、经验不被刷新、
# 也不产生重复经验。（旧行为"重复 run → 刷新经验"正是本 Milestone 消灭的双执行路径）
rc3b, out3b = run_cli(root3, "run", rid3, "--project-root", proj3)
st3 = ResolutionStore(root3)
after = learned(st3)
check("L7 Case3：同一请求重复 run → 拒绝（ALREADY_EXECUTED），不产生重复经验",
      rc3b != 0 and n_after_first == 1 and len(after) == 1 and after[0]["id"] == first["id"]
      and "已经执行过" in out3b and "已沉淀本地经验" not in out3b,
      f"rc={rc3b} n={n_after_first}->{len(after)} pushed={[e['id'] for e in after]} out={out3b.strip()[-40:]}")
check("L7b 拒绝路径不刷新经验（updated_at / created_at 均不变）",
      after[0]["created_at"] == first["created_at"]
      and after[0]["updated_at"] == first["updated_at"],
      f"{first['updated_at']} -> {after[0]['updated_at']}")
st3.close()

# ===========================================================================
# L8 Case 4 / L9：能被命中，但不授予 AUTO_FIX
# ===========================================================================
st4 = ResolutionStore(root1)          # root1 里有 L5 学到的经验 + 一条手写的 auto_fix_candidate
one4 = st4.matcher.match_one("PYTHON_DEP")
manual4 = [e for e in st4.experiences.list("local") if not E.is_learned(e)]
check("L8 Case4：学习产物可被 matcher 选中 —— 但**手写的 local 优先**"
      "（Milestone 5 仲裁：旧规则按 id 升序，learned-* 会抢走手写的那条，本用例原先钉住的正是那个错误行为）",
      one4 is not None and len(manual4) == 1 and one4["id"] == manual4[0]["id"],
      f"got={one4 and one4['id']} manual={manual4 and manual4[0]['id']}")

# 把模块头那条硬约束钉死：**不带 policy 的 local 命中不了**
plain = st4.experiences.create_local({
    "category": "dependency", "title": "无 policy 的同类经验",
    "common_causes": ["c"], "checks": ["k"], "hints": ["h"]})
ents = st4.matcher.match("PYTHON_DEP")
ranks = {e["id"]: selection_rank(e) for e in ents}
check("L8b ★硬约束：**不带 repair_policy 的 local 排在 builtin 之后**，"
      "所以生成经验必须带 policy 才可能被 match_one 选中"
      "（M5 档位：手写 local 0 / learned 1 / builtin 2 / 无策略 local 3）",
      ranks.get(plain["id"]) == 3 and ranks.get(learned_id) == 1
      and ranks.get(plain["id"]) > ranks.get(learned_id)
      and st4.matcher.match_one("PYTHON_DEP")["id"] == manual4[0]["id"],
      f"ranks={ranks}")

A4 = analyze("Bash", {"command": "python app.py"}, PY_FAIL)
learned_entry = st4.experiences.get(learned_id)
dec4 = decide(diagnose(A4, context=None), experience=learned_entry, context=None)
check("L9 ★安全性：学到的新经验使 5D 判 **INJECT**，**不授予 AUTO_FIX**"
      "（mode=inject；这里把 learned 经验**直接**交给 5D，不经过 matcher —— 结论与选谁无关）",
      dec4.decision == "INJECT" and dec4.repair_verdict == "DENY"
      and dec4.next_stage == "inject" and dec4.policy_source == "local",
      f"{dec4.decision}/{dec4.repair_verdict}/{dec4.reason_codes}")
st4.close()

# ===========================================================================
# L10 / L11：真实链路 + 二次匹配
# ===========================================================================
root5, proj5 = make_root()
rid5 = prepare_approved(root5, proj5)
rc5a, out5a = run_cli(root5, "run", rid5, "--project-root", proj5)
st5 = ResolutionStore(root5)
lg5 = learned(st5)
check("L10 真实链路（子进程）：hook → 待确认 → approve → run → **VERIFIED → 经验入库**",
      rc5a == 0 and "VERIFIED" in out5a and len(lg5) == 1,
      f"rc={rc5a} learned={[e['id'] for e in lg5]}")

# 第二次同类失败：走真实 hook。
# Milestone 5 之后：手写的 local 只要还在，它就恒定优先（用户配置不被学习产物旁路）。
run_hook(root5, proj5)
time.sleep(0.2)
st5b = ResolutionStore(root5)
p = os.path.join(root5, "runtime", "hook.log")


def _pipeline_rows():
    return [json.loads(l) for l in io.open(p, encoding="utf-8", errors="replace")
            if l.strip() and json.loads(l).get("kind") == "pipeline"]


rows = _pipeline_rows()
check("L11a ★M5 仲裁（真实 hook）：手写的 local 仍在时命中的是**它**，decision 保持 AUTO_FIX",
      rows[-1].get("experience_id") not in (None, lg5[0]["id"])
      and rows[-1].get("decision") == "AUTO_FIX",
      f"hit={rows[-1].get('experience_id')} decision={rows[-1].get('decision')}")

# 移除手写的 local → 学到的经验接手（且只可能 INJECT）
for e in st5b.experiences.list("local"):
    if not E.is_learned(e):
        st5b.experiences.delete_local(e["id"])
st5b.close()

run_hook(root5, proj5)
time.sleep(0.2)
st5b = ResolutionStore(root5)
rows = _pipeline_rows()
hit = st5b.matcher.match_one("PYTHON_DEP")
check("L11 ★二次匹配：移除手写的 local 之后，matcher 命中**学到的经验**（而不是 builtin），"
      "且只判 INJECT（权限没有被扩大）",
      hit is not None and hit["id"] == lg5[0]["id"]
      and rows[-1].get("experience_id") == lg5[0]["id"]
      and rows[-1].get("context_verdict") == "INJECT"
      and rows[-1].get("decision") == "INJECT",
      f"hit={hit and hit['id']} log_exp={rows[-1].get('experience_id') if rows else None} "
      f"decision={rows[-1].get('decision') if rows else None}")
st5b.close()
st5.close()

# ---------------------------------------------------------------------------
for d in TMPDIRS:
    shutil.rmtree(d, ignore_errors=True)

n_pass = sum(1 for _, c, _ in results if c)
print(f"\n===== {n_pass}/{len(results)} PASS =====")
sys.exit(0 if n_pass == len(results) else 1)
