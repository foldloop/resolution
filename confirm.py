#!/usr/bin/env python3
"""Resolution 确认闸 —— 本地人工确认入口（V0.1 Step 5H-R2）。

这是**唯一**能把一张 PENDING 确认请求变成 "允许执行" 的地方。
它不是一个自动执行器：**必须由人在这台机器上敲命令**。

用法
----
    python confirm.py list [--all] [--limit N]     # 待确认队列（默认只列 PENDING）
    python confirm.py show <request_id>            # 详情（含将执行的动作摘要）
    python confirm.py approve <request_id> [--project-root P] [--python-path PY] [--no-run]
    python confirm.py reject <request_id>
    python confirm.py run <request_id> --project-root P [--python-path PY]

`approve` 默认在批准**之后立刻执行**（这就是"安全允许执行"的路径）；
只批准不执行用 `--no-run`，之后用 `run` 单独执行。

安全定位（本文件的存在理由）
---------------------------
  - **不自动执行**：没有任何守护进程、定时任务或后台线程；不批准就永远不执行。
  - **不扩大 Executor 权限**：本文件只负责"把计划与执行环境交给 5F"，
    真正的 argv 由 5F 内部固定映射生成；计划即使被篡改，5F 也会 fail-closed 拒绝
    （实测：改 plan_id / 加未知字段 / 改 action kind → `PLAN_TAMPERED`，**零子进程调用**）。
  - **确认判据唯一**：`core.confirmation.runnable()` 只放行 APPROVED 且带计划的请求；
    PENDING / REJECTED / EXPIRED 一律拒绝执行。
  - **只切状态、不猜语义**：状态转移全部走 `core.confirmation` 的纯函数。
  - **边界**：只用标准库；不监听端口、不联网；不做 Web UI。

数据根仍遵循 `RESOLUTION_ROOT`（默认 = 代码根），与 `hook.py` / `serve.py` 一致。
"""

import argparse
import contextlib
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
CODE_ROOT = HERE
DATA_ROOT = os.environ.get("RESOLUTION_ROOT", CODE_ROOT)
sys.path.insert(0, CODE_ROOT)

from core import confirmation as C  # noqa: E402
from core import experience_builder as E  # noqa: E402  (Milestone 2：成功修复 → 本地经验)
from core import pipeline  # noqa: E402
from core.store import LegacyInputError, ResolutionStore, SchemaVersionError  # noqa: E402

AUDIT_LOG = os.path.join(DATA_ROOT, "runtime", "confirm.log")

EXIT_OK = 0
EXIT_REFUSED = 2        # 请求不存在 / 状态不允许 / 校验未通过 —— 都不执行
EXIT_USAGE = 3          # 参数错误

#: 本文件私有的拒绝码（不属于 `core.confirmation.CODES`）：
#: 请求本身合法且已 APPROVED，但**这份计划已经执行过一次**。
#: 单独命名而不复用 NOT_PENDING / NOT_APPROVED，是为了让审计日志里能区分
#: "没批准" 与 "批准过了但已经用掉了"。
CODE_ALREADY_EXECUTED = "ALREADY_EXECUTED"

#: 另一个进程正在执行这同一份计划（跨进程互斥没抢到锁）。
CODE_ALREADY_RUNNING = "ALREADY_RUNNING"

#: 无法确认这份计划是否已经执行过（终局闸读失败）—— fail-closed 拒绝。
CODE_STATE_UNVERIFIABLE = "EXEC_STATE_UNVERIFIABLE"


# ---------------------------------------------------------------------------
# 输出与审计
# ---------------------------------------------------------------------------

def _out(msg=""):
    sys.stdout.write(msg + "\n")


def _err(msg=""):
    """错误 / 拒绝 / 异常信息一律走 stderr（M7 P1-2 · 修 P2-3）。

    收敛前的现状：`cli.py` 把错误写 stderr，而本文件把它们写 stdout ⇒ 同一类
    "找不到 / 拒绝"在两个入口落不同的流，脚本没法用统一方式捕获。
    约定（与 `cli.py` 一致）：
      - **stdout** = 数据与成功输出（含 `已拒绝：…` 这种"拒绝动作执行成功"的回执）
      - **stderr** = 拒绝 / 找不到 / 数据层不可用 / 用法错误（argparse 本来就走 stderr）
    退出码语义不变（0 / 2 / 3），本项只改落流。
    """
    sys.stderr.write(msg + "\n")


