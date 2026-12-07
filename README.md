# F1AP Agent

F1 Predict 的 Python 预测执行端，与 [F1AP API](https://github.com/xiaob1n/f1ap-api) 通过 RabbitMQ 协作。Agent 消费预测任务，使用 LangGraph、DeepSeek 和 MongoDB MCP 查询历史参考数据，生成十题答案建议，再将结果交给 API 入库。

Agent 不直接写业务 MySQL，也不向 F1 官网提交答案。当前答案协议为 `ANSWERS_V2`，输出选项、解释、证据引用和数据不足状态，不计算竞猜积分。

## V1 任务运行时已退役

正式入口 `f1ap-agent-mq` 仅解析 V2 `ResearchTask`，由独立的 `ResearchRuntime` 执行，不再接入旧 `Worker`。旧任务消息拒收且不重新入队；`f1ap.v1` exchange 和 `f1ap.agent.tasks.v1` 队列仅为兼容命名。旧 Worker 内部库与合成夹具辅助仍可能保留，不能据此认为正式入口仍支持 V1。

- `python -m f1ap_agent.worker` 不再执行任务，返回 `LEGACY_V1_TASKS_RETIRED`、退出码 2（`--help` 除外）。
- 正式 MQ CLI 已移除 `--mapping`、`--llm-config`、`--mock-plan`、`--news-catalog`、`--mock-revisions`、`--mock-scenario`、`--reconcile-usage`，不要沿用旧 mock 或补价命令。
- `--existing-topology` 保留；无论是否传入，连接始终被动检查既有拓扑，不声明 exchange/queue，也不绑定。共享拓扑未改动。
- Nacos schema 暂保持向后兼容：旧 `model`、mapping 字段仍会解析校验，但正式 MQ 不再使用它们执行任务；不要因 CLI 参数移除就直接删除配置中的这些字段。独立 `f1ap-mongo-research` 的本地 `--config` 仍保留。

Store 单写锁和 V2 持久化恢复边界不变，历史状态不自动清理、迁移或重跑。本次源码退役尚不代表已部署，旧运行实例不会自动更新；构建和运行验证须以实际记录为准。旧 [E10 运维手册](docs/runbook.md) 主体仅供历史参考，不能作为当前 V1/mock 恢复步骤。

## 预测链路

```text
调度器 → 同步当前分站题目 → API 创建预测任务
       → RabbitMQ → Agent → LangGraph → 完成事件 → API 写库
```

取题与预测分开执行：单独同步题目不会调用模型；调度器提交预测请求后才可能触发真实模型调用。当前研究图在 `src/f1ap_agent/mongo_research/graph.py` 中定义，RAG 默认关闭：

```mermaid
flowchart TD
    Start([START]) --> Prepare[prepare：组织十题与参考会话]
    Prepare --> Practice[practice：有十题定义时固定采集全车手摘要]
    Practice --> News[news：按配置采集新闻，未启用则跳过]
    News --> RAG[rag_retrieve：可选赛道背景检索]
    RAG --> Model[model：DeepSeek 补查或生成答案]
    Model -->|有工具调用| Query[query：MCP 受控 find 查询]
    Query -->|同批还有查询| Query
    Query -->|本批查询完成| Model
    Model -->|无工具调用| Validate[validate：校验答案与证据]
    Validate --> Finish([END])
```

十题共用一次研究循环。宿主先执行固定数据采集，再由模型补查。查询限定参考会话、字段、返回条数和字节数；有事件时间的集合还受截止时间过滤。模型可查询会话、车手、单圈、进站、天气、赛会指令和轮胎段，不能任意执行数据库命令。

有十题定义时，`practice` 在首次模型调用前固定查询全车手数据。参考场次为 Practice 时，选取同站同年、cutoff 前已开始且不晚于参考场次的最近两场练习（如 FP3 + FP2 或 FP2 + FP1；不足两场时仅用已有场次）；非 Practice 参考只使用当前参考会话。每场先核对车手名单，再逐车手定向查询 laps/stints，汇总最快圈样本、圈数、胎况及缺圈和截断情况；缺圈不等于速度慢，轮胎段样本不是已清洗的长距离节奏。摘要按数据中的车手姓名与题目 `option.label` 匹配选项，不用车号推算选项键；模型补查不在参考会话名单中的车号会被拒绝，不访问 MongoDB。

车手名单由宿主使用只读 `find` 按 `_id` 升序游标分页，接受标准 Extended JSON ObjectId（`$oid`）或 Int64（`$numberLong`）游标，同一会话不得混用类型；每页不超过 `row_limit`、每个会话最多10页。满页继续，未被服务端截断的短页或空页才确认本次枚举结束。同车号的姓名、车队一致时合并重复观测；身份冲突、游标异常、服务端限制或达到分页上限仍未取完时，继续以 `PRACTICE_ROSTER_INCOMPLETE` 拒绝，不把局部去重名单当完整名单。游标只用于宿主查询与原始回执，不进入模型摘要，也不开放模型自定义筛选或排序。分页是当前数据的有界观测，不提供事务快照或历史可用性保证。

固定采集不占付费模型轮次，源查询回执为 `practice-query-*.json`，摘要为 `practice-summary.json`。成功非空摘要的 `evidence_id` 与后续新闻、find 证据共用编号，可供答案引用；摘要提供比较依据，不保证推理或预测准确率，也不能将历史参考写成目标站事实。

存在摘要证据时，含车手或车队选项的题目必须引用该摘要的 `evidence_id`；缺失引用进入既有共享一次输出纠错并重新完整校验，但引用校验不保证模型实际依据摘要推理。

单圈查询仅接收正数圈时和明确非出站圈，按圈时升序返回有界样本；宿主进一步去重、排除同圈冲突时长，并检查该圈是否已在 cutoff 前完成。这不代表已全面核验黄旗、删圈或其他赛会指令，不能保证都是有效最快圈。轮胎段截止过滤兼容 ISO 时间字符串和 BSON date，也不代表完整历史快照。

有十题定义时，最终答案必须覆盖十题，全部为 `PREDICTED`，选项必须来自本题定义；弱证据估计需说明假设与不确定性，不编造事实或选项映射。只能引用成功非空查询或宿主摘要提供的 `evidence_id`，`query_id` 仅是查询记录编号；skill、空结果和失败不能作为证据。参考会话不是目标分站事实；事件截止时间也不保证历史时点已经能获取这些数据。

## 技术栈与目录

- Python 3.12、uv、aio-pika、httpx、LangGraph 1.0.3。
- DeepSeek `deepseek-flash`，MongoDB MCP 使用只读 stdio 子进程。
- Docker 镜像包含 Node.js 22 和 `mongodb-mcp-server@3.3.0`。

| 路径 | 内容 |
| --- | --- |
| `src/f1ap_agent/messaging/` | MQ 消费、确认和健康状态 |
| `src/f1ap_agent/mongo_research/` | 研究图、固定摘要采集、查询约束、模型与 V2 适配 |
| `src/f1ap_agent/rag/` | 内部赛道背景切片、版本化索引与检索 |
| `src/f1ap_agent/contracts/` | 契约与语义校验 |
| `src/f1ap_agent/nacos.py` | 启动配置加载 |
| `src/f1ap_agent/question_sync.py` | 当前分站题目同步 |
| `src/f1ap_agent/hourly_prediction.py` | 北京时间定时调度 |
| `config/` | 配置示例及容器调度配置 |
| `contracts.lock.json` | 锁定 API 冻结契约 |

部分同步脚本、配置和文档曾仅作为本机补充，干净克隆是否包含它们应以实际检出文件为准。历史项目描述与阶段报告不是当前运行状态的证明。

## 安装与配置

在仓库根目录使用 Python 3.12 安装锁定依赖：

```bash
uv sync --frozen --no-dev
```

正式 MQ Worker 需要完整的 API `contracts/v1` 及匹配的锁文件、既有 RabbitMQ 拓扑和持久化 runtime/output 目录。启用研究还需要 MongoDB MCP 可执行程序、只读数据连接以及模型密钥。容器构建需将 API 的 `contracts/v1` 暂存到 Agent 构建上下文；该目录不是本仓独立维护的第二份协议。

Nacos 引导通过环境注入，不自动加载 `.env`：

| 环境变量 | 用途 |
| --- | --- |
| `F1AP_NACOS_SERVER_ADDR` | 配置中心地址 |
| `F1AP_NACOS_NAMESPACE` | Namespace ID；public 显式设为空字符串 |
| `F1AP_NACOS_GROUP` | 配置分组，例如 `DEFAULT_GROUP` |
| `F1AP_NACOS_DATA_ID` | Agent 配置名，例如 `f1ap-agent.toml` |
| `F1AP_NACOS_USERNAME` / `F1AP_NACOS_PASSWORD` | 私有认证信息 |
| `F1AP_CONTRACTS_DIR` / `F1AP_CONTRACTS_LOCK` | 冻结契约与锁文件路径 |

参考 [Nacos 配置说明](docs/nacos.md) 和 [Agent 配置模板](config/nacos-agent.example.toml)。启动时读取一次配置，修改 Nacos 后需重启进程。凭据只能放在环境变量或私有文件中，不放入 Git、命令行、任务正文或日志。

配置已注入并授权连接 Nacos 后，可检查配置：

```bash
.venv/bin/f1ap-agent-mq --check-config
```

该检查会访问 Nacos，但不连接 MQ/MongoDB 或调用模型。离线查看参数可使用 `--help`。

## 运行入口

### MQ Worker

在 API、现有消息拓扑、配置与目录准备完成且已获真实运行授权后启动：

```bash
.venv/bin/f1ap-agent-mq --run --daemon --ensure-runtime --existing-topology \
  --runtime-dir /data/runtime --output /data/output
```

运行用户必须有目录写权限。同一个 runtime 只允许一个写入进程；Agent 不声明 MQ 拓扑。订阅健康检查只读本地状态：

```bash
.venv/bin/f1ap-agent-mq --healthcheck --require-ready --runtime-dir /data/runtime
```

健康表示消费者状态正常，不代表已经生成有效预测。请结合具体请求、结果和模型/查询回执判断任务是否成功。

### 独立聊天服务

聊天入口与 MQ Worker、研究输出目录和 Nacos 配置独立，仅在内存中保留单次请求状态，不写业务数据或保存聊天历史。详情见 [聊天运行说明](docs/chat.md)。

安装锁定依赖后，可离线查看参数：

```bash
.venv/bin/python -m f1ap_agent.chat --help
```

实际运行前须取得当次真实服务连接及模型调用授权，并通过私有环境注入 `F1AP_CHAT_SERVICE_TOKEN`、`DEEPSEEK_API_KEY`、`MDB_MCP_CONNECTION_STRING`；服务不读取 Nacos，也不自动加载 `.env`。工具查询还需 `mongodb-mcp-server` 在 `PATH` 中可用。

```bash
.venv/bin/python -m f1ap_agent.chat
# 安装后的等价入口：.venv/bin/f1ap-agent-chat
```

默认监听 `127.0.0.1:8091`，可通过 `--host`、`--port` 调整；入口固定一个 worker。**首版部署必须保持单聊天实例、单进程**，这是内存互斥的部署约束，不是对线上实例数的核实。Java 使用专用服务令牌调用内部接口，不能复用内部写令牌或将聊天端口直接开放给浏览器。

停用入口时先关闭 Web 聊天代理和 Java 的 `f1ap.chat.enabled`，重启对应服务使配置生效。同容器形态若停止 Chat，会触发 supervisor 停止 MQ；不能单独停 Chat 而保留 MQ，停止整个 Agent 会同时影响两者。手工独立运行 Chat 时才可单独停止该进程；在途取消不保证不计费。

聊天提供 `GET /healthz`，仅报告进程存活，不调用模型/MCP。当前同容器改造的编排入口为 API 仓库 `deploy/agent-chat.compose.yml`，叠加其 `deploy/compose.yml`，仅调整 `f1ap-agent`、`f1ap-api`；旧独立聊天模板已删除。Agent 使用私有 `chat.env` 三键、`init: true`、45 秒停止宽限与联合探针，网络别名 `agent`；API 使用私有 `chat-api.env` 中的专用令牌，基址 `http://agent:8091`。不新增 chat/scheduler 服务或发布端口，scheduler 必须保持独立原入口。

这是启动配置变更：新的镜像 exec 入口为 `python -m f1ap_agent.container`，配合 `init: true`，同时启动 MQ 与 Chat；缺少 Chat 三凭据时退出 2，不默默只跑 MQ。保持单 Agent 实例、单 Chat 进程；同容器共享文件系统与 UID，不是安全隔离，不能再称 Chat 容器没有 MQ 卷。联合健康仅检查本地 MQ 状态与 Chat 存活，不证明模型可用。任一子进程非预期退出（含 0）会停止另一进程并让父进程失败，不内部重启；外部停止信号先通知子进程 leader，MQ 固定排空 30 秒，父进程最多等待 40 秒后清理进程组并回收，Compose 留 45 秒。改造尚未部署。

同容器入口与联合探针（实际启动需授权及完整配置；帮助可离线查看）：

```bash
.venv/bin/python -m f1ap_agent.container --help
.venv/bin/python -m f1ap_agent.container --runtime-dir /data/runtime --output /data/output
.venv/bin/python -m f1ap_agent.container --healthcheck --runtime-dir /data/runtime
```

supervisor 给 Chat 的环境仅含基础 OS 键、三凭据与关闭 tracing 的固定值，不传 Nacos；MQ 不接收聊天服务令牌。仅需 MQ 的人工入口仍可显式使用 `python -m f1ap_agent.messaging` 并传 MQ 参数，但不是第二套默认部署；scheduler 须显式保留调度入口，不能继承新默认入口。

仓内服务名与线上 `api`/`agent`/`scheduler` 不同，不能直接覆盖线上 Compose，必须保留线上 `auth.env`、OCI 挂载、MQ 卷和调度 runtime。切换先阻挡入口，停止旧 Chat 并确认无在途后才启动新 Chat；禁止新旧两实例同时对外。重启 Agent 会同时影响预测 MQ 与聊天，需再次确认线上切换授权。

聊天定向测试使用离线模型/MCP 替身，不等于真实联调通过。新增测试被 `.gitignore` 忽略，仅是本地资产，不随干净克隆分发。

### 定时预测

预先提供内部 API 令牌 `F1AP_INTERNAL_WRITE_TOKEN`，或用 `F1AP_INTERNAL_WRITE_TOKEN_FILE` 指定私有令牌文件；两者不要同时设置。

```bash
.venv/bin/python -m f1ap_agent.hourly_prediction \
  --config config/hourly-prediction.toml
```

当前实现按北京时间周一至周四 00:00、12:00 执行，周五至周六每两小时执行，周日不执行。只允许计划整点后一分钟内运行，其余时刻等待下个窗口。

**`--once` 是单次检查，不是强制补跑。** 非窗口期返回 `WAITING_SCHEDULE`，不会取题或写库。调度失败不立即重试；更换参考会话需修改配置并重启。文件名包含 `hourly` 不表示当前每小时运行。

### 单独同步题目

仅在授权官网采集、API 同步入口可用、对应配置文件存在时执行：

```bash
.venv/bin/f1ap-question-sync --config config/question-sync.toml --once
```

此 CLI 仅接受本机 HTTP API 地址，使用环境变量 `F1AP_INTERNAL_WRITE_TOKEN`；它不像调度器那样支持令牌文件或 `http://api:8080`。不要直接照搬容器调度配置给它。

同步状态为 `IMPORTED`、`UNCHANGED`、`SKIPPED_PROTECTED_ROUND` 或 `FAILED`。同步依赖 API 的 `/internal/v1/round-syncs`；当前源码已由 `RoundImportController` 提供该入口，受 `f1ap.e03.enabled` 门控并需内部令牌。执行前仍须核对部署版本、配置和授权。同步本身不创建预测请求，也不触发旧 V1 任务。

### 独立研究

`f1ap-mongo-research` 支持明确指定研究问题、参考会话、截止时间、十题定义和新的输出目录。查看完整参数：

```bash
.venv/bin/f1ap-mongo-research --help
```

实际研究需要 `--authorize-model` 和当次模型调用授权。配置示例见 [mongo-research.example.toml](config/mongo-research.example.toml)。Nacos 模式与本地 `--config` 不可混用。

## 结果与可靠性

- 查询和模型调用生成独立回执；研究结果写入 `answer.json`，有十题定义时另写 `predictions.json`。
- 最终输出因 JSON 语法错误或证据类型、引用校验失败时，共享至多一次付费输出纠错机会，不按错误种类分别追加。纠错不调用工具，只携带原始输出和必要的宿主校验信息，不重发查询历史。正常研究轮数不变，最坏总调用数为 `max_model_rounds + 1`；原始与纠错回执分别保留，纠错回执标记 `OUTPUT_REPAIR` 和触发错误码。纠错结果仍须通过完整校验，再次失败后不继续调用；不由宿主强转类型、删除坏引用或代填答案。重复键、数值超出契约范围、非法选项以及查询参数、模型 usage 错误不获得该纠错调用。
- MQ 运行记录保存在 runtime 的 `unscored/records.json` 中，状态依次为 `REGISTERED → INTENT → COMPLETED`，发送确认后另记 `confirmed` 标记。
- 付费研究开始后崩溃不自动重做调用，输出纠错也不自动重跑已完成的失败批次；完成事件先落盘，再可靠发送，API 幂等消费。
- 新闻连接仅在固定新闻采集节点内存活；运行中的新闻传输失败先正确退出 SDK 资源，再记录安全失败回执和工具回复，停止后续新闻请求，以已有有效数据继续研究并说明新闻缺口。外部取消、任务总时限和编程异常不得被降级为成功，也不通过重跑模型弥补缺失产物。
- 原始数据库内容和 MCP 子进程不接收无关服务凭据；传输失败不自动重试模型调用。

## 验证与范围

```bash
.venv/bin/f1ap-contract-verify --help
.venv/bin/python -m unittest discover -s tests -v
```

测试目录可能未被 Git 跟踪；没有测试文件或发现零个测试不等于通过业务验收。macOS 运行测试时可设置 `TMPDIR=/private/tmp`。本地、模拟、静态检查与真实服务验证应分开记录，历史测试数量不作为当前保证。

模型研究结果是无积分建议，不保证准确率，也不代表冻结 V1 契约下的正式 VALID/LIVE 预测。新闻 RAG 不在本次赛道背景检索范围内。

## 内部 RAG 检索层（默认关闭）

RAG 是现有预测图的内部中间层，不是独立问答产品：在 news 后、model 前按目标赛道与截止时间检索背景，保留 practice、MongoDB 查询及原有证据校验。不提供简报、匿名问答、额外 HTTP 服务或网页入口，不新增业务表，也不改变冻结 V1 或 V2 消息。

- 本地研究配置使用 `[rag]`，Nacos 配置使用 `[research.rag]`；`enabled=false` 为默认值。关闭时不要求索引或嵌入密钥，不初始化 Chroma。启用时 `bundle_path`、`runtime_path`、`index_version` 必填；Nacos 启动模式在 `[research.rag]` 中提供，本地配置模式在 `[rag]` 中提供，不自动推导。启用后的 query embedding 可能产生费用，配置开关不能替代当次授权。
- endpoint 使用 DashScope 原生文本嵌入接口，北京端点为 `https://dashscope.aliyuncs.com/api/v1/services/embeddings/text-embedding/text-embedding`，不是 OpenAI 兼容接口。密钥可放受控私有 Nacos 的 `[secrets].DASHSCOPE_API_KEY`（固定可选键），或沿用私有进程环境；Nacos 提供值时，校验成功后的安装步骤会覆盖同名环境值，不向 Chat／MCP 透传。此后续配置补丁的验证单独记录，不计入此前 150 项回归或旧归档快照。
- 任务只查询索引；构建使用任务外 CLI `f1ap-rag build`，纯离线核验使用 `f1ap-rag verify --bundle <目录>`。build 必须提供 `--source`、`--output`、`--aliases`、`--config`、`--authorize-embedding`、`--authorize-upload`。获准本地联调后已将 236 个摘要片段发送百炼并构建 `local-20261207-v1`；包在本机 `.omo/rag/bundles/`，不能直接给远端容器使用。
- `config/rag/circuit-aliases-2026.json` 由镜像显式复制。语料和完整版本包须经受控 staging／挂载另行分发，工作区 `docs/` 不随 Agent clone 分发；发布包与独占可写运行副本必须分离。
- 当前完整定向回归 152 项通过、19.398 秒、无 skip，包含 Nacos key 与年份 alias 修复；旧 150／31 项结果为历史快照。另有 OS 断网 2 项及冻结契约 194/194 匹配。真实 query embedding 的 20 条合成标注问题 top8 命中 20/20，不是独立人工语义审阅或预测准确率证明；首批嵌入 48 请求、60387 tokens 为历史汇总快照。用户将 Nacos RAG 改为 `true` 后，已完成一次阿布扎比本地真实十题预测：只读 MySQL 定义、真实 Mongo MCP、DeepSeek 1 次，10 题全 `PREDICTED`。历史 cutoff 早于语料导入，RAG 正确返回空，未提供证据；与锁定 run71 的 8/10 选项一致不是官方正确率，也不能证明 RAG 提升。未写 MySQL、未使用 RabbitMQ、未部署或 commit，Linux ARM 未验。原始资料未改写，但摘要片段已发送百炼。旧 ignored 测试归档不覆盖后续 Nacos／alias 补丁或真实预测；完整边界及证据见操作说明。

配置、CLI、回执、测试资产分发与回滚见 [RAG 操作说明](docs/rag.md)。该文档及本地证据的分发状态也须核对，不能只依赖工作区已有文件。

配套协议与接口见 [API 仓库](https://github.com/xiaob1n/f1ap-api) 的 `contracts/v2/README.md`。运行真实采集、模型请求、共享拓扑或部署前，应确认当次授权范围。
