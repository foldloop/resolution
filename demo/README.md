# Resolution 演示（Demo）

一条命令跑完 Resolution 的完整闭环：**Python 依赖错误 → 自动诊断与计划 → 人工确认 →
真实执行 → 独立验证 → 沉淀经验 → 下次自动提示**。

全程**不联网**、只用 Python 标准库。

## 运行

```bash
python demo/run_demo.py
# 等价入口：
python cli.py demo
```

运行环境：Python 3.10+（开发与验证使用 3.13）。除此之外**没有依赖**。

## 演示剧本

| # | 步骤 | 说明 |
|---|------|------|
| 1 | 准备工作目录 | 每次运行新建 `demo/.work/<时间戳>/`（只创建、不删除） |
| 2 | 造一个本地 wheel | 纯标准库手搓的迷你包 `mypkg-1.0.0`，存在本地 wheelhouse |
| 3 | 建"错误项目" | `requirements.txt` 声明了依赖，环境里没装；顺手建一个 venv |
| 4 | 复现失败 | 用项目自己的解释器跑 `app.py` → `ModuleNotFoundError`（**真实输出**） |
| 5 | 初始化数据根 | `resolution init`（建库 + 播种 8 条内置经验） |
| 6 | 预置一条本地经验 | 见下"为什么必须存在" |
| 7 | 投喂失败事件 | 真实跑 `adapters/codex/hook.py`，走完 5C→5D→5E 并开出一张待确认单 |
| 8 | 查看待确认队列 | `resolution repairs` |
| 9 | 批准并执行 | `resolution confirm approve ...` → 真实 `pip install` → 真实 `import` 验证 |
| 10 | 查看结果 | `resolution repairs show`（Repair Timeline + 授权链解释）+ 经验的**可信等级** |
| 11 | 第二次踩同样的坑 | 仍命中**用户手写**的经验（经验仲裁）、`AUTO_FIX` 继续有效 |
| 12 | 移除手写的 local 经验 | 学出来的经验接手，但**只 INJECT、不 AUTO_FIX**（权限没有被扩大） |
| 13 | 小结 | 打印数据根与后续可自己跑的命令 |

脚本最后会打印 `演示自检：N/N 通过` —— 它自己断言了每一步的关键结论（36 项）。

## 第 11–12 步在看什么（Milestone 5：[Experience Arbitration]）

- **第 11 步**：库里同时有手写的 `local-demo-autofix` 和学出来的 `learned-*`。
  旧规则会把 `learned-*`（字典序更小）排在前面 —— 于是用户的修复授权被自己的学习产物旁路掉。
  现在命中恒为**手写那条**，`decision` 保持 `AUTO_FIX`。
- **第 12 步**：把那条手写经验从库里删掉再触发 —— learned 正常接手，
  但 `decision` 只能是 `INJECT`（`repair_policy.mode=inject`），**不可能变成 `AUTO_FIX`**。
  这是"修复 R1 没有扩大任何权限"的直接证据。

## 第 10–12 步在看什么（Milestone 4：[Trust Layer]）

- **信任等级来自来源，不由成功次数提升**：手写的 `local-demo-autofix` 是 `high`，
  学出来的 `learned-*` 是 `low` —— 即使它成功过、被命中过，等级也不会自己升上去。
- **`matched_count` 与 `usage_count` 是两个口径**：那条 learned 经验在演示里被判定
  **命中 1 次**（第 12 步），但因为只带 `mode=inject`，**永远不会**生成修复计划
  ⇒ `usage_count` 保持 0（第 10 步可以看到它出生时的 `learned_from` 溯源）。
- **决策解释只复述 5D 真正评估过的条件**：解释会告诉你
  "没到 AUTO_FIX 的真实原因是 `repair_policy.mode = inject ≠ auto_fix_candidate`"，
  而不是编一句"系统不信任自动执行"。

---

## 为什么第 6 步要预置一条本地经验

这不是"为了让演示好看"的取巧，而是 V0.1 的**授权模型**：

- 内置（builtin）经验里的 `repair_policy` 一律被 5D 忽略（`POLICY_IGNORED_BUILTIN`）；
- 只有**本地**经验显式声明 `mode = auto_fix_candidate`，5D 才可能给出 `AUTO_FIX`；
- 换句话说，"这一类问题可以先做计划、再让我确认"是**人**写进本地经验的授权，
  系统不会自己推出来。

演示里那条经验（`local-demo-autofix`）就是这份授权的一次性样例。
它只影响"能不能生成计划"，**不影响"能不能执行"** —— 执行永远需要你敲
`resolution confirm approve`。

第 11 步还会验证另一件事：**这份授权不会被系统自己的学习产物旁路**
（学出来的 `learned-*` 永远不会抢走它）；第 12 步把这条经验删掉，学出来的经验才接手 ——
而且只给 `INJECT`，不会自己升格成自动修复。

## 输出物落在哪

```
demo/.work/<时间戳>/
├── root/            Resolution 数据根（resolution.db / runtime/hook.log）
├── proj/            "错误项目"（requirements.txt + app.py）
├── venv/            项目自己的虚拟环境（被修复动作真实安装过依赖）
└── wheelhouse/      本地 wheel
```

这些目录**只创建不删除**（不依赖任何平台的删除能力）。跑完可以直接删掉整个
`demo/.work/`；下一次运行会重新建一个新的时间戳目录。

## 手工复现同一流程

```bash
# 用演示留下的数据根继续观察
python cli.py --root demo/.work/<时间戳>/root status
python cli.py --root demo/.work/<时间戳>/root repairs --all
python cli.py --root demo/.work/<时间戳>/root repairs show req-1
python cli.py --root demo/.work/<时间戳>/root serve     # 打开 http://127.0.0.1:8765
```
