# Java 业务入口与 Python Agent

当前业务闭环：注册/登录 → 创建旅行 → 确认条件并生成方案 → 确认保存正式版本 → 修改条件并重新规划 → 确认保存新版本 → 重新打开或导出。

同行人提交预算建议后，创建者“采纳为条件”只更新需求；需继续点击“更新方案”，等待核验完成，再确认保存新版本。采纳建议不会直接改写正式行程。

同行人也可选择具体日期提交局部行程建议。提案固定基于正式版本，并保留其他日期、酒店与锁定安排；创建者审核后异步生成局部差异，确认前不替换正式版本。双方能查看规划中、待确认、已保存、取消或失败状态；创建者可重试失败任务。缺少日期需补充，旧版本提案必须重新提交。

- Java：登录、权限、协作、规划任务登记、正式版本提交与当前版本指针；PostgreSQL 保存业务状态，Flyway 维护表结构。
- Python：需求理解、五类 Agent、工具查询、候选方案、差异和核验；PostgreSQL 的 `agent` schema 保存执行数据、证据、偏好与 Java 正式版本的执行投影，`agent_checkpoint` 保存 LangGraph 检查点。
- Java 从登录态取用户 ID，签名后转发公开业务接口；浏览器提供的 X-Actor-Id 不参与身份判定。
- `/api/agent-runs` 的归属、请求指纹和状态快照由 Java `agent_run_ledger` 持久化；Python 仅保留执行登记。执行登记丢失后，Java 保留历史并明确标记中断，不自动重复创建。
- 兼容接口的 succeeded 表示生成候选完成，不代表正式发布；主业务 planning_task 只有在 Java 发布事务成功后才进入 completed。
- 正式版本与当前版本指针属于 Java 的 `public` schema；Python 业务数据和 checkpoint 已迁入独立 schema，数据库配置失败会停止启动，不会回退 SQLite。
- 登录会话使用 Spring Session + Redis，Cookie 沿用 JSESSIONID，默认闲置12小时过期。相同命名空间的 Java 实例共享登录态；Java 重启保留会话，任一实例退出后共享会话失效。账号记录保存在 PostgreSQL。
- Java 的 `shared_trip`、`trip_invite`、`trip_proposal` 表保存协作关系；接受邀请后才可查看共享旅行，同行人不能直接调用修改接口。
- 采纳提案时比对需求、正式版本、草案和待确认动作的内容指纹；若行程已经变化，返回 409，要求重新提交。
- `POST /api/trips/{id}/save` 提交 `target_id` 与 `base_version_id`；Java 检查当前版本和任务基准，Python 返回提交前核验凭据与完整候选。Java 在同一事务内更新当前版本、插入不可变正式快照、完成对应任务并插入同步记录。
- Python internal 模式的原 save/accept 和仓储自主提交均禁止；导出草案也必须先经过 Java 正式提交，避免从其他接口绕过发布边界。本地单用户旧模式保留原行为。
- Java `publication_delivery` 保存待同步命令；Python 按 publication_id 幂等应用投影并推进 checkpoint。同步失败返回 503 publication_sync_pending，下次访问自动重试；正式提交不会重复。此阶段按请求恢复同步，尚未接后台 MQ 投递。
- Java 用 PostgreSQL session advisory lock 串行化同一旅行的业务操作，网络 I/O 期间不持有 SQL 事务；正式事务以基础版本 CAS 和唯一约束兜底。不同行程可分别处理。
- `/api/trips/{id}/tasks` 提供 Java 规划任务记录，`/api/trips/{id}/versions` 提供 Java 正式版本目录。任务等待确认后不算正式完成；Java 发布事务成功后才标为 completed。
- 已有 SQLite 正式版本在首次访问时一次性导入 Java，保留原 ID 与版本号；原执行数据不删除。升级前备份放在 work/authority-backup。
- 局部提案通过 Java `/api/collab/trips/{id}/proposals` 提交。批准生成与登记任务在同一事务内完成。每次生成从正式版本的条件快照出发，以任务 ID 为 LangGraph 检查点编号，不覆盖旅行主草案、条件或待确认动作。多个 Worker 可以同时处理同一旅行的不同提案。
- 创建者通过提案的 `/confirm` 接口确认所查看的候选 ID 和基准版本，Java 校验成员权限及当前版本，Python 复核来源与硬约束。正式保存后，其他基于旧版本的提案保留差异并标记过期；通过 `/rebase` 基于新版重新生成和审核。所选日期发生变化时要求重新选日，不能沿用旧序号自动改另一日。

## 本地启动

需 Docker Desktop、JDK 17、Maven，以及项目 Python 虚拟环境。

