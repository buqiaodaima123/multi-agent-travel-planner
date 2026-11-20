# 代码审查与完善方案

> 审查对象：`backend/app` 约 9.5k 行、`backend/tests` 约 2.3k 行、7 份提示词、5 份设计文档。
> 审查方式：逐文件通读 + 三路并行深审（工作流/API、Agent+提示词、存储+领域）+ 实际执行测试。
> 对照基准：你给 Codex 的原始提示词（框架 → 提示词 → 记忆 → RAG → 上下文工程 → MCP/通信协议 → @tool 增量）。

---

## 0. 一句话结论

**工程纪律在我见过的个人项目里属于上游水平**（确定性规则不交给模型、证据分级、版本冲突下沉 DB、提示词版本 fail-fast 都做对了），
但你计划里的第 5 项「上下文工程」**实际上没有实现**，第 6/7 项（MCP、@tool）**只有壳没有闭环**；
另外仓库当前有 1 个让整个后端无法 import 的语法错误、1 个真实 API Key 泄漏、3 个存储层并发/迁移缺陷。

一句话：**"确定性"做得很硬，"概率性"那一半（上下文、工具循环、模型退化）还没开始。**

### 与你的提示词逐条对照

| 你的要求 | 现状 | 完成度 | 主要缺口 |
| --- | --- | --- | --- |
| 先把框架搭出来 | LangGraph 12 节点、3 处 interrupt、SQLite checkpointer | 90% | 全局锁串行化、pending 双真相 |
| 每种 agent 的提示词 | 7 份 `*.v2.md`，公共规则组合、Schema 运行时注入 | 85% | research/transport 提示词是死资产；无内容契约测试 |
| 记忆模块（CRUD，重点检索） | 生命周期/版本/快照/冲突/BM25/预算/可解释命中 | 90% | 全表加载后内存过滤；无向量；无评测集 |
| RAG | 600 字分块 + 80 重叠、BM25、字符区间引用、时效标记 | 75% | 无结构感知切块、无跨文档融合、无 rerank |
| 上下文工程 | **只有"少给点"的零散 `[:6]`**，无预算/裁剪/压缩/度量 | **10%** | 见 §4.6 |
| MCP 和智能体通信协议 | 1 个未联调适配器；Agent 间靠固定 State 图 | 30% | 无会话复用、无超时、无信封协议 |
| 工具用 @tool 一点点加 | 全仓库只有 1 个 `@tool`，且没有 tool-calling 循环 | 15% | 见 §4.8 |
| 每段代码配注释 | 模块 docstring 极好，业务"为什么"常缺失 | 80% | 1252 行的 graph.py 无分段索引 |

---

## 1. 本轮我实际做了什么

1. **修复 `backend/app/domain/models.py:1`**：文件首字节多了一个空格（`0x20`），导致 `IndentationError: unexpected indent`，**整个后端无法导入、124 个测试全部收集失败**。我只删了这 1 个字符，未改动其他任何代码。
2. **跑通测试**：`124 passed`（`backend/` 下 `python -m pytest -q`）。
3. **定位 4 个 `test_llm.py` 失败的真正原因**（不是你的代码 bug，见 §3.3）。
4. 未改动 `.env.example`、未重构任何模块——这些等你确认后再动。

---

## 2. 先看做得好的地方（这些不要改）

1. **确定性/概率性分工清晰**：金额、日期、重叠、窗口、锁定、范围、版本全部在 `domain/rules.py` 与 `storage/db.py` 里算，模型只出草案。这是本项目最大的护城河。
2. **证据分层**：`FactType(tool_fact/fixture/user_document/model_estimate/unverified)` 贯穿到 UI，工具失败不会被改写成成功。
3. **提示词公共规则组合**：`prompts/__init__.py:38-58` 把 `common` + 角色 + 专项拼装，digest 覆盖全文，缺失版本直接抛错不回落。
4. **Schema 单向来源**：`agents/base.py:163-165` 把 pydantic schema 运行时注入 system，而不是在 md 里手抄字段——这样加字段不会漂移。
5. **记忆表是全库唯一做对 OCC 的地方**：`version` 列 + `WHERE id=? AND version=?` + rowcount + 快照表 + `BEGIN IMMEDIATE`（`db.py:660-697`）。
6. **`commit_proposal` 是真原子**：`BEGIN IMMEDIATE` 内重读 `accepted_version_id`，旧提案不可能覆盖新版本（`db.py:429-464`）。
7. **测试是"行为测试"不是"覆盖率测试"**：断言的是一致性、失败显式、不伪造行程，而不是"函数被调用过"。

---

## 3. P0：现在就必须处理

### 3.1 【已修】全站无法 import
`backend/app/domain/models.py:1` 首行缩进 → `IndentationError`。
**教训**：`pytest.ini` 没有 `-p no:cacheprovider` 之类的问题，真正缺的是 **pre-commit（ruff/black）+ CI**。建议加 `pre-commit` 与 `ruff check --select E,F,I`，这类问题永远进不了仓库。

### 3.2 真实 API Key 泄漏在模板文件里
`.env.example:12`：

```
LLM_API_KEY=sk-4812****************************e3b
```

这是 32 位 hex 的 DeepSeek 真 Key，且 `.env.example` **不在 `.gitignore`**（`.gitignore:5` 只忽略 `.env`）。

**必须做**：
1. 立刻到 DeepSeek 控制台**吊销/轮换**这个 Key（已泄漏的 Key 视为失效，不要只删文件）。
2. `.env.example` 改成 `LLM_API_KEY=`（与 `AMAP_API_KEY=` 一致）。
3. 若仓库曾推到远端，用 `git filter-repo` 清理历史（本目录当前不是 git 仓库，但导出/分享时注意）。
4. 加 `gitleaks` 到 pre-commit，防止再犯。

### 3.3 测试在"正常代理环境"下必挂（我踩到了）
症状：`test_llm.py` 4 个用例全 `httpx.InvalidURL: Invalid port: ':1]'`。

根因链：
- 本机 `NO_PROXY=...,::1,[::1]`（带方括号的 IPv6 字面量）；
- `httpx 0.28.1` 的 `get_environment_proxies()` 用 `is_ipv6_hostname("[::1]")` 判断，**带括号返回 False**，于是走 else 分支生成 `all://*[::1]` 这条非法 mount，`Client` 构造时直接崩；
- 而 `LLMClient.__init__`（`agents/base.py:51-52,59-70`）**在构造时就建 `ChatOpenAI`**，即使测试随后把 `_model` 换成 Fake。

