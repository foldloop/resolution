#!/usr/bin/env python3
"""M7 · P1-3 匹配器容错对齐 —— `CategoryMatcher` 坏行跳过（**失败测试**）。

范围：`core/store/repositories/experiences.py` 的 `CategoryMatcher._rows()`
      改为走与 `ExperienceRepo.list()/get()` **同一护栏**（`_try_row_to_exp`）。
**只做容错对齐**：不碰 decision / trust / pipeline / schema，
      不改选取次序（`order_entries` 仍唯一），不新增排序实现。

────────────────────────────────────────────────────────────────────────
为什么这是缺陷（P1-3 的立论）
────────────────────────────────────────────────────────────────────────
同一层（`core/store/repositories/experiences.py`）里，三条读写路径对"坏行"的处理不一致：
  · `ExperienceRepo.list()` / `.get()`  → **跳过坏行**（M6 Part 10 已修）
  · `repairs.confirmations()`           → **跳过坏行**（D10 / D10b 已立契约）
  · `CategoryMatcher._rows()`           → **裸抛**（`json.loads` 直接爆）
JSONL 侧 `core.experience._load_jsonl` 也是"坏行跳过"（E13 立契约）。
⇒ 只有 `CategoryMatcher` 一条路径是例外，与另外三条**不同契约**。

后果：**一条坏行让整个 category 的匹配失效** —— 同类别里完好的 builtin 经验一起
被埋掉（实测：`dependency` 类插入一条 `hints` 非法 JSON 的 local，
`match_one("PYTHON_DEP")` 抛 `JSONDecodeError`，而它本该返回 `builtin-python-dep`）。
方向上是"少注入/少授权"，不产生越权；但它是**静默的能力丧失**：
hook 的 3 个调用点都 `except Exception: pass`，连一行日志都不会留。

────────────────────────────────────────────────────────────────────────
契约（刻意很窄）
────────────────────────────────────────────────────────────────────────
C1 行对象转换失败（非法 JSON 的 common_causes / checks / hints）⇒ 该行**被跳过**，
   不参与匹配，也**不阻塞**同类别其余行。
C2 跳过坏行后，同类别里"本来会胜出"的好行仍被正确选中（rank 规则一字不动）。
C3 `match()` 在坏行存在时**不抛异常**，返回剩余好行；坏行 id 不出现在结果里。
C4 整类只有一条坏行 ⇒ `match_one()` 返回 `None`（等价于"无匹配"），**不是异常**。
C5 坏行只影响它自己所在的 category，跨类隔离。
C6 与 JSONL 侧**同契约**：等价数据下，两侧 `match()` 得到的 id 集合一致。
C7 与 `ExperienceRepo.list()` **同口径**：同一副本、同一坏行，两者都跳过、都不抛。
C8 坏行**只读容错**：事后原文逐字节不变（不删除、不改写、不"修复"）。
C9 干净库零回归：13 个 failure_type 全部仍可匹配到 builtin。

────────────────────────────────────────────────────────────────────────
护栏（现在必须绿，实现后不得被破坏）
────────────────────────────────────────────────────────────────────────
H1 未知 failure_type ⇒ `match()` 返回 `[]` / `match_one()` 返回 `None`（既有语义不变）。
H2 **查询层错误必须照旧冒出**：`conn.execute` 抛 `OperationalError` 时 `match()` 必须抛
   —— 本项**只包"行 → dict"这一步**，绝不把"数据层不可用"也吞成"无匹配"。
H3 `CategoryMatcher` 仍不含自己的排序实现（源码无 `sorted(` / `.sort(` / `ORDER BY`），
   且仍然只经 `order_entries(self._rows(` 出结果（与 test_arbitration A19b 同一条不变量）。
H4 `match_one()` 恒等于 `match()[0]`（两者一致性不变）。
H5 行的 SELECT 仍**参数化**（无字符串拼接 SQL）。
H6 `_row_to_exp` 对**完好行**的返回形状不变（8 个字段齐全、列表字段已反序列化、
   `repair_policy` 已是 dict|None）—— 本项只加过滤，不改转换语义。
"""

import json
import os
import shutil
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

from core.experience import TYPE_TO_CATEGORY, ExperienceMatcher          # noqa: E402
from core.store import ResolutionStore                                    # noqa: E402
from core.store.repositories.experiences import CategoryMatcher, _row_to_exp  # noqa: E402

results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f"  | {detail}" if detail and not ok else ""))


