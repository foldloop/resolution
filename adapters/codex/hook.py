"""Codex 宿主入口（V2 第二阶段 · C2 后）。

迁移前这个文件同时干六件事（事件翻译 / 夹紧脱敏 / 落库 / 推进链路 / 注入编排 / 日志），
现在只剩**一条通道**：

    读 stdin → Adapter.parse → wiring.prepare（夹紧+脱敏）→ Adapter.normalize
    → wiring.handle（记录/推进/闸门/记忆）→ Adapter.wrap_injection → stdout / exit

**行为与迁移前逐字一致**：退出码恒 0（fail-open）、stdout 载荷的键序与字段名不变、
`runtime/hook.log` 的行类型与字段不变。本文件是 `~/.codex/hooks.json` 里配置的那个路径，
**路径不能变**。
"""

import sys
import os
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
CODE_ROOT = os.path.abspath(os.path.join(HERE, "..", ".."))
sys.path.insert(0, CODE_ROOT)

from adapters import wiring                       # noqa: E402  （接线层：与宿主无关）
from adapters.codex import adapter as codex_adapter  # noqa: E402

VALID_MODES = ("inject", "record-only")
ADAPTER = codex_adapter.ADAPTER


def _fatal(obj):
    """最外层兜底：绝不让宿主看到 traceback（fail-open 的最后一道）。"""
    wiring.log_fatal(obj.get("err"), obj.get("tb"))


def main():
    argv = [a for a in sys.argv[1:] if a in VALID_MODES]
    mode = argv[0] if argv else "inject"   # 默认 = 第四阶段行为

    raw, stdin_info = wiring.read_host_stdin(sys.stdin)
    host_obj = ADAPTER.parse(raw, stdin_info)
    prep = wiring.prepare(host_obj, stdin_info, mode)
    event = ADAPTER.normalize(prep.get("safe"))

    wiring.handle(
        event, mode=mode, prep=prep,
        emit=lambda text: codex_adapter.emit(ADAPTER, text),
    )
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:               # 刻意**不**用 BaseException：
        # SystemExit（sys.exit 抛的）必须正常退出，不能被当成"致命错误"记一条日志。
        _fatal({"err": type(e).__name__, "tb": traceback.format_exc()})
        sys.exit(0)
