# 记忆系统：写入、检索、执行与评测

本文对应阶段 3.1–3.5 与 4.1 的真实 Embedding 接入。目标是**记得住、取得出、解释得清、真的会影响结果**。

## 1. 数据流

```
用户/Agent 写入
  ├─ propose（Agent 建议，pending）
  ├─ save_direct（用户手动保存，直接 confirmed）
  ├─ confirm / reject（用户处理建议）
  └─ update（编辑：旧内容+旧来源进 memory_revisions）
        │
        ▼
   memories（SQLite，owner + version + scope + strength + conditions + expires_at）
        │
        ▼  Repository.list_memories_for_retrieval（SQL 预过滤）
        │   owner / status / subject / 范围（对"上下文未知"放行）
        ▼
   retrieve() 五步
   1) 适用性：主体 → 范围 → 条件（未知≠满足）→ 有效期
   2) 三路召回：任务属性 / BM25（含同义词）/ 语义向量（离线演示用哈希）
   3) 双通道分流：constraints（不排名、不裁剪）· preferences（top_k + 字符预算）
   4) 冲突与覆盖：本次明确要求 vs 长期限制；同属性分歧 → 提问
   5) 诊断：看了多少、按原因排除多少、各通道命中多少
        │
        ├─► 提示词输入（memory_context：id/version/source/reasons）
        └─► 确定性执行（effects）：交通筛选、每日景点容量
```

## 2. 五条不变量

1. **约束不参与排名**：`constraints` 不因分数低被裁掉，也不受 top-k/字符预算影响；
   所有适用限制完整进入冲突检查及执行，不能先截取再校验。旧 `max_constraints` 参数已弃用且不生效，`constraints_omitted` 为兼容保留且恒为 0。
2. **未知不等于满足**：条件缺失的记录进 `needs_context`，不当作适用偏好。
   硬限制缺条件时生成澄清问题；软偏好缺条件时静默降级为候选，不打断用户。
3. **本次优先、不改长期**：明确要求可覆盖本轮普通偏好（`overridden`），与硬限制有分歧时先澄清，记忆正文与版本不变。
4. **删除即失效**：检索每次都回数据库读当前版本；向量索引只是缓存，键含版本号，
   删除时主动清理，结构上不可能"召回已删除的记录"。
5. **可复现**：单值偏好先按适用范围（trip > destination > global）选择；剩余普通偏好按三路加权分和范围排序；
   同分按属性名/正文/ID 稳定排序，**不把随机 id 当第一判据**。

## 3. 三路召回与权重

| 通道 | 来源 | 默认权重 | 作用 |
| --- | --- | --- | --- |
| 结构化 | 记录属性 ∈ 该角色的 `TASK_KEYS` | 1.0 | 确定事实，几乎决定排序 |
| 关键词 | BM25（中文二元组 + 英文词），查询侧做同义词扩展 | 0.6 | 词面证据，可解释 |
| 向量 | 硅基流动 Qwen/Qwen3-Embedding-8B；离线用确定性哈希 | 0.4 | 模糊召回，只加分 |

