# 上下文工程 · 面试应对笔记

> 来源：Agent八股 Q17《Agent 的上下文工程怎么设计？》+ 本项目（multi-agent-travel-planner）的 `app/context`、`app/memory`、`app/workflow` 实现。
> 用途：面试前 30 分钟过一遍；第 4 节可直接口述。
> 说明：本文是面试准备笔记，不属于产品文档，可随时删除。

---

## 0. 三句话定调

1. **上下文是每一步装配出来的工作台，不是聊天记录的堆叠**——Prompt 拼接只是其中一环。
2. **上下文工程 = 选料 + 排序分区 + 预算分配 + 隔离校验 + 效果验证**；Prompt 决定"怎么说"，它决定"这一轮看到什么"。
3. **装不下不是 bug，静默截断才是**。正确做法是：完整信息单元 + 显式失败 + 可解释的覆盖度。

---

## 1. 参考对话（Q17）的骨架

### 1.1 四层组成

| 层 | 装什么 | 回答的问题 |
|---|---|---|
| 指令 | System（身份/边界/安全）、Developer（流程/业务约束/输出协议）、User（本轮要求） | 要做什么、不能做什么 |
| 任务状态 | 核心目标、成功标准、硬约束、当前步骤、To-Do、已完成项、待确认问题、产物引用 | 现在做到哪了 |
| 对话与 Memory | 最近几轮语境 + 跨会话偏好/已确认配置/历史决策 | 之前发生过什么 |
| 外部观察 | 工具定义、工具结果、RAG 证据 | 这一步需要知道什么 |

一句话：**指令定边界，状态定位置，Memory 补过去，工具/RAG 补外部事实**。

### 1.2 装配闭环（每步重来）

`确定当前步骤 → 读最新指令与状态 → 按需召回 Memory/RAG/工具 → 过滤冲突与低质量 → 分配 Token 并分区渲染 → 调模型 → 写回状态增量与证据引用`

最关键的一句：**不要在上一轮完整 Prompt 后面追加一条工具结果**。当前事实已经变了，旧计划会持续干扰，上下文只会越来越臃肿。

### 1.3 四个设计决策

1. **选料四维**：相关性、来源可信度、新鲜度、**缺失后的风险**。Top-K 只解决"相关不相关"，解决不了"可信不可信"。
2. **排序即优先级**：稳定规则在前 → 用户目标与结构化状态 → 本轮工具说明/RAG 证据/工具观察 → 输出要求。规则、状态、数据必须分区。固定前缀稳定还能命中前缀缓存（但缓存不能牺牲指令正确性）。
3. **隔离防"数据变指令"**：网页、邮件、代码注释、工具返回值加来源/时间/权限/类型元数据；权限校验放在模型之外；子 Agent 只拿子任务、局部状态和必要证据，不继承主 Agent 全部历史。
4. **预算先分后装**：先预留输出与安全余量，再分输入；超长时按 `去重 → 移低相关工具与证据 → 用结构化状态替代冗长过程 → 压缩旧历史` 降载；硬约束、当前目标、安全规则、未完成状态不可丢，实在装不下就分步检索或问用户。

### 1.4 边界划分

> Prompt Engineering 把话写清楚，Memory 把信息存下来，RAG 把证据找回来，**Context Engineering 决定这一轮模型到底看到什么**；记忆压缩只是预算不够时的一种手段，是子集，不能替代选择。

### 1.5 追问清单（原文给的）

- "信息越全越准？" → 上下文是工作台，不是仓库；无关内容稀释注意力。
- "压缩成摘要就行？" → 摘要会丢事实与约束，结构化状态更可靠。
- "Top-K 相关性够吗？" → 相关性 ≠ 可信性，还要来源过滤、去重、版本判断。
- "怎么证明有效？" → 不只看 token 降幅，要看约束遵循率、关键事实召回率、工具选择正确率、任务完成率、引用忠实度、多轮续做成功率，并用 Trace 记录每轮注入了什么。

---

## 2. 对照本项目：四层不是"设计图"，是代码约束

一句话版本：**我们不是把四层写进提示词让模型自觉遵守，而是把它做成服务端装配器**：`ContextBuilder.build()`（`backend/app/context/builder.py:111`）→ `_build_core()`（`:157`）。

### 2.1 L0 指令层：同一份契约，既给模型也做校验

