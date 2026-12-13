"""Verifier 层（V0.1 Step 5G）——只读判定"修复是否真的成立"。

严格实现 `docs/V0.1-Step5G-Verifier设计.md`（设计已冻结）。

一句话定位：5G 把"5F 说执行完了"翻译成"这个修复**是否真的成立**"的只读判定。

最关键的不变量：**`executed ≠ VERIFIED`**。
`5F.status == "executed"` 只表示"进程起来了、退出码 0"；5G 必须**独立地**用一次只读检查
重新确认目标确实可被使用，绝不把 5F 的 `executed` 当作验证结果。

三态（设计 §4），判定边界是**验证调用次数**：

  VERIFIED  准入全过 + 只读检查实测通过（退出码 0）  → result 非空，调用次数恰 1
  FAILED    准入全过 + 检查真的执行了但未通过        → result 非空，调用次数恰 1
  REFUSED   准入失败（含 5F 未成功执行），从未发起检查 → result 为 None，调用次数 0

安全闸 V-G1 … V-G14b（设计 §3），全部 fail-closed，顺序即优先级：

  V-G1  plan 可读 + 字段集合与 5E 一致（含嵌套结构未知键）→ PLAN_NOT_READY/MALFORMED/TAMPERED
  V-G2  plan 必须 READY                                  → PLAN_NOT_READY
  V-G3  plan_version == "5E-v1"                          → PLAN_VERSION_MISMATCH
  V-G4  plan_id 独立复算一致 + safety 身份交叉自洽         → PLAN_TAMPERED
  V-G5  safety 上限 / 风险 / 策略来源 / 5 个安全布尔       → PLAN_TAMPERED
  V-G6  category == "dependency"                         → CATEGORY_NOT_SUPPORTED
  V-G7  execution_result 可读 + 字段集合与 5F 一致         → EXECUTION_UNREADABLE/MALFORMED/TAMPERED
  V-G8  execution 身份与 plan 五项逐字一致                → EXECUTION_TAMPERED
  V-G9  execution executed ∧ success ∧ handoff.required   → EXECUTION_NOT_SUCCESSFUL / HANDOFF_NOT_REQUIRED
  V-G10 verification 结构合法（含禁止模糊判据）            → PLAN_TAMPERED
  V-G11 验证类型受支持且与生态匹配                        → VERIFICATION_KIND_UNSUPPORTED / _MISMATCH
  V-G12 verification.target == plan.target.name（逐字）   → VERIFICATION_TARGET_MISMATCH
  V-G13 target.from_declaration 且目标名重过白名单          → TARGET_INVALID
  V-G14 project_root 绝对/存在/是目录 + timeout 区间       → PROJECT_ROOT_INVALID
  V-G14b Python 必须提供已激活解释器（绝不回退 PATH）       → NO_ACTIVATED_INTERPRETER

边界（设计 §0 / §8）：
  - **不 import 上游实现**（5E / 5F / Store 一律不 import），用 duck-typing 读取字段；
  - **不调用 Executor**、不执行修复、不重试、不改依赖声明、不执行 git、不提权、不联网、无 LLM；
  - **不 import `core.store`**、不写任何表（`repair_results` 落库归**接线层**，与 5F §10.3 同款精化）；
  - 验证目标**只能来自 5E 计划**，严禁从 stdout / stderr / argv / Agent / GitHub 推导；
  - 复用 Step 5B `core.redaction` 做输出脱敏，**不新增**脱敏实现、不引入第三方依赖。

设计文档内部表述的统一（本实现采用的裁决，未修改上游冻结文档）：
  a) "REFUSED ⟺ 验证调用次数 0 / FAILED ⟺ 调用次数恰 1" 是本层唯一的状态判定边界；
     因此"验证内部异常"若发生在发起检查之前，归 `REFUSED`（否则破坏该不变量）。
  b) `timeout_s` 越界沿用 V-G14 的 `PROJECT_ROOT_INVALID`（照 5F 对同类情形的处理方式）。
"""

import hashlib
import json
import os
import re
import subprocess
import time
from dataclasses import dataclass

from core.redaction import redact_value  # Step 5B：输出脱敏（复用，不新增实现）

# ---------------------------------------------------------------------------
# 常量（与 5E / 5F 的冻结值逐一对应）
# ---------------------------------------------------------------------------

PLAN_VERSION = "5E-v1"
ACCEPTED_PLAN_VERSION = "5E-v1"

