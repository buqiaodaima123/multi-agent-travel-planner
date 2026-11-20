# API 使用示例

默认地址：http://127.0.0.1:8010 。除健康检查外，接口不要求登录（第一版无鉴权，勿直接暴露公网）。

## 健康与配置

    curl http://127.0.0.1:8010/api/health

返回 status、db、offline_demo、config（不含密钥）、issues。缺少 LLM Key 且非离线时 status=configuration_required。

## 创建旅行

    curl -X POST http://127.0.0.1:8010/api/trips ^
      -H "Content-Type: application/json" ^
      -d "{\"message\":\"两人从哈尔滨去杭州玩三天，喜欢自然景观，节奏轻松，酒店已经订好。\",\"requirements\":{}}"

若需求不完整，返回 pending_action.type=clarification，并在 data.questions 中只列出缺失项。

完整结构化需求示例：

    {
      "message": "",
      "requirements": {
        "origin_city": "哈尔滨",
        "destination_city": "杭州",
        "start_date": "2026-11-06",
        "end_date": "2026-11-08",
        "duration_days": 3,
        "earliest_departure": "2026-11-06T06:30",
        "latest_return": "2026-11-08T22:00",
        "travelers": {"adults": 2, "children": 0},
        "budget": 6500,
        "budget_scope": "total",
        "interests": ["自然景观"],
        "pace": "relaxed",
        "hotel": {
          "booked": true,
          "name": "杭州西湖国宾馆",
          "address": "西湖边",
          "total_price": 1800
        }
      }
    }

也可以把 earliest_departure/latest_return 写成 "06:30"/"22:00"，服务层会按日期拼成 datetime。

### 预算方式与费用估算

`requirements.budget_mode` 支持 `known`（已有预算上限）和 `estimate`（按需求计算费用）。未传模式时，有金额的旧请求仍按 `known`，无金额按 `estimate`；只有显式选择 `known` 却没有有效金额才追问预算。`budget_scope` 仍为 `total` 或 `per_person`。

预算未知示例（合并到上述日期、人数等需求中）：

```json
{"budget_mode":"estimate","spending_style":"standard","accommodation_rooms":1,"hotel":{"booked":false}}
```

`spending_style` 可选 `economy`、`standard`、`comfort`，餐饮每人每餐预留分别为45、75、120元。真实模式不从档次推算酒店房价；没有真实住宿报价／用户提供的费用时返回缺项。酒店报价缺失会进入 `hotel_quote_required` 待补充状态，保留交通结果，提供填写已有酒店费用或后续重试的操作。原房价标准仅供离线演示使用。

返回 `budget` 增加 `mode`、`estimate_low`、`estimate_high`、`estimated_categories`、`assumptions`。`total` 仍为已计入项目的点估算；餐饮和当地交通估算区间上下浮动20%，住宿使用对应标准区间。`complete=false` 时区间也仅覆盖已计入部分，缺项不表示免费。参考余量不保证最终报价不超支。

真实模式预算超限时可触发 `budget_react`：模型选择查询/比较动作，代码生成可叠加候选并重新核验费用、时间、锁定项和修改范围。执行记录可见 `react_observation`、`react_finished`、`budget_balance`；不会自动接受方案或修改预算/消费标准。酒店实时价格需要配置报价网关，配置与契约见 docs/data-sources.md。选用报价保存在酒店行程条目的可选 `hotel_quote` 字段，金额为全组、全部房间、全部晚数总额；未预订，确认前检查来源与有效期。

需求确认前可 PATCH `{"budget_mode":"estimate"}` 清除旧预算上限，或 PATCH `{"budget":5000,"budget_scope":"total"}` 切回按预算规划。支持消息“预算还没定，帮我估算”“全员预算5000元”。接受估算行程不会写回预算金额。新增信息保存在现有 JSON 字段中，旧记录通过模型默认值兼容，不增加数据库表或列。

## 保存旅行条件

    curl -X PATCH http://127.0.0.1:8010/api/trips/{trip_id}/requirements ^
      -H "Content-Type: application/json" ^
      -d "{\"requirements\":{\"start_date\":\"2026-11-06\",\"end_date\":\"2026-11-08\",\"earliest_departure\":\"06:30\",\"latest_return\":\"22:00\",\"budget\":6500},\"continue_run\":true}"

`continue_run` 默认 `false`，仅保存条件；显式 `true` 表示保存后立即执行。草案或正式方案存在时同样可以保存条件，原方案保持可见。普通消息修改也只保存；通过 `POST /api/trips/{trip_id}/plan` 或“更新方案／开始规划”等明确指令统一执行，不再重复确认。

`condition_updates` 返回字段差异 `changes`、局部编辑 `instructions`、待应用数量 `count`、是否可撤销 `can_undo` 和现有方案的条件 `plan_requirements`。`POST /conditions/undo` 撤销最近一次，`POST /conditions/discard` 放弃全部待应用修改（路径前缀均为 `/api/trips/{trip_id}`）。

`POST /api/trips/{trip_id}/plan` 和消息中的明确规划指令采用后台执行，立即返回 `execution.running=true`；轮询 GET 旅行视图查看进度。运行时仍可 PATCH 条件或发送补充消息，新修改会实时显示，但留待下次执行，不会重启当前任务。重复启动请求复用当前任务。`respond confirm` 和显式 `continue_run=true` 保留同步兼容路径。

`condition_updates.last_update` 返回本次更新的字段／日期范围和前后已计入费用。模型规划使用固定条件快照及相关日期材料；确定条件已结构化时，规划／核验不重复携带完整聊天历史。预算、明确人数、ISO 日期范围及简短单日编辑可以走规则解析，复杂表达仍交协调器。

资料按景点、餐厅、酒店、天气和路线独立缓存；按实际查询依赖生成键，改变日期／目的地等条件会重新查询。天气10分钟、普通路线30分钟、地点资料6小时；来源失效时不复用。交通缓存保存原始报价候选，按供应商有效期和现有刷新间隔中较短者失效；每次重新筛选、计算全组费用并做全程核验。显式报价刷新绕过并撤销候选缓存，用户资料和公共事实仍读取当前版本。

预算仍能容纳原方案且交通和来源未变化时，直接复用每日安排，重新汇总预算并执行全程核验；来源失效或核验要求修复时恢复正常规划。交通组合比较同时考虑往返、住宿和基本消费预留，不自动降低用户明确的消费标准。

跨夜列车按完整旅行边界判断：未预订酒店时允许次日到达；返程当日无可行或可负担候选时，最多向前查询2天的列车，仍以原末段到站／落地截止时间核验。已订酒店的日期和费用保持固定。纯交通日不安排景点，交通按实际日期展示；未预订住宿按到达／离开目的地之间的实际晚数预留，另计纯交通日的在途餐饮估算。

## 确认 / 取消

需求确认后暂停在 plan_confirmation：

    curl -X POST http://127.0.0.1:8010/api/trips/{trip_id}/respond ^
      -H "Content-Type: application/json" -d "{\"action\":\"confirm\"}"

接受草案：

    curl -X POST http://127.0.0.1:8010/api/trips/{trip_id}/respond ^
      -H "Content-Type: application/json" -d "{\"action\":\"accept\"}"

取消草案：

    curl -X POST http://127.0.0.1:8010/api/trips/{trip_id}/respond ^
      -H "Content-Type: application/json" -d "{\"action\":\"cancel\"}"

需求阶段可用 edit：

    {"action":"edit","requirements_patch":{"budget":7000}}

## 行程配图

`GET /api/trips/{trip_id}/photos` 返回目的地封面；`?item_id={当前行程的景点条目ID}` 返回该景点配图。响应为 `{status, photo}`；`photo` 包含 Unsplash 图片 URL、摄影师及来源链接。只能查询当前旅行已有的景点，不能传任意文本；无配图时 `photo=null`。密钥只在后端 `UNSPLASH_ACCESS_KEY` 中配置，不经公开配置接口返回。前端异步请求，不阻塞行程；切换旅行或版本后丢弃旧结果。此服务不参与规划或事实核验。正式环境需配置 Unsplash Access Key；离线演示不请求外部图片。

## 导出行程

`POST /api/trips/{trip_id}/export`

请求：`{"format":"pdf","target_id":"ver_..."}`，format 支持 `pdf` / `png`。
target_id 必须是当前展示的草案、修改提案或已保存版本 ID，避免下载旧方案。
响应为附件二进制，Content-Type 为 application/pdf 或 image/png；
Content-Disposition 使用 UTF-8 文件名，Cache-Control 为 no-store。