阶段 4.1 接入用户指定的 **硅基流动 `Qwen/Qwen3-Embedding-8B`**。首版保留完整 4096 维，先不通过降维换取容量。地址为 `https://api.siliconflow.cn/v1`，请求 `POST /embeddings`，指定 `encoding_format=float` 和 `dimensions=4096`。支持的维度与请求格式见[硅基流动接口说明](https://api-docs.siliconflow.cn/docs/api/embeddings-post)。查询侧使用 `Instruct: ...\nQuery: ...`，正文不加查询指令，依据 [Qwen 官方模型说明](https://huggingface.co/Qwen/Qwen3-Embedding-8B)。

共用协议位于 `app/retrieval/embeddings.py`，适配器位于 `app/retrieval/embedding_provider.py`。必选接口是 `spec` 与 `embed()`；适配器还提供批量 `embed_many()` 和查询 `embed_query()`，旧实现不需要强制增加方法。模型、维度、索引版本、部署地址指纹共同标识空间，缓存键还包含记忆 ID、记录版本和文本摘要。改地址、模型或维度后不会复用旧向量；同名模型在服务端升级、预处理规则改变时，需手动升级 `EMBEDDING_INDEX_VERSION` 并重启。缓存是可重建内存数据，重启后按需重算，不存在需迁移的持久化向量表。

冷缓存正文按最多 32 条分批编码，按响应 `index` 重排。查询单独请求，命中缓存的正文不重复编码；一轮查询通常为一个查询请求，加上冷正文的批量请求。每个编码操作共享默认 10 秒预算，不自动重试；网络 timeout 限制连接/读写等阶段，预算用尽后不继续下一批，它不是线程可抢占的严格总墙钟超时。查询和正文批量操作分别计时。8000 字符是应用的输入保护上限，不是 token 窗口；超限明确失败，不自动截断。

返回错误模型、错维度、重复/缺失索引、非法数值或零向量时，标记 `vector_status=invalid`。缺密钥、超时、鉴权失败、限流或网络故障标记 `unavailable`，`vector_error` 给出稳定错误码（如 `embedding_not_configured`、`embedding_timeout`、`embedding_auth_failed`、`embedding_rate_limited`）。任一记录失败都丢弃本轮所有向量分数，整体回落到属性/BM25，不偷偷改用哈希或补零。诊断中的 `vector_space` 标识当前空间，不含密钥、地址或输入正文。

`TRAVEL_OFFLINE_DEMO=1` 强制使用本地哈希；真实模式也可显式选择 `hashing`。哈希是词项投影，不等同于语义模型。记忆缓存与知识库索引各自管理；4.2 已将资料检索接入独立的持久化向量与 BM25/RRF 服务，记忆仍沿用本页的约束读取与加权排序规则。

为什么不用 RRF：三路可信度不同（结构化是事实、BM25 是词面证据、向量是模糊），
RRF 只看排名丢掉这个差别；加权和能显式表达"结构化几乎决定结果，向量只加分"。

## 4. 影响点（effects）

检索只是"读到"，执行才是"生效"。`app/memory/effects.py` 把已确认的硬限制翻译成：

| 限制表述 | 执行结果 | 记录内容 |
| --- | --- | --- |
| 不坐夜班 / 避免红眼航班 | 排除 00:00–05:59 起降班次；明确说航班时只检查飞机 | 被排除的具体班次号 |
| 只坐火车 / 不坐飞机 | 前者允许铁路，后者只排除飞机；所有允许/排除条件与需求取交集 | 被排除的班次号 |
| 直达 / 少换乘 | 换乘上限 0 / 1 | 被排除的换乘组合 |
| 轻松 / 紧凑节奏 | 每日景点上限 2 / 4 | 上限数字与来源 |
| 少走路 | 每日景点上限收紧到 2；实际距离仍待核验 | 上限数字与来源 |
| 避免楼梯 / 轮椅通行 / 只坐高铁 | 缺少设施、路线或铁路车种核验，当前不作完整执行 | `target=unapplied` + 原因 |
| 其他（酒店区域、饮食…） | **不执行** | `target=unapplied` + 原因 |

两条设计原则：
- 无法确定性执行的限制必须标 `unapplied`，**不能假装生效**；
- 该属性存在待澄清冲突时暂不执行（`conflicting_keys`），避免猜错用户意图。

执行只接受完整白名单子句，不靠子串判断方向：“只接受夜间航班”不会被当成“禁止夜班”，“不要求直达”与“尽量直达”不会被升级成只能直达。并列子句分别处理，未识别部分仍标未执行。所有换乘上限取最小值，交通方式交集为空即无解，不能回退成不筛选。已购票使用同一套限制检查；冲突时保留原票、不自动替换，并返回 `purchased_ticket_constraint_conflict`。

规划/核验两条路径都使用同一个上限：`domain/policies.check_pace_capacity` 出
`pace_capacity_exceeded` 错误并进入返工回路——LLM 路径不再只靠提示词自觉。
局部修改时只检查本次范围内的日期，避免"冻结的旧日期超限"造成死锁。

景点数量映射只由 `domain/policies.PACE_SIGHTS` 维护，记忆解释、离线规划、模型输入与核验均引用该策略。模型直接使用代码给出的有效 `max_sights_per_day`，提示词不再另写一份 2/3/4。核验模型同时接收本轮 `memory_context`、`memory_effects` 与相关证据字段，能识别未执行的设施/路线限制；语义核验发现证据缺失不等于约束已经被确定性执行。

## 5. 配置

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `TRAVEL_MEMORY_MAX_CONSTRAINTS` | 12 | 已弃用，仅兼容旧配置；不会截断硬限制 |
| `TRAVEL_MEMORY_VECTOR_ENABLED` | 1 | 关闭后只用结构化 + BM25 |
| `TRAVEL_MEMORY_VECTOR_DIM` | 256 | 哈希向量维度 |
| `TRAVEL_MEMORY_RANK_STRUCTURED` | 1.0 | 结构化命中权重 |
| `TRAVEL_MEMORY_RANK_KEYWORD` | 0.6 | BM25 权重 |
| `TRAVEL_MEMORY_RANK_VECTOR` | 0.4 | 向量权重 |
| `TRAVEL_EMBEDDING_PROVIDER` | siliconflow | 真实模式提供方；可显式选 hashing |
| `EMBEDDING_API_KEY` | 空 | 也接受 SILICONFLOW_API_KEY，不复用聊天模型密钥 |
| `EMBEDDING_BASE_URL` | https://api.siliconflow.cn/v1 | API 根路径，不包含 /embeddings |
| `EMBEDDING_MODEL` | Qwen/Qwen3-Embedding-8B | 用户指定模型 |
| `EMBEDDING_DIMENSION` | 4096 | 必须与服务实际输出一致 |
| `EMBEDDING_INDEX_VERSION` | travel-text-v1 | 同名模型升级、预处理改变时升级 |
| `EMBEDDING_TIMEOUT_SECONDS` | 10 | 每次编码操作的预算，异常不重试 |
| `EMBEDDING_BATCH_SIZE` | 32 | 每批文本数量，可调低 |
| `EMBEDDING_MAX_INPUT_CHARS` | 8000 | 应用字符上限，不作静默裁剪 |
| `TRAVEL_MEMORY_VECTOR_CACHE_ENTRIES` | 512 | 应用记忆缓存上限，控制高维 Python 元组内存 |

配置模板在项目根目录 `.env.example`。真实密钥填在本地 `.env`；修改配置后重启后端。`public_config.embedding_configured` 只表示配置字段齐全，不表示远端连接或效果已通过验收。

工作区隔离：HTTP 中间件按 `X-Workspace-Id` 设置 `ContextVar`，服务层每次调用解析。
**这不是鉴权**，只是本地分区；真实身份校验需要登录态，本版不做。

## 6. 评测

```powershell
cd backend
..\.venv\Scripts\python.exe -m pytest tests\test_memory_eval.py -q
..\.venv\Scripts\python.exe scripts\memory_eval.py --verbose
```

- 金标准集：`tests/memory_goldens.py`（35 条，覆盖角色分配、范围/条件、生命周期、
  覆盖与冲突、同义词、裁剪）；
- 指标门槛：`recall ≥ 0.95`、`误注入 = 0`、`澄清正确率 ≥ 0.90`（`tests/memory_eval.py::THRESHOLDS`）；
- 每条用例还校验：同一查询两次结果逐字段一致。
- 门禁同时检查逐例断言，不能仅凭聚合指标放行；可用/候选通路中所有非期望命中都计入误注入，不依赖手工 `forbid` 清单。异常用例、数量不符或通路错误均导致失败。
- `tests/test_memory_acceptance_regressions.py` 覆盖原验收反例及交集、否定语义、锁定票、模型空间切换和整体降级等边界。

调门槛必须是一次显式修改，并有新增用例支撑——`test_thresholds_are_not_silently_relaxed` 会挡住顺手放宽。

阶段 4.1 的 `tests/test_embedding_provider.py` 使用 HTTP 模拟响应验证接线、模型空间、批量次序、无密钥/超时降级和生命周期；这些测试**不能证明真实模型的同义召回效果**。原 35 条金标准仍在离线哈希模式运行。

填写 Key、设置 `TRAVEL_OFFLINE_DEMO=0` 后，在项目根目录运行：

```powershell
.venv/Scripts/python.exe backend/scripts/embedding_check.py
```

该命令发送合成旅行偏好和同义/跨语言查询，分别检查纯向量与生产混合排序的首位命中，不读取实际记忆、不修改数据库、不生成报告。调用会产生真实模型用量。缺配置返回退出码 2，故障或任一案例不符返回 1，全部通过才返回 0。小样本只作接入冒烟验收，不代表完成大规模召回/误注入评测；当前召回阈值与融合权重尚需基于真实模型的业务样本单独标定。

## 7. 已知边界

- `key`/`value` 仍是自由文本：能检索、能执行有限几类限制，但不能对"少换乘"做精确数值推理；
  值类型化（判别联合）是下一步，不在本阶段。
- 无真实语义嵌入；跨语言/长句改写能力有限。
- 无多用户鉴权；`owner` 只做分区，不能当作权限。
- 记忆只影响 coordinator / planner / validator / transport 四个角色；research / guide_review
  尚未消费（`TASK_KEYS` 已声明，等各自接入）。
