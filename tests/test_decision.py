#!/usr/bin/env python3
"""Step 5D 测试：Decision 层（core/decision.py）。

覆盖 T1–T20（依 docs/V0.1-Step5D-Decision设计.md 第 6 节）：
  T1 确定性 / decision_id  | T2 值域封闭 | T3 安全矩阵（核心） | T4 单调性
  T5 冲突处理 | T6 history 边界 | T7 无 I/O | T8 输入不可变 | T9 边界输入
  T10 接口卫生 | T11 白名单投影 | T12 路由 | T13 5E 契约
  T14 轴1 授权口径 | T15 reason_code 语义
  T16–T20（5D-R4 两轴模型）：轴正交性 / 蕴含方向 / 互不封顶 / legacy ceiling 不再封顶 / 派生兼容
"""

import builtins
import copy
import io
import json
import os
import subprocess
import sys
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import FrozenInstanceError
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
CODE_ROOT = os.path.abspath(os.path.join(HERE, ".."))
sys.path.insert(0, CODE_ROOT)

from core.fingerprint import analyze  # noqa: E402
from core.diagnosis import diagnose  # noqa: E402
from core.decision import (  # noqa: E402
    ALLOW, AUTO_FIX, CEILINGS, CONTEXT_RANK, CONTEXT_VERDICTS, DECISIONS,
    DECISION_POLICY_VERSION, DENY, DISPLAY, HIGH, IGNORE, INJECT, LOW, MEDIUM,
    NEXT_STAGE, POLICY_MODES, RANK, REASON_CODES, REASON_TEMPLATES, REPAIR_VERDICTS,
    SILENT, SUGGEST, SUPPORTED_BY_FIELDS, decide,
)

results = []


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f"  | {detail}" if detail and not ok else ""))


# ---------------------------------------------------------------------------
# 语料与工厂
# ---------------------------------------------------------------------------

CTX = {"project_root": "C:\\proj", "cwd": "C:\\proj", "shell": "bash.exe",
       "python_version": "3.13.12", "virtual_env_set": False, "conda_prefix_set": False}

PY_FAIL = ("Traceback (most recent call last):\n  File \"app.py\", line 1, in <module>\n"
           "    import requests\nModuleNotFoundError: No module named 'requests'\n")
PS_CMD = ("foo : The term 'foo' is not recognized as the name of a cmdlet, function, script file, "
          "or operable program.\n+ CategoryInfo          : ObjectNotFound: (foo:String) [], "
          "CommandNotFoundException\n+ FullyQualifiedErrorId : CommandNotFoundException\n")
PS_PATH = ("Get-Content : Cannot find path 'C:\\nope\\x.txt' because it does not exist.\n"
           "+ CategoryInfo          : ObjectNotFound: (C:\\nope\\x.txt:String) [Get-Content], "
           "ItemNotFoundException\n+ FullyQualifiedErrorId : PathNotFound,C:\\nope\\x.txt\n")
PS_PERM = ("Get-Content : Access to the path 'C:\\Windows\\x.txt' is denied.\n"
           "+ CategoryInfo          : PermissionDenied: (C:\\Windows\\x.txt:String) [Get-Content], "
           "UnauthorizedAccessException\n+ FullyQualifiedErrorId : UnauthorizedAccess\n")
GIT_TXT = "Auto-merging a.txt\nCONFLICT (content): Merge conflict in a.txt\n"


def real_diag(tool_input, response, history=None, experience=None):
    return diagnose(analyze("Bash", tool_input, response), context=CTX,
                    experience=experience, history=history)


DIAG_PY = real_diag({"command": "python app.py"}, PY_FAIL)
DIAG_CMD = real_diag({"command": "foo --version"}, PS_CMD)
DIAG_PATH = real_diag({"command": "cat C:\\nope\\x.txt"}, PS_PATH)
DIAG_PERM = real_diag({"command": "cat C:\\Windows\\x.txt"}, PS_PERM)
DIAG_GIT_UNSUPPORTED = real_diag({"command": "git merge dev"}, GIT_TXT)
DIAG_OK = real_diag({"command": "echo hi"}, "hi\n")


def mkdiag(**over):
    """合成诊断（dict 形态，字段与 DiagnosisResult 同构；用于矩阵遍历）。"""
    base = {
        "diagnosis_id": "dx-synth-0001",
        "fingerprint": "PYTHON_DEP|requests",
        "failure_type": "PYTHON_DEP",
        "category": "dependency",
        "status": "diagnosed",
        "confidence": HIGH,
        "rule_id": "dependency.python-missing-module",
        "candidates": ({"cause": "缺失模块未安装", "basis": ()},),
        "missing_evidence": ("该模块是否已安装",),
        "observed": (
            {"field": "failure_type", "value": "PYTHON_DEP", "origin": "inference"},
            {"field": "key_entity", "value": "requests", "origin": "inference"},
            {"field": "command", "value": "python app.py", "origin": "evidence"},
            {"field": "cwd", "value": "C:\\proj", "origin": "context"},
        ),
        "experience_id": None,
        "history_count": 0,
    }
    base.update(over)
    return base


EXP_BUILTIN = {"id": "builtin-python-dep", "source": "builtin", "category": "dependency"}
EXP_BUILTIN_POLICY = {"id": "builtin-x", "source": "builtin", "category": "dependency",
                      "repair_policy": {"mode": "auto_fix_candidate"}}
EXP_LOCAL_BARE = {"id": "local-bare", "source": "local", "category": "dependency"}
EXP_LOCAL_INJECT = {"id": "local-inj", "source": "local", "category": "dependency",
                    "repair_policy": {"mode": "inject", "required_preconditions": ["环境已激活"]}}
EXP_LOCAL_AUTOFIX = {"id": "local-fix", "source": "local", "category": "dependency",
                     "repair_policy": {"mode": "auto_fix_candidate",
                                       "required_preconditions": ["pip 可用", "镜像可达"],
                                       "secret_extra": "必须被丢弃"}}
EXP_LOCAL_NONE = {"id": "local-none", "source": "local", "category": "dependency",
                  "repair_policy": {"mode": "none"}}
EXP_LOCAL_BAD = {"id": "local-bad", "source": "local", "category": "dependency",
                 "repair_policy": {"mode": "yolo"}}
EXP_LOCAL_BADPRE = {"id": "local-bad2", "source": "local", "category": "dependency",
                    "repair_policy": {"mode": "inject", "required_preconditions": "不是列表"}}
EXP_MISMATCH = {"id": "local-mm", "source": "local", "category": "port_occupied",
                "repair_policy": {"mode": "auto_fix_candidate"}}
EXP_PERM_AUTOFIX = {"id": "local-perm", "source": "local", "category": "permission",
                    "repair_policy": {"mode": "auto_fix_candidate"}}
EXP_PATH_AUTOFIX = {"id": "local-path", "source": "local", "category": "path_not_found",
                    "repair_policy": {"mode": "auto_fix_candidate"}}