SUPPORTED_CATEGORY = "dependency"
AUTO_FIX = "AUTO_FIX"
REQUIRED_RISK = "low"
REQUIRED_POLICY_SOURCE = "local"

PYTHON, NODE = "python", "node"
ECOSYSTEMS = (PYTHON, NODE)

PY_IMPORT_CHECK = "PY_IMPORT_CHECK"
NODE_RESOLVE_CHECK = "NODE_RESOLVE_CHECK"
ALLOWED_CHECK_KINDS = (PY_IMPORT_CHECK, NODE_RESOLVE_CHECK)
CHECK_KIND_BY_ECOSYSTEM = {PYTHON: PY_IMPORT_CHECK, NODE: NODE_RESOLVE_CHECK}

# 计划字段白名单（= 5E RepairPlan 的 14 个字段；未知字段视为篡改）
PLAN_FIELDS = ("plan_id", "plan_version", "diagnosis_id", "decision_id", "category",
               "repair_policy", "target", "preconditions", "actions", "verification",
               "rollback", "failure_behavior", "safety", "evidence_refs")

# 嵌套结构的允许键集合（5E 的字段集合是固定的，任何额外字段都不允许）
PLAN_SUBDICT_KEYS = {
    "target": {"ecosystem", "name", "from_declaration"},
    "repair_policy": {"mode", "required_preconditions"},
    "verification": {"kind", "target", "success_criteria", "failure_criteria",
                     "failure_path"},
    "rollback": {"mode", "automatic", "requires_human", "notes"},
    "failure_behavior": {"on_precondition_failure", "on_execution_failure",
                         "on_verification_failure", "partial_success",
                         "escalate_privilege"},
    "safety": {"decision_id", "diagnosis_id", "ceiling", "risk", "policy_source",
               "no_command_strings", "single_change_action", "declarations_read_only",
               "privilege_escalation", "git_operations"},
}
PLAN_ITEM_KEYS = {
    "preconditions": {"id", "check_kind", "required", "origin", "statement", "target"},
    "actions": {"kind", "target", "intent", "changes_state", "touches_declarations",
                "requires_confirmation", "argv_hint"},
}

# 执行结果字段白名单（= 5F ExecutionResult 的 32 个字段）。
# 刻意在本层**复制**而非 import 5F：上游一旦漂移，这里会 fail-closed 报错，而不是静默放行。
EXECUTION_FIELDS = (
    "execution_id", "plan_id", "decision_id", "plan_version", "status", "success",
    "action_kind", "target", "ecosystem", "exit_code", "failure_reason", "duration_ms",
    "side_effects_possible", "stdout_digest", "stderr_digest", "stdout_bytes",
    "stderr_bytes", "stdout_tail", "stderr_tail", "output_truncated", "secret_redacted",
    "argv_shape", "argv_digest", "cwd_digest", "timeout_s", "preconditions_checked",
    "retried", "privilege_escalated", "declarations_touched",
    "network_used_by_package_manager", "verifier_handoff", "recorded_at",
)

# 执行结果中必须与计划逐字一致的身份五项
EXECUTION_IDENTITY_FIELDS = ("plan_id", "decision_id", "plan_version", "target", "ecosystem")

HANDOFF_KEYS = {"kind", "target", "required"}
VERIFICATION_KEYS = {"kind", "target", "success_criteria", "failure_criteria",
                     "failure_path"}
# 5E 冻结的 failure_path 封闭枚举（禁止模糊判据）
ALLOWED_FAILURE_PATHS = ("report_failure_no_retry",)
VAGUE_MARKERS = ("视为成功", "忽略", "部分成功", "忽略警告")

# safety 的 5 个安全布尔（承诺值；任一偏离即视为篡改）
SAFETY_BOOLS = {
    "no_command_strings": True,
    "single_change_action": True,
    "declarations_read_only": True,
    "privilege_escalation": False,
    "git_operations": False,
}

DEFAULT_TIMEOUT_S = 60
TIMEOUT_MIN_S, TIMEOUT_MAX_S = 10, 900

MAX_TAIL_LINES = 40
MAX_TAIL_BYTES = 2048

STATUS_VERIFIED = "VERIFIED"
STATUS_FAILED = "FAILED"
STATUS_REFUSED = "REFUSED"
STATUSES = (STATUS_VERIFIED, STATUS_FAILED, STATUS_REFUSED)

# 验证脚本：模块级常量，**无任何插值** —— 目标名只作独立 argv 元素传入
PY_IMPORT_SNIPPET = "import importlib, sys; importlib.import_module(sys.argv[1])"
NODE_RESOLVE_SNIPPET = "require.resolve(process.argv[1])"

