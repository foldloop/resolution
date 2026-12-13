"""Claude Code 宿主入口（V2.4-A）。

与另一个宿主的入口**同构**，只换适配器：

    读 stdin → Adapter.parse → wiring.prepare（夹紧+脱敏）→ Adapter.normalize
    → wiring.handle → Adapter.wrap_injection → stdout / exit 0

**行为约定**：
- 退出码恒 0（fail-open）—— 绝不阻塞宿主；
- 成功（`PostToolUse`）与失败（`PostToolUseFailure`）都从这里进同一条链路；
- 业务判定、落库、去重、闸门全在接线层，本文件一行都不重复。
"""

import os
import sys
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
CODE_ROOT = os.path.abspath(os.path.join(HERE, "..", ".."))
if CODE_ROOT not in sys.path:          # 支持 `python adapters/claude_code/hook.py` 直接运行
    sys.path.insert(0, CODE_ROOT)

from adapters import wiring                              # noqa: E402
from adapters.claude_code import adapter as claude_adapter  # noqa: E402

VALID_MODES = ("inject", "record-only")
ADAPTER = claude_adapter.ADAPTER


def main():
    argv = [a for a in sys.argv[1:] if a in VALID_MODES]
    mode = argv[0] if argv else "inject"   # 默认 = 记录 + 命中时注入

    raw, stdin_info = wiring.read_host_stdin(sys.stdin)
    host_obj = ADAPTER.parse(raw, stdin_info)
    prep = wiring.prepare(host_obj, stdin_info, mode)
    event = ADAPTER.normalize(prep.get("safe"))

    wiring.handle(
        event, mode=mode, prep=prep,
        emit=lambda text: claude_adapter.emit(ADAPTER, text),
    )
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:               # 刻意**不**用 BaseException：
        # SystemExit（sys.exit 抛的）必须正常退出，不能被当成"致命错误"记一条日志。
        wiring.log_fatal(type(e).__name__, traceback.format_exc())
        sys.exit(0)
