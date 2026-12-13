"""Executor 层（V0.1 Step 5F）——执行 5E 计划中的**唯一**变更型动作。

严格实现 `docs/V0.1-Step5F-Executor设计.md`（设计已冻结）。

四条铁律（设计 §0）：
  1. 只执行 5E 允许的动作：kind 是封闭枚举（V0.1 仅 2 个），**不扩大**；
  2. 不产生命令字符串：argv 由本文件内部**固定模板**生成，
     **绝不**从 RepairPlan / GitHub / Agent 输入 / experience 读取命令；
  3. fail-closed：任何不确定 → `refused`，**零执行、零副作用**（subprocess 调用次数为 0）；
  4. **不判定"修复成功"**：`success` 只表示"执行层面完成且退出码 0"，
     是否修好由 Step 5G Verifier 判定；本层只产出 `verifier_handoff`。

安全闸 G1–G13（设计 §2），全部 fail-closed，顺序即优先级：

  G1  字段集合与 5E 一致（未知字段 = 篡改）      → PLAN_MALFORMED / PLAN_TAMPERED
  G2  必须是 READY 的产物                        → PLAN_NOT_READY
  G3  plan_version == "5E-v1"                    → PLAN_VERSION_MISMATCH
  G4  plan_id 重算一致 + safety 身份交叉自洽      → PLAN_TAMPERED
  G5  safety 上限 / 风险 / 策略来源 / 5 个安全布尔 → PLAN_TAMPERED
  G6  category == "dependency"                   → CATEGORY_NOT_SUPPORTED
  G7  动作白名单 / kind⇄ecosystem / argv_hint / 动作标志 → ACTION_* / ARGV_HINT_PRESENT
  G8  变更型动作 ≤ 1                             → MULTIPLE_CHANGE_ACTIONS
  G9  env.confirmed is True                      → CONFIRMATION_REQUIRED
  G10 target.from_declaration 且目标名白名单       → TARGET_INVALID
  G11 project_root 绝对/存在/是目录 + timeout 区间 → PROJECT_ROOT_INVALID
  G11b Python 必须提供已激活解释器（绝不回退 PATH）→ NO_ACTIVATED_INTERPRETER
  G12 manifest / lockfile realpath 不得越出 project_root → PATH_ESCAPE
  G13 前置条件逐条确认（人工条件 = 人工背书）      → PRECONDITION_FAILED / TARGET_NOT_DECLARED /
                                                     NO_SUPPORTED_MANIFEST / LOCKFILE_UNSUPPORTED /
                                                     PACKAGE_MANAGER_UNAVAILABLE

边界（与 5C/5D/5E 的纪律区别）：
  - 本层是 V0.1 **唯一允许 I/O** 的层（执行动作需要），但仍保持：
    不 import Store（`repair_attempts` 落库归**接线层**）、不 import 上游实现、
    不重新 Diagnosis / Decision / build_plan、不修改输入对象；
  - 路径**不来自计划**：5E 的 RepairPlan 刻意没有 cwd / path / command 字段，
    因此 cwd 只能来自已验证的 `env.project_root`；
  - 复用 Step 5B `core.redaction` 做输出脱敏，**不新增**脱敏实现、不引入第三方依赖。

两处设计文档内部的表述缝（本实现采用的裁决，已在此显式声明，未修改冻结文档）：
  a) §11 的 `PRECONDITION_FAILED` 原文为"**其它**前置条件未通过"——即它是**兜底**码；
     因此凡 §11 另有专属码的前置条件失败（manifest / lockfile / 目标未声明 / 包管理器不可用 /
     解释器未激活）一律使用专属码，其余才落到 `PRECONDITION_FAILED`。
  b) E1 要求 `{}` / `None` → `PLAN_NOT_READY`（而非 PLAN_MALFORMED）。故：
     不可读 / 空 / 非 READY 产物 → `PLAN_NOT_READY`；
     字段**缺失** → `PLAN_MALFORMED`；字段**多出**（未知字段）→ `PLAN_TAMPERED`。
  c) G11 的失败码表把 `timeout_s` 越界与 `project_root` 非法并列写作 `PROJECT_ROOT_INVALID`；
     本实现照字面执行（两者皆返回 `PROJECT_ROOT_INVALID`），仅此一处沿用该码。
  d) G7 只列出 4 个失败码，而"`actions` 长度 ≤ 2"同属 G7 的判据；超出（含为空）时本实现
     返回 `ACTION_FLAG_INVALID`（属"动作结构非法"一族），不新增码。
  e) §3 要求"任一条前置条件失败 ⇒ 必须中止"；本实现**在首个失败处短路**，
     `preconditions_checked` 因此只含"已实际执行"的检查（含失败那一条）。
"""

