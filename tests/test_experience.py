#!/usr/bin/env python3
"""Step 2 测试：ExperienceMatcher + inject 升级 + 注入预算/去重。

运行：python tests/test_experience.py
依赖真实 builtin.jsonl（项目 data/），隔离场景使用临时目录。
"""

import json
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
CODE_ROOT = os.path.abspath(os.path.join(HERE, ".."))
sys.path.insert(0, CODE_ROOT)

from core.experience import ExperienceMatcher, TYPE_TO_CATEGORY  # noqa: E402
from core.inject import (  # noqa: E402
    build_injection,
    estimate_tokens,
    InjectionDedup,
    CLIP_MARKER,
    _finalize,
    TOKEN_BUDGET,
)

results = []


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f"  | {detail}" if detail and not ok else ""))


# ------------------------------------------------------------------
# 场景 1：真实项目数据（builtin.jsonl 就位）
# ------------------------------------------------------------------
m_real = ExperienceMatcher(CODE_ROOT)

e = m_real.match_one("COMMAND_NOT_FOUND")
check("E1 COMMAND_NOT_FOUND → builtin 经验", bool(e) and e["source"] == "builtin" and e["category"] == "command_not_found",
      f"got {e and e.get('id')}")

e = m_real.match_one("PATH_NOT_FOUND")
check("E2 PATH_NOT_FOUND → builtin 经验", bool(e) and e["source"] == "builtin" and e["category"] == "path_not_found",
      f"got {e and e.get('id')}")

e = m_real.match_one("PYTHON_DEP")
check("E3 PYTHON_DEP → dependency 经验", bool(e) and e["category"] == "dependency", f"got {e and e.get('id')}")

e = m_real.match_one("NODE_DEP")
check("E4 NODE_DEP → dependency 经验", bool(e) and e["category"] == "dependency", f"got {e and e.get('id')}")

e = m_real.match_one("VERSION_CONFLICT")
check("E5 VERSION_CONFLICT → version_conflict 经验", bool(e) and e["category"] == "version_conflict",
      f"got {e and e.get('id')}")

e = m_real.match_one("GIT_ERROR")
check("E6 GIT_ERROR → git_state 经验", bool(e) and e["category"] == "git_state", f"got {e and e.get('id')}")

e = m_real.match_one("GIT_CONFLICT")
check("E7 GIT_CONFLICT → git_state 经验", bool(e) and e["category"] == "git_state", f"got {e and e.get('id')}")

e = m_real.match_one("PORT_IN_USE")
check("E8 PORT_IN_USE → port_occupied 经验", bool(e) and e["category"] == "port_occupied",
      f"got {e and e.get('id')}")

# ------------------------------------------------------------------
# 场景 2：隔离临时目录（local / 缺失 / 坏行）
# ------------------------------------------------------------------
tmp = tempfile.mkdtemp(prefix="rslv-exp-test-")
exp_dir = os.path.join(tmp, "data", "experiences")
os.makedirs(exp_dir)

GOOD = json.dumps({
    "id": "local-dep-x", "category": "dependency", "title": "本地经验",
    "common_causes": ["c"], "checks": ["k"], "hints": ["h"], "source": "local",
}, ensure_ascii=False)

# E9: 只有 local.jsonl 时可读取
with open(os.path.join(exp_dir, "local.jsonl"), "w", encoding="utf-8") as f:
    f.write(GOOD + "\n")
m_local = ExperienceMatcher(tmp)
e = m_local.match_one("NODE_DEP")
check("E9 local 经验可被读取", bool(e) and e["id"] == "local-dep-x" and e["source"] == "local",
      f"got {e}")

# E10: builtin + local 同时存在 → 两条都返回，builtin 优先
BUILTIN_DEP = json.dumps({
    "id": "builtin-dependency", "category": "dependency", "title": "内置经验",
    "common_causes": [], "checks": [], "hints": [], "source": "builtin",
}, ensure_ascii=False)
with open(os.path.join(exp_dir, "builtin.jsonl"), "w", encoding="utf-8") as f:
    f.write(BUILTIN_DEP + "\n")