# 固定 argv 模板名（审计用；只落模板名 + digest，不落 argv 明文）
ARGV_TEMPLATE_NAME = {PYTHON: "py_import_check", NODE: "node_resolve_check"}

# failure_reason / reason_code 白名单（固定模板；设计 §7）
REASON_TEMPLATES = {
    # REFUSED —— 准入失败（零调用）
    "PLAN_NOT_READY": "计划不是 READY 产物（或不可读），拒绝验证。",
    "PLAN_MALFORMED": "计划字段缺失或结构不合法，拒绝验证。",
    "PLAN_TAMPERED": "计划被篡改（未知字段 / 身份或安全快照不一致），拒绝验证。",
    "PLAN_VERSION_MISMATCH": "计划版本与 5G 期望不一致，拒绝验证。",
    "CATEGORY_NOT_SUPPORTED": "该类别不在 V0.1 验证范围内（仅 dependency）。",
    "EXECUTION_UNREADABLE": "执行结果不可读，拒绝验证。",
    "EXECUTION_MALFORMED": "执行结果字段缺失或结构不合法，拒绝验证。",
    "EXECUTION_TAMPERED": "执行结果被篡改或与计划身份不一致，拒绝验证。",
    "EXECUTION_NOT_SUCCESSFUL": "5F 未成功执行（非 executed），无可验证内容。",
    "HANDOFF_NOT_REQUIRED": "5F 未要求验证（handoff.required 非 True），拒绝验证。",
    "VERIFICATION_KIND_UNSUPPORTED": "验证类型不在 V0.1 支持范围（仅导入 / 解析检查）。",
    "VERIFICATION_KIND_MISMATCH": "验证类型与依赖生态不匹配。",
    "VERIFICATION_TARGET_MISMATCH": "验证目标与计划目标不一致（防止装了别的包也算成功）。",
    "TARGET_INVALID": "目标名不合规或非声明来源。",
    "PROJECT_ROOT_INVALID": "执行环境非法（项目根目录或超时值不合法）。",
    "NO_ACTIVATED_INTERPRETER": "未提供已激活的 Python 解释器（绝不回退系统解释器）。",
    # FAILED —— 已发起检查但未通过
    "IMPORT_CHECK_FAILED": "目标模块仍无法 import，判定为验证失败。",
    "RESOLVE_CHECK_FAILED": "目标模块仍无法 resolve，判定为验证失败。",
    "CHECK_TIMEOUT": "验证检查超时（已发起，未通过），判定为验证失败。",
    "CHECK_SPAWN_FAILED": "验证检查进程启动失败，判定为验证失败。",
    "VERIFIER_INTERNAL_ERROR": "验证内部异常（状态由是否已发起检查决定），如实判定。",
}
REASON_CODES = tuple(REASON_TEMPLATES)
REFUSED_CODES = tuple(c for c in REASON_CODES
                      if c not in ("IMPORT_CHECK_FAILED", "RESOLVE_CHECK_FAILED",
                                   "CHECK_TIMEOUT", "CHECK_SPAWN_FAILED"))
FAILED_CODES = ("IMPORT_CHECK_FAILED", "RESOLVE_CHECK_FAILED", "CHECK_TIMEOUT",
                "CHECK_SPAWN_FAILED", "VERIFIER_INTERNAL_ERROR")

# ---------------------------------------------------------------------------
# 目标名白名单（重新校验，不因 5F 已校验过而跳过）
# ---------------------------------------------------------------------------

_PY_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_NODE_NAME_RE = re.compile(r"^(?:@[A-Za-z0-9._-]+/)?[A-Za-z0-9._-]{1,128}$")
_INVALID_NAME_CHARS = set(" \t\r\n\\:;&|$`()<>*?~#%!\"'")

_DROP_ENV_PREFIXES = ("PYTHONPATH", "PYTHONHOME", "PIP_", "NPM_CONFIG_")


def _valid_target_name(eco, name):
    """目标名必须在生态白名单内，且不含 shell 元字符 / 路径穿透成分。"""
    if not isinstance(name, str) or not name or len(name) > 128:
        return False
    if any(ch in _INVALID_NAME_CHARS for ch in name):
        return False
    if ".." in name:
        return False
    if eco == PYTHON:
        if not _PY_NAME_RE.match(name):
            return False
        return name[0] not in ".-"
    if eco == NODE:
        return bool(_NODE_NAME_RE.match(name))
    return False


