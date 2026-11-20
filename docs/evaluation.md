# 离线回归与评估记录

## 运行方式

    cd backend
    ..\.venv\Scripts\python.exe -m pytest -q
    ..\.venv\Scripts\python.exe scripts\memory_eval.py --verbose

最近一次本地执行（2026-10-29）：**589 passed，0 failed，0 skipped，1 warning**（214.76 秒，Windows；命令 `..\.venv\Scripts\python.exe -m pytest -o addopts='' -q`）。预警来自 LangGraph 的 `allowed_objects` 默认值将变化。预算双路径有10项业务用例，对话主界面新增3项主链用例，文件导出新增4项用例（初次导出、重复下载、修改后完整行程与失败保留草案）；前端通过 Node 语法、Vue 模板及对话请求/历史投影检查。本轮还以独立离线数据进行浏览器流程和桌面/手机布局验证，范围见 `docs/ui-redesign.md`；未新增实网服务验收。  
这些测试使用离线 fixture 与假模型客户端，验证状态流、约束和失败处理；**不代表真实 MCP/票价/模型效果已通过**。真实联调需要配置 Key 后另行执行，不能把 fixture 结果宣称为真实查询。

## 记忆检索评测（阶段 3.3）

`tests/memory_goldens.py` 固定 35 条用例，`scripts/memory_eval.py` 与
`tests/test_memory_eval.py` 共用同一执行器：

| 指标 | 门槛 | 当前 |
| --- | --- | --- |
| recall（四通路期望命中率） | ≥ 0.95 | 1.00 |
| 误注入（forbid 命中） | = 0 | 0 |
| 澄清正确率（该问才问） | ≥ 0.90 | 1.00 |
| 确定性（两次检索逐字段一致） | 全部一致 | 是 |

调低门槛会被 `test_thresholds_are_not_silently_relaxed` 拦住：改门槛必须显式提交并说明理由。

## 覆盖矩阵

| 设计最低场景 | 覆盖测试 | 断言要点 |
| --- | --- | --- |
| 正常生成 | test_workflow.py::test_happy_path_and_local_revision | 三天、需求确认、草案、接受、v1 |
| 日期不一致 | test_rules.py::test_date_inconsistency_is_detected、test_duration_must_match_dates | date_inconsistent、date_duration_mismatch |
| 缺少必要需求 | test_workflow.py::test_missing_information_only_asks_unknowns | 只问缺少的日期/时间/已订酒店；未给预算可先估算，不问已知出发地/天数 |
| 预算双路径 | test_trip_budget.py | 未知预算生成、接受与修改；已知/估算切换；房间和晚数、消费标准、活动额度、旧 JSON 兼容 |
| 无匹配资料 | test_workflow.py::test_tool_failure_is_explicit_no_fake_itinerary | 失败证据；无假行程 |
| 工具超时/失败 | test_tools.py::test_tool_failure_recorded_as_failure | ok=False、event failed、计数 +1 |
| 模型 JSON 不合法 | test_llm.py::test_invalid_json_is_repaired_once_then_fails | 修复一次后显式 ModelOutputError，无占位计划 |
| 预算超限 | test_workflow.py::test_budget_exceeded_blocks_after_repairs | 两轮返工后等待用户；无正式版本 |
| 超过预报范围 | test_tools.py::test_weather_out_of_forecast_range_is_unknown | 未知天气、unverified |
| 锁定项冲突 | test_rules.py::test_scope_violation_and_locked_hotel | scope_violation、locked_hotel_changed |
| 仅改第二天 | test_workflow.py::test_happy_path_and_local_revision | scope=[1]；第 1/3 天完全一致；第 2 天均室内 |
| 用户取消修改 | test_workflow.py::test_revision_cancel_keeps_current_version | 保留 v1；提案 cancelled |
| 旧提案提交 | test_workflow.py::test_stale_proposal_cannot_override_new_version | version_conflict；正式版本不被覆盖 |
| 拒绝记忆偏好 | test_api.py（确认接口）；test_llm 无关 | 偏好需 pending→confirmed；未确认不注入 |
| 不同旅行上下文隔离 | test_guide_review.py::test_documents_are_isolated_per_trip | 检索不跨 trip |
| 过时攻略 | test_guide_review.py::test_guide_review_flags_windows_reservation_and_staleness | stale_warning、时间窗冲突 |
| 短攻略无需检索 | test_guide_review.py::test_short_guide_full_text_and_no_match | 单块全文返回 |
| 长攻略引用原文 | test_guide_review.py::test_long_guide_is_chunked_and_cited | chunk>1、citation、user_document |
| 攻略主张与实时信息冲突 | test_guide_review.py::test_ticket_claim_conflict_is_reported | “免费”vs 门票 75 |
| 无法核实的景区规则 | 资料/核验流程 | reservation=unknown → 提醒 + 待核实 |
| 预算不完整 | test_workflow.py::test_budget_incomplete_warns_but_plan_can_be_accepted | 缺住宿价格时不按 0 元确认 |
| 已购票锁定 | test_workflow.py::test_purchased_ticket_is_locked_and_counted_once | provider=purchased、条目 locked、金额只计一次 |
| 确认后禁止直接改需求 | test_workflow.py::test_requirements_cannot_be_edited_after_acceptance | 必须走修改提案 |