所以：**任何带 `[::1]` 的 NO_PROXY 环境（DSH、部分公司代理、WSL）都会让"纯离线"测试挂掉**，且生产环境同样会在启动 `ChatOpenAI` 时崩。

**改法（两层，都要）**：
1. `tests/conftest.py:15-24` 的 `isolate_configuration` 里补 `NO_PROXY/no_proxy/HTTP_PROXY/HTTPS_PROXY/ALL_PROXY` 的清空（或统一 `monkeypatch.setenv("NO_PROXY", "*")`）；
2. 生产代码改成**惰性构造**：`LLMClient` 只保存 settings，`_model` 在首次 `_call` 时创建，并显式传 `http_client=httpx.Client(trust_env=settings.llm_trust_env)`，把代理行为变成配置项而不是环境意外。

### 3.4 上下文没有任何预算（你计划的第 5 项）
详见 §4.6。当前最坏路径：`planner.py:515-574` 会无条件发送 **≥110 条 `travel_times`**（`research.py:314-368` 是酒店 + 最多 10 个 POI 的全连接矩阵）+ 全量 `candidate_pois` + 全量 `base_itinerary` + 6 段各 600 字文档 + 3.6KB 记忆 + 完整 JSON Schema。5 天行程 + 3 份长攻略就可能 20k+ tokens，而**没有任何地方会拦住它**，超限只在 API 侧抛 `llm_call_failed`，整轮白跑（还会因为 repair 再跑一次，双倍计价）。

### 3.5 "轻松/紧凑"的景点上限只有离线路径生效
`planner.py:36` 定义 `MAX_SIGHTS = {relaxed:2, balanced:3, intensive:4}`，但只在离线规则规划器里用（`planner.py:208`）。LLM 路径（`planner.py:497-669`）和 `validate_itinerary`（`rules.py:251-370`）都不检查，`planner.v2.md:14` 只是文字要求。
结果：**用户选了"轻松"，模型一天排 5 个景点，核验全绿通过**。这类"提示词当规则用"的地方要系统性排查（见 §4.9 的 `policies` 建议）。

### 3.6 存储层三个可复现缺陷（审查中已实际复现）
1. **旧库迁移缺列**：`db.py:198-213` 的 `additions` 清单漏了 `source_text` 和 `confirmed_at`（SCHEMA 里在 `db.py:111,119`）。真实旧库缺这两列时，`SELECT *` 后 `row["source_text"]` 直接 `IndexError`。现有迁移测试 `test_memory_lifecycle.py:101-105` 的"旧表"恰好包含这两列，**把缺口掩盖了**。
2. **版本号竞态**：`next_version_number()`（`db.py:343-349`）先 `MAX` 再 `INSERT`，且 `versions` 无 `UNIQUE(trip_id, version_number)`，两个并发 run 都会拿到 v1。
3. **`save_trip` 丢更新**：`db.py:299-321` 无版本条件、不查 rowcount，整行覆盖。两个请求（FastAPI 线程池是并发的）先后保存，后者抹掉前者；`_save_trip` 在 `graph.py` 里被调用 10+ 次，风险不低。

**改法**：`PRAGMA user_version` + `migrations/NNN_*.sql` 单事务升级；`trips` 加 `version` 列做 OCC；补 `UNIQUE INDEX ux_versions_trip_no ON versions(trip_id, version_number)`。

---

## 4. 分模块审查

### 4.1 编排与状态（`workflow/graph.py` 1252 行）

**做得对**：三处确认门（需求/行程/提案）都是 `interrupt`，草案先 DRAFT、接受才 ACCEPTED，取消不产生正式版本；`clarify` 不是 interrupt 而是普通终态节点，避免"每问一句留一个未完成 checkpoint"。

**问题（按严重度）**：

| # | 位置 | 问题 | 建议 |
| --- | --- | --- | --- |
| F1 | `graph.py:84,1208-1209` | 进程级 `RLock` 包住整个 `graph.invoke`，而 `get_state`（`1121-1127`）也用同一把锁 → **一个 trip 跑 LLM 时所有读接口全阻塞**；多进程下锁失效但 checkpoint 连接不跨进程 | per-trip 执行器 + 任务队列；读接口读快照；API 返回 202 |
| F2 | `service.py:171-194` + `graph.py:1189-1203` | pending 在锁外读、锁内复查后立刻释放 → 同一 interrupt 可被 resume 两次 | 检查+执行同一临界区；加 `idempotency_key` |
| F3 | `graph.py:815-818` `964-970` | `accept_version` 已提交后 `_save_trip`/`event` 失败 → 异常分支把 trip 置 FAILED，但**正式版本已生效** | 版本+trip+事件同事务；异常只回滚不改 stage |
| F4 | `graph.py:397,807,918` | `action = decision.get("action") or "accept"` —— **fail-open**：缺 action 就当用户接受 | 缺 action 抛 409，绝不默认接受 |
| F5 | `graph.py:1188-1203` + `agents/base.py:72-83` | resume 复用 `trip.last_run_id`；重建时节点仍用 state 里的旧 run_id 写事件，`finish_run` 却写新 run → **事件与计数错位**；模型预算按 run 累计，几轮确认后可能 429 且 trip 直接 FAILED | 每次交互新 run，run_id 写回 state；预算按 `turn` 而非 run |
| F6 | `graph.py:313-323` + `rules.py:448` | 已有正式版本时，普通 `plan` 意图仍走全量流程（`skip_gate=True`）；而**锁定酒店/交通的校验只在 revision 模式执行**（`strict_scope and base_days`）→ 全量重规划可以悄悄换掉已订酒店，核验不会报错 | 有 accepted 时只允许 revision；或把 locked 校验移出 `strict_scope` 条件 |
| F7 | `graph.py:1235-1247` | 任何异常（含模型超时）→ `stage=FAILED` 终态，无重试路径；`ToolError` 不是 `AppError`，被降级成 500 并丢 `code` | 区分可重试/不可重试；`ToolError→502` 保留 code |
| F8 | `graph.py:1113-1119` vs `service.py:209` | pending 有两套真相：respond 读 checkpoint，view/cancel 读 `trips.pending_action` | 独立 `pending` 表，单一真相 |
| F9 | `state.py:8-58` | state 里塞了 `requirements/stage/evidence/days/transport_plans` 全量副本，每个超步整份写 checkpoint（`evidence.payload` 还含文档正文，`store.py:223-235`）→ checkpoint 文件 GB 级、恢复慢 | state 只放 id 引用与节点 I/O；正文留 DB |
| F10 | `graph.py` 整体 | 1252 行、40+ 方法、节点/路由/持久化/业务混在 `TripWorkflow` 一个类里 | 拆 `nodes/`、`runner.py`、`persistence/`；节点纯函数 + 依赖注入 |

