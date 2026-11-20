# 行间——基于多智能体协同动态旅行规划 Agent

行间是一个面向多人自由行的 Web 旅行工作台。输入出发地、时间、人数和预算，系统查询交通、住宿和景点，生成带来源与费用明细的行程。同行人可以按天提交修改建议，创建者审核差异后保存为新版本，也可以导出 PDF 或 PNG 长图。

**技术栈**　Vue 3、Java 17、Spring Boot、Python、LangGraph、PostgreSQL、Redis、RabbitMQ、Nginx、Docker Compose、Prometheus、Grafana

## 使用流程

1. **创建旅行**。注册登录后，用自然语言描述出发地、目的地、日期、人数及偏好，按提示补齐关键条件。预算支持总额、人均上限和费用估算。
2. **生成并确认方案**。点击「开始规划」，网页显示排队、执行和待确认状态。完成后可查看往返交通候选、逐日行程、路线地图、预算和证据，再保存正式版本。
3. **修改或协作**。创建者可以更新条件、按天重规划或直接编辑时间和景点。同行人接受邀请后，可以建议调整预算或指定日期。创建者查看差异并确认，发布新版行程。
4. **交付行程**。从工作区导出 PDF 或 PNG。Web 版中，导出草案会先经过正式发布流程。旅行内也支持上传文本攻略进行评审，以及确认可用于未来旅行的长期偏好。

## 系统架构

```mermaid
flowchart LR
    Web["浏览器 · Vue 工作台"] --> Gateway["Nginx · HTTPS"]
    Gateway --> Java["Spring Boot · 身份、权限、任务、正式版本"]
    Java -->|"签名 HTTP · 创建、读取、核验、导出"| API["Python API"]
    Java -->|"登记任务与待投递记录"| PG[("PostgreSQL")]
    Java -->|"派发任务 ID"| MQ["RabbitMQ"]
    MQ --> Worker["Python Worker · LangGraph"]
    Worker -->|"读取任务，写入候选、证据、检查点"| PG
    API --> PG
    Worker --> Providers["模型、地图、交通、酒店数据源"]
    Java --> Redis[("Redis · 会话、限流、公共缓存")]
    Worker --> Redis
    Java --> Metrics["Prometheus · 指标与告警"]
    Metrics --> Grafana["Grafana · 可选看板"]
```

- **多 Agent 编排**。LangGraph 按协调、资料、交通、规划、核验五类角色推进。节点通过结构化状态移交条件、候选和证据，按角色装配上下文。时间、费用、锁定项和修改范围由代码核验。
- **交通与预算**。按城市、车站、机场和枢纽关系搜索铁路直达、航空直达、铁路中转、航空中转和空铁联程，在查到的候选中比较往返、住宿与接驳。超预算时，有限 ReAct 循环根据工具结果选择查酒店、公交或其他班次，再由代码核算组合结果。
- **可靠的后台任务**。Java 在同一事务写入任务和待投递记录，再异步发送到 RabbitMQ。Worker 通过租约、心跳和执行代次领取及接管任务。恢复时比较检查点和外部调用记录，遇到结果不明的调用则标记中断，交由用户决定是否重试。
- **可追踪的版本发布**。多个协作提案可独立生成候选。正式保存时，Java 校验候选 ID 和基准版本，调用 Python 复核后，在 PostgreSQL 事务中写正式快照并更新当前版本。过期提案可基于新版重新生成。
- **按任务追踪执行**。工作区可查看派发、排队、节点耗时、供应商调用和正式保存结果。Prometheus 采集聚合指标，Grafana 可查看排队、失败与接管情况。

Web 业务版在 PostgreSQL 中分别保存 Java 业务数据、Python 执行数据和 LangGraph 检查点。Redis 管理共享登录态、规划准入和公共行政区划与天气缓存。SQLite 用于独立 Python 模式和本地测试。

## 快速开始

### Windows 本地 Web 业务版

准备 Python 3.10+、JDK 17、Maven 和已运行的 Docker Desktop。在仓库根目录执行：

```powershell
py -3.10 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
mvn -f server/pom.xml -DskipTests package
.\.venv\Scripts\python.exe server/run_local.py --offline
```