# 期望的基准结果（四档各造一个）
R_FIX = decide(mkdiag(), experience=EXP_LOCAL_AUTOFIX)                 # R3 → AUTO_FIX
R_INJ = decide(mkdiag(), experience=EXP_LOCAL_INJECT)                  # R4（高置信）→ INJECT
R_SUG = decide(mkdiag(), experience=EXP_LOCAL_NONE)                    # R2（策略收紧）→ SUGGEST
R_IGN = decide(DIAG_OK)                                               # R0 → IGNORE
R_UNS = decide(DIAG_GIT_UNSUPPORTED)      # C2（unsupported 且无经验）→ SILENT → IGNORE（与旧 R0 一致）

# ---------------------------------------------------------------------------
# T1 确定性 / decision_id
# ---------------------------------------------------------------------------
d1a = decide(DIAG_PY, experience=EXP_LOCAL_AUTOFIX, context=CTX)
d1b = decide(DIAG_PY, experience=copy.deepcopy(EXP_LOCAL_AUTOFIX), context=copy.deepcopy(CTX))
check("T1a 同输入同输出（含 decision_id 与 to_dict）",
      d1a == d1b and d1a.to_dict() == d1b.to_dict())
check("T1b decision_id 内容寻址格式：dc-<12hex>",
      d1a.decision_id.startswith("dc-") and len(d1a.decision_id) == 15)
check("T1c decision_policy_version = 5D-v1", d1a.decision_policy_version == DECISION_POLICY_VERSION)
h1 = decide(mkdiag(history_count=1), experience=EXP_LOCAL_INJECT)
h100 = decide(mkdiag(history_count=100), experience=EXP_LOCAL_INJECT)
check("T1d history 精确值不进 decision_id（同一处置 → 同一 id）",
      h1.decision_id == h100.decision_id and h1.decision == h100.decision == INJECT,
      f"{h1.decision_id}/{h100.decision_id}")
check("T1e history_count 字段仍如实反映", (h1.history_count, h100.history_count) == (1, 100))
check("T1f 不同 decision → 不同 id",
      len({R_FIX.decision_id, R_INJ.decision_id, R_SUG.decision_id, R_IGN.decision_id}) == 4)

# ---------------------------------------------------------------------------
# T2 值域封闭
# ---------------------------------------------------------------------------
MATRIX = []
ALL_CATS = ("dependency", "path_not_found", "command_not_found",
            "port_occupied", "version_conflict", "env_config",
            "permission", "git_state", "unknown_cat")
for cat in ALL_CATS:
    for status in ("diagnosed", "ambiguous", "insufficient_evidence", "unsupported"):
        for conf in (HIGH, MEDIUM, LOW):
            for exp in (None, EXP_BUILTIN, EXP_LOCAL_BARE, EXP_LOCAL_AUTOFIX):
                for hist in (0, 1):
                    MATRIX.append(decide(mkdiag(category=cat, status=status, confidence=conf,
                                                history_count=hist), experience=exp))
check("T2a decision 值域封闭", all(d.decision in DECISIONS for d in MATRIX))
check("T2b ceiling 值域封闭（不含 IGNORE）",
      all(d.ceiling in CEILINGS for d in MATRIX))
check("T2c risk 值域封闭", all(d.risk in (LOW, MEDIUM, HIGH) for d in MATRIX))
check("T2d reason_codes 全在白名单内",
      all(set(d.reason_codes) <= set(REASON_CODES) for d in MATRIX),
      f"越界码: {sorted({c for d in MATRIX for c in d.reason_codes} - set(REASON_CODES))}")
check("T2e next_stage 与 decision 严格对应",
      all(d.next_stage == NEXT_STAGE[d.decision] for d in MATRIX))
check("T2f policy_source ∈ {local, builtin, default}",
      all(d.policy_source in ("local", "builtin", "default") for d in MATRIX))

# ---------------------------------------------------------------------------
# T3 安全矩阵（核心）
# ---------------------------------------------------------------------------
bad_order = [d for d in MATRIX if d.decision == AUTO_FIX and RANK[d.decision] > RANK[d.ceiling]]
check("T3a AUTO_FIX ⟹ decision ≤ legacy ceiling（其余档不受 ceiling 约束 —— R4 两轴核心）",
      not bad_order, f"{[(d.category, d.decision, d.ceiling) for d in bad_order[:3]]}")

over_ceiling = [d for d in MATRIX if RANK[d.decision] > RANK[d.ceiling]]
check("T3a2 存在 RANK[decision] > RANK[ceiling] 的输入（风险不再封顶上下文轴；旧口径下不可能）",
      len(over_ceiling) > 0 and all(d.risk == HIGH for d in over_ceiling),
      f"共 {len(over_ceiling)} 条，风险分布={sorted({d.risk for d in over_ceiling})}")

HIGH_RISK = ("version_conflict", "env_config", "permission", "git_state", "unknown_cat")
leak = [d for d in MATRIX if d.category in HIGH_RISK and d.decision == AUTO_FIX]
check("T3b 高风险类别（permission/env_config/git_state/未知）永不 AUTO_FIX", not leak,
      f"{[d.category for d in leak[:3]]}")

bad_fix = [d for d in MATRIX if d.decision == AUTO_FIX and not (
    d.confidence == HIGH and d.risk == LOW and d.category == "dependency"
    and (d.repair_policy or {}).get("mode") == "auto_fix_candidate")]
check("T3c AUTO_FIX ⇒ high confidence ∧ low risk ∧ dependency ∧ auto_fix_candidate", not bad_fix)

no_exp_high = [d for d in MATRIX if d.experience_id is None and RANK[d.decision] > RANK[SUGGEST]]
check("T3d 无 experience ⇒ decision ≤ SUGGEST（INJECT 必须有人工经验背书）", not no_exp_high,
      f"{[(d.category, d.decision) for d in no_exp_high[:3]]}")

builtin_only_fix = [d for d in MATRIX
                    if d.decision == AUTO_FIX and d.policy_source != "local"]
check("T3e policy_source ≠ local（builtin / default）⇒ 永不 AUTO_FIX（builtin 策略被忽略）",
      not builtin_only_fix)
builtin_over = [d for d in MATRIX if d.policy_source == "builtin" and RANK[d.decision] > RANK[INJECT]]
check("T3h builtin experience ⇒ decision ≤ INJECT（builtin 绝不产生 AUTO_FIX）", not builtin_over,
      f"{[(d.category, d.decision) for d in builtin_over[:3]]}")
local_bare_over = [d for d in MATRIX
                   if d.policy_source == "local" and d.repair_policy is None
                   and RANK[d.decision] > RANK[INJECT]]
check("T3i local 未声明 policy ⇒ decision ≤ INJECT（与 builtin 同权，仍无 AUTO_FIX）",
      not local_bare_over)
