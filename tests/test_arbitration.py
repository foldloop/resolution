#!/usr/bin/env python3
"""Milestone 5 测试：经验仲裁（Experience Arbitration）—— 正式解决 R1。

R1 是什么
---------
`selection_rank`（方案 C）把"local 且声明了 repair_policy"整档都算作 rank 0，
组内再按 `id` 升序。于是**手写的 local** 与**学出来的 learned** 落在同一档里，
而 `learned-` 的字典序恒小于 `local-` ⇒ 学出来的经验会**抢走用户明确配置的那条**。
后果：同类失败第二次起，5D 的修复轴从 `ALLOW` 退回 `DENY`（`AUTO_FIX → INJECT`）。

覆盖 A1–A20（对应 spec 的 Case 1–9）：
  A1ⓒ1/A2ⓒ2  手写 local + learned（都带 policy）→ 必须选手写 local（先跑必失败）
  A3          手写 local 的 id 字典序远大于 learned → 仍必须选手写 local
  A4ⓒ3        builtin + learned → 选 learned（**并证明两者权限等价**：都不可能是 AUTO_FIX）
  A5ⓒ4        local 无 policy + learned 有 policy → 选 learned（fail-safe 语义保持）
  A6          local 声明了非法 policy + builtin → 仍选 local（原 fail-safe 不被破坏）
  A7ⓒ5        两个手写 local → 保持既有确定性（id 升序，与输入顺序无关）
  A8ⓒ6        两个 learned → 保持既有确定性
  A9ⓒ7        没有手写 local 时，learned 正常被命中；没有 learned 时 builtin 正常被命中
  A10         无匹配类别 / 空输入 → 不猜
  A11ⓒ8       JSONL 与 SQLite 两侧 match / match_one 逐条一致（3 组输入）
  A12ⓒ9       13 个 failure_type 两侧 match_one 的 id 逐项一致
  A13         已知局限：手写但 id 以 learned- 开头的经验会被当作 learned（行为锁住并如实标注）
  A14         确定性 + 不修改输入
  A15         权限没有扩大：builder 生成的 learned 在真实判定里只会是 INJECT
  A16         **真实链路（in-process）**：有手写 local → 命中它且 AUTO_FIX；移除后 → 命中 learned 且 INJECT
  A17         修复没有伤到 builtin 的可达性（无 local 时 8 类仍全部可匹配）
  A18         selection_rank 的档位封闭 + 具体映射表被钉住
  A19         唯一规则：两个 matcher 都不含自己的排序实现
  A20         learned 前缀的定义一致（experience 与 experience_builder 不漂移）
"""

import io
import json
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
CODE_ROOT = os.path.abspath(os.path.join(HERE, ".."))
sys.path.insert(0, CODE_ROOT)

from core import experience as EXP  # noqa: E402
from core import experience_builder as EB  # noqa: E402
from core.decision import decide  # noqa: E402
from core.diagnosis import diagnose  # noqa: E402
from core.experience import ExperienceMatcher, TYPE_TO_CATEGORY, order_entries, selection_rank  # noqa: E402
from core.fingerprint import analyze  # noqa: E402
from core.store import ResolutionStore  # noqa: E402
from core.store.validation import CANONICAL_CATEGORIES  # noqa: E402

results = []


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f"  | {detail}" if detail and not ok else ""))


TMPDIRS = []


def _mkdir(prefix="rslv-m5-"):
    d = tempfile.mkdtemp(prefix=prefix)
    TMPDIRS.append(d)
    return d


# ---------------------------------------------------------------------------
# 经验构造
# ---------------------------------------------------------------------------

def exp(eid, category="dependency", source="local", policy=None, title=None):
    e = {
        "id": eid, "category": category, "title": title or ("经验 " + eid),
        "common_causes": ["c"], "checks": ["k"], "hints": ["h"],
        "source": source, "created_at": "2026-10-01",
    }
    if policy is not None:
        e["repair_policy"] = policy
    return e


POL_AUTOFIX = {"mode": "auto_fix_candidate", "required_preconditions": ["目标依赖已在声明文件中存在"]}
POL_INJECT = {"mode": "inject", "required_preconditions": []}

#: 真实运行里出现的那一对：学出来的 id 字典序**小于**手写 id（这正是 R1 的触发条件）
MANUAL = exp("local-demo-autofix", policy=POL_AUTOFIX)
LEARNED = exp(EB.experience_id_for("dependency|PY_INSTALL_FROM_DECLARATION|python"),
              policy=POL_INJECT)          # learned-<12hex>，字典序 < local-
