"""确认闸的状态模型（V0.1 Step 5H-R2）——**纯函数，无 I/O**。

本模块只回答一个问题：**"一份等人确认的 AUTO_FIX 计划，现在处于什么状态？能不能被放行？"**
它不读写数据库、不调用 Executor、不读写文件；持久化归接线层（同 5F §10.3 / 5G §8 / 5H 的同款纪律）。

为什么需要它
------------
5D 可以产出 `AUTO_FIX`，5E 可以产出 `READY` 计划，但 **`READY ≠ CONFIRMED`**：
执行一份会自动改环境的计划，必须有人**显式**点头。Hook 进程是"每次事件启动一次、读完 stdin 就退出"
的短命进程，**没有能力"等待"** —— 所以"等待"这件事只能表达为：

  Hook 生成一条 **PENDING** 确认请求（落库）→ 进程退出 → 请求一直躺在那儿，
  直到**人**通过本地 CLI 把它改成 APPROVED / REJECTED。

换句话说：本模块保证的是**状态机的正确性**（谁可以变成什么），
而"人真的点过头"这件事由 CLI 的调用行为表达（详见 `confirm.py`）。

状态与转移（严格，fail-closed）
------------------------------
    PENDING ──approve──→ APPROVED      （只有 PENDING 可以被裁决）
    PENDING ──reject───→ REJECTED
    PENDING ──超时──────→ EXPIRED      （惰性判定：`effective_status()`，不依赖后台任务）
    APPROVED / REJECTED / EXPIRED ──→ 终态，**不可再被任何动作改变**

不允许的转移一律返回 `(None, code)`，**绝不"顺手"放宽**：

  - 已 APPROVED 的请求**不能再被 reject** —— 否则"批准后又撤回"会与"已执行"产生竞态；
  - 已 REJECTED / EXPIRED 的**不能被执行** —— 拒绝必须是终局；
  - 超时的 PENDING **不能被批准** —— 陈旧授权的风险高于"重新提一次"的成本。

本模块**不做权限系统**：没有用户、角色、令牌、签名。V0.1 的信任边界是"能在这台机器上跑本地 CLI 的人"，
与 Resolution 既有的信任模型（`serve.py` 只绑 127.0.0.1 + 写操作要管理头）一致。
"""

import datetime
import json
from dataclasses import dataclass, replace

# ---------------------------------------------------------------------------
# 版本与常量
# ---------------------------------------------------------------------------

#: 状态模型版本。落入 blob，供将来迁移时区分口径（**不是** 5D 的 policy version）。
CONFIRMATION_VERSION = "5H-R2-v1"

STATUS_PENDING = "pending"
STATUS_APPROVED = "approved"
STATUS_REJECTED = "rejected"
STATUS_EXPIRED = "expired"
STATUSES = (STATUS_PENDING, STATUS_APPROVED, STATUS_REJECTED, STATUS_EXPIRED)

#: 只有这个状态可以被裁决（approve / reject）。
DECIDABLE_STATUSES = (STATUS_PENDING,)

#: 只有这个状态可以被执行（approve 之后）。
RUNNABLE_STATUSES = (STATUS_APPROVED,)

#: 默认有效期：1 小时。陈旧的"我可以修"比"重新提一次"危险得多，所以给得偏短。
DEFAULT_TTL_SECONDS = 3600
TTL_MIN_SECONDS = 60
TTL_MAX_SECONDS = 7 * 24 * 3600

REQUEST_ID_PREFIX = "req-"

# 结论码（固定模板，不含任何 raw 内容）
CODE_OK = "OK"
CODE_NOT_FOUND = "NOT_FOUND"
CODE_NOT_PENDING = "NOT_PENDING"
CODE_NOT_APPROVED = "NOT_APPROVED"
CODE_EXPIRED = "EXPIRED"
CODE_UNKNOWN_STATUS = "UNKNOWN_STATUS"
CODE_MALFORMED = "MALFORMED"
CODE_UNKNOWN_PLAN = "UNKNOWN_PLAN"
CODE_BAD_TTL = "BAD_TTL"
CODES = (CODE_OK, CODE_NOT_FOUND, CODE_NOT_PENDING, CODE_NOT_APPROVED, CODE_EXPIRED,
         CODE_UNKNOWN_STATUS, CODE_MALFORMED, CODE_UNKNOWN_PLAN, CODE_BAD_TTL)