导出草案或修改提案时，沿用原 accept 核验与提交路径保存版本，前端无需再单独接受。
导出修改提案包含完整行程与保留日期；重新导出已保存版本不会创建新版本。
若交通刷新导致方案变化，返回 409，请查看更新后的方案再导出。
尚未生成行程、仍需补充需求时返回 409；非法格式返回 422。
字体或排版失败不会保存草案；服务端不保留导出文件。
导出内容包括日期、同行人数、每日安排、交通、费用区间、分类明细和提醒，演示数据带明确标记。
历史记录增加 user_export_request / export_result，保留格式、目标及版本引用，不保存文件正文。
原 respond accept 入口继续兼容，页面以“导出行程”替代接受按钮。

## 局部修改

未接受草案和正式方案的单日修改先暂存，显式执行后才生成替代草案或局部提案。预算、日期等条件同样先保存。导出前若有尚未应用的修改，需要先更新方案或放弃修改，以免误导出。

    curl -X POST http://127.0.0.1:8010/api/trips/{trip_id}/messages ^
      -H "Content-Type: application/json" ^
      -d "{\"message\":\"第二天改成室内活动，第一天和第三天别动，酒店不换。\"}"

返回 pending_action.type=proposal_confirmation，view.proposal.diff 为差异。接受：

    {"action":"accept"}

取消保留原行程：

    {"action":"cancel"}

## 攻略评审

粘贴：

    curl -X POST http://127.0.0.1:8010/api/trips/{trip_id}/documents ^
      -H "Content-Type: application/json" ^
      -d "{\"title\":\"三天杭州景点排满\",\"content\":\"第一天 09:00 灵隐寺……\",\"published_at\":\"2024-01-01\"}"

上传：

    curl -X POST http://127.0.0.1:8010/api/trips/{trip_id}/documents/upload ^
      -F "file=@guide.md" -F "title=我的攻略" -F "published_at=2024-01-01"

评审：

    curl -X POST http://127.0.0.1:8010/api/trips/{trip_id}/documents/{document_id}/review

返回 keeps / problems / to_verify / suggestions，每条含 citations 与 confidence；评审不自动修改行程。

## 知识资料与检索（4.2 A–C）

`TRAVEL_AUTH_MODE=local` 固定使用 `local_user`。多人宿主使用
`create_app(settings, actor_resolver=verified_session_actor)`，解析器验证登录态后返回
`Actor(user_id=内部用户ID)`；配置 `external` 却未注入解析器时启动失败。
此模式忽略 `X-Workspace-Id`，模型和请求正文不能设置 owner、管理员或公共发布权限。
当前提供身份适配边界，尚未实现登录页面、会话签发或独立的认证服务。

| 方法与路径 | 用途 |
|---|---|
| POST /api/knowledge/documents | 新建私人纯文本资料 |
| POST /api/knowledge/search | 当前范围的 BM25＋向量混合检索 |
| GET /api/knowledge/documents?trip_id=... | 列出本人的资料；指定旅行时包含个人通用资料 |
| GET /api/knowledge/documents/{id} | 当前版本正文、片段和索引状态 |
| GET /api/knowledge/documents/{id}/versions/{version} | 显式查看历史版本 |
| GET /api/knowledge/documents/{id}/versions/{version}/chunks/{chunk_id} | 读取有权限的原文引用片段 |
| GET /api/knowledge/documents/{id}/index-status | 查看该资料持久化的索引任务 |
| PATCH /api/knowledge/documents/{id} | 提交完整新正文、元数据和 expected_version |
| DELETE /api/knowledge/documents/{id}?expected_version=... | 校验所有者与版本后删除 |

创建示例：

```json
{"title":"成都预约资料","content":"# 预约\n请提前查看预约规则。","trip_id":null,"city":"成都","published_at":"2026-10-01"}
```

`trip_id=null` 表示个人通用资料，可在自己的旅行中复用；填写旅行 ID 时必须属于当前用户。
标题上限 200 字符、正文上限 200,000 字符。`source_kind` 默认 paste，可保存 `source_url`；
本接口只保存文本与来源，不抓取网页，也不解析 PDF/Word。

编辑使用完整替换语义；携带当前 `expected_version`、title、content 和完整元数据，
旅行资料也需保留原 `trip_id`。不能通过编辑转移资料归属或将私人资料改成公共资料。
版本过期返回 409，无权访问和不存在统一返回 404。删除必须携带版本，删除后历史正文、
片段与向量级联清理，相关任务取消；已有行程保留，失效引用不能继续注入模型。

字符引用是规范化保存正文的 Python 索引 `[char_start,char_end)`，含文档 ID 和正文版本。
新版本立即成为关键词检索依据，旧版本仅能通过显式历史接口查看。新资料索引状态为 pending，
独立 worker 执行成功后为 ready；未就绪或服务失败时显式使用关键词模式。

首次升级旧库时，会在数据库旁生成 `数据库名.pre-kb-v3.<标识>.bak` 一致性备份，
再以事务迁移资料到版本 1。旧 ID、原文和可定位片段保留；归属不明的资料隔离，不对普通用户返回。
迁移失败会回滚结构和版本号。恢复备份由用户管理，不随单份资料删除自动移除。

检索请求示例：

```json
{"query":"适合腿脚不便同行人的平缓路线","scope":"both","trip_id":"当前旅行ID","city":null,"top_k":6}
```

`scope` 为 public/private/both；只有已发布公共资料和本人的通用资料、当前旅行资料参与检索。
可以指定 `document_id` 或精确 `city` 元数据过滤；未填写城市元数据的资料不会匹配显式城市过滤。
省略旅行 ID 时只查公共及个人通用资料。查询上限 4000 字符，top_k 为 1–20；空问题返回
empty_query，不能用于隐式阅读全文。模型与 HTTP 正文都不能指定 owner。

整次结果含 mode、index_coverage、degraded_reason、embedding_fingerprint、status、items；
片段包含原文位置、来源、版本、时效、命中通道与排名。RRF 分数不是正确概率；公共文档的
public_document 类型仍表示资料主张，不自动成为实时价格、开放或预约的核验事实。

每路最多召回 20 条，RRF 常数 60，可配置。范围内使用精确余弦扫描，默认最多 1000 个片段，
超限返回 knowledge_scope_too_large，要求缩小范围，绝不静默截取一部分语料。
未知发布时间返回 unknown；抓取检查时间不会代替发布时间。查询过程中更新、删除或失去权限的片段在返回前剔除。

单独启动索引进程（从项目根目录）：

```powershell
.venv/Scripts/python.exe backend/scripts/knowledge_worker.py
```

`--once` 只处理当前就绪任务并退出：退出码 0 表示当前空间已完成，1 表示有失败，2 表示仍有延迟重试或运行中任务。
修正鉴权配置后可用 `--retry-failed --once` 显式重试；`--rebuild --once` 会清理当前空间的可重建向量并重新编码。
变更模型、维度、部署或编码版本后重启 worker，会建立独立空间；旧向量不参与新空间查询。
租约默认 180 秒，临时服务错误/超时/限流最多重试 2 次；鉴权、输入与向量契约错误不自动重试。
worker 不在 HTTP 进程中隐式启动。新正文可以在索引完成前进行关键词检索。

默认 SiliconFlow Qwen 空间的相似度门槛由合成开发集校准并绑定完整指纹。更换空间后，
未校准时语义通道仅辅助已有关键词证据的候选，并返回 relevance_not_calibrated。
自定义门槛需同时配置 TRAVEL_KB_PROFILE_FINGERPRINT 和 TRAVEL_KB_VECTOR_MIN_SCORE。

实网检索验收：`.venv/Scripts/python.exe backend/scripts/knowledge_check.py`。它只建立 work 下的
合成数据库，使用 15 条开发、15 条回归和 15 条新保留查询；开发集用于门槛选择，保留集不参与调参。
原保留集发现的名称误召回已转为回归，另补新保留问题。三种算法复用同一组真实服务编码的查询向量，
排序耗时不含网络，实际外部请求数和编码耗时另行输出。支持 --resume 复用经过原文校验的合成断点，
--use-profile 使用已登记门槛。复用向量不算本次新增请求，不读取用户资料，不生成报告文件。

## 景点身份与候选事实（D1）

