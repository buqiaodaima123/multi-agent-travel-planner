# 设计对照与实现边界

本文对照《杭州旅行助手：第一版设计草案》，说明第一版实际实现了什么、在哪里做了取舍。

## 1. 角色与调用边界

| 设计角色 | 实现位置 | 第一版行为 |
| --- | --- | --- |
| 协调 Agent | backend/app/agents/coordinator.py | 识别意图、补全需求、解析修改日期范围；真实模式用 LLM，离线用规则；不覆盖已确认事实 |
| 资料 Agent | backend/app/agents/research.py | 高德 POI/天气/路线 + 本次旅行资料库检索；失败写入失败证据，不伪造 |
| 交通 Agent | backend/app/agents/transport.py、tools/transport_service.py、tools/tripmatch.py | 直达/fixture 枢纽组合、衔接时间、余票、门到门、费用；真实 MCP 直达报价契约及确认前刷新 |
| 规划 Agent | backend/app/agents/planner.py | 只使用候选景点和证据生成草案；真实模式 LLM，离线规则规划器；不直接写正式版本 |
| 核验 Agent | backend/app/agents/validator.py | 确定性规则 + 可选 LLM 语义复核；不覆盖规则结论 |

金额、日期、重叠、窗口、锁定、范围、版本由 backend/app/domain/rules.py 与 storage/db.py 检查。

## 2. 核心演示流程

| 设计步骤 | 实现 |
| --- | --- |
| 已知信息不重复询问 | 协调 Agent 的 required_missing() 只返回缺失项；测试覆盖 |
| 先显示结构化需求、允许修改 | requirements_gate 暂停；支持 PATCH /requirements 与 respond(edit) |
| 确认后才查交通/资料 | 图从 requirements_gate 确认后进入 research → transport |
| 查询地图/天气 | AmapClient；离线 fixture；天气超预报范围标记未知 |
| 按需核验景点规则 | POI 证据包含开放/闭馆/预约字段；未知规则输出提醒 |
| 规划与核验分离 | planner → validator；规则错误最多返工 2 轮，超限等待用户 |
| 区分事实/估算/未核验 | FactType：tool_fact / fixture / user_document / model_estimate / unverified |
| 只改第二天 | 协调 Agent 解析日期范围；planner 仅重排 scope；核验强校验未修改日期完全一致 |
| 差异预览后确认 | ChangeProposal + diff；proposal_gate 暂停 |
| 取消保留原行程 | proposal cancel 只标记提案取消，accepted_version 不变 |
| 旧提案不能覆盖新版本 | commit_proposal 在 BEGIN IMMEDIATE 中比对当前 accepted_version_id |
| 偏好需明确同意 | PreferenceMemory 状态 pending/confirmed/rejected；只有 confirmed 注入后续规划 |

## 3. 技术能力落地

| 设计要求 | 第一版状态 |
| --- | --- |
| MCP | 官方 SDK 管理操作内连接；初始化/发现/调用受父工具预算和独立远端请求额度限制；直达查询已做限定实网验收，高德走 REST |
| RAG | 版本化 kb_documents/versions/chunks/vectors；独立索引 worker；权限范围内 BM25＋向量/RRF；引用含文档、正文版本与字符区间 |
| 攻略评审 | 确定性检查时间窗/闭馆/票价/预约主张 + 可选 LLM；引用原文；不自动改行程 |
| 提示词工程 | prompts/*.v2.md；职责、运行时输出 Schema、禁止编造、文档不可信；运行记录保存 prompt 版本 |
| 上下文管理 | 全局结构化 trip state 落 SQLite；统一上下文入口按角色组装、全请求预算与历史摘要；锁定项独立字段 |
| 记忆 | PreferenceService；待确认/已确认/拒绝；查看、修改、删除 |
| 人工确认 | 需求、行程、提案三个 interrupt；SQLite checkpointer 支持重启后继续 |
| 执行记录 | RunEvent：agent、工具、状态、摘要、耗时、token；脱敏；前端轮询 |
| 评估 | 固定离线回归；未建立独立评估数据集/报告 |
| Skills | 未实现（第一版边界） |

## 4. 数据对象

- TripRequirements：日期、时间窗、乘客、预算口径、兴趣、节奏、酒店、已购票、允许交通方式/枢纽。
- Evidence：来源、状态、事实类型、查询时间、适用日期、引用、失败码。
- ItineraryVersion：天数、窗口、条目、预算、核验问题、锁定 ID、版本状态。
- ChangeProposal：基准版本、修改范围、目标日期、差异、预算、状态。
- ValidationIssue：错误/提醒/信息、日期、条目、证据、建议。
- PreferenceMemory：长期偏好与确认状态。
- RunEvent：执行记录。

## 5. 与设计建议的差异

1. 前端没有使用 Vite/SFC 构建，而是 Vue 3 单文件 + 本地 vendored runtime；功能覆盖需求、工作区、差异、来源、执行进度，便于第一版直接运行。
2. 检索使用 SQLite 持久化向量并在限定范围精确计算余弦，与 BM25/RRF 配合；默认上限 1000 个片段，超过后需收窄范围。公共规模扩大后再评估专门的向量后端。
3. 事件用 HTTP 轮询，不是 SSE；SSE 可以作为下一步优化。
4. MCP 真实直达字段已核对，航空查询仍需已核对城市代码；完整税费、儿童票价和余票上限不能推断。实时中转及机场/车站的高德接驳尚未接入。
5. 没有实现 Skills 库、正式评估集、登录/多租户。
6. 市内路线以估算为主；高德只在配置后对少量路线做真实查询。

## 6. 最低回归场景对应

| 场景 | 测试 |
| --- | --- |
| 正常生成 | test_workflow.py::test_happy_path_and_local_revision |
| 日期不一致 | test_rules.py::test_date_inconsistency_is_detected |
| 缺少必要需求 | test_workflow.py::test_missing_information_only_asks_unknowns |
| 无匹配资料 | test_workflow.py::test_tool_failure_is_explicit_no_fake_itinerary |
| 工具超时/失败 | test_tools.py::test_tool_failure_recorded_as_failure |
| 模型 JSON 不合法 | test_llm.py::test_invalid_json_is_repaired_once_then_fails |
| 预算超限 | test_workflow.py::test_budget_exceeded_blocks_after_repairs |
| 超过预报范围 | test_tools.py::test_weather_out_of_forecast_range_is_unknown |
| 锁定项冲突 | test_rules.py::test_scope_violation_and_locked_hotel |
| 仅改第二天 | test_workflow.py::test_happy_path_and_local_revision |
| 用户取消修改 | test_workflow.py::test_revision_cancel_keeps_current_version |
| 旧提案提交 | test_workflow.py::test_stale_proposal_cannot_override_new_version |
| 拒绝记忆偏好 | test_api.py::test_memory_can_be_rejected_before_it_takes_effect |
| 不同旅行上下文隔离 | test_guide_review.py::test_documents_are_isolated_per_trip |
| 过时攻略 | test_guide_review.py::test_guide_review_flags_windows_reservation_and_staleness |
| 短攻略无需检索 | test_guide_review.py::test_short_guide_full_text_and_no_match |
| 长攻略引用原文 | test_guide_review.py::test_long_guide_is_chunked_and_cited |
| 攻略主张与实时信息冲突 | test_guide_review.py::test_ticket_claim_conflict_is_reported |
| 无法核实的景区规则 | 资料证据 reservation=unknown 时输出 reservation_unverified 提醒；攻略评审输出待核实 |