**一个设计层面的判断**：你现在是"**固定图 + 强状态机**"，不是"Agent 自主协商"。对旅行这种有强业务规则、强确认点的场景，**这个选择是对的**——不要为了"多 Agent"改成自由对话式协作，那会立刻丢掉可测试性。真正要补的是 §5.5 的"信封协议"，让它未来能换传输层（A2A/MCP）而不动业务。

### 4.2 Agent 框架与契约（`agents/base.py`、`catalog.py`）

**做得对**：`catalog.py:84-106` 三重契约（角色→任务→schema 名）+ 启动预加载；`base.py` 无共享对话历史，用户数据永远在 `HumanMessage`，结构上不给"文档变指令"留缝；repair 与正常调用**共享预算**（`base.py:72-83,134`）。

**问题**：
- **F11** `planner.py:39-64` 的 `PlanItemOut/PlanDayOut` 与 `domain/models.py` 的 `ItineraryItem/DayPlan` 是两份结构 + 一段 40 行手写映射（`planner.py:613-653`）。`locked=item.locked`（`630`）意味着**模型可以自己把条目设成锁定**；也没有 `start<end`、`cost>=0`、`evidence_id` 必须属于输入的约束。→ 输出契约应集中到 `app/contracts/outputs.py`，复用 domain 类型 + `Field(ge=...)` + `model_validator`。
- **F12** `coordinator.py:68` `requirements_patch: dict[str, Any]` 是裸 dict，字段白名单在 `_clean_patch()`（`293-304`）和 `coordinator.v2.md:9-14` **两处维护**。→ 改成 `RequirementsPatch`（全 Optional），用 `model_fields_set` 取"用户真正提到的字段"。
- **F13** `validator.py:30` `code: str = "other"` 自由字符串，而提示词里是 5 个枚举；`issue.item_id/evidence_ids` 直接落库不校验归属（`validator.py:120-138`）。→ `Literal` 枚举 + 与输入取交集。
- **F14** research/transport 的提示词是死资产：`catalog.py:40-51` 声明了 `prompt_tasks`，`catalog.py:91-96` 又因 `execution=tool_workflow` 拒绝模型调用；但 `graph.py:1043-1046` 启动时仍强制加载它们，`research.v2.md:19` 还写着"若运行时开放……"。→ 要么实现 tool-calling 后启用，要么标 experimental 并移出 `prompt_tasks`。
- **F15** `base.py:26-40` 的 `extract_json` 只处理围栏和首尾花括号，**截断的 JSON 必然失败**；而 repair 把 `raw[:6000]` 连原 payload 再发一次（`137-144`），不提 `max_tokens`，也不区分"截断/语法/语义"。→ 截断应走"续写或按天拆分"，不是重发。

### 4.3 提示词（`prompts/*.v2.md`）

**整体评价：密度高、边界清楚、反注入意识好**。`common.v2.md:16-21` 的"工具成功 ≠ 字段已核验"、"禁止捏造引用"、"未注册工具不可调用"三条，比大多数教程模板强。

具体问题：
- **F16** `common.v2.md` 结构顺序错了：第 3-7 行是"结构化记忆输入"，第 8 行才是"你参与的是……"。**角色身份应该第一句**，记忆规则属于条件性输入约束。建议顺序：身份 → 业务约束 → 证据与信任边界 → 记忆输入 → 输出与失败。
- **F17** 版本是全局单一（`config.py:71`），7 个角色共用一个 `prompt_version`；文件内 `<!-- version: v2 -->` **从不与文件名比对**（`prompts/__init__.py:38-58` 只校验文件名正则）。→ `{task: version}` 配置 + 加载时校验注释一致。
- **F18** 没有任何**内容契约测试**。现有测试只验证"存在/缺失/digest/路径穿越"（`test_agent_framework.py:130-147,172-193`）。→ 建议给每份提示词加章节标记（`## 角色`、`## 输出`、`## 拒答`、`## 证据`、`## 信任边界`），用一条 parametrize 测试断言"五段齐全 + 提到 output schema 名 + 提到不得伪造引用"。
- **F19** `planner.v2.md:11` 要求"坐标与票价来自相应候选"，但 payload 里 `candidate_pois` 的 `ticket_price` 可能为 `None`；`planner.v2.md:17` 允许"未知门票暂记 0 并写 cost_note"，而 `rules.py:238` 用 `"票价未核验" in item.cost_note` 来判定预算不完整——**规则依赖提示词文案**。应改成结构化字段（`price_verified: bool`）。

### 4.4 记忆模块（`memory/`）

这是全项目第二好的部分（第一是规则层）。

**做得对**：
- 分层干净：`MemoryService`（入口）→ `SemanticPreferenceMemory`（生命周期）→ `Repository`（事务）。
- 三种强度/范围/条件/有效期都进了模型，且有"未知条件不算满足"的显式处理（`retrieval.py:55-77`）。
- 命中带 `reasons`、`version`、`source`，**不让模型编造命中依据**（`retrieval.py:80-88`）。
- 约束与偏好走**两条通路**：约束不受 Top-K/字符预算裁剪（`retrieval.py:140-146`），这是很关键的设计——否则"不坐红眼航班"会被 top_k 挤掉。
- 冲突不静默消解，转成 `questions` 交回用户（`retrieval.py:154-160`）。