def _audit(obj):
    """把裁决与执行结果写进行为审计日志（只记标识与结论码，不含任何 raw 内容）。"""
    try:
        os.makedirs(os.path.dirname(AUDIT_LOG), exist_ok=True)
        with open(AUDIT_LOG, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps({"at": time.strftime("%Y-%m-%dT%H:%M:%S"), **obj},
                                ensure_ascii=False, default=str) + "\n")
    except Exception:
        pass  # 审计写不进去不应让裁决失败；但状态已经落库，事实不会丢


def _refuse(code, extra=""):
    _err("拒绝：%s %s" % (code, C.note(code)))
    if extra:
        _err("      " + extra)
    _audit({"action": "refuse", "code": code, "detail": extra})
    return EXIT_REFUSED


def _load_request(store, request_id):
    """加载确认请求 → `(req | None, code)`。

    `req is None` 时 `code` 区分**三件不同的事**（V0.1 Freeze Audit · P1-1）：

        NOT_FOUND       没有这条请求（行不存在 / request_id 非法）
        MALFORMED       行在，但记录结构非法（blob 不可解析 / 缺键 / 版本不符…）
        UNKNOWN_STATUS  行在、记录可读，但 `status` 不在值域内（库被外部改坏）

    前一种报 `NOT_FOUND` 是对的；后两种报 `NOT_FOUND` 会把排障方向带偏。
    **判定不变**：三种情形一律拒绝，没有任何一条会因此被执行。
    """
    return store.repairs.get_confirmation_ex(request_id)


def _open_store():
    try:
        return ResolutionStore(DATA_ROOT)
    except SchemaVersionError as e:
        # 版本号不可用（来自更新的程序 / 不是整数）—— 库未必坏，原样报出
        _err(str(e))
        _err("（数据根：%s）" % DATA_ROOT)
        return None
    except LegacyInputError as e:
        # 旧运行时数据文件里有不合规记录 —— 消息已定位到 文件 + 行号 + 原因，
        # 原样报出，不套"数据层不可用"的误导前缀。
        _err(str(e))
        _err("（数据根：%s）" % DATA_ROOT)
        return None
    except Exception as e:
        _err("数据层不可用：%s: %s" % (type(e).__name__, e))
        _err("（数据根：%s）" % DATA_ROOT)
        return None


# ---------------------------------------------------------------------------
# 命令
# ---------------------------------------------------------------------------

def cmd_list(args):
    store = _open_store()
    if store is None:
        return EXIT_REFUSED
    # 惰性超时：先让落库状态与事实一致（只收紧，不会让任何请求变活）
    swept = store.repairs.sweep_expired()
    rows = store.repairs.confirmations(limit=args.limit)
    shown = rows if args.all else [r for r in rows if r.status == C.STATUS_PENDING]
    if not shown:
        _out("没有%s确认请求。（数据根：%s）" % ("" if args.all else "待处理的 ", DATA_ROOT))
        if rows and not args.all:
            _out("（另有 %d 条已裁决/已过期，用 --all 查看）" % len(rows))
        store.close()
        return EXIT_OK
    if swept:
        _out("（已把 %d 条超时请求标为 expired）" % swept)
    _out("%-12s %-10s %-9s %-26s %s" % ("REQUEST", "STATUS", "HAS_PLAN", "PLAN_ID", "CREATED_AT"))
    for r in shown:
        _out("%-12s %-10s %-9s %-26s %s" % (
            r.request_id, r.effective_status(), "yes" if r.has_plan else "no",
            (r.repair_plan_id or "-")[:26], r.created_at))
    _out("")
    _out("批准：python confirm.py approve <request_id> --project-root <项目目录>")
    _out("拒绝：python confirm.py reject  <request_id>")
    store.close()
    return EXIT_OK