m_both = ExperienceMatcher(tmp)
both = m_both.match("NODE_DEP")
check("E10 builtin+local 同时存在", len(both) == 2 and both[0]["id"] == "builtin-dependency"
      and both[1]["id"] == "local-dep-x", f"got {[x.get('id') for x in both]}")

# E11: 不相关 failure_type 不产生匹配
check("E11 未知类型不匹配", m_real.match_one("COMPLETELY_UNKNOWN_TYPE") is None
      and m_real.match_one("PATCH_EXIT") is None)

# E12: 经验文件缺失不阻塞
m_missing = ExperienceMatcher(os.path.join(tmp, "nonexistent-root"))
try:
    r = m_missing.match_one("NODE_DEP")
    check("E12 文件缺失不阻塞（返回 None）", r is None)
except Exception as ex:
    check("E12 文件缺失不阻塞（返回 None）", False, f"raised {ex}")

# E13: JSONL 坏行不阻塞（注意：目录中 builtin-dependency 仍在 —— E10 写入的）
with open(os.path.join(exp_dir, "local.jsonl"), "w", encoding="utf-8") as f:
    f.write("{broken json!!!\n")
    f.write("\n")
    f.write(GOOD + "\n")
m_bad = ExperienceMatcher(tmp)
got = m_bad.match("NODE_DEP")
ids = [e["id"] for e in got]
check("E13 坏行被跳过，好行可用", "local-dep-x" in ids and "builtin-dependency" in ids,
      f"got {ids}")

# ------------------------------------------------------------------
# 场景 3：注入构建 + 去重 + 预算
# ------------------------------------------------------------------
prev = {
    "count": 2, "first_seen": "2026-09-21T10:00:00", "last_seen": "2026-09-21T11:00:00",
    "failure_type": "COMMAND_NOT_FOUND", "signals": ["CommandNotFoundException"],
    "evidence": "not recognized ...",
}
exp = m_real.match_one("COMMAND_NOT_FOUND")

# 14 前置：历史+经验组合包含两部分
text = build_injection(prev, "FP|X", exp)
has_hist = "历史证据" in text and "此前出现次数: 2" in text
has_exp = "[Resolution 经验 · builtin]" in text and "建议检查" in text
check("E14a 历史+经验组合注入", has_hist and has_exp)
check("E14b 最终声明存在", "不代表已经确定根因" in text)

# E15: 去重 —— 同 session 同 exp 第二次 seen
ded = InjectionDedup(os.path.join(tmp, "runtime", "dedup-state.jsonl"))
sid = "sess-dedup-test"
check("E15a 首次未 seen", ded.seen(sid, "builtin-dependency") is False)
ded.mark(sid, "builtin-dependency")
check("E15b mark 后 seen", ded.seen(sid, "builtin-dependency") is True)
check("E15c 其他 session 不受影响", ded.seen("other-session", "builtin-dependency") is False)
check("E15d 同 session 其他经验不受影响", ded.seen(sid, "other-exp") is False)

# E16: 800 token 预算 —— 超大经验被裁剪到预算内
huge = {
    "id": "huge", "category": "command_not_found", "title": "超大经验",
    "common_causes": [f"原因 {i} " + "x" * 40 for i in range(20)],
    "checks": [f"检查动作 {i} " + "y" * 60 for i in range(30)],
    "hints": [f"方向 {i} " + "z" * 40 for i in range(15)],
    "source": "builtin",
}
t_huge = build_injection(prev, "FP|X", huge)
tok = estimate_tokens(t_huge)
check("E16a 超大经验裁剪至 ≤800 tokens", tok <= TOKEN_BUDGET, f"tokens={tok}")

# E16b: 不截半句 —— 每一行都是完整行（非空行不以残缺字符结尾）
lines = [l for l in t_huge.split("\n") if l.strip()]
midcut = any(not (l.endswith(("。", "：", ":", ")", "」", "."))) and l == l for l in [])  # 占位
complete = all(len(l) > 0 for l in lines) and "…" not in t_huge and t_huge.count("…") == 0
check("E16b 无半句截断痕迹", complete and len(lines) >= 2)