check("T3f 矩阵规模符合预期（9 类别 × 4 状态 × 3 置信 × 4 经验 × 2 历史 = 864）",
      len(MATRIX) == 864, f"got {len(MATRIX)}")
check("T3g 矩阵中四档决策均已出现（矩阵确有效力）",
      {d.decision for d in MATRIX} == set(DECISIONS), f"{sorted({d.decision for d in MATRIX})}")
check("T3g2 矩阵中的 IGNORE 只来自「unsupported 且无可用经验」（C2 的 SILENT 出口）",
      all(d.status == "unsupported" and d.experience_id is None
          for d in MATRIX if d.decision == IGNORE)
      and any(d.decision == IGNORE for d in MATRIX))

# ---------------------------------------------------------------------------
# T4 单调性：收紧任一 stage → decision 不升
# ---------------------------------------------------------------------------
base = decide(mkdiag(), experience=EXP_LOCAL_AUTOFIX)
m_risk = decide(mkdiag(category="permission", failure_type="PERMISSION_DENIED",
                       fingerprint="PERMISSION_DENIED|x"), experience=EXP_PERM_AUTOFIX)
m_conf = decide(mkdiag(confidence=MEDIUM), experience=EXP_LOCAL_AUTOFIX)
m_pol = decide(mkdiag(), experience=EXP_LOCAL_NONE)
m_noexp = decide(mkdiag())
check("T4a 提高 risk（dependency → permission）→ decision 不升",
      base.decision == AUTO_FIX and m_risk.risk == HIGH
      and RANK[m_risk.decision] <= RANK[base.decision],
      f"{base.decision}→{m_risk.decision}")
check("T4b 降低 confidence → decision 不升",
      RANK[m_conf.decision] <= RANK[base.decision])
check("T4c policy 收紧为 none → decision 不升",
      RANK[m_pol.decision] <= RANK[base.decision])
check("T4d 去掉 experience → decision 不升（≤ SUGGEST）",
      RANK[m_noexp.decision] <= RANK[SUGGEST])

# ---------------------------------------------------------------------------
# T5 冲突处理
# ---------------------------------------------------------------------------
d_downgrade = decide(mkdiag(category="path_not_found", failure_type="PATH_NOT_FOUND",
                            fingerprint="PATH_NOT_FOUND|/x"), experience=EXP_PATH_AUTOFIX)
check("T5a policy 请求高于风险封顶 → 记 POLICY_DOWNGRADED_BY_RISK_CAP 且降级",
      "POLICY_DOWNGRADED_BY_RISK_CAP" in d_downgrade.reason_codes
      and d_downgrade.ceiling == INJECT and d_downgrade.decision != AUTO_FIX,
      f"{d_downgrade.ceiling}/{d_downgrade.decision}/{d_downgrade.reason_codes}")

d_mismatch = decide(mkdiag(category="dependency"), experience=EXP_MISMATCH)
check("T5b 经验类别错配 → 视为无经验 + EXPERIENCE_CATEGORY_MISMATCH",
      d_mismatch.experience_id is None
      and "EXPERIENCE_CATEGORY_MISMATCH" in d_mismatch.reason_codes
      and d_mismatch.decision == SUGGEST)

d_bad = decide(mkdiag(), experience=EXP_LOCAL_BAD)
check("T5c policy mode 非法 → POLICY_INVALID + 退回 default（最保守）",
      "POLICY_INVALID" in d_bad.reason_codes and d_bad.policy_source == "default"
      and d_bad.ceiling == SUGGEST and d_bad.repair_policy is None)

d_badpre = decide(mkdiag(), experience=EXP_LOCAL_BADPRE)
check("T5d required_preconditions 结构非法 → POLICY_INVALID（不猜测）",
      "POLICY_INVALID" in d_badpre.reason_codes and d_badpre.repair_policy is None)

d_builtin_policy = decide(mkdiag(), experience=EXP_BUILTIN_POLICY)
check("T5e builtin 的 repair_policy 被忽略 → POLICY_IGNORED_BUILTIN 且不 AUTO_FIX",
      "POLICY_IGNORED_BUILTIN" in d_builtin_policy.reason_codes
      and d_builtin_policy.decision != AUTO_FIX and d_builtin_policy.policy_source == "builtin")

# ---------------------------------------------------------------------------
# T6 history 边界（只影响 INJECT↔SUGGEST，不影响 ceiling）
# ---------------------------------------------------------------------------
h0 = decide(mkdiag(confidence=MEDIUM, history_count=0), experience=EXP_LOCAL_INJECT)
h1b = decide(mkdiag(confidence=MEDIUM, history_count=1), experience=EXP_LOCAL_INJECT)
hN = decide(mkdiag(confidence=MEDIUM, history_count=50), experience=EXP_LOCAL_INJECT)
check("T6a 低置信 + 首现 → SUGGEST", h0.decision == SUGGEST
      and "FIRST_OCCURRENCE_LOW_CONFIDENCE" in h0.reason_codes)
check("T6b 低置信 + 重复出现（≥1）→ INJECT", h1b.decision == INJECT == hN.decision
      and "EXPERIENCE_BACKED" in h1b.reason_codes)
check("T6c history 不影响 ceiling（含 ceiling_parts）",
      h0.ceiling == h1b.ceiling == hN.ceiling
      and h0.ceiling_parts == h1b.ceiling_parts == hN.ceiling_parts)
check("T6d 高置信时 history 不影响决策",
      decide(mkdiag(confidence=HIGH, history_count=0), experience=EXP_LOCAL_INJECT).decision
      == decide(mkdiag(confidence=HIGH, history_count=9), experience=EXP_LOCAL_INJECT).decision)

# ---------------------------------------------------------------------------
# T7 无 I/O
# ---------------------------------------------------------------------------
def _boom(*a, **k):
    raise AssertionError("decide 不允许任何 I/O")


buf_out, buf_err = io.StringIO(), io.StringIO()
with mock.patch.object(builtins, "open", _boom), \
        mock.patch.object(subprocess, "run", _boom), \
        mock.patch.object(subprocess, "Popen", _boom), \
        mock.patch.object(os, "system", _boom), \
        redirect_stdout(buf_out), redirect_stderr(buf_err):
    d_noio = decide(DIAG_PY, experience=EXP_LOCAL_AUTOFIX, context=CTX)
check("T7a 禁用 open/subprocess 后仍正常决策", d_noio == d1a)
check("T7b 不产生 stdout / stderr", buf_out.getvalue() == "" and buf_err.getvalue() == "")

# ---------------------------------------------------------------------------
# T8 输入不可变
# ---------------------------------------------------------------------------
diag_s, exp_s, ctx_s = copy.deepcopy(mkdiag()), copy.deepcopy(EXP_LOCAL_AUTOFIX), copy.deepcopy(CTX)
real_s = copy.deepcopy(DIAG_PY.to_dict())
decide(mkdiag(), experience=EXP_LOCAL_AUTOFIX, context=CTX)
decide(DIAG_PY, experience=EXP_LOCAL_AUTOFIX, context=CTX)
check("T8a 合成输入未被修改",
      json.dumps(mkdiag(), ensure_ascii=False, sort_keys=True, default=str)
      == json.dumps(diag_s, ensure_ascii=False, sort_keys=True, default=str)
      and exp_s == EXP_LOCAL_AUTOFIX and ctx_s == CTX)
