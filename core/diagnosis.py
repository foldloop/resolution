"""诊断层（V0.1 Step 5C）——纯确定性规则，只给候选与缺失证据，绝不执行动作。

严格边界（任务书）：
  只做：证据 → 候选原因 → 缺失证据。
  绝不 Decision / Auto-Fix / Executor / Verifier / 命令执行 / 文件修改 / LLM /
  网络 / 数据库。**无 I/O**：不读文件、不写库、不起子进程、不打印。
  同输入必得同输出；diagnosis_id 标识**诊断本身**（由 fingerprint / failure_type /
  category / status / confidence / observed / candidates / missing_evidence / rule_id
  + 诊断性 supporting evidence 哈希，不含时间、随机、experience_id、history_count）。

三层分离（与 core/fingerprint 的 evidence / inference 分层一致，不可混淆）：
  observed   = 实际观察到的事实（逐字来自 evidence / inference / context，带 origin 标记）
  candidates = 规则推断的候选原因（**永不**写成事实；每条带 basis 指向支持它的观察）
  missing    = 当前无法确认的事实（要人去查，不是结论）

status 语义（确定性，非概率）：
  diagnosed             有候选原因，证据支持一个明确方向（confidence high / medium）
  ambiguous             有多个候选，当前证据无法在它们之间排序（confidence low）
  insufficient_evidence 关键判别事实缺失、无法形成候选；或类别已知但本阶段无该类规则
  unsupported           无规则覆盖：非失败 / failure_type 无类别映射 /
                        未实现类别且只有文本模式命中（缺结构化证据）

confidence 是"证据强度等级"，不是概率。
"""

import hashlib
import json
from dataclasses import dataclass

from core.experience import TYPE_TO_CATEGORY  # 只读复用冻结的类别映射（不复制、不修改）

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

DIAGNOSED = "diagnosed"
AMBIGUOUS = "ambiguous"
INSUFFICIENT = "insufficient_evidence"
UNSUPPORTED = "unsupported"

HIGH, MEDIUM, LOW = "high", "medium", "low"

# 本阶段（5C）实现诊断规则的 4 个类别（其余 4 类不硬猜）
IMPLEMENTED_CATEGORIES = (
    "command_not_found",
    "path_not_found",
    "dependency",
    "port_occupied",
)

# 结构化证据字段：存在即说明"失败性质已知"，此时未实现类别应报 insufficient_evidence
# 而不是 unsupported（差的是规则，不是事实）。
_STRUCTURAL_FIELDS = ("exception", "fqid", "category", "npm_code", "git_error")

_RUNTIME_BY_TYPE = {"PYTHON_DEP": "python", "NODE_DEP": "node", "NPM_ERROR": "npm"}
_SPECIFIC_RULES = ("text:python-module-not-found", "text:node-module-not-found")
_PATH_TYPES = ("PATH_NOT_FOUND", "ITEM_NOT_FOUND", "FILE_NOT_FOUND")

# observed 采集清单：(字段名, 来源)。顺序固定 → 输出确定。
_OBSERVED_EVIDENCE = (
    "tool_name", "command", "exception", "fqid",
    "category", "category_target", "npm_code", "git_error", "exit_code",
)
_OBSERVED_INFERENCE = ("failure_type", "key_entity", "fingerprint", "rule")
_OBSERVED_CONTEXT = (
    "project_root", "git_root", "cwd", "shell",
    "python_version", "node_version", "npm_version",
    "virtual_env_set", "conda_prefix_set",
)


def _present(v):
    """值是否算"观察到的事实"。注意 False / 0 是有意义的事实，不算缺失。"""
    return v is not None and v != ""


# ---------------------------------------------------------------------------
# 结果结构
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Candidate:
    """候选原因（推断层）。basis 指向支持它的观察事实。"""

    cause: str
    basis: tuple = ()

    def to_dict(self):
        return {"cause": self.cause, "basis": list(self.basis)}


