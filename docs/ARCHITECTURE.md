# Resolution

**AI Agent 失败记忆层**：记录 Agent 试过什么并失败了，在它即将重复时，用最小的 Token 代价
把「历史证据 + 排查方向」递回去；当失败属于可安全修复的类型时，生成一份**结构化修复计划**，
**等你点头之后**才执行，并由独立的一层验证修复是否真的成立。

> 只提供证据，不提供结论。
> **默认什么都不执行** —— 没有人工批准，计划永远停在确认闸。

**V1** · 本地运行 · 不联网 · 只用 Python 标准库。

> 状态：**V1 可交付**（2026-10-03，HEAD `33d2369`）。全量回归 34/34 通过；
> 已知非阻断问题见 §十三，下一步路线见 §十五。

---

## 零、安装方式（先看这里）

**先选平台，再照做。** 四种方式装出来的东西完全一样，区别只在"谁帮你建环境、数据放哪"。

| 平台 | 推荐方式 | 入口 | 运行数据放在哪 |
|---|---|---|---|
| **Windows** | 一键安装（双击） | `install.bat` | `%LOCALAPPDATA%\Resolution` |
| **Windows** · 便携 | 免安装 Portable | `install.bat --portable` | `resolution\user-data\`（可整体拷走） |
| **Linux** | install.sh | `sh install.sh` | `~/.local/share/resolution` |
| **macOS** | install.sh（与 Linux 同一份） | `sh install.sh` | `~/Library/Application Support/Resolution` |
| **源码**（开发者） | 手动 | `python cli.py init` → `python cli.py serve` | 代码目录（可用 `RESOLUTION_ROOT` 改） |

**三个动作、三组文件，根目录直接可见：**

| 想做的事 | Windows | Linux / macOS |
|---|---|---|
| 安装（幂等，可反复执行） | `install.bat` | `sh install.sh` |
| 启动管理后台 | `start.bat` | `sh start.sh` |
| 卸载（只删运行数据） | `uninstall.bat` | `sh uninstall.sh` |

> 六个入口都只是**薄壳**：它们只做"找到 Python → 转发"，
> 真正的逻辑全在 `packaging/resolution_env.py` 里（四平台共用一份）。
> 安装器调用的全是项目**既有**入口（`cli.py init` / `serve.py` / `adapters/installer.py`），
> 不改任何核心逻辑。

### 0.0 安装过程中会发生什么

1. **检测 Python**（3.10+）——没有的话给三行下载指引，不会瞎报错；
2. **安装**：建一个私有运行环境 + 初始化本地数据库（**不需要 pip、不需要管理员、不联网**）；
3. **列出检测到的 Agent**，并**让你选**要接入哪些（回车 = 都不接，安全默认）；
4. **接入前先给你看"将要修改什么"**（改哪个文件、保留几条别人的配置）；
5. 你确认后才写入：**写前备份 → 原子写入 → 写后自动验证 → 验证不通过自动还原**；
6. 只改**对应 Agent 自己的**配置条目，不碰别人的、不碰 `data`、不开机自启、不自动启动 Web。

### 0.1 系统要求

| 项 | 要求 |
|---|---|
| Python | **3.10 或更高**（唯一硬要求） |
| 依赖 | **无** —— 运行时纯标准库，**不需要 `pip install`** |
| 网络 | **不需要** —— 安装与运行都不联网 |
| 磁盘 | 约 50 MB（项目 + 独立运行环境 + 数据库） |
| 权限 | 只写自己的用户目录，**不需要管理员** |

检查 Python：终端输入 `python --version`（macOS / Linux 通常用 `python3 --version`）。
没有的话去 <https://www.python.org/downloads/> 下载；**Windows 安装时务必勾选
`Add python.exe to PATH`**。

### 0.2 Windows

1. 拿到 `resolution` 文件夹（zip 解压或 git clone）
2. **双击 `install.bat`**
   检测 Python → 建独立运行环境 → 初始化数据 → 装完自检 →
   列出检测到的 Agent 并让你**选择接入哪些**（选择后**先预览、再确认、写后自动验证**）
3. **双击 `start.bat`** → 浏览器自动打开 <http://127.0.0.1:8765>
4. 卸载：**双击 `uninstall.bat`**（只删运行数据，代码目录不动）

也可以不选 Agent、过后再单独接：命令行
`python packaging/resolution_env.py hook install --host codex`
（或 `sh install.sh --with-agent codex --yes` 重跑一次安装）。

**Portable 便携方式**：`install.bat --portable`（Linux / macOS 用 `sh install.sh --portable`）
把数据放在代码根下的 `user-data/`，**不写**用户目录 ——
整个文件夹拷到 U 盘，换台电脑（有 Python 即可）接着用。
注意便携模式与安装模式的数据是**两份**，互不相通；看一眼数据根即可确认当前用的是哪份。

### 0.3 Linux

```bash
cd resolution
sh install.sh          # 幂等：重复执行只补缺，不覆盖数据
sh start.sh --open     # 浏览器打开 127.0.0.1:8765
sh uninstall.sh        # 卸载（加 --yes 免询问）
```

安装时想一并接入 Codex：`sh install.sh --with-agent codex --yes`

- 独立运行环境：`<数据根>/venv`
- 数据根默认 `~/.local/share/resolution`（遵循 XDG；用 `XDG_DATA_HOME` 可覆盖）
- ⚠️ 本仓库 `core.fileMode = false`，git **不保存可执行位** ⇒ 请用 `sh <脚本>` 调用，
  或先执行一次 `chmod +x *.sh`

### 0.4 macOS

```bash
cd resolution
sh install.sh
sh start.sh --open
sh uninstall.sh
```

- **与 Linux 是同一份脚本**：只用系统自带的 `/bin/sh` + `python3`，
  不含任何预编译二进制，因此 Apple Silicon 与 Intel 都不存在架构适配问题
- 数据根：`~/Library/Application Support/Resolution`
- 建议 `brew install python3`；系统自带的 `python3` 也能用，
  但**不要**用已被 macOS 移除的 `python` 命令

### 0.5 源码安装（开发者）

```bash
git clone <repo-url> resolution && cd resolution
python -m venv .venv
. .venv/bin/activate            # Windows: .venv\Scripts\activate
# 运行时零第三方依赖 —— 这里不需要 pip install
python cli.py init              # 建库 + 播种 8 条内置经验（幂等）
python cli.py status            # 四项指标 + 结构自检 + Hook 状态
python cli.py serve             # 管理后台 http://127.0.0.1:8765
```

卸载（源码方式）：删掉 `.venv/`、`resolution.db*`、`runtime/` 即可；
数据根若改过 `RESOLUTION_ROOT`，删那个目录。

跑测试（**唯一**用到第三方依赖的场景，仅测试需要 `requests`）：

```bash
pip install requests
python tests/test_pipeline.py            # 单个
for f in tests/test_*.py; do python "$f"; done   # 全部
```

开发模式数据根默认就是代码目录（`resolution.db` 与 `runtime/`），
两者都已在 `.gitignore` 里 —— 跑一次 Hook 不会弄脏你的仓库。

### 0.6 启动

| 平台 | 命令 |
|---|---|
| Windows | 双击 `start.bat` |
| Linux | `sh start.sh --open` |
| macOS | `sh start.sh --open` |
| 源码 | `python cli.py serve` |

**Web 地址：<http://127.0.0.1:8765>**（只监听回环；`--port N` 换端口，`--port 0` 由系统分配）。
五个页面，全部只读展示 + 少量写操作：

| 页面 | 看什么 | 能做什么 |
|---|---|---|
| **Dashboard** | 捕获失败 / 成功修复 / 待确认 / 学习经验 四项指标、可信度分布、最近决策（含解释） | 只读 |
| **Repairs** | 每条修复的 Repair Timeline + 「为什么是这个 Decision」 | 只读（**批准/执行只能在本地 CLI**） |
| **Experiences** | `learned` / `local` / `builtin` 三组，带可信度徽章与统计 | 新建 / 编辑 / 删除 local、导入导出 |
| **Failures** | 已捕获的失败指纹 | 清理（二次确认） |
| **生命周期** | **每条经验的一生**：学来/刷新时刻（秒级）→ 被命中次数 → 进过几次确认闸 → 结局 → 溯源 → 策略状态 | 只读（可筛选：刷新过 / 从未命中 / 策略缺失非法 / learned） |

不想接 Hook、只想先看效果：

```bash
python demo/run_demo.py   # 端到端演示：自带数据根、不联网，末尾打印可手动复跑的 CLI 命令
```

### 0.7 卸载

| 平台 | 命令 |
|---|---|
| Windows | 双击 `uninstall.bat` |
| Linux | `sh uninstall.sh` |
| macOS | `sh uninstall.sh` |
| 源码 | 直接删掉 `resolution.db*`、`runtime/`、`.venv/` |

**卸载只删运行数据，绝不删代码目录**。Agent 的 Hook 配置默认**保留** ——
要一并撤销见 0.8。卸载完可以立刻重新安装，不需要任何手工清理。

### 0.8 Codex Hook 配置

两种方式，**推荐第一种**（有预览、有备份、有回滚）：

```bash
# ① 自动接入（推荐）
python packaging/resolution_env.py hook plan      # 只预览：改哪个文件、哪一段
python packaging/resolution_env.py hook install --host codex
python packaging/resolution_env.py hook verify    # 自检