另外：
- test_rules.py 覆盖重叠、窗口外、无证据景点、预算求和、差异统计、天数不一致。
- test_api.py 覆盖健康检查、配置缺失 409、完整 API 流程、需求 PATCH、参数错误 422。
- test_llm.py 覆盖模型调用预算 429。
- test_tools.py 覆盖高德缺 Key、天气超范围、工具成功/失败事件。
- test_memory_hardening.py 覆盖旧库迁移（缺全部新列）、约束上限与省略计数、排除诊断、
  工作区隔离、同义词归一（含否定式"不坐飞机"）、权重可解释、向量降级与版本化缓存。
- test_memory_effects.py 覆盖限制→交通筛选（夜班/换乘上限/只坐高铁）、节奏容量规则、
  无法执行时标记 unapplied、限制与时间窗冲突时显式失败、删除后不再生效。
- test_itinerary_quality.py 覆盖同一天两餐同店（错误）、跨天同店（提醒）、景点重复
  （含「前往 X」与「游览 X」按地点归并）、局部修改只检查新增日期、手动编辑不触发去重；
  以及接驳时长与 travel_times 的核对（加料报错、轻微超时报提醒、过短提醒、
  无路线证据不猜、反向路线命中、步行与打车方式放宽、短距离按步速给上界、
  标注与实际耗时不符时的 mode 提醒）。
- test_memory_eval.py 与 tests/memory_goldens.py 为检索金标准集，指标见上一节。

## 未覆盖 / 待真实联调

1. 真实 Tripmatch MCP 的字段、计费、分页、余票与税费。
2. 真实 LLM（DeepSeek/OpenAI）下的规划质量、JSON 合规率、返工率、token 成本。
3. 真实高德 POI/天气/路线的时延与限流；跨枢纽末班车。
4. 并发确认、进程崩溃恢复（SQLite checkpointer 已实现，但未做压力测试）。
5. 前端端到端浏览器自动化；本版用 jsdom 挂载与 Vue 模板编译做过冒烟验证。
6. 正式评估集与 Skills 库。

## 解释口径

- 离线测试只证明“状态流和确定性约束按预期执行”，不证明“真实旅行方案正确”。
- 推荐仅指已查询候选中的费用较低方案，不声称全网最优。
- 估算费用、接驳时间、天气时效均带 fact_type 标记；无证据时不会给出确定性结论。

本轮导出验收：浏览器实际下载 PDF、对话输入“导出长图”实际下载 PNG；检查了中文 PDF 全部4页及长图排版，手机390像素宽度无横向溢出。最后分页调整后，4项导出用例再次通过。

Unsplash 配图阶段：3 项新增用例覆盖照片来源署名、官方图片地址、下载跟踪、缓存、无结果回退和当前旅行景点绑定；完整回归 572 passed。独立排版测试图检查桌面与390像素手机封面/缩略图/大图，手机无横向溢出。正式 Unsplash 实网联调仍需本地配置 Access Key。

2026-10-29 tokenizer 接入：官方 V4.1-Flash 文件固定版本与 SHA-256，3项新增回归验证实际中文分词、复用、模型隔离与异常回退。相关上下文64项通过；全量580 passed、1条既有LangGraph预警（173.31秒）。当前配置实际构建器已使用 matched_text_with_protocol_estimate：协调静态提示词/Schema 从19872字节估算变为4943文本token，合成短请求含协议开销估算5558。后端已重启，健康检查200；上述验证未额外调用真实模型。

2026-10-29 核心功能补充：全量589项通过（214.76秒），最后定位城市规范化、编辑接驳缺项/标题、餐饮住宿候选相关23项再验通过；其中新增的餐饮住宿用例在全量之后加入。手机390像素地图与编辑窗口无横向溢出。独立离线浏览器实际验证删除景点、立即减少地图标记、重新添加景点、调整时间、保存提案及费用更新；编辑后PDF/PNG导出走原工作流，API用例已覆盖。实际高德返回赛里木湖所属博乐市及位置，交通查询城市规范为博乐；未宣称真实机票、酒店房态或菜单价格联调完成。地图连线为游览顺序示意，跨城市多入口比价仍未实现。