import copy
import glob
import hashlib
import json
import os
import re
import subprocess
import time
from dataclasses import dataclass

from core.redaction import redact_value  # Step 5B：输出脱敏（复用，不新增实现）

# ---------------------------------------------------------------------------
# 常量（与 5E 的冻结值逐一对应）
# ---------------------------------------------------------------------------

PLAN_VERSION = "5E-v1"
ACCEPTED_PLAN_VERSION = "5E-v1"

SUPPORTED_CATEGORY = "dependency"
REQUIRED_RISK = "low"
REQUIRED_POLICY_SOURCE = "local"
AUTO_FIX = "AUTO_FIX"

PYTHON, NODE = "python", "node"
ECOSYSTEMS = (PYTHON, NODE)

PY_INSTALL_FROM_DECLARATION = "PY_INSTALL_FROM_DECLARATION"
NODE_INSTALL_FROM_LOCK = "NODE_INSTALL_FROM_LOCK"
ALLOWED_ACTION_KINDS = (PY_INSTALL_FROM_DECLARATION, NODE_INSTALL_FROM_LOCK)
KIND_BY_ECOSYSTEM = {PYTHON: PY_INSTALL_FROM_DECLARATION, NODE: NODE_INSTALL_FROM_LOCK}

# 5E 声明的运行时前置条件种类（只读检查；本层是唯一执行者）
CHECK_HUMAN = "declared_condition"
CHECK_MANIFEST = "manifest_present"
CHECK_DECLARED_DEP = "declared_dependency_present"
CHECK_LOCKFILE = "lockfile_present"
CHECK_PM_AVAILABLE = "package_manager_available"
CHECK_ENV_ACTIVATED = "env_activated"
MACHINE_CHECK_KINDS = (CHECK_MANIFEST, CHECK_DECLARED_DEP, CHECK_LOCKFILE,
                       CHECK_PM_AVAILABLE, CHECK_ENV_ACTIVATED)

MAX_ACTIONS = 2
MAX_CHANGE_ACTIONS = 1

# 计划字段白名单（= 5E RepairPlan 的 14 个字段；未知字段视为篡改）
PLAN_FIELDS = ("plan_id", "plan_version", "diagnosis_id", "decision_id", "category",
               "repair_policy", "target", "preconditions", "actions", "verification",
               "rollback", "failure_behavior", "safety", "evidence_refs")

# 嵌套结构的允许键集合（设计 §1.1：5E 的字段集合是固定的，任何额外字段都不允许）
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

# safety 的 5 个安全布尔（承诺值；任一偏离即视为篡改）
SAFETY_BOOLS = {
    "no_command_strings": True,
    "single_change_action": True,
    "declarations_read_only": True,
    "privilege_escalation": False,
    "git_operations": False,
}

PROBE_TIMEOUT_S = 10
DEFAULT_TIMEOUT_S = 300
TIMEOUT_MIN_S, TIMEOUT_MAX_S = 30, 900

MAX_TAIL_LINES = 40
MAX_TAIL_BYTES = 2048

STATUS_REFUSED = "refused"
STATUS_EXECUTED = "executed"
STATUS_FAILED = "failed"
STATUS_TIMEOUT = "timeout"
STATUSES = (STATUS_REFUSED, STATUS_EXECUTED, STATUS_FAILED, STATUS_TIMEOUT)

# 固定 argv 模板名（审计用；只落模板名 + digest，**不落** argv 明文）
ARGV_TEMPLATE_NAME = {PYTHON: "py_pip_install_r", NODE: "node_npm_ci"}