**问题**：
- **F20** `_applicability()`（`retrieval.py:55-77`）与 `active_records()`（`semantic.py:204-228`）是**同一套适用性逻辑的两份实现**，`active_texts()`（`semantic.py:230-235`）在生产代码里已无调用（只有测试用）。→ 删掉旧路径，或让 `active_records` 直接调 `retrieve()`。
- **F21** 检索是"全表加载 + Python 过滤"：`manager.py:66` 先 `list_memories("confirmed")` 全量再筛。记忆量上千后 O(N) 且每次 LLM 调用前都要跑一遍（`graph.py:604`）。→ SQL 前置过滤（`owner/status/expires/subject/scope`）+ 索引；向量列留到 3.3。
- **F22** `retrieval.py:181` 预算用 `len(hit.model_dump_json())` 计"字符"，**把 memory_id/version/reasons 这些元数据也算进去了**，实际注入文本比预算小不少；且 `preference_char_budget=2400` 的单位和 `MemoryQuery.text max_length=4000` 不一致（一个是 chars 一个是 JSON 长度）。→ 只对"将要注入的文本"计数。
- **F23** `_canonical()` 只归一 `pace` 三个别名（`retrieval.py:91-98`），`hotel_area`/`transport` 的同义表述（"少走路/不想走太多路"）无法合并。→ 建一张 `app/memory/aliases.py` 同义词表 + 单测，别让模型猜。
- **F24** `semantic.py:186` 编辑时把 `json.dumps(patch)` 写成 `source_text`，**用户原话被覆盖**（旧话在历史快照里，但"当前来源"变成了一段 JSON，UI 上很怪）。→ 加 `source_kind="user_edit"` 的同时保留 `source_text` 原值，patch 单独存 `edit_patch` 字段。

### 4.5 RAG（`retrieval/store.py`、`guide_review.py`）

**做得对**：分块保留 `char_start/char_end/page`，引用是"《标题》#c3（字符 1200-1800）"这种**可以回原文定位**的格式；短文档直出全文（不做无意义检索）；`stale` 由 `published_at` 判定并进入证据；攻略评审**不自动改行程**；`guide_review.py:484` 用 `known_citations` 过滤模型编造的引用——这是很实用的一招。

**问题**：
- **F25** 切块是定长 + 标点回退（`store.py:76-116`），**不识别 Markdown 标题/列表**，会把"第2天"从中间切断；`CHUNK_OVERLAP=80` 对中文约等于 5 个二元组，重复率偏高。→ 结构感知切块（按 `#`/`##`/空行），块长按 token 而非字符。
- **F26** BM25 是**单文档内**算 idf（`store.py:148-175`）：一份 3 块的攻略里，`doc_count=3`，idf 几乎没有区分度。全库检索时又是"每文档各取 k 段再合并排序"（`store.py:134-146`）→ 单份长文档可以占满结果。→ 建全局 chunk 语料算 idf + RRF 融合不同文档。
- **F27** 无 rerank、无去重（同一攻略粘贴两次会双份进上下文）、无 query 改写。→ 先用"标题+首段"做二次打分（便宜），再考虑 cross-encoder。
- **F28** `evidence_for_chunks` 把整段 `text` 塞进 `evidence.payload`（`store.py:227`），进而进 state、进 checkpoint（F9）。→ payload 只存 `chunk_id` + 引用，正文按需回表。
- **F29** 上传只支持 txt/md，且 `routes.py:147-177` 的 `async def` 里做同步解码 + 两次 SQLite 写（1MB 文本）→ 阻塞事件循环。→ `run_in_threadpool` 或改同步 `def`。

### 4.6 上下文工程（**这是最大的缺口**）

**现状：基本为零。** 全仓库与"上下文预算"相关的代码只有零散的 `[:6]`、`[:60]`、`[:80]`、`[:2000]`，没有任何 token 估算、优先级、裁剪记录或压缩。

具体证据：
- `agents/base.py:163-165`：`system = 提示词全文 + 完整 JSON Schema`（`PlanOut` 的 schema 展开约 2-3KB）；
- `agents/base.py:168-172`：`HumanMessage = json.dumps(整个 payload)`，无任何上限；
- `planner.py:515-574`：`travel_times` 全量（≤110 条）、`candidate_pois` 全量、`base_itinerary` 全量、`documents[:6]`；
- `validator.py:73-101`：`days` 全量 + `evidence` 全量；
- `guide_review.py:443-471`：`chunks` 全量 + `external_evidence[:60]`；
- `_build_model()`（`base.py:63-70`）**没有设 `max_tokens`**，输出长度完全由模型决定；
- 没有 `LLM_CONTEXT_WINDOW` 配置项，`config.py` 里也没有任何与 token 相关的开关。

而 `docs/design-mapping.md:42` 写着"上下文管理：Agent 只拿本任务所需"——**文档与实现不符**。

**这直接回答你原来的四个问题**（我建议的设计）：

**(1) 上下文窗口多大？**
按模型配置，不写死：

```python
# config.py 新增
llm_context_window: int = Field(default=32768, validation_alias=AliasChoices("LLM_CONTEXT_WINDOW"))
llm_max_output_tokens: int = Field(default=4096, validation_alias=AliasChoices("LLM_MAX_OUTPUT_TOKENS"))
llm_context_safety: float = 0.10   # 预留重试/估算误差
```

`输入预算 = (window - max_output) × (1 - safety)`。默认 32k 窗口下的输入预算是 **≈25.8k tokens**，对 3-7 天行程 + 10 个候选 POI + 6 段文档是**充裕的**；DeepSeek 64k / GPT-4o 128k 时按环境变量调高即可，不需要改代码。

**(2) 消息怎么裁剪？**
**按"段"裁剪，不按字符截断 JSON。** 字符截断会产出非法结构（模型会当成数据错误，然后触发 repair，成本翻倍）。设计：

| 段 | 优先级 | 预算上限 | 超限策略 |
| --- | --- | --- | --- |
| system（提示词 + schema） | 0（不可裁） | ~4k | 超了说明提示词该精简 |
| requirements + scope + locked_items | 0（不可裁） | ~1k | 永不裁剪（安全不变式） |
| memory constraints | 1 | 全量（已有 char budget） | 已有机制 |
| windows / weather | 2 | 每天 ≤120 tok | 超出天数直接不带（不裁条） |
| candidate_pois | 3 | ≤10 条 × 200 tok | 按分数取前 N，记 `_omitted: 5` |
| travel_times | 4 | 只保留"候选 POI 之间"且只保留 `minutes/cost` | 由 O(n²) 降到 ≤ 候选数×3 |
| previous_issues | 5 | ≤8 条 | 只带 `code/message/day_index` |
| documents / chunks | 6 | ≤3 段 × 300 tok | 保留 `citation` + 摘要 + `omitted` |
| base_itinerary（revision） | 2 | 仅 scope 内天数 | 已实现 |