def cmd_show(args):
    store = _open_store()
    if store is None:
        return EXIT_REFUSED
    store.repairs.sweep_expired()
    req, code = _load_request(store, args.request_id)
    if req is None:
        store.close()
        return _refuse(code, "request_id=%s" % args.request_id)
    ok, code = C.runnable(req)
    _out(json.dumps({**req.to_dict(), "runnable": ok, "runnable_code": code},
                    ensure_ascii=False, indent=2))
    if req.has_plan:
        plan = req.plan
        _out("")
        _out("将要执行的动作（只读摘要）：")
        _out("  plan_version : %s" % plan.get("plan_version"))
        _out("  category     : %s" % plan.get("category"))
        tgt = plan.get("target") or {}
        _out("  target       : %s / %s（from_declaration=%s）"
             % (tgt.get("ecosystem"), tgt.get("name"), tgt.get("from_declaration")))
        for a in plan.get("actions") or ():
            _out("  action       : %s  intent=%s  requires_confirmation=%s"
                 % (a.get("kind"), a.get("intent"), a.get("requires_confirmation")))
        v = plan.get("verification") or {}
        _out("  verification : %s → %s" % (v.get("kind"), v.get("target")))
        _out("  （argv 不在这里 —— 由 5F 内部固定映射生成；本文件不构造命令串）")
    results = store.repairs.results_of(args.request_id)
    if results:
        _out("")
        _out("执行记录：")
        for r in results:
            _out("  %s  outcome=%s" % (r.get("verified_at"), r.get("outcome")))
    store.close()
    return EXIT_OK


def _decide_and_record(store, req, action):
    """执行 approve / reject 的**纯状态转移**并落库。返回 (新请求, code)。"""
    fn = C.approve if action == "approve" else C.reject
    new_req, code = fn(req)
    if new_req is None:
        # 超时是"事实"，顺手落库，避免每次都要重算
        if code == C.CODE_EXPIRED:
            store.repairs.set_confirmation_status(req.request_id, C.STATUS_EXPIRED)
            _audit({"action": action, "request_id": req.request_id, "code": code,
                    "from": req.status, "to": C.STATUS_EXPIRED})
        else:
            _audit({"action": action, "request_id": req.request_id, "code": code,
                    "from": req.status, "to": None})
        return None, code
    store.repairs.set_confirmation_status(req.request_id, new_req.status)
    _audit({"action": action, "request_id": req.request_id, "code": code,
            "from": req.status, "to": new_req.status, "plan_id": req.repair_plan_id})
    return new_req, code


def cmd_reject(args):
    store = _open_store()
    if store is None:
        return EXIT_REFUSED
    store.repairs.sweep_expired()
    req, code = _load_request(store, args.request_id)
    if req is None:
        store.close()
        return _refuse(code, "request_id=%s" % args.request_id)
    new_req, code = _decide_and_record(store, req, "reject")
    store.close()
    if new_req is None:
        return _refuse(code, "status=%s" % req.status)
    _out("已拒绝：%s（%s → REJECTED）" % (new_req.request_id, req.status))
    _out("不会执行任何修复动作。如需修复，请先解决触发这次失败的原因，再让它重新触发。")
    return EXIT_OK


def cmd_approve(args):
    store = _open_store()
    if store is None:
        return EXIT_REFUSED
    store.repairs.sweep_expired()
    req, code = _load_request(store, args.request_id)
    if req is None:
        store.close()
        return _refuse(code, "request_id=%s" % args.request_id)

    new_req, code = _decide_and_record(store, req, "approve")
    if new_req is None:
        store.close()
        return _refuse(code, "status=%s" % req.status)

    _out("已批准：%s（%s → APPROVED）" % (new_req.request_id, req.status))
    _out("批准者 = 你。这次执行由你授权，Resolution 只按下面这份计划执行。")

    if args.no_run:
        _out("（--no-run：仅批准，不执行。执行请用："
             "python confirm.py run %s --project-root <项目目录>）" % new_req.request_id)
        store.close()
        return EXIT_OK

    if not args.project_root:
        _out("（未提供 --project-root：仅批准，不执行。执行请用："
             "python confirm.py run %s --project-root <项目目录>）" % new_req.request_id)
        store.close()
        return EXIT_OK

    rc = _execute(store, new_req, args.project_root, args.python_path)
    store.close()
    return rc