@dataclass(frozen=True)
class DiagnosisResult:
    diagnosis_id: str
    fingerprint: object
    failure_type: object
    category: object
    status: str
    observed: tuple = ()
    candidates: tuple = ()
    confidence: str = LOW
    supporting_evidence: tuple = ()
    missing_evidence: tuple = ()
    experience_id: object = None
    history_count: int = 0
    rule_id: object = None

    # ---- 便捷查询（只读） ----
    @property
    def has_candidates(self):
        return bool(self.candidates)

    @property
    def is_conclusive(self):
        """有候选且有方向 ⇒ diagnosed / ambiguous；否则说明证据不足或无规则。"""
        return self.status in (DIAGNOSED, AMBIGUOUS) and bool(self.candidates)

    def to_dict(self):
        return {
            "diagnosis_id": self.diagnosis_id,
            "fingerprint": self.fingerprint,
            "failure_type": self.failure_type,
            "category": self.category,
            "status": self.status,
            "confidence": self.confidence,
            "observed": [dict(o) for o in self.observed],
            "candidates": [c.to_dict() for c in self.candidates],
            "supporting_evidence": list(self.supporting_evidence),
            "missing_evidence": list(self.missing_evidence),
            "experience_id": self.experience_id,
            "history_count": self.history_count,
            "rule_id": self.rule_id,
        }


# ---------------------------------------------------------------------------
# diagnosis_id：只标识"诊断本身"，不标识"本次诊断上下文"
# ---------------------------------------------------------------------------

# 这些前缀的支持证据描述的是本次诊断上下文（是否命中经验 / 历史次数），
# 不得进入 diagnosis_id —— 否则同一诊断会随历史增长而换 id。
_CONTEXTUAL_SUPPORT_PREFIXES = ("experience:", "history:")


def _identity_payload(fingerprint, failure_type, category, status, confidence,
                      observed, candidates, missing, rule_id, diagnosis_supporting):
    """diagnosis_id 的 canonical payload —— 只含诊断本身的稳定字段。

    明确排除（它们是"本次诊断上下文"，随历史/经验变化）：
      experience_id / history_count / supporting_evidence 中的 experience: 与 history: 项。
    这样"同一失败、同一诊断"必然得到同一 diagnosis_id。
    """
    return {
        "fingerprint": fingerprint,
        "failure_type": failure_type,
        "category": category,
        "status": status,
        "confidence": confidence,
        "observed": [dict(o) for o in observed],
        "candidates": [c.to_dict() for c in candidates],
        "missing_evidence": list(missing),
        "rule_id": rule_id,
        "supporting_evidence": list(diagnosis_supporting),
    }


def _build(fingerprint, failure_type, category, status, confidence, observed,
           candidates, supporting, missing, experience_id, history_count, rule_id):
    """组装结果并计算确定性 diagnosis_id。

    diagnosis_id 只由**诊断本身**的稳定字段决定（内容寻址、不含时间/随机）；
    experience / history 属于"本次诊断上下文"，只作为字段与展示信息保留在结果里，
    绝不参与 id 计算 —— 见 _identity_payload()。
    """
    diagnosis_supporting = [
        s for s in supporting if not s.startswith(_CONTEXTUAL_SUPPORT_PREFIXES)
    ]
    payload = _identity_payload(
        fingerprint=fingerprint, failure_type=failure_type, category=category,
        status=status, confidence=confidence, observed=observed, candidates=candidates,
        missing=missing, rule_id=rule_id, diagnosis_supporting=diagnosis_supporting,
    )
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha1(canonical.encode("utf-8")).hexdigest()[:12]
    return DiagnosisResult(
        diagnosis_id="dx-" + digest,
        fingerprint=fingerprint,
        failure_type=failure_type,
        category=category,
        status=status,
        observed=tuple(observed),
        candidates=tuple(candidates),
        confidence=confidence,
        supporting_evidence=tuple(supporting),
        missing_evidence=tuple(missing),
        experience_id=experience_id,
        history_count=history_count,
        rule_id=rule_id,
    )