身份查询使用已验证请求身份。D1 的普通查询只返回景点身份，未发布候选不进入 RAG、
Research 或规划上下文。默认本地 `local_user` 没有管理员权限；宿主在 external 模式下的
可信登录态解析器可以返回 `Actor(..., is_admin=True)`。请求头与请求正文不能授予此权限。

| 方法 | 路径 | 含义 |
|---|---|---|
| GET | /api/places?city_code=510100&name=人民公园 | 城市精确过滤；名称/别名返回全部匹配候选 |
| GET | /api/places/{id} | 基础身份，不附带未发布事实 |
| POST | /api/admin/places | 管理员创建身份 |
| PATCH | /api/admin/places/{id} | 管理员完整替换，必填 expected_version |
| POST | /api/admin/places/{id}/facts | 管理员创建候选事实 |
| GET | /api/admin/places/{id}/facts | 管理员查看候选；可按 fact_type、variant_key 过滤 |
| GET | /api/admin/places/{id}/facts/{fact_id}?version=1 | 查看当前或指定历史候选版本 |
| PATCH | /api/admin/places/{id}/facts/{fact_id} | 完整替换候选并追加版本，必填 expected_version |

身份创建示例（所有内容均为合成数据）：

```json
{
  "name": "合成展馆", "aliases": ["合成馆"], "city_code": "510100",
  "district": "合成区", "address": "示例路1号",
  "coordinates": {"latitude": 30.2, "longitude": 104.2, "coordinate_system": "GCJ02"},
  "provider_ids": [{"provider": "example", "external_id": "sample-place-1"}]
}
```

`city_code` 为六位行政区划码，格式校验不保证该代码真实存在；坐标系统支持 WGS84、GCJ02、BD09。
名称相同也不会自动合并。相同平台的外部 ID 只能绑定一个景点，冲突返回 409，整次写入回滚。
列表支持成对传入 provider、external_id 精确查找；超过 100 条要求缩小范围，禁止静默截断。

候选票价请求示例，来源 ID 必须替换为已存在的公共候选/已发布版本：

```json
{
  "variant_key": "adult.day",
  "value": {"fact_type": "ticket", "ticket_name": "成人日间票", "amount_minor": 8000,
            "currency": "CNY", "includes": ["日间入馆"], "channel": "合成官方渠道"},
  "conditions": {"audience": "成人"},
  "valid_from": "2026-10-01", "valid_to": "2026-10-31",
  "source": {"document_id": "public-source", "version": 1,
             "char_start": 0, "char_end": 7, "quote": "成人票80元。"}
}
```

source 的区间为保存正文的 Python 字符索引 `[start,end)`，与 quote 必须逐字一致。私人、隔离、
不存在的来源不接受；检查在写事务内执行。D1 仅校验类型和引文存在，不表示来源权威、内容支持
提取值或页面确实属于该景点；这些须由 D2 的管理员审核。公共来源现在通过下节独立管理入口
导入和发布，不能通过私人文档接口改 visibility 来创建公共来源。

四类 value 使用 fact_type 区分，未知字段被拒绝：

- opening_hours：IANA timezone、weekly 星期安排、exceptions 特殊日期。星期 1–7 表示周一至周日；
  规则包含 weekdays、closed、slots，特殊日期使用 date。slot 为 start/end（HH:mm）与
  end_day_offset（0 或 1），跨午夜必须明确标 1。未列出的星期保持未知。
- ticket：ticket_name、amount_minor（整数分或 null）、currency、includes、channel。
  0 表示明确免费，null 表示未知。首版支持 CNY、USD、EUR、GBP、HKD、MOP，均按百分之一货币单位
  存储；其他小数位制度的币种需先扩展契约，禁止默认当作人民币分。
- reservation：required（布尔或 null）、channel、min_advance_days、max_advance_days、instructions。
- notice：text、category（closure / restriction / general）；生效期与适用条件仍在事实外层保存。

conditions 支持 audience、年龄上下限（周岁）、身高上下限（厘米）与 notes；各范围包含端点。
valid_from / valid_to 为事实适用日期，包含两端，缺少任何一端表示适用边界未完全说明；抓取/检查
时间沿用公共文档版本字段，不替代有效日期。variant_key 区分票种和场景，编辑不能改变事实类型
或 variant_key。多票种、不同有效期乃至冲突候选可以并存，D1 不选择权威值或静默覆盖。

候选列表的 visit_date 只标注 date_applicability：not_evaluated、within_declared_range、
outside_declared_range、unspecified。它不解析星期、临时闭馆或预约可用性，也不代表信息新鲜度。
编辑记录的 status=candidate，publication_status 另报 unreviewed / published / conflicted /
needs_review / retracted / superseded，区分编辑版本与发布版本。管理侧原始记录的
usable_for_planning=false，因为它没有绑定到访条件；实际规划使用下节 D3 查询结果。
普通用户读取管理侧事实返回 403。
版本化事实保留原始来源；来源变更不会使旧事实自动获得新核验时间。

当前数据库结构版本为 9，原库升级前保存对应版本的 `.pre-kb-v9.*.bak` 一致快照，私人文档与 D1 事实原样保留。
营业时区使用标准库 zoneinfo，Windows 所需 IANA 数据由 requirements.txt 的 tzdata 提供。

## 公共来源、人工审核和发布（D2）

所有下列接口仅允许可信服务端 Actor 的管理员，普通用户返回 403；本地默认 local_user 无此权限。
当前提供手工公开原文导入及人工审核，不发起网页请求，也不给模型暴露审核/发布工具。
网页采集、自动事实提取与自动发布门槛在 E 阶段实现，结构化事实消费已由 D3 接入。

| 方法 | 路径（均以 /api/admin/knowledge 开头） | 含义 |
|---|---|---|
| POST / GET | /source-policies | 创建 / 列出来源规则 |
| GET | /source-policies/{id}?version=1 | 规则当前或历史版本 |
| PATCH | /source-policies/{id} | 完整替换规则，必须提供 expected_version |
| POST / GET | /documents | 手工公开候选 / 列最新候选元数据，可用 place_id 过滤 |
| GET | /documents/{id}?version=1 | 公开候选的最新或指定版本，管理员可看未发布历史 |
| PATCH | /documents/{id} | 创建后继候选，expected_version 为最新编辑版本 |
| POST | /documents/{id}/reviews | 记录管理员人工审核 |
| POST | /documents/{id}/publish | 消费批准的审核快照并发布 |
| POST | /documents/{id}/retract | 撤回当前公开版本 |
| GET | /documents/{id}/history | 审核、发布与失效轨迹 |

来源规则的请求示例：

```json
{
  "institution": "合成展馆管理处",
  "url_prefix": "https://example.org/place",
  "place_ids": ["place_已创建的景点ID"],
  "allowed_fact_types": ["ticket", "reservation"],
  "allow_body_storage": true,
  "check_interval_hours": 24,
  "enabled": true
}
```

规则限制明确机构、景点 ID、页面范围和事实字段。匹配精确 HTTPS 域名及路径段，
example.org.evil 和 /place-other 均不属于 https://example.org/place。
规范 URL 移除片段、保留查询串；不能带凭据、非默认端口或有歧义的路径编码。
这些只是存储/审核规则，不替代未来网页工具对 DNS、内网与逐次重定向的检查。
allowed_fact_types 为空时仅允许参考正文，不能发布结构化事实。
allow_body_storage=false 的规则可登记，但此阶段拒绝其正文导入；链接型采集留在后续。

公开候选请求包含 policy_id、place_id、source_url、title、content、可选 city、published_at，
以及带时区 fetched_at。fetched_at 表示管理员实际读取原文的时间，不能在未来；来源未提供
发布时间时 published_at 留空。检查时间和下次检查按规则分别保存，不替代事实有效期。
正文仍按规范化字符索引定位。此入口不接受私人文档 ID、owner_id、visibility 或自动发布字段。
公开 canonical URL 全局去重，与私人文档去重范围独立；重复 URL 创建返回 409，引导编辑已有公共文档。
同一公共文档当前只绑定一个景点和一份规则，不能通过编辑转移归属。

文档人工审核请求示例：

```json
{
  "expected_version": 1, "expected_policy_version": 1, "expected_place_version": 1,
  "decision": "approve", "checks": ["source_identity", "body_permission"],
  "rationale": "管理员已核对原页面所属对象，并确认该来源允许保存参考正文。"
}
```