# 或者装的时候一步到位：sh install.sh --with-agent codex
# Windows 用户等价写法：install.bat --with-agent codex --yes
```

```bash
# ② 手工粘贴：把 init 打印出来的那段（已填好绝对路径）贴进 ~/.codex/hooks.json
python cli.py init
```

手工配置的原文长这样，`<绝对路径>` 换成你的仓库路径：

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

- `inject` = 记录 + 命中时注入（默认行为）
- `record-only` = 只记录、绝不注入（做对照实验用）
- Hook 是 **fail-open** 的：Resolution 崩了 / 超时 / 输出非法，Codex 一律放行
- 撤销：`python packaging/resolution_env.py hook uninstall --host codex --yes`

**Claude Code** 同理，把 `--host` 换成 `claude_code`（配置文件 `~/.claude/settings.json`）。

> ⚠️ 已知前提：Codex 对 Hook 有"信任"门禁，首次接入后需要你在 Codex 侧确认信任
> （CLI 可用 `codex --dangerously-bypass-hook-trust` 临时跳过）。这与 Resolution 无关，
> 是宿主自身的安全策略；详见 §十三。

### 0.9 常见问题

| 症状 | 原因与处理 |
|---|---|
| 双击 `.bat` **一闪而过** | 没装 Python，或没勾 `Add python.exe to PATH`。装完**重开**窗口再试 |
| Windows 报 `Python was not found` | 同上；也可用 `py -3` 代替 `python` |
| Linux/macOS 报 `Permission denied` | 本仓库不保存可执行位 ⇒ 用 `sh install.sh` |
| Linux 报 `ensurepip is not available` | 缺 venv 模块：`sudo apt install python3-venv`（Debian/Ubuntu）。装不上也不影响 —— 程序会自动回退系统 Python，因为运行时零依赖 |
| 启动报**端口被占用** | 已有后台在跑（直接用），或换端口：加 `--port 8766` |
| 页面全是 0 / 看不到刚发生的失败 | 服务与 Hook 指向的**数据根不同**。对比启动横幅里的 `data-root` 与 `cli.py status` 里的"数据根" |
| Hook 显示"未生效" | 工作区被改名/移动过 ⇒ `~/.codex/hooks.json` 里的绝对路径过期了。重跑一次 `python packaging/resolution_env.py hook install --host codex`（或 `install.bat --with-agent codex --yes`） |
| 想清空历史重来 | 卸载后重装即可；或删掉数据根下的 `resolution.db*` 与 `runtime/`（`data/` 里的种子文件别删） |
| 怎么知道当前数据根在哪 | `python packaging/resolution_env.py info` |

### 0.10 开发者说明

- 架构与三层边界见 **§二**；目录职责见 **§十一**；测试与契约见 **§十**
- 打包细节（为什么用薄壳而不是各平台各写一套、`.bat` 为什么必须纯 ASCII）见
  [`packaging/README.md`](packaging/README.md)
- **新增一个宿主（Agent）** = 实现 `adapters/base.py` 的契约 + 在
  `adapters/registry.py` 的 `REGISTRY` 里加一行；`core/`、`pipeline`、`doctor`、
  `installer`、网页**一行都不用改**，见 §二


---

## 一、它解决什么问题

Agent 会反复踩同一个坑。它记不住上次失败过、为什么失败、试过什么没用。

Resolution 挂在 Codex 的 `PostToolUse` 钩子上，做四件事：

1. **认得出**：把一次工具失败压成稳定的 **Failure Fingerprint**（只用异常类名 / 错误码 /
   稳定标识，不用自然语言 —— 中文错误文本在传递中会损坏）；
2. **记得住**：按指纹聚合历史（出现次数、首次 / 上次时间、证据摘要）；
3. **说得清**：命中经验时，把「常见原因 / 建议检查 / 排查方向」注入 Agent 上下文，**不下结论**；
4. **修得稳**：对**已被人工授权**的类别，走
   `诊断 → 决策 → 计划 → 人工确认 → 执行 → 独立验证 → 沉淀经验`。

---

## 二、架构

```
                         ┌─────────────────────────── 宿主（Codex CLI）──────────────────────────┐
                         │  PostToolUse 事件（JSON，含 tool_input / tool_response）              │
                         └───────────────────────────────┬──────────────────────────────────────┘
                                                         │ stdin
