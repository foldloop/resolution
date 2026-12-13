"""Phase 5 行为实验 —— 条件切换器。

用法：python phase5_setup.py A|B|restore
  A       → record-only：Resolution 正常记录失败、维护 Memory，但绝不向 Agent 注入
  B       → inject：与 A 完全相同，唯一区别是命中历史时通过 additionalContext 注入证据
  restore → 恢复第四阶段默认行为（等同 B）

两个条件共用同一 hook、同一 Memory、同一 Fingerprint 逻辑；
唯一变量 = 是否注入（这正是本实验的控制变量）。
"""

import json
import os
import shutil
import sys
import time

PY = "C:/Users/海关/.workbuddy/binaries/python/versions/3.13.12/python.exe"
HOOK = "C:/Users/海关/WorkBuddy/2026-09-17-22-20-19/resolution/adapters/codex/hook.py"
HOOKS = r"C:\Users\海关\.codex\hooks.json"
RES = r"C:\Users\海关\WorkBuddy\2026-09-17-22-20-19\resolution"
FAILURES = os.path.join(RES, "data", "failures", "failures.jsonl")
ARCHIVE = os.path.join(RES, "experiments", "memory-archive")

MODES = {
    "A": ("record-only", "条件 A：record-only（记录但不注入）"),
    "B": ("inject", "条件 B：inject（记录 + 命中注入）"),
}


def reset_memory():
    """每次实验会话前把 Memory 归档清空 —— 保证该 session 从零开始，
    两条件完全对称（第 1 次失败必 miss，第 2 次同指纹必 hit）。"""
    if os.path.exists(FAILURES):
        os.makedirs(ARCHIVE, exist_ok=True)
        dst = os.path.join(ARCHIVE, f"{time.strftime('%Y%m%d-%H%M%S')}-failures.jsonl")
        shutil.move(FAILURES, dst)
        print(f"  Memory 已归档 -> {dst}")
    else:
        print("  Memory 本身为空，无需归档")


def main():
    cond = sys.argv[1] if len(sys.argv) > 1 else ""
    if cond == "restore":
        mode = "inject"
        desc = "第四阶段默认行为（= 条件 B）"
        reset = False
    elif cond in MODES:
        mode, desc = MODES[cond]
        reset = True
    else:
        print("用法: python phase5_setup.py A|B|restore")
        raise SystemExit(1)

    print(f"切换条件: {desc}")
    if reset:
        reset_memory()

    hooks = {
        "description": f"Phase 5 行为实验 - {desc}。验证完成后应移除。",
        "hooks": {
            "PostToolUse": [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": f"{PY} {HOOK} {mode}",
                        }
                    ]
                }
            ]
        },
    }
    with open(HOOKS, "w", encoding="utf-8") as f:
        json.dump(hooks, f, ensure_ascii=False, indent=2)
    print(f"已切换: {desc}")
    print(f"  hooks.json -> PostToolUse: hook.py {mode}")


if __name__ == "__main__":
    main()
