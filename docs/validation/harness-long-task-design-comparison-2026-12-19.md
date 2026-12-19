# 长任务如何保留工作事实并结束循环

2026-12-19 · 对照 [No.6 现场与离线复现](test1-part1-no6-loop-investigation-2026-12-19.md) · 项目基线 `e4d8c9c`

**建议先用现有工作查询重建事实，再移植 Pi 的回合内切分和 DeepSeek 的压缩提交校验。最后给同一工作设置有限的自主续期次数。** 现有 QA 检查点、授权、验收、用户答复和总额度继续生效。本报告只给出设计与离线对照，未改变线上行为。

## 先分清三种边界

| 边界 | 它解决的问题 | No.6 的情况 |
| --- | --- | --- |
| 上下文切分 | 哪些历史还要逐字发送给模型 | 738 组归档占末步消息约 94%，复查要求只能短暂出现 |
| 工作窗口 | 一个成员连续执行多少步后让出执行名额 | 开发每 20 步让出一次，38 次都被自动排回队列 |
| 自主执行额度 | 同一个待办事项何时必须提交、说明下一步或交给 Lead | 一直发工具调用就能避开当前的连续未完成计数 |

一个模型决策可以提出多个工具请求。一次工作窗口可以跨越多次压缩。一个正式任务又可包含多个工作窗口。三种边界分开计量才能既允许长推理，又阻止无限续跑。

## 一手实现对照

### 1. DeepSeek Harness 的压缩和续跑彼此独立