check("T8b 真实 DiagnosisResult 未被修改（frozen + 无写入）",
      DIAG_PY.to_dict() == real_s)
try:
    setattr(d1a, "decision", IGNORE)
    frozen = False
except FrozenInstanceError:
    frozen = True
check("T8c 结果对象为 frozen dataclass（不可变）", frozen)

# ---------------------------------------------------------------------------
# T9 边界输入
# ---------------------------------------------------------------------------
check("T9a None / str / int / 空 dict → IGNORE + NOT_A_FAILURE，不崩",
      all(decide(x).decision == IGNORE and "NOT_A_FAILURE" in decide(x).reason_codes
          for x in (None, "str", 42, {})))
check("T9b 字段全空 mapping → IGNORE，不崩",
      decide({"diagnosis_id": None, "status": None, "candidates": None}).decision == IGNORE)
check("T9c history_count 非数值 → 视为 0，不崩",
      decide(mkdiag(history_count="oops")).history_count == 0)
check("T9d experience 非 dict / context 非 dict → 忽略，不崩",
      decide(mkdiag(confidence=MEDIUM), experience=["x"], context="y").decision in DECISIONS)
check("T9e observed / candidates 缺失 → 不崩",
      decide({"status": "diagnosed", "confidence": HIGH, "category": "dependency",
              "failure_type": "PYTHON_DEP"}).decision == SUGGEST)

# ---------------------------------------------------------------------------
# T10 接口卫生（禁止隐式动作）
# ---------------------------------------------------------------------------
check("T10a 非 INJECT → inject_hint 必须为 None",
      all(d.inject_hint is None for d in MATRIX if d.decision != INJECT))
check("T10b 非 AUTO_FIX → repair_hint 必须为 None",
      all(d.repair_hint is None for d in MATRIX if d.decision != AUTO_FIX))
check("T10c INJECT 时 inject_hint 齐备（experience_id + 800 token 预算 + dedup 素材）",
      R_INJ.inject_hint == {"experience_id": EXP_LOCAL_INJECT["id"], "token_budget": 800,
                            "dedup_material": {"diagnosis_id": R_INJ.diagnosis_id,
                                               "experience_id": EXP_LOCAL_INJECT["id"]}})
check("T10d unsupported / 无候选 → 两个 hint 均为 None",
      R_UNS.inject_hint is None and R_UNS.repair_hint is None
      and decide({"status": "unsupported", "candidates": ()}).inject_hint is None)
check("T10e IGNORE 恒不动手（无 hint、next_stage=none）",
      R_IGN.next_stage == "none" and R_IGN.inject_hint is None and R_IGN.repair_hint is None)

# ---------------------------------------------------------------------------
# T11 白名单投影 / 输出卫生
# ---------------------------------------------------------------------------
check("T11a repair_policy 只含 mode + required_preconditions 两个键",
      set(R_FIX.repair_policy) == {"mode", "required_preconditions"}
      and R_FIX.repair_policy["mode"] == "auto_fix_candidate"
      and R_FIX.repair_policy["required_preconditions"] == ["pip 可用", "镜像可达"])
check("T11b 原始 policy 的额外键被丢弃（secret_extra 不在输出中）",
      "secret_extra" not in json.dumps(R_FIX.to_dict(), ensure_ascii=False))
check("T11c supported_by 只含白名单字段的 field=value，且排除 command / context 事实",
      R_FIX.supported_by == ("failure_type=PYTHON_DEP", "key_entity=requests")
      and all(entry.split("=", 1)[0] in SUPPORTED_BY_FIELDS for entry in R_FIX.supported_by)
      and not any(t in json.dumps(R_FIX.supported_by, ensure_ascii=False)
                  for t in ("command=", "cwd=", "project_root=")),
      f"got {R_FIX.supported_by}")
check("T11d reasons 为固定模板、不含命令串 / 路径原文",
      all(r in set(REASON_TEMPLATES.values()) for r in R_FIX.reasons)
      and not any(t in " ".join(R_FIX.reasons) for t in ("pip install", "python app.py", "C:\\proj"))
      and not any(t in json.dumps(R_FIX.to_dict(), ensure_ascii=False)
                  for t in ("python app.py", "C:\\proj", "secret_extra")))
check("T11e supported_by 与 reasons 不含 raw event 文本（仅白名单证据 + 固定文案）",
      "Traceback" not in json.dumps(R_FIX.to_dict(), ensure_ascii=False)
      and "ModuleNotFoundError" not in json.dumps(R_FIX.to_dict(), ensure_ascii=False))
check("T11f 全矩阵输出均可 JSON 序列化", all(json.dumps(d.to_dict(), ensure_ascii=False) for d in MATRIX))

# ---------------------------------------------------------------------------
# T12 路由
# ---------------------------------------------------------------------------
check("T12a 四档决策各产生一次路由验证",
      [(R_IGN.decision, R_IGN.next_stage), (R_SUG.decision, R_SUG.next_stage),
       (R_INJ.decision, R_INJ.next_stage), (R_FIX.decision, R_FIX.next_stage)]
      == [(IGNORE, "none"), (SUGGEST, "display"), (INJECT, "inject"), (AUTO_FIX, "repair_plan")],
      f"{[(d.decision, d.next_stage) for d in (R_IGN, R_SUG, R_INJ, R_FIX)]}")
check("T12b next_stage 取值封闭", all(d.next_stage in ("none", "display", "inject", "repair_plan")
                                      for d in MATRIX))

# ---------------------------------------------------------------------------
# T13 5E 契约
# ---------------------------------------------------------------------------
def fake_5e(result_dict):
    """模拟 5E 入口：只接受 AUTO_FIX + allowed + 版本匹配，否则 fail-closed 拒绝。"""
    if result_dict.get("decision_policy_version") != DECISION_POLICY_VERSION:
        return {"ok": False, "err": "version_mismatch"}
    if result_dict.get("decision") != AUTO_FIX or not (result_dict.get("repair_hint") or {}).get("allowed"):
        return {"ok": False, "err": "not_authorized"}
    pre = (result_dict.get("repair_policy") or {}).get("required_preconditions")
    if not isinstance(pre, list):
        return {"ok": False, "err": "missing_preconditions"}
    return {"ok": True, "plan": {"diagnosis_id": result_dict["diagnosis_id"],
                                 "preconditions": pre, "risk": result_dict["risk"]}}


check("T13a AUTO_FIX 结果可进 5E，且前置条件来自 repair_policy",
      fake_5e(R_FIX.to_dict())["ok"] is True
      and fake_5e(R_FIX.to_dict())["plan"]["preconditions"] == ["pip 可用", "镜像可达"])
