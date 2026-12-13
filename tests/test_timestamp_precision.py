#!/usr/bin/env python3
"""M7 · P2-2 时间戳精细化 —— `created_at` / `updated_at` 从"只有日期"到"秒级"（**失败测试**）。

契约来源：`V0.1-Milestone7-Plan.md` L3（= `V0.1.1-M7-Step1-Scope-Inventory.md` 的 M7-P2-2）：
    「`created_at/updated_at` 从'只有日期'到'**可分辨同日多次 refresh**'；
      `created_at ≠ verified_at` 要能被表达」
问题来源：M7-C6（S1/S2 实测）—— 日期形时间戳导致**同日 refresh 完全不可见**，
且与系统里**既有**的秒级时间戳（`repairs.created_at` / `confirmation.now_iso()` /
`migrations._utcnow_iso()`，形态恒为 `%Y-%m-%dT%H:%M:%S`）**长度不同、不可比较**。

范围（最小改动）：
  * `core/store/repositories/experiences.py`：新增 `_now()`，替换**生成时间戳**的 5 处 `_today()`
    （`insert_builtin` 默认值 / `create_local` 的 created_at 默认值与 updated_at /
     `update_local` 的 updated_at / `create_local_batch` 的 now）。
  * `core/store/seed.py`：同形的兜底 `_now()`。
  * **`_gen_id()` 的 `_today()` 保留**——id 形态 `local-YYYYMMDD-xxxxxx` 是既有契约，不得被顺手改掉。

明确**不改**：
  * `data/experiences/builtin.jsonl`（8 条自带 `created_at: "2026-09-21"`，日期形）——
    它是**冻结数据**；调用方/数据文件**显式给出**的时间戳必须**原样沿用**，绝不被覆盖或改写。
  * schema / 列集合 / `EDITABLE_EXP_FIELDS` / `IMMUTABLE_EXP_FIELDS` / `validate_experience` 规则。
  * 六个冻结文件（`core/pipeline.py` / `core/decision.py` / `core/trust.py` / `serve.py` /
    `cli.py` / `repairs_view.py`）——判定与呈现层零改动。

────────────────────────────────────────────────────────────────────────
契约（红阶段必须全红；共 9 条）
────────────────────────────────────────────────────────────────────────
C1 `create_local` 未给 `created_at` 时，`created_at` 与 `updated_at` 均为**秒级**且相等。
C2 `update_local` 写回的 `updated_at` 为**秒级**。
C3 **同日两次 refresh 可分辨**：两次 `update_local`（真实间隔 ≥1s）的 `updated_at` **严格递增**。
C4 refresh 后 `updated_at` **严格大于** `created_at`（日期形下恒等 ⇒ 红）。
C5 `create_local_batch` 未给 `created_at` 的条目 → 秒级，且 `created_at == updated_at`。
C6 `insert_builtin` **未**给 `created_at` 时，默认时间戳为**秒级**（给了则沿用，见 H2）。
C7 **与既有秒级约定同形**：长度 19、带 `T`、可用 `%Y-%m-%dT%H:%M:%S` 解析，且与
   `core.confirmation.now_iso()` 的长度/形态一致（同一尺度）。
C8 **可与既有确认单时间戳比较**（"`created_at ≠ verified_at` 要能被表达"）：
   刷新发生在确认单时间戳之后 ⇒ 字典序 `updated_at > now_iso()` 成立（M7-C6 的最小可判定形式）。
C9 多次 refresh 的 `updated_at` **单调不减**，且 2 次 refresh 至少产生 **2 个不同值**。

────────────────────────────────────────────────────────────────────────
护栏（现在必须绿，实现后不得被破坏；共 7 条）
────────────────────────────────────────────────────────────────────────
H1 `created_at` 仍是**不可变**字段（编辑时改它 → 400）。
H2 **调用方给的时间戳原样沿用**：`create_local` / `insert_builtin` 显式给 `created_at`
   （含日期形的 legacy 值）→ 落库逐字符不变（保护冻结数据 `builtin.jsonl` 的语义）。
H3 `EDITABLE_EXP_FIELDS` / `IMMUTABLE_EXP_FIELDS`**集合不变**。
H4 `experiences` 表**列集合不变**（无新列），且仓储返回的经验**键集合稳定**（10 键）。
H5 `validate_experience` 对 `created_at` 的规则**不变**（空串 / 非字符串 → 报错；任意非空串 → 通过）。
H6 六个冻结文件源码里**不出现 `_now(`**（判定与呈现层零改动）。
H7 `_gen_id()` 形态不变：`local-<8 位日期>-<6 位 hex>`（防"顺手把 id 也改成秒级"）。
"""

