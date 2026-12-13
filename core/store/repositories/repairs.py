"""repairs 仓储：repair_attempts / repair_results 表的最低限度读写。

Step 5A 建表；Step 5H-R2 起，`repair_attempts` 兼作**确认闸的持久层**（见下）。

确认请求为什么复用 `repair_attempts`
------------------------------------
Step 5A 建这两张表就是为了给"修复尝试"留位（冻结决策 #21/#22：**只建表占位，禁止提前实现
Auto-Fix**）。Step 5H-R2 落地确认闸时它正好够用，且**无需改 schema**：

    列           承载
    id           → request_id（`req-<id>`，落库后生成，稳定且无随机）
    created_at   → 超时判定基准
    session_id   → 来源会话（审计）
    fingerprint  → 触发这次修复的失败指纹（审计）
    strategy     → `plan_id` —— 5E 的 plan_id 本就是**幂等键**（冻结决策 #54：
                   "plan_id 不含时间/history → 作 Executor 幂等键"），
                   借它做"同一计划不重复开单"的精确匹配
    status       → pending / approved / rejected / expired（列是纯 TEXT、无 CHECK，装得下）
    notes        → `core.confirmation` 的 blob（版本 + plan_id + plan 快照 + 溯源 id）

**status 与 `finish_attempt` 的 `finished` 不混用**：确认闸只用
`core.confirmation.STATUSES` 四个值；执行结果写进 `repair_results`，
`repair_attempts.status` 保持 `approved` —— "它被批准过"是事实，不该被执行结果改写。
"""

import json

from core import confirmation as confirmation_mod  # 只读复用状态模型（同 experiences.py 复用 core.experience）
from ..errors import StoreError