BUILTIN = exp("builtin-dependency", source="builtin")


def jsonl_root(builtin, local):
    root = _mkdir()
    d = os.path.join(root, "data", "experiences")
    os.makedirs(d)
    with io.open(os.path.join(d, "builtin.jsonl"), "w", encoding="utf-8", newline="\n") as fh:
        for e in builtin:
            fh.write(json.dumps(e, ensure_ascii=False) + "\n")
    with io.open(os.path.join(d, "local.jsonl"), "w", encoding="utf-8", newline="\n") as fh:
        for e in local:
            fh.write(json.dumps(e, ensure_ascii=False) + "\n")
    return root


def store_root(builtin, local):
    """两侧同源：builtin 走种子文件，local 走正式写入 API。"""
    root = _mkdir()
    d = os.path.join(root, "data", "experiences")
    os.makedirs(d)
    os.makedirs(os.path.join(root, "data", "failures"))
    os.makedirs(os.path.join(root, "data", "events"))
    os.makedirs(os.path.join(root, "runtime"))
    with io.open(os.path.join(d, "builtin.jsonl"), "w", encoding="utf-8", newline="\n") as fh:
        for e in builtin:
            fh.write(json.dumps(e, ensure_ascii=False) + "\n")
    store = ResolutionStore(root)
    for e in local:
        payload = {k: v for k, v in e.items() if k not in ("source", "created_at")}
        store.experiences.create_local(payload)
    return store, root


def one_ids(entries):
    return [e.get("id") for e in order_entries(entries)]


# ===========================================================================
# A1–A3 / Case 1–2：手写 local 必须压过 learned
# ===========================================================================
both = [LEARNED, MANUAL]

check("A1（Case 1）手写 local + learned（同类别、都有 policy）→ 选手写 local",
      one_ids(both)[0] == MANUAL["id"],
      f"顺序={one_ids(both)}")

check("A2（Case 2）且学出来的 id 字典序更小（R1 的触发条件）→ 仍选手写 local",
      LEARNED["id"] < MANUAL["id"] and one_ids(list(reversed(both)))[0] == MANUAL["id"],
      f"learned={LEARNED['id']} < manual={MANUAL['id']}；顺序={one_ids(list(reversed(both)))}")

FAR = exp("zzzz-manual-policy", policy=POL_AUTOFIX)
check("A3 手写 local 的 id 远大于 learned → 仍选手写 local（不是靠 id 偶然赢）",
      one_ids([LEARNED, FAR]) == [FAR["id"], LEARNED["id"]],
      f"顺序={one_ids([LEARNED, FAR])}")

# ===========================================================================
# A4 / Case 3：builtin 与 learned —— 保持既有相对次序，并证明权限等价
# ===========================================================================
ids_bl = one_ids([BUILTIN, LEARNED])
check("A4a（Case 3）builtin + learned → 选 learned（保持现行相对次序，见理由）",
      ids_bl == [LEARNED["id"], BUILTIN["id"]], f"顺序={ids_bl}")

PY_FAIL = ("Traceback (most recent call last):\n  File \"app.py\", line 1, in <module>\n"
           "    import requests\nModuleNotFoundError: No module named 'requests'\n")
_A = analyze("Bash", {"command": "python app.py"}, PY_FAIL)
_DIAG = diagnose(_A, context={"project_root": "x"})
_D_BUILTIN = decide(_DIAG, experience=BUILTIN)
_D_LEARNED = decide(_DIAG, experience=LEARNED)
check("A4b 权威等价：选 builtin 与选 learned 得到**同样的两轴与同样的 decision**"
      "（都是 INJECT/DENY，都不是 AUTO_FIX）—— 换谁都不会放宽权限",
      (_D_BUILTIN.context_verdict, _D_BUILTIN.repair_verdict, _D_BUILTIN.decision)
      == (_D_LEARNED.context_verdict, _D_LEARNED.repair_verdict, _D_LEARNED.decision)
      == ("INJECT", "DENY", "INJECT"),
      f"builtin={_D_BUILTIN.decision}/{_D_BUILTIN.repair_verdict} "
      f"learned={_D_LEARNED.decision}/{_D_LEARNED.repair_verdict}")
