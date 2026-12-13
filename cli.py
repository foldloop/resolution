#!/usr/bin/env python3
"""Resolution 统一命令行入口（V0.1 Milestone 3 / Part 1）。

用户不该直接去调用 `hook.py` / `serve.py` / `confirm.py` 这些内部文件 ——
本文件是**唯一的对外命令面**，它把既有能力组织成一组稳定子命令。

    resolution init                        初始化数据根（建库 + 播种 builtin 经验）
    resolution status                      查看状态（四项核心指标 + 存储 + Hook + 版本）
    resolution failures                    查看已捕获的失败
    resolution repairs [show <req-id>]     查看修复记录与完整链路（含决策解释）
    resolution decisions [--limit N]       已记录的判定 + 解释（来源 runtime/hook.log）
    resolution confirm list|show|approve|reject|run
                                           确认管理（**复用 confirm.py，不重写**）
    resolution experiences list|show       经验管理（builtin / local / learned + 可信度）
    resolution export [--out FILE]         导出 local 经验（JSONL 交换格式）
    resolution serve [--port N]            启动本地管理后台（127.0.0.1）

边界
----
  - **本地运行、不联网、只用标准库**；不引入任何第三方依赖。
  - `confirm` 子命令**原样委派**给 `confirm.py`：批准 / 执行的安全语义只有一处实现，
    本文件不新增、也不放宽任何一条判据（见 C22 的源码断言）。
  - 只读命令（status / failures / repairs / experiences / export）走
    `repairs_view.py`，**零写入**。
  - 数据根优先取 `--root`（可出现在任意位置），其次 `RESOLUTION_ROOT`，最后本目录。

退出码（与 confirm.py 对齐）：0 成功 / 2 拒绝或找不到 / 3 用法错误。
"""

import argparse
import io
import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
CODE_ROOT = HERE
sys.path.insert(0, CODE_ROOT)

import repairs_view as V  # noqa: E402  (只读视图层，CLI 与 Web 共用)
from core import experience_builder as E  # noqa: E402
from core import confirmation as C  # noqa: E402
from core.store import LegacyInputError, ResolutionStore, SchemaVersionError  # noqa: E402

EXIT_OK = 0
EXIT_REFUSED = 2
EXIT_USAGE = 3

VALID_SOURCES = ("builtin", "local", "learned")


# ---------------------------------------------------------------------------
# 基础
# ---------------------------------------------------------------------------

def _out(msg=""):
    sys.stdout.write(msg + "\n")


def _err(msg):
    sys.stderr.write(msg + "\n")


def data_root():
    return os.environ.get("RESOLUTION_ROOT") or CODE_ROOT


def _open(root=None):
    """打开数据层；失败返回 None（并给出可读的原因，不抛栈）。"""
    root = root or data_root()
    try:
        return ResolutionStore(root)
    except SchemaVersionError as e:
        # 版本号不可用（来自更新的程序 / 不是整数）—— 库未必坏，别兜成"数据层不可用"
        _err(str(e))
        _err("（数据根：%s）" % root)
        return None
    except LegacyInputError as e:
        # 这不是"数据层坏了"，而是"旧的运行时数据文件里有不合规的记录"——
        # 消息本身已经定位到 文件 + 行号 + 原因，直接原样报出，不要套"数据层不可用"的误导前缀。
        _err(str(e))
        _err("（数据根：%s）" % root)
        return None
    except Exception as e:
        _err("数据层不可用：%s: %s" % (type(e).__name__, e))
        _err("（数据根：%s；先执行 resolution init）" % root)
        return None


def _dump(obj):
    return json.dumps(obj, ensure_ascii=False, indent=2, default=str)


def _table(rows, headers):
    """固定宽度文本表（纯标准库，不引第三方）。"""
    widths = [len(h) for h in headers]
    for r in rows:
        for i, cell in enumerate(r):
            widths[i] = max(widths[i], len(str(cell)))
    fmt = "  ".join("%%-%ds" % w for w in widths)
    lines = [fmt % tuple(headers)]
    lines.extend(fmt % tuple(str(c) for c in r) for r in rows)
    return "\n".join(lines)