# ---------------------------------------------------------------------------
# 结果结构
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class VerificationResult:
    verification_id: str
    plan_id: object
    decision_id: object
    execution_id: object
    plan_version: object
    status: str
    kind: str
    target: object
    ecosystem: object
    exit_code: object
    failure_reason: object
    duration_ms: int
    stdout_digest: object
    stderr_digest: object
    stdout_bytes: int
    stderr_bytes: int
    stdout_tail: object
    stderr_tail: object
    output_truncated: bool
    secret_redacted: bool
    argv_shape: object
    argv_digest: object
    cwd_digest: str
    timeout_s: int
    retried: bool = False
    privilege_escalated: bool = False
    declarations_touched: bool = False
    repair_executed: bool = False
    store_written: bool = False
    recorded_at: object = None

    def to_dict(self):
        return {
            "verification_id": self.verification_id,
            "plan_id": self.plan_id,
            "decision_id": self.decision_id,
            "execution_id": self.execution_id,
            "plan_version": self.plan_version,
            "status": self.status,
            "kind": self.kind,
            "target": self.target,
            "ecosystem": self.ecosystem,
            "exit_code": self.exit_code,
            "failure_reason": self.failure_reason,
            "duration_ms": self.duration_ms,
            "stdout_digest": self.stdout_digest,
            "stderr_digest": self.stderr_digest,
            "stdout_bytes": self.stdout_bytes,
            "stderr_bytes": self.stderr_bytes,
            "stdout_tail": self.stdout_tail,
            "stderr_tail": self.stderr_tail,
            "output_truncated": self.output_truncated,
            "secret_redacted": self.secret_redacted,
            "argv_shape": self.argv_shape,
            "argv_digest": self.argv_digest,
            "cwd_digest": self.cwd_digest,
            "timeout_s": self.timeout_s,
            "retried": self.retried,
            "privilege_escalated": self.privilege_escalated,
            "declarations_touched": self.declarations_touched,
            "repair_executed": self.repair_executed,
            "store_written": self.store_written,
            "recorded_at": self.recorded_at,
        }


@dataclass(frozen=True)
class VerificationOutcome:
    status: str
    result: object = None                  # VerificationResult | None
    reason_codes: tuple = ()
    reasons: tuple = ()

    @property
    def is_verified(self):
        return self.status == STATUS_VERIFIED and self.result is not None

    def to_dict(self):
        return {
            "status": self.status,
            "result": self.result.to_dict() if self.result is not None else None,
            "reason_codes": list(self.reason_codes),
            "reasons": list(self.reasons),
        }


def _outcome(status, codes, result=None):
    codes = tuple(codes)
    return VerificationOutcome(status=status, result=result, reason_codes=codes,
                               reasons=tuple(REASON_TEMPLATES[c] for c in codes))


# ---------------------------------------------------------------------------
# 只读取值（兼容 dataclass 与 mapping；与 5E/5F 同款 duck-typing）
# ---------------------------------------------------------------------------

def _get(node, name, default=None):
    if node is None:
        return default
    if isinstance(node, dict):
        return node.get(name, default)
    return getattr(node, name, default)


def _str_or_none(v):
    return v if isinstance(v, str) and v else None


def _sha1(text):
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