┌────────────────────────────────────────────────────────▼──────────────────────────────────────┐
│ adapters/codex/hook.py          唯一的宿主适配层：事件 ↔ 内部事件 的翻译与 I/O                │
│   · 脱敏 → 存原始证据 → 指纹 → Memory 更新 → 注入（受轴 1 闸门约束）→ Pipeline 推进           │
│   · fail-open：任何异常都 exit 0 且不输出，绝不阻塞 Agent                                      │
└────────────────────────────────────────────────────────┬──────────────────────────────────────┘
                                                         │ 纯函数调用（无 I/O）
┌────────────────────────────────────────────────────────▼──────────────────────────────────────┐
│ core/   （业务逻辑，与宿主无关）                                                                │
│                                                                                                │
│   fingerprint ──► memory ──► inject            证据层：认得准 / 记得住 / 说得清                 │
│                                                                                                │
│   diagnosis ─┬─► decision ──► repair_plan ──► executor ──► verifier      修复层（一条直线）     │
│   (5C)       │   (5D 两轴)     (5E)            (5F)         (5G)                                │
│              │      ▲                                                      │                   │
│              │      │                ┌──────────────────────────────┐      │                   │
│              └──────┴── experience ──┤  confirmation（确认闸，纯状态机）    │                   │
│                            │         └──────────────────────────────┘      │                   │
│                            │                     ▲                          │                   │
│                            └── experience_builder ┴───── pipeline（编排）────┘                   │
│                                  (M2：VERIFIED → 新经验)                                        │
│                                                                                                │
│   store/   SQLite（WAL）：events / failures / experiences / repair_attempts / repair_results      │
└────────────────────────────────────────────────────────┬──────────────────────────────────────┘
                                                         │
        ┌────────────────────────────────────────────────┴──────────────────────────────┐
        │ 两个**只读/人驱动**的入口（都不参与 Agent 主链路，关掉它们插件照常工作）        │
        │                                                                               │
        │  cli.py            统一命令行（init / status / failures / repairs / confirm /   │
        │                    experiences / export / serve / demo）                       │
        │  serve.py          本地管理后台 127.0.0.1:8765（Dashboard / Repairs /          │
        │                    Experiences / Failures / 生命周期）—— 只消费已有数据，       │
        │                    GET 无副作用，写操作要管理请求头                           │
        └───────────────────────────────────────────────────────────────────────────────┘
```

**三层铁律（Step 5H 起）**

| 边界 | 含义 |
|------|------|
| `AUTO_FIX ≠ EXECUTE` | 5D 给出 `AUTO_FIX` 只表示"允许进入 5E 生成计划" |
| `READY ≠ CONFIRMED` | 计划结构完备 ≠ 已被授权执行；执行需要可信的人工确认信号 |
| `EXECUTED ≠ VERIFIED` | 进程退出码 0 ≠ 修复成立；成立与否由 5G 独立判定 |

**5D 的两条正交轴**（Step 5D-R4）

```
轴 1 ContextVerdict : SILENT  <  DISPLAY  <  INJECT    往 Agent 上下文放不放东西
轴 2 RepairVerdict  : DENY    <  ALLOW                 允不允许进入修复链路
唯一蕴含方向：ALLOW ⟹ INJECT（反向不成立）
AUTO_FIX  ⟺  轴 2 == ALLOW
```

用执行风险去封顶"要不要给排查方向"是错的（权限 / Git / 版本冲突恰恰最需要方向），
所以两者被彻底拆开。

**适配层：一套统一接口，加宿主不改核心（M8）**

```
宿主 ──► 适配器（adapters/<host>/） ──► 接线层（wiring） ──► core
        翻译 + 归一化                  编排/记录/闸门        业务判定（与宿主无关）

adapters/registry.py  注册层：宿主名单的**唯一来源** + 统一门面
    REGISTRY      已登记的宿主（Codex / Claude Code / WorkBuddy）
    discover()    {名字: UnifiedAdapter}
    UnifiedAdapter.detect() / status() / install() / uninstall() / verify()
```

- **加一个宿主** = 实现 `adapters/base.py` 契约 + 在 `REGISTRY` 加一行；
  `core/`、`pipeline`、`doctor`、`installer`、网页**一行不改**；
- 统一门面是**包装**，不是逼每个适配器各写一遍安装代码 —— 写操作**一律委托**
  `adapters/installer`（唯一经过发行安全测试的写路径）；
- **WorkBuddy**：已接入。用户级配置在 `~/.workbuddy/settings.json` 的 `hooks` 字段；
  工具成功与失败都走 `PostToolUse`（失败信息在 `tool_response.error`）；
- 跨平台：注册层不出现任何平台专属路径。

---

## 三、安装

> **普通用户请直接看 §零「安装方式」** —— 那里有四平台的推荐入口（Windows 一键安装 /
> Linux / macOS / 源码）。本节保留最手工的做法，供需要完全掌控每一步的人使用。

前置：**Python 3.10+**（开发与验证使用 3.13）。没有其他依赖，不需要 `pip install` 任何东西。

```bash
git clone <repo-url> resolution
cd resolution