# failure_reason 白名单（固定模板；设计 §11）
FAILURE_REASONS = (
    "PLAN_NOT_READY", "PLAN_MALFORMED", "PLAN_TAMPERED", "PLAN_VERSION_MISMATCH",
    "ACTION_KIND_UNKNOWN", "ACTION_KIND_ECOSYSTEM_MISMATCH", "ARGV_HINT_PRESENT",
    "ACTION_FLAG_INVALID", "MULTIPLE_CHANGE_ACTIONS", "CONFIRMATION_REQUIRED",
    "TARGET_INVALID", "PROJECT_ROOT_INVALID", "PATH_ESCAPE", "NO_ACTIVATED_INTERPRETER",
    "TARGET_NOT_DECLARED", "NO_SUPPORTED_MANIFEST", "LOCKFILE_UNSUPPORTED",
    "PACKAGE_MANAGER_UNAVAILABLE", "PRECONDITION_FAILED",
    "TIMEOUT", "NONZERO_EXIT", "SPAWN_FAILED", "EXECUTOR_INTERNAL_ERROR",
)

# ---------------------------------------------------------------------------
# 目标名白名单（G10；防路径穿透与参数注入）
# ---------------------------------------------------------------------------

_PY_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_NODE_NAME_RE = re.compile(r"^(?:@[A-Za-z0-9._-]+/)?[A-Za-z0-9._-]{1,128}$")
_INVALID_NAME_CHARS = set(" \t\r\n\\:;&|$`()<>*?~#%!\"'")

# 子进程环境中必须剔除的安装类注入变量
_DROP_ENV_PREFIXES = ("PYTHONPATH", "PYTHONHOME", "PIP_", "NPM_CONFIG_")


def _valid_target_name(eco, name):
    """G10：目标名必须在生态白名单内，且不含任何 shell 元字符 / 路径穿透成分。"""
    if not isinstance(name, str) or not name or len(name) > 128:
        return False
    if any(ch in _INVALID_NAME_CHARS for ch in name):
        return False
    if ".." in name:
        return False
    if eco == PYTHON:
        if not _PY_NAME_RE.match(name):
            return False
        if name[0] in ".-":          # 不以 . / - 开头
            return False
        return True
    if eco == NODE:
        # "/" 只允许 "@scope/name" 形态（正则已约束）
        return bool(_NODE_NAME_RE.match(name))
    return False


# ---------------------------------------------------------------------------
# 结果结构
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ExecutionResult:
    execution_id: str
    plan_id: object
    decision_id: object
    plan_version: object
    status: str
    success: bool
    action_kind: object
    target: object
    ecosystem: object
    exit_code: object
    failure_reason: object
    duration_ms: int
    side_effects_possible: bool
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
    preconditions_checked: tuple
    retried: bool = False
    privilege_escalated: bool = False
    declarations_touched: bool = False
    network_used_by_package_manager: bool = False
    verifier_handoff: object = None
    recorded_at: object = None

    def to_dict(self):
        return {
            "execution_id": self.execution_id,
            "plan_id": self.plan_id,
            "decision_id": self.decision_id,
            "plan_version": self.plan_version,
            "status": self.status,
            "success": self.success,
            "action_kind": self.action_kind,
            "target": self.target,
            "ecosystem": self.ecosystem,
            "exit_code": self.exit_code,
            "failure_reason": self.failure_reason,
            "duration_ms": self.duration_ms,
            "side_effects_possible": self.side_effects_possible,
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
            "preconditions_checked": [dict(p) for p in self.preconditions_checked],
            "retried": self.retried,
            "privilege_escalated": self.privilege_escalated,
            "declarations_touched": self.declarations_touched,
            "network_used_by_package_manager": self.network_used_by_package_manager,
            "verifier_handoff": dict(self.verifier_handoff) if self.verifier_handoff else None,
            "recorded_at": self.recorded_at,
        }


# ---------------------------------------------------------------------------
# 只读取值（兼容 dataclass 与 mapping；与 5E 同款 duck-typing）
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


def _is_outcome(node):
    if isinstance(node, dict):
        return "plan" in node and "status" in node
    return hasattr(node, "plan") and hasattr(node, "status")


# ---------------------------------------------------------------------------
# 计划身份（G4）：与 5E §2.3 的 canonical payload 逐字一致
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
    """按 5E §2.3 复算 plan_id（纯函数；供审计 / 接线层幂等与测试使用）。

    接受 `RepairPlan`、其 `to_dict()` 或同字段 mapping。无法复算时返回 None。
    """
    view = _as_mapping(plan)
    if not isinstance(view, dict) or not view:
        return None
    try:
        return "rp-" + _sha1(_canonical(_plan_identity_payload(view)))[:12]
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# G1 / G2：计划可读性与 READY
# ---------------------------------------------------------------------------