# ---------------------------------------------------------------------------
# 观察层
# ---------------------------------------------------------------------------

def _observations(evidence, inf, ctx):
    """收集事实（带 origin）。绝不掺入任何推断性表述。"""
    out = []
    for field_name, src, origin in (
        *((f, evidence, "evidence") for f in _OBSERVED_EVIDENCE),
        *((f, inf, "inference") for f in _OBSERVED_INFERENCE),
        *((f, ctx, "context") for f in _OBSERVED_CONTEXT),
    ):
        if not isinstance(src, dict):
            continue
        v = src.get(field_name)
        if _present(v):
            out.append({"field": field_name, "value": str(v), "origin": origin})
    return tuple(out)


def _split(inference):
    """接受 analyze() 的完整结果（{evidence, inference}）或仅 inference 子字典。"""
    if not isinstance(inference, dict):
        return {}, {}
    inner = inference.get("inference")
    if isinstance(inner, dict):
        ev = inference.get("evidence")
        return (ev if isinstance(ev, dict) else {}), inner
    return {}, inference


def _structural_support(evidence):
    return tuple(
        f"{k}={evidence.get(k)}" for k in _STRUCTURAL_FIELDS if _present(evidence.get(k))
    )


def _cmd_hint(ev, entity):
    """命令名提示：优先 key_entity，其次 tool_input 里的命令串。"""
    if _present(entity):
        return str(entity)
    cmd = ev.get("command")
    if _present(cmd):
        first = str(cmd).strip().split()
        return first[0] if first else None
    return None


# ---------------------------------------------------------------------------
# 规则：dependency（PYTHON_DEP / NODE_DEP / NPM_ERROR）
# ---------------------------------------------------------------------------

def _rule_dependency(ev, inf, ctx, exp, history_count):
    ft = inf.get("failure_type")
    entity = inf.get("key_entity")
    rule = inf.get("rule") or ""
    runtime = _RUNTIME_BY_TYPE.get(ft)
    specific = rule in _SPECIFIC_RULES

    mod = f"module={entity}"
    base = (f"failure_type={ft}", mod)
    if not _present(entity):
        base = (f"failure_type={ft}",)

    env_flags = tuple(
        f"{k}={ctx.get(k)}" for k in ("virtual_env_set", "conda_prefix_set") if _present(ctx.get(k))
    )
    no_env = len(env_flags) == 2 and ctx.get("virtual_env_set") is False and ctx.get("conda_prefix_set") is False

    if runtime == "python":
        cands = [
            Candidate("缺失模块未安装在当前 Python 解释器所属的环境中", base),
            Candidate("模块装在了另一个解释器/虚拟环境（运行用的不是安装时用的那个）",
                      base + env_flags),
            Candidate("导入名与安装包名不一致（import 名 ≠ pip 包名）", base),
        ]
        if no_env:
            cands.insert(1, Candidate(
                "当前进程未检测到已激活的虚拟环境/conda 环境，可能在使用全局解释器",
                base + env_flags))
        rule_id = "dependency.python-missing-module"
        missing = [
            "该模块是否已安装在当前环境（需只读检查：解释器路径 / 依赖树）",
            "当前解释器实际路径（context 只提供版本号 %s）" % (ctx.get("python_version") or "未知"),
            "依赖清单与锁文件的实际内容（requirements / pyproject / lock）",
        ]
        if not env_flags:
            missing.append("当前是否处于虚拟环境或 conda 环境（context 未提供）")
    elif runtime == "node":
        cands = [
            Candidate("该包未安装在当前项目的 node_modules（依赖未安装或安装不完整）", base),
            Candidate("包装在另一个目录/由另一种包管理器（npm/pnpm/yarn）安装，运行目录未命中", base),
            Candidate("包名与导入路径不匹配（子路径导入错误或包已改名）", base),
        ]
        rule_id = "dependency.node-missing-module"
        missing = [
            "node_modules 实际内容与安装目录（需只读检查依赖树）",
            "package.json 与锁文件（npm/pnpm/yarn）是否一致",
            "当前 node 版本与包要求的 engines 范围（context 提供 %s）" % (ctx.get("node_version") or "未知"),
        ]
    else:  # npm
        code = ev.get("npm_code") or entity
        code_txt = f"npm_code={code}" if _present(code) else "npm_code 未识别"
        cands = [
            Candidate("依赖安装或解析过程失败（npm 报错码 %s）" % (code if _present(code) else "未识别"),
                      (f"failure_type={ft}", code_txt)),
            Candidate("执行目录缺少 package.json，或不在项目根目录（npm 找不到安装目标）",
                      (f"failure_type={ft}",)),
            Candidate("registry/网络不可达导致安装中断（当前证据未直接体现，仅供排查方向）",
                      (f"failure_type={ft}", code_txt)),
        ]
        rule_id = "dependency.npm-install-error"
        missing = [
            "npm 完整错误输出（依赖树/registry 响应）",
            "package.json 与锁文件是否同步",
            "执行命令时的实际工作目录（context 提供 %s）" % (ctx.get("cwd") or "未知"),
        ]

    if _present(entity) and specific:
        confidence, status = HIGH, DIAGNOSED
    elif _present(entity) or specific:
        confidence, status = MEDIUM, DIAGNOSED
    else:
        confidence, status = LOW, AMBIGUOUS

    supporting = [f"failure_type={ft}"]
    if _present(entity):
        supporting.append(mod)
    if specific:
        supporting.append(f"rule={rule}")
    supporting.extend(env_flags)
    return {
        "rule_id": rule_id, "status": status, "confidence": confidence,
        "candidates": cands, "supporting": supporting, "missing": missing,
    }