def cmd_run(args):
    store = _open_store()
    if store is None:
        return EXIT_REFUSED
    store.repairs.sweep_expired()
    req, code = _load_request(store, args.request_id)
    if req is None:
        store.close()
        return _refuse(code, "request_id=%s" % args.request_id)
    ok, code = C.runnable(req)
    if not ok:
        store.close()
        return _refuse(code, "status=%s" % req.status)
    rc = _execute(store, req, args.project_root, args.python_path)
    store.close()
    return rc


# ---------------------------------------------------------------------------
# 执行互斥（跨进程）
# ---------------------------------------------------------------------------

def _lock_path(request_id):
    return os.path.join(DATA_ROOT, "runtime", "exec-%s.lock"
                        % (request_id or "unknown").replace("/", "_").replace("\\", "_"))


@contextlib.contextmanager
def execution_lock(request_id):
    """同一份计划**跨进程**同时只允许一个执行者。yield True = 抢到锁。

    为什么需要它：`_execute` 开头的"已经执行过"检查是**读后写**，两个进程可以
    同时读到"还没有结果"，然后各自执行一次（实测 2 进程并发时约 1/4 概率），
    留下两条结果行 —— 违反"一份计划最多执行一次"。

    为什么用 OS 咨询锁而不是"锁文件 + 存在性判断"：咨询锁由内核在**进程退出时
    自动释放**，因此崩溃/被杀不会留下死锁，也不需要任何清理逻辑。
    锁只覆盖执行这一段（含经验沉淀），粒度到单个 request。
    平台：Windows 走 `msvcrt`，类 Unix 走 `fcntl`；两者都是标准库。
    """
    path = _lock_path(request_id)
    fh = None
    for _ in range(3):
        # 瞬时故障重试：并发下 open() 可能抛 PermissionError（Windows sharing
        # violation / 沙箱拦截）。M6 实测：这里若 fail-open（旧代码直接 yield True），
        # 两进程会**同时**执行同一份计划（9-10 双执行复现：rows=2、双 VERIFIED）。
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            fh = open(path, "a+b")
            break
        except OSError:
            time.sleep(0.05)
    if fh is None:
        # 锁文件打不开 = 无法证明"只有我在执行"。这是**执行闸**，不是普通路径：
        # 宁可拒绝（用户稍后重跑即可），也不能冒双执行的风险 —— fail-closed。
        yield False
        return
    got = False
    try:
        try:
            if os.name == "nt":
                import msvcrt
                fh.seek(0)
                if fh.read(1) == b"":
                    fh.write(b"0")
                    fh.flush()
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            got = True
        except OSError:
            got = False
        yield got
    finally:
        if got:
            try:
                if os.name == "nt":
                    import msvcrt
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        try:
            fh.close()
        except OSError:
            pass


# ---------------------------------------------------------------------------
# 执行（唯一会产生副作用的一段）
# ---------------------------------------------------------------------------

def _learn(store, request_id):
    """Milestone 2：从一次**验证通过**的修复里沉淀一条本地经验。

    只有 `_execute()` 在结论为 VERIFIED 时才会调用它 —— 与指令 Step 3 一致：
    FAILED / REFUSED / REJECTED / PRECONDITION_FAILED 都不产生经验。

    去重完全由**确定性 id** 完成（`core.experience_builder.experience_id_for`：
    同一 category+action+ecosystem 永远算出同一个 id）：
      - 库里没有该 id → 新建
      - 已存在      → 只刷新内容与 `updated_at`（"增加使用信息"），**绝不重复插入**

    返回 `(experience_id|None, code, action)`；`action ∈ {created, refreshed, skipped}`。
    """
    record = store.repairs.learning_record(request_id)
    ok, code = E.should_learn(record)
    if not ok:
        return None, code, "skipped"

    exp, code = E.build_experience(record)
    if exp is None:
        return None, code, "skipped"

    existing = store.experiences.get(exp["id"])
    if existing is None:
        store.experiences.create_local(exp)
        return exp["id"], E.CODE_OK, "created"

    # 已存在等价经验：不重复创建，只刷新（updated_at 由仓储自动更新）
    store.experiences.update_local(exp["id"], {
        "title": exp["title"], "category": exp["category"],
        "common_causes": exp["common_causes"], "checks": exp["checks"], "hints": exp["hints"],
    })
    return exp["id"], E.CODE_OK, "refreshed"