打开 [本地工作台](http://127.0.0.1:8081)，注册账号，点「体验离线样例 · 哈尔滨往返杭州」，发送示例需求并开始规划。启动器会启动 PostgreSQL、Redis、RabbitMQ 和两个规划 Worker。离线模式使用带标记的示例数据，可以体验规划、保存、提案和导出全流程。

本地实网运行时，将 [配置模板](.env.example) 复制为根目录的 `.env`，填入模型和高德配置。查询真实交通时设置 `TRAVEL_TRANSPORT_PROVIDER=mcp` 并填写 `TRIPMATE_MCP_URL` 和 `TRIPMATE_MCP_TOKEN`。通过飞猪查酒店时设置 `TRAVEL_HOTEL_QUOTES_PROVIDER=flyai` 和 `FLYAI_API_KEY`，并按数据源文档安装本地 CLI 依赖。已订酒店也可直接填写住宿费用。配置完成后去掉启动参数 `--offline`。 [数据源与配置](docs/data-sources.md)

### Linux Compose 部署

准备 Docker Engine、Docker Compose 2.30 或以上版本及 HTTPS 证书。复制 [部署模板](server/deploy/deploy.env.example) 为 `server/deploy/deploy.env`，为数据库、Redis、RabbitMQ 和内部签名分别生成独立密钥。将证书链与私钥放在 `server/deploy/tls/` 下，文件名为 `fullchain.pem` 和 `privkey.pem`。

从仓库根目录启动：

```bash
docker compose --env-file server/deploy/deploy.env -p xingjian-stage \
  -f server/deploy/compose.yml up -d --build --scale worker=2 --wait --wait-timeout 180
```

默认入口为 [本机 HTTPS 工作台](https://127.0.0.1:8443)，测试证书需包含所用地址并由客户端信任。启用实网数据时，将 [供应商模板](server/deploy/providers.env.example) 复制为 `server/deploy/providers.env`，填入相应配置，并在部署环境文件中设置 `TRAVEL_OFFLINE_DEMO=0`。Linux 镜像已安装 FlyAI CLI 依赖。通过 `--profile knowledge` 启用知识索引，配置 `TRAVEL_GRAFANA_PASSWORD` 后可用 `--profile dashboards` 启用 Grafana。 [部署、迁移与备份恢复](docs/dual-language.md#服务器配置)

## 测试与验收

```powershell
# 从仓库根目录运行 Java 测试
mvn -f server/pom.xml test

# 进入 backend 运行 Python 回归测试
Push-Location backend
..\.venv\Scripts\python.exe -m pytest -q
Pop-Location
```

在隔离的离线 Compose 环境中，可以运行以下脚本验证 HTTPS 登录、规划、正式保存、协作及 PDF 导出。执行脚本的 Python 环境需安装 `requirements.txt` 中的依赖。

```bash
python server/deploy/verify.py --url https://127.0.0.1:8443 \
  --ca server/deploy/tls/fullchain.pem
```

**实网验收记录**　2026-11-18 在本机 Linux 容器运行上海往返杭州两人三天样例。真实模型、铁路和飞猪酒店查询成功，约 3 分 17 秒生成候选，确认后保存为正式 V1。估算总费用 ¥1,608，铁路附加费与部分景点票价保留待核验标记。该样例覆盖铁路闭环，预算返工、报价过期、无库存和超时另有自动化回归。

**当前部署范围**　已验收本机 Linux 单机 Compose。交通按目录和供应商可用结果进行搜索，日程围绕一个主要目的地编排。酒店搜索价可用于预算比较，房型、库存和最终成交价由供应商确认。 [测试覆盖与评估口径](docs/evaluation.md) · [交通与报价契约](docs/data-sources.md)

## 仓库导航

| 目录 | 内容 |
| --- | --- |
| [frontend](frontend) | 对话工作台、行程地图、预算、协作和运行记录 |
| [server](server) | Spring Boot 业务层、账号、任务、协作、正式版本与数据库迁移 |
| [server/deploy](server/deploy) | Linux Compose、Nginx、监控、备份恢复和验收脚本 |
| [backend/app](backend/app) | Python API、LangGraph、Agent、上下文、记忆、工具与核验规则 |
| [backend/tests](backend/tests) | 工作流、工具契约、故障恢复和数据库回归 |
| [integrations/flyai](integrations/flyai) | FlyAI CLI 依赖配置 |
| [docs](docs) | [API 示例](docs/api.md)、[记忆设计](docs/memory.md)、[上下文工程](docs/context-engineering-interview.md) |

## 许可与出处

项目代码采用 [MIT 许可证](LICENSE)。旅行规划案例受 Datawhale Hello-Agents 第 13 章启发，相关许可见 [Hello-Agents 许可证](licenses/hello-agents-LICENSE.txt)。仓库内第三方资产保留各自许可。