# ---------------------------------------------------------------------------
# 规则：command_not_found
# ---------------------------------------------------------------------------

def _rule_command_not_found(ev, inf, ctx, exp, history_count):
    entity = inf.get("key_entity")
    cmd = _cmd_hint(ev, entity)
    base = ["failure_type=COMMAND_NOT_FOUND"]
    if _present(cmd):
        base.append(f"command={cmd}")
    if ev.get("category") == "ObjectNotFound":
        base.append("category=ObjectNotFound")

    if not _present(cmd):
        # 连命令名都没有 → 候选无法指名，如实报信息不足（不猜）
        return {
            "rule_id": "command_not_found.missing-command-name",
            "status": INSUFFICIENT, "confidence": LOW, "candidates": [],
            "supporting": list(base),
            "missing": [
                "触发失败的具体命令名（证据未给出 CategoryInfo 目标，命令串也不可用）",
                "该命令是否可被解析（需只读检查：命令存在性 / PATH 内容）",
            ],
        }

    cands = [
        Candidate("该命令未安装（可执行文件不在系统中）", tuple(base)),
        Candidate("命令已安装但不在当前 PATH 中（宿主进程的 PATH 与交互式终端可能不同）", tuple(base)),
        Candidate("命令名拼写错误，或依赖 shell 别名/函数（非交互 shell 不加载别名）", tuple(base)),
    ]
    confidence = HIGH if _present(entity) else MEDIUM
    missing = [
        f"命令 {cmd} 是否存在（需只读检查）",
        "当前进程可见的 PATH 内容",
        "该命令由哪个包管理器/安装方式提供（若已安装）",
    ]
    return {
        "rule_id": "command_not_found.command-missing",
        "status": DIAGNOSED, "confidence": confidence, "candidates": cands,
        "supporting": list(base), "missing": missing,
    }


# ---------------------------------------------------------------------------
# 规则：path_not_found（PATH / ITEM / FILE）
# ---------------------------------------------------------------------------