def _execute(store, req, project_root, python_path):
    """把**已批准**请求里的计划交给 5F → 5G。

    这里不重新做任何计划层面的判断：计划的合法性由 5F 的 G1–G13 全部重验
    （本文件只传"计划 + 执行环境"）。

    **一份计划最多执行一次**：`_runnable` 只回答了"这份请求现在准不准执行"，
    它不看历史；而"批准"是一次性的授权，不该被重复兑现。所以在这里加一道
    终局闸 —— 只要 `repair_results` 里已经有本请求的记录（VERIFIED / REFUSED /
    VERIFICATION_FAILED 都算），就不再执行第二次。这条判据放在 `_execute` 而不是
    `cmd_run`，是因为 `approve`（默认批准后立刻执行）也走这里：**唯一入口、唯一判据**。
    """
    ok, code = C.runnable(req)
    if not ok:
        return _refuse(code, "status=%s" % req.status)

    with execution_lock(req.request_id) as got:
        if not got:
            _err("拒绝：%s 另一个进程正在执行这份计划，本进程不重复执行。"
                 % CODE_ALREADY_RUNNING)
            _err("      （跨进程互斥；稍后可用 `confirm show %s` 查看结果）" % req.request_id)
            _audit({"action": "refuse", "code": CODE_ALREADY_RUNNING,
                    "request_id": req.request_id, "plan_id": req.repair_plan_id})
            return EXIT_REFUSED
        return _execute_locked(store, req, project_root, python_path)