# ===========================================================================
# A5–A6 / Case 4：fail-safe 语义保持不变
# ===========================================================================
NOPOL = exp("local-no-policy")
check("A5（Case 4）local 无 policy + learned 有 policy → 选 learned（未声明策略的 local 不抢占）",
      one_ids([NOPOL, LEARNED])[0] == LEARNED["id"],
      f"顺序={one_ids([NOPOL, LEARNED])}")

BADPOL = exp("local-bad-policy", policy="这不是 dict")     # JSONL 侧允许，5D 会判 POLICY_INVALID
check("A6 local 声明了**非法** policy + builtin → 仍选 local（原 fail-safe 语义未被破坏："
      "「用户声明了却当没看见」是更危险的读法）",
      one_ids([BADPOL, BUILTIN])[0] == BADPOL["id"],
      f"顺序={one_ids([BADPOL, BUILTIN])}")

# ===========================================================================
# A7–A9 / Case 5–7：同档确定性 + 降级链
# ===========================================================================
M1 = exp("local-aaa", policy=POL_AUTOFIX)
M2 = exp("local-bbb", policy=POL_INJECT)
check("A7（Case 5）两个手写 local → id 升序，且与输入顺序无关",
      one_ids([M2, M1]) == one_ids([M1, M2]) == ["local-aaa", "local-bbb"],
      f"{one_ids([M2, M1])} / {one_ids([M1, M2])}")

L1 = exp("learned-000000000001", policy=POL_INJECT)
L2 = exp("learned-000000000002", policy=POL_AUTOFIX)
check("A8（Case 6）两个 learned → id 升序，且与输入顺序无关",
      one_ids([L2, L1]) == one_ids([L1, L2]) == ["learned-000000000001", "learned-000000000002"],
      f"{one_ids([L2, L1])} / {one_ids([L1, L2])}")

check("A9a（Case 7）没有手写 local → learned 正常被命中（learned 胜 builtin）",
      one_ids([BUILTIN, LEARNED])[0] == LEARNED["id"])
check("A9b 没有 learned → builtin 正常被命中", one_ids([BUILTIN, NOPOL])[0] == BUILTIN["id"])
check("A9c 三者都在 → 顺序恒为 手写 > learned > builtin > 无策略 local",
      one_ids([NOPOL, BUILTIN, LEARNED, MANUAL])
      == [MANUAL["id"], LEARNED["id"], BUILTIN["id"], NOPOL["id"]],
      f"顺序={one_ids([NOPOL, BUILTIN, LEARNED, MANUAL])}")

# ===========================================================================
# A10 不猜
# ===========================================================================
check("A10a 空列表 → 空", order_entries([]) == [])
check("A10b 未知 failure_type 不匹配",
      ExperienceMatcher(jsonl_root([BUILTIN], [MANUAL])).match_one("NO_SUCH_TYPE") is None)

# ===========================================================================
# A11–A12 / Case 8–9：JSONL 与 SQLite 必须完全一致
# ===========================================================================
REAL_BUILTIN = []
with io.open(os.path.join(CODE_ROOT, "data", "experiences", "builtin.jsonl"),
             encoding="utf-8") as fh:
    for line in fh:
        if line.strip():
            REAL_BUILTIN.append(json.loads(line))

CASES = {
    "手写+learned": ([BUILTIN], [MANUAL, LEARNED]),
    "全档": ([BUILTIN], [NOPOL, MANUAL, LEARNED]),
    "只有learned": ([BUILTIN], [LEARNED]),
}
_parity, _orders = [], {}
for tag, (bi, lo) in CASES.items():
    jr = jsonl_root(bi, lo)
    jm = ExperienceMatcher(jr)
    rs, sr = store_root(bi, lo)
    jo = [e["id"] for e in jm.match("PYTHON_DEP")]
    so = [e["id"] for e in rs.matcher.match("PYTHON_DEP")]
    _orders[tag] = so
    _parity.append(jo == so
                   and (jm.match_one("PYTHON_DEP") or {}).get("id")
                   == (rs.matcher.match_one("PYTHON_DEP") or {}).get("id"))
    rs.close()
check("A11（Case 8）JSONL 与 SQLite 的 match 顺序 / match_one 逐项一致（3 组输入）",
      all(_parity), f"orders={_orders}")

check("A12a 仲裁结果在两侧都正确（手写 local 第一）",
      all(o and o[0] == MANUAL["id"] for t, o in _orders.items() if t != "只有learned")
      and _orders["只有learned"][0] == LEARNED["id"],
      f"orders={_orders}")