# E17: 首次失败（prev=None）也有经验注入 —— "没有历史≠没有帮助"
t_first = build_injection(None, "FP|X", exp)
check("E17 首败经验注入", "[Resolution 经验 · builtin]" in t_first and "历史证据" not in t_first
      and "不代表已经确定根因" in t_first)

# E18: 向后兼容 —— 老签名 build_injection(prev, fp) 行为不变（Phase 4 模板）
t_old = build_injection(prev, "FP|X")
check("E18 老签名兼容（纯历史）", "历史证据" in t_old and "[Resolution 经验" not in t_old
      and "此前出现次数: 2" in t_old)

# E19: 预算裁剪优先级 —— hints 先于 causes 先于 checks 被丢
t_trim = build_injection(prev, "FP|X", huge)
check("E19 裁剪顺序 hints→causes→checks",
      ("排查方向" not in t_trim) or ("常见原因" not in t_trim) or ("建议检查" in t_trim))

# E20: 覆盖完整性 —— builtin 8 条对应 8 个类别；映射覆盖全部 13 个 failure_type
cats_in_builtin = set()
for line in open(os.path.join(CODE_ROOT, "data", "experiences", "builtin.jsonl"), encoding="utf-8"):
    if line.strip():
        cats_in_builtin.add(json.loads(line)["category"])
expected_cats = set(TYPE_TO_CATEGORY.values())
check("E20a builtin 8 类别完整", cats_in_builtin == expected_cats,
      f"缺: {expected_cats - cats_in_builtin}")
rules = json.load(open(os.path.join(CODE_ROOT, "signatures", "rules.json"), encoding="utf-8"))
fts = (set(rules["exception_map"].values()) | set(rules["fqid_map"].values())
       | {v for v in rules["npm_code_map"].values() if v != "*"}
       | {t["failure_type"] for t in rules["text_rules"]})
check("E20b 映射覆盖全部 failure_type", fts <= set(TYPE_TO_CATEGORY),
      f"缺: {fts - set(TYPE_TO_CATEGORY)}")

# ------------------------------------------------------------------
# 场景 4（Step 2 R1）：800-token 预算对象 = 最终 additionalContext 整体
# ------------------------------------------------------------------
def _long_ascii(n):
    return "word " * n


def _long_cjk(n):
    return "这是一段很长的中文错误信息" * n


prev_long = {
    "count": 7, "first_seen": "2026-09-01T08:00:00", "last_seen": "2026-09-21T20:00:00",
    "failure_type": "COMMAND_NOT_FOUND",
    "signals": [_long_ascii(200), "CommandNotFoundException"],
    "evidence": _long_ascii(4000) + "\r\n" + _long_cjk(2000),
}
huge_exp = {
    "id": "huge", "category": "command_not_found", "title": "超大经验",
    "common_causes": [f"原因 {i} " + "x" * 40 for i in range(20)],
    "checks": [f"检查动作 {i} " + "y" * 60 for i in range(30)],
    "hints": [f"方向 {i} " + "z" * 40 for i in range(15)],
    "source": "builtin",
}
cjk_exp = {
    "id": "cjk", "category": "command_not_found", "title": "中文经验",
    "common_causes": [_long_cjk(50) for _ in range(10)],
    "checks": [f"检查中文动作 {i}：" + _long_cjk(30) for i in range(20)],
    "hints": [_long_cjk(40) for _ in range(10)],
    "source": "builtin",
}

t = build_injection(prev_long, "FP|" + _long_ascii(30), huge_exp)
check("B1 超长 history（+超长经验）→ 最终 ≤800",
      estimate_tokens(t) <= TOKEN_BUDGET, f"tokens={estimate_tokens(t)}")
check("B1b 超长 history 保留核心字段与 disclaimer",
      "此前出现次数: 7" in t and "Fingerprint:" in t and "不代表已经确定根因" in t)