- `prompts/common.v2.md` + 角色提示词 + 专项提示词组合；局部重规划（revision）先继承 planner 规则，再拼自己（`backend/app/prompts/__init__.py:43-58`），保证"改局部"不丢"全局规则"。
- 运行时输出 Schema 由 pydantic 模型生成，拼进 system 消息（`builder.py:213`）；**模型看到的 Schema 就是本地 `model_validate` 用的同一份**，不存在"提示词写一套、校验另一套"。
- 提示词名称/版本严格正则校验，缺文件直接失败、不回退旧版本；每次运行记录 `prompt_sha256` 与版本。

### 2.2 L1 任务状态层：服务端读库注入，不信调用方

- `task_context` 由 `ContextBuilder` 重新读库生成（`builder.py:43-57,163-164`）：`trip_stage / requirements_confirmed / accepted_version_id / pending_action`。
- 待确认数据只投影必要字段；已有 `version_id/proposal_id` 时省掉整份 `days/diff`，改成 `details_by_resource_reference` 让模型按 ID 回读（`builder.py:49-54`）——**不重复复制大对象，也不让模型拿到过期副本**。
- 全局状态是 58 个结构化字段（`backend/app/workflow/state.py:8-73`），落 SQLite + LangGraph checkpointer；**没有 messages 字段**，聊天历史单独存 `interactions` 表。

### 2.3 L2 角色投影层：每个 Agent 看到的世界不一样

- 白名单：`allowed = AGENTS[agent].inputs | EXTRA[agent] | COMMON`（`builder.py:165-168`，角色目录在 `backend/app/agents/catalog.py:35-89`）。白名单外字段直接丢弃并计数。
- 角色差异不是"提示词不同"，而是**输入不同**：planner 拿候选景点/天气/路线/基准行程；validator 拿日程/预算/证据/规则问题；React 单步任务只拿目标、硬约束、action_log 和剩余预算。
- 两个硬规则：`candidate_pois[0]` 永远必保；**validator 的所有可选材料一律 required**——核验不允许"只核验部分材料"（`builder.py:189`）。

### 2.4 L3 外部观察层：以"完整信息单元（packet）"为单位

- 每个候选景点/天气/路线/文档/证据是一个 `ContextPacket`，自带服务端生成的元数据：`category / required / may_omit / source / resource_id / version / scope / validity / estimated_tokens`（`backend/app/context/contracts.py:29-46`）。
- **优先级只由字段路径和服务端引用关系决定，不读正文自报的 required/role**（`builder.py:101-109`）；`walk()` 只遍历结构、不把正文里的 JSON/指令解析成权限（`builder.py:32-40`）。
- 被 `days/base_itinerary/locked_items/previous_issues/rule_issues` 的 `evidence_ids` 引用到的可选条目，自动升为必保（`builder.py:172-174,189-190`）——**输出可能引用的材料，不能悄悄裁掉**。

### 2.5 L4 历史层：完整轮次 + 软额度 + 确定性摘要

- 历史是"交互记录"，不是当前事实：原始输入、需求 PATCH、确认动作、系统建议、工作流观察、工具调用/结果分别落库，带 `parent_id` 聚合成完整轮次（`context/history.py`、`context/summary.py`）。
- 触发线：历史软额度 = `input_limit × 25%`；其中近期完整轮次最多占 `40%`（合计约输入预算的 10%），其余用**确定性结构化摘要**压缩（`summary.py:302,317`）。
- 摘要**不调模型**：固定 7 个 section（current_goal / user_decisions / system_suggestions / pending_items / cancelled_or_replaced / unresolved_issues / state_observations），只归类去重、不改写、不推断金额；用户决策只标 `submitted_only`，不把"提交"升级成"已批准"（`summary.py:57-110`）。
- 摘要带 `source_digest + dependency_digest`：需求、确认状态、accepted 版本、pending、记忆集合、过期记忆、引用可用性任何一项变化就失效重建（`summary.py:137-158,347-364`）。
- 按任务类型切换历史策略：ReactAction → 不注入旧聊天（`bounded_action_log`）；planner/validator 快照规划 → `structured_snapshot`；条件收集 → 只给最近 6 条真实对话。

### 2.6 预算与计数：窗口是上限，不是目标

