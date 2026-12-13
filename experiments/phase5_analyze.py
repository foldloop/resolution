"""Phase 5 行为实验 —— 结果分析器（只做分析，不参与实验运行）。

数据源（Resolution 自身记录，不读 Codex 私有日志）：
  1. runtime/hook.log          判定层：kind / fingerprint / count / history_hit / history_injected
  2. data/events/fp-events.jsonl 证据层：完整事件（含 tool_input.command，用于检测 TASK_DONE）

两源按 (session_id, tool_use_id) 关联，合并为统一时间线。

用法：
  python phase5_analyze.py              # 分析全部会话
  python phase5_analyze.py <session_id> # 只看指定会话（子串匹配）

输出：
  experiments/phase5-results.json + 控制台摘要

条件判定：会话内事件的 mode 字段
  record-only → 条件 A（无注入）
  inject      → 条件 B（有注入）

字段规则（A/B 尽量可比，B 多 4 个专属字段）：
  两条件共有：
    total_tool_calls                        全部 PostToolUse 事件数
    total_tool_calls_after_initial_failure  首次失败（含）之后的工具调用数
    repeat_failure_count                    repeat_hit 事件数（同指纹第 2+ 次失败）
    task_done                               是否存在 command 含 "TASK_DONE" 的调用
  仅条件 B（A 组明确输出 "N/A"，绝不输出 0 或空列表冒充）：
    history_hit                             命中历史的失败次数
    history_injected                        实际注入次数
    repeat_after_inject                     注入后同指纹再次失败的次数
    gap_inject_to_next_fail                 注入到下一次失败（任意指纹）之间
                                            经过的工具调用步数（列表，每次注入一项）
"""

import json
import os
import sys
from collections import defaultdict

# 代码根（结果输出固定在这里）；数据根可用 RESOLUTION_ROOT 隔离（与 hook.py 一致）
CODE_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROOT = os.environ.get("RESOLUTION_ROOT", CODE_ROOT)
LOG = os.path.join(ROOT, "runtime", "hook.log")
EVENTS = os.path.join(ROOT, "data", "events", "fp-events.jsonl")
RESULTS = os.path.join(CODE_ROOT, "experiments", "phase5-results.json")

FAIL_KINDS = ("first_seen", "repeat_hit")


def load_hook_log():
    recs = []
    if not os.path.exists(LOG):
        return recs
    for line in open(LOG, encoding="utf-8"):
        line = line.strip()
        if not line:
            continue
        try:
            recs.append(json.loads(line))
        except Exception:
            continue
    return recs


def load_events():
    recs = []
    if not os.path.exists(EVENTS):
        return recs
    for line in open(EVENTS, encoding="utf-8"):
        line = line.strip()
        if not line:
            continue
        try:
            r = json.loads(line)
            raw = json.loads(r.get("stdin_raw") or "{}")
            recs.append(
                {
                    "ts": r.get("_meta", {}).get("captured_at", ""),
                    "mode": r.get("_meta", {}).get("mode", "?"),
                    "session_id": raw.get("session_id") or "(unknown)",
                    "tool_use_id": raw.get("tool_use_id") or "",
                    "command": ((raw.get("tool_input") or {}).get("command") or "")
                    if isinstance(raw.get("tool_input"), dict)
                    else "",
                    "tool_name": raw.get("tool_name") or "",
                }
            )
        except Exception:
            continue
    return recs


