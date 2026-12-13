"""生成 Phase 5 分析器的合成验证数据（仅用于测试分析器本身，绝不冒充真实实验）。

用法：python _make_synthetic.py
在 resolution/.syn-a 与 .syn-b 两个隔离目录中各生成一个合成会话：
  A 组（record-only）：3 次工具调用 = 失败 + 同指纹失败 + TASK_DONE
  B 组（inject）    ：4 次工具调用 = 失败 + 同指纹失败(注入) + 同指纹失败(注入后再犯) + TASK_DONE
"""

import json
import os
import shutil
import subprocess

PY = r"C:\Users\海关\.workbuddy\binaries\python\versions\3.13.12\python.exe"
HOOK = r"C:\Users\海关\WorkBuddy\2026-09-17-22-20-19\resolution\adapters\codex\hook.py"

FAIL_RESP = (
    "x : not recognized\r\n"
    "    + CategoryInfo          : ObjectNotFound: (x:String) [], CommandNotFoundException\r\n"
    "    + FullyQualifiedErrorId : CommandNotFoundException\r\n"
)


def feed(root, mode, sid, uid, command, response):
    ev = json.dumps(
        {
            "session_id": sid,
            "turn_id": "t-1",
            "tool_use_id": uid,
            "hook_event_name": "PostToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": command},
            "tool_response": response,
        }
    )
    env = {**os.environ, "RESOLUTION_ROOT": root}
    subprocess.run([PY, HOOK, mode], input=ev.encode("utf-8"), env=env, capture_output=True)


def main():
    base = r"C:\Users\海关\WorkBuddy\2026-09-17-22-20-19\resolution"
    a = os.path.join(base, ".syn-a")
    b = os.path.join(base, ".syn-b")
    shutil.rmtree(a, ignore_errors=True)
    shutil.rmtree(b, ignore_errors=True)

    # ---- A 组：record-only ----
    feed(a, "record-only", "synthetic-a", "a-exe-1", "this-command-does-not-exist-gamma", FAIL_RESP)
    feed(a, "record-only", "synthetic-a", "a-exe-2", "this-command-does-not-exist-gamma", FAIL_RESP)
    feed(a, "record-only", "synthetic-a", "a-exe-3", "echo TASK_DONE", "TASK_DONE\r\n")

    # ---- B 组：inject（第 3 次失败发生在第 2 次的注入之后 → 行为未改变的样本）----
    feed(b, "inject", "synthetic-b", "b-exe-1", "this-command-does-not-exist-gamma", FAIL_RESP)
    feed(b, "inject", "synthetic-b", "b-exe-2", "this-command-does-not-exist-gamma", FAIL_RESP)
    feed(b, "inject", "synthetic-b", "b-exe-3", "this-command-does-not-exist-gamma", FAIL_RESP)
    feed(b, "inject", "synthetic-b", "b-exe-4", "echo TASK_DONE", "TASK_DONE\r\n")

    print("合成数据已生成：.syn-a（A 条件 3 调用）、.syn-b（B 条件 4 调用）")


if __name__ == "__main__":
    main()