def _execute_locked(store, req, project_root, python_path):
    """真正执行 —— **必须**在持有 `execution_lock` 的前提下调用。

    两道闸的顺序是刻意的：
      1. 「已经执行过」——挡住**顺序**重复（同一条命令敲两次）；
      2. 「抢到锁」        ——挡住**并发**重复（两个进程同时通过第 1 步）。
    第 1 步在锁内**再查一次**（double-check）：抢锁期间对手可能已经执行完并写入结果。
    """
    try:
        done = store.repairs.results_of(req.request_id)
    except Exception as e:
        # 终局闸**读失败** = 无法证明"还没执行过"。吞掉异常继续跑（旧行为）等于
        # 在闸上开 fail-open 的洞 —— 与 R18d 同理，fail-closed：拒绝执行。
        _err("拒绝：%s 无法确认这份请求是否已经执行过（%s: %s），为避免重复执行，本进程不执行。"
             % (CODE_STATE_UNVERIFIABLE, type(e).__name__, e))
        _audit({"action": "refuse", "code": CODE_STATE_UNVERIFIABLE,
                "request_id": req.request_id, "plan_id": req.repair_plan_id,
                "detail": "%s: %s" % (type(e).__name__, e)})
        return EXIT_REFUSED
    if done:
        last = done[-1] or {}
        _err("拒绝：%s 这条请求已经执行过了（outcome=%s，%s），不会执行第二次。"
             % (CODE_ALREADY_EXECUTED, last.get("outcome"), last.get("verified_at")))
        _err("      一次批准只兑现一次；如需再次修复，请先解决触发它的原因，"
             "再让失败重新触发一次（会开出新的请求）。")
        _audit({"action": "refuse", "code": CODE_ALREADY_EXECUTED,
                "request_id": req.request_id, "detail": last.get("outcome"),
                "plan_id": req.repair_plan_id})
        return EXIT_REFUSED

    root = os.path.abspath(project_root)
    if not os.path.isdir(root):
        return _refuse(C.CODE_NOT_FOUND, "--project-root 不是已存在的目录：%s" % root)

    py = python_path or sys.executable
    if not (os.path.isabs(py) and os.path.isfile(py)):
        return _refuse(C.CODE_NOT_FOUND, "--python-path 必须是已存在的绝对路径：%s" % py)

    plan = req.plan
    tgt = plan.get("target") or {}
    _out("")
    _out("开始执行（5F）：target=%s/%s  action=%s"
         % (tgt.get("ecosystem"), tgt.get("name"),
            (plan.get("actions") or [{}])[0].get("kind")))
    _out("  project_root = %s" % root)
    _out("  python_path  = %s" % py)

    result = pipeline.execute_approved_plan(
        plan, confirmed=True,
        execution_env={"project_root": root, "confirmed": True, "python_path": py},
        verify_env={"project_root": root, "python_path": py},
    )
    ex = result.execution
    vf = result.verification
    _out("  5F: status=%s exit_code=%s" % (getattr(ex, "status", None),
                                            getattr(ex, "exit_code", None)))
    if getattr(ex, "failure_reason", None):
        _out("      5F failure_reason = %s" % ex.failure_reason)
    if vf is not None:
        _out("  5G: status=%s" % getattr(vf, "status", None))
    _out("  结论: %s  (%s)" % (result.stopped_reason, result.note))

    try:
        store.repairs.add_result(req.request_id, result.stopped_reason,
                                 detail={"execution_status": getattr(ex, "status", None),
                                         "execution_failure_reason": getattr(ex, "failure_reason", None),
                                         "verification_status": getattr(vf, "status", None),
                                         "plan_id": req.repair_plan_id})
    except Exception:
        pass

    # ---- Milestone 2：只有 VERIFIED 才沉淀经验 ----
    learned_id, learn_code, learn_action = None, None, None
    if result.stopped_reason == "VERIFIED":
        try:
            learned_id, learn_code, learn_action = _learn(store, req.request_id)
        except Exception as e:
            # 学习失败不改变修复结论（修复确实成功了），但要在审计里留下痕迹
            learned_id, learn_code, learn_action = None, "LEARN_ERROR", "skipped"
            _err("  （经验沉淀异常：%s —— 不影响本次修复结论）" % type(e).__name__)

    _audit({"action": "execute", "request_id": req.request_id,
            "plan_id": req.repair_plan_id, "stopped_reason": result.stopped_reason,
            "execution_status": getattr(ex, "status", None),
            "verification_status": getattr(vf, "status", None),
            "learned_experience_id": learned_id,
            "learning": learn_action, "learning_code": learn_code})

    if result.stopped_reason == "VERIFIED":
        _out("修复已由 5G 独立验证成立。")
        if learn_action == "created":
            _out("已沉淀本地经验：%s（下次同类失败会被 matcher 命中）" % learned_id)
        elif learn_action == "refreshed":
            _out("已有等价经验，已刷新内容与时间：%s" % learned_id)
        else:
            _out("未沉淀经验（%s %s）" % (learn_code, E.note(learn_code or "")))
        return EXIT_OK
    _out("未达成 VERIFIED —— 不重试、不扩大动作；如需进一步处理请人工判断。")
    return EXIT_REFUSED


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------

def build_parser():
    p = argparse.ArgumentParser(
        prog="confirm.py",
        description="Resolution 确认闸：批准 / 拒绝一份待执行的 AUTO_FIX 计划（本地人工入口）")
    sub = p.add_subparsers(dest="cmd")

    pl = sub.add_parser("list", help="列出确认请求")
    pl.add_argument("--all", action="store_true", help="包含已裁决 / 已过期")
    pl.add_argument("--limit", type=int, default=None)
    pl.set_defaults(func=cmd_list)

    ps = sub.add_parser("show", help="查看一条请求详情")
    ps.add_argument("request_id")
    ps.set_defaults(func=cmd_show)

    pa = sub.add_parser("approve", help="批准（默认批准后立即执行）")
    pa.add_argument("request_id")
    pa.add_argument("--project-root", default=None, help="执行所在的已存在目录")
    pa.add_argument("--python-path", default=None, help="使用的解释器（绝对路径）")
    pa.add_argument("--no-run", action="store_true", help="只批准，不执行")
    pa.set_defaults(func=cmd_approve)

    pr = sub.add_parser("reject", help="拒绝（永不执行）")
    pr.add_argument("request_id")
    pr.set_defaults(func=cmd_reject)

    prn = sub.add_parser("run", help="执行一条【已批准】的请求")
    prn.add_argument("request_id")
    prn.add_argument("--project-root", required=True)
    prn.add_argument("--python-path", default=None)
    prn.set_defaults(func=cmd_run)
    return p


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "cmd", None):
        parser.print_help()
        return EXIT_USAGE
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
