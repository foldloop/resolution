"""接线层（V2 第二阶段 · C2）—— **与宿主无关**的编排与记录。

从宿主入口（V2 之前的单文件实现）整体迁入，**行为逐行照搬**，不改任何语义、不优化、不改数据结构。
迁移前的出处已记录在提交历史与当次提交说明里 —— 本层刻意**不点名任何宿主**，
它不认识、也不需要认识是谁在调用它。
迁入的理由：这些逻辑既不属于"宿主差异"，也不属于"业务判定"，此前藏在宿主入口里，
导致"加一个宿主要抄一遍"。

三层分工
────────────────────────────────────────────────────────────────────────
    宿主  ──►  适配器（`adapters/base.py` 的契约）  ──►  **本层**  ──►  core
            翻译 + 归一化                        编排/记录/闸门      业务判定

本层负责（全部与宿主无关）：
  · 观测：写 `runtime/hook.log`（append-only + 体积上限）、算归因键 `match_id`
  · 卫生：逐字段夹紧、脱敏、最小 runtime context
  · 记录：开库（连接级有界重试）、结构自检只记不阻、原始证据落库
  · 业务推进：指纹分析 → `pipeline.advance_from_hook`（恒定 `confirmed=False`）→ 开 PENDING 确认单
  · 闸门：轴 1（ContextVerdict）注入准入
  · 记忆：失败计数 upsert、命中历史、首次失败也注入内置经验、同 session 去重
  · 组装：产出**注入文本**交给调用方（`emit`），**由适配器决定怎么包装成宿主协议**

**fail-open 是本层唯一贯穿的姿态**：任何异常只记一行（只含异常类型名），
绝不影响记录/注入之外的任何行为，**绝不阻塞宿主**。
"""

import dataclasses
import hashlib
import json
import os
import sys
import time

# --- 路径解析：环境变量优先；若通过 <data_root>/venv 运行则自动指向 <data_root>，否则回退 CODE_ROOT ---
HERE = os.path.dirname(os.path.abspath(__file__))
CODE_ROOT = os.path.abspath(os.path.join(HERE, ".."))


def _infer_data_root():
    env_root = os.environ.get("RESOLUTION_ROOT")
    if env_root:
        return env_root
    try:
        exe = os.path.abspath(sys.executable)
        venv_dir = os.path.dirname(os.path.dirname(exe))
        if os.path.basename(venv_dir).lower() == "venv":
            cand = os.path.dirname(venv_dir)
            if os.path.isfile(os.path.join(cand, "install.json")) or os.path.isfile(os.path.join(cand, "resolution.db")):
                return cand
    except Exception:
        pass
    return CODE_ROOT


DATA_ROOT = _infer_data_root()

from core.fingerprint import analyze  # noqa: E402
from core.inject import build_injection, InjectionDedup  # noqa: E402
from core.store import ResolutionStore  # noqa: E402
from core.redaction import redact_event, redact_value  # noqa: E402
from core.context import collect_context  # noqa: E402
from core import pipeline  # noqa: E402
from core import confirmation as confirmation  # noqa: E402
from core import bounds as bounds_mod  # noqa: E402

from adapters import base  # noqa: E402

RUNTIME_LOG = os.path.join(DATA_ROOT, "runtime", "hook.log")
DEDUP_STATE = os.path.join(DATA_ROOT, "runtime", "injected-state.jsonl")
CONTEXT_CACHE = os.path.join(DATA_ROOT, "runtime", "context-cache.json")

VALID_MODES = ("inject", "record-only")


# ---------------------------------------------------------------------------
# 观测：日志与归因键
# ---------------------------------------------------------------------------

def _append(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(obj, ensure_ascii=False, default=str) + "\n")
    # M7 Step 2：append-only 文件**永不轮转** ⇒ 显式压到上限内（只留最近完整行）。
    bounds_mod.cap_file(path, bounds_mod.MAX_LOG_BYTES)


def _log(obj):
    try:
        _append(RUNTIME_LOG, obj)
    except Exception:
        pass