def _extract_plan(plan):
    """返回 (deepcopy 后的 plan_view, failure_reason|None)。"""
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

    # 未知字段 → 篡改（设计 §1.1）
    if set(view) - set(PLAN_FIELDS):
        return None, "PLAN_TAMPERED"
    # 字段缺失 → 结构不合法
    if set(PLAN_FIELDS) - set(view):
        return None, "PLAN_MALFORMED"

    # 关键子结构类型（结构与 5E 一致）
    for key in ("target", "repair_policy", "verification", "rollback",
                "failure_behavior", "safety"):
        if not isinstance(view.get(key), dict):
            return None, "PLAN_MALFORMED"
    for key in ("preconditions", "actions", "evidence_refs"):
        if not isinstance(view.get(key), (list, tuple)):
            return None, "PLAN_MALFORMED"

    # 嵌套结构的未知字段 = 篡改（含 action / precondition 内部）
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

    return copy.deepcopy(view), None


# ---------------------------------------------------------------------------
# 固定 argv（唯一允许形式；逐元素固定，绝不读取外部命令串）
# ---------------------------------------------------------------------------

def _build_argv(eco, env, artifact_path):
    if eco == PYTHON:
        return [
            _get(env, "python_path"),
            "-I", "-m", "pip", "install",
            "--no-input", "--disable-pip-version-check", "--no-cache-dir",
            "-r", artifact_path,
        ]
    npm = _str_or_none(_get(env, "npm_path")) or "npm"   # 唯一允许走 PATH 的入口
    return [npm, "ci", "--no-audit", "--no-fund", "--ignore-scripts"]


def _probe_argv(eco, env):
    if eco == PYTHON:
        return [_get(env, "python_path"), "-I", "-m", "pip", "--version"]
    npm = _str_or_none(_get(env, "npm_path")) or "npm"
    return [npm, "--version"]


def _argv_digest(argv):
    return _sha1(_canonical([str(x) for x in argv]))


def _child_env():
    """继承调用方环境，但剔除安装类注入变量（不注入 PYTHONPATH / PIP_* / NPM_CONFIG_*）。"""
    out = {}
    for k, v in os.environ.items():
        ku = k.upper()
        if any(ku.startswith(p) for p in _DROP_ENV_PREFIXES):
            continue
        out[k] = v
    return out


def _spawn(argv, cwd, timeout_s):
    """参数数组 + shell=False 调用（v9 的 argv 列表直接传递，无字符串拼接）。

    进程树说明：因为始终以 argv 列表直接调用解释器 / 包管理器（无中间 shell），
    子进程本身就是被调用的那个进程；超时时 `subprocess.run` 终止的即为该进程。
    额外以 `start_new_session` / `CREATE_NEW_PROCESS_GROUP` 让其脱离当前会话。
    """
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
    """取尾部：≤ max_lines 行 且 ≤ max_bytes 字节；返回 (tail, truncated)。"""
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
# 文件系统只读探测（G12 / 前置条件）
# ---------------------------------------------------------------------------

def _within(root_real, path_real):
    return path_real == root_real or path_real.startswith(root_real + os.sep)


