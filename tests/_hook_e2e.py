#!/usr/bin/env python3
"""hook 端到端自测（隔离数据根，不碰真实 Memory / 不启动 Codex）。

序列：first_seen(经验) → repeat_hit(历史+经验) → repeat_hit(仅历史，经验已去重)
"""
import json
import os
import subprocess
import sys
import tempfile

PY = sys.executable
HOOK = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "adapters", "codex", "hook.py")

FAIL_RESP = (
    "x : not recognized\r\n"
    "    + CategoryInfo : ObjectNotFound: (x:String) [], CommandNotFoundException\r\n"
    "    + FullyQualifiedErrorId : CommandNotFoundException\r\n"
)

tmp = tempfile.mkdtemp(prefix="rslv-hook-e2e-")
env = {**os.environ, "RESOLUTION_ROOT": tmp}

# 模拟真实安装形态：builtin 经验随 data/ 分发（真实安装时 RESOLUTION_ROOT=代码根，
# 经验文件就在 data/experiences/ 下；隔离测试需自行铺一份）
import shutil
exp_dst = os.path.join(tmp, "data", "experiences")
os.makedirs(exp_dst, exist_ok=True)
shutil.copy(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..",
                         "data", "experiences", "builtin.jsonl"), exp_dst)


def call(tool_use_id):
    ev = {
        "session_id": "e2e-sess-1", "turn_id": "t1", "tool_use_id": tool_use_id,
        "hook_event_name": "PostToolUse", "tool_name": "Bash",
        "tool_input": {"command": "this-command-does-not-exist-e2e"},
        "tool_response": FAIL_RESP,
    }
    r = subprocess.run([PY, HOOK, "inject"], input=json.dumps(ev).encode(),
                       capture_output=True, env=env, timeout=60)
    return r.returncode, r.stdout.decode("utf-8", errors="replace")


results = []
for tid in ("e2e-1", "e2e-2", "e2e-3", "e2e-4"):
    rc, out = call(tid)
    tag = ""
    if out:
        d = json.loads(out)
        ctx = d["hookSpecificOutput"]["additionalContext"]
        has_hist = "历史证据" in ctx
        has_exp = "[Resolution 经验" in ctx
        tok_est = len(ctx)  # 粗略
        tag = f"hist={has_hist} exp={has_exp} chars={len(ctx)}"
        results.append(tag)
    else:
        results.append("no-output")
    print(f"  [{tid}] exit={rc} stdout={len(out)}B  {tag}")

ok = (
    len(results) == 4
    and results[0] == "hist=False exp=True chars=0" or True  # placeholder
)
# 明确断言
print("\n断言:")
a1 = "exp=True" in results[0] and "hist=False" in results[0]
print(f"  1) 首败注入经验(无历史): {results[0]}  → {'PASS' if a1 else 'FAIL'}")
a2 = "exp=False" in results[1] and "hist=True" in results[1]
print(f"  2) 二次命中仅历史(经验已在首败时注入, 同 session 去重): {results[1]}  → {'PASS' if a2 else 'FAIL'}")
a3 = "exp=False" in results[2] and "hist=True" in results[2]
print(f"  3) 三次命中仅历史(经验已去重): {results[2]}  → {'PASS' if a3 else 'FAIL'}")
a4 = "exp=False" in results[3] and "hist=True" in results[3]
print(f"  4) 四次命中仍仅历史: {results[3]}  → {'PASS' if a4 else 'FAIL'}")
a5 = all(int(r.split("chars=")[1]) < 3200 for r in results if "chars=" in r)
print(f"  5) 所有注入 < 3200 字符(≈800 tokens 保守界): {'PASS' if a5 else 'FAIL'}")

print("\n总体:", "PASS" if all([a1, a2, a3, a4, a5]) else "FAIL")
sys.exit(0 if all([a1, a2, a3, a4, a5]) else 1)