def log_fatal(err, tb=None):
    """最外层兜底的观测入口（供宿主入口调用）。

    单独公开是为了让宿主入口**不必**碰 `_log` 这个私有函数 ——
    观测归本层，入口只负责报"我炸了"。
    """
    try:
        _log({"stage": "fatal", "err": err, "tb": tb})
    except Exception:
        pass


def _match_id(session_id, turn_id, fingerprint):
    """M7-P2-1：把**同一次判定**产生的三行日志配对起来。

    `sha1(session_id|turn_id|fingerprint)[:12]` —— 只在**单次进程内**生成：
      * **不落库**；**不跨进程共享**；**不参与任何判定**。
    fail-open：缺字段 / 编码异常 → `None`。
    """
    try:
        raw = "|".join([str(session_id or ""), str(turn_id or ""), str(fingerprint or "")])
        return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]
    except Exception:
        return None


# ---------------------------------------------------------------------------
# 边界落点：AUTO_FIX ≠ EXECUTE / READY ≠ CONFIRMED / EXECUTED ≠ VERIFIED
# ---------------------------------------------------------------------------

def _propose_confirmation(store, result, base_row, fingerprint):
    """AUTO_FIX 且计划 READY → 生成（或复用）一条 **PENDING** 确认请求。

    **只开单，不批准、不执行。** Hook 进程读完 stdin 就退出，**没有能力"等待"**。
    幂等：同一 `plan_id` 已有未决请求时直接复用。完全 fail-open。
    """
    try:
        if not getattr(result, "awaiting_confirmation", False):
            return None
        plan = getattr(getattr(result, "plan_outcome", None), "plan", None)
        if plan is None:
            return None
        plan_id = confirmation.plan_id_of(plan)
        if plan_id is None:
            return None

        existing = store.repairs.find_open_confirmation(plan_id)
        if existing is not None:
            return existing.request_id

        req, code = confirmation.make_request(plan, result.decision,
                                              session_id=base_row.get("session_id"),
                                              fingerprint=fingerprint)
        if req is None:
            return None
        return store.repairs.create_confirmation(req)
    except Exception:
        return None


def _run_pipeline(store, analysis, ctx, base_row, match_id=None):
    """把一次**已判定为失败**的事件沿链路推进，并只把结论码记进 hook.log。

    **完全 fail-open**：任何异常只记一行（只含异常类型名）。
    **不执行任何修复**：唯一新增的写入是"开一张 PENDING 确认请求"。
    """
    try:
        inf = analysis.get("inference") or {}
        fp = inf.get("fingerprint")

        # 历史：必须在计数更新【之前】读取（与既有"此前出现次数"语义一致）
        history = None
        if fp:
            try:
                history = store.failures.get(fp)
            except Exception:
                history = None

        # 经验：与既有注入通路同源（store.matcher），不改动其语义
        experience = None
        ft = inf.get("failure_type")
        if ft:
            try:
                experience = store.matcher.match_one(ft)
            except Exception:
                experience = None

        result = pipeline.advance_from_hook(analysis, data_root=DATA_ROOT,
                                            context=ctx, experience=experience,
                                            history=history)
        req_id = _propose_confirmation(store, result, base_row, fp)
        # 只记标识与结论码 —— 不含任何 raw 事件内容
        # ★ 刻意不加 `fingerprint`：指纹内嵌事件派生 token，加进来就等于把事件内容写进"结论行"。
        line = {**base_row, "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "kind": "pipeline", "match_id": match_id,
                **result.to_dict()}
        if req_id:
            line["confirmation_request_id"] = req_id
        _log(line)
        return result
    except Exception as e:
        _log({**base_row, "stage": "pipeline", "err": type(e).__name__})
        return None


def _context_admits_injection(pres):
    """轴 1（ContextVerdict）注入闸门 —— 决定本次是否把经验放进上下文。

    **只**在明确收到 `DISPLAY` / `SILENT` 时抑制；其余一律放行（fail-open 方向）。
    """
    if pres is None:
        return True
    return getattr(pres, "context_verdict", None) not in ("DISPLAY", "SILENT")


# ---------------------------------------------------------------------------
# 宿主通道：只读原始载荷（有界）
# ---------------------------------------------------------------------------

