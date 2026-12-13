#!/usr/bin/env python3
"""M7 Step 2 · 输入/日志有界（Input & Log Bounds）—— **失败测试**。

范围（Step 2 限定）：**只管"Hook 输入 / 日志体积导致的异常耗时"**，不碰任何判定语义。

本文件是**先写的失败测试**（TDD 红灯阶段）：它在 `a7f840c` 上必须大面积红。
实现（`core/bounds.py` + Hook/仓储/视图接入）留给下一步，本文件一行实现都不改。

────────────────────────────────────────────────────────────────────────
被测的 4 个无界入口（复现见 %TEMP%\\rslv-m7s2\\repro_bounds.py）
────────────────────────────────────────────────────────────────────────
B1  `adapters/codex/hook.py` 的 `raw = sys.stdin.read()` —— **无上限**。
    实测 stdin 8.39 MB → 端到端 135.67 s；其中 **99.6% 是 `redact_event`**
    （对每个字符串跑 6 组正则），边际成本约 **16 s/MB**，10 MB ≈ 165 s。
B2  `core/store/repositories/events.py::append` 把同一份大文本存了 **2 份**
    （`raw` 整份 + `tool_input`/`tool_response` 各一份）⇒ 落盘 = 输入的 2.00 倍。
B3  `core/inject.py::InjectionDedup.seen()` **全量逐行扫** `runtime/injected-state.jsonl`
    ⇒ 线性增长（50 000 行 0.128 s，100 万行 ≈ 2.6 s）。
B4  `repairs_view.py::_pipeline_rows()` **全量逐行扫** `runtime/hook.log`，且该文件
    **永不轮转** ⇒ `matched_counts` 线性增长（50 000 行 0.184 s，100 万行 ≈ 3.7 s）。

────────────────────────────────────────────────────────────────────────
本测试要求的最小契约（刻意保持很窄，不锁死实现）
────────────────────────────────────────────────────────────────────────
C1 新增纯函数模块 `core.bounds`，暴露三个**正整数**上限：
      `MAX_STDIN_BYTES`（单次 Hook 输入上限）
      `MAX_STORED_BYTES`（单条事件落库总量上限）
      `MAX_LOG_BYTES`（`runtime/*.jsonl` 日志/状态文件上限）
C2 `core.bounds.clamp_stdin(text, limit=None) -> (text, info)`：
      `info` 含 `original_bytes` / `truncated` / `limit`；未超限时**逐字节不变**。
C3 上限必须是**运行时读取**的（不得在 import 时固化成常量），否则无法收紧 ——
      这一点由 B4 用 monkeypatch 极小值来证明。
C4 超限时：Hook 仍然 **rc=0（fail-open 不变）**、事件**仍然被记录**、
      `stdin_bytes` 仍然记**原始**字节数（可观测），只有**内容**被截断。
C5 读取侧（B3/B4）必须接受一个字节上限，且**只读不超过该上限的字节**；
      读哪一段（头/尾）由实现决定，测试不关心。
C6 截断必须**如实可查**：`stdin_bytes > len(raw)` 就是"被截断过"的证据，
      不要求任何特定标记字符串。

────────────────────────────────────────────────────────────────────────
期望结果（`a7f840c` 上）
────────────────────────────────────────────────────────────────────────
红灯 9 条：IB1 IB2 IB3 IB4 IB5 IB6 IB9 IB12 IB13 IB14
绿灯护栏 5 条：IB7 IB8 IB10 IB11（+ IB6 的 rc 侧）
"""

import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
CODE_ROOT = os.path.abspath(os.path.join(HERE, ".."))
PY = sys.executable
sys.path.insert(0, CODE_ROOT)

try:  # 让本脚本在红灯阶段也能跑完（不因 ImportError 中断）
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f"  | {detail}" if detail and not ok else ""))