def _prescan_root(argv):
    """把 `--root <p>` / `--root=<p>` 从 argv 中摘出来（任意位置可用）。

    必须在导入 `confirm.py` **之前**生效 —— 它在 import 时读取 RESOLUTION_ROOT。
    """
    root = None
    out = []
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--root" and i + 1 < len(argv):
            root = argv[i + 1]
            i += 2
            continue
        if a.startswith("--root="):
            root = a.split("=", 1)[1]
            i += 1
            continue
        out.append(a)
        i += 1
    if root:
        os.environ["RESOLUTION_ROOT"] = os.path.abspath(root)
    return out


# ---------------------------------------------------------------------------
# init / status
# ---------------------------------------------------------------------------

def cmd_init(args):
    """初始化数据根：**可重复执行**，只补缺、绝不覆盖已有数据。

    做三件事（顺序即依赖）：
      1. 建目录（data/experiences · data/failures · data/events · runtime）
      2. 若数据根里**没有**内置经验种子，从代码根复制一份过去
         —— 没有这一步，`resolution init` 在空目录里会得到一个 builtin 为 0 的库，
            对新人等于"装好了但什么都没有"。已有同名文件一律不动。
      3. 打开数据库（建表 / 迁移 / 播种内置经验）
    """
    root = data_root()
    try:
        for sub in ("data/experiences", "data/failures", "data/events", "runtime"):
            os.makedirs(os.path.join(root, sub), exist_ok=True)
    except OSError as e:
        _err("无法创建数据根 %s：%s" % (root, e))
        return EXIT_REFUSED

    seeded_now = False
    src_seed = os.path.join(CODE_ROOT, "data", "experiences", "builtin.jsonl")
    dst_seed = os.path.join(root, "data", "experiences", "builtin.jsonl")
    if not os.path.exists(dst_seed) and os.path.isfile(src_seed):
        try:
            import shutil
            shutil.copyfile(src_seed, dst_seed)
            seeded_now = True
        except OSError as e:
            _err("内置经验种子复制失败：%s" % e)
            return EXIT_REFUSED

    store = _open(root)
    if store is None:
        return EXIT_REFUSED

    counts = {"builtin": store.experiences.builtin_count(),
              "local": store.experiences.count("local"),
              "failures": store.failures.count()}
    schema = store.schema_version()
    db = store.db_path
    seeded_meta = store.meta("seeded_builtin")
    store.close()

    _out("Resolution 数据根已就绪")
    _out("")
    _out("  数据根    : %s" % root)
    _out("  数据库    : %s  (schema v%s)" % (db, schema))
    _out("  内置经验  : %d 条%s"
         % (counts["builtin"], "（本次从代码根复制种子）" if seeded_now else ""))
    _out("  本地经验  : %d 条" % counts["local"])
    _out("  失败记录  : %d 条" % counts["failures"])
    if seeded_meta == "0":
        _out("")
        _out("  警告：未找到内置经验种子 %s —— 经验库为空。" % dst_seed)

    _out("")
    _out("下一步：")
    _out("  resolution status                查看状态")
    _out("  resolution serve                 打开管理后台（http://127.0.0.1:8765）")
    _out("  resolution demo                  运行端到端演示（demo/run_demo.py）")
    _out("")
    _out("接入 Codex（~/.codex/hooks.json，PostToolUse）：")
    _out(json.dumps({"hooks": {"PostToolUse": [{"hooks": [{
        "type": "command",
        "command": "python %s inject" % os.path.join(CODE_ROOT, "adapters", "codex", "hook.py"),
    }]}]}}, ensure_ascii=False, indent=2))
    _out("")
    _out("提醒：Resolution 默认**不执行**任何修复。修复计划一律停在确认闸，")
    _out("      必须由你执行 `resolution confirm approve <request_id>` 才会执行。")
    return EXIT_OK


def _status_payload(store):
    dash = V.dashboard(store)
    return {
        "data_root": store.data_root,
        "counts": dash["counts"],
        "generated_at": dash["generated_at"],
        "storage": {"engine": "sqlite", "db": store.db_path,
                    "schema_version": store.schema_version(),
                    # M7 Step 3：结构自检（只读诊断；不改任何判定）
                    "drift": store.self_check(),
                    "repairs": [list(x) for x in (store.structure_repairs or [])]},
    }