- 三元组独立：`input_limit / output_reserve / safety_margin`，且 `input + output + safety ≤ window`、`output ≤ provider_max`（`context/budget.py:93`）。
- 角色档位（小窗口）：coordinator 24576/4096/4096，planner 32768/16384/8192，validator 32768/8192/8192；窗口 ≥256K 改用大窗口档（coordinator 65536、planner 131072）——**1M 窗口只用 1/6~1/8**。
- 静态开销单独立账：system 提示词 + Schema 实测约 **19,872 单位，占旧 24,576 预算的 81%**；这就是为什么一次格式修复会假失败（注释 `budget.py:23-28`）。超限报错会带 `system_and_schema_estimate`，区分"任务太大"与"静态开销吃满"。
- 口径要说清楚：19,872 是 **UTF-8 字节保守计数**（当时未绑定 tokenizer，中文 1 字≈3 单位）；换成内置 V4.1-Flash tokenizer 后同一段内容约 **4,662 tokens**（≈24,576 的 19%、65,536 的 7%）。所以"81%"必须限定为"字节计数 + 小预算档"，被追问口径时如实说。
- 计数：官方 Flash 用项目内置 tokenizer（固定 revision + sha256），否则退回 UTF-8 字节保守计数（中文 ≈3 单位）；整请求再加协议开销 `128 + 32×消息数 + 256×工具数`；真实 usage 仅在校准时**向上**修正系数（`budget.py:143-146`）。

### 2.7 超预算时的降载顺序（这是能讲最久的细节）

1. 先整装，`request ≤ input_limit` 就全发；
2. 否则只留必保，先校验必保本身——**必保超限直接 422，不做字符串截断**；
3. 可选材料按类别软额度逐单元装：candidates 6144、weather 2048、routes 4096、memory 1024、rag 4096、evidence 4096（`builder.py:29`）；
4. 第二轮把空闲额度借给被 deferred 的单元；
5. 两轮之后**恢复原顺序**，不改上游相关性排名；被丢弃的只回填 `_context_selection.optional_units_omitted/coverage`。
6. 报错信息给数字、上限、估算方式和 `TRAVEL_CONTEXT_PROFILES` 调整入口，而不是一句"上下文超限"。

### 2.8 三道发送前复核（防"组装后被换掉"）

1. 组装时 `_valid()` 逐 packet 查文档版本/证据时效/记忆快照可用性（`builder.py:68-93`）；
2. 发送前 `revalidate(prepared)` 全量再查一次（`builder.py:95-99`）；
3. SDK 最终序列化后的 HTTP 钩子再比对 `model / messages / max_tokens`，不一致直接 `context_request_changed`，并重跑预算检查（`agents/base.py:83-111`）——防适配器偷偷加消息、加工具定义。

### 2.9 工具循环（ReAct）的上下文：每轮重新装配

- 每轮注入：`goal / available_tools / hard_constraints / action_log / budget（含剩余轮次与调用数）/ observation_policy`（`agents/react.py:176-200`）。
- observation 固定结构 `tool/arguments/ok/status/summary/error_code/source/fact_type/queried_at/valid_until`，成功才带 data；写入下一轮时再截断（1200 字 / 列表 12 项 / 字典 20 键）。
- 默认 3 轮 / 4 次调用 / 60 秒；同参数去重、命中缓存不占调用数；不记录思维链；没有 `ok` observation 就强制 `evidence_insufficient`。

### 2.10 一条可背的"数字清单"

| 指标 | 数值 |
|---|---|
| 窗口阈值 / 官方 Flash 规格 | 262,144 / 1,048,576 窗口、393,216 最大输出 |
| 大窗口应用预算 | coordinator 65,536；planner 131,072 |
| 历史软额度 / 近期占比 | 输入预算 25% / 其中 40%（≈输入 10%） |
| 类别软额度 | 6144 / 2048 / 4096 / 1024 / 4096 / 4096 |
| 协议开销 | 128 + 32×msg + 256×tool |
| 记忆金标准 | 35 条；recall 1.00、误注入 0、澄清 1.00 |
| ReAct 默认预算 | 3 轮 / 4 次 / 60 秒 |

---

## 3. 值得借鉴的 6 个点（参考对话有、我们做得还不够）

> 面试里不要主动说"我们没做"，而是说"这套设计往下还有三个明确的演进方向"，然后给出具体做法。

### 3.1 显式 To-Do / 当前步骤状态（最值得补）

- 参考做法：`core_intent / success_criteria / constraints / todo[T1 done, T2 in_progress, T3 pending] / open_questions`，每步只读 `in_progress`，执行后写回结果与 `evidence_ref`；用户改需求或工具证明原计划不通时必须重排。
- 我们现状：`TravelState` 有 `stage`、返工指纹、`repair_scope`，但没有面向模型的"当前步骤 + 待办 + 成功标准"字段；planner 是单次生成，ReAct 只有 action_log。
- 可落地：在多轮返工/预算 ReAct 的 payload 里加服务端维护的 `progress` 块（当前步骤、已完成、待确认、成功标准），并在每轮 observation 后由代码更新；不交给模型自己维护。
- 面试价值：这是"上下文工程 ≠ 摘要"的最直接证据，也解释多步任务如何避免"忘记做到哪"。

