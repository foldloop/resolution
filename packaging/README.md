# packaging —— 四平台安装方式（开发者文档）

面向**维护者**。普通用户请看仓库根目录的 [README §零](../README.md) 或 [INSTALL.md](../INSTALL.md)。

---

## 一、设计原则

### 1. 一份逻辑，四套薄壳

**所有**判断（找 Python、建环境、复制种子、初始化、自检、卸载）都在
[`resolution_env.py`](resolution_env.py) 里。平台脚本只有 5～20 行：定位代码根 →
找一个可用的 Python → 转发。

```
<代码根>/
├── install.bat  start.bat  uninstall.bat     ← Windows 三入口（纯 ASCII，只转发）
├── install.sh   start.sh   uninstall.sh      ← Linux / macOS 共用三入口（/bin/sh）
└── packaging/
    ├── resolution_env.py     ← ★ 唯一的大脑（纯标准库，跨平台）
    ├── _bootstrap.sh         ← POSIX 引导（被三个 .sh source）
    └── README.md             ← 本文件
```

新增一个平台 = 在代码根加一个 5 行的转发脚本，**不需要**再写一遍逻辑。

### 2. 只用项目既有入口

安装器**不重新实现**任何东西，只调用已有入口：

| 做什么 | 调用谁 |
|---|---|
| 建目录 / 复制种子 / 建库 / 迁移 / 播种 | `cli.py init --root <数据根>` |
| 起 Web 管理后台 | `serve.py --port N --data-root <数据根>` |
| 接入 / 撤销 Agent Hook | `adapters/installer.py install|uninstall|verify|plan` |
| 探测宿主状态 | `adapters/doctor.check_agent(adapter)` |

因此**核心逻辑（Decision / Trust / Pipeline / Hook 语义 / schema）一行未改**。

### 3. 幂等

`setup` 反复执行只补缺：运行环境已存在就复用、种子文件已存在就不动、
`cli.py init` 本身是幂等的。`uninstall` 之后可以直接重装，无需手工清理。

### 4. 运行数据与开发文件分离

| | 位置 | 谁写 |
|---|---|---|
| 代码根（code root） | 你 clone/解压出来的目录 | **只读** —— 安装过程不往里写 |
| 数据根（data root） | 平台用户目录（见下表） | 库存 / 日志 / venv / 种子副本 |

两者靠**项目既有**的 `RESOLUTION_ROOT` 环境变量连接（不是新机制）。

| 平台 | 默认数据根 |
|---|---|
| Windows | `%LOCALAPPDATA%\Resolution` |
| macOS | `~/Library/Application Support/Resolution` |
| Linux | `$XDG_DATA_HOME/resolution`，缺省 `~/.local/share/resolution` |
| 便携模式（任意平台） | `<代码根>/user-data` |
| `--data-root DIR` | 显式指定（最高优先级） |

优先级：`--data-root` > `RESOLUTION_ROOT` > 平台默认。

---

## 二、两个"踩过的坑"（改动前务必读）

### 坑 1：`.bat` / `.cmd` 文件内容**必须是纯 ASCII**

**现象**：把中文 `echo` 写进 `.bat`（UTF-8 保存 + `chcp 65001`），执行时中文行
会**随机损坏**，报 `'xx' 不是内部或外部命令`。

**实测证据**（单行中文侥幸通过，多行必炸）：

```
--- 单行中文（通过）---
[UTF8] 中文测试 OK

--- 多行中文（第 2、3 行炸）---
第一行中文
'…文内容' is not recognized as an internal or external command
第四行中文内容
'ho' is not recognized as an internal or external command
```

**原因**：cmd.exe 用**系统 ANSI 代码页**读取批处理文件，并按**字节偏移**记录行位置。
`chcp 65001` 改了控制台代码页，但已缓存的字节偏移是按旧代码页（中文 Windows 上是
GBK）算的；遇到多字节字符时偏移错位，于是从行中间截断当成新命令执行。
这不是编码声明问题，**加 BOM、换 `chcp` 位置都救不了**。

**正确做法**：`.bat` **一个非 ASCII 字节都不要有** —— 所有中文提示交给 Python 打印
（Python 在 Windows 上通过 `_WindowsConsoleIO` 直接写 UTF-16，不受代码页影响）。

