#!/usr/bin/env python3
"""Step 3 测试：builtin experiences 数据验证（纯数据层，不测业务逻辑）。

运行：python tests/test_builtin_experience.py
覆盖：条数/唯一性/类别完备性/字段完整性/JSON 合法性/matcher 加载/
      13 个 failure_type 映射可达/指纹参数无影响/local 行为不变/
      Step1+Step2 回归/八类 smoke 注入
"""

import json
import os
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
CODE_ROOT = os.path.abspath(os.path.join(HERE, ".."))
sys.path.insert(0, CODE_ROOT)

from core.experience import ExperienceMatcher, TYPE_TO_CATEGORY  # noqa: E402
from core.inject import build_injection, estimate_tokens, TOKEN_BUDGET  # noqa: E402

BUILTIN = os.path.join(CODE_ROOT, "data", "experiences", "builtin.jsonl")
LOCAL = os.path.join(CODE_ROOT, "data", "experiences", "local.jsonl")

CANONICAL = [
    "command_not_found", "path_not_found", "dependency", "version_conflict",
    "env_config", "permission", "git_state", "port_occupied",
]
REQUIRED_FIELDS = ["id", "category", "title", "common_causes", "checks", "hints", "source"]

results = []


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f"  | {detail}" if detail and not ok else ""))


# ---------------------------------------------------------------- 1-6 数据本身
raw_lines = [l for l in open(BUILTIN, encoding="utf-8").read().split("\n") if l.strip()]
entries = []
bad_json = []
for i, ln in enumerate(raw_lines, 1):
    try:
        obj = json.loads(ln)
        if not isinstance(obj, dict):
            bad_json.append((i, "not an object"))
        else:
            entries.append(obj)
    except Exception as e:
        bad_json.append((i, f"{type(e).__name__}"))

check("T1 builtin.jsonl 恰好 8 条", len(entries) == 8, f"got {len(entries)}")
check("T6 每行都是合法 JSON object", not bad_json, f"坏行: {bad_json}")

ids = [e.get("id") for e in entries]
check("T2 8 个 id 全唯一且非空", len(set(ids)) == 8 and all(ids), f"ids={ids}")

cats = [e.get("category") for e in entries]
check("T3 8 个 canonical category 恰好各 1 条",
      sorted(cats) == sorted(CANONICAL), f"got {sorted(cats)}")

missing = {e.get("id"): [f for f in REQUIRED_FIELDS if f not in e] for e in entries}
missing = {k: v for k, v in missing.items() if v}
check("T4 每条都有必需字段", not missing, f"缺字段: {missing}")

bad_shape = [e.get("id") for e in entries
             if not (isinstance(e.get("title"), str) and e["title"].strip()
                     and isinstance(e.get("common_causes"), list) and e["common_causes"]
                     and isinstance(e.get("checks"), list) and e["checks"]
                     and isinstance(e.get("hints"), list) and e["hints"])]
check("T4b title/common_causes/checks/hints 均非空且类型正确", not bad_shape, f"异常: {bad_shape}")

check("T5 source 全部为 builtin", all(e.get("source") == "builtin" for e in entries),
      f"got {sorted({e.get('source') for e in entries})}")

check("T5b 未引入新匹配字段（无 match/failure_type 依赖）",
      all(set(e.keys()) <= set(REQUIRED_FIELDS + ["created_at"]) for e in entries),
      f"多余字段: {[sorted(set(e.keys()) - set(REQUIRED_FIELDS + ['created_at'])) for e in entries]}")

# ---------------------------------------------------------------- 7-8 matcher 可达
m = ExperienceMatcher(CODE_ROOT)
all_entries = m._entries()
check("T7 ExperienceMatcher 能加载全部 8 条", len(all_entries) == 8, f"got {len(all_entries)}")

hit = {}  # category 级命中验证（下方按真实 failure_type 逐类检查）
cat_of_ft = {ft: c for ft, c in TYPE_TO_CATEGORY.items()}
unhit = []
for c in CANONICAL:
    ft = next(ft for ft, cc in cat_of_ft.items() if cc == c)
    got = m.match(ft)
    if not any(e.get("category") == c and e.get("source") == "builtin" for e in got):
        unhit.append((c, ft))
check("T8 8 个 category 均可通过 matcher.match() 命中 builtin", not unhit, f"未命中: {unhit}")