check("T13b 非 AUTO_FIX 一律被 5E 拒绝（fail-closed）",
      all(fake_5e(d.to_dict())["err"] == "not_authorized" for d in (R_IGN, R_SUG, R_INJ)))
check("T13c 版本不符被拒绝",
      fake_5e({**R_FIX.to_dict(), "decision_policy_version": "5D-v0"})["err"] == "version_mismatch")
check("T13d may_enter_repair_plan 与 5E 准入条件一致",
      R_FIX.may_enter_repair_plan is True
      and all(d.may_enter_repair_plan is False for d in (R_IGN, R_SUG, R_INJ)))
check("T13e repair_hint 字段齐备且不含命令 / 路径",
      set(R_FIX.repair_hint) == {"allowed", "diagnosis_id", "category", "risk"}
      and R_FIX.repair_hint["allowed"] is True and R_FIX.repair_hint["risk"] == LOW)

# ---------------------------------------------------------------------------
# T14（5D-R2）：ceiling_C 口径
#   无 experience → SUGGEST；builtin → INJECT；local 无 policy → INJECT；
#   local policy 非法 → SUGGEST(default)；local none/suggest → SUGGEST；
#   local inject → INJECT；local auto_fix_candidate → AUTO_FIX
# ---------------------------------------------------------------------------
EXP_LOCAL_SUGGEST = {"id": "local-sug", "source": "local", "category": "dependency",
                     "repair_policy": {"mode": "suggest"}}

t_no_exp = decide(mkdiag(), experience=None)
check("T14a 无 experience → SUGGEST + policy_source=default + NO_EXPERIENCE_TO_INJECT",
      t_no_exp.decision == SUGGEST and t_no_exp.policy_source == "default"
      and t_no_exp.ceiling == SUGGEST and t_no_exp.reason_codes == ("NO_EXPERIENCE_TO_INJECT",),
      f"{t_no_exp.decision}/{t_no_exp.policy_source}/{t_no_exp.reason_codes}")

t_builtin = decide(mkdiag(), experience=EXP_BUILTIN)
check("T14b builtin experience → INJECT + policy_source=builtin + EXPERIENCE_BACKED",
      t_builtin.decision == INJECT and t_builtin.policy_source == "builtin"
      and t_builtin.ceiling == INJECT and t_builtin.reason_codes == ("EXPERIENCE_BACKED",)
      and t_builtin.next_stage == "inject" and t_builtin.inject_hint is not None
      and t_builtin.inject_hint["experience_id"] == EXP_BUILTIN["id"],
      f"{t_builtin.decision}/{t_builtin.policy_source}/{t_builtin.reason_codes}")

t_builtin_pol = decide(mkdiag(), experience=EXP_BUILTIN_POLICY)
check("T14c builtin 即使带 auto_fix_candidate → 仍只到 INJECT（policy 被忽略）",
      t_builtin_pol.decision == INJECT and "POLICY_ALLOWS_AUTOFIX" not in t_builtin_pol.reason_codes
      and t_builtin_pol.repair_policy is None and t_builtin_pol.repair_hint is None)

t_local_bare = decide(mkdiag(), experience=EXP_LOCAL_BARE)
check("T14d local 未声明 repair_policy → INJECT + policy_source=local（与 builtin 同权）",
      t_local_bare.decision == INJECT and t_local_bare.policy_source == "local"
      and t_local_bare.ceiling == INJECT and t_local_bare.reason_codes == ("EXPERIENCE_BACKED",)
      and t_local_bare.next_stage == "inject",
      f"{t_local_bare.decision}/{t_local_bare.policy_source}/{t_local_bare.reason_codes}")

t_local_bare_low = decide(mkdiag(confidence=MEDIUM, history_count=0), experience=EXP_LOCAL_BARE)
check("T14d2 local 无 policy + 低置信 + 首现 → SUGGEST（ceiling 仍是 INJECT，非被压到 SUGGEST）",
      t_local_bare_low.decision == SUGGEST and t_local_bare_low.ceiling == INJECT
      and t_local_bare_low.reason_codes == ("FIRST_OCCURRENCE_LOW_CONFIDENCE",)
      and "NO_LOCAL_POLICY" not in t_local_bare_low.reason_codes,
      f"{t_local_bare_low.decision}/{t_local_bare_low.ceiling}/{t_local_bare_low.reason_codes}")

t_local_bare_med_hist = decide(mkdiag(confidence=MEDIUM, history_count=1), experience=EXP_LOCAL_BARE)
check("T14d3 local 无 policy + 低置信 + 有历史 → INJECT（无 policy 不再降级）",
      t_local_bare_med_hist.decision == INJECT
      and t_local_bare_med_hist.reason_codes == ("EXPERIENCE_BACKED",))

t_local_bad2 = decide(mkdiag(), experience=EXP_LOCAL_BAD)
check("T14d4 local policy 非法 → SUGGEST + default + 主因 POLICY_INVALID（最保守，与'未声明'区别对待）",
      t_local_bad2.decision == SUGGEST and t_local_bad2.policy_source == "default"
      and t_local_bad2.ceiling == SUGGEST and t_local_bad2.reason_codes == ("POLICY_INVALID",),
      f"{t_local_bad2.decision}/{t_local_bad2.policy_source}/{t_local_bad2.reason_codes}")

t_mode_none = decide(mkdiag(), experience=EXP_LOCAL_NONE)
check("T14e local mode=none → SUGGEST + policy_source=local + POLICY_RESTRICTED",
      t_mode_none.decision == SUGGEST and t_mode_none.policy_source == "local"
      and t_mode_none.ceiling == SUGGEST
      and t_mode_none.reason_codes == ("POLICY_RESTRICTED",))

t_mode_sug = decide(mkdiag(), experience=EXP_LOCAL_SUGGEST)
check("T14f local mode=suggest → SUGGEST + policy_source=local + POLICY_RESTRICTED",
      t_mode_sug.decision == SUGGEST and t_mode_sug.policy_source == "local"
      and t_mode_sug.reason_codes == ("POLICY_RESTRICTED",))

t_mode_inj = decide(mkdiag(), experience=EXP_LOCAL_INJECT)
check("T14g local mode=inject → INJECT + policy_source=local",
      t_mode_inj.decision == INJECT and t_mode_inj.policy_source == "local"
      and t_mode_inj.ceiling == INJECT and t_mode_inj.repair_policy == {
          "mode": "inject", "required_preconditions": ["环境已激活"]},
      f"{t_mode_inj.decision}/{t_mode_inj.policy_source}")

t_mode_fix = decide(mkdiag(), experience=EXP_LOCAL_AUTOFIX)
check("T14h local auto_fix_candidate + high + low + dependency → AUTO_FIX",
      t_mode_fix.decision == AUTO_FIX and t_mode_fix.ceiling == AUTO_FIX
      and t_mode_fix.policy_source == "local"
      and t_mode_fix.reason_codes == ("POLICY_ALLOWS_AUTOFIX", "EXPERIENCE_BACKED")
      and t_mode_fix.may_enter_repair_plan is True)