def _drift_line(drift, repairs):
    """结构自检的一行人话（**共用 `repairs_view.drift_line`**，CLI 与 Web 同一份口径）。"""
    return V.drift_line(drift, repairs)


def cmd_status(args):
    store = _open()
    if store is None:
        return EXIT_REFUSED
    payload = _status_payload(store)
    store.close()

    import serve  # 复用既有只读探测（hook_status / version_info），不重复实现
    hook = serve.hook_status()
    ver = serve.version_info()
    payload["hook"] = hook
    payload["version"] = ver

    if args.json:
        _out(_dump(payload))
        return EXIT_OK

    c = payload["counts"]
    rh = hook.get("resolution_hook") or {}
    _out("Resolution 状态")
    _out("")
    _out("  数据根              : %s" % payload["data_root"])
    _out("  数据库              : %s  (schema v%s)"
         % (payload["storage"]["db"], payload["storage"]["schema_version"]))
    _out("  结构自检            : %s"
         % _drift_line(payload["storage"]["drift"], payload["storage"]["repairs"]))
    _out("")
    _out("  captured failures   : %d   已捕获失败" % c["captured_failures"])
    _out("  successful repairs  : %d   成功修复（5G 判定 VERIFIED）" % c["successful_repairs"])
    _out("  pending confirmations: %d  待确认（等你批准，不会自动执行）" % c["pending_confirmations"])
    _out("  learned experiences : %d   学到的经验" % c["learned_experiences"])
    _out("")
    _out("  经验构成            : builtin %d / local %d / learned %d"
         % (c["builtin_experiences"], c["local_experiences"], c["learned_experiences"]))
    _out("  确认请求总数        : %d（已拒绝或过期 %d）"
         % (c["total_confirmations"], c["rejected_or_expired"]))
    _out("  未成功的修复        : %d" % c["failed_repairs"])
    _out("")
    if hook.get("configured"):
        _out("  Codex Hook          : 已配置（事件 %s · mode %s）"
             % (rh.get("event"), rh.get("mode")))
        # V1.1：把**被检查的那个脚本**打出来。`~/.codex/hooks.json` 是**机器级**配置 ——
        # 一个全新克隆里也会显示"已配置"，因为那条命令指向的是**另一处**存在的 hook.py。
        # 只报"已配置"会让人以为"当前这份目录已经接上了采集"，而 Codex 记的其实是别处。
        if rh.get("script_path"):
            _out("  Hook 脚本           : %s（Codex 记录的是这个脚本所在的那份安装）"
                 % rh.get("script_path"))
    elif hook.get("reason"):
        # 配了但没生效（例如命令指向的 hook.py 不在了）——必须说清楚，否则用户以为采集在跑
        _out("  Codex Hook          : **未生效** —— %s" % hook.get("reason"))
    else:
        _out("  Codex Hook          : 未检测到（%s）" % hook.get("hooks_file"))
    _out("  版本                : %s"
         % (ver.get("git_commit") or "不可用（%s）" % (ver.get("source") or "无可靠来源")))
    return EXIT_OK


# ---------------------------------------------------------------------------
# failures
# ---------------------------------------------------------------------------

def cmd_failures(args):
    store = _open()
    if store is None:
        return EXIT_REFUSED
    items = store.failures.all()
    store.close()
    if args.limit:
        items = items[:args.limit]

    if args.json:
        _out(_dump({"count": len(items), "items": items}))
        return EXIT_OK
    if not items:
        _out("没有已记录的失败。（数据根：%s）" % data_root())
        return EXIT_OK
    rows = [[f.get("failure_type"), f.get("fingerprint"), f.get("count"),
             f.get("first_seen"), f.get("last_seen")] for f in items]
    _out(_table(rows, ["FAILURE_TYPE", "FINGERPRINT", "COUNT", "FIRST_SEEN", "LAST_SEEN"]))
    _out("")
    _out("共 %d 条。" % len(items))
    return EXIT_OK


# ---------------------------------------------------------------------------
# repairs
# ---------------------------------------------------------------------------