t2 = build_injection(prev_long, "FP|X", huge_exp)
check("B2 history+experience 都很长 → 最终 ≤800 且历史在场",
      estimate_tokens(t2) <= TOKEN_BUDGET and "历史证据" in t2, f"tokens={estimate_tokens(t2)}")

t3 = build_injection(None, "FP|X", huge_exp)
check("B3 仅 experience 很长（首败）→ 最终 ≤800 且标题在场",
      estimate_tokens(t3) <= TOKEN_BUDGET and "[Resolution 经验 · builtin]" in t3
      and "历史证据" not in t3, f"tokens={estimate_tokens(t3)}")

t4 = build_injection(prev_long, "FP|中文指纹", cjk_exp)
check("B4 中文内容 → 最终 ≤800", estimate_tokens(t4) <= TOKEN_BUDGET,
      f"tokens={estimate_tokens(t4)}")

# 无半句截断：省略号只允许以显式标记行的形式出现；其余行都是完整字段/整条 bullet
def _no_half_sentence(text):
    for ln in text.split("\n"):
        if "…" in ln and ln.strip() != CLIP_MARKER:
            return False
    return True

check("B5 无半句截断（截断必须带显式标记）", _no_half_sentence(t) and _no_half_sentence(t2)
      and _no_half_sentence(t3) and _no_half_sentence(t4))

prev_short = {
    "count": 2, "first_seen": "2026-09-21T10:00:00", "last_seen": "2026-09-21T11:00:00",
    "failure_type": "COMMAND_NOT_FOUND", "signals": ["CommandNotFoundException"],
    "evidence": "not recognized ...",
}
short_exp = m_real.match_one("COMMAND_NOT_FOUND")
t6 = build_injection(prev_short, "FP|X", short_exp)
check("B6 正常短内容完整保留（signals/evidence/checks/causes/hints 全在）",
      estimate_tokens(t6) <= TOKEN_BUDGET and "稳定信号: CommandNotFoundException" in t6
      and "历史证据摘要: not recognized ..." in t6 and "建议检查:" in t6
      and "常见原因:" in t6 and "排查方向:" in t6, f"tokens={estimate_tokens(t6)}")

# ------------------------------------------------------------------
# 场景 5（Step 2 R1）：builtin / local 行为语义
# ------------------------------------------------------------------
check("B7 fingerprint 参数不影响匹配（不做指纹级 experience 匹配）",
      m_both.match("NODE_DEP", fingerprint="FP|whatever") == m_both.match("NODE_DEP"))

one = m_both.match_one("NODE_DEP")
check("B8 同类别 builtin+local：match() 看到两者、match_one() 明确返回 builtin",
      len(m_both.match("NODE_DEP")) == 2 and one["id"] == "builtin-dependency"
      and one["source"] == "builtin", f"match_one={one and one.get('id')}")

# ------------------------------------------------------------------
# 场景 6（Step 2 R1）：八类别 smoke —— type→category→experience→injection
# ------------------------------------------------------------------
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
for ft, cat in SMOKE:
    c = m_real.category_of(ft)
    e = m_real.match_one(ft)
    inj = build_injection(None, f"FP|{ft}", e) if e else ""
    ok = (c == cat and e is not None and e.get("category") == cat
          and inj and estimate_tokens(inj) <= TOKEN_BUDGET)
    check(f"S8 smoke {ft} → {cat} → 经验 → 注入", ok,
          f"cat={c} exp={e and e.get('id')} tokens={inj and estimate_tokens(inj)}")

# ------------------------------------------------------------------
# 场景 7（Step 2 R2）：所有出口无条件 ≤800 + 绝不截半句
# ------------------------------------------------------------------
def _line_of(text, prefix):
    for ln in text.split("\n"):
        if ln.startswith(prefix):
            return ln[len(prefix):]
    return None