class RepairRepo:
    def __init__(self, conn):
        self.conn = conn

    # ------------------------------------------------------------------
    # Step 5A：原始"修复尝试"接口（保持原样，未改动）
    # ------------------------------------------------------------------

    def add_attempt(self, fingerprint=None, session_id=None, strategy=None, notes=None,
                    created_at=None, status="pending"):
        if not created_at:
            import datetime
            created_at = datetime.datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
        with self.conn:
            cur = self.conn.execute(
                "INSERT INTO repair_attempts (created_at, session_id, fingerprint, strategy, status, notes) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (created_at, session_id, fingerprint, strategy, status, notes),
            )
            return cur.lastrowid

    def finish_attempt(self, attempt_id, outcome, verified_at=None, detail=None):
        row = self.conn.execute(
            "SELECT id FROM repair_attempts WHERE id = ?", (attempt_id,)
        ).fetchone()
        if row is None:
            raise StoreError(404, f"未找到 repair attempt: {attempt_id}")
        with self.conn:
            self.conn.execute("UPDATE repair_attempts SET status = 'finished' WHERE id = ?",
                              (attempt_id,))
            self.conn.execute(
                "INSERT INTO repair_results (attempt_id, outcome, verified_at, detail) "
                "VALUES (?, ?, ?, ?)",
                (attempt_id, outcome, verified_at,
                 json.dumps(detail, ensure_ascii=False, default=str) if detail is not None else None),
            )
        return attempt_id

    def attempts(self):
        cur = self.conn.execute("SELECT * FROM repair_attempts ORDER BY id")
        return [dict(r) for r in cur.fetchall()]

    def results(self, attempt_id=None):
        if attempt_id is None:
            cur = self.conn.execute("SELECT * FROM repair_results ORDER BY id")
        else:
            cur = self.conn.execute("SELECT * FROM repair_results WHERE attempt_id = ? ORDER BY id",
                                    (attempt_id,))
        return [dict(r) for r in cur.fetchall()]

    # ------------------------------------------------------------------
    # Step 5H-R2：确认请求（复用 repair_attempts，未改 schema）
    # ------------------------------------------------------------------

    def _row_to_confirmation_ex(self, row):
        """行 → `(确认请求 | None, 结论码)`。

        行不存在 → `NOT_FOUND`；行在但记录非法 → `MALFORMED`（结构坏）或
        `UNKNOWN_STATUS`（`status` 不在值域内）。**判定不变**：非 `OK` 一律不可执行。
        见 `core.confirmation.from_blob_ex` 的 docstring。
        """
        if row is None:
            return None, confirmation_mod.CODE_NOT_FOUND
        return confirmation_mod.from_blob_ex(row["notes"], row["id"], row["created_at"],
                                             row["status"], row["session_id"])

    def _row_to_confirmation(self, row):
        """行 → `ConfirmationRequest`；结构非法 → None（**不猜、不补默认值**）。"""
        return self._row_to_confirmation_ex(row)[0]

    def get_confirmation_ex(self, request_id):
        """带**诊断原因**的单条读取（`get_confirmation` 的严格版，只读、无副作用）。

        与 `get_confirmation` 的唯一区别是返回值多了结论码；两者共用同一套校验，
        因此不会出现"一个说合法、一个说非法"的分叉。
        """
        row_id = confirmation_mod.row_id_of(request_id)
        if row_id is None:
            return None, confirmation_mod.CODE_NOT_FOUND
        row = self.conn.execute("SELECT * FROM repair_attempts WHERE id = ?", (row_id,)).fetchone()
        return self._row_to_confirmation_ex(row)

    def create_confirmation(self, request):
        """把一条 PENDING 确认请求落库，返回 `request_id`（`req-<行号>`）。

        调用方应先查 `find_open_confirmation(plan_id)` 做幂等去重 —— 本方法**不去重**，
        因为"同计划重复开单"是否允许属于策略，不属于存储。
        但"先查后建"是跨进程读-改-写（两个并发 Hook 可同时读到"没有 open 单"），
        所以 schema v3 的部分唯一索引（每 plan 至多一条 open）在这里兜底：
        INSERT 撞 IntegrityError → 复用先到者的请求，语义与调用方先查到的结果一致。
        """
        if request is None or not request.repair_plan_id:
            raise StoreError(400, "确认请求必须携带 repair_plan_id")
        import sqlite3
        try:
            with self.conn:
                cur = self.conn.execute(
                    "INSERT INTO repair_attempts "
                    "(created_at, session_id, fingerprint, strategy, status, notes) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (request.created_at or None, request.session_id, request.fingerprint,
                     request.repair_plan_id, confirmation_mod.STATUS_PENDING,
                     request.to_blob_text()),
                )
                row_id = cur.lastrowid
        except sqlite3.IntegrityError:
            existing = self.find_open_confirmation(request.repair_plan_id)
            if existing is not None:
                return existing.request_id
            raise
        return confirmation_mod.request_id_for(row_id)

    def get_confirmation(self, request_id):
        row_id = confirmation_mod.row_id_of(request_id)
        if row_id is None:
            return None
        row = self.conn.execute("SELECT * FROM repair_attempts WHERE id = ?", (row_id,)).fetchone()
        return self._row_to_confirmation(row)

    def find_open_confirmation(self, repair_plan_id):
        """同一计划是否已有"还占着位"的请求（PENDING 或 APPROVED）。

        用来避免每次失败事件都重新开一张单 —— `plan_id` 不含时间/history，
        同一个失败重复发生时它会**逐字相同**（这正是它作为幂等键的用途）。
        """
        if not repair_plan_id:
            return None
        row = self.conn.execute(
            "SELECT * FROM repair_attempts WHERE strategy = ? AND status IN (?, ?) "
            "ORDER BY id DESC LIMIT 1",
            (repair_plan_id, confirmation_mod.STATUS_PENDING, confirmation_mod.STATUS_APPROVED),
        ).fetchone()
        return self._row_to_confirmation(row)

    def confirmations(self, limit=None):
        """按 id 倒序列出确认请求；无法解析的行**跳过**（不静默当成正常请求）。"""
        sql = "SELECT * FROM repair_attempts ORDER BY id DESC"
        if isinstance(limit, int) and limit > 0:
            sql += " LIMIT %d" % limit
        out = []
        for row in self.conn.execute(sql).fetchall():
            req = self._row_to_confirmation(row)
            if req is not None:
                out.append(req)
        return out

    def set_confirmation_status(self, request_id, status):
        """状态转移（**只写列，不做判定** —— 合法性由 `core.confirmation` 决定）。

        非法状态值 / 找不到请求 → `StoreError`（fail-closed，绝不静默忽略）。
        """
        if status not in confirmation_mod.STATUSES:
            raise StoreError(400, f"非法确认状态: {status!r}")
        row_id = confirmation_mod.row_id_of(request_id)
        if row_id is None:
            raise StoreError(404, f"非法 request_id: {request_id!r}")
        row = self.conn.execute("SELECT * FROM repair_attempts WHERE id = ?", (row_id,)).fetchone()
        req = self._row_to_confirmation(row)
        if req is None:
            raise StoreError(404, f"未找到确认请求: {request_id}")
        with self.conn:
            self.conn.execute("UPDATE repair_attempts SET status = ? WHERE id = ?",
                              (status, row_id))
        return confirmation_mod.with_status(req, status)

    def sweep_expired(self, now=None, ttl=None):
        """把已超时的 PENDING **如实落成** EXPIRED，返回改动条数。

        纯记账：`core.confirmation.expire()` 只会收紧、绝不会把状态变活，
        因此本方法不会让任何请求"重新变得可执行"。
        """
        ttl = confirmation_mod.DEFAULT_TTL_SECONDS if ttl is None else ttl
        changed = 0
        for req in self.confirmations():
            if req.status != confirmation_mod.STATUS_PENDING:
                continue
            new_req, code = confirmation_mod.expire(req, now=now, ttl=ttl)
            if new_req is not None and code == confirmation_mod.CODE_OK:
                row_id = confirmation_mod.row_id_of(req.request_id)
                with self.conn:
                    self.conn.execute("UPDATE repair_attempts SET status = ? WHERE id = ?",
                                      (confirmation_mod.STATUS_EXPIRED, row_id))
                changed += 1
        return changed

    def add_result(self, request_id, outcome, detail=None, verified_at=None):
        """把一次执行/验证的结果写进 `repair_results`（不改 `repair_attempts.status`）。"""
        row_id = confirmation_mod.row_id_of(request_id)
        if row_id is None:
            raise StoreError(404, f"非法 request_id: {request_id!r}")
        with self.conn:
            cur = self.conn.execute(
                "INSERT INTO repair_results (attempt_id, outcome, verified_at, detail) "
                "VALUES (?, ?, ?, ?)",
                (row_id, outcome, verified_at or confirmation_mod.now_iso(),
                 json.dumps(detail, ensure_ascii=False, default=str) if detail is not None else None),
            )
            return cur.lastrowid

    def results_of(self, request_id):
        row_id = confirmation_mod.row_id_of(request_id)
        if row_id is None:
            return []
        return self.results(row_id)

    # ------------------------------------------------------------------
    # Milestone 2：把一条已完成的修复还原成"可学习的记录"
    # ------------------------------------------------------------------

    def learning_record(self, request_id):
        """把一条修复记录还原成 `core.experience_builder` 需要的输入（**只读，不判断该不该学**）。

        数据全部来自**已经发生并被验证过的事实**，不做任何推断：
          - 结局 / 时间 ← `repair_results` 最后一行
          - category / action / target / preconditions / verification ← `repair_attempts.notes` 里的 **plan 快照**
          - failure_type ← `repair_attempts.fingerprint` 的首段（形如 `PYTHON_DEP|requests`）

        `failure_type` 只进记录与审计，**不会被写进 experiences**（该表没有这一列，
        且 `validate_experience` 明确拒绝额外字段；matcher 只需要 category）。

        记录读不出来（无请求 / blob 非法 / 无计划）→ 返回 None，由调用方判 NO_RECORD。
        """
        row_id = confirmation_mod.row_id_of(request_id)
        if row_id is None:
            return None
        row = self.conn.execute("SELECT * FROM repair_attempts WHERE id = ?", (row_id,)).fetchone()
        req = self._row_to_confirmation(row)
        if req is None or not req.has_plan:
            return None

        plan = req.plan
        results = self.results(row_id)
        last = results[-1] if results else {}

        target = plan.get("target") if isinstance(plan.get("target"), dict) else {}
        actions = plan.get("actions") or []
        first_action = actions[0] if actions and isinstance(actions[0], dict) else {}
        verification = plan.get("verification") if isinstance(plan.get("verification"), dict) else {}

        preconditions = []
        for p in plan.get("preconditions") or ():
            s = p.get("statement") if isinstance(p, dict) else None
            if isinstance(s, str) and s.strip():
                preconditions.append(s.strip())

        fp = row["fingerprint"]
        failure_type = fp.split("|", 1)[0] if isinstance(fp, str) and "|" in fp else None

        return {
            "request_id": req.request_id,
            "plan_id": req.repair_plan_id,
            "outcome": last.get("outcome"),
            "verified_at": last.get("verified_at"),
            "category": plan.get("category"),
            "action_kind": first_action.get("kind"),
            "ecosystem": target.get("ecosystem"),
            "target_name": target.get("name"),
            "verification_kind": verification.get("kind"),
            "verification_target": verification.get("target"),
            "preconditions": preconditions,
            "plan": plan,
            "failure_type": failure_type,
            "fingerprint": fp,
            "diagnosis_id": req.diagnosis_id,
            "experience_id": req.experience_id,
            "session_id": req.session_id,
        }