通过后返回 review_id。发布请求为 `{"review_id":"review_...","expected_version":1}`。
拒绝使用 decision=reject 并给出理由；被拒绝版本不能发布，须编辑为新候选。
审核保存来源正文哈希、元数据、当时的规则和完整身份快照，身份后来修改仍可追溯。
审核绑定当前候选及发布指针的状态，发布重新计算快照；目标版本、规则、身份、撤回状态
或最新审核变化后，旧批准失效。审核一次消费，重放返回 409。

候选新增不产生索引任务；候选编辑不改变当前公开正文。发布在同一事务中切换当前版本，
使旧引用、旧索引租约和依赖旧来源的事实失效，再提交新索引意图。Embedding 由已有 worker
异步执行。索引未就绪时当前正文仍可关键词检索，不回退到旧正文。
单纯重复导入相同正文/元数据不会创建新版本、重复编码或伪造新检查时间。
已超过检查周期的来源不能审核/发布；管理员重新读取并提交后会建立新候选并重新审核，
相同正文的向量可通过已有 worker 的同文档相邻版本复用。自动定时刷新未实现。

公共正文经批准后仅成为带引用的参考资料，不能据此把全部内容当成结构化事实。
事实审核/发布接口为：

| 方法 | 路径 | 含义 |
|---|---|---|
| POST | /api/admin/places/{id}/facts/{fact_id}/reviews | 人工确认字段、原文、条件与日期 |
| POST | /api/admin/places/{id}/facts/{fact_id}/publish | 消费审核并发布确定版本 |
| POST | /api/admin/places/{id}/facts/{fact_id}/retract | 撤回确定事实版本，保留原因 |
| GET | /api/admin/places/{id}/facts/{fact_id}/publication | 全部版本发布记录与冲突 |
| GET | /api/admin/places/{id}/facts/{fact_id}/history | 审核与操作轨迹 |

事实的审核请求结构同文档，批准必需 checks=[source_identity,evidence_support,conditions_dates]。
服务要求来源是当前已发布版本、同一景点、规则允许该字段，且原文区间逐字一致；管理员须人工
确认提取值受原文支持。类型校验、引文存在或模型自报置信度不能代替这项人工判断。
事实编辑的新候选与原已批准版本分开，新版本重新审核发布后旧发布才退出。

同景点、同 fact_type 和 variant_key 的不同值，在日期/适用条件可能重叠时产生持久化冲突。
不同票种、互不相交日期、能证明互斥的年龄或身高条件可并存。日期端点包含；仅人群文字不同
不能证明互斥。冲突发布返回 HTTP 200 的显式 `status=conflict` 与 conflict_ids，双方 publication_status
变为 conflicted；调用方必须检查业务状态，不能把 HTTP 200 当成已经发布。即使前两条已冲突，
第三条也会检查冲突中的值。管理员带理由撤回一方后，另一方仍需重新审核和发布，不自动恢复。

撤回请求为 `{"expected_version":1,"reason":"至少十字符的撤回原因"}`。
文档撤回立即使普通正文、版本引用、后续模型证据和旧索引写回不可用，管理员保留历史可追溯。
来源规则变更或景点身份变更同样原子失效相关发布及依赖事实；旧事实不能自动获得新核验时间。
已发布但超过检查周期的参考文档在 RAG 标 stale；命中保留 fetched_at、last_checked_at、next_check_at。
结构化事实通过下节 D3 绑定实际日期与条件，按字段状态判断是否可用，不把原始发布记录直接用于规划。

## 按日期解析景点事实（D3）

普通已登录用户可以调用，管理员也遵守同一公共发布边界：

```text
GET /api/places/{id}?visit_date=2026-11-06&ticket_variant=adult.day&audience=成人
POST /api/places/{id}/query
```

GET 不带 visit_date 时保持原来的基础身份响应；票种/人群参数必须同时带日期。
GET 可带 age、height_cm；POST 使用严格类型并拒绝身份、审核及未知字段，例如：

```json
{
  "visit_date": "2026-11-06",
  "visitor": {"audience": "儿童", "age": 10, "height_cm": 130},
  "ticket_variant": "child.day"
}
```

返回 place、query、opening、ticket、reservation、notices、facts、excluded、warnings 及
resolution_fingerprint。facts 只含适用的当前公共事实引用，保留事实版本、审核 ID、规则版本、
来源 URL、原文版本/位置、检查时间。未通过来源/日期/条件检查的发布只返回 excluded 的 ID 和原因，
不回显撤回值或旧引文；候选和未发布历史不进入此查询。

每次查询在一个读快照里重查当前发布指针、身份、规则、审核、未解决冲突及原文位置。
next_check_at 已过或检查时间未知时不返回确定值。来源新鲜与事实有效日期分开判断；有效区间
包含两端，缺少任一日期边界标 date_range_unspecified，不能作为永久有效事实。
未来到访超过下次检查点会给 visit_requires_source_recheck，当前解析只代表已知规则的规划依据，
不保证届时实时营业/余票，自动刷新仍属后续阶段。

- opening.status 为 open / closed / unknown / ambiguous。open 表示当天有开放区间，
  不是“此刻正在营业”。intervals 使用带地点时区的完整日期时间，特殊日期覆盖星期规则，
  没有给出的星期保持未知；跨午夜保留日期，午休缺口不合并。夏令时跳过或重复的墙上时间
  无法唯一对应时返回 unknown，要求补充依据。
- closure 公告新增 closure_scope=whole_place / partial / unspecified，默认 unspecified，
  旧公告不会被自动升级为整景点闭馆。只有明确 whole_place 才覆盖常规安排为 closed；
  partial 仅提示局部限制，unspecified 使整体开放情况待核实。
- ticket.status 为 known / unknown / needs_context / ambiguous。多票种不自动选最低价，
  可用 ticket_variant 精确选择；金额 null 保持未知，0 才表示明确免费。年龄/身高/人群标签
  逐项匹配，未知条件不视为满足，来源的自由文字条件需要人工补充。人群标签精确匹配，
  不从“儿童”“成人”等词推算年龄或身高。
- reservation.status 为 required / not_required / unknown / ambiguous，同时返回规则渠道、
  最早/最晚办理日期及 booking_window_status。预约已开放、尚未开放、已截止和未知分开；
  没有实际预约工具或订单证明时，不能称已预约。

KnowledgeQuery 增加 place_id，可在 BM25/向量召回前精确过滤到该景点的已发布公共文档。
未绑定景点的私人资料不会冒充此过滤条件的匹配结果；不按正文名称猜关系。

`backend/app/tools/places.py` 提供绑定 Actor、旅行、需求和访客回调的 @tool 工厂。
模型参数仅有 place_id、visit_date、ticket_variant，不接受伪造年龄/身高/人数、身份、来源时效
或审核权限。旅行归属每次检查，查询日期受旅行范围限制。工作流绑定 group=True，按需求里
成人/儿童/婴儿各类数量分别查，再以整数人民币分合计；未知优惠资格或未核验汇率导致总价未知，
不能把剩余成员当免费。单访客工具查询可以由服务端显式绑定年龄/身高。

Research 使用 provider+外部 ID 精确关联公共景点，有高德区县 adcode 时再核对市级前缀；
不按名称自动关联，不从未知行政区划推测城市。未绑定的 POI 保留原工具通道；绑定后过期、
冲突或缺失的结构化信息不会回退到旧静态票价/开放时间。当前没有仅凭城市名称从公共库自动
构造全量候选的入口，仍通过既有 POI 搜索取得候选。

调用实际经过 @tool 并记录工具状态；规划、返工及核验前重新解析。模型仅获得目标日期的
开放区间、全组费用、预约/公告和必要引用，省去重复原文与人群完整记录。公告用于解释的文本
最多 400 字符并标 text_truncated，执行逻辑依赖完整结构字段；完整原文仍可沿版本引用查询。
午休缺口、已知闭馆、错价及已过预约截止由代码检查，未知信息保留警告和预算缺项。
所有行程时间统一为北京时间朴素时间，地点时间会先换算；已锁定金额不因新报价擅自修改。

证据使用 public_fact（已审核且按日期/条件解析），与 public_document、tool_fact 区分；
全部缺失时为 unverified。旧证据恢复时重算解析指纹，事实撤回、新冲突、人数变化或来源过期
会移除旧结论；HTTP 检查点读取也清理对应按日派生缓存。
正式接受行程/修改提案前再次核验，仓储提交在同一 BEGIN IMMEDIATE 写锁内复查，避免检查后
恰好撤回来源的竞态。变化时返回 409，不保存新正式版本；可取消旧草案并重新规划。

## 执行记录

    curl "http://127.0.0.1:8010/api/trips/{trip_id}/events?after_id=0"