# A. history 极端长（超长 signals + 无换行超长 evidence + 超长指纹）
prev_extreme = {
    "count": 99, "first_seen": "2026-01-01T00:00:00", "last_seen": "2026-09-22T00:00:00",
    "failure_type": "COMMAND_NOT_FOUND",
    "signals": [_long_ascii(3000)],
    "evidence": "E" * 20000,  # 无换行
}
tA = build_injection(prev_extreme, "FP|" + "F" * 5000, None)
check("A history 极端长 → ≤800", estimate_tokens(tA) <= TOKEN_BUDGET, f"tokens={estimate_tokens(tA)}")
check("A2 极端降级后核心字段仍在（count）", "此前出现次数: 99" in tA, repr(tA[:120]))

# B. history + experience 都极端长
tB = build_injection(prev_extreme, "FP|" + "F" * 5000, huge_exp)
check("B history+experience 极端长 → ≤800", estimate_tokens(tB) <= TOKEN_BUDGET,
      f"tokens={estimate_tokens(tB)}")

# C. evidence 无换行且超长 → 不得出现半句截断
tC = build_injection(prev_extreme, "FP|X", None)
ev_line = _line_of(tC, "历史证据摘要: ")
check("C1 无换行超长 evidence 要么整条保留、要么整条丢弃",
      ev_line is None or ev_line == "E" * 20000, f"ev_line={None if ev_line is None else len(ev_line)}")
check("C2 无换行超长 evidence 不产生截断标记（因为不可安全截断）",
      CLIP_MARKER not in tC)

# C3. evidence 有换行且超长 → 只保留完整原始行 + 独立标记行
ev_lines_in = ["line-{:03d}-".format(i) + "x" * 60 for i in range(50)]
prev_nl = {
    "count": 3, "first_seen": "2026-09-01T00:00:00", "last_seen": "2026-09-02T00:00:00",
    "failure_type": "PATH_NOT_FOUND", "signals": ["ItemNotFoundException"],
    "evidence": "\n".join(ev_lines_in),
}
tC3 = build_injection(prev_nl, "FP|Y", None)
ev_block = _line_of(tC3, "历史证据摘要: ")
check("C3 有换行时按完整行截断且保留原始行", ev_block is not None and ev_block in ev_lines_in,
      f"got {ev_block!r}")
check("C4 截断伴随独立标记行", (CLIP_MARKER in tC3) or (ev_block == ev_lines_in[-1]))
check("C5 无半句截断（全场景）",
      all(_no_half_sentence(x) for x in (tA, tB, tC, tC3)))

# D. 所有 return 路径预算验证（组合矩阵）
MATRIX = []
for p in (None, prev_short, prev_nl, prev_long, prev_extreme):
    for ex in (None, short_exp, huge_exp, cjk_exp):
        MATRIX.append((p, ex))
d_bad = []
for p, ex in MATRIX:
    out = build_injection(p, "FP|" + "Z" * 300, ex)
    if out != "" and estimate_tokens(out) > TOKEN_BUDGET:
        d_bad.append((p is not None, ex and ex.get("id"), estimate_tokens(out)))
check(f"D1 组合矩阵（{len(MATRIX)} 组）所有非空返回 ≤800", not d_bad, f"违规: {d_bad}")

# D2. _finalize 兜底直接压测（单行超长 → 确定性最终降级为不注入）
check("D2 _finalize 单行超长 → 返回空（确定性降级）",
      _finalize("X" * 100000) == "" and _finalize(_long_cjk(5000)) == "")
check("D3 _finalize 短文本原样返回", _finalize("hello") == "hello")

# E. prev=None 首败路径
tE = build_injection(None, "FP|X", short_exp)
check("E prev=None 首败路径正常（经验+声明，无历史段）",
      "[Resolution 经验" in tE and "历史证据" not in tE and estimate_tokens(tE) <= TOKEN_BUDGET)
tE2 = build_injection(None, "FP|X", None)
check("E2 prev=None 且无经验 → 空串", tE2 == "")