python cli.py init        # 初始化数据根：建库 + 播种 8 条内置经验
python cli.py status      # 看状态
python cli.py serve       # 打开管理后台 http://127.0.0.1:8765（可选）
```

`init` 是**幂等**的：数据根里已经有内置经验种子就不动它，重复执行不会覆盖任何数据。
它还会**直接把该复制的 `~/.codex/hooks.json` 打印出来**（连你本机的绝对路径都填好了），
照着贴即可；同时提醒"默认不执行任何修复"。

### 接入 Codex（`~/.codex/hooks.json`）

把下面这段里的 `<绝对路径>` 换成你的仓库路径（也可以直接抄 `init` 的输出）：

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

- `inject` = 记录 + 命中时注入（默认行为）
- `record-only` = 只记录、绝不注入（做对照实验用）

Hook 是 **fail-open** 的：Resolution 崩了 / 超时 / 输出非法，Codex 一律放行。

### 数据根

默认 = 代码目录。也可以用 `--root <路径>` 或环境变量 `RESOLUTION_ROOT` 指到别处
（测试与演示就是这么隔离的）：

```bash
python cli.py --root D:\my-resolution-data status
```

---

## 四、第一次运行

```bash
# 1) 看一眼家底
python cli.py status
#   captured failures   : 1   已捕获失败   ← 仓库随分发带了 1 条示例失败（见下）
#   successful repairs  : 0   成功修复（5G 判定 VERIFIED）
#   pending confirmations: 0  待确认（等你批准，不会自动执行）
#   learned experiences : 0   学到的经验

python cli.py experiences list        # 8 条 builtin 经验（只读）

# 2) 打开管理后台（另开一个终端；Ctrl+C 停止，插件不受影响）
python cli.py serve
```

> `captured failures = 1` 不是错误：`data/failures/failures.jsonl` 是随分发提供的
> **示例失败**，`init` 会把它迁进库（这正是"legacy 迁移"那条路径的现成例子）。
> 想从全 0 开始，删掉数据根下的 `resolution.db*` 后把该文件清空再 `init` 即可。

接下来让 Agent 去撞一次墙（或者直接跑第五节/第六节的示例）。撞墙之后：

```bash
python cli.py failures                # 多了 1 条失败指纹
python cli.py repairs                 # 如果有人工授权的类别 → 多了一张待确认单
```

---

## 五、示例：一次完整的错误修复

场景：新克隆的项目忘了装依赖。

```bash
# ① 建一个"错误项目"
mkdir demo-proj && cd demo-proj
printf 'requests==2.31.0\n' > requirements.txt
printf 'import requests\nprint(requests.__version__)\n' > app.py

# ② 让 Agent 跑它（这一步由 Codex 正常触发 Hook）—— 得到：
#    ModuleNotFoundError: No module named 'requests'
#    → Resolution 记下指纹 PYTHON_DEP|requests，并注入内置排查方向

# ③ 回到 Resolution 看发生了什么
python cli.py status
#   captured failures   : 1

# ④ 如果这类问题你希望 Resolution 能修 —— 需要你**明确授权**
#    写一条本地经验，声明 mode=auto_fix_candidate（Web 后台或 Import 都行）
#    然后让同样的失败再触发一次：

python cli.py repairs
#   REQUEST  STATUS   HAS_PLAN  PLAN_ID          OUTCOME  CREATED_AT
#   req-1    pending  yes       rp-xxxxxxxxxxxx  -        2026-...
#
#   决策 = AUTO_FIX（允许生成计划）· 链路停在 HUMAN_CONFIRMATION_REQUIRED
#   —— READY ≠ CONFIRMED：计划已经写好，但没有你的点头，它不会执行。

# ⑤ 看清它打算做什么（只读摘要：没有命令串，argv 由执行层内部固定映射）
python cli.py repairs show req-1

# ⑥ 你点头，它才执行；执行完 5G 会独立验证
python cli.py confirm approve req-1 --project-root ./demo-proj \
     --python-path /path/to/venv/bin/python     # Windows: ...\venv\Scripts\python.exe
#   5F: status=executed exit_code=0
#   5G: status=VERIFIED
#   已沉淀本地经验：learned-xxxxxxxxxxxx（下次同类失败会被 matcher 命中）