check("T14i 八种 policy 情形产生三个等级且分组符合口径",
      {t_no_exp.decision, t_mode_none.decision, t_mode_sug.decision,
       t_local_bad2.decision} == {SUGGEST}
      and {t_builtin.decision, t_local_bare.decision, t_mode_inj.decision} == {INJECT}
      and t_mode_fix.decision == AUTO_FIX,
      f"SUGGEST组={sorted({t_no_exp.decision, t_mode_none.decision, t_mode_sug.decision, t_local_bad2.decision})} "
      f"INJECT组={sorted({t_builtin.decision, t_local_bare.decision, t_mode_inj.decision})}")

t_builtin_perm = decide(mkdiag(category="permission", failure_type="PERMISSION_DENIED"),
                        experience={"id": "builtin-permission", "source": "builtin",
                                    "category": "permission"})
check("T14j 高风险类别（permission）风险只封顶修复轴，不再封顶上下文轴 → INJECT",
      t_builtin_perm.decision == INJECT and t_builtin_perm.repair_verdict == DENY
      and t_builtin_perm.context_verdict == INJECT
      and t_builtin_perm.ceiling == SUGGEST
      and t_builtin_perm.reason_codes == ("EXPERIENCE_BACKED",),
      f"{t_builtin_perm.decision}/{t_builtin_perm.ceiling}/{t_builtin_perm.reason_codes}")

t_local_perm = decide(mkdiag(category="permission", failure_type="PERMISSION_DENIED"),
                      experience={"id": "local-perm-bare", "source": "local",
                                  "category": "permission"})
check("T14j2 local 无 policy 同理（permission → INJECT，修复轴仍 DENY）",
      t_local_perm.decision == INJECT and t_local_perm.repair_verdict == DENY
      and t_local_perm.ceiling == SUGGEST
      and t_local_perm.reason_codes == ("EXPERIENCE_BACKED",),
      f"{t_local_perm.decision}/{t_local_perm.ceiling}/{t_local_perm.reason_codes}")

t_builtin_med = decide(mkdiag(confidence=MEDIUM, history_count=0), experience=EXP_BUILTIN)
check("T14k builtin + 低置信 + 首现 → SUGGEST（规则层仍把关）",
      t_builtin_med.decision == SUGGEST and t_builtin_med.ceiling == INJECT
      and t_builtin_med.reason_codes == ("FIRST_OCCURRENCE_LOW_CONFIDENCE",),
      f"{t_builtin_med.decision}/{t_builtin_med.ceiling}")

check("T14l builtin / local 无 policy / local inject 的 decision_id 互不相同（policy_source 参与 identity）",
      len({t_builtin.decision_id, t_local_bare.decision_id, t_mode_inj.decision_id}) == 3)

check("T14m local 无 policy 亦不得 AUTO_FIX（新口径未削弱安全不变量）",
      all(decide(mkdiag(category=cat, status=st, confidence=cf, history_count=h),
                 experience=EXP_LOCAL_BARE).decision != AUTO_FIX
          for cat in ("dependency", "path_not_found", "permission")
          for st in ("diagnosed", "ambiguous") for cf in (HIGH, MEDIUM, LOW) for h in (0, 1))
      and RANK[decide(mkdiag(), experience=EXP_LOCAL_BARE).decision] <= RANK[INJECT])

# ---------------------------------------------------------------------------
# T15（5D-R3）：reason_code 语义
# ---------------------------------------------------------------------------
r_invalid = decide(mkdiag(), experience=EXP_LOCAL_BAD)
r_invalid_pre = decide(mkdiag(), experience=EXP_LOCAL_BADPRE)
check("T15a 非法 policy → reason_codes 不含 NO_LOCAL_POLICY，且首项为 POLICY_INVALID",
      r_invalid.reason_codes == ("POLICY_INVALID",)
      and r_invalid_pre.reason_codes == ("POLICY_INVALID",)
      and "NO_LOCAL_POLICY" not in r_invalid.reason_codes
      and "NO_LOCAL_POLICY" not in r_invalid_pre.reason_codes,
      f"{r_invalid.reason_codes} / {r_invalid_pre.reason_codes}")

r_no_exp = decide(mkdiag(), experience=None)
check("T15b 无 experience 仍为 NO_EXPERIENCE_TO_INJECT（且不含 POLICY_INVALID）",
      r_no_exp.reason_codes == ("NO_EXPERIENCE_TO_INJECT",)
      and "POLICY_INVALID" not in r_no_exp.reason_codes)

r_bare_ok = decide(mkdiag(), experience=EXP_LOCAL_BARE)
r_bare_risk = decide(mkdiag(category="permission", failure_type="PERMISSION_DENIED"),
                     experience={"id": "local-bare-perm", "source": "local",
                                 "category": "permission"})
check("T15c local 未声明 policy 不产生任何'无策略'类 code（两条路径各自验证）",
      "NO_LOCAL_POLICY" not in r_bare_ok.reason_codes
      and r_bare_ok.reason_codes == ("EXPERIENCE_BACKED",)
      and "NO_LOCAL_POLICY" not in r_bare_risk.reason_codes
      and r_bare_risk.reason_codes == ("EXPERIENCE_BACKED",)
      and r_bare_risk.decision == INJECT and r_bare_risk.ceiling == SUGGEST,
      f"{r_bare_ok.reason_codes} / {r_bare_risk.reason_codes}")

r_invalid_risk = decide(mkdiag(category="permission", failure_type="PERMISSION_DENIED"),
                        experience={"id": "local-bad-perm", "source": "local",
                                    "category": "permission", "repair_policy": {"mode": "yolo"}})
check("T15d 高风险 + 非法 policy → POLICY_INVALID（非法授权不得上调打扰等级，仍为 DISPLAY）",
      r_invalid_risk.reason_codes == ("POLICY_INVALID",)
      and r_invalid_risk.decision == SUGGEST and r_invalid_risk.ceiling == SUGGEST,
      f"{r_invalid_risk.reason_codes}")

check("T15e 全矩阵 reason_codes 无重复（去重保序）",
      all(len(d.reason_codes) == len(set(d.reason_codes)) for d in MATRIX))
check("T15f reason_codes 与 reasons 一一对应（去重未破坏映射）",
      all(len(d.reason_codes) == len(d.reasons)
          and all(r in set(REASON_TEMPLATES.values()) for r in d.reasons) for d in MATRIX))
check("T15g NO_LOCAL_POLICY 已从白名单移除（该语义不再存在）",
      "NO_LOCAL_POLICY" not in REASON_CODES
      and all("NO_LOCAL_POLICY" not in d.reason_codes for d in MATRIX))