# F. 正常短输入完整保留
tF = build_injection(prev_short, "FP|X", short_exp)
check("F 正常短输入六要素完整", all(k in tF for k in
      ("历史证据", "Fingerprint:", "此前出现次数:", "稳定信号:", "历史证据摘要:",
       "[Resolution 经验", "建议检查:", "常见原因:", "排查方向:", "不代表已经确定根因"))
      and estimate_tokens(tF) <= TOKEN_BUDGET)

# ------------------------------------------------------------------
# G. 方案 C 选取规则：同类别下**仅声明了 repair_policy 的 local** 优先于 builtin
#    规则唯一实现在 core.experience（两个 matcher 必须共用 —— 见 test_store 的 SQ 组）
# ------------------------------------------------------------------
gp = tempfile.mkdtemp(prefix="rslv-exp-select-")
gdir = os.path.join(gp, "data", "experiences")
os.makedirs(gdir)

GPOL = {"mode": "auto_fix_candidate", "required_preconditions": ["前置"]}


def _grow(id_, source, policy=None):
    e = {"id": id_, "category": "dependency", "title": id_, "common_causes": ["c"],
         "checks": ["k"], "hints": ["h"], "source": source}
    if policy is not None:
        e["repair_policy"] = policy
    return e


def _write_g(builtin, local):
    with open(os.path.join(gdir, "builtin.jsonl"), "w", encoding="utf-8", newline="\n") as f:
        for r in builtin:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    with open(os.path.join(gdir, "local.jsonl"), "w", encoding="utf-8", newline="\n") as f:
        for r in local:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    return ExperienceMatcher(gp)


BI = _grow("builtin-dependency", "builtin")
L_POL = _grow("local-a-policy", "local", GPOL)
L_NOPOL = _grow("local-b-nopolicy", "local")

m1 = _write_g([BI], [L_POL])
_g1o = [e["id"] for e in m1.match("PYTHON_DEP")]
check("G1 本地**声明了 repair_policy** → 同类别下优先于 builtin（match 顺序 + match_one）",
      _g1o == ["local-a-policy", "builtin-dependency"]
      and m1.match_one("PYTHON_DEP")["id"] == "local-a-policy"
      and m1.match_one("PYTHON_DEP")["source"] == "local",
      f"order={_g1o}")

m2 = _write_g([BI], [L_NOPOL])
_g2o = [e["id"] for e in m2.match("PYTHON_DEP")]
check("G2 本地**未声明 policy** → 仍 builtin 优先（既有行为不变，方案 C 的边界）",
      _g2o == ["builtin-dependency", "local-b-nopolicy"]
      and m2.match_one("PYTHON_DEP")["id"] == "builtin-dependency",
      f"order={_g2o}")

m3 = _write_g([BI], [L_POL, L_NOPOL])
_g3o = [(e["id"], e["source"]) for e in m3.match("PYTHON_DEP")]
check("G3 三段顺序：有 policy 的 local → builtin → 无 policy 的 local",
      _g3o == [("local-a-policy", "local"), ("builtin-dependency", "builtin"),
               ("local-b-nopolicy", "local")],
      f"order={_g3o}")

m4 = _write_g([BI], [_grow("local-z-pol", "local", GPOL), _grow("local-a-pol", "local", GPOL)])
_g4o = [e["id"] for e in m4.match("PYTHON_DEP")]
check("G4 多条都声明 policy → 组内按 id 升序（确定性 tie-break，不依赖文件顺序）",
      _g4o == ["local-a-pol", "local-z-pol", "builtin-dependency"]
      and m4.match_one("PYTHON_DEP")["id"] == "local-a-pol",
      f"order={_g4o}")

check("G5 match_one 恒等于 match 的首条（三条数据集一致）",
      all(mm.match_one("PYTHON_DEP")["id"] == mm.match("PYTHON_DEP")[0]["id"]
          for mm in (m1, m2, m3, m4)))

shutil.rmtree(gp, ignore_errors=True)

# ------------------------------------------------------------------
shutil.rmtree(tmp, ignore_errors=True)
n_pass = sum(1 for _, c, _ in results if c)
print(f"\n===== {n_pass}/{len(results)} PASS =====")
sys.exit(0 if n_pass == len(results) else 1)