def _canonical(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _as_mapping(node):
    """把 dataclass / dict 统一成 dict（返回**新**字典，绝不改动输入）。"""
    if isinstance(node, dict):
        return node
    if node is None:
        return None
    to_dict = getattr(node, "to_dict", None)
    if callable(to_dict):
        try:
            out = to_dict()
        except Exception:
            return None
        return out if isinstance(out, dict) else None
    return None


def _json_clone(view):
    """结构归一化（同时得到一份深拷贝，绝不改动输入）。失败返回 None。"""
    try:
        return json.loads(json.dumps(view, ensure_ascii=False))
    except (TypeError, ValueError):
        return None


def _is_outcome(node):
    if isinstance(node, dict):
        return "plan" in node and "status" in node
    return hasattr(node, "plan") and hasattr(node, "status")


# ---------------------------------------------------------------------------
# 计划身份（V-G4）：独立复算，与 5E §2.3 的 canonical payload 逐字一致
# ---------------------------------------------------------------------------

def _plan_identity_payload(view):
    return {
        "plan_version": view.get("plan_version"),
        "diagnosis_id": view.get("diagnosis_id"),
        "decision_id": view.get("decision_id"),
        "category": view.get("category"),
        "target": view.get("target"),
        "preconditions": list(view.get("preconditions") or ()),
        "actions": list(view.get("actions") or ()),
        "verification": view.get("verification"),
    }


def compute_plan_id(plan):
    """按 5E §2.3 **独立**复算 plan_id（不 import 5F；纯函数，供审计与测试使用）。"""
    view = _as_mapping(plan)
    if not isinstance(view, dict) or not view:
        return None
    try:
        return "rp-" + _sha1(_canonical(_plan_identity_payload(view)))[:12]
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# V-G1 / V-G2：计划可读性与 READY
# ---------------------------------------------------------------------------

def _extract_plan(plan):
    """返回 (deepcopy 后的 plan_view, reason_code|None)。"""
    if plan is None:
        return None, "PLAN_NOT_READY"

    raw = plan
    if _is_outcome(raw):
        if _str_or_none(_get(raw, "status")) != "READY" or _get(raw, "plan") is None:
            return None, "PLAN_NOT_READY"
        raw = _get(raw, "plan")

    view = _as_mapping(raw)
    if not isinstance(view, dict) or not view:
        return None, "PLAN_NOT_READY"

    if set(view) - set(PLAN_FIELDS):        # 未知字段 → 篡改
        return None, "PLAN_TAMPERED"
    if set(PLAN_FIELDS) - set(view):        # 字段缺失 → 结构非法
        return None, "PLAN_MALFORMED"

    for key in ("target", "repair_policy", "verification", "rollback",
                "failure_behavior", "safety"):
        if not isinstance(view.get(key), dict):
            return None, "PLAN_MALFORMED"
    for key in ("preconditions", "actions", "evidence_refs"):
        if not isinstance(view.get(key), (list, tuple)):
            return None, "PLAN_MALFORMED"

    for key, allowed in PLAN_SUBDICT_KEYS.items():
        if set(view[key]) - allowed:
            return None, "PLAN_TAMPERED"
    for key, allowed in PLAN_ITEM_KEYS.items():
        for item in view[key]:
            if not isinstance(item, dict):
                return None, "PLAN_MALFORMED"
            if set(item) - allowed:
                return None, "PLAN_TAMPERED"

    for p in view["preconditions"]:
        if not {"id", "check_kind", "required", "origin"} <= set(p):
            return None, "PLAN_MALFORMED"
        if p.get("required") is not True:
            return None, "PLAN_MALFORMED"
    for a in view["actions"]:
        if not {"kind", "target", "intent", "changes_state", "touches_declarations",
                "requires_confirmation", "argv_hint"} <= set(a):
            return None, "PLAN_MALFORMED"

    cloned = _json_clone(view)
    if cloned is None:
        return None, "PLAN_MALFORMED"
    return cloned, None


# ---------------------------------------------------------------------------
# V-G7：执行结果可读性 + 字段集合与 5F 一致
# ---------------------------------------------------------------------------

def _extract_execution(execution_result):
    """返回 (深拷贝后的 execution_view, reason_code|None)。"""
    view = _as_mapping(execution_result)
    if not isinstance(view, dict) or not view:
        return None, "EXECUTION_UNREADABLE"

    if set(view) - set(EXECUTION_FIELDS):   # 未知字段 → 篡改
        return None, "EXECUTION_TAMPERED"
    if set(EXECUTION_FIELDS) - set(view):   # 字段缺失 → 结构非法
        return None, "EXECUTION_MALFORMED"

    handoff = view.get("verifier_handoff")
    if handoff is not None and not isinstance(handoff, dict):
        return None, "EXECUTION_MALFORMED"
    if isinstance(handoff, dict) and (set(handoff) - HANDOFF_KEYS):
        return None, "EXECUTION_TAMPERED"

    cloned = _json_clone(view)
    if cloned is None:
        return None, "EXECUTION_MALFORMED"
    return cloned, None


def _handoff_ok(handoff, verification):
    """V-G9b：handoff 必须是 mapping、required is True、kind / target 与计划一致。"""
    if not isinstance(handoff, dict):
        return False
    if handoff.get("required") is not True:
        return False
    if handoff.get("kind") != verification.get("kind"):
        return False
    if handoff.get("target") != verification.get("target"):
        return False
    return True


# ---------------------------------------------------------------------------
# V-G10：verification 结构合法性（含禁止模糊判据）
# ---------------------------------------------------------------------------

def _verification_ok(verification):
    if not isinstance(verification, dict) or set(verification) != VERIFICATION_KEYS:
        return False
    if not _str_or_none(verification.get("kind")):
        return False
    if not _str_or_none(verification.get("target")):
        return False
    for key in ("success_criteria", "failure_criteria"):
        text = verification.get(key)
        if not isinstance(text, str) or not text.strip():
            return False
        if any(m in text for m in VAGUE_MARKERS):
            return False
    if verification.get("failure_path") not in ALLOWED_FAILURE_PATHS:
        return False
    return True


# ---------------------------------------------------------------------------
# 固定 argv 与执行（唯一允许 I/O 的一步）
# ---------------------------------------------------------------------------

def _build_argv(eco, env, target):
    """kind → argv 的固定模板；目标名只作**独立 argv 元素**，绝不拼进脚本。"""
    if eco == PYTHON:
        return [_get(env, "python_path"), "-I", "-c", PY_IMPORT_SNIPPET, target]
    node = _str_or_none(_get(env, "node_path")) or "node"   # 唯一允许走 PATH 的入口
    return [node, "-e", NODE_RESOLVE_SNIPPET, target]


def _argv_digest(argv):
    return _sha1(_canonical([str(x) for x in argv]))


def _child_env():
    """继承调用方环境但剔除解释器 / 安装类注入变量。"""
    out = {}
    for k, v in os.environ.items():
        ku = k.upper()
        if any(ku.startswith(p) for p in _DROP_ENV_PREFIXES):
            continue
        out[k] = v
    return out


def _run_check(argv, cwd, timeout_s):
    """参数数组 + shell=False；子进程脱离当前会话（同 5F 的处理）。"""
    kwargs = {
        "cwd": cwd,
        "shell": False,
        "capture_output": True,
        "timeout": timeout_s,
        "env": _child_env(),
        "text": False,
    }
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    return subprocess.run(argv, **kwargs)


# ---------------------------------------------------------------------------
# 输出卫生（复用 5B 脱敏 + 尾部截断）
# ---------------------------------------------------------------------------

def _decode(raw):
    if raw is None:
        return None
    if isinstance(raw, str):
        return raw
    if isinstance(raw, (bytes, bytearray)):
        return bytes(raw).decode("utf-8", errors="replace")
    return str(raw)


def _tail(text, max_lines=MAX_TAIL_LINES, max_bytes=MAX_TAIL_BYTES):
    if text is None:
        return None, False
    truncated = False
    lines = text.splitlines()
    if len(lines) > max_lines:
        lines = lines[-max_lines:]
        truncated = True
    out = "\n".join(lines)
    raw = out.encode("utf-8")
    if len(raw) > max_bytes:
        out = raw[-max_bytes:].decode("utf-8", errors="ignore")
        truncated = True
    return out, truncated


def _sanitize_output(raw):
    """返回 (digest, bytes_len, tail, truncated, redacted_flag)。"""
    if raw is None:
        return None, 0, None, False, False
    raw_bytes = raw if isinstance(raw, (bytes, bytearray)) else str(raw).encode("utf-8")
    decoded = _decode(raw)
    safe = redact_value(decoded)          # Step 5B：复用，不新增脱敏实现
    if not isinstance(safe, str):
        safe = str(safe)
    tail, truncated = _tail(safe)
    return _sha1(safe), len(raw_bytes), tail, truncated, (safe != decoded)


# ---------------------------------------------------------------------------
# 结果构造
# ---------------------------------------------------------------------------

def _verification_id(payload):
    return "vf-" + _sha1(_canonical(payload))[:12]


def _cwd_digest(path):
    return _sha1(path) if isinstance(path, str) and path else ""


def _result(**kw):
    base = {
        "verification_id": "",
        "plan_id": None,
        "decision_id": None,
        "execution_id": None,
        "plan_version": None,
        "status": STATUS_FAILED,
        "kind": None,
        "target": None,
        "ecosystem": None,
        "exit_code": None,
        "failure_reason": None,
        "duration_ms": 0,
        "stdout_digest": None,
        "stderr_digest": None,
        "stdout_bytes": 0,
        "stderr_bytes": 0,
        "stdout_tail": None,
        "stderr_tail": None,
        "output_truncated": False,
        "secret_redacted": False,
        "argv_shape": None,
        "argv_digest": None,
        "cwd_digest": "",
        "timeout_s": DEFAULT_TIMEOUT_S,
        "retried": False,
        "privilege_escalated": False,
        "declarations_touched": False,
        "repair_executed": False,
        "store_written": False,
        "recorded_at": None,
    }
    base.update(kw)
    base["verification_id"] = _verification_id([
        base["plan_version"], base["plan_id"], base["decision_id"],
        base["execution_id"], base["kind"], base["target"], base["ecosystem"],
        base["status"], base["failure_reason"], base["exit_code"],
    ])
    return VerificationResult(**base)


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------

def verify(plan, execution_result, env):
    """判定 5F 的修复执行是否真的成立（只读；唯一允许 I/O 的一步是一次只读检查）。

    - `REFUSED` 一律在**发起任何验证调用之前**返回（调用次数 0）。
    - `VERIFIED` 只能由"检查进程退出码为 0"产生，绝不来自 `5F executed`。
    - 不执行修复、不重试、不改声明、不提权、不联网、不写 Store、不调用 Executor。
    - 内部异常被捕获，不向外抛出（状态由"是否已发起检查"决定）。
    """
    started = time.monotonic()
    state = {"called": False}
    try:
        return _verify(plan, execution_result, env, started, state)
    except Exception:
        if state["called"]:
            return _outcome(STATUS_FAILED, ["VERIFIER_INTERNAL_ERROR"])
        return _outcome(STATUS_REFUSED, ["VERIFIER_INTERNAL_ERROR"])


def _verify(plan, execution_result, env, started, state):
    def elapsed_ms():
        return int((time.monotonic() - started) * 1000)

    def refuse(code):
        return _outcome(STATUS_REFUSED, [code])

    # ---- V-G1 / V-G2：计划可读 + READY -------------------------------------
    pv, err = _extract_plan(plan)
    if err:
        return refuse(err)

    # ---- V-G3：版本 --------------------------------------------------------
    if _str_or_none(pv.get("plan_version")) != ACCEPTED_PLAN_VERSION:
        return refuse("PLAN_VERSION_MISMATCH")

    # ---- V-G4：计划身份（独立复算 + safety 交叉自洽） ----------------------
    if compute_plan_id(pv) != _str_or_none(pv.get("plan_id")):
        return refuse("PLAN_TAMPERED")
    safety = pv.get("safety") or {}
    if (safety.get("decision_id") != pv.get("decision_id")
            or safety.get("diagnosis_id") != pv.get("diagnosis_id")):
        return refuse("PLAN_TAMPERED")

    # ---- V-G5：safety 上限快照 + 5 个安全布尔 ------------------------------
    if (safety.get("ceiling") != AUTO_FIX
            or safety.get("risk") != REQUIRED_RISK
            or safety.get("policy_source") != REQUIRED_POLICY_SOURCE):
        return refuse("PLAN_TAMPERED")
    for key, expected in SAFETY_BOOLS.items():
        if safety.get(key) is not expected:
            return refuse("PLAN_TAMPERED")

    # ---- V-G6：类别 --------------------------------------------------------
    if _str_or_none(pv.get("category")) != SUPPORTED_CATEGORY:
        return refuse("CATEGORY_NOT_SUPPORTED")

    # ---- V-G7：执行结果可读 + 字段集合与 5F 一致 ---------------------------
    ev, err = _extract_execution(execution_result)
    if err:
        return refuse(err)

    # ---- V-G8：执行结果身份与计划五项逐字一致 ------------------------------
    target_view = pv.get("target") or {}
    name = _str_or_none(_get(target_view, "name"))
    eco = _str_or_none(_get(target_view, "ecosystem"))
    if (ev.get("plan_id") != pv.get("plan_id")
            or ev.get("decision_id") != pv.get("decision_id")
            or ev.get("plan_version") != pv.get("plan_version")
            or ev.get("target") != name or ev.get("ecosystem") != eco):
        return refuse("EXECUTION_TAMPERED")

    # ---- V-G9a：5F 必须声称执行成功 ----------------------------------------
    if ev.get("status") != "executed" or ev.get("success") is not True:
        return refuse("EXECUTION_NOT_SUCCESSFUL")

    # ---- V-G10：verification 结构合法（含禁止模糊判据） --------------------
    verification = pv.get("verification") or {}
    if not _verification_ok(verification):
        return refuse("PLAN_TAMPERED")

    # ---- V-G10b：5F 必须要求验证，且交接信息与计划一致 ----------------------
    if not _handoff_ok(ev.get("verifier_handoff"), verification):
        return refuse("HANDOFF_NOT_REQUIRED")

    # ---- V-G11：验证类型受支持且与生态匹配 --------------------------------
    kind = verification.get("kind")
    if kind not in ALLOWED_CHECK_KINDS:
        return refuse("VERIFICATION_KIND_UNSUPPORTED")
    if eco not in ECOSYSTEMS or kind != CHECK_KIND_BY_ECOSYSTEM[eco]:
        return refuse("VERIFICATION_KIND_MISMATCH")

    # ---- V-G12：验证目标必须与计划目标逐字一致 ----------------------------
    if verification.get("target") != name:
        return refuse("VERIFICATION_TARGET_MISMATCH")

    # ---- V-G13：目标合法（重新过白名单） ----------------------------------
    if _get(target_view, "from_declaration") is not True or not _valid_target_name(eco, name or ""):
        return refuse("TARGET_INVALID")

    # ---- V-G14：执行环境合法 ----------------------------------------------
    root = _get(env, "project_root")
    if not (isinstance(root, str) and root and os.path.isabs(root) and os.path.isdir(root)):
        return refuse("PROJECT_ROOT_INVALID")
    timeout_s = _get(env, "timeout_s")
    if timeout_s is None:
        timeout_s = DEFAULT_TIMEOUT_S
    if (isinstance(timeout_s, bool) or not isinstance(timeout_s, int)
            or not (TIMEOUT_MIN_S <= timeout_s <= TIMEOUT_MAX_S)):
        return refuse("PROJECT_ROOT_INVALID")

    # ---- V-G14b：Python 绝不回退系统解释器 --------------------------------
    if eco == PYTHON:
        py = _get(env, "python_path")
        if not (isinstance(py, str) and os.path.isabs(py) and os.path.isfile(py)):
            return refuse("NO_ACTIVATED_INTERPRETER")

    # ---- 唯一的只读检查（一次调用，不重试） --------------------------------
    argv = _build_argv(eco, env, name)
    cwd = os.path.realpath(root)
    common = {
        "plan_id": _str_or_none(pv.get("plan_id")),
        "decision_id": _str_or_none(pv.get("decision_id")),
        "execution_id": _str_or_none(ev.get("execution_id")),
        "plan_version": _str_or_none(pv.get("plan_version")),
        "kind": kind,
        "target": name,
        "ecosystem": eco,
        "timeout_s": timeout_s,
        "cwd_digest": _cwd_digest(cwd),
        "argv_shape": ARGV_TEMPLATE_NAME[eco],
        "argv_digest": _argv_digest(argv),
        "recorded_at": _get(env, "now"),
    }
    state["called"] = True
    try:
        proc = _run_check(argv, cwd, timeout_s)
    except subprocess.TimeoutExpired as exc:
        return _finish(exc.stdout, exc.stderr, None, STATUS_FAILED, "CHECK_TIMEOUT",
                       elapsed_ms, common)
    except OSError:
        return _finish(None, None, None, STATUS_FAILED, "CHECK_SPAWN_FAILED",
                       elapsed_ms, common)
    except Exception:
        return _finish(None, None, None, STATUS_FAILED, "VERIFIER_INTERNAL_ERROR",
                       elapsed_ms, common)

    code = getattr(proc, "returncode", None)
    try:
        if code == 0:
            # VERIFIED 只能由"检查进程退出码为 0"产生
            return _finish(getattr(proc, "stdout", None), getattr(proc, "stderr", None),
                           code, STATUS_VERIFIED, None, elapsed_ms, common)
        failure = "IMPORT_CHECK_FAILED" if eco == PYTHON else "RESOLVE_CHECK_FAILED"
        return _finish(getattr(proc, "stdout", None), getattr(proc, "stderr", None),
                       code, STATUS_FAILED, failure, elapsed_ms, common)
    except Exception:
        return _finish(None, None, code, STATUS_FAILED, "VERIFIER_INTERNAL_ERROR",
                       elapsed_ms, common)


def _finish(raw_out, raw_err, exit_code, status, reason, elapsed_ms, common):
    """统一出口：脱敏 + 截断输出，组装 VerificationResult（不落 argv 明文）。"""
    out_digest, out_bytes, out_tail, out_trunc, out_red = _sanitize_output(raw_out)
    err_digest, err_bytes, err_tail, err_trunc, err_red = _sanitize_output(raw_err)
    return _outcome(status, [reason] if reason else [], _result(
        status=status,
        failure_reason=reason,
        exit_code=exit_code,
        duration_ms=elapsed_ms(),
        stdout_digest=out_digest,
        stdout_bytes=out_bytes,
        stdout_tail=out_tail,
        stderr_digest=err_digest,
        stderr_bytes=err_bytes,
        stderr_tail=err_tail,
        output_truncated=bool(out_trunc or err_trunc),
        secret_redacted=bool(out_red or err_red),
        **common,
    ))
