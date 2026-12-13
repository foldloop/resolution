#!/usr/bin/env python3
"""Step 5A 测试：SQLite Store（运行时唯一事实来源）。

覆盖：初始化/Seed 幂等/local CRUD/FailureRepo 兼容语义/events/repairs 占位/
      legacy JSONL 迁移/参数化 SQL/JSONL 不再被运行时写入。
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

import core.store as _store_mod  # noqa: E402
from core.store import ResolutionStore, StoreError  # noqa: E402
from core.store.database import warm_up_writes  # noqa: E402
from core.store.migrations import get_meta  # noqa: E402
from core.experience import TYPE_TO_CATEGORY  # noqa: E402

results = []


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f"  | {detail}" if detail and not ok else ""))


def make_root(with_legacy=False):
    tmp = tempfile.mkdtemp(prefix="rslv-store-test-")
    os.makedirs(os.path.join(tmp, "data", "experiences"), exist_ok=True)
    os.makedirs(os.path.join(tmp, "data", "failures"), exist_ok=True)
    shutil.copy(os.path.join(CODE_ROOT, "data", "experiences", "builtin.jsonl"),
                os.path.join(tmp, "data", "experiences", "builtin.jsonl"))
    open(os.path.join(tmp, "data", "experiences", "local.jsonl"), "w", encoding="utf-8").close()
    if with_legacy:
        with open(os.path.join(tmp, "data", "failures", "failures.jsonl"), "w", encoding="utf-8") as f:
            f.write(json.dumps({
                "fingerprint": "PATH_NOT_FOUND|legacy-x", "failure_type": "PATH_NOT_FOUND",
                "tool_name": "Bash", "signals": ["ItemNotFoundException"], "evidence": "legacy evidence",
                "first_seen": "2026-09-01T00:00:00", "last_seen": "2026-09-02T00:00:00",
                "count": 4, "environment": "windows",
            }, ensure_ascii=False) + "\n")
    return tmp


# ---------------------------------------------------------------- S 初始化 / Seed
tmp1 = make_root()
rs = ResolutionStore(tmp1)
check("I1 数据库文件创建", os.path.exists(rs.db_path))
check("I2 schema_version = 3（v2 = events.context 列；v3 = 每 plan 至多一条 PENDING 确认单的唯一索引）",
      rs.schema_version() == 3,
      f"got {rs.schema_version()}")
ev_cols = {r["name"] for r in rs.conn.execute("PRAGMA table_info(events)").fetchall()}
check("I2b events 具备 context 列（v2 迁移生效）", "context" in ev_cols, f"cols={sorted(ev_cols)}")
tables = {r["name"] for r in rs.conn.execute(
    "SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()}
need = {"schema_meta", "experiences", "failures", "events", "repair_attempts", "repair_results"}
check("I3 六张表全部存在", need <= tables, f"缺: {need - tables}")
check("I4 新用户首启即有 8 条 builtin（source=builtin）",
      rs.experiences.builtin_count() == 8
      and all(e["source"] == "builtin" for e in rs.experiences.list("builtin")))
check("I5 WAL 与 busy_timeout",
      rs.conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
      and rs.conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000)
check("I6 integrity_check 通过", rs.integrity_check() == "ok")

# Seed 内容与 builtin.jsonl 一致（不重写内容）
src = [json.loads(l) for l in open(os.path.join(CODE_ROOT, "data", "experiences", "builtin.jsonl"),
                                   encoding="utf-8") if l.strip()]
db_builtin = {e["id"]: e for e in rs.experiences.list("builtin")}
same = all(db_builtin[s["id"]]["title"] == s["title"]
           and db_builtin[s["id"]]["checks"] == s["checks"]
           and db_builtin[s["id"]]["category"] == s["category"] for s in src)
check("I7 Seed 内容与 builtin.jsonl 逐条一致（复用不重写）", same and len(src) == 8)

# 幂等：重开不重复插 builtin、不覆盖 local、不删 failures
rs.experiences.create_local({"category": "dependency", "title": "keep-me",
                             "common_causes": ["c"], "checks": ["k"], "hints": ["h"]})
rs.failures.upsert({"fingerprint": "X|keep", "failure_type": "COMMAND_NOT_FOUND",
                    "first_seen": "t", "last_seen": "t", "count": 2})
rs.close()
rs = ResolutionStore(tmp1)
check("I8 已存在数据库：不重复插 builtin", rs.experiences.builtin_count() == 8)
check("I9 已存在数据库：local 保留", rs.experiences.count("local") == 1
      and rs.experiences.list("local")[0]["title"] == "keep-me")
check("I10 已存在数据库：failures 保留", rs.failures.get("X|keep")["count"] == 2)

# ---------------------------------------------------------------- L legacy 迁移
tmp2 = make_root(with_legacy=True)
rs2 = ResolutionStore(tmp2)
rec = rs2.failures.get("PATH_NOT_FOUND|legacy-x")
check("L1 旧 failures.jsonl 首次建库时迁入", rec is not None and rec["count"] == 4
      and rec["signals"] == ["ItemNotFoundException"], f"got {rec}")
rs2b = ResolutionStore(tmp2)
check("L2 迁移幂等（重开不重复）", rs2b.failures.count() == 1)
check("L3 meta 标记迁移来源", get_meta(rs2.conn, "legacy_failures_migrated") == "1")
rs2b.close()
rs2.close()
shutil.rmtree(tmp2, ignore_errors=True)

# ---------------------------------------------------------------- C CRUD / 校验
def expect_error(fn, status, key=None):
    try:
        fn()
        return False, "未抛错"
    except StoreError as e:
        return e.status == status and (key is None or key in json.dumps(e.extra, ensure_ascii=False) or key in e.message), \
               f"status={e.status} msg={e.message[:80]}"
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"

created = rs.experiences.create_local({
    "category": "env_config", "title": "C1", "common_causes": ["c"],
    "checks": ["k"], "hints": ["h"]})
check("C1 创建 local：自动 id / source=local / created_at / updated_at",
      created["id"].startswith("local-") and created["source"] == "local"
      and created["created_at"] and created["updated_at"])

ok, d = expect_error(lambda: rs.experiences.create_local({"category": "nope", "title": "x",
                                                          "common_causes": ["c"], "checks": ["k"],
                                                          "hints": ["h"]}), 400, "category")
check("C2 非法 category → 400", ok, d)
ok, d = expect_error(lambda: rs.experiences.create_local({"category": "dependency", "title": "x",
                                                          "common_causes": ["c"], "checks": ["k"],
                                                          "hints": ["h"], "match": {"type": "failure_type"}}),
                     400, "match")
check("C3 额外字段 match → 400", ok, d)
ok, d = expect_error(lambda: rs.experiences.create_local({"category": "dependency", "title": "x",
                                                          "common_causes": ["c"], "checks": ["k"],
                                                          "hints": ["h"], "failure_type": "X"}), 400, "failure_type")
check("C4 额外字段 failure_type → 400", ok, d)
forced = rs.experiences.create_local({"category": "dependency", "title": "x",
                                      "common_causes": ["c"], "checks": ["k"],
                                      "hints": ["h"], "source": "builtin"})
check("C5 create 时 source 强制为 local（Step 4 UI 表单语义）", forced["source"] == "local")
rs.experiences.delete_local(forced["id"])  # 清理，不干扰后续计数断言

upd = rs.experiences.update_local(created["id"], {"title": "C1-edited"})
check("C6 编辑成功且 id/source/created_at 不变", upd["title"] == "C1-edited"
      and upd["created_at"] == created["created_at"] and upd["source"] == "local")
ok, d = expect_error(lambda: rs.experiences.update_local(created["id"], {"id": "other"}), 400, "不可修改")
check("C7 改 id → 400", ok, d)
ok, d = expect_error(lambda: rs.experiences.update_local("no-such", {"title": "x"}), 404)
check("C8 编辑不存在 → 404", ok, d)
ok, d = expect_error(lambda: rs.experiences.delete_local("no-such"), 404)
check("C9 删除不存在 → 404", ok, d)

# builtin 只读：不存在任何修改 builtin 的仓储方法
check("C10 仓储无 builtin 修改/删除方法",
      not any(hasattr(rs.experiences, m) for m in ("update_builtin", "delete_builtin", "update", "delete")))

# ---------------------------------------------------------------- M Memory 兼容语义
rs.failures.upsert({"fingerprint": "M|1", "failure_type": "COMMAND_NOT_FOUND", "tool_name": "Bash",
                    "signals": ["CommandNotFoundException"], "evidence": "e",
                    "first_seen": "t1", "last_seen": "t1", "count": 1, "environment": "windows"})
r1 = rs.failures.get("M|1")
r1["count"] = 2
r1["last_seen"] = "t2"
rs.failures.upsert(r1)
r2 = rs.failures.get("M|1")
check("M1 FailureRepo.get/upsert 与 FailureMemory 同语义", r2["count"] == 2 and r2["last_seen"] == "t2"
      and r2["signals"] == ["CommandNotFoundException"] and isinstance(r2["signals"], list))

# ---------------------------------------------------------------- E events / R repairs
eid = rs.events.append('{"hook_event_name":"PostToolUse","tool_name":"Bash"}',
                       {"hook_event_name": "PostToolUse", "tool_name": "Bash",
                        "session_id": "s1", "tool_use_id": "e1"},
                       captured_at="now", mode="inject")
check("E1 events 追加并保留 raw", eid and rs.events.count() >= 1
      and rs.events.recent(1)[0]["raw"] == '{"hook_event_name":"PostToolUse","tool_name":"Bash"}')

aid = rs.repairs.add_attempt(fingerprint="M|1", strategy="noop")
rs.repairs.finish_attempt(aid, outcome="skipped", detail={"reason": "stub"})
check("R1 repair 表占位接口可用（无业务逻辑）",
      len(rs.repairs.attempts()) == 1 and len(rs.repairs.results(aid)) == 1
      and rs.repairs.attempts()[0]["status"] == "finished")

# ---------------------------------------------------------------- P 参数化 SQL / 匹配器
import re  # noqa: E402
repo_dir = os.path.join(CODE_ROOT, "core", "store")
bad_sql = []
for fname in os.listdir(repo_dir) + [os.path.join("repositories", f)
                                     for f in os.listdir(os.path.join(repo_dir, "repositories"))]:
    p = os.path.join(repo_dir, fname)
    if not os.path.isfile(p) or not p.endswith(".py"):
        continue
    for n, line in enumerate(open(p, encoding="utf-8"), 1):
        # 检查 execute/execute 调用里用 + 或 f-string 拼 SQL（允许 ? 占位）
        if re.search(r'execute\(\s*f["\']', line) or re.search(r'execute\([^)]*["\']\s*\+\s*', line):
            if "PRAGMA" not in line:
                bad_sql.append(f"{fname}:{n}")
check("P1 无字符串拼接 SQL（全部参数化）", not bad_sql, f"违规: {bad_sql}")

m = rs.matcher
check("P2 matcher：13 failure_type 全部可匹配 builtin",
      all(m.match_one(ft) and m.match_one(ft)["source"] == "builtin"
          and m.match_one(ft)["category"] == m.category_of(ft)
          for ft in TYPE_TO_CATEGORY))
check("P3 matcher：fingerprint 参数不改变结果",
      m.match("NODE_DEP") == m.match("NODE_DEP", fingerprint="FP|X"))

# ---------------------------------------------------------------- J JSONL 不再被运行时写入
local_jsonl = os.path.join(tmp1, "data", "experiences", "local.jsonl")
before_hash = open(local_jsonl, "rb").read()
rs.experiences.create_local({"category": "dependency", "title": "J1", "common_causes": ["c"],
                             "checks": ["k"], "hints": ["h"]})
rs.experiences.delete_local(created["id"])
after_hash = open(local_jsonl, "rb").read()
check("J1 CRUD 后 local.jsonl 字节级不变（Web/运行时不再写 JSONL）", before_hash == after_hash)
_titles = [e["title"] for e in rs.experiences.list("local")]
check("J2 数据只落在 SQLite（keep-me + J1，C1 已删）",
      rs.experiences.count("local") == 2 and "J1" in _titles and "C1-edited" not in _titles,
      f"titles={_titles}")

# ---------------------------------------------------------------- RP repair_policy 跨层类型契约
# 契约（修复后）：**内存/接口层恒为 dict 或 None；DB 列（TEXT）恒为 JSON 文本或 NULL**。
# 5D 的 _project_policy 要求 dict —— 此前 store 只接受字符串且读回不做 json.loads，
# 导致经正式 API 写入的 local 策略被 5D 一律判 POLICY_INVALID（永不 AUTO_FIX）。
# 本组断言此前完全缺失（全仓测试对 repair_policy 零覆盖）。

from core.store.validation import validate_experience  # noqa: E402
from core.decision import decide as _decide  # noqa: E402

tmp3 = make_root()
rsx = ResolutionStore(tmp3)

POLICY = {"mode": "auto_fix_candidate", "required_preconditions": ["目标依赖已在声明文件中存在"]}
POLICY_TEXT = json.dumps(POLICY, ensure_ascii=False)
BASE_LOCAL = {"category": "dependency", "title": "RP", "common_causes": ["c"],
              "checks": ["k"], "hints": ["h"]}


# ---- 校验层：接受 dict / 旧式 JSON 字符串 / None，归一为 dict|None ----
norm_dict, errs_dict = validate_experience(
    dict(BASE_LOCAL, id="rp-a", source="local", created_at="2026-09-27", repair_policy=POLICY))
check("RP1 validate_experience 接受 dict → 归一为 dict",
      not errs_dict and norm_dict["repair_policy"] == POLICY, f"errs={errs_dict}")

norm_str, errs_str = validate_experience(
    dict(BASE_LOCAL, id="rp-b", source="local", created_at="2026-09-27", repair_policy=POLICY_TEXT))
check("RP2 接受旧式 JSON 字符串 → 归一为 dict（兼容既有写入形态）",
      not errs_str and norm_str["repair_policy"] == POLICY, f"errs={errs_str}")

norm_none, errs_none = validate_experience(
    dict(BASE_LOCAL, id="rp-c", source="local", created_at="2026-09-27", repair_policy=None))
check("RP3 接受 null → None（= 未声明策略，与 builtin 同权）",
      not errs_none and norm_none["repair_policy"] is None, f"errs={errs_none}")

bad_kinds = {"非 JSON 字符串": "not-json",
             "JSON 但不是 object": "[1, 2]",
             "列表": ["x"],
             "数字": 7,
             "布尔": True}
_bad_ok = {}
for _label, _v in bad_kinds.items():
    _n, _e = validate_experience(
        dict(BASE_LOCAL, id="rp-bad", source="local", created_at="2026-09-27", repair_policy=_v))
    _bad_ok[_label] = bool(_e)
check("RP4 非法形态（非 JSON 串 / 非 object / 列表 / 数字 / 布尔）一律报错",
      all(_bad_ok.values()), f"{_bad_ok}")

# ---- 写入层：dict 进 → dict 出；DB 列是 JSON 文本 ----
def _try(fn, *a, **k):
    """容错调用：修复前这些写入会抛 StoreError —— 测试必须逐条失败而不是整轮中断。"""
    try:
        return fn(*a, **k), None
    except Exception as e:
        return None, f"{type(e).__name__}: {e}"


def _col(exp_id):
    """直接读 DB 列原值（判断落库形态）；id 不可用则返回 None。"""
    if exp_id is None:
        return None
    row = rsx.conn.execute("SELECT repair_policy FROM experiences WHERE id = ?",
                           (exp_id,)).fetchone()
    return row[0] if row else None


rp, rp_err = _try(rsx.experiences.create_local, dict(BASE_LOCAL, repair_policy=POLICY))
_rp_id = rp["id"] if rp else None
back = rsx.experiences.get(_rp_id) if _rp_id else None
check("RP5 create_local（dict）→ 读回 dict，DB 列是 JSON 文本",
      bool(back) and back["repair_policy"] == POLICY and isinstance(back["repair_policy"], dict)
      and isinstance(_col(_rp_id), str) and json.loads(_col(_rp_id)) == POLICY,
      f"err={rp_err} 读回={back['repair_policy'] if back else None!r}")

rp_up, up_err = (_try(rsx.experiences.update_local, _rp_id, {"title": "RP-edited"})
                 if _rp_id else (None, "无可更新的 id"))
_col_after_up = _col(_rp_id)
check("RP6 无关编辑（改 title）后策略原样往返：读回仍为 dict、列仍为 JSON 文本"
      "（repair_policy 不在 EDITABLE_EXP_FIELDS 内 ⇒ 创建后不可改，但不得被破坏）",
      bool(rp_up) and rp_up["repair_policy"] == POLICY
      and isinstance(rp_up["repair_policy"], dict)
      and isinstance(_col_after_up, str) and json.loads(_col_after_up) == POLICY,
      f"err={up_err} 读回={rp_up['repair_policy'] if rp_up else None!r}")

# 遗留脏值（非 JSON 字符串）不得阻断**无关编辑**：不崩、且列值逐字节保留
if _rp_id:
    rsx.conn.execute("UPDATE experiences SET repair_policy = ? WHERE id = ?",
                     ("legacy-corrupt", _rp_id))
rp_up2, up_err2 = (_try(rsx.experiences.update_local, _rp_id, {"title": "RP-edited-2"})
                   if _rp_id else (None, "无可更新的 id"))
check("RP6b 遗留脏值不阻断无关编辑，且列值逐字节保留（不静默修复、不清空）",
      bool(rp_up2) and _col(_rp_id) == "legacy-corrupt",
      f"err={up_err2} 列={_col(_rp_id)!r}")
if _rp_id:      # 复原为规范形态，供后续断言使用
    rsx.conn.execute("UPDATE experiences SET repair_policy = ? WHERE id = ?", (POLICY_TEXT, _rp_id))

# 导入路径：serve.import_local 先 validate 再 create_local_batch（收到的已是归一化条目）
norm_batch, _be = validate_experience(
    dict(BASE_LOCAL, id="rp-batch", source="local", created_at="2026-09-27", repair_policy=POLICY))
_, batch_err = _try(rsx.experiences.create_local_batch, [norm_batch])
_batch = rsx.experiences.get("rp-batch")
check("RP7 create_local_batch（导入路径，归一化条目）→ 读回 dict",
      bool(_batch) and _batch["repair_policy"] == POLICY, f"err={batch_err}")

# ---- 读取兼容：既有库里的遗留形态 ----
if _rp_id:
    rsx.conn.execute("UPDATE experiences SET repair_policy = ? WHERE id = ?", (POLICY_TEXT, _rp_id))
if _batch:
    rsx.conn.execute("UPDATE experiences SET repair_policy = ? WHERE id = ?",
                     ("not json at all", "rp-batch"))
legacy_ok = rsx.experiences.get(_rp_id)["repair_policy"] if _rp_id else None
legacy_raw = rsx.experiences.get("rp-batch")["repair_policy"] if _batch else None
check("RP8 遗留行（列内为 JSON 文本）读回 dict —— 旧库无需迁移即被正确解释",
      legacy_ok == POLICY and isinstance(legacy_ok, dict), f"{legacy_ok!r}")
check("RP9 遗留行（列内为非 JSON 文本）原样返回字符串，不崩、不静默变 None"
      "（变 None 会把 POLICY_INVALID 静默升级为 INJECT —— 反向不安全）",
      legacy_raw == "not json at all", f"{legacy_raw!r}")

check("RP10 builtin 行（列 NULL）→ None（builtin 的 policy 恒被 5D 忽略）",
      rsx.experiences.list("builtin")[0]["repair_policy"] is None)

# ---- ★交界处：经 store 读回的经验喂给 5D（此前缺失的跨层断言）----
DIAG_RP = {"diagnosis_id": "dx-rp", "fingerprint": "PYTHON_DEP|requests",
           "failure_type": "PYTHON_DEP", "category": "dependency", "status": "diagnosed",
           "confidence": "high", "rule_id": "dependency.python-missing-module",
           "history_count": 0, "observed": ()}
dec_ok = _decide(DIAG_RP, experience=back) if back else None
check("RP11 ★store → 5D：经正式 API 写入的 local auto_fix_candidate → ALLOW / AUTO_FIX"
      "（本断言是修复前必须失败的那条）",
      dec_ok is not None and dec_ok.repair_verdict == "ALLOW" and dec_ok.decision == "AUTO_FIX"
      and dec_ok.next_stage == "repair_plan" and dec_ok.policy_source == "local"
      and dec_ok.repair_policy == POLICY,
      f"{None if dec_ok is None else (dec_ok.repair_verdict, dec_ok.decision, dec_ok.reason_codes)}")

bad_pol, bad_err = _try(rsx.experiences.create_local,
                        dict(BASE_LOCAL, repair_policy={"mode": "yolo"}))
_bad = rsx.experiences.get(bad_pol["id"]) if bad_pol else None
dec_bad = _decide(DIAG_RP, experience=_bad) if _bad else None
check("RP12 非法 mode 仍由 5D 裁决（POLICY_INVALID → SUGGEST）—— store 不越权做策略白名单",
      dec_bad is not None and "POLICY_INVALID" in dec_bad.reason_codes
      and dec_bad.decision == "SUGGEST" and dec_bad.repair_policy is None,
      f"err={bad_err} "
      f"{None if dec_bad is None else (dec_bad.decision, dec_bad.reason_codes)}")

rsx.close()
shutil.rmtree(tmp3, ignore_errors=True)

# ---- Seed 路径：builtin.jsonl 里若带 dict 策略，建库不得崩且读回为 dict ----
tmp4 = make_root()
_seed_path = os.path.join(tmp4, "data", "experiences", "builtin.jsonl")
_rows = [json.loads(l) for l in open(_seed_path, encoding="utf-8") if l.strip()]
_rows[0]["repair_policy"] = POLICY          # 人为给 builtin 挂一条策略
with open(_seed_path, "w", encoding="utf-8", newline="\n") as _f:
    for _r in _rows:
        _f.write(json.dumps(_r, ensure_ascii=False) + "\n")
rs4, seed_err = _try(ResolutionStore, tmp4)
_seeded = {e["id"]: e for e in rs4.experiences.list("builtin")} if rs4 else {}
check("RP13 Seed 内联 INSERT 对 dict 策略同样安全（不崩，读回 dict）",
      bool(_seeded) and _seeded.get(_rows[0]["id"], {}).get("repair_policy") == POLICY
      and all(_seeded[r["id"]]["repair_policy"] is None for r in _rows[1:]),
      f"err={seed_err}")
if rs4:
    rs4.close()
shutil.rmtree(tmp4, ignore_errors=True)

# ---------------------------------------------------------------- SQ 选取规则：JSONL ↔ SQLite 必须一致
# 方案 C：同类别下**仅声明了 repair_policy 的 local** 优先于 builtin；无 policy 的 local 不抢占。
# 规则唯一实现在 core.experience —— 本组断言两个 matcher 逐条等价（防双实现分叉）。

try:
    from core.experience import ExperienceMatcher, order_entries, selection_rank  # noqa: E402
except ImportError:          # 实现前：规则函数尚不存在 —— 容错，保证其余断言仍能逐条失败
    from core.experience import ExperienceMatcher  # noqa: E402
    order_entries = selection_rank = None

_SQ_POL = {"mode": "auto_fix_candidate", "required_preconditions": ["目标依赖已在声明文件中存在"]}


def _sq_exp(id_, source, policy=None):
    e = {"id": id_, "category": "dependency", "title": id_, "common_causes": ["c"],
         "checks": ["k"], "hints": ["h"], "source": source}
    if policy is not None:
        e["repair_policy"] = policy
    return e


BI_SQ = _sq_exp("builtin-dependency", "builtin")
L_POL_SQ = _sq_exp("local-a-policy", "local", _SQ_POL)
L_NOPOL_SQ = _sq_exp("local-b-nopolicy", "local")


def _sq_roots(rows_local, tag):
    """构造内容等价的 JSONL 根与 SQLite 根（builtin.jsonl 自定义为 1 条）。"""
    jroot = tempfile.mkdtemp(prefix="rslv-sq-j-%s-" % tag)
    jdir = os.path.join(jroot, "data", "experiences")
    os.makedirs(jdir, exist_ok=True)
    with open(os.path.join(jdir, "builtin.jsonl"), "w", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(BI_SQ, ensure_ascii=False) + "\n")
    with open(os.path.join(jdir, "local.jsonl"), "w", encoding="utf-8", newline="\n") as f:
        for r in rows_local:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    sroot = tempfile.mkdtemp(prefix="rslv-sq-s-%s-" % tag)
    os.makedirs(os.path.join(sroot, "data", "experiences"), exist_ok=True)
    os.makedirs(os.path.join(sroot, "data", "failures"), exist_ok=True)
    shutil.copy(os.path.join(jdir, "builtin.jsonl"),
                os.path.join(sroot, "data", "experiences", "builtin.jsonl"))
    open(os.path.join(sroot, "data", "experiences", "local.jsonl"), "w", encoding="utf-8").close()
    rsq = ResolutionStore(sroot)
    for r in rows_local:
        rsq.experiences.create_local({k: v for k, v in r.items() if k != "source"})
    return ExperienceMatcher(jroot), rsq, jroot, sroot


_sq_sets = {"有policy": [L_POL_SQ], "无policy": [L_NOPOL_SQ], "三者": [L_POL_SQ, L_NOPOL_SQ]}
_sq_orders, _sq_ones, _sq_identical = {}, {}, []
for _n, (_tag, _locals) in enumerate(_sq_sets.items()):
    _jm, _rs, _jr, _sr = _sq_roots(_locals, str(_n))
    _jo = [e["id"] for e in _jm.match("PYTHON_DEP")]
    _so = [e["id"] for e in _rs.matcher.match("PYTHON_DEP")]
    _sq_orders[_tag] = _so
    _sq_ones[_tag] = ((_jm.match_one("PYTHON_DEP") or {}).get("id"),
                      (_rs.matcher.match_one("PYTHON_DEP") or {}).get("id"))
    _sq_identical.append(_jo == _so and _sq_ones[_tag][0] == _sq_ones[_tag][1])
    _rs.close()
    shutil.rmtree(_jr, ignore_errors=True)
    shutil.rmtree(_sr, ignore_errors=True)

check("SQ3 store 侧：声明 policy 的 local 优先于 builtin（三段顺序正确）",
      _sq_orders["三者"] == ["local-a-policy", "builtin-dependency", "local-b-nopolicy"]
      and _sq_orders["有policy"][0] == "local-a-policy",
      f"order={_sq_orders['三者']}")
check("SQ4 store 侧：未声明 policy 的 local **不**抢占 builtin（既有 P2 行为不变）",
      _sq_orders["无policy"] == ["builtin-dependency", "local-b-nopolicy"]
      and _sq_ones["无policy"][1] == "builtin-dependency",
      f"order={_sq_orders['无policy']}")
check("SQ1/SQ2 ★JSONL matcher 与 SQLite matcher 的 match / match_one 逐条等价（无实现分叉）",
      all(_sq_identical), f"orders={_sq_orders} ones={_sq_ones}")
check("SQ5 选取规则由 core.experience 唯一定义（两侧共用同一函数）",
      callable(selection_rank) and callable(order_entries)
      and selection_rank(L_POL_SQ) < selection_rank(BI_SQ) < selection_rank(L_NOPOL_SQ))

# ★经 match_one（真实选取路径）拿到 local 经验 → 5D 得出 ALLOW / AUTO_FIX
_jm2, _rs2, _jr2, _sr2 = _sq_roots([L_POL_SQ], "reach")
_picked = _rs2.matcher.match_one("PYTHON_DEP")
_dec_reach = _decide(DIAG_RP, experience=_picked)
check("SQ6 ★AUTO_FIX 可达性：经 match_one 选中的 local auto_fix_candidate → ALLOW / AUTO_FIX"
      "（此前被 builtin 遮蔽，恒不可达）",
      _picked["source"] == "local" and _dec_reach.repair_verdict == "ALLOW"
      and _dec_reach.decision == "AUTO_FIX" and _dec_reach.next_stage == "repair_plan",
      f"picked={_picked['id']}/{_picked['source']} → "
      f"{_dec_reach.repair_verdict}/{_dec_reach.decision}")
_rs2.close()
shutil.rmtree(_jr2, ignore_errors=True)
shutil.rmtree(_sr2, ignore_errors=True)

rs.close()
shutil.rmtree(tmp1, ignore_errors=True)

# ============================================================ SI. 并发首开窗口的初始化重试
#
# 动因（本轮 V0.1 发布审计实测，真进程 + 同一绝对时刻对齐）：多个 Hook 进程
# 同时首开**同一个新建库**时，会有进程在 Seed 阶段拿到
# `OperationalError: attempt to write a readonly database` —— 失败语句是
# `set_meta(...)` 这类普通写语句（**不是** PRAGMA），而 `database.py` 里的有界重试
# 只包住了 PRAGMA，覆盖不到它。Hook 是 fail-open 的，于是该次失败事件被**静默丢弃**。
#
# 契约（本段锁定的行为）：
#   · init 序列（connect + 迁移 + Seed）对**瞬时** OperationalError 有界重试，每次重开连接；
#   · 重试成功 → 库必须真的完成初始化（不得靠"跳过初始化"换成功）；
#   · 重试耗尽 → **如实抛出**（fail-closed，绝不吞、绝不半初始化）；
#   · 非瞬时错误 → 不重试，立即抛出。

_real_seed = _store_mod.seed_and_migrate


def _seed_flaky_once(calls, conn, root, paths):
    if calls["n"] == 1:
        raise sqlite3.OperationalError("attempt to write a readonly database")
    return _real_seed(conn, root, paths)


def _seed_always_transient(calls, conn, root, paths):
    raise sqlite3.OperationalError("attempt to write a readonly database")


def _seed_non_transient(calls, conn, root, paths):
    raise sqlite3.OperationalError("no such table: definitely_not_a_table")


def _patch_seed(behavior):
    calls = {"n": 0}

    def wrapper(conn, root, paths):
        calls["n"] += 1
        return behavior(calls, conn, root, paths)

    _store_mod.seed_and_migrate = wrapper
    return calls


def _restore_seed():
    _store_mod.seed_and_migrate = _real_seed


# SI1/SI2 瞬时失败一次 → 自动重试并真正完成初始化
si_root = make_root()
try:
    calls = _patch_seed(_seed_flaky_once)
    si_store, si_err = None, None
    try:
        si_store = ResolutionStore(si_root)
    except Exception as e:  # noqa: BLE001 - 探针需要看到全部异常
        si_err = e
    finally:
        _restore_seed()
    check("SI1 init 阶段瞬时 readonly/locked 会被重试（每次重开连接）",
          si_err is None and isinstance(si_store, ResolutionStore) and calls["n"] == 2,
          f"err={type(si_err).__name__ if si_err else None} attempts={calls['n']}")
    check("SI2 重试成功后库确实完成初始化（schema 版本 + builtin seed 均就位）",
          si_store is not None and si_store.schema_version() >= 1
          and si_store.experiences.builtin_count() > 0,
          f"store={si_store is not None}")
    if si_store is not None:
        si_store.close()
finally:
    _restore_seed()
    shutil.rmtree(si_root, ignore_errors=True)

# SI3 瞬时错误持续存在 → 重试耗尽后如实抛出（不吞、不半初始化）
si_root2 = make_root()
try:
    calls = _patch_seed(_seed_always_transient)
    si_err = None
    try:
        ResolutionStore(si_root2)
    except Exception as e:  # noqa: BLE001
        si_err = e
    finally:
        _restore_seed()
    check("SI3 瞬时错误持续存在 → 重试耗尽后如实抛出（fail-closed，重试次数 > 1）",
          isinstance(si_err, sqlite3.OperationalError) and calls["n"] > 1,
          f"err={type(si_err).__name__ if si_err else None} attempts={calls['n']}")
finally:
    _restore_seed()
    shutil.rmtree(si_root2, ignore_errors=True)

# SI4 非瞬时错误 → 不重试（第一次就抛，避免掩盖真 bug）
si_root3 = make_root()
try:
    calls = _patch_seed(_seed_non_transient)
    si_err = None
    try:
        ResolutionStore(si_root3)
    except Exception as e:  # noqa: BLE001
        si_err = e
    finally:
        _restore_seed()
    check("SI4 非瞬时 OperationalError → 不重试，立即抛出（重试次数恰为 1）",
          isinstance(si_err, sqlite3.OperationalError) and calls["n"] == 1,
          f"attempts={calls['n']}")
finally:
    _restore_seed()
    shutil.rmtree(si_root3, ignore_errors=True)

# SI5/SI6 写侧预热：把窗口期的瞬时可写失败吸收在**业务写语句之前**
#
# 动因（承 SI1–SI4 的实测）：同一个瞬时错误不只出现在 init 的 PRAGMA/Seed 阶段，
# 也会出现在 `events.append` 的 INSERT 上 —— 即窗口期内**任意一条写语句**都可能撞上。
# 契约：schema 就绪后先做一次语义中性的写（`value = value`）并在**该函数内**重试；
#       瞬时错误有界重试，非瞬时 / 重试耗尽如实抛出。


class _FlakyWriteConn:
    """只在**前 N 次 execute** 上抛瞬时错误，之后透传真实连接（确定性注入，不依赖时序）。"""

    def __init__(self, real, fail_times):
        self._real = real
        self._left = fail_times
        self.calls = 0

    def execute(self, *args, **kwargs):
        self.calls += 1
        if self._left > 0:
            self._left -= 1
            raise sqlite3.OperationalError("attempt to write a readonly database")
        return self._real.execute(*args, **kwargs)

    def __enter__(self):
        self._real.__enter__()
        return self

    def __exit__(self, *exc):
        return self._real.__exit__(*exc)


si_root4 = make_root()
try:
    st4 = ResolutionStore(si_root4)
    try:
        flaky_ok = _FlakyWriteConn(st4.conn, 1)
        si5_err = None
        try:
            warm_up_writes(flaky_ok)
        except Exception as e:  # noqa: BLE001
            si5_err = e
        check("SI5 写侧预热：首次写撞瞬时 readonly → 重试后成功（不把窗口留给业务写语句）",
              si5_err is None and flaky_ok.calls == 2,
              f"err={type(si5_err).__name__ if si5_err else None} calls={flaky_ok.calls}")

        flaky_bad = _FlakyWriteConn(st4.conn, 99)
        si6_err = None
        try:
            warm_up_writes(flaky_bad)
        except Exception as e:  # noqa: BLE001
            si6_err = e
        check("SI6 写侧预热：瞬时错误持续存在 → 重试耗尽如实抛出（fail-closed）",
              isinstance(si6_err, sqlite3.OperationalError) and flaky_bad.calls > 1,
              f"err={type(si6_err).__name__ if si6_err else None} calls={flaky_bad.calls}")
    finally:
        st4.close()
finally:
    shutil.rmtree(si_root4, ignore_errors=True)

n_pass = sum(1 for _, c, _ in results if c)
print(f"\n===== {n_pass}/{len(results)} PASS =====")
sys.exit(0 if n_pass == len(results) else 1)