def read_host_stdin(stream):
    """从宿主通道**有界**读取原始载荷。

    M7 Step 2：原实现是 `stream.read()`，对 8 MB 输入要跑 135.67 s
    （其中 99.6% 是后续脱敏的正则成本）。读超的部分**读掉但只用于计数**，
    因此 `stdin_bytes` 仍如实记录原始大小。
    """
    try:
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
        return bounds_mod.read_stdin_bounded(stream, bounds_mod.MAX_STDIN_BYTES)
    except Exception:
        return "", {}


# ---------------------------------------------------------------------------
# 入口一：卫生（夹紧 + 脱敏）—— 必须发生在分析之前
# ---------------------------------------------------------------------------

def prepare(host_obj, stdin_info=None, mode="inject"):
    """对宿主原始事件做**逐字段夹紧 + 脱敏**，并留下截断/夹紧痕迹。

    顺序不可调换：夹紧在前（给脱敏的成本上闸），脱敏在后
    （"分析只吃脱敏后的内容"这条不变量由此守住）。

    :returns: ``{"safe": 脱敏后的事件对象, "event_meta": {...只含 AgentEvent 字段},
               "redaction_ok": bool}``
    """
    stdin_info = stdin_info or {}
    p = host_obj if isinstance(host_obj, dict) else {}
    # 规模与卫生事实属于**接线层**（不是宿主字段映射），所以在这里一次性盖章。
    # `stdin_bytes` 逐字透传（可能为 None —— 迁移前也是 None，由落库层回退到 len(raw)）。
    event_meta = {"stdin_bytes": stdin_info.get("original_bytes"),
                  "truncated": bool(stdin_info.get("truncated"))}
    redaction_ok = True

    if stdin_info.get("truncated") and not p:
        # 输入被读上限截断 ⇒ 拿不到完整 JSON。**不静默**：留一条可检索的痕迹，
        # 事件仍然落库（fail-open：截断 ≠ 丢事件）。
        p = {"_input_truncated": True,
             "original_bytes": stdin_info.get("original_bytes", 0),
             "limit": stdin_info.get("limit", 0)}
    if stdin_info.get("truncated"):
        _log({"stage": "input_truncated", "mode": mode,
              "original_bytes": stdin_info.get("original_bytes"),
              "limit": stdin_info.get("limit"),
              "parsed": bool(p)})

    try:
        p, clamp_stats = bounds_mod.clamp_event_fields(p, bounds_mod.MAX_FIELD_BYTES)
        event_meta["clamp_stats"] = clamp_stats
        if clamp_stats.get("clamped_fields"):
            _log({"stage": "input_clamped", "mode": mode, **clamp_stats})
    except Exception as e:
        _log({"stage": "clamp", "err": type(e).__name__, "mode": mode})

    try:
        safe = redact_event(p)
    except Exception as e:
        # 异常安全（K）：绝不把原始 event 写进日志或异常上下文
        safe = {"_redaction_error": type(e).__name__}
        redaction_ok = False
        _log({"stage": "redaction", "err": type(e).__name__, "mode": mode})

    return {"safe": safe, "event_meta": event_meta, "redaction_ok": redaction_ok}


# ---------------------------------------------------------------------------
# 入口二：编排（记录 → 分析 → 推进 → 闸门 → 记忆 → 产出注入文本）
# ---------------------------------------------------------------------------