**关键：每一段裁剪都要写进 `RunEvent.payload`**（`payload_tokens`、`trimmed_sections`），否则你永远不知道"模型答得差"是因为裁掉了什么。

**(3) 何时压缩？**
要区分两种"压缩"，现在只缺第二种：

- **单次装配超预算 → 裁剪**（不是压缩）。无状态单轮任务压缩历史没有意义。
- **跨轮历史增长 → 摘要**。当前架构里没有对话历史（每次 `invoke_json` 都是独立 payload），**所以还没有"历史压缩"的需求**；但一旦你做多轮聊天界面，规则应该是：`history_tokens > 输入预算 × 40%` 或 `轮数 > 8` 时，把最早 N 轮替换成**结构化摘要**（需求变更、已确认项、被拒绝项、未解决问题），保留最近 2 轮原文。**不要用模型自由总结整段历史**——摘要漂移会丢掉"用户说过不要靠窗"这种约束。

**(4) 为什么这么设计？**
- **成本与延迟**：输入 token 是线性计费，`travel_times` 这种 O(n²) 数据是最大浪费项，砍掉它比砍文档更划算。
- **注意力**：LLM 对中段信息注意力衰减（lost-in-the-middle），所以把"不可违反的约束"放最前、把"长文档"放最后且限量，比把什么都塞进去更准。
- **可复现**：同一输入必须产生同一 payload。裁剪策略是**确定性的**（按优先级 + 分数 + 固定截断），不是"让模型自己挑"。
- **可观测**：只有记录"裁了什么"，才能回答"为什么这次规划变差了"。

### 4.7 MCP 与智能体通信协议

**现状**：
- `tools/transport_service.py:136-227` 是唯一 MCP 接入：`MultiServerMCPClient` **每次查询都新建**、`asyncio.run` 包一层、工具名硬编码 `getFlightPriceByCities` / `searchTrainTickets`、**没有超时**（`tool_timeout_seconds` 在这里没被使用）、没有分页、没有 `list_tools` 能力探测，字段解析靠 `_first()` 猜 8 种键名。
- Agent 之间没有"协议"：`TravelState` 是共享黑板，`pending_action` 是节点与 API/前端之间的**隐式 dict 协议**（无 schema、无版本号）。
- `catalog.py` 的 `AgentDefinition` 只是元数据，不参与调度。

**判断**：以本项目的形态（固定流程 + 强确认），**不需要 A2A 式自主协商**；需要的是"**可替换的传输层 + 显式契约**"。

**建议**（§5.4/5.5 给代码）：
1. `app/mcp/session.py`：一个后台事件循环线程 + `run_coroutine_threadsafe`，会话级复用；`list_tools()` 结果缓存；每次调用套 `asyncio.wait_for(timeout)`；失败映射到统一 `ToolError`。
2. `app/contracts/envelope.py`：`AgentTask` / `AgentResult`（带 `version`、`task_id`、`evidence_ids`、`usage`）。节点间只传 ID，不传正文。
3. `PendingAction` 升级成 pydantic 模型 + `schema_version`，前端按版本渲染——现在 `pending_action` 的 `data` 结构在 `plan_confirmation`/`proposal_confirmation` 里已经不一致（一个用 `version_id` 顶层，一个嵌在 `data`），`service.py:213-218` 正是在打补丁读两处。

### 4.8 工具层与 @tool

**现状**：全仓库只有 `tools/memory.py:17-24` 一个 `@tool`，而且它是被**程序调用**的（`graph.py:138-139` 用 `search.invoke({...})`），**不在任何 tool-calling 循环里**。`amap.py` 的 4 个能力、`transport_service` 的查询都是直接方法调用。

也就是说：**你计划里"工具用 @tool 一点点加"这件事，目前只有 1/8。** 而"没有 tool-calling 循环"意味着：
- 模型不能自己决定"先查天气再查路线"；
- 工具失败时模型看不到失败原因，只能由代码分支处理；
- `@tool` 的 docstring/参数 schema 完全没用上（因为没进 `bind_tools`）。

**这不是坏事**——对强流程场景，硬编码顺序更可控。但你要的"Agent 感"来自 tool-calling。建议**只在一个角色上试点**（research），保留其余硬编码（§5.3）。

其他工具层问题：
- **F30** `tools/base.py:19-28` `SENSITIVE_KEYS` 含 `"key"` → 任何 payload 里叫 `key` 的业务字段（**记忆的 `key`、高德返回的 `key`**）都会被打码成 `***`，事件里出现"记忆 key=***"，误导排查。→ 改成后缀匹配 `_key/api_key/apikey`，并从集合里删掉裸 `key`。
- **F31** `amap.py:31` 每个请求新建 `httpx.Client`（无连接复用）+ 无重试/限流；`geocode` 的 `split(",")` 后 `float()` 可能抛 `ValueError`（被 `tool_call` 兜成 `tool_exception`，错误码不精确）。
- **F32** 工具超时是"名义配置"：`tool_timeout_seconds` 只传给高德 client，**MCP 与非 HTTP 工具都没用上**。→ 统一在 `RunContext.tool_call` 里做 `timeout` 包装（线程 + join，或 signal-free 的 `concurrent.futures`）。

### 4.9 存储与领域规则

**做得对**：SQL 全参数化；`rules.py` 纯函数、无 DB 依赖、无城市硬编码（城市只在 `tools/fixtures.py` 演示层）；错误信息带具体数字可直接展示。