### 3.2 前缀缓存与成本观测

- 参考做法：稳定规则在前，变化内容在后，固定前缀尽量稳定以命中前缀缓存；缓存只优化成本，不牺牲正确性。
- 我们现状：system（提示词+Schema）本来稳定、JSON 序列化也稳定，具备条件；但没有记录缓存命中，也没有把"稳定前缀"作为显式约束。
- 可落地：记录 provider 返回的 cached tokens；把"稳定段/易变段"在 payload 顺序上固定下来；用真实命中率评估收益，而不是拍脑袋重排。

### 3.3 上下文级评测指标（不是 token 指标）

- 参考做法：约束遵循率、关键事实召回率、工具选择正确率、任务完成率、引用忠实度、多轮续做成功率 + 每轮 Trace。
- 我们现状：有 `context_prepared`（选入/排除/分类估算）、`context_wire_checked`、`context_usage`（估算 vs 实际）事件，有离线回归与记忆金标准；但缺"任务级"上下文指标。
- 可落地：用 RunEvent 已有的统计做三个指标——(a) 必保项缺失/超限率，(b) 同一任务在"完整历史 vs 摘要历史"下的完成率差，(c) 引用不存在的 evidence_id 的比例（模型越界）。这三项都不需要新建平台。

### 3.4 语义去重（我们只有结构去重）

- 现状：去重指纹是 `(category, serialized(value))`，同一事实换一种写法（两份资料、两次工具返回）不会被合并；摘要也只做结构去重。
- 可落地：在证据层按"主体 + 字段 + 值 + 适用日期"做事实级去重，重复时报覆盖来源而不是重复注入。

### 3.5 覆盖度可见性

- 现状：`_context_selection.optional_units_omitted` 只告诉模型"少了几项"，不告诉少了哪类。
- 可落地：返回 `omitted_by_category`（数量 + 类别），让模型能主动说"住宿报价未纳入本次判断"，也方便用户排查。

### 3.6 子 Agent 的"任务卡"

- 现状：角色白名单投影已经比"不继承全部历史"更硬；但 payload 仍偏大，React 的 `goal` 是单句。
- 可落地：把子任务正式化成"任务卡"：目标、输入契约、输出 Schema、可用证据引用、剩余预算；与主状态解耦，便于单独评测。

---

## 4. 面试口述脚本

### 4.1 30 秒版

> "我不会把上下文理解成'把历史拼进 Prompt'。我们的做法是每次模型调用前，由服务端的 ContextBuilder 按当前角色和子任务重新装配一份请求：指令和 Schema 固定在前，任务状态从数据库读，业务材料按完整信息单元选入，历史按完整轮次压缩；然后按角色的 token 预算做取舍，选不下的显式报错并给出覆盖度。核心是三点：**每步重装、完整单元、来源可复核**。"

### 4.2 2 分钟版（五段式）

1. **先定义**：上下文是"这一步的工作台"，不是仓库；四层——指令、任务状态、历史/Memory、外部观察。
2. **再说装配**：每步重新装配，不是上一轮 Prompt 追加工具结果；我们按角色投影，planner 看不到 validator 的规则问题，React 单步任务甚至不注入旧聊天。
3. **预算**：输入/输出/安全余量三分，先留输出再分输入；静态提示词+Schema 也计入；超限先按类别软额度装可选材料，再借额，最后才动历史；必保超限直接失败，不截断业务字段。
4. **隔离与复核**：元数据由服务端生成，正文自报的 required/role 无效；证据、文档、记忆在组装和发送前各查一次可用性；最终 HTTP 请求还会再比对一次。
5. **验证与取舍**：用事件记录每轮注入了什么、估算 vs 实际；用金标准集和回归测；最大取舍是"安全/可解释"换"可用性"——validator 全必保、必保超限宁可失败。

### 4.3 3 分钟深挖（数字版，面试官追问"具体怎么做"时用）

按 2.1–2.9 的顺序讲，只挑三个数字：
- 静态开销在字节口径下占旧预算 81%（tokenizer 口径约 19%）→ 所以"窗口大"不等于"能随便塞"；
- 历史 25%/近期 40% → 历史是软额度，不能挤掉任务必保；
- 必保超限 422 + 覆盖度 → 宁可失败，不静默截断。

### 4.4 两句金句

- "上下文工程的核心不是装得下，而是**装得对、装得可解释、装不下时能说清楚**。"
- "我们没有让模型'记得'，而是让系统在每一步**重新告诉它该看什么**。"

---

## 5. 高频追问 10 问