def _resolve_artifact(eco, root, target_name):
    """定位执行所需的声明 / 锁文件。

    返回 (path|None, reason|None)：
      * path 非空      → 已定位且 realpath 未越界
      * reason 非空    → NO_SUPPORTED_MANIFEST / LOCKFILE_UNSUPPORTED / PATH_ESCAPE
      * 两者皆空       → 一个也没找到（交给前置条件层给出 PRECONDITION_FAILED）
    """
    root_real = os.path.realpath(root)
    if eco == PYTHON:
        cands = sorted(glob.glob(os.path.join(root, "requirements*.txt")))
        cands += sorted(glob.glob(os.path.join(root, "requirements", "*.txt")))
        if not cands:
            # 有声明但不是受支持类型（仅 pyproject / setup.cfg）→ 防御性拒绝
            if (os.path.exists(os.path.join(root, "pyproject.toml"))
                    or os.path.exists(os.path.join(root, "setup.cfg"))):
                return None, "NO_SUPPORTED_MANIFEST"
            return None, None
        chosen = cands[0]
        if not _within(root_real, os.path.realpath(chosen)):
            return None, "PATH_ESCAPE"
        return chosen, None

    lock = os.path.join(root, "package-lock.json")
    if os.path.exists(lock):
        if not _within(root_real, os.path.realpath(lock)):
            return None, "PATH_ESCAPE"
        return lock, None
    # 只有 pnpm / yarn 锁 → 不猜包管理器（相对于 5E 的防御性窄化）
    if (os.path.exists(os.path.join(root, "pnpm-lock.yaml"))
            or os.path.exists(os.path.join(root, "yarn.lock"))):
        return None, "LOCKFILE_UNSUPPORTED"
    return None, None


def _norm_py_name(name):
    return re.sub(r"[-_.]+", "-", name).strip().lower()