def _rule_path_not_found(ev, inf, ctx, exp, history_count):
    ft = inf.get("failure_type")
    entity = inf.get("key_entity")
    cmd = ev.get("command")
    base = [f"failure_type={ft}"]
    if _present(entity):
        base.append(f"path={entity}")
    if _present(cmd):
        base.append(f"command={cmd}")
    if _present(ctx.get("cwd")):
        base.append(f"cwd={ctx.get('cwd')}")

    if not _present(entity) and not _present(cmd):
        return {
            "rule_id": "path_not_found.missing-path",
            "status": INSUFFICIENT, "confidence": LOW, "candidates": [],
            "supporting": [f"failure_type={ft}"],
            "missing": [
                "触发失败的目标路径（证据既无 CategoryInfo 目标，也无可用命令串）",
                "当前工作目录（context 未提供）",
            ],
        }

    cands = [
        Candidate("目标路径确实不存在（文件/目录尚未创建，或已被移动、删除）", tuple(base)),
        Candidate("相对路径的基准目录不对（命令运行时的工作目录与预期不同）", tuple(base)),
        Candidate("路径格式问题：分隔符 / 引号 / 大小写（跨平台脚本与含空格路径常见）", tuple(base)),
    ]
    if _present(cmd) and any(t in str(cmd) for t in ("$", "%", "*")):
        cands.append(Candidate(
            "路径中的变量或通配符被展开成了非预期值（shell 展开与环境不同）", tuple(base)))

    if _present(entity):
        confidence = HIGH
    elif _present(cmd):
        confidence = MEDIUM
    else:
        confidence = LOW

    missing = [
        "目标路径的实际存在性（需只读检查：目录内容 / 逐级父目录）",
        "命令执行时的实际工作目录（context 提供 %s）" % (ctx.get("cwd") or "未知"),
        "路径是否含变量、引号或空格（需看原始命令串）",
    ]
    return {
        "rule_id": "path_not_found.path-missing",
        "status": DIAGNOSED, "confidence": confidence, "candidates": cands,
        "supporting": list(base), "missing": missing,
    }


# ---------------------------------------------------------------------------
# 规则：port_occupied
# ---------------------------------------------------------------------------

def _rule_port_occupied(ev, inf, ctx, exp, history_count):
    port = inf.get("key_entity")
    base = ["failure_type=PORT_IN_USE"]
    if _present(port):
        base.append(f"port={port}")

    cands = [
        Candidate("该端口已被一个仍在运行的进程占用（例如上一次启动的服务未退出）", tuple(base)),
        Candidate("多个服务/配置声明了同一端口（配置侧冲突）", tuple(base)),
        Candidate("端口被无关进程占用（系统保留端口段或第三方服务）", tuple(base)),
    ]
    confidence = HIGH if _present(port) else LOW
    status = DIAGNOSED if _present(port) else AMBIGUOUS
    missing = [
        "实际占用的端口号与监听它的进程（需只读检查监听列表）",
        "服务自身配置里声明的端口",
        "是否存在上次残留的服务进程",
    ]
    return {
        "rule_id": "port_occupied.listener-conflict",
        "status": status, "confidence": confidence, "candidates": cands,
        "supporting": list(base), "missing": missing,
    }


# ---------------------------------------------------------------------------
# 未实现类别 / 无规则
# ---------------------------------------------------------------------------

def _rule_unimplemented(category, ev, inf):
    """其余 4 类（version_conflict / env_config / permission / git_state）不硬猜。"""
    ft = inf.get("failure_type")
    structural = _structural_support(ev)
    missing_rule = "该类别（%s）的诊断规则尚未实现（5C 只覆盖 %s）" % (
        category, " / ".join(IMPLEMENTED_CATEGORIES))
    if structural:
        # 失败性质已知（异常类/错误码/Git 原始错误），差的是规则与更多事实
        return {
            "rule_id": "unimplemented.structural-evidence",
            "status": INSUFFICIENT, "confidence": LOW, "candidates": [],
            "supporting": [f"failure_type={ft}", *structural],
            "missing": [
                missing_rule,
                "该类别所需的补充事实（当前无规则采集，需人工/后续阶段补充）",
            ],
        }
    return {
        "rule_id": "unimplemented.text-only",
        "status": UNSUPPORTED, "confidence": LOW, "candidates": [],
        "supporting": [f"failure_type={ft}", "rule=%s" % (inf.get("rule") or "?")],
        "missing": [
            missing_rule,
            "结构化证据（异常类 / 错误码 / Git 原始错误）：当前仅由文本模式命中",
        ],
    }