_jr12 = jsonl_root(REAL_BUILTIN, [MANUAL, LEARNED])
_rs12, _sr12 = store_root(REAL_BUILTIN, [MANUAL, LEARNED])
_mismatch = {}
for ft in sorted(TYPE_TO_CATEGORY):
    j = (ExperienceMatcher(_jr12).match_one(ft) or {}).get("id")
    s = (_rs12.matcher.match_one(ft) or {}).get("id")
    if j != s:
        _mismatch[ft] = (j, s)
_rs12.close()
check("A12b（Case 9）13 个 failure_type 两侧 match_one 的 id 逐项一致",
      not _mismatch and len(TYPE_TO_CATEGORY) == 13, f"mismatch={_mismatch}")

_builtin_cats = {e.get("category") for e in REAL_BUILTIN}
check("A4c 依据（为什么不把 builtin 排在 learned 之上）：随分发的 builtin 覆盖**全部** "
      "canonical 类别，而 local 的 category 也被限制在这 8 类 —— 若 builtin 压过 learned，"
      "learned 将**永远**选不中，学习闭环与 Case 7 同时失效",
      _builtin_cats == set(CANONICAL_CATEGORIES) and len(CANONICAL_CATEGORIES) == 8,
      f"builtin={sorted(_builtin_cats)}")

# ===========================================================================
# A13 已知局限（如实锁住）
# ===========================================================================
FAKE_MANUAL = exp("learned-手写但这样命名", policy=POL_AUTOFIX)
check("A13 已知局限：手写经验若 id 以 learned- 开头，会被当作学习产物（降一档）"
      "—— 识别依据是既有的 id 命名约定（无 schema 变更），如实记录",
      one_ids([FAKE_MANUAL, LEARNED])[0] == LEARNED["id"]
      and EXP.is_learned(FAKE_MANUAL) is True,
      f"顺序={one_ids([FAKE_MANUAL, LEARNED])}")

# ===========================================================================
# A14 确定性 / 不改输入
# ===========================================================================
_src = [LEARNED, MANUAL, BUILTIN]
_snapshot = json.dumps(_src, ensure_ascii=False, sort_keys=True)
_r1, _r2 = one_ids(_src), one_ids(_src)
check("A14a 确定性：同一输入多次调用结果一致", _r1 == _r2)
check("A14b 不修改输入（纯函数）", json.dumps(_src, ensure_ascii=False, sort_keys=True) == _snapshot)

# ===========================================================================
# A15 权限没有扩大
# ===========================================================================
_B = EB.build_experience({
    "outcome": "VERIFIED", "category": "dependency",
    "action_kind": "PY_INSTALL_FROM_DECLARATION", "ecosystem": "python",
    "target_name": "requests", "verified_at": "2026-10-01T12:00:00",
    "plan_id": "rp-x", "preconditions": ["目标依赖已在声明文件中存在"], "plan": {},
})[0]
_D_LEARNED_REAL = decide(_DIAG, experience=_B)
check("A15a builder 生成的经验只带 mode=inject（系统不会给自己发修复权）",
      (_B.get("repair_policy") or {}).get("mode") == "inject"
      and EB.LEARNED_POLICY_MODE == "inject",
      str(_B.get("repair_policy")))
check("A15b 拿真实 builder 产物去判定 → INJECT / DENY（绝不是 AUTO_FIX）",
      _D_LEARNED_REAL.decision == "INJECT" and _D_LEARNED_REAL.repair_verdict == "DENY",
      f"{_D_LEARNED_REAL.decision}/{_D_LEARNED_REAL.repair_verdict}")
check("A15c 本轮只**收紧**了 learned 的竞争位置：有手写 local 时它不再被选中",
      selection_rank(MANUAL) < selection_rank(LEARNED)
      and selection_rank(LEARNED) < selection_rank(BUILTIN)
      and selection_rank(BUILTIN) < selection_rank(NOPOL),
      f"{selection_rank(MANUAL)}/{selection_rank(LEARNED)}/"
      f"{selection_rank(BUILTIN)}/{selection_rank(NOPOL)}")

# ===========================================================================
# A16 Step 5：真实链路（in-process 版；真实 Hook 版见 demo/run_demo.py）
# ===========================================================================
_rs16, _sr16 = store_root(REAL_BUILTIN, [MANUAL, LEARNED])


def _pick_and_decide(store, ft="PYTHON_DEP"):
    picked = store.matcher.match_one(ft)
    return picked, decide(_DIAG, experience=picked)


