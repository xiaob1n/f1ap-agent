# 独立聊天服务

本服务为 Java API 提供内部聊天流与取消接口，Chat 与 MQ 为独立子进程。消息、工具结果与模型完整输入输出不落盘，Chat 自身不使用研究任务的 runtime/output，不触发正式预测或写业务数据库。同容器部署形态尚未上线；既有独立 Chat 曾局部真实验证，完整用户验收仍待完成。

## 安装、配置与启动

使用 Python `>=3.12,<3.13`，在 Agent 仓库安装锁定依赖：

```bash
uv sync --frozen --no-dev
.venv/bin/python -m f1ap_agent.chat --help
```

`--help` 可离线运行，不校验必需环境变量；当前有 `LangChainPendingDeprecationWarning`，帮助命令仍可正常退出。入口定义见 `src/f1ap_agent/chat/__main__.py` 与 `pyproject.toml`。

实际启动前须取得当次真实服务连接、付费模型调用授权，并通过私有环境注入下列三键。不要将实值写入命令行、文档、Git 或日志。

| 环境变量 | 用途 |
|---|---|
| `F1AP_CHAT_SERVICE_TOKEN` | 与 Java 一致的专用聊天服务令牌，不复用 `F1AP_INTERNAL_WRITE_TOKEN` |
| `DEEPSEEK_API_KEY` | 聊天模型认证 |
| `MDB_MCP_CONNECTION_STRING` | 只读 MongoDB 数据连接 |
| `F1AP_API_BASE_URL` | 可选，访问 Java 分站赛题只读接口的基址，默认 `http://127.0.0.1:8080`；容器内应为 `http://f1ap-api:8080` |

服务不读取 Nacos，不自动加载 `.env`；启动时缺任一键即以退出码 2 拒绝启动。调用工具还需要 `mongodb-mcp-server` 在 `PATH` 中可用。MCP 只在实际执行工具时连接，每次工具执行独立建立并关闭连接，不在服务启动时预连。

完成配置和授权后，启动命令为：

```bash
.venv/bin/python -m f1ap_agent.chat
# 安装后的等价入口
.venv/bin/f1ap-agent-chat
```

以上是操作说明，本轮未执行真实启动。默认监听 `127.0.0.1:8091`，参数仅 `--host`、`--port`；无多 worker 参数。默认保持本机访问，由 Java 对外提供用户鉴权。

**必须部署为单聊天实例、单进程。** 同账号互斥和请求归属登记均在该进程内存中；不得通过多 worker 或多实例扩容而仍声称具备全局互斥。扩容需另行设计协调机制。这里规定部署前提，不表示已核实线上运行形态。

## 内部接口与执行边界

- `POST /internal/v1/chat/stream`：接受 `request_id` 与 `messages`，返回 `meta`、`status`、`delta` 和终止事件 `done` 或 `error`。
- `POST /internal/v1/chat/{request_id}/cancel`：无请求体；自己的活动或已不存在请求返回 `204`，别人的活动请求返回 `404`。
- 两个接口均要求专用 `Authorization: Bearer` 令牌及 Java 从已验证 JWT 提取的 `X-F1AP-User-Id`。Python 不自行验证浏览器 JWT，也不接受浏览器直连身份声明。
- 请求体不超过 98304 字节；消息 1..40 条，严格用户开始、交替、用户结束。每条非空内容不超过 8192 UTF-8 字节，总内容不超过 65536 字节；不接受额外字段或客户端系统/工具角色。
- 送入模型前裁掉最旧完整问答对，保留末条用户消息，使上下文不超过 16 条、内容不超过 32768 UTF-8 字节；通过 `meta.context_truncated` 提示。
- 每请求最多 120 秒、6 轮模型、8 次工具调用、32768 UTF-8 字节公开回复。另有图内消息与工具参数大小限制，达到上限安全终止，不自动重试。
- 同用户同时只允许一次生成；正常结束、失败、取消或连接断开均清理执行占用。断开或取消只保证尽力终止，不保证已调用不计费。

代码分工：`app.py` 负责认证、校验、流与占用；`engine.py` 负责有界模型—工具图；`model.py` 负责专用流式模型调用与终止校验；`tools.py` 负责定位授权和受控只读查询。模型公开文本与工具调用分开处理，推理字段不进入图状态或 SSE；工具原始 JSON 不直接透传浏览器。

## 场次与数据约束

`look_up_sessions` 固定查询 `openf1-livetiming.sessions`，按 `year` 及可选 `circuit_short_name`、`country_name`、`session_name` 准确匹配，不接受任意查询表达式。请求创建时以当前 UTC 时间设定 cutoff；这不是历史可用性快照。

仅唯一、未截断且通过字段、日期与身份核验的查找结果才能登记为本请求的可信 `session_key`。返回多个候选时不再硬性中断：模型可结合用户已述的场次类型（如排位赛→`Qualifying`）补充 `session_name` 再次收窄，直至唯一；只有截断或最终仍无法唯一确定时才由宿主提示用户澄清。模型不能凭猜测登记未经唯一查找的键。空查找同样由宿主提示确认条件。

`query_data` 仅使用本次已登记的键，并复用研究查询的集合、字段、筛选、行数和字节约束；默认结果上限 50 行、16384 字节。返回行实际 `session_key` 必须与授权键一致，而不是仅贴标签。跨场对比须逐场唯一定位并保留各自归属。结果只是有界样本，空、错误与截断都不能当作完整事实。