# ⑦ 再撞一次同样的墙 —— 这次它能自己说出"上次这类问题是怎么修好的"
```

**一键看完整链路**（连上面的项目、依赖、失败、修复都给你准备好，且不联网）：

```bash
python demo/run_demo.py
```

---

## 六、命令行

```
resolution init                                 初始化数据根（幂等）
resolution status [--json]                      状态（四项核心指标 + 存储 + Hook + 版本）
resolution failures [--json] [--limit N]        已捕获的失败
resolution repairs [--all] [--limit N] [--json] 修复记录（默认只列待确认）
resolution repairs show <request_id>            单条详情 + Repair Timeline + 授权链解释
resolution decisions [--limit N] [--json]       已记录的判定 + 解释（来源 runtime/hook.log）
resolution confirm list|show|approve|reject|run 确认管理（委派给 confirm.py，语义只有一处）
resolution experiences list [--source S]        经验（builtin / local / learned + 可信度）
resolution experiences show <id>                单条经验（可信等级 / 命中与成功统计 / 最近验证）
resolution export [--out FILE]                  导出本地经验（JSONL 交换格式）
resolution serve [--port N]                     本地管理后台（只监听 127.0.0.1）
resolution demo                                 端到端演示
```

数据根：`--root <路径>` > `RESOLUTION_ROOT` > 代码目录。
退出码：`0` 成功 / `2` 拒绝或找不到 / `3` 用法错误。

### 管理后台

```bash
python cli.py serve                # → http://127.0.0.1:8765
python cli.py serve --port 9000    # 换端口
python cli.py serve --port 0       # 由系统分配（实际端口看启动横幅）
```

**地址固定为 `127.0.0.1`**（**不提供**监听 `0.0.0.0` 的选项）。写操作（新建/编辑/删除
local 经验、清理 failures）需要 `X-Resolution-Admin: 1` 请求头 —— 页面自己会带，裸调 API 才需要管。
**批准与执行修复不在页面上**（只在本地 CLI，见第七节）。

**端口被占用时会明确失败**，不会静默抢绑：

```console
$ python cli.py serve                 # 假设已经在跑了
启动失败：无法监听 127.0.0.1:8765 —— 该端口已被占用（[WinError 10048] ...）
若已有 Resolution 管理后台在运行，直接用它即可；否则换一个端口：python cli.py serve --port <其它端口>
$ echo $?
2
```

五个页面（GET 全部**只读、无副作用** —— 例如一条已过期的待确认请求，页面上显示 `expired`，
但库里不会被悄悄改写，落库只发生在有人执行裁决命令时）：

- **Dashboard**：捕获失败 / 成功修复 / 待确认 / 学习经验 四项指标 + **可信度分布**
  + **最近决策（含解释）** + 最近修复
- **Repairs**：每条修复的 **Repair Timeline**
  `Failure → Diagnosis → Decision → RepairPlan → Confirmation → Execution → Verification`，
  以及"为什么是这个 Decision"（授权条件逐条核对 + 5D 真实原因码）
- **Experiences**：`learned` / `local` / `builtin` 三组，带**可信度徽章**（HIGH/MEDIUM/LOW）、
  命中与成功统计、最近验证时间；可新建 / 编辑 / 删除 local，可导入导出 JSONL
- **Failures**：已捕获的失败指纹，可清理（二次确认）
- **生命周期**：**每条经验的一生**，一条时间线读到底 ——
  `学来/创建（秒级）→ 最近刷新 → 溯源 → 被命中 N 次 → 进过确认闸 → 最近使用 → 最近验证 → 结局 → 策略状态`。
  时间戳是**秒级**的，所以"同一天刷新过几次"看得出来；"被命中次数"来自 `runtime/hook.log`
  真实判定（与"据它生成过几次计划"是两个口径，见第八节）。可按「刷新过 / 从未命中 /
  策略缺失或非法 / learned」筛选。**只读**：不新增任何统计口径、不发明分数。

---

## 七、安全边界

| 机制 | 落点 |
|------|------|
| **默认不执行** | Hook 恒定以 `confirmed=False` 调用 Pipeline，且**不构造**执行环境 → 5F/5G 在 Hook 路径上不可能被推进 |
| **未确认不能执行** | 只有 `core.confirmation.runnable()` 放行 APPROVED 且带计划的请求；PENDING / REJECTED / EXPIRED（含超时）一律拒绝执行，终态不可逆 |
| **执行层 fail-closed** | 5F 的 G1–G13 全部重验：动作白名单（仅 2 个）、**argv 由内部固定模板生成**（绝不读取计划 / 仓库 / Agent 输入里的命令）、cwd 必须落在 project_root 内、python 必须提供已激活的绝对路径解释器（绝不回退 PATH）、单个变更动作、不落 argv 明文 |
| **验证独立** | 5G 用独立进程做只读检查（Python `import` / Node `resolve`），`REFUSED` 当且仅当零次进程调用 |
| **审计** | 状态转移与执行结论落 `runtime/confirm.log`（只记标识与结论码，不含任何 raw 内容） |

信任边界：**能在这台机器上跑本地 CLI 的人**。没有账号系统、没有联网经验库、没有权限系统。

---

## 八、可信度与决策解释（Trust Layer）

### 经验凭什么被相信

```
来源             识别方式                        信任等级   一句依据
--------------  ------------------------------  ---------  ------------------------------------
manual_local    source=local 且 id 非 learned-*  high       由人显式写入：本机有人为它背过书
builtin         随分发提供                      medium     通用建议，没有在本机被验证过
learned         由系统从一次成功修复自动沉淀      low        没有经过人工复核
```

**等级是「来源映射」，不是统计推断**（`trust_is_policy = true` 显式标注）。它**不会**因为一条
learned 经验成功 10 次就升到 medium —— 那等于让系统用历史给自己提权。历史统计
（命中次数 / 生成计划次数 / 成功 / 失败 / 被拒 / 最近验证）**如实并列展示**，由人来看。

**本阶段 trust 不接入任何判定**：`core.decision` 与 matcher 都不读它。它只回答
"该信到什么程度"，不改"能不能修"。

### 两个不能混为一谈的口径

| 指标 | 含义 | 数据来源 |
|---|---|---|
| `matched_count` | 判定时**被选中**的次数（含只注入、不生成计划的情形） | `runtime/hook.log` 的 pipeline 行 |
| `usage_count` | 据它**生成了修复计划**（进入确认闸）的次数 | `repair_attempts.notes` 的 `experience_id` |
| `success_count` / `failure_count` | 引用它的请求里 VERIFIED / 未通过验证的次数 | `repair_results.outcome` |
| `rejected_count` | 引用它的请求**没有执行**（被拒绝 / 已过期）的次数 | 确认请求状态 |

只带 `mode=inject` 的经验会一直被命中，却**永远**不会让 `usage_count` 增长 ——
这是真实的口径差异，不该用一个数字含糊掉。

### 每个决策都能解释

```bash
python cli.py decisions            # 最近的真实判定 + 解释（来源 runtime/hook.log）
python cli.py repairs show req-1   # 单条修复的授权链（来源：计划快照）
```

解释只做三件事，**绝不补一条 5D 没算过的理由**：

1. **逐字透传** `decision` / 两轴 / `next_stage` / `reason_codes`，原因文案直接取
   `core.decision.REASON_TEMPLATES`（不另写一套文案）；
2. **标出规则出处**：每个原因码对应回 5D 的 `C1`–`C8`（上下文轴）或 `P1`（修复轴）；
3. **核对授权条件**：用已有字段逐条核对 AUTO_FIX 要求的 5 个条件，
   未满足的那条就是"为什么不是 AUTO_FIX"的答案；字段缺失时标 `unknown` 并写进 `limits`。

```
decision            INJECT —— 只把经验注入 Agent 上下文：给排查方向，不授权修复。
轴 1 上下文          INJECT          轴 2 修复          DENY
修复授权条件核对：
  [OK  ] status                 需要 diagnosed          实际 diagnosed
  [OK  ] confidence             需要 high               实际 high
  [OK  ] risk                   需要 low                实际 low
  [OK  ] experience.source      需要 local              实际 local
  [未满足] repair_policy.mode     需要 auto_fix_candidate 实际 inject