def _rule_not_failure(evidence, inf):
    return {
        "rule_id": "unsupported.not-a-failure",
        "status": UNSUPPORTED, "confidence": LOW, "candidates": [],
        "supporting": [f"rule={inf.get('rule') or 'no_stable_signal'}"],
        "missing": ["稳定的失败标识（异常类 / FQID / 错误码 / 文本模式）"],
    }


def _rule_unknown_type(evidence, inf):
    return {
        "rule_id": "unsupported.unknown-failure-type",
        "status": UNSUPPORTED, "confidence": LOW, "candidates": [],
        "supporting": [f"failure_type={inf.get('failure_type')}", *_structural_support(evidence)],
        "missing": [
            "该 failure_type 的类别映射（不在 core.experience.TYPE_TO_CATEGORY 已知集合中）",
            "该类别所需的诊断规则",
        ],
    }


_RULES = {
    "command_not_found": _rule_command_not_found,
    "path_not_found": _rule_path_not_found,
    "dependency": _rule_dependency,
    "port_occupied": _rule_port_occupied,
}


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------

def diagnose(inference, context=None, experience=None, history=None):
    """把一次失败推断 + 上下文 + 经验/历史 → 结构化诊断（纯函数，无 I/O）。

    inference : analyze() 的完整结果（{evidence, inference}）或仅 inference 子字典
    context   : core.context.collect_context 的结果（可为 None；字段缺失不影响）
    experience: 命中的经验条目（core.experience / Store 提供；可为 None）
    history   : 该指纹的历史记录（failures 表的一行；可为 None）
    """
    evidence, inf = _split(inference)
    ctx = context if isinstance(context, dict) else {}
    exp = experience if isinstance(experience, dict) else None
    hist = history if isinstance(history, dict) else None

    raw_ft = inf.get("failure_type")
    failure_type = raw_ft if isinstance(raw_ft, str) and raw_ft else None
    raw_fp = inf.get("fingerprint")
    fingerprint = raw_fp if isinstance(raw_fp, str) and raw_fp else None
    category = TYPE_TO_CATEGORY.get(failure_type) if failure_type else None
    is_failure = bool(inf.get("is_failure"))

    history_count = 0
    if hist is not None:
        try:
            history_count = int(hist.get("count") or 0)
        except (TypeError, ValueError):
            history_count = 0

    experience_id = exp.get("id") if exp is not None else None
    observed = _observations(evidence, inf, ctx)

    # ---- 分派 ----
    if not is_failure:
        outcome = _rule_not_failure(evidence, inf)
    elif category is None:
        outcome = _rule_unknown_type(evidence, inf)
    elif category in _RULES:
        outcome = _RULES[category](evidence, inf, ctx, exp, history_count)
    else:
        outcome = _rule_unimplemented(category, evidence, inf)

    # ---- 历史 / 经验只作为"支持性事实"，绝不改变候选与置信度 ----
    extra = []
    if history_count >= 1:
        extra.append(f"history: 该指纹此前出现 {history_count} 次")
    elif hist is not None:
        extra.append("history: 该指纹首次出现（无历史可比）")
    if experience_id:
        extra.append(f"experience: 命中条目 {experience_id}")

    return _build(
        fingerprint=fingerprint,
        failure_type=failure_type,
        category=category,
        status=outcome["status"],
        confidence=outcome["confidence"],
        observed=observed,
        candidates=outcome["candidates"],
        supporting=list(outcome["supporting"]) + extra,
        missing=outcome["missing"],
        experience_id=experience_id,
        history_count=history_count,
        rule_id=outcome["rule_id"],
    )