# ---------------------------------------------------------------------------
# 脚手架
# ---------------------------------------------------------------------------
def make_root():
    tmp = tempfile.mkdtemp(prefix="rslv-p13-")
    os.makedirs(os.path.join(tmp, "data", "experiences"), exist_ok=True)
    os.makedirs(os.path.join(tmp, "data", "failures"), exist_ok=True)
    shutil.copy(os.path.join(CODE_ROOT, "data", "experiences", "builtin.jsonl"),
                os.path.join(tmp, "data", "experiences", "builtin.jsonl"))
    open(os.path.join(tmp, "data", "experiences", "local.jsonl"), "w", encoding="utf-8").close()
    return tmp


def raw_sql(root, stmt, *args):
    """模拟**外部直写**（人工改库 / 磁盘损坏 / 第三方工具）——不经产品写入路径。"""
    c = sqlite3.connect(os.path.join(root, "resolution.db"))
    try:
        c.execute(stmt, args)
        c.commit()
    finally:
        c.close()


def raw_read(root, stmt, *args):
    c = sqlite3.connect(os.path.join(root, "resolution.db"))
    try:
        return c.execute(stmt, args).fetchone()
    finally:
        c.close()


GOOD_LOCAL = {"id": "local-good-x", "category": "dependency", "title": "好行",
              "common_causes": ["原因"], "checks": ["检查"], "hints": ["提示"],
              # ★ 必须带 policy（= selection_rank 0）才会被 match_one 选中；
              #   不带的话 builtin（rank 2）本就该胜出，断言就测不到"整类是否还活着"。
              "repair_policy": {"mode": "inject"}}
BAD_ID = "local-bad-x"


def tree(tag, bad_column="{broken json", bad_value=None, with_good=True):
    """造一棵树：builtin 种子 + （可选）好 local + 一条坏行。

    坏行 = 直接 INSERT 一个**列值非法**的 local 行（`hints` 里的 JSON 解不开）。
    """
    root = make_root()
    st = ResolutionStore(root)
    if with_good:
        st.experiences.create_local(dict(GOOD_LOCAL))
    st.close()
    raw_sql(root,
            "INSERT INTO experiences (id, source, category, title, common_causes, checks, "
            "hints, repair_policy, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            BAD_ID, "local", "dependency", "坏行", "[]", "[]",
            bad_value if bad_value is not None else bad_column, None, "2026-10-03", "2026-10-03")
    return root


def safe_match(root, ft):
    """返回 (ids|None, one_id|None, exc|None)。**任何**未来接口调用都包住 ⇒ 红阶段可跑完。"""
    try:
        st = ResolutionStore(root)
    except Exception as e:                                   # noqa: BLE001
        return None, None, "OPEN %s: %s" % (type(e).__name__, e)
    try:
        try:
            items = st.matcher.match(ft)
            ids = [e.get("id") for e in items]
        except Exception as e:                               # noqa: BLE001
            ids, exc_m = None, "%s: %s" % (type(e).__name__, e)
        else:
            exc_m = None
        try:
            one = st.matcher.match_one(ft)
            one_id = (one or {}).get("id")
        except Exception as e:                               # noqa: BLE001
            one_id, exc_o = None, "%s: %s" % (type(e).__name__, e)
        else:
            exc_o = None
        listed = None
        try:
            listed = [e.get("id") for e in st.experiences.list()]
        except Exception:                                    # noqa: BLE001
            pass
        return ids, one_id, (exc_m or exc_o), listed
    finally:
        st.close()


print("\n" + "=" * 78)
print("C1–C3 / C7：坏行被跳过、好行仍可用、两边口径一致")
print("=" * 78)
C1_TAG = "C1 common_causes 非法 JSON"
_cases = [
    ("C1 common_causes", "common_causes", "{broken json"),
    ("C2 checks", "checks", "{broken json"),
    ("C3 hints", "hints", "{broken json"),
]
_roots = {}
for tag, col, val in _cases:
    r = tree(tag, col, val)
    _roots[tag] = r
    ids, one, exc, listed = safe_match(r, "PYTHON_DEP")
    ok = (exc is None and ids is not None and BAD_ID not in ids and one == "local-good-x")
    check("%s 非法 JSON：坏行 %s 被跳过、好行 local-good-x 仍被选中"
          % (tag, col), ok,
          "one=%r exc=%r ids=%r listed=%r" % (one, exc, ids, listed))

_ids, _one, _exc, _listed = safe_match(_roots["C1 common_causes"], "PYTHON_DEP")
check("C1b 坏行 id 不出现在 match() 结果里（坏行 = 不参与匹配）",
      _ids is not None and BAD_ID not in _ids, "ids=%r exc=%r" % (_ids, _exc))