因此没到 AUTO_FIX：repair_policy.mode：需要 auto_fix_candidate，实际 inject
依据经验的可信度      low（来源 learned）
```

> spec 里示例提到的「preconditions passed」「previous verification succeeded」**没有实现**：
> 前者是 5E/5F 阶段的事、后者是历史统计，**都不是 5D 的输入**，写出来就是虚假原因。

### 谁应该被选择（经验仲裁，Milestone 5）

信任等级是**展示**用的；真正决定"同类失败命中哪一条"的是选取次序，两者**不能混用**：

```
rank 0  手写 local（source=local、有 repair_policy、id 不以 learned- 开头）  ← 用户明确配置
rank 1  学出来的（id 以 learned- 开头，有 repair_policy）                   ← 系统学习产物
rank 2  builtin                                                           ← 随分发提供
rank 3  其余（未声明 policy 的 local、未知 source）                          ← 不参与授权竞争
（同档内按 id 升序，确定性）
```

**为什么需要它**：旧规则只按"local ∧ 有 policy"分档，组内按 id 升序，而 `learned-` 的字典序
**恒小于** `local-` ⇒ 同类失败第二次起，学出来的经验会抢走**用户明确配置**的那条，
5D 的修复轴随之从 `ALLOW` 掉回 `DENY`（`AUTO_FIX → INJECT`）。这是权限相关的排序缺陷。

**为什么不是排成 `manual_local > builtin > learned`**（那是信任等级，不是选择次序）：

- builtin 覆盖全部 8 个 canonical 类别，而 local 的 category 同样被限制在这 8 类 ——
  若 builtin 压过 learned，learned 将**永远**选不中，经验学习闭环直接失效；
- 这两种选择在**权限上完全等价**：builtin 的 policy 被 5D 忽略（`POLICY_IGNORED_BUILTIN`），
  learned 只带 `mode=inject` ⇒ 两者都是 `context=INJECT / repair=DENY`，谁都不会变成 `AUTO_FIX`。

**为什么未声明 policy 的 local 仍在最后**：它本来就不参与授权竞争；而"**声明了**但结构非法"的
local 仍留在 rank 0 —— 让 5D 判 `POLICY_INVALID → DISPLAY`（最保守），
而不是放 builtin 进来注入。反之（"用户声明了却当没看见"）是更危险的读法。

规则仍**只定义一次**（`core/experience.selection_rank`），JSONL matcher 与 SQLite matcher
共用它；两侧结果逐条一致（含 13 个 failure_type）。

---

## 九、数据

SQLite（WAL）是运行时唯一事实来源（`resolution.db`）。JSONL 只剩两个角色：
内置经验的**种子输入**（`data/experiences/builtin.jsonl`）与**导入导出交换格式**。

随分发提供的 `data/` 文件（`init` 时被读入，之后不再写）：

| 文件 | 作用 | 备注 |
|---|---|---|
| `data/experiences/builtin.jsonl` | 8 条内置经验种子 | 只读；`created_at` 固定为 `2026-09-21`（种子自带，不被改写） |
| `data/experiences/local.jsonl` | 交换格式占位 | 空文件；**运行时不再写入**它 |
| `data/failures/failures.jsonl` | **1 条示例失败** | `init` 会迁入库 ⇒ 首次 `status` 显示 `captured failures = 1` |
| `data/events/fp-events.jsonl` | 事件层的交换格式样例 | 不被运行时写入 |

| 表 | 内容 |
|---|---|
| `events` | 原始证据层：脱敏后的每个事件 + 最小 runtime context |
| `failures` | 按指纹聚合的历史（count / first_seen / last_seen / 证据摘要） |
| `experiences` | builtin（只读种子）/ local（含 `learned-*`）经验 |
| `repair_attempts` | 确认请求（复用为确认闸的持久层，**未额外建表**） |
| `repair_results` | 每次执行 / 验证的结局与明细 |

`learned-*` 经验由 Milestone 2 的学习闭环产出：**只有 VERIFIED 的修复**才会沉淀，
id 是确定性的（`learned-<sha1(category|action|ecosystem)[:12]>`），因此"同一类问题、
同一种修法"永远只有一条经验，重复成功只刷新内容与时间。

---

## 十、测试

**34 个**测试文件（`tests/test_*.py`）都是可独立运行、自断言的脚本：**退出码 `0` = 通过**，
并打印逐条 `[PASS]/[FAIL]` 与末尾的 `===== n/m PASS =====`。

```bash
# 单跑
python tests/test_serve.py

# 全量（逐个进程；任一非 0 就报出来）
for f in tests/test_*.py; do
  python "$f" >/dev/null 2>&1 || echo "FAIL $f"