分站赛题（题干、选项与规则）来自 Java API 的聊天只读接口 `GET /internal/v1/chat/rounds` 与 `GET /internal/v1/chat/rounds/{id}/questions`，由聊天服务已有的 `F1AP_CHAT_SERVICE_TOKEN` 鉴权（`/internal/v1/chat/**` 子树额外接受聊天令牌，内部写令牌仍可访问全部内部接口）。工具 `look_up_rounds` 先按年份或关键词定位 `round_id`，`query_round_questions` 再读取该站十题；这两条只读路径不返回预测结果、不写业务库，也不把内部写令牌放进聊天容器。缺少 `F1AP_API_BASE_URL` 或令牌时工具安全报错，不影响其他工具。

## 停用、容器与隐私

1. 先在 Java 端关闭 `f1ap.chat.enabled`，重启 API 使配置生效，阻止新聊天请求。
2. 同容器形态须停止整个 Agent，影响 MQ 与 Chat；不能单独停止 Chat 并期待 MQ 继续，supervisor 会按失败停止另一子进程。手工独立运行时才可仅停止该聊天进程。在途调用可能已发生费用，不自动重试。
3. 不需要清理聊天 runtime 或历史库：服务没有聊天持久化目录。不要据此删除 MQ 或研究目录。

`GET /healthz` 返回 `{"status":"UP"}`，仅为无需服务令牌的进程存活检查，不连接模型或 MongoDB，不表示聊天依赖可用。

旧独立部署模板已删除，新模板为 API 仓库 `deploy/agent-chat.compose.yml`，叠加仓内 `deploy/compose.yml`。仅调整 `f1ap-agent` 与 `f1ap-api`，不新增 Chat/scheduler 服务或发布端口。Agent 沿用基础镜像与 MQ 卷，加入 `init: true`、45 秒停止宽限、私有 `chat.env` 三键、网络别名 `agent` 与联合健康探针；API 加入私有 `chat-api.env` 专用令牌，基址为 `http://agent:8091`。私有文件权限应为 600，不提交凭据。

新的镜像 exec 默认入口为 `.venv/bin/python -m f1ap_agent.container`，配合 `init: true`，缺少三项 Chat 凭据退出 2，不退回只跑 MQ。启动参数为 `--runtime-dir /data/runtime --output /data/output`；联合探针为 `.venv/bin/python -m f1ap_agent.container --healthcheck --runtime-dir /data/runtime`。探针先检查 MQ 本地就绪状态，再访问回环 Chat `/healthz`，不调用模型/Mongo。

supervisor 启动两个独立进程：MQ 固定使用 `--shutdown-timeout 30`，不从 Nacos 覆盖；Chat 监听 `0.0.0.0:8091`。任何非预期子退出（含 0）均停止另一进程，父进程失败；不内部自动重启。外部 `SIGTERM`/`SIGINT` 先发送给子进程 leader，保留 MQ 排空期间在途后代；等待最多 40 秒后清理进程组并回收，Compose 留 45 秒。请求停止时允许子进程正常退出或以对应信号退出；超时或异常退出不算成功。容器 restart 策略及既有 runtime 恢复语义不变，不保证已调用不计费。

Chat 仅获基础 OS 环境、三凭据及关闭 tracing 的固定值，不继承 Nacos；MQ 环境移除聊天服务令牌。scheduler 必须显式保持原独立调度入口；人工显式 MQ 入口 `python -m f1ap_agent.messaging` 仍保留，不另设第二套默认部署。

同容器共享文件系统与 UID，**不是安全隔离**；Chat 自身不写 runtime，不等于无法访问 MQ 卷。须保持单实例；停止或重启 Agent 同时影响 MQ 与 Chat，不能沿用“停止独立聊天不影响 MQ”的旧操作假设。

仓内服务名与线上 `api`/`agent`/`scheduler` 不同，不能直接拿 tracked base 覆盖线上。迁移须保留现有 `auth.env`、OCI 挂载、MQ 卷、调度 runtime 与 scheduler 独立入口。先备份准确镜像和私有配置，阻挡聊天入口，停止旧 Chat 并确认无在途后才启动新 Chat，验证双健康后再开放；不得让两个内存互斥实例同时对外。回滚也须先停止新实例再恢复旧实例，不删除 secret/runtime。本轮仅本地改造，线上仍为旧独立 Chat，切换与 MQ 重启须再次授权。

聊天入口关闭访问日志及 tracing，MCP 子进程错误输出丢弃；连接子进程只传必要环境，不传模型密钥或聊天令牌。该实现边界与离线隐私用例不等于已验证所有外部服务的日志策略。

## 验证与已知限制

本轮同容器改造的最终离线证据为工作区 `docs/chat-evidence/cohost-agent-tests.log`：34 项（12 supervisor + 20 Chat + 2 daemon）通过，退出码 0；随后仅补强测试并重跑 12 项 supervisor，退出码 0，不与旧开发批次累加。本机真实子进程及 Uvicorn 健康/信号测试没有连接真实 MQ 或模型。编排只有 Bun 的限定范围静态结构断言，本机无 Docker，未执行 Docker Compose 实际合并、镜像构建或容器运行验收。当前线上版本未变，本轮未提交、推送或发布。

此前初版离线聊天定向测试 19 项通过，覆盖定位门控、返回行归属、工具约束、模型分片与终止、互斥取消、上下文裁剪及无正文落盘/tracing；当前同容器主证据为上述 20 Chat + 12 supervisor + 2 daemon。此前锁一致性与 CLI 帮助检查通过；帮助及聊天测试日志含上述 pending-deprecation 警告。

新增 `tests/test_chat.py` 等测试被本仓 `.gitignore` 忽略，属于本地资产，不随干净克隆分发；没有本地文件时不能以零测试代替通过。本轮未修改忽略策略，也未重复执行测试。最终命令、日志和跨仓验收结论以工作区验证报告为准；完整浏览器—Java—Python—真实模型/Mongo 链路仍需后续当次授权。