import datetime
import json
import os
import re
import shutil
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
CODE_ROOT = os.path.abspath(os.path.join(HERE, ".."))
sys.path.insert(0, CODE_ROOT)

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

from core.confirmation import now_iso                       # noqa: E402
from core.store import ResolutionStore                      # noqa: E402
from core.store.validation import (                         # noqa: E402
    EDITABLE_EXP_FIELDS,
    IMMUTABLE_EXP_FIELDS,
    validate_experience,
)

results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f"  | {detail}" if detail and not ok else ""))


#: 秒级形态（与 repairs.py / confirmation.now_iso / migrations._utcnow_iso 同一个）
SECONDS_FORMAT = r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}$"
#: 既有基线：experiences 列集合（不得新增）
BASE_EXP_COLUMNS = ["id", "source", "category", "title", "common_causes", "checks", "hints",
                    "repair_policy", "created_at", "updated_at"]
#: 既有基线：仓储返回的经验键集合
BASE_EXP_KEYS = set(BASE_EXP_COLUMNS)


def is_seconds(ts):
    return isinstance(ts, str) and re.fullmatch(SECONDS_FORMAT, ts) is not None


def make_root():
    tmp = tempfile.mkdtemp(prefix="rslv-ts-")
    dst = os.path.join(tmp, "data", "experiences")
    os.makedirs(dst, exist_ok=True)
    os.makedirs(os.path.join(tmp, "data", "failures"), exist_ok=True)
    shutil.copy(os.path.join(CODE_ROOT, "data", "experiences", "builtin.jsonl"),
                os.path.join(dst, "builtin.jsonl"))
    open(os.path.join(dst, "local.jsonl"), "w", encoding="utf-8").close()
    return tmp


def expect_error(fn, status):
    try:
        fn()
        return False, "未抛错"
    except Exception as e:                                       # noqa: BLE001
        st = getattr(e, "status", None)
        return st == status, f"{type(e).__name__} status={st}"

# ---------------------------------------------------------------------------
# 造证据：一条 local 经验 + 两次同日 refresh（真实间隔 ≥1s）
# ---------------------------------------------------------------------------
print("\n" + "=" * 78)
print("造证据：临时数据根（绝不触碰真实数据根）+ 创建 1 条 local + 2 次 refresh")
print("=" * 78)
ROOT = make_root()
RS = ResolutionStore(ROOT)

CREATED = RS.experiences.create_local({
    "category": "env_config", "title": "ts-0", "common_causes": ["c"],
    "checks": ["k"], "hints": ["h"]})
C_AT = CREATED["created_at"]
U_AT_0 = CREATED["updated_at"]

T_REF = now_iso()                      # 既有确认单时间戳（刷新之前）
time.sleep(1.1)
R1 = RS.experiences.update_local(CREATED["id"], {"title": "ts-1"})
time.sleep(1.1)
R2 = RS.experiences.update_local(CREATED["id"], {"title": "ts-2"})

UPD = [U_AT_0, R1["updated_at"], R2["updated_at"]]
print("  created_at  = %r" % (C_AT,))
print("  updated_at  = %r" % (UPD,))

# 批量：**未给 created_at** 的条目 → 走仓储生成的默认时间戳
BATCH = RS.experiences.create_local_batch([{
    "id": "local-ts-batch", "category": "dependency", "title": "batch",
    "common_causes": ["c"], "checks": ["k"], "hints": ["h"], "repair_policy": None}])