def _print_explanation(ex, indent="  "):
    """渲染一份决策解释（CLI 与 `repairs show` 共用）。只打印解释里已有的内容。"""
    if not ex:
        return
    _out("%sDecision 解释（来源：%s）" % (indent, ex.get("source")))
    _out("%s  decision            %s  —— %s"
         % (indent, ex.get("decision"), ex.get("summary")))
    _out("%s  轴 1 上下文          %s" % (indent, ex.get("context_verdict")))
    _out("%s  轴 2 修复            %s" % (indent, ex.get("repair_verdict")))
    if ex.get("reasons"):
        _out("%s  为什么（来自 5D 的真实判定）：" % indent)
        for r in ex["reasons"]:
            _out("%s    [%s] %s   ← %s" % (indent, r["axis"], r["text"], r["rule"]))
    if ex.get("conditions"):
        _out("%s  修复授权条件核对：" % indent)
        for c in ex["conditions"]:
            mark = {True: "OK  ", False: "未满足", None: "未记录"}[c["ok"]]
            _out("%s    [%s] %-22s 需要 %-18s 实际 %s"
                 % (indent, mark, c["name"], c["required"],
                    c["actual"] if c["actual"] is not None else "-"))
    if ex.get("not_auto_fix_because"):
        _out("%s  因此没到 AUTO_FIX：" % indent)
        for s in ex["not_auto_fix_because"]:
            _out("%s    - %s" % (indent, s))
    if ex.get("trust"):
        _out("%s  依据经验的可信度      %s（来源 %s）"
             % (indent, ex["trust"].get("trust_level"), ex["trust"].get("source")))
    for s in ex.get("limits", []):
        _out("%s  ⚠ %s" % (indent, s))


def cmd_decisions(args):
    """列出 hook.log 里**已发生**的判定并给出解释（Milestone 4 / Part 3）。"""
    store = _open()
    if store is None:
        return EXIT_REFUSED
    rows = V.decision_log(store.data_root, store=store, limit=args.limit)
    store.close()

    if args.json:
        _out(_dump({"count": len(rows), "items": rows}))
        return EXIT_OK
    if not rows:
        _out("没有决策记录。（Hook 每判定一次失败会往 runtime/hook.log 写一行；数据根：%s）"
             % data_root())
        return EXIT_OK
    for i, row in enumerate(rows, 1):
        ex = row["explanation"]
        if i > 1:
            _out("")
        _out("── 决策记录 %d/%d ── %s" % (i, len(rows), row.get("at") or "-"))
        _out("  session %s · mode %s" % (row.get("session_id") or "-", row.get("mode") or "-"))
        _print_explanation(ex, indent="  ")
    _out("")
    _out("（这些是 Hook 路径的真实判定，逐字来自 runtime/hook.log —— 不是重跑决策。）")
    return EXIT_OK