check("C2b 跳过坏行后剩余条目的**选取次序不变**（带 policy 的好行仍排在 builtin 之前）",
      _ids == ["local-good-x", "builtin-python-dep"], "ids=%r" % (_ids,))
check("C3b match() 在坏行存在时不抛异常（整类不再因一条坏行失效）",
      _exc is None, "exc=%r" % (_exc,))
check("C7 与 ExperienceRepo.list() 同口径：同一副本上 list() 与 match() 都跳过坏行、都不抛",
      _listed is not None and BAD_ID not in _listed and _ids is not None
      and BAD_ID not in _ids and _exc is None,
      "listed=%r ids=%r exc=%r" % (_listed, _ids, _exc))

print("\n" + "=" * 78)
print("C4：整类只有一条坏行 ⇒ 无匹配（None），不是异常")
print("=" * 78)
_root_only = tree("only-bad", with_good=False)
raw_sql(_root_only, "UPDATE experiences SET hints = ? WHERE id = ?", "{broken", "builtin-python-dep")
_ids4, _one4, _exc4, _l4 = safe_match(_root_only, "PYTHON_DEP")
check("C4 唯一行坏掉 ⇒ match_one() 返回 None（无匹配），match() 返回 [] —— 都不抛",
      _exc4 is None and _one4 is None and _ids4 == [],
      "one=%r ids=%r exc=%r" % (_one4, _ids4, _exc4))

print("\n" + "=" * 78)
print("C5：跨类隔离 —— 坏行只影响它自己的 category")
print("=" * 78)
_other = {}
for ft in sorted(TYPE_TO_CATEGORY):
    if TYPE_TO_CATEGORY[ft] == "dependency":
        continue
    _i, _o, _e, _x = safe_match(_roots["C3 hints"], ft)
    _other[ft] = (_o, _e)
_bad5 = {k: v for k, v in _other.items() if v[1] or v[0] is None}
check("C5 dependency 类有坏行时，其余 7 个类别（10 个 failure_type）全部不受影响",
      not _bad5, "异常/未命中=%s" % (_bad5,))

print("\n" + "=" * 78)
print("C6 / C9 / H1 / H4：与 JSONL 侧同契约 + 干净库零回归")
print("=" * 78)
_jroot = os.path.join(tempfile.mkdtemp(prefix="rslv-p13-j-"), "root")
os.makedirs(os.path.join(_jroot, "data", "experiences"))
shutil.copy(os.path.join(CODE_ROOT, "data", "experiences", "builtin.jsonl"),
            os.path.join(_jroot, "data", "experiences", "builtin.jsonl"))
with open(os.path.join(_jroot, "data", "experiences", "local.jsonl"), "w", encoding="utf-8") as f:
    f.write("{broken json!!!\n")                                  # 等价坏行：整行解不开
    f.write(json.dumps(GOOD_LOCAL, ensure_ascii=False) + "\n")     # 等价好行
try:
    _jids = sorted(e["id"] for e in ExperienceMatcher(_jroot).match("PYTHON_DEP"))
except Exception as e:                                            # noqa: BLE001
    _jids, _jexc = None, "%s: %s" % (type(e).__name__, e)
else:
    _jexc = None
_sids = None if _ids is None else sorted(_ids)
check("C6 与 JSONL 侧同契约：等价数据下两侧 match('PYTHON_DEP') 的 id 集合一致",
      _jexc is None and _sids is not None and _jids == _sids,
      "jsonl=%r sqlite=%r jsonl_exc=%r sqlite_exc=%r" % (_jids, _sids, _jexc, _exc))

_clean = make_root()
_cids, _cone, _cexc, _clist = safe_match(_clean, "PYTHON_DEP")
_miss9 = []
for ft in sorted(TYPE_TO_CATEGORY):
    _i, _o, _e, _x = safe_match(_clean, ft)
    if _e or _o is None:
        _miss9.append((ft, _e or "None"))
check("C9 干净库零回归：13 个 failure_type 全部仍可匹配到 builtin",
      not _miss9, "未命中=%s" % (_miss9,))

_i1, _o1, _e1, _x1 = safe_match(_clean, "COMPLETELY_UNKNOWN_TYPE")
check("H1 未知 failure_type ⇒ match()=[] / match_one()=None（既有语义不变）",
      _e1 is None and _o1 is None and _i1 == [], "one=%r ids=%r exc=%r" % (_o1, _i1, _e1))