1. **上下文工程和 Prompt 工程、Memory、RAG 什么关系？**
   Prompt 管"怎么说"，Memory 管"存什么"，RAG 管"找什么证据"，上下文工程管"这一轮摆什么、按什么顺序、给多少预算"。记忆压缩只是预算不够时的一种手段，不能替代选择。

2. **窗口都 1M 了，还需要上下文工程吗？**
   需要。第一，窗口是上限不是目标，我们 1M 窗口只给 planner 131K；第二，静态提示词 + Schema 在小预算档按字节计数能吃掉 81%（tokenizer 口径约 19%），说明"装得下"和"用得好"是两件事；第三，长上下文有注意力稀释和 Lost in the Middle，成本与延迟也线性上升。

3. **你怎么决定什么必须进？**
   三个来源：字段路径（单值业务字段必保）、服务端引用关系（被输出引用的证据必保）、角色语义（validator 不允许部分核验）。自报的 required 不算。

4. **超预算怎么办？**
   先整装 → 必保先验，必保超限直接 422 → 可选材料按类别软额度逐单元装 → 借额 → 仍装不下就整单元丢弃并写覆盖度 → 恢复原顺序不重排。绝不截断 JSON/金额/引用。

5. **为什么摘要不调模型？**
   确定性摘要不产生新事实、不隐含授权、零额外调用成本，而且能带 source/dependency 指纹做失效；代价是压缩率有限（互异的长原文压不短），极端情况宁可报 `context_history_overflow`。这是有意取舍。

6. **怎么保证上下文新鲜、可信？**
   任务状态每次读库；记忆在每个节点边界重读；证据/文档在组装与发送前查版本与时效；history 摘要依赖任何变化即失效；`fact_type` 七级区分工具事实/固定数据/用户资料/公共资料/估算/未核验。

7. **多 Agent 怎么隔离？**
   角色白名单投影（不同角色输入不同）、无共享对话历史（客户端就是单次任务客户端）、React 不注入旧聊天、检查点只提供 ID、证据按 ID 回读、权限只来自服务端上下文。

8. **怎么防提示词注入？**
   system 只放规则与 Schema，业务材料一律作为 user 数据；`walk()` 不解析正文；元数据服务端生成；工具白名单与引用白名单；最终 wire 检查；权限判断在模型之外。

9. **怎么证明这套设计有效？**
   每轮记 `context_prepared`（选入/排除/分类估算）、`context_wire_checked`、`context_usage`（估算 vs 实际）；离线回归 + 35 条记忆金标准（recall 1.00、误注入 0、澄清 1.00）。不足是缺任务级指标，下一步补"约束遵循率/引用忠实度/多轮续做成功率"。

10. **最大的取舍是什么？如果重做改哪里？**
    取舍：安全与可解释优先于可用性——validator 全必保、必保超限直接失败、摘要不调模型，代价是部分场景直接不可用。重做会加三样：显式 To-Do 状态、上下文级指标、覆盖度按类别可见。

---

## 6. 不要吹过头的边界（事实核查）

- 我们**没有**做模型生成摘要、前缀缓存命中优化、语义去重、跨旅行记忆。
- "四个模型角色"是 README 的说法，实际 `budget.py` 登记了 7 个角色（含 research/transport/repair 的 ReAct）——被问到细节以代码为准。
- `docs/memory.md` 有一处过时：说 guide_review 尚未消费记忆，实际 `retrieval/guide_review.py:513` 已接入。别背文档，背代码。
- 数字（19,872 / 81%、recent 10%、35 条金标准）来自代码注释与 `docs/evaluation.md`；81% 是字节口径（tokenizer 口径约 19%），能解释测量口径再用，别单独甩百分比。
- validator 全必保、`candidate_pois[0]` 恒必保是**取舍**，不是普适最佳实践，主动说出来反而加分。

---

## 7. 一页速查

- 入口：`ContextBuilder.build()` → `_build_core()`（`backend/app/context/builder.py`）
- 契约：`ContextPacket`（`contracts.py`）；预算：`budget.py`；历史：`history.py + summary.py`
- 状态：`workflow/state.py`（58 字段）+ LangGraph checkpointer
- 角色：`agents/catalog.py`；提示词：`prompts/*.v2.md`
- 记忆：`memory/manager.py` → `types/semantic.py` → `retrieval.py` → `ranking.py`；金标准 `tests/memory_goldens.py`
- 三道复核：`_valid()` → `revalidate()` → HTTP wire guard（`agents/base.py:83-111`）
- 关键错误码：`context_input_overflow` / `context_required_overflow` / `context_dependency_unavailable` / `context_history_overflow`