r_elig = decide(mkdiag(confidence=LOW), experience=EXP_LOCAL_BARE)
check("T15h 资格不足（低置信首现）→ 只在轴 1 压到 DISPLAY（不再有 ELIGIBILITY_CEILING 码）",
      r_elig.decision == SUGGEST and r_elig.ceiling == SUGGEST
      and r_elig.context_verdict == DISPLAY
      and r_elig.reason_codes == ("FIRST_OCCURRENCE_LOW_CONFIDENCE",),
      f"{r_elig.decision}/{r_elig.reason_codes}")
CODE_PATHS = {
    "NOT_A_FAILURE": decide(DIAG_OK),
    "UNSUPPORTED_TYPE": decide(mkdiag(status="unsupported", failure_type="X", category=None)),
    "NEED_MORE_EVIDENCE": decide(mkdiag(status="insufficient_evidence", confidence=LOW,
                                        candidates=()), experience=EXP_LOCAL_BARE),
    "POLICY_RESTRICTED": decide(mkdiag(), experience=EXP_LOCAL_NONE),
    "POLICY_ALLOWS_AUTOFIX": decide(mkdiag(), experience=EXP_LOCAL_AUTOFIX),
    "EXPERIENCE_BACKED": decide(mkdiag(), experience=EXP_LOCAL_BARE),
    "FIRST_OCCURRENCE_LOW_CONFIDENCE": decide(mkdiag(confidence=MEDIUM, history_count=0),
                                              experience=EXP_LOCAL_INJECT),
    "NO_EXPERIENCE_TO_INJECT": decide(mkdiag(), experience=None),
    "POLICY_INVALID": decide(mkdiag(), experience=EXP_LOCAL_BAD),
    "POLICY_DOWNGRADED_BY_RISK_CAP": decide(mkdiag(category="path_not_found",
                                                   failure_type="PATH_NOT_FOUND"),
                                            experience=EXP_PATH_AUTOFIX),
    "POLICY_IGNORED_BUILTIN": decide(mkdiag(), experience=EXP_BUILTIN_POLICY),
    "EXPERIENCE_CATEGORY_MISMATCH": decide(mkdiag(), experience=EXP_MISMATCH),
    "CEILING_ASSERT": None,      # 构造性守卫，不构造（见 STRUCTURAL_GUARDS）
    "NO_CANDIDATES": None,       # 构造性守卫
    "NO_RULE_MATCHED": None,     # 构造性守卫
}
missing_codes = {code for code, d in CODE_PATHS.items()
                 if d is not None and code not in d.reason_codes}
# 构造性不可达的守卫（保留但按构造不可达）：
#   CEILING_ASSERT —— 轴 2 的 fail-safe：P1 的四项条件必然推出 legacy ceiling == AUTO_FIX
#   NO_CANDIDATES / NO_RULE_MATCHED —— 轴 1 的 C1–C8 已穷尽（失败输入必落 DISPLAY 或 INJECT）
STRUCTURAL_GUARDS = {"CEILING_ASSERT", "NO_CANDIDATES", "NO_RULE_MATCHED"}
unreachable = {code for code, d in CODE_PATHS.items() if d is None}
check("T15i 12 个 code 全部可达；不可达者恰为 3 个构造性守卫（无意外死码）",
      not missing_codes and unreachable == STRUCTURAL_GUARDS
      and set(CODE_PATHS) == set(REASON_CODES) and len(REASON_CODES) == 15,
      f"未产出={sorted(missing_codes)} 不可达={sorted(unreachable)} 白名单={len(REASON_CODES)}")
check("T15j RISK_CAP_HIGH / ELIGIBILITY_CEILING 已随 R4 删除（旧单阶梯封顶语义不再存在）",
      "RISK_CAP_HIGH" not in REASON_CODES and "ELIGIBILITY_CEILING" not in REASON_CODES
      and "NO_LOCAL_POLICY" not in REASON_CODES
      and all("RISK_CAP_HIGH" not in d.reason_codes
              and "ELIGIBILITY_CEILING" not in d.reason_codes for d in MATRIX))

# ---------------------------------------------------------------------------
# T16–T20（5D-R4：两轴正交模型）
# ---------------------------------------------------------------------------

# T16 轴正交性：risk == HIGH 只导致轴 2 DENY，轴 1 仍可达 INJECT
t16_high = [d for d in MATRIX if d.risk == HIGH]
t16_inj = [d for d in t16_high if d.context_verdict == INJECT]
check("T16a risk == HIGH ⇒ 修复轴恒 DENY，且永不 AUTO_FIX",
      t16_high and all(d.repair_verdict == DENY for d in t16_high)
      and all(d.decision != AUTO_FIX for d in t16_high),
      f"共 {len(t16_high)} 条")
check("T16b risk == HIGH 的输入中，上下文轴仍可达 INJECT（旧口径下不可能）",
      t16_inj and all(d.repair_verdict == DENY for d in t16_inj), f"共 {len(t16_inj)} 条")
check("T16c 这些 INJECT 只来自「5C 无候选原因 且 经验可用」（C2 / C6）",
      all(d.status in ("insufficient_evidence", "unsupported") for d in t16_inj)
      and all(d.experience_id is not None for d in t16_inj))

# T17 蕴含方向：ALLOW ⟹ INJECT；反向不成立
check("T17a ALLOW ⟹ INJECT（蕴含方向成立）",
      all(d.context_verdict == INJECT for d in MATRIX if d.repair_verdict == ALLOW))
check("T17b INJECT ⇏ ALLOW（反向不成立：存在 INJECT 且 DENY）",
      any(d.context_verdict == INJECT and d.repair_verdict == DENY for d in MATRIX),
      f"ALLOW={sum(1 for d in MATRIX if d.repair_verdict == ALLOW)} "
      f"INJECT&DENY={sum(1 for d in MATRIX if d.context_verdict == INJECT and d.repair_verdict == DENY)}")
check("T17c decision == AUTO_FIX ⟺ repair_verdict == ALLOW",
      all((d.decision == AUTO_FIX) == (d.repair_verdict == ALLOW) for d in MATRIX))

# T18 互不封顶
t18_base = decide(mkdiag(), experience=EXP_LOCAL_AUTOFIX)                    # ALLOW
t18_risk = decide(mkdiag(category="permission", failure_type="PERMISSION_DENIED"),
                  experience=EXP_PERM_AUTOFIX)                               # 只把 risk 升到 HIGH
t18_hist = decide(mkdiag(confidence=MEDIUM, history_count=10), experience=EXP_LOCAL_BARE)
t18_nohist = decide(mkdiag(confidence=MEDIUM, history_count=0), experience=EXP_LOCAL_BARE)
check("T18a 单独提高 risk：轴 2 由 ALLOW 降为 DENY，轴 1 结论不变（仍 INJECT）",
      t18_base.repair_verdict == ALLOW and t18_risk.repair_verdict == DENY
      and t18_risk.context_verdict == t18_base.context_verdict == INJECT,
      f"{t18_base.context_verdict}/{t18_base.repair_verdict} → "
      f"{t18_risk.context_verdict}/{t18_risk.repair_verdict}")