> 历史遗留：仓库根目录曾有一个中文名的 `安装.cmd`（576 个非 ASCII 字节），在中文 Windows 上
> **本身就是坏的**（会抛一串 `不是内部或外部命令`）。M9 起它已被删除；所有入口都改为
> **纯 ASCII** 的根目录六个脚本（`install.bat` / `start.bat` / `uninstall.bat` /
> `install.sh` / `start.sh` / `uninstall.sh`），中文提示一律交给 Python 打印。

### 坑 2：本仓库 `core.fileMode = false`，git **不保存可执行位**

```console
$ git config --get core.fileMode
false
$ git ls-files -s cli.py
100644 ... cli.py        # ← 不是 100755
```

后果：Linux/macOS 用户 clone 之后，`install.sh` / `start.sh` / `uninstall.sh` **没有 x 位**，
`./install.sh` 会 `Permission denied`。

**处理**：文档统一用 `sh install.sh` 调用（不依赖 x 位），
并提示可 `chmod +x *.sh`。
**不要**依赖 `chmod` 后提交 —— 这个仓库不会记录它。

---

## 三、命令速查

```bash
python packaging/resolution_env.py check        # 只读体检
python packaging/resolution_env.py setup        # 安装（幂等；会问要不要接 Agent）
python packaging/resolution_env.py setup --with-agent codex,claude_code --yes
python packaging/resolution_env.py setup --portable
python packaging/resolution_env.py setup --no-venv --data-root /tmp/x
python packaging/resolution_env.py start [--port 8765] [--open]
python packaging/resolution_env.py uninstall [--yes]
python packaging/resolution_env.py hook plan|install|uninstall|verify [--host codex,claude_code]
python packaging/resolution_env.py info
```

退出码沿用项目约定：`0` 成功 / `2` 拒绝 / `3` 用法错误。

**根目录的六个入口**（M9）都只是转发到上面的命令：

| 动作 | Windows | Linux / macOS | 转发的子命令 |
|---|---|---|---|
| 安装 | `install.bat` | `sh install.sh` | `setup` |
| 启动 | `start.bat` | `sh start.sh` | `start --open` |
| 卸载 | `uninstall.bat` | `sh uninstall.sh` | `uninstall` |

---

## 四、为什么不做原生单文件 `.exe`

评估结论：**不适合，也不必要**。

1. 运行时**零第三方依赖** ⇒ 没有"打包依赖树"的需求；
2. 单文件打包（PyInstaller 等）会把 `signatures/rules.json`、`data/*.jsonl`
   这类**运行时要读的数据文件**塞进临时解包目录，路径与 `data_root` 的
   既有约定冲突，改动面会伸进核心；
3. 采用 **Portable + 自动环境初始化**（`install.bat --portable` / `sh install.sh --portable`）
   即可达到 "拷走就能用" 的效果，且**零核心改动**。

---

## 五、如何验证（改完必跑）

```bash
# 1) 体检 + 安装（用临时数据根，别碰真实数据）
python packaging/resolution_env.py setup --data-root "$TMP/rslv-test"

# 2) 启动并探活
python packaging/resolution_env.py start --data-root "$TMP/rslv-test" --port 8799 &
curl -s http://127.0.0.1:8799/api/overview | head

# 3) 重复安装（必须仍然成功）
python packaging/resolution_env.py setup --data-root "$TMP/rslv-test"

# 4) 卸载 → 数据根应被完全删除
python packaging/resolution_env.py uninstall --data-root "$TMP/rslv-test" --yes
test -d "$TMP/rslv-test" && echo "!! 没删干净" || echo "OK"

# 5) shell 脚本语法 + 真实执行（Linux/macOS 或 git-bash）
for f in install.sh start.sh uninstall.sh packaging/_bootstrap.sh; do
  sh -n "$f" || echo "语法错: $f"
done

# 6) .bat 必须仍是纯 ASCII + CRLF
python - <<'PY'
import os
for p in ("install.bat", "start.bat", "uninstall.bat"):
    b = open(p, "rb").read()
    assert not [x for x in b if x > 127], "含非 ASCII: " + p
    assert b.count(b"\n") == b.count(b"\r\n"), "含裸 LF: " + p
print("OK: .bat 全部纯 ASCII + CRLF")
PY

# 7) 现有测试必须仍然全绿（安装器不碰核心）
python tests/test_release_safety.py
python tests/test_status_hook_path.py
```
