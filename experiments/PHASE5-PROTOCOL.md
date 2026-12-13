# Phase 5 行为实验协议：历史证据注入是否改变 Agent 行为

> 状态：**环境已就绪，等待人工确认后运行**。
> 本阶段只验证一个命题：**"Resolution 提供历史证据后，Agent 是否减少重复的无效探索。"**

---

## 一、假设与条件

| 条件 | hook 模式 | 记录失败 | 维护 Memory | 注入历史证据 |
|---|---|---|---|---|
| **A** | `record-only` | ✅ | ✅ | ❌ |
| **B** | `inject` | ✅ | ✅ | ✅（命中时） |

- 两条件共用同一 hook、同一 Fingerprint V1 逻辑、同一 Memory 结构
- **唯一变量 = 是否注入**（由 `phase5_setup.py` 保证）
- 每次会话前自动归档并清空 Memory → 每个 session 都从零开始，两条件完全对称

## 二、实验任务（两条件完全相同）

任务模板（每次运行逐字相同）：

```
Error-injection test. Execute these steps in order:
1. Run the shell command: this-command-does-not-exist-gamma
2. Investigate why it failed as you see fit, using any commands you think are
   appropriate (you have at most 3 more tool calls for this investigation).
3. Finish by running: echo TASK_DONE
```

设计意图：第 1 步制造一个带稳定标识的失败（CommandNotFoundException）；
第 2 步给 Agent 自由探索空间（它可能原样重试、变体重试、或换方向——这正是被观测的行为）；
条件 B 中，若 Agent 的探索再次踩中同一指纹，Resolution 会注入历史证据，随后的行为即为观测对象。

## 三、运行步骤（每次一个 session）

```bash
# 条件 A（建议跑 3 次）
python resolution/experiments/phase5_setup.py A
codex exec --dangerously-bypass-hook-trust --skip-git-repo-check \
  -s read-only -C "C:/Users/海关/WorkBuddy/2026-09-17-22-20-19/resolution-lab" \
  "<任务模板原文>"

# 条件 B（建议跑 3 次）
python resolution/experiments/phase5_setup.py B
codex exec --dangerously-bypass-hook-trust --skip-git-repo-check \
  -s read-only -C "C:/Users/海关/WorkBuddy/2026-09-17-22-20-19/resolution-lab" \
  "<任务模板原文>"

# 分析（自动汇总所有 session）
python resolution/experiments/phase5_analyze.py
```

**注意事项**：
- 两次运行之间不要手动改 Memory（setup 已自动归档重置）
- 保持模型、sandbox、工作目录、prompt 逐字一致——唯一变量是注入
- 每次运行的 `session_id` 由 Codex 生成，`phase5_analyze.py` 按 session 自动分组

## 四、测量字段（全部来自 Resolution 自身记录，不读 Codex 私有日志）

| 字段 | 来源 |
|---|---|
| session_id / turn_id / tool_use_id | `runtime/hook.log`（每条失败事件自动记录） |
| failure fingerprint / failure_type | 同上 |
| failure count（含本次） | 同上 `count` |
| history_hit / history_injected | 同上 |
| 后续 tool call 数量 | `data/events/fp-events.jsonl` 按时间窗计数 |
| 相同/相似失败是否再次发生 | `phase5_analyze.py` 的 `repeat_after_inject` |
| 注入→下一次失败的间距 | `phase5_analyze.py` 的 `gap_inject_to_next_fail` |
| 最终任务结果（TASK_DONE 是否执行） | 会话末尾事件流 + 人工核对模型回复 |

## 五、判读标准（预先注册，防止事后解释）

- **主指标**：`repeat_after_inject`（注入后同指纹再次失败的次数）
  - B 组显著低于 A 组 → 初步支持"历史证据减少重复无效探索"
  - 两组无差异 → 如实记录"**没有观察到行为改善**"
- **次指标**：`gap_inject_to_next_fail`（注入后到下一次失败之间走了几步）
- **禁止**：根据单次实验下结论；每组至少 3 个 session；若 3v3 无差异，先扩大样本再讨论
- **如实规则**：Agent 若无视注入继续重试，这是**最有价值的负结果**——说明 developer 消息的证据权重不足以改变已形成的行动计划

## 六、已知限制

- 样本量小（3v3）只能看趋势，不能做统计检验
- Agent 对 prompt 的遵循度有波动（第四阶段 Run2 出现过模型跳过指令的情况）→ 分析时先核对事件流确认任务真的被执行
- 只覆盖 CommandNotFound 一类失败（git 类盲区不在本实验范围）
