# 安装说明（普通用户向）

> Resolution = 给你的 AI Agent 装的"失败记忆"：它踩过的坑会记下来，下次遇到同样的坑，
> 不用你再解释一遍。**只在你自己的电脑上跑，不联网、不注册、不上传任何东西。**

**先做什么**：按你的系统选一节，做完再跳到「启动」和「接入 Codex」。

| 你的系统 | 跳到 |
|---|---|
| Windows | [二、Windows 安装](#二windows-安装) |
| Linux | [三、Linux 安装](#三linux-安装) |
| macOS | [四、macOS 安装](#四macos-安装) |
| 想直接用源码 / 开发 | [README §零.5](README.md) |

---

## 一、需要什么

| 项 | 要求 |
|---|---|
| Python | **3.10 或更高**（唯一硬要求） |
| 依赖 | **无** —— 不需要 `pip install` 任何东西 |
| 网络 | **不需要** —— 安装和运行都不联网 |
| 权限 | 只写自己的用户目录，不需要管理员 |

检查 Python：打开终端（Windows 用 PowerShell / CMD，macOS / Linux 用 Terminal）输入：

```console
python --version          # Windows
python3 --version         # macOS / Linux
```

能看到 `3.10` 以上就行。没有的话去 <https://www.python.org/downloads/> 下载；
**Windows 安装时务必勾选 `Add python.exe to PATH`**，否则后面会提示"没找到 python"。

---

## 二、Windows 安装

1. 打开 `resolution` 文件夹
2. **双击 `install.bat`**
   它会：检测 Python → 建独立运行环境 → 初始化数据 → 装完自检 →
   列出检测到的 Agent 并**让你选择接入哪些**（选择后**先预览将改什么、再确认、
   写后自动验证、验证不通过自动还原**）
3. 看到 `装完自检 : OK  schema=3 内置经验=8 ...` 就是好了

| 想做的事 | 双击这个 |
|---|---|
| 安装 / 重装 | `install.bat` |
| 启动管理后台 | `start.bat` |
| 卸载 | `uninstall.bat` |

接入某个 Agent 不必单独找脚本：安装时会被询问并让你多选；
也可以重跑 `install.bat --with-agent codex --yes`，或命令行
`python packaging\resolution_env.py hook install --host codex`。

### Portable 便携方式（免安装）

`install.bat --portable`（Linux / macOS：`sh install.sh --portable`）。

和安装版的区别只有**数据放在哪**：便携版放在代码根下的 `user-data\`，
不写用户目录 —— 所以整个文件夹可以拷到 U 盘，换台电脑（有 Python 即可）接着用。

> 便携模式与安装模式的数据是**两份**，互不相通。
> 不确定当前用的是哪份？跑 `python packaging\resolution_env.py info` 看"数据根"。

### 命令行等价写法（想复制粘贴用这些）

```bat
python packaging\resolution_env.py setup             :: 安装（幂等）
python packaging\resolution_env.py setup --with-agent codex  :: 安装并接入 Codex
python packaging\resolution_env.py start --open      :: 启动后台
python packaging\resolution_env.py hook install --host codex   :: 单独接入 Codex
python packaging\resolution_env.py uninstall         :: 卸载
```

---

## 三、Linux 安装

在 `resolution` 目录下：

```bash
sh install.sh          # 幂等：重复执行只补缺，不会覆盖数据
sh start.sh --open     # 启动后台并打开浏览器
sh uninstall.sh        # 卸载（加 --yes 免询问）
```

安装时想一并接入 Codex：`sh install.sh --with-agent codex --yes`

- 独立运行环境：`<数据根>/venv`
- 数据根默认 `~/.local/share/resolution`（遵循 XDG 规范；用 `XDG_DATA_HOME` 可覆盖）
- ⚠️ 本仓库不保存可执行位（`core.fileMode=false`）⇒ 请用 `sh <脚本>` 调用，
  或先执行一次 `chmod +x *.sh`

装不上虚拟环境也没关系（例如 Debian 忘了装 `python3-venv`）——
程序会自动回退用系统 Python，因为**运行时零第三方依赖**，功能不受影响。

---

## 四、macOS 安装

和 Linux 完全一样（同一套脚本逻辑）：

```bash
sh install.sh
sh start.sh --open
sh uninstall.sh
```

- **Apple Silicon 与 Intel 都支持** —— 脚本只用系统自带的 `/bin/sh` 和 `python3`，
  不含任何预编译二进制，因此没有架构适配问题
- 数据根：`~/Library/Application Support/Resolution`
- 建议 `brew install python3`；系统自带的 `python3` 也能用，
  但**不要**用已被新版 macOS 移除的 `python` 命令

---

## 五、启动管理后台

| 平台 | 命令 |
|---|---|
| Windows | 双击 `start.bat` |
| Linux | `sh start.sh --open` |
| macOS | `sh start.sh --open` |
| 源码 | `python cli.py serve` |

浏览器打开 <http://127.0.0.1:8765>（只监听本机回环）。页面里有 6 个页签：

| 页签 | 看什么 |
|---|---|
| 概览 | 捕获失败 / 成功修复 / 待确认 / 学习经验 四项指标、可信度分布、最近决策 |
| 修复 | 每条修复的完整时间线与"为什么是这个决策" |
| 经验 | 三组经验（内置 / 本地 / 学到的），可新建、编辑、删除 |
| 失败 | 已捕获的失败指纹，可清理 |
| 生命周期 | 每条经验的"一生"：学来 → 被命中几次 → 进过几次确认闸 → 结局 |
| Agent | 管理接入：一键装 / 卸、查看每个 Agent 的健康状态 |

> **界面关掉不影响采集** —— 记录是由你的 Agent 调起本机脚本完成的，跟这个网页无关。
> 端口被占用时加 `--port 8766` 换一个。

---

## 六、接入 Codex

### 方式 A：自动（推荐，有预览、有备份、有回滚）

```bat
:: Windows
python packaging\resolution_env.py hook plan                 :: 先只看：改哪个文件、哪一段
python packaging\resolution_env.py hook install --host codex :: 确认后写入
python packaging\resolution_env.py hook verify               :: 自检

:: 或者装的时候一步到位：python packaging\resolution_env.py setup --with-agent codex
:: Windows 用户等价写法：install.bat --with-agent codex --yes
```

```bash
# Linux / macOS
python3 packaging/resolution_env.py hook plan
python3 packaging/resolution_env.py hook install --host codex
python3 packaging/resolution_env.py hook verify
```

### 方式 B：手工粘贴

运行 `python cli.py init`，它会**直接把该复制的 `~/.codex/hooks.json` 打印出来**
（连你本机的绝对路径都填好了），照着贴即可。原文长这样，`<绝对路径>` 换成你的仓库路径：

```json
{
  "hooks": {
    "PostToolUse": [
      { "hooks": [ {
          "type": "command",
          "command": "python <绝对路径>/resolution/adapters/codex/hook.py inject"
        } ] }
    ]
  }
}
```

- `inject` = 记录 + 命中时注入（默认）；`record-only` = 只记录、绝不注入
- Hook 是 **fail-open** 的：Resolution 崩了 / 超时 / 输出非法，Codex 一律放行
- **Claude Code** 同理：`--host claude_code`，配置文件是 `~/.claude/settings.json`

### 安装器**不会**做的事（重要）

- ❌ 不开机自启（不写启动文件夹 / 注册表 / 计划任务）
- ❌ 不启动 Web、不启动你的 Agent
- ❌ 不联网

### 它**只**会做的事

- 只修改 `~/.codex/hooks.json` 或 `~/.claude/settings.json` 里**属于 Resolution 的那一条**
- 改之前先生成备份（`hooks.json.bak-时间戳`）
- 写入是**原子的**：先写临时文件再整体替换，不会留下"写了一半"的坏配置
- 装完立刻自检；自检不过（解释器或脚本不存在等）⇒ **自动还原**

> ⚠️ **已知前提**：Codex 对 Hook 有"信任"门禁，首次接入后需要你在 Codex 侧确认信任
> （CLI 可用 `codex --dangerously-bypass-hook-trust` 临时跳过）。
> 这是宿主自身的安全策略，与 Resolution 无关。

---

## 七、怎么确认它真的在干活

1. 在 Codex（或 Claude Code）里让它跑一条**会失败**的命令，例如执行一个不存在的命令
2. 等它失败后，打开 <http://127.0.0.1:8765>（或运行 `python cli.py status`）
3. 应当看到：
   - 「已捕获失败」+1
   - 那条经验在「经验」页的「命中」列 +1
   - 「生命周期」页里那条经验的时间线出现"被命中 1 次"

> 认不出的失败类型**不会被记录**（比如 Python 的 `RuntimeError` 目前不在识别清单里）。
> 这是设计如此：认不出就如实不猜，不编造原因。

---

## 八、卸载

| 平台 | 命令 |
|---|---|
| Windows | 双击 `uninstall.bat` |
| Linux | `sh uninstall.sh` |
| macOS | `sh uninstall.sh` |

**卸载只删运行数据（运行环境 / 数据库 / 日志 / 种子副本），不删代码目录。**

想同时让 Agent 不再调用 Resolution：

```bat
python packaging\resolution_env.py hook uninstall --host codex --yes
```

卸载完可以立刻重新安装，不需要任何手工清理。

其它常用命令：

```bat
python adapters\installer.py verify                  :: 只看状态，不改任何东西
python adapters\installer.py plan                    :: 预览"将会改什么"，只读
python adapters\installer.py rollback --host codex   :: 用最近的备份还原
```

---

## 九、常见问题

| 症状 | 原因与处理 |
|---|---|
| 双击 `.bat` **一闪而过** | 没装 Python，或没勾 `Add python.exe to PATH`。装完**重开**窗口再试 |
| 提示"没找到 python" | 同上；也可试 `py -3` 代替 `python` |
| Linux/macOS 报 `Permission denied` | 本仓库不保存可执行位 ⇒ 用 `sh packaging/<平台>/install.sh` |
| Linux 报 `ensurepip is not available` | 缺 venv 模块（`sudo apt install python3-venv`）。装不上也不影响：程序会自动回退系统 Python |
| 启动报**端口被占用** | 已有后台在跑（直接用），或换端口：加 `--port 8766` |
| 装完自检显示 `异常` | 配置里指向的解释器或脚本不存在。跑 `python adapters\installer.py verify` 看原因 |
| 换了机器 / 改了目录后失效 | 配置里是**绝对路径**。重跑一次接入即可指向新位置 |
| 状态显示 `未安装` | 那个 Agent 还没装，或配置文件不在预期位置（跑 `plan` 看它要改哪个路径） |
| 页面数字全是 0 | 服务与 Hook 指向的**数据根不同**。对比启动横幅里的 `data-root` 与 `cli.py status` |
| 装完没有任何记录 | 确认 Agent 真的会回调 hook（`verify` 显示 `已连接`）；只记录**工具调用失败** |
| 想要一个完全干净的起点 | 卸载后重装即可；或删掉数据根里的 `resolution.db*` 与 `runtime/`（会丢历史，内置经验会重播） |
| 当前数据根在哪 | `python packaging\resolution_env.py info` |

---

## 十、文件都在哪

**代码目录（安装过程不往里写）**

| 位置 | 是什么 |
|---|---|
| `packaging/` | 四平台安装脚本（薄壳）+ 共用逻辑 `resolution_env.py` |
| `data/experiences/builtin.jsonl` | 8 条内置经验（只读种子） |
| `signatures/rules.json` | 失败识别规则表（只读） |

**运行数据目录（卸载时删的就是它）**

| 位置 | 是什么 |
|---|---|
| `<数据根>/resolution.db` | 你的失败历史（**不进 git**、不提交、不联网） |
| `<数据根>/runtime/` | 内部日志（判定过程、注入记录） |
| `<数据根>/venv/` | 独立运行环境 |
| `<数据根>/data/` | 种子副本 |

数据根默认位置：Windows `%LOCALAPPDATA%\Resolution` ·
macOS `~/Library/Application Support/Resolution` ·
Linux `~/.local/share/resolution` · 便携模式 `<代码目录>\user-data`。

**Agent 配置（安装器只加自己那一条）**

| 位置 | 是什么 |
|---|---|
| `~/.codex/hooks.json` | Codex 的钩子配置 |
| `~/.claude/settings.json` | Claude Code 的钩子配置 |
