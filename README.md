# Resolution

**AI Agent 失败记忆层**：记录 Agent 试过什么并失败了，在它即将重复踩坑时，用最小的 Token 代价把「历史证据 + 排查方向」递回去；若属于可安全修复的依赖问题，生成结构化修复计划，**等你人工点头后**才执行并独立验证。

> **核心红线**：只提供证据，不替你下结论；**默认什么都不执行**（没有人工批准，永远停在确认闸）。  
> **极简部署**：纯 Python 3.10+ 标准库 · **零第三方依赖** · 本地运行 · 不联网不上传。

---

## 为什么需要 Resolution？

AI Coding Agent 经常在同一个报错上反复试错、空烧 Token。Resolution 把每次工具失败脱敏后沉淀为本地确定性指纹：

1. **防重复踩坑**：下次命中同类失败，直接注入 `≤ 800 tokens` 的历史证据与排查线索；
2. **安全确认闸**：即使匹配到自动修复策略，也必须经过人工确认（`confirm.py` 或 Web 后台）才会执行；
3. **跨宿主通用**：既支持 `codex` / `claude_code` / `workbuddy` 原生 Hook，也提供 **标准 MCP Server** 供 Antigravity、Cursor 等任意 MCP 客户端接入。

---

## 30 秒快速上手

### 1. 安装运行环境（无需 `pip install`）

| 平台 | 命令 | 数据目录 |
|---|---|---|
| **Windows** | 双击 `install.bat`（便携模式：`install.bat --portable`） | `%LOCALAPPDATA%\Resolution` |
| **Linux / macOS** | `sh install.sh`（便携模式：`sh install.sh --portable`） | `~/.local/share/resolution` / `~/Library/Application Support/Resolution` |

### 2. 启动本地管理后台

```bash
# Windows: 双击 start.bat
sh start.sh --open   # 打开 http://127.0.0.1:8765（仅本机可访问）
```

### 3. 接入你的 AI Agent（二选一）

#### 方式 A：通用 MCP Server（推荐，支持 Antigravity / Cursor / Claude Code / Codex）

在你的 MCP 客户端配置中加入（把路径替换为本机实际路径，如需指定数据目录可加环境变量 `RESOLUTION_ROOT`）：

```json
{
  "mcpServers": {
    "resolution-memory": {
      "command": "python",
      "args": ["/path/to/resolution/mcp_server.py"],
      "env": {
        "RESOLUTION_ROOT": "/path/to/resolution-data",
        "PYTHONUTF8": "1"
      }
    }
  }
}
```

提供六个工具：
* `record_failure`：记录失败输出，返回脱敏指纹与命中历史提示（绝不自动执行修复）；
* `query_failure_memory`：只读查询同类失败的历史次数与排查方向；
* `list_pending_repairs`：查看待人工确认的修复计划及目标动作摘要；
* `approve_repair`：支持三档授权（`once` 仅本次 / `session` 本对话当前项目 / `always_project` 始终信任当前项目），经用户确认后调用确认闸执行并验证修复；
* `reject_repair`：经用户明确拒绝后将修复计划标为终态拒绝；
* `manage_approval_policy`：查看或随时撤销已设置「始终允许」的项目白名单。

#### 方式 B：宿主原生 Hook（Codex / Claude Code / WorkBuddy）

```bash
python packaging/resolution_env.py hook install --host codex --yes
python packaging/resolution_env.py hook verify
```

> Codex 首次接入 Hook 需在 Codex 侧确认信任（或测试时使用 `codex --dangerously-bypass-hook-trust`）。

---

## 测试与验证

```bash
# 通用终端包装（任意命令失败自动记入记忆并输出历史提示）
python cli.py wrap -- pytest

# 运行 MCP Server 与指纹/CLI 测试
python tests/test_mcp_server.py
python tests/test_fingerprint.py
python tests/test_cli.py

# 运行核心演示（不联网）
python demo/run_demo.py
```

---

## 完整文档

* **完整架构、安全边界、已知限制与路线图**：[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)
* **普通用户分步安装指南**：[INSTALL.md](INSTALL.md)
* **四平台打包设计说明**：[packaging/README.md](packaging/README.md)