# ---------------------------------------------------------------- 9 全部 13 个 failure_type 可达
rules = json.load(open(os.path.join(CODE_ROOT, "signatures", "rules.json"), encoding="utf-8"))
ALL_FT = sorted(
    set(rules["exception_map"].values())
    | set(rules["fqid_map"].values())
    | {v for v in rules["npm_code_map"].values() if v != "*"}
    | {t["failure_type"] for t in rules["text_rules"]}
)
dead = []
for ft in ALL_FT:
    c = TYPE_TO_CATEGORY.get(ft)
    if not c:
        dead.append((ft, "无 category 映射"))
        continue
    e = m.match_one(ft)
    if not (e and e.get("category") == c and e.get("source") == "builtin"):
        dead.append((ft, f"category={c} 无 builtin 命中"))
check(f"T9 全部 {len(ALL_FT)} 个 failure_type 映射后均可达 builtin", not dead, f"不可达: {dead}")

# ---------------------------------------------------------------- 10 指纹参数无影响
diff = [ft for ft in ALL_FT
        if m.match(ft) != m.match(ft, fingerprint="FP|" + "X" * 200)]
check("T10 fingerprint 参数不改变 category 级匹配结果", not diff, f"受影响: {diff}")

# ---------------------------------------------------------------- 11 local 行为不变
check("T11a 项目 local.jsonl 仍为空且不被自动填充",
      os.path.exists(LOCAL) and open(LOCAL, encoding="utf-8").read().strip() == "",
      f"local 内容长度={len(open(LOCAL, encoding='utf-8').read()) if os.path.exists(LOCAL) else 'N/A'}")

tmp = tempfile.mkdtemp(prefix="rslv-builtin-test-")
exp_dir = os.path.join(tmp, "data", "experiences")
os.makedirs(exp_dir, exist_ok=True)
with open(os.path.join(exp_dir, "local.jsonl"), "w", encoding="utf-8") as f:
    f.write(json.dumps({
        "id": "local-only-x", "category": "dependency", "title": "本地经验",
        "common_causes": ["c"], "checks": ["k"], "hints": ["h"], "source": "local",
    }, ensure_ascii=False) + "\n")
m_local_only = ExperienceMatcher(tmp)
lt = m_local_only.match("PYTHON_DEP")
check("T11b 仅有 local 时 matcher 仍可命中（local 行为未被改变）",
      len(lt) == 1 and lt[0]["id"] == "local-only-x" and lt[0]["source"] == "local",
      f"got {[e.get('id') for e in lt]}")

# ---------------------------------------------------------------- smoke：八类端到端
SMOKE = [
    ("COMMAND_NOT_FOUND", "command_not_found"),
    ("PATH_NOT_FOUND", "path_not_found"),
    ("PYTHON_DEP", "dependency"),
    ("NODE_DEP", "dependency"),
    ("NPM_ERROR", "dependency"),
    ("VERSION_CONFLICT", "version_conflict"),
    ("PARAMETER_ERROR", "env_config"),
    ("PERMISSION_DENIED", "permission"),
    ("GIT_ERROR", "git_state"),
    ("GIT_CONFLICT", "git_state"),
    ("PORT_IN_USE", "port_occupied"),
]
smoke_bad = []
for ft, cat in SMOKE:
    c = TYPE_TO_CATEGORY.get(ft)
    e = m.match_one(ft)
    inj = build_injection(None, f"FP|{ft}", e) if e else ""
    ok = (c == cat and e is not None and e.get("category") == cat and e.get("source") == "builtin"
          and inj.strip() != "" and estimate_tokens(inj) <= TOKEN_BUDGET
          and "[Resolution 经验 · builtin]" in inj)
    if not ok:
        smoke_bad.append((ft, c, e and e.get("id"), estimate_tokens(inj) if inj else 0))
    print(f"      smoke {ft:20s} → {cat:16s} → {e and e.get('id'):26s} "
          f"tokens={estimate_tokens(inj) if inj else 0}")
check(f"SMOKE {len(SMOKE)} 个 failure_type 端到端（含 ≤800）", not smoke_bad, f"异常: {smoke_bad}")

# ---------------------------------------------------------------- 12 Step1/Step2 回归
PY = sys.executable
sub_ok = True
for script in ("test_fingerprint.py", "test_experience.py"):
    p = subprocess.run([PY, os.path.join(HERE, script)], capture_output=True, text=True, timeout=300)
    tail = [l for l in p.stdout.strip().split("\n") if l.strip()][-1:] or [""]
    print(f"      {script}: exit={p.returncode} | {tail[0]}")
    if p.returncode != 0:
        sub_ok = False
check("T12 Step 1 / Step 2 测试继续通过", sub_ok)

import shutil  # noqa: E402
shutil.rmtree(tmp, ignore_errors=True)

n_pass = sum(1 for _, c, _ in results if c)
print(f"\n===== {n_pass}/{len(results)} PASS =====")
sys.exit(0 if n_pass == len(results) else 1)