B_ROW = RS.experiences.get("local-ts-batch")

# insert_builtin：未给 created_at（默认值路径）
RS.experiences.insert_builtin({
    "id": "builtin-ts-probe", "category": "dependency", "title": "probe",
    "common_causes": ["c"], "checks": ["k"], "hints": ["h"]})
B_DEF = RS.experiences.get("builtin-ts-probe")

# ---------------------------------------------------------------------------
print("\n" + "=" * 78)
print("契约（红）")
print("=" * 78)

check("C1 create_local 未给 created_at → created_at / updated_at 均为秒级且相等",
      is_seconds(C_AT) and is_seconds(U_AT_0) and C_AT == U_AT_0,
      "created_at=%r updated_at=%r" % (C_AT, U_AT_0))

check("C2 update_local 写回的 updated_at 为秒级",
      is_seconds(R1["updated_at"]) and is_seconds(R2["updated_at"]),
      "updated_at=%r" % (UPD[1:],))

check("C3 同日两次 refresh 可分辨（updated_at 严格递增）",
      all(isinstance(x, str) for x in UPD) and UPD[0] < UPD[1] < UPD[2],
      "updated_at=%r" % (UPD,))

check("C4 refresh 后 updated_at **严格大于** created_at（日期形下恒等 ⇒ 红）",
      isinstance(UPD[-1], str) and isinstance(C_AT, str) and UPD[-1] > C_AT,
      "created_at=%r last_updated_at=%r" % (C_AT, UPD[-1]))

check("C5 create_local_batch **未给** created_at 的条目 → 秒级且 created_at == updated_at",
      B_ROW is not None and BATCH == 1 and is_seconds(B_ROW["created_at"])
      and is_seconds(B_ROW["updated_at"]) and B_ROW["created_at"] == B_ROW["updated_at"],
      "row=%r" % ({k: B_ROW and B_ROW.get(k) for k in ("created_at", "updated_at")},))

check("C6 insert_builtin 未给 created_at → 默认时间戳为秒级",
      B_DEF is not None and is_seconds(B_DEF["created_at"]) and is_seconds(B_DEF["updated_at"]),
      "row=%r" % ({k: B_DEF and B_DEF.get(k) for k in ("created_at", "updated_at")},))

_REF = now_iso()
_parse_ok = False
try:
    datetime.datetime.strptime(UPD[-1], "%Y-%m-%dT%H:%M:%S")
    _parse_ok = True
except Exception:                                                # noqa: BLE001
    pass
check("C7 与既有秒级约定同形（长度 19 / 带 T / 可 strptime；与 now_iso() 同尺度）",
      is_seconds(UPD[-1]) and len(UPD[-1]) == len(_REF) and _parse_ok,
      "updated_at=%r len=%r ref=%r len=%r" % (UPD[-1], len(UPD[-1]), _REF, len(_REF)))

check("C8 可与既有确认单时间戳比较（刷新晚于 T_REF ⇒ 字典序更大）",
      isinstance(UPD[-1], str) and len(UPD[-1]) == len(T_REF) and UPD[-1] > T_REF,
      "T_REF=%r last=%r" % (T_REF, UPD[-1]))

check("C9 多次 refresh 的 updated_at 单调不减，且至少 2 个不同值",
      UPD == sorted(UPD) and len(set(UPD)) >= 2,
      "updated_at=%r" % (UPD,))

# ---------------------------------------------------------------------------
print("\n" + "=" * 78)
print("护栏（现在必须绿）")
print("=" * 78)

_ok1, _d1 = expect_error(
    lambda: RS.experiences.update_local(CREATED["id"], {"created_at": "1999-01-01"}), 400)
check("H1 created_at 仍不可变（编辑时改它 → 400）", _ok1, _d1)

PASS_CREATED = RS.experiences.create_local({
    "category": "env_config", "title": "legacy-ts", "common_causes": ["c"],
    "checks": ["k"], "hints": ["h"], "created_at": "2026-10-01"})