首次升级现有 SQLite 工作区时，先停止所有写入服务，在项目根目录执行。全新安装没有 SQLite 工作区时，可直接启动创建 PostgreSQL 表：

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe server/run_local.py --init-only
.\.venv\Scripts\python.exe server/migrate_local.py
# 可选：旧单用户工作区独立归档，不合并账号
.\.venv\Scripts\python.exe server/migrate_local.py --legacy
```

迁移命令使用 SQLite backup 生成一致快照，同时备份原 PostgreSQL。业务表与检查点在同一个 PostgreSQL 事务中导入；按主键排序核对表的行数和内容摘要，通过 saver 回读所有检查点、父子关系及 pending writes。保留 ID、owner、版本引用和自增编号；失败回滚，不覆盖已有目标数据。相同快照重复执行为幂等；使用 `--backup-dir` 指定首次备份目录可重试。

旧 SQLite 若存在同一 channel version 对应不同值（包括字段缺失），迁移会生成确定性版本后缀，并同步相等的 versions_seen。修正前的完整快照保留在 `checkpoint_import_originals`；业务内容和暂停状态不变。不兼容数据会终止迁移。

完成后启动：

```powershell
mvn -f server/pom.xml -DskipTests package
.\.venv\Scripts\python.exe server/run_local.py --offline
```

打开 http://127.0.0.1:8081 注册自己的账号。

启动器会启动 PostgreSQL（55432）、Redis（56379）和 RabbitMQ（55672）三个容器，端口均只绑定本机。Python API 使用 8011，Java 使用 8081，规划 Worker 不监听 HTTP 端口。启动器等待依赖健康后启动应用；`--init-only` 只初始化密钥和依赖。本地默认启动两个 Worker，可用 `TRAVEL_PLANNING_WORKERS` 调整。Worker 异常退出时，启动器会重启该进程。
账号和 Python 业务数据均保存在 PostgreSQL 的 Docker 命名卷中；`server/data/agent` 仍保存附件等文件。原 SQLite 文件保留，业务启动器不再读取；旧 `backend/data` 工作区归档到 `legacy_agent` / `legacy_checkpoint`，归属不变，不混入业务账号。
启动器生成的 `server/.env.local` 保存本地数据库、Redis、RabbitMQ 密码和内部调用密钥，已加入忽略列表。缺少的密码自动补充。Redis 启用 AOF 和命名卷，内存上限 256MiB、noeviction。日志位于 `work/business-preview`，Worker 单独写入 `worker.log`。Ctrl+C 停止应用进程，容器及数据继续保留。

去掉 `--offline` 可使用项目原有真实模型和数据源配置。第一次体验建议保留 `--offline`，避免产生真实查询费用。

## 服务器配置

Linux 单机可使用 [部署配置](../server/deploy/compose.yml) 启动 Java、Python API、规划 Worker、PostgreSQL、Redis、RabbitMQ、Nginx 与 Prometheus。需 Docker Engine、Compose ≥ 2.30、证书和私钥。首次部署建议绑定本机并使用离线数据；现有 Windows 启动器及数据库不参与这套栈。

1. 在 `server/deploy` 复制 `deploy.env.example` 为 `deploy.env`，分别生成四个独立的十六进制密钥（`openssl rand -hex 32`），将文件权限设为 `600`。有真实数据验收需求时才配置 `providers.env` 并切换 `TRAVEL_OFFLINE_DEMO=0`。环境文件和备份不进入镜像。
2. 将对应域名的证书链 `fullchain.pem` 和私钥 `privkey.pem` 放入 `server/deploy/tls`，限制私钥读取权限。离线测试可自行生成带 `localhost` 和 `127.0.0.1` SAN 的测试证书；浏览器访问时需要本机信任该证书。
3. 从仓库根目录执行 `docker compose --env-file server/deploy/deploy.env -p xingjian-stage -f server/deploy/compose.yml up -d --build --scale worker=2 --wait --wait-timeout 180`。默认 HTTPS `8443`、Prometheus `19090`，均绑定 `127.0.0.1`。可通过 `--profile knowledge` 启动知识索引进程。数据库和队列没有宿主端口。
4. 用项目 Python 环境运行 `python server/deploy/verify.py --ca server/deploy/tls/fullchain.pem` 验证 HTTPS 登录、协作、保存和 PDF；加 `--load` 分别测普通登录态读取、提交耗时和离线任务执行。测试会创建合成账号和行程，仅在隔离环境运行。

Prometheus 会采集 Java `9081` 管理端口；在 `/alerts` 可查看采集掉线、指标过期、排队积压、租约过期及任务失败率规则。设置独立的 `TRAVEL_GRAFANA_PASSWORD`（至少 16 字符）并加 `--profile dashboards`，可通过本机 `13000` 登录 Grafana 查看预置的「行间 · 规划运行」看板。告警在 Prometheus 内显示，不外发通知。生产入口改为域名有效证书及 HTTPS 443，并阻止管理端口、数据库等直接对外暴露；如服务器只供验收，保留回环绑定并通过 SSH 转发。

在仓库根目录执行 `sh server/deploy/backup.sh server/deploy/deploy.env xingjian-stage /your/private/path/travel.dump` 备份，再运行 `sh server/deploy/restore-check.sh server/deploy/deploy.env xingjian-stage /your/private/path/travel.dump`。恢复校验使用独立临时数据库并核对正式版本、执行投影和检查点。需要迁移到新主机时先暂停写入、完成或取消在途任务，再备份并恢复；Redis 会话和 RabbitMQ 在途消息不属于 PostgreSQL 备份。备份应保存在独立的受控存储中。

发布时用不同的 `TRAVEL_RELEASE` 构建并保留上版 Java/Python 镜像。兼容的 schema 可以切回上版镜像并用 `up -d --no-build --scale worker=2 --wait`；涉及不兼容迁移时，在独立数据库恢复并核验后再切流量。不要用旧备份直接覆盖已有新写入的数据库。

默认 `application.yml` 使用 PostgreSQL，通过 `TRAVEL_JDBC_URL`、`TRAVEL_DB_USER`、`TRAVEL_DB_PASSWORD` 配置。
`TRAVEL_INTERNAL_SECRET` 在 Java/Python 两侧保持一致；Python 设置 `TRAVEL_AUTH_MODE=internal`。
Python 通过 `TRAVEL_DATABASE_URL`、`TRAVEL_DATABASE_SCHEMA` 配置仓储；`TRAVEL_CHECKPOINT_URL` 默认沿用业务 DSN，`TRAVEL_CHECKPOINT_SCHEMA` 默认 `agent_checkpoint`。连接的 search_path 只包含自身 schema，用于避免误写，不替代生产数据库角色授权。业务连接池上限 10，checkpoint 连接池上限 5。现有 SQLite 的显式 read/check/write 事务在 PostgreSQL 中使用 schema 级事务咨询锁保持互斥；这是保守兼容策略，不宣称细粒度并行写入。
`TRAVEL_FRONTEND_DIR` 指向前端绝对目录；HTTPS 部署时设置 `TRAVEL_COOKIE_SECURE=true`。

完整业务版本使用 PostgreSQL。旧 Spring `local` profile 的 H2 账号库只保留作早期配置参考，不支持本轮的 PostgreSQL 并发锁与业务表。

## 后续业务工作

1. 在目标 Linux 主机上完成实网模型、交通与酒店验收和容量压测，按运行情况配置告警通知。正式版本同步仍由访问触发，不与规划队列混用。

目前旧的 local_user 旅行不会自动分配给新注册账号，需单独安排归属迁移。

## Redis 职责与配置

- Java在DB0保存会话和规划限流计数。会话命名空间 `${TRAVEL_REDIS_NAMESPACE}:session`，默认 `xingjian:session`；Cookie保留HttpOnly、SameSite=Lax和服务端可配置Secure。升级前的进程内会话不会导入，首次需要重新登录。
- 规划入口按用户默认12次/60秒、全局10次/秒准入，Lua原子检查并更新两个计数。覆盖创建旅行、消息理解、确认需求、重新规划、协作执行及兼容任务提交；查询、退出、取消、保存正式版本不消耗规划配额。超限返回429和Retry-After；未受理的协作提案回到原状态，任务登记不会因限流而创建。已有幂等任务查询沿用PostgreSQL记录。
- 配额由 `TRAVEL_PLAN_USER_LIMIT`、`TRAVEL_PLAN_USER_WINDOW_MS`、`TRAVEL_PLAN_GLOBAL_LIMIT`、`TRAVEL_PLAN_GLOBAL_WINDOW_MS` 调整。这是固定时间窗口的请求准入限制；每次执行的模型/工具次数与积分仍由原持久化账本校验。
- Redis不可用时会话请求返回503，规划准入不回退到单机计数；公共缓存故障则回源查询。`TRAVEL_SESSION_TIMEOUT` 默认12h；Redis连接配置为 `TRAVEL_REDIS_HOST` / `PORT` / `PASSWORD`，命名空间为 `TRAVEL_REDIS_NAMESPACE`。
- Python的 `TRAVEL_REDIS_URL` 指向DB2，用于成功的城市行政身份与天气响应。行政资料TTL24小时，天气TTL5分钟；缓存不续写来源时间，铁路本地缓存也不得延长共享记录的有效期。按接口、参数及供应商账户摘要生成键，单值最多64KiB、DB2最多512个键。保留源数据获取时间；失败响应不缓存。私人地址、路线、资料、偏好与报价不进入该共享缓存。
- Redis限流不会代替PostgreSQL的业务幂等、版本CAS和正式发布事务；规划任务由独立的 RabbitMQ 队列派发。

`PlanningRateLimiterTest` 在设置 `TRAVEL_TEST_REDIS_PASSWORD` 后连接真实Redis DB15，验证跨连接并发准入、全局限流和窗口过期；只清理自身随机前缀。Python `test_public_cache.py` 通过 `TRAVEL_TEST_REDIS_URL` 连接测试DB，验证共享命中、来源时间、隔离、到期和回源；未设置时跳过需要实Redis的案例。

## RabbitMQ 规划任务

- Web 提交规划、对话、需要执行的需求确认和协作提案时，Java 同事务登记任务与待发送记录，返回 HTTP 202。客户端继续轮询旅行状态，可通过 `/api/trips/{id}/tasks` 查询单次任务。复用同一 `Idempotency-Key` 提交相同操作不重复执行；同一旅行最多一个排队或运行的主任务，每份协作提案各自最多一个。
- Java 在后台把任务 ID 写入 `xingjian` 虚拟主机中的持久队列 `xingjian.planning.v1`；发送被确认且未被退回后才登记已投递，出错按退避重试。业务侧最多积压 200 个排队或执行中的任务。格式不合法的消息进入 `.dead` 队列。
- Python Worker 领取任务时取得 20 秒租约，每 2 秒续约；结果落库后才确认消息。租约过期时，Java 可重新投递，下一 Worker 增加执行代次。业务库、检查点和任务结果都在写入事务内核对当前代次，拒绝旧 Worker 写回。
- 接管只从与当前任务匹配的检查点继续。节点开始和工具、模型调用前记录执行序号；如果检查点落后于已发生的操作，任务标记中断，由用户决定是否重试。已到人工确认门的快照直接恢复为待审核，不再次调用外部服务。最多两次接管，沿用首次执行截止时间。
- 创建者可取消排队或执行中的主任务和独立提案，提交时需携带所见任务 ID。运行中的任务先进入取消中，再清理并保留原正式方案。已发出的外部请求可能仍完成或计费，但迟到结果不会用于确认。主任务结束清理前不能开始下一次修改。
- 默认执行上限 900 秒，由 `TRAVEL_PLANNING_TASK_TIMEOUT_SECONDS` 配置。`/api/agent-runs` 兼容接口和仅 Python 的独立运行模式沿用旧方式。
- 独立部署时启用 `TRAVEL_PLANNING_QUEUE_ENABLED=true`，Java 与 Worker 使用同一 PostgreSQL 和 RabbitMQ 配置，待 Java 完成迁移后，在 `backend` 目录用相同 Python 环境运行 `python -m app.planning_worker`。本地 RabbitMQ 是单实例，命名卷保留队列数据；不提供跨节点高可用。

## 规划链路与运行指标

- 创建者可在「执行记录 → 规划任务链路」选择任务，查看提交、RabbitMQ publisher confirm、排队、节点与工具耗时、接管、取消及正式保存。接口 `GET /api/trips/{trip}/tasks/{task}/trace` 验证旅行归属；旧任务没有补录的阶段显示暂无。发布确认、消费领取可能并行，不能仅凭哪条先写入推断处理顺序。
- 供应商统计记录请求边界及服务端返回的用量。`TRAVEL_MODEL_RATES_CNY` 以实际配置的模型名为键，`input` / `output` 分别为每百万 token 的人民币单价。只有取得用量且配置单价才估算；缓存折扣、实际账单和未返回的用量不推断。交通 MCP 积分是预留，不是扣费，飞猪计 CLI 调用次数。未完成的请求记为结果不明。只覆盖有任务租约的 Worker，独立 Python 和兼容入口的旧记录保持原样。
- 默认本机 `127.0.0.1:9081/actuator/prometheus` 可由 Prometheus 采集。指标每 15 秒用共享数据库刷新，覆盖排队/运行数量、队首等待、租约过期、排队与接管延迟 P95、近一小时结果和供应商用量。接管延迟自租约过期起计算。看板按实例只能取一份聚合快照，不对多个 Java 实例求和；指标标签不含任务、用户或旅行编号。`travel_monitor_snapshot_timestamp_seconds` 可判断指标是否停止刷新。
- Linux Compose 已包含 Prometheus 采集与告警规则；可选 Grafana 看板需启用 `dashboards` profile。Windows 本地启动器只提供采集端点。管理端口不经 Web 网关转发，告警不外发通知。

## PostgreSQL 专项验证

`backend/tests/test_postgres_storage.py` 需要显式设置 `TRAVEL_TEST_POSTGRES_DSN`，未设置时跳过。每例只创建并清理带随机后缀的 `test_agent_` / `test_cp_` schema，不清空业务表。覆盖发布与投影幂等、检查点缺口恢复、局部协作、迁移后继续确认和重开、失败导入原子回滚、并发读改写，以及 MCP 额度预留和工具取消。SQLite 单元测试保持独立运行，不能替代这组真实数据库验证。