def make_root():
    tmp = tempfile.mkdtemp(prefix="rslv-bounds-")
    shutil.copytree(os.path.join(CODE_ROOT, "data"), os.path.join(tmp, "data"))
    env = dict(os.environ)
    env["RESOLUTION_ROOT"] = tmp
    env["PYTHONIOENCODING"] = "utf-8"
    env.pop("NODE_OPTIONS", None)
    subprocess.run([PY, os.path.join(CODE_ROOT, "cli.py"), "init"], cwd=CODE_ROOT, env=env,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return tmp


def run_hook(root, payload, mode="record-only"):
    env = dict(os.environ)
    env["RESOLUTION_ROOT"] = root
    env["PYTHONIOENCODING"] = "utf-8"
    env.pop("NODE_OPTIONS", None)
    t0 = time.time()
    p = subprocess.run([PY, os.path.join(CODE_ROOT, "adapters", "codex", "hook.py"), mode],
                       cwd=CODE_ROOT, env=env, input=payload.encode("utf-8"),
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return p.returncode, time.time() - t0, p.stdout, p.stderr


def event(filler_bytes, twice=True):
    """构造一条 PostToolUse 事件。`twice` 时同一段填充出现在 tool_input 与 tool_response。"""
    pad = "x" * max(1, filler_bytes)
    tr = "ModuleNotFoundError: No module named 'requests'\n" + (pad if twice else "")
    return json.dumps({
        "hook_event_name": "PostToolUse", "tool_name": "Bash",
        "session_id": "s-bounds", "turn_id": "t-bounds", "tool_use_id": "call-bounds",
        "tool_input": {"command": "python app.py", "pad": pad},
        "tool_response": tr, "cwd": ".",
    }, ensure_ascii=False)


def last_event(root):
    c = sqlite3.connect(os.path.join(root, "resolution.db"))
    c.row_factory = sqlite3.Row
    row = c.execute("SELECT stdin_bytes, raw, tool_input, tool_response FROM events"
                    " ORDER BY id DESC LIMIT 1").fetchone()
    c.close()
    return row


# ═══════════════════════════════════════════════════════════════════════
# 组 0 · 接口契约（core.bounds）
# ═══════════════════════════════════════════════════════════════════════
print("== 组 0 · 接口契约 ==")
bounds = None
try:
    import core.bounds as _b
    bounds = _b
except Exception as e:                                    # 红灯阶段的正常状态
    print(f"  （core.bounds 尚不存在：{type(e).__name__}: {e}）")

LIMITS = {}
if bounds is not None:
    for nm in ("MAX_STDIN_BYTES", "MAX_STORED_BYTES", "MAX_LOG_BYTES"):
        LIMITS[nm] = getattr(bounds, nm, None)

check("IB1 core.bounds 暴露 3 个正整数上限（MAX_STDIN_BYTES / MAX_STORED_BYTES / MAX_LOG_BYTES）",
      bounds is not None
      and all(isinstance(LIMITS.get(n), int) and LIMITS.get(n) > 0
              for n in ("MAX_STDIN_BYTES", "MAX_STORED_BYTES", "MAX_LOG_BYTES")),
      f"bounds={bounds is not None} limits={LIMITS}")

clamp = getattr(bounds, "clamp_stdin", None) if bounds is not None else None
small = "abc" * 10
try:
    out_small, info_small = (clamp(small) if clamp else (None, None))
except Exception:
    out_small, info_small = (None, None)
check("IB2 clamp_stdin(未超限) 逐字节不变，info 给出 original_bytes/truncated/limit",
      out_small == small and isinstance(info_small, dict)
      and info_small.get("original_bytes") == len(small.encode())
      and info_small.get("truncated") is False and "limit" in (info_small or {}),
      f"out={None if out_small is None else len(out_small)} info={info_small}")

LIMIT = 512
big = "y" * 4096
try:
    out_big, info_big = (clamp(big, LIMIT) if clamp else (None, None))
except Exception:
    out_big, info_big = (None, None)
check("IB3 clamp_stdin(超限) 返回长度 ≤ limit，且 info 如实给出原始字节数与 truncated=True",
      isinstance(out_big, str) and len(out_big.encode()) <= LIMIT
      and isinstance(info_big, dict) and info_big.get("truncated") is True
      and info_big.get("original_bytes") == 4096,
      f"len={None if out_big is None else len(out_big.encode())} info={info_big}")
print()

# ═══════════════════════════════════════════════════════════════════════
# 组 1 · Hook 入口：上限必须是运行时可收紧的（in-process，确定性）
# ═══════════════════════════════════════════════════════════════════════
print("== 组 1 · Hook 入口上限（in-process，monkeypatch 极小值）==")
root1 = make_root()
saved_env = os.environ.get("RESOLUTION_ROOT")
os.environ["RESOLUTION_ROOT"] = root1
sys.path.insert(0, os.path.join(CODE_ROOT, "adapters", "codex"))
hookmod = None
wiringmod = None
try:
    import importlib
    hookmod = importlib.import_module("hook")
    # V2-C2：日志写入函数随接线层搬到了 adapters/wiring.py（hook.py 只剩通道）。
    wiringmod = importlib.import_module("adapters.wiring")
except Exception as e:
    print(f"  （hook 模块导入失败：{type(e).__name__}: {e}）")

payload_small = event(2048, twice=False)     # 约 4 KB


def drive_inproc(payload, limit=None):
    """in-process 驱动 Hook。

    返回 `(rc, err)`；`limit` 非 None 时**运行时**把上限收紧到该值（C3 契约）。
    若 `core.bounds` 尚不存在 ⇒ 无法收紧，返回 `err` 说明"契约未实现"，
    但**照样把事件跑进去**（这样"事件仍被记录"这条护栏与上限实现解耦）。
    """
    if hookmod is None:
        return None, "hook 模块不可导入"
    old_limit = None
    if limit is not None:
        if bounds is None or not hasattr(bounds, "MAX_STDIN_BYTES"):
            old = None
        else:
            old = bounds.MAX_STDIN_BYTES
            try:
                bounds.MAX_STDIN_BYTES = limit
            except Exception as e:
                return None, f"收紧上限失败：{type(e).__name__}: {e}"
    old_stdin, old_argv = sys.stdin, sys.argv
    try:
        sys.stdin = io.StringIO(payload)
        sys.argv = ["hook.py", "record-only"]
        return hookmod.main(), None
    except Exception as e:
        return None, f"{type(e).__name__}: {e}"
    finally:
        sys.stdin, sys.argv = old_stdin, old_argv
        if limit is not None and old is not None:
            try:
                bounds.MAX_STDIN_BYTES = old
            except Exception:
                pass


def events_count(root):
    c = sqlite3.connect(os.path.join(root, "resolution.db"))
    try:
        return c.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    finally:
        c.close()


# 基线跑一次（不收紧）—— 用于"事件仍被记录"这条护栏，与上限实现解耦
n_before = events_count(root1)
rc_base, err_base = drive_inproc(payload_small)
n_after = events_count(root1)
check("IB6 fail-open 不变：即使发生截断，事件仍被记录（events 行数 +1），不整条丢弃",
      err_base is None and n_after == n_before + 1,
      f"err={err_base} {n_before} → {n_after}")

# 收紧上限再跑一次 —— 上限必须是运行时可收紧的
LIMIT_INPROC = 512
rc_clamp, err_clamp = drive_inproc(payload_small, limit=LIMIT_INPROC)
row = last_event(root1)
raw_len = len((row["raw"] or "").encode()) if row is not None else -1
detail_clamp = err_clamp or f"raw_len={raw_len}"
check("IB4 上限在**运行时**收紧后（512 B），Hook 入库内容被截断到 ≤ 512 B"
      "（现状 583 B 全量落库）",
      err_clamp is None and 0 <= raw_len <= LIMIT_INPROC, detail_clamp)
check("IB5 截断如实可查：stdin_bytes 仍记录**原始**字节数（严格大于落盘 raw 长度）",
      row is not None and row["stdin_bytes"] > raw_len and row["stdin_bytes"] > LIMIT_INPROC,
      f"stdin_bytes={None if row is None else row['stdin_bytes']} raw_len={raw_len}")
if saved_env is None:
    os.environ.pop("RESOLUTION_ROOT", None)
else:
    os.environ["RESOLUTION_ROOT"] = saved_env
print()

# ═══════════════════════════════════════════════════════════════════════
# 组 2 · 端到端：2 MB 输入的耗时与落库体积
# ═══════════════════════════════════════════════════════════════════════
print("== 组 2 · 端到端（2 MB 输入，subprocess）==")
root2 = make_root()
payload2 = event(1024 * 1024)                  # 实际 stdin ≈ 2.1 MB
nbytes = len(payload2.encode())
rc2, dt2, so2, se2 = run_hook(root2, payload2)
row2 = last_event(root2)
stored2 = sum(len((row2[k] or "").encode()) for k in ("raw", "tool_input", "tool_response"))

TIME_BOUND = 6.0     # 宽松上界：现状 28.21 s，实现后应 ≈ 2 s（冷启动 1.4 s + 处理）
print(f"  实测：stdin={nbytes} B  rc={rc2}  端到端={dt2:.2f} s  落盘三列合计={stored2} B")
check("IB7 超大输入下 Hook 仍然 rc=0（fail-open 语义不得改变）", rc2 == 0,
      f"rc={rc2} stderr={se2[:120]!r}")
check(f"IB8 超大输入端到端耗时 ≤ {TIME_BOUND} s（现状 {dt2:.2f} s；Hook 不在关键路径上被卡死）",
      dt2 <= TIME_BOUND, f"{dt2:.2f} s > {TIME_BOUND} s")
max_stored = LIMITS.get("MAX_STORED_BYTES")
check("IB9 单条事件落库三列合计 ≤ MAX_STORED_BYTES（现状是输入的 2.00 倍）",
      isinstance(max_stored, int) and max_stored > 0 and stored2 <= max_stored,
      f"stored={stored2} limit={max_stored}")
print()

# ═══════════════════════════════════════════════════════════════════════
# 组 3 · 小事件不回归（护栏，当前应为绿）
# ═══════════════════════════════════════════════════════════════════════
print("== 组 3 · 小事件不回归（护栏）==")
root3 = make_root()
payload3 = event(4096, twice=False)            # ≈ 8 KB
rc3, dt3, so3, se3 = run_hook(root3, payload3)
row3 = last_event(root3)
raw3 = len((row3["raw"] or "").encode()) if row3 is not None else -1
check("IB10 8 KB 事件完整保留（落盘 raw 长度 == stdin_bytes，未被截断）",
      row3 is not None and raw3 == row3["stdin_bytes"] and raw3 > 0,
      f"raw={raw3} stdin_bytes={None if row3 is None else row3['stdin_bytes']}")
check("IB11 8 KB 事件端到端耗时 ≤ 4 s（小事件不受上限逻辑拖累）", dt3 <= 4.0, f"{dt3:.2f} s")

root3b = make_root()
rc3b, dt3b, _, _ = run_hook(root3b, event(1024 * 1024), mode="inject")
check("IB11b inject 模式在超大输入下同样 rc=0（两种模式都必须 fail-open）",
      rc3b == 0, f"rc={rc3b}")
print()

# ═══════════════════════════════════════════════════════════════════════
# 组 4 · 读取侧有界（去重状态 + hook.log）
# ═══════════════════════════════════════════════════════════════════════
print("== 组 4 · 读取侧有界 ==")
from core.inject import InjectionDedup  # noqa: E402
import repairs_view as V  # noqa: E402

# 4a · injected-state.jsonl：把命中行放在**文件中间**，前后都填噪声
#      → 无论实现读头还是读尾，只要"最多读 N 字节"就必然读不到中间那行
root4 = make_root()
state = os.path.join(root4, "runtime", "injected-state.jsonl")
os.makedirs(os.path.dirname(state), exist_ok=True)
NOISE = json.dumps({"session_id": "noise", "exp_id": "noise"}) + "\n"
TARGET = json.dumps({"session_id": "s-target", "exp_id": "builtin-python-dep"}) + "\n"
block = NOISE * 2000                                    # ≈ 2000 行/块
with open(state, "w", encoding="utf-8", newline="\n") as fh:
    fh.write(block)
    fh.write(TARGET)                                   # 位于 ≈ 110 KB 处
    fh.write(block)
size_state = os.path.getsize(state)

seen_bounded = None
try:
    InjectionDedup(state, max_bytes=8 * 1024)          # C5：有界
    d = InjectionDedup(state, max_bytes=8 * 1024)
    seen_bounded = d.seen("s-target", "builtin-python-dep")
except TypeError as e:
    print(f"  （InjectionDedup 不接受 max_bytes：{e}）")
except Exception as e:
    print(f"  （InjectionDedup 有界调用异常：{type(e).__name__}: {e}）")
check("IB12 InjectionDedup 支持 max_bytes，且只读 ≤ 上限（中间的命中行读不到）",
      seen_bounded is False, f"seen={seen_bounded}（现状：无参数 → 全量扫描 → True）")

# 4b · hook.log：同样把 pipeline 行放中间
root4b = make_root()
hooklog = os.path.join(root4b, "runtime", "hook.log")
os.makedirs(os.path.dirname(hooklog), exist_ok=True)
NOISE2 = json.dumps({"kind": "pass", "at": "2026-10-02T00:00:00"}) + "\n"
PIPE = json.dumps({"kind": "pipeline", "at": "2026-10-02T00:00:00",
                   "experience_id": "builtin-python-dep", "decision": "INJECT"}) + "\n"
block2 = NOISE2 * 2000
with open(hooklog, "w", encoding="utf-8", newline="\n") as fh:
    fh.write(block2)
    fh.write(PIPE)                                    # 位于 ≈ 100 KB 处
    fh.write(block2)
counts_bounded = None
try:
    counts_bounded = V.matched_counts(root4b, max_bytes=8 * 1024)
except TypeError as e:
    print(f"  （matched_counts 不接受 max_bytes：{e}）")
except Exception as e:
    print(f"  （matched_counts 有界调用异常：{type(e).__name__}: {e}）")
check("IB13 matched_counts 支持 max_bytes，且只读 ≤ 上限（中间的 pipeline 行不计）",
      counts_bounded == {},
      f"counts={counts_bounded!r}（现状：无参数 → 全量扫描 → {{'builtin-python-dep': 1}}；"
      f"不传参/TypeError ⇒ None）")

# 4c · hook.log 体积上限（轮转）
#     ★ 修正（Step 2 实现前发现）：本断言原先**绕过产品写入路径**、直接 `open(path,"a")`
#       写裸字节，然后检查文件大小 —— 任何实现都不可能让它变绿（没有谁会异步去压文件）。
#       现在改为**驱动产品自己的日志写入函数** `wiring._append`（V2-C2 随接线层搬家），契约不变、且更强。
max_log = LIMITS.get("MAX_LOG_BYTES")
root4c = make_root()
log4c = os.path.join(root4c, "runtime", "hook.log")
os.makedirs(os.path.dirname(log4c), exist_ok=True)
big_line = {"kind": "pass", "at": "2026-10-02T00:00:00", "pad": "z" * (300 * 1024)}
grow_to = (int(max_log * 1.2) if isinstance(max_log, int) and max_log > 0 else 5 * 1024 * 1024)
n_app = 0
err_app = None
if wiringmod is None:
    err_app = "wiring 模块不可导入"
else:
    try:
        open(log4c, "a", encoding="utf-8").close()   # 先落地空文件，让 getsize 可用
        while os.path.getsize(log4c) < grow_to and n_app < 200:
            wiringmod._append(log4c, big_line)
            n_app += 1
    except Exception as e:
        err_app = f"{type(e).__name__}: {e}"
size_after = os.path.getsize(log4c) if os.path.exists(log4c) else 0
check("IB14 runtime/hook.log 存在体积上限/轮转（经产品写入路径写入远超上限后不无限增长）",
      err_app is None and isinstance(max_log, int) and max_log > 0
      and 0 < size_after <= max_log * 2,
      f"size={size_after}（{n_app} 次 _append，每次约 300 KB）limit={max_log} err={err_app}")
print()

# ═══════════════════════════════════════════════════════════════════════
# 汇总
# ═══════════════════════════════════════════════════════════════════════
n_pass = sum(1 for _, c, _ in results if c)

# 实现前（红阶段）这 10 条必须红；实现后必须全绿。护栏 5 条任何时候都必须绿。
IMPL_PRESENT = any(ok for name, ok, _ in results
                   if name.split()[0] in {"IB1", "IB4", "IB9", "IB12"})
CONTRACT = {"IB1", "IB2", "IB3", "IB4", "IB5", "IB8", "IB9", "IB12", "IB13", "IB14"}
GUARDS = {"IB6", "IB7", "IB10", "IB11", "IB11b"}

phase = "实现后" if IMPL_PRESENT else "实现前（红阶段）"
still_red = [n for n, ok, _ in results if n.split()[0] in CONTRACT and not ok]
broken_guard = [(n, d) for n, ok, d in results if n.split()[0] in GUARDS and not ok]
print(f"阶段判定：{phase}（core.bounds 存在={IMPL_PRESENT}）")
print(f"契约 {len(CONTRACT)} 条未实现：{still_red or '无'}")
print(f"护栏被破坏：{[n for n, _ in broken_guard] or '无'}")
for n, d in broken_guard:
    print(f"    {n}  ← {d}")
print(f"\n===== {n_pass}/{len(results)} PASS =====")
sys.exit(0 if n_pass == len(results) else 1)