问题除 §3.6 三条 P0 外：
- **F33** 金额全 `float`（`models.py` 多处），`rules.py:235-245` 累加后 round，`rules.py:401` 用 `+0.01` 容差掩盖浮点误差 → 预算边界判定会翻转。→ `Decimal` 或"分"整数入库。
- **F34** 时区自相矛盾：`models.py:22` `datetime.now()`（进程时区），`models.py:3` 声明 Asia/Shanghai，`models.py:600` 又硬编码 `+8`。容器 UTC 部署时"今天""最早出发"偏 8 小时。→ `ZoneInfo("Asia/Shanghai")` 单点，或全链路 UTC aware。
- **F35** `db.py:329` `evidence.run_id` 取 `payload["_run_id"]`，**全仓库无人写这个键** → 证据表 run_id 恒空，无法回溯"这条证据是哪次运行查的"。→ `save_evidence(items, *, run_id)`。
- **F36** `db.py:198-213` 的 `ALTER TABLE` 用 f-string 拼 DDL（值来自常量表，当前无注入，但是坏先例）；且新库 `source_kind` 默认 `agent_suggestion`、迁移库默认 `legacy`（`110` vs `205`）→ **同一 schema 版本两种语义**。→ 版本化迁移 + 默认值统一在 migration 里显式写。
- **F37** 除 `memory_revisions` 外**没有任何外键**（`db.py:47-159`）；`documents`/`chunks`/`runs`/`versions` 的 `trip_id` 全靠代码自觉；无 `delete_trip`，数据只增。→ 补 FK + 软删。
- **F38** 文档与分块分两个事务（`store.py:70-72` → `db.py:509-538`），中途失败留下 `chunk_count=0` 的半成品：界面显示"已导入"，检索永远为空。→ `add_document_with_chunks()` 单事务。
- **F39** `db.py:177-190` 每个仓储方法新建连接、每个连接都 `PRAGMA journal_mode=WAL`（写操作）；`check_same_thread=False` 掩盖跨线程误用。→ 启动设一次 WAL，连接加 `busy_timeout=5000`，请求级复用。
- **F40** `INSERT OR REPLACE`（`db.py:354/470/784`）会静默改写已有行；`create_run` 重放会把 token 计数清零。→ `ON CONFLICT DO UPDATE SET` 指定列。

### 4.10 API、可观测、安全

- **F41** `service.py:283` `events_count` 用 `len(list_events(limit=2000))` → **超过 2000 条后恒等于 2000**，且每次 `view()` 都拉 2000 行只为算长度。→ `SELECT COUNT(*)`。
- **F42** `/events` 无 `limit`、无 SSE；`after_id=0` 被当成"无游标"（`db.py:752`）。→ `after_id is not None`；加 SSE。
- **F43** `respond` 不带 `version_id/proposal_id`：客户端看到 A 草案、期间被 B 覆盖，仍可接受 B（`schemas.py:36-38`）。→ 请求带 id + `409`。
- **F44** 无鉴权、无速率限制、`owner_id` 固定 `"local_user"`（`manager.py:22`）——**单用户本地工作区可以接受**，但要在 README/部署文档里写清楚"不可暴露公网"。
- **F45** `docs/evaluation.md:8` 写"41 passed"，实际 124；`design-mapping.md:42` 声称有上下文管理。→ 文档随代码更新，或把数字改成"见 CI"。

---

## 5. 如果是我，会怎么完善

### 5.1 目标分层（只加不改）

```
backend/app/
  contracts/            # 新增：所有跨层契约（输出 schema、信封、pending）
    outputs.py          #   PlanOut/IssuesOut/LLMDecision 唯一来源
    envelope.py         #   AgentTask/AgentResult
    pending.py          #   PendingAction(v1) + schema_version
  context/              # 新增：上下文工程（你的第 5 项）
    tokens.py           #   estimate_tokens
    budget.py           #   ContextBudget.fit() + 裁剪报告
    sections.py         #   各角色 payload 的 Section 定义与优先级
  agents/framework/     # 从 base.py 拆出
    client.py           #   LLMClient（惰性构造、max_tokens、超时）
    json_repair.py      #   parse/truncation/semantic 三类修复
    guard.py            #   schema 校验 + evidence 归属校验
  mcp/                  # 新增：MCP 会话层
    session.py          #   后台 loop + 会话复用 + 超时
    registry.py         #   list_tools 缓存 + 能力探测
  domain/policies.py    # 新增：节奏容量、接驳下限、预算完整性等规则
  tools/registry.py     # 新增：@tool 注册表 + RunContext 绑定
```

### 5.2 设计一：ContextBudget（先做这个，收益最大）

```python
# app/context/tokens.py
import re
_CJK = re.compile(r"[\u4e00-\u9fff]")

def estimate_tokens(text: str) -> int:
    """保守估算：中日韩 1 字≈1 token，其余 4 字符≈1 token，另加结构开销。"""
    if not text:
        return 0
    cjk = len(_CJK.findall(text))
    return cjk + (len(text) - cjk) // 4 + 8
```

```python
# app/context/budget.py
from dataclasses import dataclass, field
from typing import Callable

from app.context.tokens import estimate_tokens
from app.tools.base import RunContext


@dataclass(frozen=True)
class Section:
    """一段可裁剪的 payload。priority 越小越先保留；invariant 段永不裁剪。"""
    name: str
    value: object
    priority: int
    invariant: bool = False
    shrink: Callable[[object, int], object] | None = None
    # shrink(value, allow_tokens) -> 裁剪后的 value；必须保证结构合法


@dataclass
class BudgetReport:
    payload: dict
    input_tokens: int
    limit_tokens: int
    trimmed: list[str] = field(default_factory=list)
    omitted_counts: dict[str, int] = field(default_factory=dict)


class ContextBudget:
    """按段装配 payload：先满足不变量，再按优先级分配，全部裁剪可追溯。"""

    def __init__(self, *, window: int, max_output: int, safety: float = 0.10) -> None:
        self.limit = int((window - max_output) * (1 - safety))

    def fit(self, sections: list[Section]) -> BudgetReport:
        ordered = sorted(sections, key=lambda s: s.priority)
        payload: dict = {}
        used = 0
        trimmed: list[str] = []
        omitted: dict[str, int] = {}

        for section in ordered:
            raw = section.value
            cost = estimate_tokens(str(raw))
            if used + cost <= self.limit or section.invariant:
                payload[section.name] = raw
                used += cost
                continue
            remaining = max(0, self.limit - used)
            if section.shrink is None:
                trimmed.append(section.name)
                continue
            shrunk = section.shrink(raw, remaining)
            payload[section.name] = shrunk
            used += estimate_tokens(str(shrunk))
            trimmed.append(section.name)
            # 裁剪器的返回值约定带 _omitted，便于前端/日志解释
            if isinstance(shrunk, dict) and "_omitted" in shrunk:
                omitted[section.name] = int(shrunk["_omitted"])
        return BudgetReport(payload=payload, input_tokens=used,
                            limit_tokens=self.limit, trimmed=trimmed, omitted_counts=omitted)
```