def cmd_repairs(args):
    show_mode = (args.action == "show") or (args.action is None and args.request_id)
    if args.action == "show" and not args.request_id:
        _err("用法：resolution repairs show <request_id>")
        return EXIT_USAGE

    store = _open()
    if store is None:
        return EXIT_REFUSED

    if show_mode:
        rec, rec_code = V.repair_record_ex(store, args.request_id)
        store.close()
        if rec is None:
            # `rec_code` 区分"没有这条请求"与"记录被改坏"——后者报 NOT_FOUND 会误导排障。
            # NOT_FOUND 沿用原文案（保持既有 UX）；其余按结论码如实报出。
            if rec_code == C.CODE_NOT_FOUND:
                _err("拒绝：NOT_FOUND  没有这条确认请求：%s" % args.request_id)
            else:
                _err("拒绝：%s  %s：%s" % (rec_code, C.note(rec_code), args.request_id))
            return EXIT_REFUSED
        if args.json:
            _out(_dump(rec))
            return EXIT_OK
        _out("修复记录 %s" % rec["request_id"])
        _out("")
        for k, v in (("STATUS", rec["status"]),
                     ("EFFECTIVE_STATUS", rec["effective_status"]),
                     ("HAS_PLAN", "yes" if rec["has_plan"] else "no"),
                     ("PLAN_ID", rec["plan_id"] or "-"),
                     ("FINGERPRINT", rec["fingerprint"] or "-"),
                     ("CATEGORY", rec["category"] or "-"),
                     ("TARGET", "%s / %s" % (rec["ecosystem"] or "-", rec["target_name"] or "-")),
                     ("ACTION", rec["action_kind"] or "-"),
                     ("EXPERIENCE", rec["experience_id"] or "-"),
                     ("EXP_TRUST", (rec.get("experience_trust") or {}).get("trust_level") or "-"),
                     ("DIAGNOSIS_ID", rec["diagnosis_id"] or "-"),
                     ("DECISION_ID", rec["decision_id"] or "-"),
                     ("CREATED_AT", rec["created_at"]),
                     ("OUTCOME", rec["outcome"] or "-"),
                     ("VERIFIED_AT", rec["verified_at"] or "-"),
                     ("LEARNED", rec["learned_experience_id"] or "-")):
            _out("  %-17s %s" % (k, v))
        _out("")
        _out("链路（Repair Timeline）：")
        for i, s in enumerate(rec["steps"], 1):
            _out("  [%d] %-13s %-12s %s" % (i, s["label"], "[%s]" % s["state"], s["value"]))
        _out("")
        _print_explanation(rec.get("decision_explanation"), indent="  ")
        _out("")
        _out("（计划里的 argv 不在这里 —— 由 5F 内部固定映射生成；本文件不构造命令串）")
        return EXIT_OK

    records = V.repair_records(store, limit=args.limit)
    if not args.all:
        records = [r for r in records if r["effective_status"] == "pending"]
    store.close()

    if args.json:
        _out(_dump({"count": len(records), "items": records}))
        return EXIT_OK
    if not records:
        _out("没有%s确认请求。（数据根：%s）" % ("" if args.all else "待处理的 ", data_root()))
        if not args.all:
            _out("（用 --all 查看已裁决 / 已过期 / 已执行的记录）")
        return EXIT_OK
    rows = [[r["request_id"], r["effective_status"], "yes" if r["has_plan"] else "no",
             (r["plan_id"] or "-")[:26], r["outcome"] or "-", r["created_at"]] for r in records]
    _out(_table(rows, ["REQUEST", "STATUS", "HAS_PLAN", "PLAN_ID", "OUTCOME", "CREATED_AT"]))
    _out("")
    _out("详情：resolution repairs show <request_id>")
    _out("批准：resolution confirm approve <request_id> --project-root <项目目录>")
    return EXIT_OK


# ---------------------------------------------------------------------------
# experiences
# ---------------------------------------------------------------------------