# 结论码 → 给人看的一句话（固定模板；写进 CLI 输出与审计日志）
NOTE_TEMPLATES = {
    CODE_OK: "确认请求状态已更新。",
    CODE_NOT_FOUND: "没有这条确认请求。",
    CODE_NOT_PENDING: "该请求不是 PENDING（已被裁决过），不再接受 approve / reject。",
    CODE_NOT_APPROVED: "该请求未获批准，拒绝执行。",
    CODE_EXPIRED: "该请求已过期（超过有效期），拒绝执行；如需修复请重新触发一次失败事件。",
    CODE_UNKNOWN_STATUS: "请求状态不在值域内，拒绝处理。",
    CODE_MALFORMED: "请求记录结构非法（缺字段 / JSON 不可解析），拒绝处理。",
    CODE_UNKNOWN_PLAN: "请求里没有可执行的计划（plan 缺失或为空），拒绝执行。",
    CODE_BAD_TTL: "有效期取值越界，拒绝处理。",
}

#: 生成 PENDING 请求时的固定理由文案。
REASON_AUTO_FIX_PLAN_READY = (
    "5D 判定为 AUTO_FIX 且 5E 已产出 READY 计划：执行前需要人工确认（READY ≠ CONFIRMED）。"
)


# ---------------------------------------------------------------------------
# 时间工具（只读，不写任何东西）
# ---------------------------------------------------------------------------

def now_iso():
    """当前时间（秒精度，与本仓库既有时间戳格式一致）。"""
    return datetime.datetime.now().strftime("%Y-%m-%dT%H:%M:%S")