用法（planner 里，只改 10 行）：

```python
budget = ContextBudget(window=self.settings.llm_context_window,
                       max_output=self.settings.llm_max_output_tokens)
report = budget.fit([
    Section("requirements", req.model_dump(mode="json"), priority=0, invariant=True),
    Section("windows", windows_payload, priority=2),
    Section("candidate_pois", pois_payload, priority=3, shrink=shrink_pois),   # 只保留 name/evidence_id/ticket/open_time
    Section("travel_times", matrix_payload, priority=4, shrink=shrink_matrix),  # 只保留候选之间
    Section("documents", docs_payload, priority=6, shrink=shrink_docs),         # citation + 300 字
])
runtime.event("planner", "payload_budget", "上下文装配完成",
              payload={"input_tokens": report.input_tokens, "limit": report.limit_tokens,
                       "trimmed": report.trimmed, "omitted": report.omitted_counts})
```

**验收标准**：构造"5 天 + 10 POI + 3 份 5000 字攻略 + 5 条记忆"的用例，断言 `input_tokens <= limit`，且 `requirements/locked_items` 一定在 payload 里，且 `trimmed` 非空。

### 5.3 设计二：只在 research 上试点 tool-calling

```python
# app/tools/registry.py
from langchain_core.tools import tool, InjectedState

def build_amap_tools(amap, runtime, store):
    @tool("amap_poi_search")
    def poi_search(keywords: str, limit: int = 8) -> dict:
        """检索目的地景点。返回 evidence_id 与精简字段；完整数据留在本次旅行资料库。"""
        call = runtime.tool_call("research", "amap_poi_search",
                                 lambda: amap.poi_search(keywords, runtime.city, limit=limit),
                                 source_name="高德地图 POI")
        if not call.ok:
            return {"ok": False, "error_code": call.error_code, "message": call.error_message}
        items = [{"evidence_id": ev.id, "name": p.name, "category": p.category}
                 for p, ev in store.persist_pois(call.data)]          # 正文落库
        return {"ok": True, "items": items, "count": len(items)}    # 只回摘要
    return [poi_search, weather, route]
```

要点：
1. **工具返回"摘要 + evidence_id"，不返回正文**——否则工具结果就成了新的上下文炸弹（这是 RAG/工具最常被忽略的上下文工程点）。
2. 循环有硬上限：`max_steps=4`，每步都记 `RunEvent`。
3. 失败返回 `ok=False` + code，让模型自己决定"换个关键词重试一次"还是"报告无法查询"——这正是 tool-calling 相对硬编码的价值。
4. 其余角色（coordinator/planner/validator）**保持现在的一次性结构化调用**，不要为了"像 Agent"加循环。

### 5.4 设计三：MCP 会话层

```python
# app/mcp/session.py
import asyncio, threading
from concurrent.futures import Future

class MCPSession:
    """一个后台事件循环线程 + 会话级连接；同步调用方用 future 等待。"""

    def __init__(self, cfg: MCPServerConfig) -> None:
        self._loop = asyncio.new_event_loop()
        threading.Thread(target=self._loop.run_forever, daemon=True).start()
        self._client = None            # 延迟到首次调用，避免与 SDK 的 loop 冲突
        self._tool_names: set[str] = set()

    def call(self, name: str, args: dict, *, timeout: float) -> dict:
        fut: Future = asyncio.run_coroutine_threadsafe(self._invoke(name, args, timeout), self._loop)
        return fut.result(timeout=timeout + 1)   # 双保险

    async def _invoke(self, name, args, timeout):
        tools = {t.name: t for t in await self._ensure_tools()}
        if name not in tools:
            raise ToolError("mcp_tool_missing", f"MCP 未提供工具 {name}；已发现 {sorted(self._tool_names)}")
        return await asyncio.wait_for(tools[name].ainvoke(args), timeout=timeout)
```

配套要做：**契约测试**。录一份真实响应 JSON 存 `tests/fixtures/mcp/*.json`，断言 `_normalize_mcp_offers()` 对未知字段不崩、缺字段时返回"显式失败"而不是 0 元报价。

### 5.5 设计四：Agent 通信信封

```python
# app/contracts/envelope.py
class Usage(BaseModel):
    prompt_tokens: int = 0
    completion_tokens: int = 0
    model_calls: int = 0

class AgentTask(BaseModel):
    version: Literal[1] = 1
    task_id: str
    run_id: str
    role: str
    intent: str                      # plan / revise / review / validate
    payload: dict[str, Any]

class AgentResult(BaseModel):
    version: Literal[1] = 1
    task_id: str
    status: Literal["ok", "refused", "failed"]
    output: dict[str, Any] | None = None
    evidence_ids: list[str] = []
    usage: Usage = Usage()
    error: dict[str, Any] | None = None
```

收益：
- 节点之间、以及未来 MCP/A2A 传输层，**都只认信封**；
- `evidence_ids` 强制"引用而不内联"，直接解决 F9（state 膨胀）和 F28（证据正文进 checkpoint）；
- `version` 让"改协议"变成一次显式迁移，而不是靠 `service.py:213-218` 那种"两个键都试一下"。

### 5.6 设计五：记忆检索升级 + 评测

1. SQL 前置过滤（性能）+ 保留现有 `retrieve()` 语义（正确性）；
2. 混合打分（先不加向量也能提升）：
   `score = 0.55 × structured + 0.30 × bm25_normalized + 0.10 × recency + 0.05 × source_trust`
3. 向量检索（你说的 3.3）：`sqlite-vec` 或进程内 numpy 索引，**只对 `value + key label` 做 embedding**，不要 embed 整个 JSON；
4. **建 25 条金标准**（"我给爸妈订酒店" → 必须命中 `with_parents` 条件偏好；"这次想轻松点" → 必须 overridden 掉长期 `intensive`），断言 `recall@5 ≥ 0.9`、`误召回 = 0`。没有这个，后面任何"优化"都是盲改。