check("T18b 单独去掉 history：轴 1 由 INJECT 降为 DISPLAY，轴 2 结论不变（仍 DENY）",
      t18_hist.context_verdict == INJECT and t18_nohist.context_verdict == DISPLAY
      and t18_hist.repair_verdict == t18_nohist.repair_verdict == DENY,
      f"{t18_hist.context_verdict}/{t18_hist.repair_verdict} → "
      f"{t18_nohist.context_verdict}/{t18_nohist.repair_verdict}")
check("T18c 两轴取值域封闭且互不越界",
      all(d.context_verdict in CONTEXT_VERDICTS and d.repair_verdict in REPAIR_VERDICTS
          for d in MATRIX)
      and all(CONTEXT_RANK[d.context_verdict] >= 0 and RANK[d.decision] >= 0 for d in MATRIX))

# T19 legacy ceiling 不再封顶上下文轴，但仍约束 AUTO_FIX
t19 = [d for d in MATRIX if RANK[d.decision] > RANK[d.ceiling]]
check("T19a 存在上下文档高于 legacy ceiling 的输入（风险不再封顶上下文轴）",
      len(t19) > 0 and all(d.risk == HIGH for d in t19), f"{len(t19)} 条")
check("T19b AUTO_FIX 档仍满足 decision ≤ ceiling 且 ceiling == AUTO_FIX",
      all(d.ceiling == AUTO_FIX for d in MATRIX if d.decision == AUTO_FIX))
check("T19c legacy ceiling / ceiling_parts 计算未被 R4 改变（5E 直接校验这些字段）",
      R_FIX.ceiling == AUTO_FIX
      and dict(R_FIX.ceiling_parts) == {"eligibility": AUTO_FIX, "risk_cap": AUTO_FIX,
                                        "policy": AUTO_FIX}
      and R_FIX.may_enter_repair_plan is True)


# T20 派生兼容（验收关键）：与旧「单阶梯」口径的差异恰好落在 risk == HIGH 的输入上
def _legacy_decision(diag, exp):
    """旧口径（5D-R1/R2/R3，即 HEAD 版实现）的判定参考：ceiling = min(A,B,C) 后走 R0–R8。

    仅用于本测试守门；语义以 git 历史中的 `core/decision.py` 为准。
    """
    d = diag if isinstance(diag, dict) else None
    if d is None or not d.get("failure_type"):
        return IGNORE
    st, cf, cat = d.get("status"), d.get("confidence"), d.get("category")
    if st == "unsupported":
        return IGNORE                                   # 旧 R0
    if st == "insufficient_evidence":
        return SUGGEST                                  # 旧 R1
    risk = "high" if (not cat or cat in ("version_conflict", "env_config", "permission",
                                         "git_state", "unknown_cat")) else (
        "low" if cat == "dependency" else "medium")
    cap = {"low": AUTO_FIX, "medium": INJECT, "high": SUGGEST}[risk]
    a = (AUTO_FIX if (st == "diagnosed" and cf == HIGH)
         else INJECT if (st == "diagnosed" and cf == MEDIUM) or st == "ambiguous" else SUGGEST)
    e = exp if isinstance(exp, dict) else None
    if e is not None and cat is not None and e.get("category") not in (None, cat):
        e = None                                        # 旧：类别错配视为无经验
    local = e is not None and e.get("source") == "local"
    pol, present = None, False
    if local:
        raw = e.get("repair_policy")
        present = raw is not None
        if isinstance(raw, dict) and raw.get("mode") in POLICY_MODES:
            pol = raw["mode"]
    if e is None:
        c = SUGGEST
    elif local:
        c = {"none": SUGGEST, "suggest": SUGGEST, "inject": INJECT,
             "auto_fix_candidate": AUTO_FIX}[pol] if pol else (SUGGEST if present else INJECT)
    else:
        c = INJECT
    ceil = min((a, cap, c), key=lambda x: RANK[x])
    if ceil == SUGGEST:                                 # 旧 R2
        return SUGGEST
    if (ceil == AUTO_FIX and cf == HIGH and risk == "low" and local
            and pol == "auto_fix_candidate"):           # 旧 R3
        return AUTO_FIX
    if e is not None and (cf == HIGH or int(d.get("history_count") or 0) >= 1):
        return INJECT                                   # 旧 R4
    return SUGGEST                                       # 旧 R5 / R6


def _matrix_exp(d):
    """从结果回推 MATRIX 该格使用的 experience（矩阵只用了这 4 种）。"""
    for e in (None, EXP_BUILTIN, EXP_LOCAL_BARE, EXP_LOCAL_AUTOFIX):
        if (e or {}).get("id") == d.experience_id:
            return e
    return None


_t20_diff = []
for _d in MATRIX:
    _leg = _legacy_decision({"failure_type": _d.failure_type, "status": _d.status,
                             "confidence": _d.confidence, "category": _d.category,
                             "history_count": _d.history_count}, _matrix_exp(_d))
    if _leg != _d.decision:
        _t20_diff.append((_d, _leg))

check("T20a 与旧口径的差异**全部**落在 risk == HIGH 的输入上（无一例外）",
      _t20_diff and all(d.risk == HIGH for d, _ in _t20_diff),
      f"差异 {len(_t20_diff)} 条，风险分布={sorted({d.risk for d, _ in _t20_diff})}")
check("T20b 差异方向恒为「收敛到 INJECT」，且只含 IGNORE→INJECT 与 SUGGEST→INJECT 两类",
      {(leg, d.decision) for d, leg in _t20_diff} <= {(IGNORE, INJECT), (SUGGEST, INJECT)}
      and all(d.decision == INJECT for d, _ in _t20_diff),
      f"迁移组合={sorted({(leg, d.decision) for d, leg in _t20_diff})}")
check("T20c 每个差异输入都满足「5C 无候选原因 + 经验可用」（变化来源唯一）",
      all(d.status in ("insufficient_evidence", "unsupported") and d.experience_id is not None
          for d, _ in _t20_diff))
check("T20d diagnosed / ambiguous 输入（即生产可达的两类）逐条与旧口径完全一致",
      all(_legacy_decision({"failure_type": d.failure_type, "status": d.status,
                            "confidence": d.confidence, "category": d.category,
                            "history_count": d.history_count}, _matrix_exp(d)) == d.decision
          for d in MATRIX if d.status in ("diagnosed", "ambiguous")),
      f"覆盖 {sum(1 for d in MATRIX if d.status in ('diagnosed', 'ambiguous'))} 条")

# ---------------------------------------------------------------------------
n_pass = sum(1 for _, c, _ in results if c)
print(f"\n===== {n_pass}/{len(results)} PASS =====")
sys.exit(0 if n_pass == len(results) else 1)