def cmd_experiences(args):
    if args.action not in ("list", "show"):
        _err("用法：resolution experiences list|show")
        return EXIT_USAGE

    store = _open()
    if store is None:
        return EXIT_REFUSED

    if args.action == "show":
        if not args.exp_id:
            store.close()
            _err("用法：resolution experiences show <id>")
            return EXIT_USAGE
        exp = store.experiences.get(args.exp_id)
        if exp is None:
            store.close()
            _err("拒绝：NOT_FOUND  没有这条经验：%s" % args.exp_id)
            return EXIT_REFUSED
        trust = V.experience_trust(store, exp["id"]) or {}
        store.close()
        item = {**exp, "group": V.group_of(exp), **trust}
        if args.json:
            _out(_dump(item))
            return EXIT_OK
        _out("经验 %s" % item["id"])
        _out("")
        for k, v in (("GROUP", item["group"]),
                     ("SOURCE", item["source"]),
                     ("CATEGORY", item["category"]),
                     ("TITLE", item["title"]),
                     ("CREATED_AT", item["created_at"]),
                     ("UPDATED_AT", item.get("updated_at") or "-"),
                     ("POLICY_MODE", (item.get("repair_policy") or {}).get("mode") or "-")):
            _out("  %-14s %s" % (k, v))
        _out("")
        _out("  可信度（Trust）")
        for k, v in (("TRUST_LEVEL", item.get("trust_level") or "-"),
                     ("TRUST_BASIS", item.get("trust_basis") or "-"),
                     ("MATCHED_COUNT", item.get("matched_count", 0)),
                     ("USAGE_COUNT", item.get("usage_count", 0)),
                     ("SUCCESS_COUNT", item.get("success_count", 0)),
                     ("FAILURE_COUNT", item.get("failure_count", 0)),
                     ("REJECTED_COUNT", item.get("rejected_count", 0)),
                     ("SUCCESS_RATE", item.get("success_rate")
                      if item.get("success_rate") is not None else "-（还没有结局）"),
                     ("LAST_VERIFIED", item.get("last_verified") or "-"),
                     ("LAST_USED_AT", item.get("last_used_at") or "-")):
            _out("    %-14s %s" % (k, v))
        _out("    提示           可信等级来自**来源**（谁写的），不由成功次数自动提升。")
        _out("                   MATCHED = 判定时被选中；USAGE = 据它**生成了修复计划**"
             "（只给 inject 的经验会一直被命中但永远不会生成计划）。")
        for k in ("common_causes", "checks", "hints"):
            _out("")
            _out("  %s:" % k)
            for line in item.get(k) or ():
                _out("    - %s" % line)
        return EXIT_OK

    source = args.source
    if source and source not in VALID_SOURCES:
        store.close()
        _err("--source 只能是 %s 之一" % (" / ".join(VALID_SOURCES),))
        return EXIT_USAGE

    groups = V.experience_groups(store)
    store.close()
    if args.json:
        if source:
            _out(_dump({"count": len(groups[source]), "items": groups[source]}))
        else:
            _out(_dump({"counts": {g: len(groups[g]) for g in V.GROUPS},
                        "groups": groups}))
        return EXIT_OK

    order = [source] if source else list(V.GROUPS)
    total = 0
    for g in order:
        items = groups[g]
        total += len(items)
        _out("%s（%d 条）%s" % (g, len(items), "  ← 从成功修复中学到的" if g == "learned" else ""))
        if not items:
            _out("  ——")
        else:
            def _policy_mode(e):
                # 损坏行容错：repair_policy 列可能是直写 DB 的非法 JSON（仓储层
                # policy_from_column 会**原样保留**字符串，绝不静默归一成 None——
                # 那是安全方向倒退）。渲染时非 dict 一律显示 "-"，不让整表崩。
                pol = e.get("repair_policy")
                return pol.get("mode") or "-" if isinstance(pol, dict) else "-"
            rows = [[e["id"], e["category"], _policy_mode(e),
                     (e.get("trust_level") or "-").upper(),
                     "%d/%d" % (e.get("success_count", 0), e.get("attempted_count", 0)),
                     e.get("matched_count", 0), e.get("usage_count", 0),
                     e.get("last_verified") or "-",
                     (e.get("updated_at") or e.get("created_at") or "-")] for e in items]
            _out(_table(rows, ["ID", "CATEGORY", "POLICY", "TRUST", "OK/TRY", "MATCHED",
                               "PLANS", "LAST_VERIFIED", "UPDATED_AT"]))
        _out("")
    _out("共 %d 条。TRUST = 可信等级（来自来源，不由成功次数提升）；OK/TRY = 成功/有结局的次数。" % total)
    _out("MATCHED = 判定时被选中次数；PLANS = 据它生成的修复计划数。")
    _out("详情：resolution experiences show <id>")
    return EXIT_OK


# ---------------------------------------------------------------------------
# export
# ---------------------------------------------------------------------------