### 5.7 设计六：提示词 manifest + golden case

```json
// prompts/manifest.json
{
  "validator": {
    "current": "v2",
    "versions": {
      "v2": {
        "assets": ["common.v2.md", "validator.v2.md"],
        "schema": "IssuesOut",
        "digest": "sha256:…",
        "sections": ["身份", "输入", "输出", "拒答", "证据", "信任边界"],
        "golden": ["validator_clean", "validator_fabricated_evidence"]
      }
    }
  }
}
```

启动时校验：文件存在、digest 匹配、sections 齐全、schema 名与 `catalog.py` 一致。
CI 跑 golden：固定 payload + **mock 模型返回录制的 JSON**，断言"结构合法 + 不新增未授权字段 + 引用不越界"。真实模型的评测单独跑（nightly），指标：JSON 合规率、返工率、平均 token、P95 延迟。

### 5.8 设计七：事务与迁移（存储）

```python
@contextmanager
def unit_of_work(self) -> Iterator["Repository"]:
    """一个业务动作一个事务：版本、trip 状态、事件要么全成要么全败。"""
    with self.db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        yield Repository(self.db, conn=conn)
```

配套：`trips.version` OCC、`UNIQUE(trip_id, version_number)`、`PRAGMA user_version` 迁移、`save_evidence(run_id=...)`。

---

## 6. 路线图（四个 PR，每个都能独立验收）

| PR | 内容 | 验收标准 | 预估 |
| --- | --- | --- | --- |
| **PR1 止血** | `.env.example` 去 Key + 轮换；`models.py` 缩进（已完成）；conftest 隔离代理；`SENSITIVE_KEYS` 修正；`events_count` 改 COUNT；`ToolError→502` | `pytest` 在**带代理**的环境下全绿；CI 加 ruff | 0.5 天 |
| **PR2 上下文工程** | `app/context/*`；planner/validator/coordinator/guide_review 接入；`llm_context_window` 配置；裁剪事件 | 新增 6 个测试：超预算裁剪、不变量保留、`travel_times` 降为候选间、文档限量、`input_tokens<=limit`、repair 不再重复超预算 | 1.5 天 |
| **PR3 契约与正确性** | `contracts/outputs.py` 单一 schema；`RequirementsPatch`；validator Literal + 归属校验；`PlanItemOut` 加约束；`policies.py` 补节奏容量；fail-open 改 409；accept 带 version_id | "轻松"+"5 景点"用例必须出 issue 并触发返工；缺 action 返回 409；契约测试 12 条 | 2 天 |
| **PR4 工具与 MCP** | research 接 `@tool` + 有界循环；`app/mcp/session.py`；工具注册表；超时统一 | research 在工具失败时能自己重试一次；MCP 契约测试用录制响应通过；`tool_timeout` 真正生效 | 2.5 天 |

**不建议现在做**（收益/风险比差）：改成自由对话式 Agent、引入向量库、上 Postgres、前端重构。等 PR1-4 落地、评测集建立后再谈。

---

## 7. 顺手能改的 12 条（P2，按性价比排序）

1. `tools/base.py:27` 删掉 `SENSITIVE_KEYS` 里的 `"key"`（会误打码业务字段）。
2. `db.py:329` 传真实 `run_id` 给 `save_evidence`。
3. `service.py:283` 用 `COUNT(*)` 替掉 `len(list_events(limit=2000))`。
4. `graph.py:397/807/918` 缺 action 直接 409（fail-open → fail-closed）。
5. `planner.py:546` 的 `meal_estimate_per_person: 75` 挪进配置。
6. `db.py:198-213` 补 `source_text`、`confirmed_at` 两列到迁移清单（**这个不是 P2，是 P0 的止血版**）。
7. `common.v2.md` 把"身份"那句移到第 1 行。
8. `prompts/__init__.py` 校验 `<!-- version: vX -->` 与文件名一致。
9. `docs/evaluation.md` 的 "41 passed" 改成 CI badge 或当前数字。
10. `store.py:227` payload 不再存整段 `text`（只存 chunk_id）。
11. `db.py:354/470/784` `INSERT OR REPLACE` → `ON CONFLICT DO UPDATE`。
12. `states.py` 给 `TravelState` 加注释表（每个字段：谁写、谁读、是否进 checkpoint）。

---

## 8. 附：可直接应用的三个小补丁

**(a) `tests/conftest.py` 隔离代理，测试不再受环境影响**

```python
@pytest.fixture(autouse=True)
def isolate_configuration(monkeypatch):
    monkeypatch.setitem(Settings.model_config, "env_file", None)
    for key in ("LLM_API_KEY", "OPENAI_API_KEY", "AMAP_API_KEY", "AMAP_MAPS_API_KEY",
                "TRIPMATE_MCP_URL", "TRIPMATE_MCP_TOKEN", "TRAVEL_DATABASE_PATH",
                "TRAVEL_CHECKPOINT_PATH"):
        monkeypatch.delenv(key, raising=False)
    # httpx 0.28 会把 NO_PROXY 里的 "[::1]" 解析成非法 mount（Invalid port: ':1]'），
    # 本机/CI 的代理变量不应影响离线回归，统一清空。
    for key in ("NO_PROXY", "no_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
                "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(key, raising=False)
```

**(b) `tools/base.py` 精确脱敏**

```python
SENSITIVE_SUFFIXES = ("_key", "api_key", "apikey", "token", "secret", "password", "authorization")

def _is_sensitive(key: str) -> bool:
    name = key.lower()
    return name in {"authorization", "password", "secret"} or any(name.endswith(s) for s in SENSITIVE_SUFFIXES)
```

**(c) `graph.py` 三处 fail-open 改 fail-closed**

```python
action = (decision or {}).get("action")
if action not in {"confirm", "cancel", "edit", "accept", "reject", "update"}:
    raise ConflictError("确认动作缺失或非法，请重新提交")
```

---

## 9. 最后一句

这个项目最稀缺的不是代码量，而是**你已经建立的"不骗人"纪律**：工具失败不写成成功、没有证据不编景点、取消不产生版本、记忆要用户点头。这套纪律比任何框架都值钱。

下一步不要加功能，**先把上下文工程补上**——它是唯一一个"不做就一定会出事、做了收益立刻可见"的模块，也正好是你原计划里被跳过的第 5 项。