RS.experiences.insert_builtin({
    "id": "builtin-legacy-ts", "category": "dependency", "title": "legacy",
    "common_causes": ["c"], "checks": ["k"], "hints": ["h"], "created_at": "2020-05-05"})
PASS_BUILTIN = RS.experiences.get("builtin-legacy-ts")
check("H2 调用方给的 created_at 原样沿用（含日期形 legacy 值，不覆盖）",
      PASS_CREATED["created_at"] == "2026-10-01"
      and PASS_BUILTIN is not None and PASS_BUILTIN["created_at"] == "2020-05-05",
      "local=%r builtin=%r" % (PASS_CREATED["created_at"],
                               PASS_BUILTIN and PASS_BUILTIN["created_at"]))

check("H3 EDITABLE_EXP_FIELDS / IMMUTABLE_EXP_FIELDS 集合不变",
      EDITABLE_EXP_FIELDS == {"title", "category", "common_causes", "checks", "hints"}
      and IMMUTABLE_EXP_FIELDS == {"id", "source", "created_at"},
      "editable=%r immutable=%r" % (sorted(EDITABLE_EXP_FIELDS), sorted(IMMUTABLE_EXP_FIELDS)))

_cols = [d[1] for d in RS.conn.execute("PRAGMA table_info(experiences)").fetchall()]
check("H4 experiences 列集合不变（无新列）且仓储返回的键集合稳定（10 键）",
      _cols == BASE_EXP_COLUMNS and set(CREATED) == BASE_EXP_KEYS,
      "cols=%r keys=%r" % (_cols, sorted(CREATED)))

_v_bad = validate_experience({
    "id": "x", "category": "dependency", "title": "t", "source": "local",
    "common_causes": ["c"], "checks": ["k"], "hints": ["h"], "created_at": ""}, "v")[1]
_v_ok = validate_experience({
    "id": "x", "category": "dependency", "title": "t", "source": "local",
    "common_causes": ["c"], "checks": ["k"], "hints": ["h"],
    "created_at": "2026-10-03T16:20:01"}, "v")[1]
check("H5 validate_experience 对 created_at 的规则不变（空串报错 / 秒级通过）",
      any("created_at" in e for e in _v_bad) and not any("created_at" in e for e in _v_ok),
      "bad=%r ok=%r" % (_v_bad, _v_ok))

_FROZEN = ["core/pipeline.py", "core/decision.py", "core/trust.py", "serve.py", "cli.py",
           "repairs_view.py"]
_hit = []
for _f in _FROZEN:
    with open(os.path.join(CODE_ROOT, _f), encoding="utf-8") as _fh:
        if "_now(" in _fh.read():
            _hit.append(_f)
check("H6 六个冻结文件源码里不出现 _now(（判定与呈现层零改动）", not _hit, "命中=%r" % (_hit,))

check("H7 _gen_id() 形态不变：local-<8 位日期>-<6 位 hex>",
      re.fullmatch(r"local-\d{8}-[0-9a-f]{6}", CREATED["id"]) is not None,
      "id=%r" % (CREATED["id"],))

RS.close()

# ═════════════════ 汇总 ═════════════════
n_pass = sum(1 for _, c_, _ in results if c_)
CONTRACT = {"C1", "C2", "C3", "C4", "C5", "C6", "C7", "C8", "C9"}
GUARDS = {"H1", "H2", "H3", "H4", "H5", "H6", "H7"}
_failed_c = [n for n, ok, _ in results if n.split()[0] in CONTRACT and not ok]
_failed_h = [n for n, ok, _ in results if n.split()[0] in GUARDS and not ok]
print("\n契约未通过 %d 条：%s" % (len(_failed_c), _failed_c or "无"))
print("护栏被破坏：%s" % (_failed_h or "无"))
print(f"\n===== {n_pass}/{len(results)} PASS =====")
sys.exit(0 if n_pass == len(results) else 1)