事件包含 agent、event_type、status、summary、payload、duration_ms；密钥字段已脱敏。

## 偏好

    GET  /api/memory
    POST /api/memory                  {"key":"interest","value":"自然景观","source_text":"用户手动填写"}
    POST /api/memory/proposals        {"key":"pace","value":"轻松节奏","source_text":"用户说……"}
    POST /api/memory/search           {"trip_id":"...","task":"planner","query":"博物馆","top_k":6,"preference_char_budget":2400,"max_constraints":12}
    POST /api/memory/{id}/confirm
    POST /api/memory/{id}/reject
    GET  /api/memory/{id}/history
    PATCH /api/memory/{id}             {"value":"更慢的节奏","expected_version":2}
    DELETE /api/memory/{id}

用户主动 POST /api/memory 即为明确保存；模型提取的建议仍需确认。编辑保持逻辑记忆 ID，生成新内容版本，旧版本及其来源以 superseded 快照保存，supersedes_version / superseded_by_version 标明替代关系。删除该记忆同时删除历史快照。

冲突策略按相同主体、属性、范围和条件检查，跳过过期记录。同一属性下不同的明确限制须由用户合并或修改；独立限制可用更细属性表示，例如 transport_night_flights、transport_transfers。

阶段 3.4 起，已确认限制会被翻译成确定性执行：交通筛选（排除夜班、只保留铁路、换乘上限）与每日景点容量（规划与核验共用同一上限）。无法确定性执行的属性显式标记 `unapplied`，不会被当作已生效。执行结果通过工作区视图的 `memory_effects` 返回，包含被排除的具体班次号；`POST /api/trips/{id}/respond` 的响应同样带有该字段。

只有 confirmed 且未过期、主体/范围/条件符合本次旅行的记录才进入适用结果；pending 只是建议。条件未知进入 needs_context，不当成已匹配。明确限制涉及的条件未知时，工作流先澄清。

阶段 3.2 的搜索接口使用已保存的 requirements.travel_context（party、purpose）、目的地与旅行 ID。查询文本只参与词项召回，不作为修改旅行条件的指令。请求不接受 owner_id、主体或临时条件；旅行不存在返回 404，非法参数返回 422。task 支持 coordinator、planner、research、transport、validator、guide_review、lookup；当前工作流接入协调、规划、核验与交通，research / guide_review 的取值仅用于只读检索，尚不代表对应 Agent 已消费记忆。

工作区隔离：请求可带 `X-Workspace-Id`（小写字母/数字/下划线/连字符，≤64），服务器据此分区记忆。**这不是鉴权**，非法或缺省值退回默认工作区 `local_user`。

阶段 3.1–3.5 的响应包含 `constraints_omitted` 与 `diagnostics`（considered、按原因分组的 excluded、excluded_samples、task_keys、各通道命中数、vector_status、vector_error、weights）。4.1 新增 `vector_space`（模型、维度、版本、部署指纹），不含密钥和原始地址。旧 `max_constraints` 请求参数已弃用，仅兼容接收，不会截断限制；所有适用硬限制完整返回，`constraints_omitted` 恒为 0。向量契约异常标 `invalid`，服务故障标 `unavailable`；两者均整轮回落到属性/BM25，`vector_error` 提供稳定错误码，例如 `embedding_not_configured`、`embedding_timeout`、`embedding_rate_limited`。

响应包含 constraints、preferences、needs_context、overridden、conflicts、questions、omitted_preferences、preference_char_count、constraints_omitted 和 diagnostics；每项携带 memory_id、version、source、scope、conditions 与 reasons。coordinator/planner/validator 总是单独返回所有适用限制，其他任务按属性或查询词项确定相关限制；限制不受 top_k 或偏好字符预算裁剪。普通偏好先过滤适用范围，再按"结构化 / BM25+同义词 / 语义向量（离线哈希）"三路加权排序；字符预算按完整命中项序列化大小计算，不等同于 token 预算。lookup 默认按查询内容召回，也可通过 keys 指定属性；不会为了填满 top_k 而补入未命中任何通道的记录。

本次明确选择保存在 requirements.preference_overrides；pace、interests、allowed_modes 映射为 pace、interest、transport。未提交字段的程序默认值不产生覆盖项。同属性普通偏好被本次选择覆盖，长期记忆不变；与明确限制表述不同会返回待澄清分歧，只有已知节奏别名做归一，不声称实现任意语义矛盾判断。多值兴趣可共存，单值节奏优先本次旅行范围、目的地范围，再比较已满足的条件数量；最高优先级仍不同则询问用户。

需求确认恢复及规划前重新查询当前版本，不复用检查点里的旧命中。记忆补问期间保留局部修改范围和原基准版本，回答后继续原任务。`memory_retrieval` 事件记录检索依据；`memory_effect` 事件记录"哪条限制排除了哪些候选"。记录被读出不等于约束已执行或已通过核验。`backend/app/tools/memory.py` 提供绑定身份及旅行条件的 `@tool` 查询适配器。4.1 已接入硅基流动 Qwen/Qwen3-Embedding-8B 的调用链、版本化批量缓存与失败降级；真实模式需独立配置 Embedding 密钥，离线模式不联网。资料库已接入混合检索，完整请求预算由下节统一上下文入口提供；历史摘要仍属后续工作。记忆配置及实网验收方式见 docs/memory.md。

## 统一上下文与完整请求预算

协调、规划/局部修改、核验、攻略评审共用 app/context/；交互历史、按角色选择、结构化摘要
和派生来源失效已接入。模型使用原有真实消息角色与运行时输出 Schema，摘要不写入长期记忆。
服务端生成信息包类别、适用角色、资源版本、范围、有效性和必保/可省略标志，
正文自称 system、required、已批准等不能取得权限。

默认角色预算如下，单位 tokens；这是应用预算，不是模型规格。窗口小于 256K 时使用保守档：

| 角色 | 输入上限 | 输出预留 | 安全余量 |
|---|---:|---:|---:|
| coordinator | 24576 | 4096 | 4096 |
| planner（含 revision） | 32768 | 16384 | 8192 |
| validator | 32768 | 8192 | 8192 |
| guide_review | 32768 | 8192 | 8192 |

窗口 ≥ 262144 时改用与容量匹配的一档（同一套校验；显式 `TRAVEL_CONTEXT_PROFILES` 仍覆盖）：

| 角色 | 输入上限 | 输出预留 | 安全余量 |
|---|---:|---:|---:|
| coordinator | 65536 | 8192 | 8192 |
| planner（含 revision） | 131072 | 32768 | 16384 |
| validator | 65536 | 16384 | 8192 |
| guide_review | 65536 | 16384 | 8192 |

输出预留按 2026-10-29 本机真实调用校准（5 天紧凑行程）：planner 实际 8.5k / 13.3k tokens，
旧上限 16,384 被写满后截断；validator 7.0k / 7.3k，旧上限 8,192 已用 89%；coordinator 一次追问
4,049，旧上限 4,096 已用 99%。输出量随天数与每日景点数线性增长，因此按"实测最坏值 × 约 2 倍"
预留，而不是按典型值。`finish_reason=length` 时按既有规则拒绝不完整结果（不解析、不修复残缺
JSON），错误 details 记录 `output_chars`、`completion_tokens`、`day_marker_count`、`item_marker_count`
与 `remedy`，用于区分"内容冗长"与"数组重复循环"，且不记录模型正文。
结构化输出中的说明字段（`summary`、`notes`、`cost_note`、`message`、`suggestion`、评审条目 text）
有显式长度上限，避免单条说明吃掉输出预留；业务字段、金额与引用不受该上限影响。

为什么需要两档：未配置 tokenizer 时按 UTF-8 字节保守计数（中文 1 字 ≈ 3 个单位），
coordinator 的系统提示词 + `LLMDecision` Schema 实测约 19872 个单位，占保守档 24576 的 81%。
一次格式修复（按规则携带完整无效输出）或一轮交互历史就会触发 `context_required_overflow`，
用户看到"必保信息超过输入预算"，但任务本身并不大。1M 窗口下没有理由把应用预算压在 24K。
错误信息现在包含估算、上限与静态开销（`details.system_and_schema_estimate`），并提示可用的
配置项；`context_rejected` 事件记录同样的数字，便于定位是提示词/Schema 增长还是任务过大。
官方 deepseek-flash 端点已内置并校验匹配 tokenizer（版本与摘要写死），估算与真实用量差异
记录在 `context_usage` 事件；自定义端点仍需显式配置。