def _parse_iso(text):
    """解析本仓库的时间戳；无法解析返回 None（调用方按 fail-closed 处理）。"""
    if not isinstance(text, str) or not text.strip():
        return None
    s = text.strip().replace("Z", "")
    for fmt in ("%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def ttl_ok(ttl):
    return isinstance(ttl, int) and not isinstance(ttl, bool) and TTL_MIN_SECONDS <= ttl <= TTL_MAX_SECONDS


def is_expired(created_at, now=None, ttl=DEFAULT_TTL_SECONDS):
    """`created_at` 是否已超出有效期。

    **时间戳不可解析时返回 True**（fail-closed）：宁可要求重新提一次，
    也不放行一条"不知道是什么时候提的"授权。
    """
    if not ttl_ok(ttl):
        return True
    created = _parse_iso(created_at)
    if created is None:
        return True
    current = _parse_iso(now) if now is not None else datetime.datetime.now()
    if current is None:
        return True
    return (current - created).total_seconds() > ttl


# ---------------------------------------------------------------------------
# 状态对象
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ConfirmationRequest:
    """一条"等人确认的 AUTO_FIX 计划"。只读（frozen），任何转移都返回新对象。

    request_id      : `req-<行号>`，由接线层在落库后用行号生成（稳定、可打印、无随机）
    repair_plan_id  : 5E 的 `plan_id`（**幂等键**：同一计划不会重复开单）
    experience_id   : 决策所依据的经验（审计：是谁的 policy 授权了这次修复）
    reason          : 固定模板文案（见 `REASON_*`）
    created_at      : 生成时间（超时判定的基准）
    status          : STATUSES 之一
    plan            : **5E 计划的原始快照**（dict）。批准后执行的就是它 ——
                      5F 会对自己拿到的计划**重新做全套 fail-closed 校验**（G1–G13），
                      所以这里即使被篡改也不会变成越权执行，只会被 5F 拒绝。
    """

    request_id: str
    repair_plan_id: str
    experience_id: object = None
    reason: str = ""
    created_at: str = ""
    status: str = STATUS_PENDING
    plan: object = None
    decision_id: object = None
    diagnosis_id: object = None
    session_id: object = None
    fingerprint: object = None

    # ---- 只读派生 ----
    @property
    def is_pending(self):
        return self.status == STATUS_PENDING

    @property
    def is_approved(self):
        return self.status == STATUS_APPROVED

    @property
    def is_rejected(self):
        return self.status == STATUS_REJECTED

    @property
    def is_expired(self):
        return self.status == STATUS_EXPIRED

    @property
    def is_terminal(self):
        """终态：不再接受任何动作。"""
        return self.status in (STATUS_APPROVED, STATUS_REJECTED, STATUS_EXPIRED)

    @property
    def is_open(self):
        """"还占着位"：PENDING 或 APPROVED（用于创建请求时的幂等去重）。"""
        return self.status in (STATUS_PENDING, STATUS_APPROVED)

    @property
    def has_plan(self):
        return isinstance(self.plan, dict) and bool(self.plan)

    def effective_status(self, now=None, ttl=DEFAULT_TTL_SECONDS):
        """把"超时"如实算出来（惰性判定，不依赖后台清扫任务）。"""
        if self.status == STATUS_PENDING and is_expired(self.created_at, now, ttl):
            return STATUS_EXPIRED
        return self.status

    @property
    def note(self):
        return NOTE_TEMPLATES.get(CODE_OK, "")

    def to_dict(self, now=None, ttl=DEFAULT_TTL_SECONDS):
        """给人看 / 给日志看的投影（**不含** plan 正文，避免日志里塞几百行 JSON）。"""
        return {
            "request_id": self.request_id,
            "repair_plan_id": self.repair_plan_id,
            "experience_id": self.experience_id,
            "reason": self.reason,
            "created_at": self.created_at,
            "status": self.status,
            "effective_status": self.effective_status(now, ttl),
            "has_plan": self.has_plan,
            "decision_id": self.decision_id,
            "diagnosis_id": self.diagnosis_id,
            "session_id": self.session_id,
        }

    # ---- 序列化（blob 进 repair_attempts.notes）----
    def to_blob(self):
        return {
            "v": CONFIRMATION_VERSION,
            "repair_plan_id": self.repair_plan_id,
            "experience_id": self.experience_id,
            "reason": self.reason,
            "plan": self.plan,
            "decision_id": self.decision_id,
            "diagnosis_id": self.diagnosis_id,
            "fingerprint": self.fingerprint,
        }

    def to_blob_text(self):
        return json.dumps(self.to_blob(), ensure_ascii=False, default=str)


#: blob 允许出现的**全部**键（多出任何一个 → 视为篡改）。
BLOB_ALLOWED_KEYS = ("v", "repair_plan_id", "experience_id", "reason", "plan",
                     "decision_id", "diagnosis_id", "fingerprint")

#: 其中**必须**存在的键（缺任意一个 → 记录非法，fail-closed）。
BLOB_REQUIRED_KEYS = ("v", "repair_plan_id", "reason", "plan")


def request_id_for(row_id):
    return "%s%s" % (REQUEST_ID_PREFIX, row_id)


def row_id_of(request_id):
    """`req-12` → 12；非法返回 None（调用方按 NOT_FOUND 处理）。"""
    if not isinstance(request_id, str) or not request_id.startswith(REQUEST_ID_PREFIX):
        return None
    tail = request_id[len(REQUEST_ID_PREFIX):]
    return int(tail) if tail.isdigit() else None


def from_blob_ex(blob_text, row_id, created_at, status, session_id=None):
    """DB 行 → `(ConfirmationRequest | None, 结论码)`。

    与 `from_blob` 是**同一套校验**（同一处实现，不分叉），区别只在于把
    "为什么这不是一份可用的确认请求"如实报出来 —— 三种**不同的事实**：

        CODE_OK               记录合法
        CODE_MALFORMED        记录结构非法（空 / 不可解析 / 缺键 / 多未知键 /
                              版本不符 / repair_plan_id 不合法 / plan 不是非空 dict）
        CODE_UNKNOWN_STATUS   **记录结构可读，但 `status` 不在 `STATUSES` 值域内**

    最后一种是"库被外部改坏"，与被判成 `MALFORMED` 的"记录本身是坏数据"、
    以及调用方另一层的"根本没有这条请求（NOT_FOUND）"**不是同一件事**；
    混在一个 `None` 里会让排障方向被带偏（V0.1 Freeze Audit · P1-1）。

    ★ **判定完全不变**：三种情形都返回 `None` 请求对象 ⇒ 一律不可执行（fail-closed）。
      本函数只是把"原因"补上，不新增任何放行路径。

    `plan` 必须是 dict：5E 的计划是结构化对象，这里放行一个字符串或列表
    只会把错误推迟到 5F（而 5F 会拒），不如现在就判非法。
    """
    if not isinstance(blob_text, str) or not blob_text.strip():
        return None, CODE_MALFORMED
    try:
        blob = json.loads(blob_text)
    except (ValueError, TypeError):
        return None, CODE_MALFORMED
    if not isinstance(blob, dict):
        return None, CODE_MALFORMED
    if set(blob) - set(BLOB_ALLOWED_KEYS):
        return None, CODE_MALFORMED      # 多出未知键 → 篡改
    if not all(k in blob for k in BLOB_REQUIRED_KEYS):
        return None, CODE_MALFORMED      # 缺键 → 非法
    if blob.get("v") != CONFIRMATION_VERSION:
        return None, CODE_MALFORMED      # 版本不符 → 不猜语义
    if not isinstance(blob.get("repair_plan_id"), str) or not blob["repair_plan_id"]:
        return None, CODE_MALFORMED
    if not isinstance(blob.get("plan"), dict) or not blob["plan"]:
        return None, CODE_MALFORMED
    if status not in STATUSES:
        return None, CODE_UNKNOWN_STATUS  # 记录可读，但状态不在值域内
    return _from_blob_ok(blob, row_id, created_at, status, session_id), CODE_OK


def from_blob(blob_text, row_id, created_at, status, session_id=None):
    """`from_blob_ex` 的旧入口（**行为逐字节不变**：非法一律返回 `None`）。

    保留它是因为既有调用方与测试把它当"合法 / 非法"的布尔判据；
    需要区分**原因**的调用方用 `from_blob_ex`（见其 docstring）。
    """
    return from_blob_ex(blob_text, row_id, created_at, status, session_id)[0]


def _from_blob_ok(blob, row_id, created_at, status, session_id=None):
    """校验已通过时的构造（与校验分离，避免两处复制字段映射）。"""
    return ConfirmationRequest(
        request_id=request_id_for(row_id),
        repair_plan_id=blob["repair_plan_id"],
        experience_id=blob.get("experience_id"),
        reason=blob.get("reason") or "",
        created_at=created_at or "",
        status=status,
        plan=blob["plan"],
        decision_id=blob.get("decision_id"),
        diagnosis_id=blob.get("diagnosis_id"),
        session_id=session_id,
        fingerprint=blob.get("fingerprint"),
    )


# ---------------------------------------------------------------------------
# 生成
# ---------------------------------------------------------------------------

def plan_id_of(plan):
    """从 5E 计划里取 `plan_id`（dict 或 dataclass 均可）；不可读 → None。

    接线层用它做"同一计划不重复开单"的匹配键 —— plan_id 不含时间/history，
    同一个失败重复发生时它逐字相同（冻结决策 #54）。
    """
    pid = _get(plan, "plan_id")
    return pid if isinstance(pid, str) and pid else None


def make_request(plan, decision, *, created_at=None, session_id=None, fingerprint=None):
    """从一份 READY 计划 + 决策，生成 **PENDING** 确认请求（纯函数）。

    返回 `(request, None)` 或 `(None, code)`。计划不可读 / 缺 plan_id → 不开单。
    """
    plan_id = plan_id_of(plan)
    if plan_id is None:
        return None, CODE_UNKNOWN_PLAN
    plan_view = plan if isinstance(plan, dict) else _as_dict(plan)
    if not plan_view:
        return None, CODE_UNKNOWN_PLAN

    dec = decision
    return ConfirmationRequest(
        request_id=None,                       # 落库后由行号补上
        repair_plan_id=plan_id,
        experience_id=_get(dec, "experience_id"),
        reason=REASON_AUTO_FIX_PLAN_READY,
        created_at=created_at or now_iso(),
        status=STATUS_PENDING,
        plan=plan_view,
        decision_id=_get(dec, "decision_id"),
        diagnosis_id=_get(dec, "diagnosis_id"),
        session_id=session_id,
        fingerprint=fingerprint,
    ), None


def with_request_id(req, row_id):
    """落库后用行号补上 `request_id`（生成时还不知道行号）。"""
    return replace(req, request_id=request_id_for(row_id))


def with_status(req, status):
    """只改状态的浅拷贝（**不做合法性判定** —— 调用方必须先用 approve/reject/expire）。

    存储层需要它来把"已判定通过的新状态"写回并返回新对象；
    把判定留给纯函数层，是为了让"谁能变成什么"只有一处定义。
    """
    if status not in STATUSES:
        raise ValueError("非法确认状态: %r" % (status,))
    return replace(req, status=status)


# ---------------------------------------------------------------------------
# 状态转移（纯函数）
# ---------------------------------------------------------------------------

def _decidable(req, now, ttl):
    if req is None:
        return CODE_NOT_FOUND
    if not ttl_ok(ttl):
        return CODE_BAD_TTL
    if req.status not in STATUSES:
        return CODE_UNKNOWN_STATUS
    if req.status == STATUS_PENDING and is_expired(req.created_at, now, ttl):
        return CODE_EXPIRED
    if req.status not in DECIDABLE_STATUSES:
        return CODE_NOT_PENDING
    return CODE_OK


def approve(req, now=None, ttl=DEFAULT_TTL_SECONDS):
    """PENDING → APPROVED。返回 `(新请求, CODE_OK)` 或 `(None, code)`。

    **只改状态，不执行任何东西**；执行是另一步（`runnable()` + 接线层调用 5F）。
    """
    code = _decidable(req, now, ttl)
    if code != CODE_OK:
        return None, code
    return replace(req, status=STATUS_APPROVED), CODE_OK


def reject(req, now=None, ttl=DEFAULT_TTL_SECONDS):
    """PENDING → REJECTED。返回 `(新请求, CODE_OK)` 或 `(None, code)`。"""
    code = _decidable(req, now, ttl)
    if code != CODE_OK:
        return None, code
    return replace(req, status=STATUS_REJECTED), CODE_OK


def expire(req, now=None, ttl=DEFAULT_TTL_SECONDS):
    """把超时的 PENDING **显式**落成 EXPIRED（仅用于让落库状态与事实一致）。

    未超时 / 非 PENDING → `(None, code)`：本函数**只做收紧**，绝不把状态"变活"。
    """
    if req is None:
        return None, CODE_NOT_FOUND
    if not ttl_ok(ttl):
        return None, CODE_BAD_TTL
    if req.status not in STATUSES:
        return None, CODE_UNKNOWN_STATUS
    if req.status != STATUS_PENDING:
        return None, CODE_NOT_PENDING
    if not is_expired(req.created_at, now, ttl):
        return None, CODE_OK
    return replace(req, status=STATUS_EXPIRED), CODE_OK


def runnable(req, now=None, ttl=DEFAULT_TTL_SECONDS):
    """**执行前**的最后一次判定：返回 `(True/False, code)`。

    执行一份计划是不可逆的副作用，所以这里把"能不能执行"的判据集中在**一处**：
      1. 记录可读且状态在值域内；
      2. 状态必须是 APPROVED（PENDING / REJECTED / EXPIRED 一律不许执行）；
      3. 必须带一份非空的计划快照。

    注意：**批准过也会过期** —— APPROVED 不设 TTL（人已经点过头，且执行通常紧随其后），
    但 REJECTED / EXPIRED 是终局，永不被"重新激活"。
    """
    if req is None:
        return False, CODE_NOT_FOUND
    if req.status not in STATUSES:
        return False, CODE_UNKNOWN_STATUS
    if req.status == STATUS_EXPIRED:
        return False, CODE_EXPIRED
    if req.status != STATUS_APPROVED:
        return False, CODE_NOT_APPROVED
    if not req.has_plan:
        return False, CODE_UNKNOWN_PLAN
    return True, CODE_OK


def note(code):
    return NOTE_TEMPLATES.get(code, "")


# ---------------------------------------------------------------------------
# 取值工具（下游结果可能是 dataclass 或 dict）
# ---------------------------------------------------------------------------

def _get(node, name, default=None):
    if node is None:
        return default
    if isinstance(node, dict):
        return node.get(name, default)
    return getattr(node, name, default)


def _as_dict(obj):
    """dataclass / 普通对象 → dict（浅层，只用于把 5E 计划落成 JSON 文本）。"""
    if isinstance(obj, dict):
        return dict(obj)
    import dataclasses
    if dataclasses.is_dataclass(obj):
        return dataclasses.asdict(obj)
    return None