def handle(event, mode="inject", prep=None, emit=None):
    """处理一个**已归一**的事件；需要注入时通过 ``emit(text)`` 交出去。

    :param event: 适配器产出的 :class:`adapters.base.AgentEvent`。
    :param mode: ``inject``（记录 + 命中时注入）或 ``record-only``（只记录）。
    :param prep: :func:`prepare` 的返回值（补 ``clamp_stats`` 与 ``redaction_ok``）。
    :param emit: 宿主输出通道（由适配器包装成宿主协议后写 stdout）。
                  为 ``None`` 时**不产出任何注入**（比"写了但没人收"更安全）。
    """
    prep = prep or {}
    try:
        _meta = prep.get("event_meta") or {}
        if _meta:
            event = dataclasses.replace(event, **_meta)
    except Exception:
        pass
    redaction_ok = bool(prep.get("redaction_ok", True))
    safe = event.raw if isinstance(event.raw, dict) else {}

    # ---- 0. Store（SQLite 唯一运行时数据源；失败即 fail-open）----
    # 连接级有界重试：高并发首开同一库时，某个连接可能"出生即只读"。
    store = None
    for _attempt in range(3):
        try:
            store = ResolutionStore(DATA_ROOT)
            break
        except Exception as e:
            _log({"stage": "store_init", "attempt": _attempt + 1,
                  "err": f"{type(e).__name__}: {e}", "mode": mode})
            store = None
            time.sleep(0.05 * (_attempt + 1))
    if store is None:
        return None  # 数据层不可用 → 不记录不注入，但绝不阻塞宿主

    # ---- 0b. 结构自检（**只记录、不阻断**）----
    try:
        _drift = store.self_check()
        if not _drift.get("ok"):
            _log({"stage": "schema_drift", "mode": mode,
                  "missing_tables": _drift.get("missing_tables"),
                  "missing_columns": _drift.get("missing_columns"),
                  "missing_indexes": _drift.get("missing_indexes"),
                  "version_state": (_drift.get("version") or {}).get("state")})
    except Exception as e:
        _log({"stage": "schema_drift", "err": type(e).__name__, "mode": mode})

    # ---- 1. Context（最小 runtime metadata；任何失败降级为空，永不抛错）----
    ctx = {}
    try:
        ctx = collect_context(cwd=event.cwd or os.getcwd(), cache_path=CONTEXT_CACHE)
        ctx = redact_value(ctx)  # 纵深防御：context 也要过脱敏
    except Exception as e:
        _log({"stage": "context", "err": type(e).__name__, "mode": mode})

    # ---- 2. 原始证据层：只存脱敏后的事件 + 最小 context ----
    # agent=event.host：共享数据根下给事件打**来源标签**（就是适配器自己的 name，中性字段），
    # 供 /api/agents 按来源分类。标签只做分类，不参与任何判定（pipeline/decision/
    # trust/repair/injection 全部照旧）。历史数据没有该键 ⇒ 读出 None，绝不猜。
    redacted_raw = json.dumps(safe, ensure_ascii=False, default=str)
    try:
        store.events.append(redacted_raw, safe,
                            captured_at=time.strftime("%Y-%m-%dT%H:%M:%S"), mode=mode, context=ctx,
                            stdin_bytes=event.stdin_bytes, agent=event.host or None)
    except Exception as e:
        _log({"stage": "save_raw", "err": type(e).__name__, "mode": mode})

    # ---- 3. 指纹分析（业务计时起点；输入必须是脱敏后的内容）----
    t_biz0 = time.time()
    matcher = None
    dedup = None
    try:
        matcher = store.matcher
        dedup = InjectionDedup(DEDUP_STATE)
    except Exception:
        pass  # 经验层初始化失败 → 本事件退化为纯历史行为（fail-open）
    try:
        result = analyze(event.tool_name, event.tool_input, event.tool_result_text)
    except Exception as e:
        _log({"stage": "analyze", "err": f"{type(e).__name__}: {e}", "mode": mode})
        return None  # fail-open

    inf = result["inference"]
    now = time.strftime("%Y-%m-%dT%H:%M:%S")
    base_row = {
        "mode": mode,
        "session_id": event.session_id,
        "turn_id": event.turn_id,
        "tool_use_id": event.tool_use_id,
        "redaction_ok": redaction_ok,
        "context_ok": bool(ctx.get("collected_at")),
    }

    if not inf["is_failure"]:
        _log({**base_row, "at": now, "kind": "pass", "biz_ms": round((time.time() - t_biz0) * 1000)})
        return None

    # 本次判定的归因键 —— **三行共用同一个值**。只进日志：不落库、不参与判定。
    match_id = _match_id(base_row.get("session_id"), base_row.get("turn_id"), inf.get("fingerprint"))

    # ---- 4. Pipeline（5C → 5D → 5E →（5F → 5G 被确认闸挡住））----
    # 放在 Memory 之前：这样 history 读到的是"本次事件之前"的状态，
    # 且下方两条注入路径用的是**同一份 pre-upsert 快照**。
    _pres = _run_pipeline(store, result, ctx, base_row, match_id)
    _allow_inject = _context_admits_injection(_pres)

    # ---- 5. Memory ----
    fp = inf["fingerprint"]
    history_hit = False
    history_injected = False
    try:
        mem = store.failures
        prev = mem.get(fp)

        if prev is None:
            rec = {
                "fingerprint": fp,
                "failure_type": inf["failure_type"],
                "tool_name": event.tool_name,
                "signals": list(dict.fromkeys(
                    s for s in [
                        result["evidence"].get("fqid"),
                        result["evidence"].get("exception"),
                        f"exit_code={result['evidence']['exit_code']}"
                        if result["evidence"].get("exit_code") else None,
                        f"npm:{result['evidence']['npm_code']}"
                        if result["evidence"].get("npm_code") else None,
                    ] if s
                )),
                "evidence": (event.tool_result_text or "")[:400],
                "first_seen": now,
                "last_seen": now,
                "count": 1,
                "environment": "windows",
            }
            mem.upsert(rec)

            # ---- 5b. 首次失败也注入 builtin 经验（"没有历史记录"≠"没有帮助"）----
            exp_injected = False
            injected_exp_id = None
            if mode == "inject" and _allow_inject and matcher and dedup and emit is not None:
                try:
                    exp = matcher.match_one(inf["failure_type"])
                    if exp and not dedup.seen(base_row["session_id"], exp["id"]):
                        text = build_injection(None, fp, exp)
                        if text:
                            emit(text)
                            dedup.mark(base_row["session_id"], exp["id"])
                            exp_injected = True
                            injected_exp_id = exp["id"]
                except Exception:
                    pass  # 经验注入失败不阻塞主链路

            _log({**base_row, "at": now, "kind": "first_seen", "fingerprint": fp,
                  "experience_id": injected_exp_id, "match_id": match_id,
                  "count": 1, "history_hit": False, "history_injected": False,
                  "exp_injected": exp_injected, "injection_allowed": _allow_inject,
                  "biz_ms": round((time.time() - t_biz0) * 1000)})
            return None

        # ---- 6. 命中历史 ----
        history_hit = True
        prev_count = prev.get("count", 1)
        count_after = prev_count + 1

        # 必须在 upsert【之前】用更新前的快照构建注入（"此前出现次数"语义）
        injection = None
        exp_injected = False
        if mode == "inject" and _allow_inject:
            exp = None
            if matcher and dedup:
                try:
                    exp = matcher.match_one(inf["failure_type"])
                    # 同 session + 同经验只注入一次；已注入过则只带历史证据
                    if exp and dedup.seen(base_row["session_id"], exp["id"]):
                        exp = None
                except Exception:
                    exp = None
            injection = build_injection(prev, fp, exp)

        prev["count"] = count_after
        prev["last_seen"] = now
        mem.upsert(prev)

        if injection and emit is not None:
            try:
                emit(injection)
                history_injected = True
                # 注入成功后记录经验去重状态（经验段存在时）
                if exp is not None and dedup:
                    try:
                        dedup.mark(base_row["session_id"], exp["id"])
                        exp_injected = True
                    except Exception:
                        pass
            except Exception:
                pass

        # `experience_id` = **本次实际注入**的经验（被去重 / 被闸门挡下 / 没写出去时一律 None）
        _log({**base_row, "at": now, "kind": "repeat_hit", "fingerprint": fp,
              "experience_id": (exp["id"] if (exp_injected and exp) else None),
              "match_id": match_id,
              "count": count_after, "history_hit": history_hit,
              "history_injected": history_injected,
              "exp_injected": exp_injected, "injection_allowed": _allow_inject,
              "biz_ms": round((time.time() - t_biz0) * 1000)})

    except Exception as e:
        _log({**base_row, "stage": "memory", "err": f"{type(e).__name__}: {e}"})
        return None  # fail-open

    return None