done
```

覆盖的关键面（挑几个）：

| 文件 | 断住什么 |
|---|---|
| `test_fingerprint.py` | 指纹确定性 + 脱敏 |
| `test_decision.py` / `test_pipeline.py` / `test_pipeline_safety.py` | 两轴判定、`ALLOW ⟹ INJECT`、编排三条边界 |
| `test_confirmation.py` / `test_confirmation_illegal_status.py` | 确认闸状态机与非法状态映射 |
| `test_executor.py` / `test_verifier.py` | 5F 白名单/G1–G13 fail-closed、5G 独立验证 |
| `test_serve.py` / `test_dashboard.py` | 管理后台协议、只读性、写保护、CRUD、导入导出原子性 |
| `test_lifecycle_view.py` / `test_serve_page_text.py` | 前端页面结构与转义（含"页面脚本必须能解析"的护栏） |
| `test_serve_port_conflict.py` / `test_serve_shutdown.py` | 端口被占用 fail-closed、优雅停止收尾 |
| `test_matcher_tolerance.py` / `test_match_attribution.py` / `test_timestamp_precision.py` | 坏行容错、归因键、时间戳精度 |
| `test_input_bounds.py` / `test_schema_self_check.py` / `test_migration_safety.py` | 输入有界、结构自检、迁移健壮性 |

全部测试都在系统临时目录上跑（`RESOLUTION_ROOT` 隔离），**不污染正式数据根**。

> ⚠ 两个**负载敏感的假红**（重跑即绿，与代码改动无关）：
> `test_executor.py` 的 E20a（临时目录名碰巧含 `-g` 触发子串扫描，约 1/36 概率）、
> `test_redaction.py` 的 Q9-1（计时断言）。详见 §十三。

---

## 十一、目录

```
resolution/
├── cli.py                 统一命令行入口（V0.1 唯一对外的命令面）
├── serve.py               本地管理后台（127.0.0.1，只读消费已有数据）
├── confirm.py             确认闸的人工入口（批准 / 拒绝 / 执行）
├── repairs_view.py        只读视图层（CLI 与管理后台共享同一份展示结构）
├── core/                  全部业务逻辑（与宿主无关）
│   ├── fingerprint.py     确定性失败指纹
│   ├── memory.py          聚合历史
│   ├── inject.py          注入文本构建（≤800 tokens，绝不截半句）
│   ├── redaction.py       脱敏（存储 / 指纹 / 日志之前统一处理）
│   ├── context.py         最小 runtime metadata
│   ├── diagnosis.py       5C 诊断
│   ├── decision.py        5D 决策（两轴）
│   ├── repair_plan.py     5E 计划（零执行）
│   ├── executor.py        5F 执行（唯一允许 I/O 的层，fail-closed）
│   ├── verifier.py        5G 验证（独立进程，只读）
│   ├── pipeline.py        5H 编排（三条边界）
│   ├── confirmation.py    确认闸状态机（纯函数）
│   ├── experience.py      经验匹配（JSONL / SQLite 共用同一选取规则）
│   ├── experience_builder.py  Milestone 2：VERIFIED → 新经验
│   ├── trust.py           Milestone 4：经验可信度模型（纯函数，来源 → 等级）
│   ├── explain.py         Milestone 4：决策解释（纯投影，零新判定）
│   └── store/             SQLite 仓储层
├── adapters/codex/hook.py 唯一的宿主适配层
├── demo/                  端到端演示（不联网）
├── docs/                  各层设计文档（冻结）
├── data/                  种子与交换格式
├── signatures/            指纹规则表
└── tests/                 全部测试
```

---

## 十二、当前限制（如实声明）

- **自动修复只在 `dependency` 类别可用**，且必须由本地经验显式授权
  （`mode = auto_fix_candidate`）。出厂状态下 8 条内置经验都不带 policy，
  因此**开箱即可用 `AUTO_FIX` 的场景为零** —— 这是刻意的：修复授权必须由人给出。
- 能够自动执行的修复动作只有两类：Python 按 `requirements*.txt` 安装、
  Node 按 `package-lock.json` 安装（`npm ci`）。**不修改任何声明文件、不做 git 操作、不提权。**
- 学出来的经验带 `mode = inject`（进上下文，**不授予修复权**）。
  "修成功过一次 ⇒ 以后自动修" 属于安全性升级，必须由人明确点头，不作为一次修复的副作用。
- 指纹只认稳定标识，因此 13 类 failure_type 之外的情况**如实漏报**，不猜。
- **可信度等级仍然只用于展示**（不参与任何判定）；真正决定"命中哪一条"的是**选取次序**，
  已在 Milestone 5 明确为「手写 local > learned > builtin > 未声明策略的 local」（见第八节）。
  因此"学出来的经验抢走用户配置"这条风险已关闭；本轮**没有**扩大任何自动修复权限
  （learned 仍只带 `mode=inject`，在任何组合下都不会是 `AUTO_FIX`）。
- **learned 的识别依据是 id 命名约定**（`learned-` 前缀，与 `experience_builder` 的生成规则同源，
  由测试断言两者一致），没有新增 schema 列。极端情况下：手写经验若把 id 起成 `learned-...`，
  会被当作学习产物降一档 —— 已测试并如实记录。
- **使用次数只统计"据它生成了修复计划"**；判定时被选中的次数是另一个字段
  （`matched_count`），两者口径不同，见第八节。

---

## 十三、已知非阻断问题（V1）

全部**如实登记、均不影响正确性与安全性**，按"痛感"排序：

| # | 问题 | 影响 / 现状 |
|---|---|---|
| 1 | `test_executor.py` 的 **E20a 假红**（约 1/36 概率） | 纯测试瑕疵：它把 argv 拍平后做子串扫描，而临时目录名 `%TEMP%\rslv-5f-<随机>` 的随机后缀首字符碰巧是 `g` 时，路径里出现 `-g` 就误判。**重跑即绿**。将来按元素比对即可根除 |
| 2 | `test_redaction.py` 的 **Q9-1 计时断言** | 负载敏感，机器忙时偶发。建议改成相对判据 |
| 3 | `/api/overview` 在**高负载下变慢** | 并发跑全量测试时实测 13.4s，空载 0.44s。CPU 争用，非缺陷（它包含结构自检等数个查询）。建议验收在空载下做 |
| 4 | **类型错的 JSON** 仍可穿透 matcher | 列里是"解不开的 JSON"时已坏行跳过（与视图同口径）；但"能解析、类型不对"（如该是 list 却是对象）仍可能一路走到注入构建并抛 `TypeError` —— 表现为**该次不注入**（fail-open），不会静默放行。方向安全，未修 |
| 5 | `ExperienceRepo.count()` **含坏行**而 `list()` 不含 | 同一个坏行，两处计数口径不同（计数会多算）。只影响"条数"展示 |
| 6 | `match_id` 的**已知碰撞** | 它只由 `session_id|turn_id|fingerprint` 决定 ⇒ 同一 session、同一 turn 内重复同一指纹会算出同值，"无条件配对"退化为同组多行。已如实写进测试注释、**未当契约**；彻底解决可并入 `tool_use_id` |
| 7 | `resolution.db` 比理论最小**多 1 页** | 实测 `page_size=4096 / page_count=33 / freelist_count=0`：135168 B 全部是**在用页**（理论最小 32 页 = 131072 B），`auto_vacuum=0`。**没有任何待回收的块**，因此也不需要做任何文件整理/重建动作；多一页不影响正确性 |
| 8 | **优雅停止**只在无头进程里被验证 | 本机无交互式控制台。`test_serve_shutdown.py` 以"patch `serve_forever` 抛 `KeyboardInterrupt`"钉住了收尾代码（打印 `shutting down ...` → `return 0` → 端口释放 → `Store.close()`）；真实终端 Ctrl+C **建议人工确认一次**。注：`CTRL_BREAK_EVENT` **不是** Ctrl+C（Windows 上 `SIGBREAK` 是 `SIG_DFL`，会直接终止），别再拿它测优雅停止 |
| 9 | J14 断言代理不严谨 | 早期审计记录在案，未影响判定，未修 |
| 10 | ~~示例失败里的 `evidence` 是**乱码**~~ **已修复** | 历史写入时**编码二次损坏**（原始 PowerShell 中文报错被按 GBK 解码后又存回 UTF-8，每个中文字符碎成 `U+FFFD` + CJK 零散残码，实测 88 个 `U+FFFD`）。**已把该字段重写为正常 UTF-8 文本**（PowerShell 5.1 标准中文报错原文，ASCII 骨架原样保留，其余 8 字段逐值未变）；回归测试 `tests/test_failure_seed_encoding.py`（32 条，含"业务层源码不得含中文常量 / `U+FFFD`"的反向护栏） |

**V1 已修掉的四个（供对照）**：① 端口被占用时静默抢绑 → 改为 fail-closed + 非 0 退出
（`1bb24ee`）；② 页面 `<script>` 语法错误导致**整站前端失效且无任何可见报错** → 修复并加护栏
（`8239586`）；③ 页面把 `**粗体**` 当 Markdown 原样显示；④ `esc()` 不转义引号（`"` `'`）→
补齐转义，并把带值按钮改为 `data-*` + 委托监听（`33d2369`）。