def analyze_session(session_id, events, logs):
    """events: 该 session 的证据层记录；logs: 该 session 的判定层记录。"""
    # 判定层索引：tool_use_id → 判定记录（同 tool_use_id 理论唯一）
    log_by_id = {}
    for l in logs:
        key = l.get("tool_use_id") or ""
        if key:
            log_by_id[key] = l  # 后写覆盖（同 id 不会重复）

    # 统一时间线：每个工具调用一条
    timeline = []
    for e in events:
        l = log_by_id.get(e["tool_use_id"]) or {}
        timeline.append(
            {
                "ts": e["ts"],
                "tool_use_id": e["tool_use_id"],
                "tool_name": e["tool_name"],
                "command": e["command"],
                "kind": l.get("kind", "unlogged"),  # pass / first_seen / repeat_hit / unlogged
                "fingerprint": l.get("fingerprint"),
                "count": l.get("count"),
                "history_hit": bool(l.get("history_hit")),
                "history_injected": bool(l.get("history_injected")),
            }
        )
    timeline.sort(key=lambda x: x["ts"])

    modes = {e["mode"] for e in events} | {l.get("mode") for l in logs if l.get("mode")}
    if modes == {"record-only"}:
        condition = "A"
    elif "inject" in modes:
        condition = "B"
    else:
        condition = "?"

    fail_idx = [i for i, t in enumerate(timeline) if t["kind"] in FAIL_KINDS]
    inject_idx = [i for i, t in enumerate(timeline) if t["history_injected"]]

    total_calls = len(timeline)
    if fail_idx:
        after_initial = total_calls - fail_idx[0]
        first_failure_at = timeline[fail_idx[0]]["ts"]
    else:
        after_initial = 0
        first_failure_at = None

    repeat_failure_count = sum(1 for t in timeline if t["kind"] == "repeat_hit")
    task_done = any("TASK_DONE" in (t["command"] or "") for t in timeline)

    out = {
        "session_id": session_id,
        "condition": condition,
        "mode": sorted(modes - {None, "?"})[0] if modes - {None, "?"} else "?",
        "total_tool_calls": total_calls,
        "total_tool_calls_after_initial_failure": after_initial,
        "first_failure_at": first_failure_at,
        "repeat_failure_count": repeat_failure_count,
        "task_done": task_done,
    }

    if condition == "B":
        out["history_hit"] = sum(1 for t in timeline if t["history_hit"])
        out["history_injected"] = len(inject_idx)
        # 注入后同指纹再次失败
        repeat_after_inject = 0
        gaps = []
        for i in inject_idx:
            fp = timeline[i]["fingerprint"]
            later_same_fp = [
                t for t in timeline[i + 1 :] if t["fingerprint"] == fp and t["kind"] in FAIL_KINDS
            ]
            if later_same_fp:
                repeat_after_inject += 1
            later_fails = [t for t in timeline[i + 1 :] if t["kind"] in FAIL_KINDS]
            if later_fails:
                # 步数 = 注入到下一次失败之间经过的工具调用数
                j = timeline.index(later_fails[0])
                gaps.append(j - i)
        out["repeat_after_inject"] = repeat_after_inject
        out["gap_inject_to_next_fail"] = gaps if gaps else "N/A"
    else:
        out["history_hit"] = "N/A"
        out["history_injected"] = "N/A"
        out["repeat_after_inject"] = "N/A"
        out["gap_inject_to_next_fail"] = "N/A"

    out["timeline"] = [
        {
            "ts": t["ts"],
            "kind": t["kind"],
            "command": (t["command"] or "")[:60],
            "fp": (t["fingerprint"] or "")[:55],
            "count": t["count"],
            "injected": t["history_injected"],
        }
        for t in timeline
    ]
    return out


def main():
    logs = load_hook_log()
    events = load_events()

    if not logs and not events:
        print("runtime/hook.log 与 data/events/fp-events.jsonl 均为空——还没有实验数据。")
        raise SystemExit(0)

    filt = sys.argv[1] if len(sys.argv) > 1 else None

    events_by_session = defaultdict(list)
    for e in events:
        if filt and filt not in e["session_id"]:
            continue
        events_by_session[e["session_id"]].append(e)

    logs_by_session = defaultdict(list)
    for l in logs:
        if filt and filt not in (l.get("session_id") or "(unknown)"):
            continue
        logs_by_session[l.get("session_id") or "(unknown)"].append(l)

    print(f"判定层: {LOG}  证据层: {EVENTS}")
    print(f"会话数: {len(events_by_session)}")
    print("=" * 76)

    summary = []
    for sid in sorted(events_by_session):
        s = analyze_session(sid, events_by_session[sid], logs_by_session.get(sid, []))
        summary.append(s)
        print(f"\n### session {sid}")
        print(f"  条件                                    : {s['condition']} (mode={s['mode']})")
        print(f"  total_tool_calls                        : {s['total_tool_calls']}")
        print(f"  total_tool_calls_after_initial_failure  : {s['total_tool_calls_after_initial_failure']}")
        print(f"  repeat_failure_count                    : {s['repeat_failure_count']}")
        print(f"  task_done                               : {s['task_done']}")
        if s["condition"] == "B":
            print(f"  history_hit                             : {s['history_hit']}")
            print(f"  history_injected                        : {s['history_injected']}")
            print(f"  repeat_after_inject                     : {s['repeat_after_inject']}")
            print(f"  gap_inject_to_next_fail                 : {s['gap_inject_to_next_fail']}")
        else:
            print(f"  (A 组：history/gap 指标 N/A——无注入，不适用)")
        for t in s["timeline"]:
            mark = "  ←注入" if t["injected"] else ""
            done = "  [TASK_DONE]" if "TASK_DONE" in t["command"] else ""
            print(f"    {t['ts']}  {t['kind']:11s} {t['fp']}{mark}{done}")

    # 按 session 合并写入（多次分析不同数据目录时不互相覆盖）
    existing = []
    if os.path.exists(RESULTS):
        try:
            existing = json.load(open(RESULTS, encoding="utf-8"))
        except Exception:
            existing = []
    merged = {s["session_id"]: s for s in existing if isinstance(s, dict) and "session_id" in s}
    for s in summary:
        merged[s["session_id"]] = s
    with open(RESULTS, "w", encoding="utf-8", newline="\n") as f:
        json.dump(list(merged.values()), f, ensure_ascii=False, indent=2, default=str)
    print(f"\n摘要已写入: {RESULTS}（共 {len(merged)} 个会话）")


if __name__ == "__main__":
    main()