核对版本 [deepseek-ai/deepseek-harness@9e7a0955](https://github.com/deepseek-ai/deepseek-harness/tree/9e7a0955611d0ce6ad198b8b750cbb90ee1d120b)。

- [压缩实现说明](https://github.com/deepseek-ai/deepseek-harness/blob/9e7a0955611d0ce6ad198b8b750cbb90ee1d120b/packages/compaction/compaction-basic/README.md)以路由容量、预留输出与余量决定压力。可先裁剪大工具结果，仍有压力才把最旧的一段完整交互替换为一条摘要，保留近期消息。写入摘要前重新确认范围未变、替换确实缩小输入，并保护工具调用与结果的配对。
- [目标状态](https://github.com/deepseek-ai/deepseek-harness/blob/9e7a0955611d0ce6ad198b8b750cbb90ee1d120b/packages/goal/goal/README.md)与[轮次驱动](https://github.com/deepseek-ai/deepseek-harness/blob/9e7a0955611d0ce6ad198b8b750cbb90ee1d120b/packages/goal/goal-round-driver/README.md)分开。目标有修订号，只有真正进入历史的自动轮次才消耗轮次额度。驱动等待 Agent 空闲。[核心循环](https://github.com/deepseek-ai/deepseek-harness/blob/9e7a0955611d0ce6ad198b8b750cbb90ee1d120b/packages/core/agent-loop/README.md)明确没有内置的单回合预算。故仅移植 `/goal` 无法拦住正在执行的第 774 步。
- [连续重复提醒源码](https://github.com/deepseek-ai/deepseek-harness/blob/9e7a0955611d0ce6ad198b8b750cbb90ee1d120b/packages/guard/repeat-tool-reminder/src/index.ts)和[默认策略](https://github.com/deepseek-ai/deepseek-harness/blob/9e7a0955611d0ce6ad198b8b750cbb90ee1d120b/packages/guard/repeat-tool-reminder/README.md)按 Agent、工具名和规范化参数统计连续调用，默认第 3、5、8 次提醒，拒绝的请求也可计数。它不会阻止调用。另有[可选的待办提醒](https://github.com/deepseek-ai/deepseek-harness/blob/9e7a0955611d0ce6ad198b8b750cbb90ee1d120b/packages/todo/tool-todo/README.md)，默认关闭，可围绕首个未完成项给出有限摘录。

移植时保留原项目的崩溃自动恢复。区分任务仍然有效、用户主动暂停和进程意外退出。主动暂停需要持久记录。意外退出后仅恢复已经授权且工具结果确定的工作。新用户消息可以清空短期提醒计数，不能给同一工作补充无限额度。

### 2. Pi 能在一个超长回合内部切分

[Pi 的压缩文档](https://github.com/earendil-works/pi/blob/d88ca8666c090a4d4983f64393b4305d44c34c25/packages/coding-agent/docs/compaction.md)及[切分实现](https://github.com/earendil-works/pi/blob/d88ca8666c090a4d4983f64393b4305d44c34c25/packages/coding-agent/src/core/compaction/compaction.ts#L982-L1054)从最近消息往前找保留边界。单条用户输入之后的工作超过近期预算时，可以在合适的助手消息处切分。之前的历史、当前长段的前半部分分别处理，保存摘要及首条保留记录的位置。下一次可以在已有摘要上更新。

这是本项目目前最缺的一步。[当前实现](../../collaboration_runtime/compaction.py#L214)对更早回合生成可选摘要，当前回合的早期操作仍逐批进入模型输入。建议把按步追加的回执当作可切分的来源。第一版先采用确定性的事实提取和完整近期窗口。只有新移出的部分含判断依据、未决问题等有价值的自然语言时才生成增量摘要。无需照搬两次模型请求。

### 3. OpenCode 把上下文整理和步数限制拆开

[OpenCode 压缩文档](https://opencode.ai/docs/compaction/)说明了摘要、保留的近期原文和未完成工作如何组合，还可提前生成摘要，在达到阈值时核实并切换。[V2 Agent 步数配置](https://opencode.ai/docs/agents/#steps)允许给模型设最大步数，最后一步撤去工具并要求文字总结。旧版常见的 `doom_loop` 已不在[当前 V2 Core 权限动作](https://opencode.ai/docs/permissions/)中。

适合借鉴的是最后一步收窄工具。对本项目，保留合法的正式提交、审核、报告阻塞和申请继续等操作。直接要求写文字总结容易再次触发未交付催跑。后台预生成摘要先延期，等同步方案证明有明显延迟后再引入，以免增加重复请求和过期摘要。

### 4. LangChain Deep Agents 给大输出留下可取回的引用

[Deep Agents 上下文工程说明](https://docs.langchain.com/oss/python/deepagents/context-engineering#context-compression)介绍了大工具输入和结果的外置保存、预览及按需读取。原文仍能取回，因此无需每轮重新携带完整输出。

本项目已有 [执行回执](../../collaboration_runtime/journal.py#L171) 和 [版本验证](../../collaboration_runtime/work_tools.py#L321)。优先扩展现有回执的授权检索，提供小段预览、结果类型、当前适用版本、截断范围和查询入口。成员每次取回原文时重新查权。不要把其他成员的私有工作区、隐藏推理、原始凭据或未分享的工具日志带入协作快照。普通命令输出不能直接用作正式验收。

### 5. Codex 把运行环境从历史摘要中分离

在核对的 [Codex 压缩路径](https://github.com/openai/codex/blob/8aedba0c4f5e0f52abb8e49388d9cc8b1f84ec1e/codex-rs/core/src/compact.rs#L466-L494)中，运行时重建初始上下文并安装替换历史。[WorldState 的分区](https://github.com/openai/codex/blob/8aedba0c4f5e0f52abb8e49388d9cc8b1f84ec1e/codex-rs/core/src/context/world_state/mod.rs#L1-L81)涉及环境、权限、工具与协作模式。可借鉴其独立重建的方式，把当前工作环境和权限从历史消息中分离，再补上本项目独有的修订、未决验收项和验证证据。

同一快照还有 [RolloutBudget](https://github.com/openai/codex/blob/8aedba0c4f5e0f52abb8e49388d9cc8b1f84ec1e/codex-rs/core/src/rollout_budget.rs#L25-L53) 供父子线程共享额度，可以[在压缩后提示余额](https://github.com/openai/codex/blob/8aedba0c4f5e0f52abb8e49388d9cc8b1f84ec1e/codex-rs/features/src/feature_configs.rs#L571-L601)。[功能声明](https://github.com/openai/codex/blob/8aedba0c4f5e0f52abb8e49388d9cc8b1f84ec1e/codex-rs/features/src/lib.rs#L2837-L2843)标为开发中且默认关闭。项目已有按原始任务共享的额度，值得补的是工作层面的额度提示和交接时的余额继承。

### 6. Claude Code 在压缩边界提供重新注入上下文的机会

[PreCompact](https://code.claude.com/docs/en/hooks#precompact) 可以影响摘要重点，[PostCompact](https://code.claude.com/docs/en/hooks#postcompact) 可读取摘要，[SessionStart](https://code.claude.com/docs/en/hooks#sessionstart) 可在压缩后补充信息。建议在本项目压缩前记录当前工作及权限范围，压缩后重新加载权威数据并检查是否漏项。日志只记各部分大小、覆盖范围、校验结果和失败原因，不输出摘要全文。

[Claude Agent SDK 的计费文档](https://code.claude.com/docs/en/agent-sdk/cost-tracking)区分恢复后的会话累计用量和当前 `query()` 的预算上限。恢复时带回的历史开销不计入该次调用的 `max_budget_usd`。因此，如果把每次恢复都当作一次全新预算，就无法限制同一任务的总开销。

### 7. Gemini CLI 覆盖短周期交替，但仍不能兜底

[Gemini CLI 循环检测源码](https://github.com/google-gemini/gemini-cli/blob/84cf74b131c2fce9c57d6f7aa7fff2602149b146/packages/core/src/services/loopDetectionService.ts)用工具名和序列化参数构造调用标识，检查末尾是否有长度 1～5 的序列重复 5 次。它还有文本检测与额外模型判断。下文只测确定性的工具序列规则。建议先以低成本记录诊断指标，暂不引入另一个模型对工作的有效性评分。

## 两个可以在现场数据上检验的选择

### 连续重复提醒能否解决这次问题

将 [No.6](test1-part1-no6-loop-investigation-2026-12-19.md) 已完成的执行回执按步骤、批内位置排列，包括工具请求被拒的回执。比较两种规则的触发位置。每段独立从空记录开始。DeepSeek 侧按工具名和递归排序的参数比较，Gemini 侧按参数原有键顺序比较，不对命令释义。样本没有映射到 DeepSeek 的专属等待与待办工具。开发返工按环境通知前后分开复算，结论相同。

| 轨迹 | 工具请求数 | 最长连续同参 | DeepSeek 式提醒次数 | Gemini 式短周期命中次数 |
| --- | ---: | ---: | ---: | ---: |
| 首次开发 1～168 步，已提交 | 235 | 1 | 0 | 0 |
| 原 QA 1～815 步，未决 | 1,013 | 2 | 0 | 0 |
| 开发返工 1～774 步，未提交 | 974 | 1 | 0 | 0 |
| 其中返工 707～746 步，反复读取同一个文件 | 40 | 1 | 0 | 0 |

第 715 与 719 步的完整输出相同，但命令和间隔均不同。只检查相同参数容易错过这种行为。命中率为零只描述这两条规则在固定轨迹上的表现。没有运行上述外部客户端，也没有对它们的其他检测或整体效果下结论。

### 把上限直接设成一个固定步数可行吗

以正式工作阶段为单位，截取真实成功工作请求的输入 token，含缓存命中，不含辅助摘要、未完成请求或等待时间。

| 阶段 | 第 80 步累计 | 第 160 步累计 | 第 200 步累计 | 原轨迹结束累计 |
| --- | ---: | ---: | ---: | ---: |
| 首次开发 | 2,915,540 | 6,998,930 | 已于 168 步提交 | 7,552,687 |
| 原 QA，至第 815 步 | 3,294,583 | 8,761,873 | 12,325,620 | 114,053,595 |
| 开发返工，至第 774 步 | 3,086,934 | 6,833,048 | 9,339,816 | 98,738,236 |

第 80 和 160 步的输入量并不能可靠地区分会提交的开发和会继续循环的开发。若硬切在 160 步，首次开发会在提交前 8 步被截断。若把第 200 步作为观察点，原 QA 和返工各自仍有约 1.02 亿、0.89 亿输入 token 发生在其后。这里没有估算费用或声称这些请求全部可以省掉。此处是工作决策数，不能直接写入按目标共享、也会计入其他成员和辅助调用的 `max_goal_model_decisions`。

## 怎样接入现有 Harness

### 先保住事实，再改变调度

1. **每次请求前统一重建工作状态。** 从 [已有工作查询](../../collaboration_runtime/work_tools.py#L134)提取当前角色可见的任务、修订、提交和审核引用、未满足项、复查条件、依赖及可执行动作。在 [运行时快照](../../collaboration_runtime/runtime.py#L454) 中复用同一来源。不要把平台事实交给模型摘要代为恢复。旧版验证结果、环境已恢复、新版本已通过必须有各自独立的状态。
2. **把输入中的旧历史移出去。** 实现 Pi 的单回合切分，借鉴 DeepSeek 对作用范围和缩短效果的校验。保留系统指令、任务事实、用户补充及最新完整调用批次。旧记录按原权限检索。近期历史应受 token 预算控制，禁止逐批把旧索引再次加入输入。上一份摘要不变且没有新增可摘要内容时不发请求。
3. **每 20 步先检查状态，默认不额外请求模型。** 继续使用[现有调度窗口](../../collaboration_runtime/recovery.py#L491)。完成、等待授权或依赖、工具结果待核对等状态按原规则处理。对仍可执行的动作，直接把剩余额度、当前义务和上一条工作笔记附在下一次正常请求。保留当前更严格的 [QA 决策规则](../../collaboration_runtime/review_window.py#L57)。
4. **只在自主额度边界收窄工具。** 推荐先离线比较 4、8、10 个窗口的策略。到达软边界时，允许正式交付、作决定、报告阻塞，或说明下一项检查和停止条件来申请有限续期。工作未完成但额度已尽则交 Lead。申请格式不合格只作有限纠正。模型自行改写计划、反复查询或重新启动均不能无限补充额度。
5. **复用交接与总额度。** 将累计决策记在现有工作动作键上，关联角色、任务及修订。重启、回答和重试使用原工作身份，不因新回合 ID 重置。Lead 接手时只给授权范围内的简短事实、未完成条件、当前能力和剩余额度。沿用 [同一动作和任务的交接上限](../../collaboration_runtime/handoffs.py#L12)，在[目标共享额度](../../collaboration_runtime/resource_limits.py#L82)内为协调留出空间。耗尽后持久化并停止调度，只有需要操作员处理时才合并发出一次请求。不要中断已经持续输出的模型请求，也不要在尚未核对的写入上直接重试。

### 原子性与失效条件

- 工作快照依据团队、当前成员、目标修订、任务修订及当前提交或审核 ID 重建。摘要额外记录起止事件、保留边界及权限范围。写入前再次校验所属工作、覆盖区间和权限。压缩期间新到达的用户补充留在后缀，不能被旧摘要覆盖。
- 先在临时视图中验证消息配对、预算与引用，再原子提交摘要和边界。失败、取消、内容没有缩小或权限改变时，保留原记录，降级到事实和近期窗口。若仅必要内容就超限，显式转入分块或协调流程。真实执行、审批、结论始终依赖持久业务记录。
- 提供带路径、版本、行区间的读取方式。环境能力变化由平台探测并刷新。相同失败提示可以合并，保留次数与原始回执引用。去重不覆盖写入安全策略，不将不同 Shell 命令视为等价，也不把重复读取一概判成无效。

### 建议验收顺序

| 顺序 | 验证方式 | 通过条件 |
| --- | --- | --- |
| 1 | 在 No.6 的 748、749、751、752、753、763、764、765、775 步回放 | 复查项和当前环境状态仍可见。原始调用配对、用户补充及现有授权不丢失。回合增长时旧归档不再线性占据输入 |
| 2 | 模拟首次交付、持续读取、交替读、持续申请续期和 Lead 也不决定 | 正常长工作能续期并交付。无法交付的工作在额度内进入等待或协调，重启不返还已用额度 |
| 3 | 并发补充、撤销权限、版本变更、未决工具、摘要失败 | 不越权、不重放副作用、不把旧验证当作新版本证据、不凭摘要通过审核 |
| 4 | 分开跑原检查点与新团队的真实实验 | 比较首次浏览器复验、正式提交、端到端交付、人工干预、误暂停、缓存及耗时。分别报告摘要和普通工作请求，避免把模拟结果当作真实提速 |

实施顺序建议先合入工作事实与有界输入，随后落地统一额度和决策出口，最后按测量结果决定是否值得加后台摘要或新的提醒插件。**先不改模型、推理档位或 180 秒无输出等待规则。**

## 复算工具规则

以下只读片段在有权限的本机执行，参数为备份文件路径及一个或多个 `回合ID:起始步:结束步`。不需模型、外网或 Docker，不打印消息与工具内容。输出依次是起始步、结束步、请求数、连续同参峰值、同参提醒次数、短周期命中次数。适用于当前样本，未模拟外部客户端的生命周期、嵌套工具或附加模型判断。

```python
import json
import sqlite3
import sys
from pathlib import Path


def matches(calls):
    previous, count, peak = None, 0, 0
    recent, single, cycle = [], 0, 0
    for name, args in calls:
        ds = name, json.dumps(args, sort_keys=True, separators=(",", ":"))
        count = count + 1 if ds == previous else 1
        previous, peak = ds, max(peak, count)
        single += count in (3, 5, 8)
        recent.append((name, json.dumps(args, separators=(",", ":"))))
        recent = recent[-25:]
        cycle += any(len(recent) >= k * 5 and recent[-k*5:] == recent[-k:] * 5
                     for k in range(1, 6))
    return peak, single, cycle


a, b = ("read", {"file": "a"}), ("read", {"file": "b"})
assert matches([a] * 5) == (5, 2, 1)
assert matches([a, b] * 5) == (1, 0, 1)
assert matches([a, b] * 4) == (1, 0, 0)
db = sqlite3.connect(Path(sys.argv[1]).resolve().as_uri() + "?mode=ro", uri=True)
db.execute("PRAGMA query_only=ON")
for spec in sys.argv[2:]:
    turn, lo, hi = spec.split(":")
    rows = db.execute("""
        SELECT name, arguments FROM execution_receipts
        WHERE turn_id=? AND step BETWEEN ? AND ? AND state='completed'
        ORDER BY step, position
    """, (turn, int(lo), int(hi)))
    calls = []
    for name, raw in rows:
        args = json.loads(raw)
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except ValueError:
                pass
        calls.append((name, args))
    assert calls, "empty range"
    print(lo, hi, len(calls), *matches(calls))
```
