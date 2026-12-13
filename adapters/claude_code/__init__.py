"""Claude Code adapter package（V2.4-A）。

与已接入的那位宿主相比，Claude Code 有两处实质差异，全部收在这个包里：
  ① **失败是独立事件**（`PostToolUseFailure`），工具成功才走 `PostToolUse`；
  ② **工具结果是对象**（Bash 给 `{stdout, stderr, interrupted, isImage}`），不是字符串。
接线层与 core 完全不需要知道这两件事。
"""