---

## 十四、故障排查（启动 / 使用）

| 症状 | 原因与处理 |
|---|---|
| `status` 里 **Hook 显示"未生效"**，且提示指向的文件不存在 | 工作区被改名/移动过 ⇒ `~/.codex/hooks.json` 里那条**绝对路径已过期**（Codex 不会报错，只是什么都捕获不到）。把 `python cli.py init` 打印出来的那段覆盖过去即可 |
| 页面能打开，但**数字全是 0 / 看不到刚发生的失败** | 服务与 Hook **指向的数据根不同**。对比启动横幅里的 `data-root` 与 `status` 里的"数据根"；注意 `RESOLUTION_ROOT` 会**覆盖**默认值 |
| `serve` 报 **端口被占用**（退出码 2） | 已经有一个在跑，或别的程序占了 8765。直接用已有的，或 `--port <其它>` |
| `init` **非 0 退出**并报 legacy 迁移失败 | 这是刻意的：它在**写入任何数据之前**拒绝，报文点名文件与行号。修好那一行再跑（幂等，不会留半截状态） |
| **什么都没记录** | 先看 `status` 的 Hook 行是否"已配置"且文件存在；再看该次工具调用**是否真的失败**（只有失败事件才进来）。只想验证链路可先 `python demo/run_demo.py` |
| 想**清空历史**重来 | 删掉数据根下的 `resolution.db*` 与 `runtime/` 即可（经验种子由 `init` 重新播种；`data/` 下的种子文件不要删） |
| 数据根在哪？ | `--root <路径>` > 环境变量 `RESOLUTION_ROOT` > 代码目录（默认，也是官方安装形态） |

---

## 十五、V1 → M8 路线图

> 🕐 **本节是【历史路线图】，不得作为当前路线依据。** 两个原因：
> 1. **"M8"这个代号已被复用** —— 这里当年说的 "M8"（经验状态归属 / 学习事实入库 / 可靠性派生 /
>    `matched_count` 归因 / 前端补齐）**至今未做**；而实际交付的
>    **M8 = Universal Agent Adapter**、**M9 = 发行与小白安装**（见 §二「加一个宿主」）。
> 2. 本节列的 5 项**仍然有效但均未排期**，且第 1 项（引入状态机）已被明确记为
>    "会人为制造新的提权猜想面"，**要动必须先有"状态不进授权路径"的护栏测试**。
>
> **当前真实状态**：宿主接入已完成 Codex / Claude Code / WorkBuddy 三家
> （WorkBuddy 依据见审计目录 `V1.4-WorkBuddy-Hook-接入盘点.md`）；
> 数据侧为"所有 Agent 共享同一数据根 + `events.context.agent` 标签"（不按 agent 分根）。
> 下面的内容**仅作当时判断留档**。

**V1（已交付，HEAD `33d2369`）**＝ V0.1 + M7 全部可执行项（输入有界 / 结构自检 / 注入质量闸 /
输出流收敛 / 匹配器容错 / 归因键 / 时间戳精细化）+ 前端「经验的一生」+ 产品化修复四项。
34 个测试文件全绿，真实数据根零写入。

**M8（仅登记，不规划）** —— 共同点：都要引入"状态"或"新列"，必须先有护栏再动手：

1. **经验状态归属（方案 B）**：状态机 / 事件流 / 替代链。V0.1 已证明"授权只由 policy 决定"，
   引入状态等于人为制造新的提权猜想面 ⇒ 前提是先有"状态不进授权路径"的护栏测试。
2. **学习事实入库**：`learned_from_request_id` / `_plan_id` 两列 + schema v4
   （现在只落在 `runtime/confirm.log`，删行即消失）。真实数据尚无 learned 条目，收益待观察。
3. **可靠性指标派生**：把 `matched / used / verified / failed` 做成可解释派生（**不发明分数**）。
   learned 的 `used/verified/failed` 在当前结构上恒 0 ⇒ 先补第 2 项才有意义。
4. **`matched_count` 改为"有据可依"**：现在扫 `runtime/hook.log`（无轮转、可被清空、只读末尾窗口）。
   若 M8 落事件表，可按 `match_id` 归因去重。
5. **前端继续**：把 CLI 侧已有能力补齐到页面（如 Repairs 的筛选、经验的批量操作），
   并清掉 §十三 里与前端相关的项。

**明确不做**（沿用 V0.1 冻结红线）：改 `decision.py` 判定语义；把 `LEARNED_POLICY_MODE`
从 `inject` 改成 `auto_fix_candidate`；让 learned 经验进入修复链路；新增任何可被当作
授权输入的列。