def cmd_export(args):
    """导出 local 经验（Step 3 的交换格式字段集）。

    字段集与 serve 的导出**同一来源**（`validation.REQUIRED_EXP_FIELDS`），
    因此 CLI 与 Web 的导出逐字节一致（见 test_cli C17）。
    """
    from core.store.validation import REQUIRED_EXP_FIELDS

    store = _open()
    if store is None:
        return EXIT_REFUSED
    items = store.experiences.list("local")
    store.close()
    text = "".join(json.dumps({k: e[k] for k in REQUIRED_EXP_FIELDS}, ensure_ascii=False) + "\n"
                   for e in items)

    if args.out:
        try:
            with io.open(args.out, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(text)
        except OSError as e:
            _err("写入失败 %s：%s" % (args.out, e))
            return EXIT_REFUSED
        _out("已导出 %d 条 local 经验 → %s" % (len(items), args.out))
        return EXIT_OK

    # 直接写字节：避免 Windows 文本模式把 "\n" 翻成 "\r\n"，
    # 保证 `resolution export > x.jsonl` 与 Web 导出的字节完全一致（C17）。
    sys.stdout.flush()
    sys.stdout.buffer.write(text.encode("utf-8"))
    sys.stdout.buffer.flush()
    return EXIT_OK


# ---------------------------------------------------------------------------
# confirm（委派）/ serve（委派）
# ---------------------------------------------------------------------------

def cmd_confirm(args):
    """把参数**原样**交给 confirm.py —— 批准 / 拒绝 / 执行的安全语义只有一处实现。

    但**退出码要归一**：`confirm.py` 自己用 argparse，未知子命令会让 argparse 抛
    `SystemExit(2)`；而本文件对外承诺"3 = 用法错误"（0 成功 / 2 拒绝或找不到 / 3 用法）。
    同一个错误（用错了命令）不该因为走哪一层而给出 2 或 3 两种答案，
    所以在这里把委派过去的非零 SystemExit 统一成 EXIT_USAGE。
    正常路径（包括 `--help`）原样返回，不改变任何裁决语义。
    """
    import confirm as confirm_cli
    argv = list(args.confirm_argv or [])
    if not argv:
        confirm_cli.build_parser().print_help()
        return EXIT_USAGE
    try:
        return confirm_cli.main(argv)
    except SystemExit as e:
        return EXIT_OK if e.code in (0, None) else EXIT_USAGE


def cmd_serve(args):
    import serve
    argv = ["--port", str(args.port)]
    if args.data_root:
        argv += ["--data-root", args.data_root]
    return serve.main(argv)


def cmd_demo(args):
    """运行 demo/run_demo.py（端到端演示）。找不到时给出明确提示，不猜。"""
    import runpy
    demo = os.path.join(CODE_ROOT, "demo", "run_demo.py")
    if not os.path.isfile(demo):
        _err("找不到 demo/run_demo.py（演示脚本未随本次分发提供）")
        return EXIT_REFUSED
    sys.argv = [demo]
    runpy.run_path(demo, run_name="__main__")
    return EXIT_OK


def cmd_wrap(args):
    """通用终端包装：执行任意命令；非 0 退出时自动沉淀失败并输出历史记忆提示。"""
    cmd_argv = list(args.wrap_argv or [])
    if cmd_argv and cmd_argv[0] == "--":
        cmd_argv = cmd_argv[1:]
    if not cmd_argv:
        _err("用法：resolution wrap -- <命令> [参数...]")
        return EXIT_USAGE

    try:
        proc = subprocess.run(
            cmd_argv,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        rc = proc.returncode
        out_text = proc.stdout or ""
        err_text = proc.stderr or ""
    except OSError as e:
        rc = 127
        out_text = ""
        err_text = "%s: %s\n" % (type(e).__name__, e)

    if out_text:
        sys.stdout.write(out_text)
        sys.stdout.flush()
    if err_text:
        sys.stderr.write(err_text)
        sys.stderr.flush()

    if rc == 0:
        return EXIT_OK

    combined = "\n".join(x for x in (err_text.strip(), out_text.strip()) if x)
    try:
        mcp_script = os.path.join(CODE_ROOT, "mcp_server.py")
        if os.path.isfile(mcp_script):
            env = dict(os.environ)
            env["RESOLUTION_ROOT"] = data_root()
            env["PYTHONUTF8"] = "1"
            req_line = json.dumps({
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "record_failure",
                    "arguments": {
                        "tool_name": "Bash",
                        "command": " ".join(cmd_argv),
                        "error_text": combined,
                        "cwd": os.getcwd(),
                        "host": "cli_wrap",
                    },
                },
            }, ensure_ascii=False) + "\n"
            rec = subprocess.run(
                [sys.executable, mcp_script],
                input=req_line,
                env=env,
                cwd=CODE_ROOT,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
            )
            if rec.returncode == 0 and rec.stdout.strip():
                resp = json.loads(rec.stdout.strip().splitlines()[0])
                txt = ((resp.get("result") or {}).get("content") or [{}])[0].get("text") or ""
                payload = json.loads(txt) if txt else {}
                guidance = payload.get("guidance")
                if guidance:
                    sys.stderr.write("\n[Resolution 历史记忆提示]\n" + guidance + "\n")
                    sys.stderr.flush()
    except Exception:
        pass
    return rc


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------

def build_parser():
    p = argparse.ArgumentParser(
        prog="resolution",
        description="Resolution —— AI Agent 失败记忆层（本地运行，不联网）",
        epilog="数据根优先取 --root，其次环境变量 RESOLUTION_ROOT，最后本目录。")
    p.add_argument("-V", "--version", action="store_true", help="打印版本后退出")
    sub = p.add_subparsers(dest="cmd")

    sub.add_parser("init", help="初始化数据根（建库 + 播种内置经验）").set_defaults(func=cmd_init)

    ps = sub.add_parser("status", help="查看状态")
    ps.add_argument("--json", action="store_true", help="输出 JSON")
    ps.set_defaults(func=cmd_status)

    pf = sub.add_parser("failures", help="查看已捕获的失败")
    pf.add_argument("--json", action="store_true")
    pf.add_argument("--limit", type=int, default=None)
    pf.set_defaults(func=cmd_failures)

    pr = sub.add_parser("repairs", help="查看修复记录（不加参数=待确认队列）")
    pr.add_argument("action", nargs="?", choices=["show"], default=None)
    pr.add_argument("request_id", nargs="?", default=None)
    pr.add_argument("--all", action="store_true", help="包含已裁决 / 已过期 / 已执行")
    pr.add_argument("--limit", type=int, default=None)
    pr.add_argument("--json", action="store_true")
    pr.set_defaults(func=cmd_repairs)

    pd = sub.add_parser("decisions", help="列出已记录的判定并给出解释（来源 runtime/hook.log）")
    pd.add_argument("--limit", type=int, default=10)
    pd.add_argument("--json", action="store_true")
    pd.set_defaults(func=cmd_decisions)

    pc = sub.add_parser("confirm", help="确认管理（list / show / approve / reject / run）")
    pc.add_argument("confirm_argv", nargs=argparse.REMAINDER)
    pc.set_defaults(func=cmd_confirm)

    pe = sub.add_parser("experiences", help="经验管理")
    pe.add_argument("action", choices=["list", "show"])
    pe.add_argument("exp_id", nargs="?", default=None)
    pe.add_argument("--source", default=None, help="list 时限定 builtin / local / learned")
    pe.add_argument("--json", action="store_true")
    pe.set_defaults(func=cmd_experiences)

    px = sub.add_parser("export", help="导出 local 经验（JSONL）")
    px.add_argument("--out", default=None, help="写入文件（默认打印到 stdout）")
    px.set_defaults(func=cmd_export)

    pv = sub.add_parser("serve", help="启动本地管理后台（只监听 127.0.0.1）")
    pv.add_argument("--port", type=int, default=8765)
    pv.add_argument("--data-root", default=None)
    pv.set_defaults(func=cmd_serve)

    sub.add_parser("demo", help="运行端到端演示（demo/run_demo.py）").set_defaults(func=cmd_demo)

    pw = sub.add_parser("wrap", help="通用终端包装：wrap -- <命令>，失败时自动记录并提示")
    pw.add_argument("wrap_argv", nargs=argparse.REMAINDER)
    pw.set_defaults(func=cmd_wrap)
    return p


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    argv = _prescan_root(argv)          # 必须在导入 confirm.py 之前生效

    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as e:
        # argparse 的用法错误（未知子命令 / 缺参数）一律归为 EXIT_USAGE；
        # `--help` 走 SystemExit(0)，原样放行。
        return EXIT_OK if e.code == 0 else EXIT_USAGE
    if getattr(args, "version", False):
        import serve
        v = serve.version_info()
        _out("Resolution V0.1  (%s)" % (v.get("git_commit") or "unknown"))
        return EXIT_OK
    if not getattr(args, "cmd", None):
        parser.print_help()
        return EXIT_USAGE
    return args.func(args)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except BrokenPipeError:
        sys.exit(EXIT_OK)