_sth = ResolutionStore(_clean)
try:
    _ok4 = all((_sth.matcher.match_one(ft) or {}).get("id")
               == (_sth.matcher.match(ft)[0] if _sth.matcher.match(ft) else {}).get("id")
               for ft in sorted(TYPE_TO_CATEGORY))
finally:
    _sth.close()
check("H4 match_one() 恒等于 match()[0]（两者一致性不变）", _ok4)

print("\n" + "=" * 78)
print("C8：坏行只读容错 —— 原文逐字节不变")
print("=" * 78)
_before = raw_read(_roots["C3 hints"], "SELECT hints FROM experiences WHERE id = ?", BAD_ID)[0]
_after = raw_read(_roots["C3 hints"], "SELECT hints FROM experiences WHERE id = ?", BAD_ID)[0]
_n_before = raw_read(_roots["C3 hints"], "SELECT COUNT(*) FROM experiences")[0]
check("C8 坏行原文逐字节未变（不删除 / 不改写 / 不静默'修复'）",
      _before == _after == "{broken json" and _n_before == 8 + 2,
      "before=%r after=%r rows=%s（期望 8 builtin + 1 好 local + 1 坏 local）"
      % (_before, _after, _n_before))

print("\n" + "=" * 78)
print("H2 / H3 / H5 / H6：护栏（现在必须绿）")
print("=" * 78)


class _BoomConn:
    """conn.execute 一律抛 —— 模拟"数据层不可用"。"""

    def execute(self, *a, **k):
        raise sqlite3.OperationalError("database is locked")


_boom_raised = None
try:
    CategoryMatcher(_BoomConn(), TYPE_TO_CATEGORY).match("PYTHON_DEP")
    _boom_raised = False
except sqlite3.OperationalError:
    _boom_raised = True
except Exception as e:                                            # noqa: BLE001
    _boom_raised = "%s: %s" % (type(e).__name__, e)
check("H2 查询层错误照旧冒出（只包'行→dict'，不把'数据层不可用'吞成'无匹配'）",
      _boom_raised is True, "raised=%r" % (_boom_raised,))

_src = open(os.path.join(CODE_ROOT, "core", "store", "repositories",
                         "experiences.py"), encoding="utf-8").read()
_cm = _src.split("class CategoryMatcher")[1]
check("H3 CategoryMatcher 仍无自己的排序实现，且仍只经 order_entries(self._rows( 出结果",
      "order_entries(self._rows(" in _cm
      and "sorted(" not in _cm and ".sort(" not in _cm and "ORDER BY" not in _cm)

_rows_body = _cm.split("def _rows")[1].split("def match")[0]
check("H5 行的 SELECT 仍参数化（无字符串拼接）",
      "SELECT * FROM experiences WHERE category = ?" in _rows_body
      and " + " not in _rows_body and "%s" not in _rows_body,
      "body=%r" % (_rows_body[:200],))

_st2 = ResolutionStore(_clean)
try:
    _e = _st2.matcher.match_one("PYTHON_DEP")
finally:
    _st2.close()
check("H6 _row_to_exp 对完好行的返回形状不变（8 字段齐全 / 列表已反序列化 / policy 已归一）",
      isinstance(_e, dict) and set(_e) == {"id", "source", "category", "title", "common_causes",
                                          "checks", "hints", "repair_policy", "created_at",
                                          "updated_at"}
      and all(isinstance(_e[k], list) for k in ("common_causes", "checks", "hints"))
      and _row_to_exp({"id": "x", "source": "local", "category": "dependency", "title": "t",
                       "common_causes": '["c"]', "checks": '[]', "hints": '["h"]',
                       "repair_policy": '{"mode":"inject"}', "created_at": "d",
                       "updated_at": "d"})["repair_policy"] == {"mode": "inject"},
      "one=%r" % (_e,))

# ═════════════════ 汇总 ═════════════════
n_pass = sum(1 for _, c_, _ in results if c_)
CONTRACT = {"C1", "C2", "C3", "C4", "C5", "C6", "C7", "C8", "C9"}
GUARDS = {"H1", "H2", "H3", "H4", "H5", "H6"}
print("\n契约 %d 条未通过：%s"
      % (len(CONTRACT), [n for n, ok, _ in results if n.split()[0].split("b")[0] in CONTRACT and not ok] or "无"))
print("护栏被破坏：%s"
      % ([n for n, ok, _ in results if n.split()[0] in GUARDS and not ok] or "无"))
print(f"\n===== {n_pass}/{len(results)} PASS =====")
sys.exit(0 if n_pass == len(results) else 1)