def _py_declared(manifest_path, target):
    """requirements 文本行扫描：只取依赖名，剥离版本约束 / extras / 环境标记。"""
    try:
        with open(manifest_path, encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError:
        return False
    want = _norm_py_name(target)
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if not line or line.startswith(("-", "--")):
            continue
        name = re.split(r"[<>=!~;\[\s]", line, 1)[0].strip()
        if name and _norm_py_name(name) == want:
            return True
    return False


def _node_declared(root, target, artifact_path):
    """package.json 的 dependencies/devDependencies 键，或 package-lock 的包名键。"""
    want = target.strip().lower()
    pkg = os.path.join(root, "package.json")
    if os.path.exists(pkg):
        try:
            with open(pkg, encoding="utf-8", errors="replace") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            return False
        if isinstance(data, dict):
            for sec in ("dependencies", "devDependencies", "optionalDependencies",
                        "peerDependencies"):
                block = data.get(sec)
                if isinstance(block, dict) and any(
                        isinstance(k, str) and k.lower() == want for k in block):
                    return True
    try:
        with open(artifact_path, encoding="utf-8", errors="replace") as fh:
            lock = json.load(fh)
    except (OSError, ValueError):
        return False
    if isinstance(lock, dict):
        for key in ("packages", "dependencies"):
            block = lock.get(key)
            if isinstance(block, dict):
                for k in block:
                    if not isinstance(k, str):
                        continue
                    if k.lower() == want:
                        return True
                    # "node_modules/[nested/]name" → 取末段包名
                    if k.startswith("node_modules/"):
                        leaf = k.split("node_modules/")[-1]
                        if leaf.lower() == want:
                            return True
    return False


# ---------------------------------------------------------------------------
# 前置条件（G13）：人工条件 = 人工背书；机器条件必须实测通过（只读）
# ---------------------------------------------------------------------------

def _machine_check(kind, eco, root, artifact, env, target_name):
    """返回 (ok, failure_reason)。全部只读；未知 kind 一律 fail-closed。"""
    if kind == CHECK_MANIFEST:
        return (artifact is not None), "PRECONDITION_FAILED"
    if kind == CHECK_LOCKFILE:
        return (artifact is not None), "PRECONDITION_FAILED"
    if kind == CHECK_DECLARED_DEP:
        if artifact is None or not target_name:
            return False, "PRECONDITION_FAILED"
        if eco == PYTHON:
            return _py_declared(artifact, target_name), "TARGET_NOT_DECLARED"
        return _node_declared(root, target_name, artifact), "TARGET_NOT_DECLARED"
    if kind == CHECK_PM_AVAILABLE:
        try:
            proc = _spawn(_probe_argv(eco, env), root, PROBE_TIMEOUT_S)
        except (OSError, subprocess.SubprocessError):
            return False, "PACKAGE_MANAGER_UNAVAILABLE"
        return (getattr(proc, "returncode", 1) == 0), "PACKAGE_MANAGER_UNAVAILABLE"
    if kind == CHECK_ENV_ACTIVATED:
        py = _get(env, "python_path")
        ok = isinstance(py, str) and os.path.isabs(py) and os.path.isfile(py)
        return ok, "NO_ACTIVATED_INTERPRETER"
    return False, "PRECONDITION_FAILED"


def _check_preconditions(eco, preconditions, root, artifact, env, target_name):
    """逐条确认；**首个失败即中止**（设计 §3：任一条失败 ⇒ 必须中止，不得部分执行）。

    返回 (checked_tuple, failed|None)；`checked` 只含已实际执行的检查（含失败那一条）。
    """
    checked = []
    for p in preconditions:
        pid = _get(p, "id")
        kind = _get(p, "check_kind")
        origin = _get(p, "origin")
        if kind == CHECK_HUMAN or origin == "experience":
            # 人工写在经验里的自由文本条件：`env.confirmed`（已过 G9）即人工背书
            checked.append({"id": pid, "check_kind": kind, "origin": origin,
                            "result": "attested"})
            continue
        ok, reason = _machine_check(kind, eco, root, artifact, env, target_name)
        checked.append({"id": pid, "check_kind": kind, "origin": origin,
                        "result": "passed" if ok else "failed"})
        if not ok:
            return tuple(checked), reason
    return tuple(checked), None


# ---------------------------------------------------------------------------
# 结果构造
# ---------------------------------------------------------------------------

def _execution_id(payload):
    return "ex-" + _sha1(_canonical(payload))[:12]


def _cwd_digest(path):
    return _sha1(path) if isinstance(path, str) and path else ""


def _result(**kw):
    base = {
        "execution_id": "",
        "plan_id": None,
        "decision_id": None,
        "plan_version": None,
        "status": STATUS_REFUSED,
        "success": False,
        "action_kind": None,
        "target": None,
        "ecosystem": None,
        "exit_code": None,
        "failure_reason": None,
        "duration_ms": 0,
        "side_effects_possible": False,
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
        "preconditions_checked": (),
        "retried": False,
        "privilege_escalated": False,
        "declarations_touched": False,
        "network_used_by_package_manager": False,
        "verifier_handoff": None,
        "recorded_at": None,
    }
    base.update(kw)
    base["success"] = base["status"] == STATUS_EXECUTED
    base["execution_id"] = _execution_id([
        base["plan_version"], base["plan_id"], base["decision_id"],
        base["action_kind"], base["target"], base["ecosystem"],
        base["status"], base["failure_reason"], base["exit_code"],
    ])
    return ExecutionResult(**base)


def _handoff(verification, status):
    if not isinstance(verification, dict):
        return None
    return {
        "kind": verification.get("kind"),
        "target": verification.get("target"),
        "required": status == STATUS_EXECUTED,
    }


def _identity(view):
    """从 plan_view 提取可在 refused 结果中如实记录的溯源字段。"""
    target = view.get("target") if isinstance(view, dict) else None
    return {
        "plan_id": _str_or_none(_get(view, "plan_id")),
        "decision_id": _str_or_none(_get(view, "decision_id")),
        "plan_version": _str_or_none(_get(view, "plan_version")),
        "target": _str_or_none(_get(target, "name")),
        "ecosystem": _str_or_none(_get(target, "ecosystem")),
    }


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------

def execute(plan, env):
    """执行 5E 的 READY RepairPlan（纯执行层；唯一允许 I/O 的层）。

    - 拒绝路径一律在**产生任何副作用之前**返回：`refused` + subprocess 调用次数 0。
    - 不重试、不提权、不改声明、不执行 git、不判定"修复成功"。
    - 内部异常被捕获并转成 `failed` / `EXECUTOR_INTERNAL_ERROR`，**不向外抛出**。
    """
    started = time.monotonic()
    try:
        return _execute(plan, env, started)
    except Exception:
        view = _as_mapping(_get(plan, "plan") if _is_outcome(plan) else plan) or {}
        ident = _identity(view)
        return _result(
            status=STATUS_FAILED, failure_reason="EXECUTOR_INTERNAL_ERROR",
            side_effects_possible=False,
            duration_ms=int((time.monotonic() - started) * 1000),
            verifier_handoff=_handoff(view.get("verification"), STATUS_FAILED),
            **ident,
        )


def _execute(plan, env, started):
    def elapsed_ms():
        return int((time.monotonic() - started) * 1000)

    def refuse(reason, view=None, **extra):
        ident = _identity(view) if isinstance(view, dict) else {}
        return _result(status=STATUS_REFUSED, failure_reason=reason,
                       duration_ms=elapsed_ms(),
                       verifier_handoff=_handoff(_get(view, "verification"),
                                                 STATUS_REFUSED),
                       **ident, **extra)

    # ---- G1 / G2：可读性 + READY -------------------------------------------
    view, err = _extract_plan(plan)
    if err:
        return refuse(err)

    # ---- G3：版本 ----------------------------------------------------------
    if _str_or_none(view.get("plan_version")) != ACCEPTED_PLAN_VERSION:
        return refuse("PLAN_VERSION_MISMATCH", view)

    # ---- G4：身份完整（plan_id 重算 + safety 交叉自洽） ---------------------
    if compute_plan_id(view) != _str_or_none(view.get("plan_id")):
        return refuse("PLAN_TAMPERED", view)
    safety = view.get("safety") or {}
    if (safety.get("decision_id") != view.get("decision_id")
            or safety.get("diagnosis_id") != view.get("diagnosis_id")):
        return refuse("PLAN_TAMPERED", view)

    # ---- G5：safety 上限 / 风险 / 策略来源 / 安全布尔 -----------------------
    if (safety.get("ceiling") != AUTO_FIX
            or safety.get("risk") != REQUIRED_RISK
            or safety.get("policy_source") != REQUIRED_POLICY_SOURCE):
        return refuse("PLAN_TAMPERED", view)
    for key, expected in SAFETY_BOOLS.items():
        if safety.get(key) is not expected:
            return refuse("PLAN_TAMPERED", view)

    # ---- G6：类别 ----------------------------------------------------------
    if _str_or_none(view.get("category")) != SUPPORTED_CATEGORY:
        return refuse("CATEGORY_NOT_SUPPORTED", view)

    # ---- G10 预备：解析生态（未知生态交由 G10 给 TARGET_INVALID） ----------
    target_view = view.get("target") or {}
    eco = _str_or_none(target_view.get("ecosystem")) if isinstance(target_view, dict) else None
    known_eco = eco if eco in ECOSYSTEMS else None

    # ---- G7：动作合法 ------------------------------------------------------
    actions = list(view.get("actions") or ())
    if len(actions) < 1 or len(actions) > MAX_ACTIONS:
        return refuse("ACTION_FLAG_INVALID", view)
    for a in actions:
        kind = _str_or_none(a.get("kind"))
        if kind not in ALLOWED_ACTION_KINDS:
            return refuse("ACTION_KIND_UNKNOWN", view)
        if known_eco is not None and kind != KIND_BY_ECOSYSTEM[known_eco]:
            return refuse("ACTION_KIND_ECOSYSTEM_MISMATCH", view)
        if a.get("argv_hint") is not None:
            return refuse("ARGV_HINT_PRESENT", view)
        if (a.get("touches_declarations") is not False
                or a.get("requires_confirmation") is not True
                or not isinstance(a.get("changes_state"), bool)):
            return refuse("ACTION_FLAG_INVALID", view)

    # ---- G8：变更型动作数 ≤ 1 ----------------------------------------------
    if sum(1 for a in actions if a.get("changes_state") is True) > MAX_CHANGE_ACTIONS:
        return refuse("MULTIPLE_CHANGE_ACTIONS", view)

    # ---- G9：人工确认 ------------------------------------------------------
    if _get(env, "confirmed") is not True:
        return refuse("CONFIRMATION_REQUIRED", view)

    # ---- G10：目标合法 -----------------------------------------------------
    if not isinstance(target_view, dict) or target_view.get("from_declaration") is not True:
        return refuse("TARGET_INVALID", view)
    name = _str_or_none(target_view.get("name"))
    if known_eco is None or not _valid_target_name(known_eco, name or ""):
        return refuse("TARGET_INVALID", view)

    # ---- G11：执行环境合法 -------------------------------------------------
    root = _get(env, "project_root")
    if not (isinstance(root, str) and root and os.path.isabs(root) and os.path.isdir(root)):
        return refuse("PROJECT_ROOT_INVALID", view)
    timeout_s = _get(env, "timeout_s")
    if timeout_s is None:
        timeout_s = DEFAULT_TIMEOUT_S
    if (isinstance(timeout_s, bool) or not isinstance(timeout_s, int)
            or not (TIMEOUT_MIN_S <= timeout_s <= TIMEOUT_MAX_S)):
        return refuse("PROJECT_ROOT_INVALID", view)

    # ---- G11b：Python 绝不回退系统解释器 ------------------------------------
    if known_eco == PYTHON:
        py = _get(env, "python_path")
        if not (isinstance(py, str) and os.path.isabs(py) and os.path.isfile(py)):
            return refuse("NO_ACTIVATED_INTERPRETER", view,
                          timeout_s=timeout_s, cwd_digest=_cwd_digest(root))

    # ---- G12：产物定位 + realpath 越界检查 --------------------------------
    artifact, reason = _resolve_artifact(known_eco, root, name)
    if reason:
        return refuse(reason, view, timeout_s=timeout_s, cwd_digest=_cwd_digest(root))

    # ---- G13：前置条件逐条确认（只读；全部通过才允许执行） ------------------
    checked, failed_reason = _check_preconditions(
        known_eco, view.get("preconditions") or (), root, artifact, env, name)
    if failed_reason:
        return refuse(failed_reason, view, timeout_s=timeout_s,
                      cwd_digest=_cwd_digest(root), preconditions_checked=checked)

    # ---- 执行（唯一允许产生副作用的一步） ----------------------------------
    argv = _build_argv(known_eco, env, artifact)
    cwd = os.path.realpath(root)
    common = {
        "timeout_s": timeout_s,
        "cwd_digest": _cwd_digest(cwd),
        "preconditions_checked": checked,
        "side_effects_possible": True,
        "network_used_by_package_manager": True,
        "argv_shape": ARGV_TEMPLATE_NAME[known_eco],
        "argv_digest": _argv_digest(argv),
        "action_kind": _str_or_none(actions[0].get("kind")),
        "plan_id": _str_or_none(view.get("plan_id")),
        "decision_id": _str_or_none(view.get("decision_id")),
        "plan_version": _str_or_none(view.get("plan_version")),
        "target": name,
        "ecosystem": known_eco,
        "recorded_at": _get(env, "now"),
    }
    try:
        proc = _spawn(argv, cwd, timeout_s)
    except subprocess.TimeoutExpired as exc:
        return _finish(exc.stdout, exc.stderr, None, STATUS_TIMEOUT, "TIMEOUT",
                       elapsed_ms, common, view)
    except OSError:
        return _finish(None, None, None, STATUS_FAILED, "SPAWN_FAILED",
                       elapsed_ms, common, view, spawned=False)
    except Exception:
        return _finish(None, None, None, STATUS_FAILED, "EXECUTOR_INTERNAL_ERROR",
                       elapsed_ms, common, view, spawned=False)

    code = getattr(proc, "returncode", None)
    try:
        if code == 0:
            return _finish(getattr(proc, "stdout", None), getattr(proc, "stderr", None),
                           code, STATUS_EXECUTED, None, elapsed_ms, common, view)
        return _finish(getattr(proc, "stdout", None), getattr(proc, "stderr", None),
                       code, STATUS_FAILED, "NONZERO_EXIT", elapsed_ms, common, view)
    except Exception:
        # 进程已启动，副作用**可能已发生**（如实标注）
        extra = dict(common)
        extra["side_effects_possible"] = True
        return _result(status=STATUS_FAILED, failure_reason="EXECUTOR_INTERNAL_ERROR",
                       exit_code=code, duration_ms=elapsed_ms(),
                       verifier_handoff=_handoff(view.get("verification"), STATUS_FAILED),
                       **extra)


def _finish(raw_out, raw_err, exit_code, status, reason, elapsed_ms, common, view,
            spawned=True):
    """统一出口：脱敏 + 截断输出，组装 ExecutionResult（不落 argv 明文）。"""
    out_digest, out_bytes, out_tail, out_trunc, out_red = _sanitize_output(raw_out)
    err_digest, err_bytes, err_tail, err_trunc, err_red = _sanitize_output(raw_err)
    extra = dict(common)
    extra["side_effects_possible"] = bool(spawned)
    if not spawned:
        # 进程未真正起来：无执行期副作用承诺
        extra["network_used_by_package_manager"] = False
    return _result(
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
        verifier_handoff=_handoff(view.get("verification"), status),
        **extra,
    )