_p1, _d1 = _pick_and_decide(_rs16)
check("A16a 真实 matcher 选中的是**手写 local**（不是 learned）",
      _p1 and _p1["id"] == MANUAL["id"], f"picked={_p1 and _p1['id']}")
check("A16b 决策为 AUTO_FIX（用户明确配置的策略生效）",
      _d1.decision == "AUTO_FIX" and _d1.repair_verdict == "ALLOW", _d1.decision)

_rs16.experiences.delete_local(MANUAL["id"])
_p2, _d2 = _pick_and_decide(_rs16)
check("A16c 移除手写 local 后，命中的是 learned",
      _p2 and _p2["id"] == LEARNED["id"], f"picked={_p2 and _p2['id']}")
check("A16d 而且 learned 仍然只是 INJECT（不是 AUTO_FIX）—— 权限没有被扩大",
      _d2.decision == "INJECT" and _d2.repair_verdict == "DENY",
      f"{_d2.decision}/{_d2.repair_verdict}")
_rs16.close()

# ===========================================================================
# A17 没伤到 builtin
# ===========================================================================
_rs17, _sr17 = store_root(REAL_BUILTIN, [])
_miss17 = [ft for ft in sorted(TYPE_TO_CATEGORY)
           if _rs17.matcher.match_one(ft) is None]
check("A17 无 local 时 8 个类别仍全部可匹配（修复没有让 builtin 失效）",
      not _miss17, f"missing={_miss17}")
_rs17.close()

# ===========================================================================
# A18 档位封闭 + 映射表钉住
# ===========================================================================
_RANK_MAP = {
    "手写 local + policy": (MANUAL, 0),
    "learned + policy": (LEARNED, 1),
    "builtin": (BUILTIN, 2),
    "local 无 policy": (NOPOL, 3),
    "未知 source": ({"id": "x", "source": "whatever"}, 3),
}
_bad18 = {k: selection_rank(e) for k, (e, want) in _RANK_MAP.items()
          if selection_rank(e) != want}
check("A18a selection_rank 的档位映射被钉住（0 手写 / 1 learned / 2 builtin / 3 其余）",
      not _bad18, f"不符={_bad18}")
check("A18b 值域封闭（只有 0–3 四档，新增档位必须显式改测试）",
      {selection_rank(e) for e, _ in _RANK_MAP.values()} == {0, 1, 2, 3})

# ===========================================================================
# A19 唯一规则
# ===========================================================================
_exp_src = io.open(os.path.join(CODE_ROOT, "core", "experience.py"), encoding="utf-8").read()
_sql_src = io.open(os.path.join(CODE_ROOT, "core", "store", "repositories", "experiences.py"),
                   encoding="utf-8").read()
check("A19a 规则仍只在 core/experience.py 定义一次（selection_rank / order_entries 都在那里）",
      "def selection_rank" in _exp_src and "def order_entries" in _exp_src
      and "def selection_rank" not in _sql_src and "def order_entries" not in _sql_src)
_cm_src = _sql_src.split("class CategoryMatcher")[1]      # 只看匹配路径，不看仓储的其他方法
check("A19b SQLite 侧的匹配路径只调用 order_entries，不含自己的排序实现"
      "（无 ORDER BY / sorted / .sort 分叉）",
      "order_entries(self._rows(" in _cm_src
      and "sorted(" not in _cm_src and ".sort(" not in _cm_src
      and "ORDER BY" not in _cm_src)

# ===========================================================================
# A20 learned 前缀定义一致（防两处漂移）
# ===========================================================================
check("A20a 前缀常量一致：core.experience 与 core.experience_builder 同值",
      EXP.LEARNED_ID_PREFIX == EB.EXPERIENCE_ID_PREFIX == "learned-",
      f"{EXP.LEARNED_ID_PREFIX} vs {EB.EXPERIENCE_ID_PREFIX}")
_samples = [{"id": "learned-abc"}, {"id": "local-x"}, {"id": ""}, {}, {"id": "learned"}]
check("A20b 两处 is_learned 在样本上判定一致",
      all(EXP.is_learned(s) == EB.is_learned(s) for s in _samples),
      str([(s.get("id"), EXP.is_learned(s), EB.is_learned(s)) for s in _samples]))

for d in TMPDIRS:
    shutil.rmtree(d, ignore_errors=True)

n_pass = sum(1 for _, c, _ in results if c)
print(f"\n===== {n_pass}/{len(results)} PASS =====")
sys.exit(0 if n_pass == len(results) else 1)
