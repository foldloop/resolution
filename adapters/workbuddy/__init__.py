"""WorkBuddy adapter package。

WorkBuddy 在注册表里**已登记且已声明可自动接入**（`REGISTRY` 第 4 位为 `True`）。

接入依据（实测，见审计目录 `V1.4-WorkBuddy-Hook-接入盘点.md` 的实测附录）：
- 用户级配置入口 = `~/.workbuddy/settings.json` 的 `hooks` 字段（实测生效）；
- 工具成功与**失败**都走 `PostToolUse`，失败信息在 `tool_response.error`；
- 回注协议 = `hookSpecificOutput.additionalContext`。

宿主专属知识全部收在 `adapter.py`；`hook.py` 只是"读 stdin → 交给接线层"的薄入口。
"""