配置校验保证 input_limit + output_reserve + safety_margin 不超过模型窗口，output_reserve 不超过
提供方输出上限。官方 https://api.deepseek.com（或 /v1）+ deepseek-flash 使用 2026-10-27
/models 核验登记的 1048576 窗口及 393216 最大输出；兼容代理不能因模型同名就借用规格。
其他模型/端点必须显式设置 TRAVEL_LLM_CONTEXT_WINDOW、TRAVEL_LLM_MAX_OUTPUT_TOKENS，
未确认时返回 context_window_unconfigured。登记规格须在服务/别名版本变化时重新核验。

TRAVEL_CONTEXT_PROFILES 接受局部覆盖的 JSON，例如：

```text
{"planner":{"input_limit":49152,"output_reserve":32768,"safety_margin":8192}}
```

不修改本地 .env，也不自动更换模型、推理模式或服务商。输出预留实际发送到 API；
DeepSeek 继续使用官方 max_tokens 参数名，不让 SDK 的自动改名导致限制被忽略。

首次任务与格式修复都经过最终请求构建器：系统提示词、实际 Schema、所有消息、
实际工具定义及协议余量都计入。Schema 当前位于 system 中只计一次，不虚算未发送的工具。
官方 api.deepseek.com + deepseek-flash 默认加载随项目提供的 V4.1-Flash tokenizer，
固定官方仓库提交版本和 SHA-256，并保留其 MIT 许可证；运行时不联网下载。
context_prepared.tokenizer_source 记录文件来源、版本和摘要。其他服务商/模型不自动复用。
文件位于 `backend/assets/tokenizers/deepseek-v4.1-flash/tokenizer.json`，许可证在同目录。
来源为 [DeepSeek 官方模型仓库固定版本](https://huggingface.co/deepseek-ai/DeepSeek-V4.1-Flash/tree/314113f8a7dadb388215396ba5fbee2c610a04d6)。
手动指定本地 tokenizer 仍需同时设置 TRAVEL_CONTEXT_TOKENIZER_PATH 与对应
TRAVEL_CONTEXT_TOKENIZER_BINDING（事件 budget.binding 是端点/模型/容量版本指纹）；手动配置优先。
分词器不可用或绑定不匹配时使用 conservative_bytes：最终 JSON 的 UTF-8 字节长度加协议开销，
宁可多算但不称精确上界，不使用字符数除以 4 或别的模型分词器冒充精确计数。
即使文本 tokenizer 匹配，提供方隐藏消息模板仍需估算，因此标 matched_text_with_protocol_estimate。
响应 usage 才是真实输入/输出量；同一客户端发现低估时提高后续保守系数，不因一次高估自动放松。

需求、当前请求、硬约束、待澄清冲突、确认状态、锁定项、修改范围/基准版本及必要引用始终完整。
task_context 从服务端旅行记录生成，不接受任务正文覆盖。原始用户请求与模型整理的局部修改
instruction 分开传递。核验必要证据、待评片段也不能当普通背景淘汰。
普通偏好、未依赖的说明片段、候选与工具详情可按完整信息单元取舍，不截断 JSON、金额/单位、
单条硬约束或引用。复用 planning_day、validation_evidence 的字段投影；不改记忆/RAG 排序算法。
预算压力时先给可选类别软额度，再将剩余空间借给能完整容纳的单元，最终恢复上游顺序。
类别参考额度为 candidates=6144、weather=2048、routes=4096、memory=1024、rag=4096、evidence=4096；
没有压力时不会仅因某类别超过软额度删除它。发生预算省略时向模型提供 _context_selection 覆盖度。

构建及实际 HTTP 发送前复核来源，沿用既有 Actor、文档版本/引用和公共事实 sanitize_evidence。
基础记忆读取失败返回 memory_constraints_unavailable；源集合指纹还检测检索后新增的限制，
不能只看原来返回的 ID 而把空限制快照当作仍然有效。记忆变更、私人资料删除/更新/越权或
公共事实撤回/冲突/过期导致必需来源失效时停止任务，要求重新读取。已有节点和正式提交
边界的重查继续保留；这不是模型请求执行期间持有数据库锁。

格式修复保留首次实际发送的资料，完整附带失败输出和结构错误位置；不再截取前 6000 字符。
完整修复请求装不下就返回超限，不重新淘汰可能已经被输出引用的依据。
finish_reason=length 时直接返回 context_output_limit，不把截断 JSON 当完整结果或继续格式修复。
核验/评审不会把 ContextError 降级成普通“语义模型不可用”警告继续确认。

事件复用现有机制：context_prepared、context_wire_checked、context_usage、context_rejected，
记录角色、预算、计数方法、类别估算、完整单元选入/排除数量、原因、真实 usage 与偏差。
不记录完整上下文、原始聊天、失败输出或密钥。类别估算不含全部协议开销，不等于最终请求计数；
summary_count 表示本次实际选入摘要数；另记录历史选入/排除原因、覆盖范围、摘要版本及
复用状态、压缩前后估算、近期轮次数量与失效数量。计数为当前 tokenizer/保守估算结果，
不将估算差异称作真实提供方 token 节省或模型效果。

稳定错误码：context_window_unconfigured、context_budget_invalid、context_required_overflow、
context_input_overflow、context_dependency_unavailable、context_tool_sequence_invalid、
context_request_unprepared、context_request_changed、context_output_limit、memory_constraints_unavailable、
context_history_unavailable、context_history_overflow、context_summary_failed。
必保内容超限时应缩小任务范围或显式调整配置，不能通过丢弃限制完成调用。

## 交互历史

`GET /api/trips/{trip_id}/history?after_seq=0&limit=100` 返回 `items`、`next_after_seq`、
`has_more`；`limit` 为 1–200，下一页传前页 `next_after_seq`。与运行事件接口分开，
不向原有旅行详情响应一次性加载全部历史。所有读写沿用旅行所有者校验；已知 ID 或管理员标志
不能访问其他用户私人历史。没有历史写入 HTTP 接口，角色、类别及确认对象由服务端生成。

每条记录包含稳定 `seq/id`、`trip_id/run_id/parent_id`、`kind/role/status`、完整结构化
`content`、`references` 和时间；`historical_only=true` 表示它只能证明当时发生了什么。
当前事实、确认状态、版本及业务执行仍以既有仓储和检查点校验为准，禁止从历史直接恢复积极结论。
记录的 role 描述业务来源，不能直接映射为模型消息的 system 角色；历史选择与摘要必须
继续经过统一上下文构建器。行程版本读取以当前状态列为准，已替代版本不会因旧正文快照
仍写着 accepted 而重新获得当前正式版本的标签。

主要记录类型：

| kind | 内容及含义 |
|---|---|
| user_request | 用户原话和首次手填需求；与模型抽取结果分开 |
| user_requirements_patch | 用户直接修改的字段及是否继续执行 |
| user_decision | confirm/edit/accept/cancel 等明确动作与当时确认对象、需求快照或版本引用；status=submitted 不代表生效 |
| requirements_update | 字段已保存及当时确认状态；保存不代表用户批准 |
| workflow_continuation | PATCH 后服务端生成的继续指令；不伪造为第二条用户原话 |
| workflow_result | 当前处理结束时观察到的需求、确认状态、待处理类别、正式版本、局部范围、结果及失败码 |
| system_suggestion | 系统展示的待确认动作/补问，草案和提案通过版本引用回读；不会因被记录而获批准 |
| tool_call / tool_result | 同一个 call_id 配对；记录角色、工具、成功/失败、错误码、查询时间及事实类别 |
| user_review_request / review_result | 按需攻略评审的请求、资料版本、执行模式和分类数量；评审不等同于接受行程 |

用户输入及结构化需求不经过事件日志的字符/列表截断。工具历史不复制大结果或密钥，
只记录通信元数据，事实内容由现有 Evidence 仓储提供，工作流结果关联实际使用的证据、记忆
及行程资源；不将同一运行的所有证据冒充某一次工具调用的精确输出。攻略评审响应目前不缓存
含原文引文的正文，只记录来源版本和执行状态。没有工具结果记录的 call_id 表示未完成或进程
中断，不能推断成功；只有 submitted 输入而没有处理结果时也不能推断已应用。

来源引用随读取重新检查：资料更新/删除/撤回、记忆版本或状态改变、公共事实冲突/失效及工具
valid_until 到期会使对应引用不可用；状态为 failed/unknown 的证据不会标为成功。
`available` 表示引用当前可访问且未失效，`current_status` 表示资源当前状态，二者不能混作
“事实已核验”。历史和摘要仅以带来源的背景数据参与模型输入，使用时校验全部依赖；
当前事实、任务范围和确认状态继续以必保区及现有业务仓储为准。

SQLite 结构版本升级到 9，沿用现有升级前 SQLite backup、同库事务及版本号提交机制；
不迁移、补造旧事件为完整交互历史。旧库从升级后开始积累记录。历史、业务状态与 LangGraph
检查点没有共同的原子事务，进程在业务提交后、处理结果落库前退出可能留下 submitted 记录；缺少结果应回读
当前仓储/检查点核对，不能据此重放确认操作。结构化摘要保存在同库 context_summaries 中，
不增加模型调用，不改变记忆检索、RAG 排序或长期记忆生命周期。
业务已处理后历史保存失败返回 503 / interaction_history_unavailable，保留真实业务状态，
提示先刷新旅行状态，不能自动重提确认或把正式版本改成失败。

## 历史选择、结构化压缩及恢复

模型入口服务端生成 `_history_context`，调用者 payload 中自报的同名字段会被忽略。
历史/摘要全部放在 user 任务 JSON 中；其中记录的 role 不会提升为真正 system 消息。
当前交互由作用域 ID 排除，当前请求与完整任务数据已在必保区，避免重复当作旧历史发送。

角色选择使用已持久化的事件类型、资源 ID、基准版本及日期范围，不按关键词打分：

| 角色 | 历史选择范围 |
|---|---|
| coordinator | 本旅行需求、确认、近期交互及其处理状态；工具仅有通信元数据 |
| planner / validator | 公共需求修改/需求确认，或匹配当前基准版本、局部范围的完整轮次；当前约束与核验依据仍由原 payload 完整提供 |
| guide_review | 当前被评文档相关的轮次；不读取全部聊天或其他文档历史 |

先复核来源，再投影重复的工作流需求快照；当前完整 requirements 始终保留，用户原话、
明确补丁和确认目标保持完整。引用不可用时整个关联派生轮次退出，避免旧资料或偏好从摘要
回流。父交互将用户请求、确认提交、工作流结果及工具调用/结果聚合，不能拆散成孤立消息。
业务结构及来源完全相同的整轮副本先去重，保留最新完整代表、等价轮次 ID 与全部源覆盖；
不同 call_id、工具结果或确认对象不会被合并。
不把旧的截断式事件日志补造成历史，也不下载或运行通用终端工具。

默认 TRAVEL_CONTEXT_HISTORY_SHARE=0.25，是完整输入预算的历史软额度，非新增窗口；
TRAVEL_CONTEXT_RECENT_SHARE=0.4 表示该软额度中近期完整轮次的参考份额。
默认协调历史参考 6144，其他模型角色 8192；实际计数包含结构、引用和摘要元数据，
最终请求仍受原角色输入上限、输出预留与安全余量约束。

触发顺序：按角色/范围及有效性筛选、投影工具元数据和重复快照、尝试完整组装并减少可选
材料；选中历史超过软额度，或最终请求仍超限时，按实际估算选择近期完整轮次，将更早前缀
结构化压缩。至少保留最近一个完整轮次，原文中任何 JSON、金额/单位、硬约束及引用都不
做字符串截断。软额度允许借用空闲空间；摘要失败或不够紧凑而完整历史仍可容纳时，保留完整
历史并记录降级原因；否则返回 context_summary_failed / context_history_overflow，要求缩小
任务或调整配置。不能通过丢失关键历史继续执行。

摘要采用确定性事件归类及完整结构去重，不做模型自由改写，故没有额外摘要模型请求。
摘要区分覆盖历史中的目标、明确用户动作、系统建议、历史待确认、取消/替代、未解决问题及
当时状态观察，并列出源交互 ID、来源引用、first_seq/last_seq 和版本。
user_decisions 标记 submitted_only，并引用实际观察结果；不会从“讨论/建议”生成批准。
局部 scope_day_indexes、base_version_id、失败工具、未知价格和预约未完成等状态原样保留。
当前目标、硬约束和真实确认状态仍由当前任务必保区提供；历史 goal_scope 不扩大局部计划。
原始用户表达无法安全删减时完整保留，互异长文本可能压缩不足，系统选择明确超限。

context_summaries 是可追溯派生记录：按角色、覆盖源指纹、记忆分区及依赖指纹复用；
重建增加版本，保留旧记录并标为 invalid（原因包括 source_missing/source_changed/
dependency_changed/strategy_changed）。first_seq/last_seq 表示外包范围，精确覆盖以源 ID
列表为准，不能假设跳过的其他角色消息也被总结。摘要不缓存到 LangGraph 检查点，不作为
另一套事实来源，不自动生成长期偏好。

依赖包含当前旅行需求/人数/预算/确认对象/正式版本、记忆集合（含原空集合新增和到期）以及
引用的可用性和证据指纹。资料编辑/删除/撤回、公共事实冲突/过期、工具同 ID 刷新或有效期
到期、记忆修改/删除及旅行条件变化时，在组装、最终 SDK 发送和检查点读取/恢复边界惰性
失效；不要求后台定时任务才能生效。失效摘要不进入后续上下文，重建只使用当前可用来源。
文档原有 stale（发布日期缺失或较旧）仍表示可信度降低的资料主张，不擅自改成撤回；
保持原 fact_type 和时效警告，不能升级为当前工具事实。显式 valid_until 到期仍使引用失效。
检查点的证据按 ID 回读当前仓储；人工确认还核对当前条件、记忆快照和实际行程引用，变更
后要求重新核验，不用暂停前的旧积极结论提交正式版本。复用的是现有权限、来源和版本规则，
没有新增公共采集、网页工具、MCP 或智能体协议任务。

### 工具执行边界

记忆、景点、地图、交通和知识资料的当前业务调用经过服务端创建的 `@tool` 与
`RunContext.invoke_tool`。模型或调用参数只能选择工具定义中允许的字段；Actor、旅行 ID、
记忆工作区、城市、日期、乘客和文档范围由可信工厂绑定。运行时使用角色清单和注册政策
拒绝未注册工具、越权角色、额外参数和错旅行绑定，失败在底层服务执行前返回。

同一 `run_id` 的工具次数和累计执行时间记录在业务库：每次实际尝试先原子预留次数；
同运行只允许一个在途工具，重启后可回收过期租约。默认单次 15 秒、累计 180 秒、
最多 128 次尝试，重试默认 0 次。允许重试的只读错误由服务端政策指定，重试仍占次数，
且不延长原始截止时间。配置项为 `TRAVEL_TOOL_TIMEOUT_SECONDS`、
`TRAVEL_TOOL_TOTAL_SECONDS`、`TRAVEL_MAX_TOOL_CALLS_PER_RUN` 与
`TRAVEL_TOOL_MAX_RETRIES`。全部耗尽时返回稳定错误码，不把失败解释为无约束、
无资料或无报价。

每个逻辑调用保留一对共享 `call_id` 的 `tool_call/tool_result` 历史；实际重试次数、
最终状态和错误码附于元数据。成功但空结果标 `empty`，检索降级标 `partial`，
工具失败标 `failed`。执行记录不复制原始参数、私人正文或大结果，当前事实仍以
Evidence / 版本化仓储为准。高德 HTTP 与 Embedding 请求继承剩余时间预算，
MCP 当前单次查询使用协程超时；同步第三方调用无法被任意强杀，返回后还会检查
截止时间及取消租约，迟到结果不可进入业务证据。

MCP 直达契约已补充官方 SDK、API Key 鉴权、能力发现、远端请求账本与确认前刷新。
资料、交通与返工的有限工具循环（`research_react` / `transport_react` / `repair_react`）
每轮只接受一个动作，由代码按角色白名单执行并回传结构化 observation；轮次、工具调用、
耗时与模型调用预算用尽即退出，相同参数不重复执行。网页采集仍属后续阶段。

这套校验不在模型执行期间持有数据库写锁，也不提供跨数据库原子恢复；并发变更在发送前及
业务确认边界检查。摘要测试使用隔离合成事件及可控替身；SDK MockTransport 验证真实序列化
和预算边界，不等同于真实模型的理解质量验收。

## 错误格式

    {
      "error": {
        "code": "configuration_required",
        "message": "未配置 LLM_API_KEY……",
        "details": null
      }
    }

状态码：404 不存在；409 当前状态冲突/配置缺失；422 请求参数错误；429 模型调用预算耗尽；502 模型输出不合法或模型调用失败。

### MCP 分段交通与确认前刷新

当前真实交通通过 `search_transport` 调用供应商，返回 `TransportQueryResult`：
`offers`、按交通方式划分的 `failures`、`warnings` 与 `ok/empty/partial/failed` 状态。
单个渠道失败保留其他渠道的有效结果；整个渠道失败不能记录成空查询成功。
报价增加来源请求 ID、契约指纹、乘客价格口径、可用状态、应用刷新时间和供应商有效期。
`price_complete=false`、未知余票和儿童价格缺项在预算/规划/核验中保留，接受行程不代表可下单。

`tool_executions` 继续按父工具计数；`mcp_requests` 记录实际外部调用和预计积分预留，
包含初始化/发现的免费协议请求与付费业务请求，节点重建不会重置额度。
能力发现只授予白名单中的直达交通查询，工具描述、正文或 annotations 不授予权限。

初始行程在确认前检查报价：仍有效则复用；到期且条款相同则更新证据；条款变化则拒绝旧草案，
沿现有 planner/validator 重新生成新草案并再次暂停。局部修改复用正式行程中冻结日期的交通，
变化时返回 `transport_locked_conflict` 或 `transport_quote_changed`，保留原正式版本。
刷新失败使旧证据不可用。正式版本/提案保存交通来源指纹；最终写锁内比较当前需求、
accepted_version_id、证据哈希和有效期，冲突返回 `transport_snapshot_changed` 等稳定错误码。

官方端点内置映射和实网边界、配置与检查命令详见 `docs/data-sources.md`。
数据库升到 v9，新增请求账本；沿用升级前备份，不修改原有旅行、历史、摘要和工具记录。


## 每日行程直接编辑

`GET /api/trips/{id}/poi-candidates`：本次已查询景点，可用于添加条目。
`PUT /api/trips/{id}/days`：`{target_id, day_index, items:[{id?,poi_evidence_id?,start,end,title?,cost?}]}`。
已有条目使用 id，新增使用景点 evidence_id。费用是全组口径。交通/酒店/锁定安排保留；
普通市内接驳按新顺序重算。时间重叠、接驳时间不足和预算超限返回422，过期目标返回409。
手动编辑是用户明确挑选，允许同一景点被再次安排（例如想再去一次），因此不执行"同店/同景点去重"；
这两条只约束模型生成的草案（见下）。
成功返回实时工作区：草案编辑仍是草案，正式行程编辑生成提案，导出时应用并保存新版本。
前端对编辑中数据绘图；保存后取服务端重算结果。地点标注将高德 GCJ-02 转换至底图 WGS84，
顺序连线为示意，不宣称导航路线。Leaflet 1.9.4 为本地资产，保留许可证与底图署名。

目的地新增 destination_region、destination_landmarks、destination_details。前两者来自明确需求，
定位详情由服务端地图工具产生。只说省份时先建议路线，景点点名则定位所属城市再查询交通。
当前仍为单目的地旅游活动规划；城际交通已支持全国目录驱动的多枢纽分段查询与组合。航空城市与机场代码通过外部地点服务动态查询，
无需逐城补表；显式部署覆盖优先，同名地点先澄清，编码不由模型猜测。酒店、餐厅候选只核实位置，不代表预订或实时价格。

自动生成的行程还受内容质量规则约束：同一景点在行程中出现多次报 `sight_repeated`（错误、可返工）；
同一天两餐同一家报 `meal_repeated_same_day`（错误、可返工），同一家跨天重复报 `meal_repeated_trip`（提醒）。
比较按地点名而不是标题，因此「前往 X」与「游览 X」会被识别为同一地点。
接驳时长按本次查询的 `travel_times` 核对（双向匹配、按分钟比较）：明显加料（约 3 倍且多出 30 分钟）
报 `transfer_duration_excessive`（错误、可返工），两倍以上报 `transfer_duration_long`（提醒），
短于路线估算一半报 `transfer_duration_short`（提醒）。距离已知时还按步行 4 km/h 给上界，
避免短距离接驳被拉长。标题写公交/地铁或打车、耗时却接近步行时，报 `transfer_mode_mismatch`
（提醒，只要求改标注或按路线重排）。没有路线证据时不猜、不报。

航空地点查询结果写入 `kind=aviation_location` 的来源证据，保留 query、code、kind、city_code、country_code、state_code、source_url、retrieved_at。`aviation_location_ambiguous` / `aviation_location_not_found` 展示补充地点问题；服务不可用展示查询失败，不要求放宽日期预算。当前全球地点识别能力不等于全球机票、地图和酒店服务覆盖保证。

交通时间口径：`earliest_departure` 为去程第一段班次最早发车／起飞时间，`latest_return` 为返程最后一段班次最晚到站／落地时间。家庭接驳不参与这两个边界，家庭地址为可选信息。交通选项返回派生字段 `departure_time`、`arrival_time`、`intercity_minutes`，分别为首段出发、末段到达、两者间总分钟数（包含中转等待）。`leave_home`、`arrive_home`、`total_minutes` 继续表示可选门到门估算，不用于判定上述边界。

### 全国路线候选

`GET /api/trips/{trip_id}/transport-candidates` 使用旅行现有身份权限；参数：`direction=outbound|return`、`route_type=all|flight_direct|train_direct|flight_transfer|train_transfer|air_rail`、`offset>=0`、`limit=1..50`、`budget=all|within|unknown|over`。

返回 `items,total,offset,limit,counts,run_id,queried_at,stale,coverage`。完整已生成候选独立于推荐展示上限、计算池上限存入 `transport_candidates`；同一旅行、方向保留最新查询快照。新查询开始清空该方向旧快照，查询失败不会继续显示旧报价。条件变化时 `stale=true`，不能当作新条件下的结果。

`budget_assessment` 是往返配对、住宿、餐饮和当地交通预留的预筛，`within` 仅表示预留内，不能代替最终行程核验；供应商税费或住宿缺失为 `unknown`，未知金额不按零元宣称预算内。预算已设置时默认 `all` 隐去已知超支项，可用 `over` 单独浏览。无预算时全部保留满足时间、方式及余票条件的已查候选。

`coverage` 区分已查分段、未查询、条件排除、目录失败、组合截断。默认搜索最多2次干线换乘、3个目录枢纽、20000个组合、350公里地面接入；这些是工程搜索边界，不是用户硬约束，也不表示穷尽全国网络。

选项增加 `route_type,origin_connector,destination_connector,city_departure_time`。地面接入带请求城市、实际枢纽/站点、路线、费用和来源；不会冒充铁路班次或改写需求城市。`arrival_time` 在必要的异地末段接入完成后计算，仍不包含家庭上门接驳。`max_transfers` 未指定时为空，显式0仍仅允许直达。确认时仅刷新已选实际分段和接入，任一价格、时间或条款变化均重新核验。

日程的系统接驳具有 `route_key`，活动具有 `schedule_anchor`，每天的 `alternatives` 保存因路线或开放时段无法容纳的可选活动。备选不计入当前安排和费用，用户锁定活动、明确必去地点及必要用餐不能自动移除。

铁路站点定位升级：铁路城市身份与车站设施身份分别核验。铁路原始站名或三字站码须命中12306官方目录，再按确认的车站名称查询地图；不会把省、市、县中心当作车站。`search_version=national_station_v2` 标记新链路，旧版未核验站点的非锁定候选不能直接复用。已确认或已购锁定交通仍走原冻结与刷新规则。

完整有效候选在 `transport_candidate_items` 中逐条保存，`transport_candidates` 保存查询条件、方向、运行和覆盖元数据。分页只读取轻量费用/时间索引及本页正文，不把整份候选JSON送进模型或重复反序列化。硬约束在扩展中转前剪枝，排除数量保留在audit，页面仅保留有限排除样例；模型证据限制为计算池和实际选中方案。

一段明确售罄或已知余票不足即可排除整条联程；其他分段余票未知不能覆盖这个事实。接驳查实后还会有限比较不同上车/到达站点的实际费用，不能仅凭郊县车站较低票价推荐。酒店查询支持绑定已查活动区的官方 `--poi-name` 参数，住宿比较仍以真实路线为准。

仅因预算预留超支而拒绝产出草案时，规划器最多追加一次最小待优化草案请求，不修改预算或硬条件，再交预算工具循环核验。预算停止提示中的金额由代码计算，不采用模型臆测的全网最低费用。
