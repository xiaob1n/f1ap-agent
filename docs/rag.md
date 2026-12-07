# 内部 RAG 检索层：操作、分发与回滚

## 范围与运行边界

RAG 为现有预测研究提供赛道、轮胎和策略背景，不是独立用户产品。研究图为 `prepare → practice → news → rag_retrieve → model`，保留 `model ↔ query → validate`。本轮不交付简报、匿名问答、API、业务表或前端入口；既有登录 Chat 保持独立，不打开 RAG 目录。

实现位于 `src/f1ap_agent/rag/`，接入位于 `src/f1ap_agent/mongo_research/`。固定五主题检索合并向量与关键词排名，二者共用赛道、赛季和可用时间候选池；最多返回 8 个片段，另受配置字节上限约束。缺目标、映射失败、缺索引或无合格片段时记录 skip/empty 并继续原图；嵌入不可用时可返回明确标记的关键词降级结果。取消、任务总超时和程序错误不能伪装为普通资料缺失。

只有成功、非空的片段登记为证据；RAG 不替代 Mongo 非空要求或 practice 必引规则。`rag-retrieval.json` 记录检索状态、来源、`model_context_bytes` 与 `evidence_ids`，`rag-evidence.json` 保留来源行号与证据映射。V2 消息仍只携带既有整数证据编号，来源追溯留在 Agent 回执，不表示 API 已展示来源目录。

## 配置与生命周期

本地研究使用 `[rag]`，Nacos 使用 `[research.rag]`，均严格校验字段；参考 [配置示例](../config/mongo-research.example.toml)。默认 `enabled=false`，关闭时不初始化索引、不要求目录或密钥，也不发嵌入请求。

| 字段 | 实现约束／默认值 |
| --- | --- |
| `bundle_path` | 完整发布包；启用时必填 |
| `runtime_path` | MQ 单进程独占可写副本；不得与发布包相同或互相嵌套 |
| `index_version` | 启用时必填，与 manifest 一致 |
| `model` / `dimension` | `text-embedding-v4` / `1024` |
| `api_region` / `endpoint` | 地域和端点须匹配严格校验；启用时显式提供 endpoint |
| `api_key_env` | 固定 `DASHSCOPE_API_KEY`；读取进程环境，可由私有 Nacos 安装步骤注入 |
| `top_k` / `max_chunks` | 每分支 3 / 总数 8 |
| `context_byte_limit` / `timeout_seconds` | 18000 字节 / 15 秒；研究图还受既有输入和总任务边界约束 |

启用时 `bundle_path`、`runtime_path`、`index_version` 必填，不自动推导，也没有新增根目录配置。Nacos 启动模式在 `[research.rag]` 中提供；独立本地研究使用 `[rag]`，不要求同时配置 Nacos。路径必须是 Agent 所在运行环境可访问的位置，不能把工作站路径当成容器路径。关闭时不要求这三个值。

endpoint 使用 DashScope 原生同步文本嵌入协议，不是 OpenAI 兼容接口。北京端点为 `https://dashscope.aliyuncs.com/api/v1/services/embeddings/text-embedding/text-embedding`；匹配地域的 workspace endpoint 也受实现白名单校验。启用时必须显式设置 endpoint，不能把配置类的缺省值当成已经核实的部署配置。

现有 Agent Nacos 的 `[secrets]` 允许固定可选键 `DASHSCOPE_API_KEY`。可将实际值保存在受控私有 Nacos，不写入仓库示例、文档、argv 或日志；它必须是非空且不含 NUL 的字符串。原有 7 个必填 secret 保持不变，未开放任意键透传。整个配置校验成功后，`Startup.install()` 将 secret 安装到进程环境；Nacos 指定值会覆盖同名环境值，与现有 secret 安装机制一致。省略此键时仍可使用已有私有环境值。`Startup.secrets` 不参与 repr，不将嵌入密钥传给 Chat/MCP。

Nacos 配置在启动时读取；变更后须在获准窗口重启，不支持热切索引。获准联调已读取用户修正后的真实 Nacos，密钥存在且两正式入口配置检查通过；随后用户将 `research.rag.enabled` 改为 `true`，实施者重新加载确认配置有效、索引路径／版本及密钥存在。实施者没有修改远端配置；配置开启不代表已运行完整预测。

MQ 持有 `IndexManager`，任务只查询，不构建或增删索引。打开前校验发布包完整性与模型身份，然后使用有文件锁的运行副本；数据库内部日志变化不等于源包污染。停止时须等在用查询与清理结束再关闭句柄、切版，禁止构建进程、Chat 或另一 MQ 进程共用该运行目录。

## 任务外 CLI

在 Agent 仓库根安装锁定依赖后，离线核对入口：

```bash
.venv/bin/f1ap-rag --help
.venv/bin/f1ap-rag verify --bundle /受控staging/完整版本包
```

verify 不访问 Nacos 或模型，会在临时数据库副本中检查包，不要求修改发布包。必须先有真实存在的完整包；这里的路径是占位值，不表示已有可用制品。

build 参数为 `--source <staged语料目录> --output <不存在的新版本目录> --aliases <alias文件> --config <专用TOML> --authorize-embedding --authorize-upload`。专用 TOML **只能包含 `[rag]` 表**，不能直接传整个研究或 Nacos 配置。输出不得覆盖输入、冻结契约、锁文件、原资料或运行目录；残缺候选包不能当发布包。

build 会把摘要片段送往云端嵌入服务，两个授权参数只是程序门槛，不是用户授权。后续用户允许付费及本地联调，已实际将 236 个摘要片段发送百炼并构建本地版本包；不能再将其描述为“未上传语料”。调用结果未知时保留 intent，不自动重放。

完整包包含 `manifest.json`、`COMPLETE.json`、`sources/`、`chunks.jsonl`、`circuit-aliases.json`、`chroma/` 及构建／嵌入回执；不能只分发 `chroma/`。

## 语料、时间与质量限制

初始范围为工作区 23 篇主文档与 2 篇补充资料，不将该目录假定为 Agent clone 的一部分。原文不改写，也不自动抓官网。没有可信历史可用性见证时，以实际导入 UTC 时刻作为可用时间；历史 cutoff 早于导入时刻返回零结果是正常时间隔离，不能倒签或人为推迟 cutoff。

[最终只读语料记录](rag-evidence/local-20261207/final-corpus.log) 得到 25 篇、236 个片段，元数据覆盖 100%，重复切片指纹一致。[来源覆盖记录](rag-evidence/local-20261207/corpus-coverage.json) 列出缺少逐段绑定来源的 19 个片段，并确认全部被 eligible 过滤拒绝；其余片段仍须经过时间和目标过滤。正文字符长度最小 31、中位 115、最大 215，低于计划约 300–600 字目标：当前保留段落来源／类型／时间边界，没有为凑长度合并。此为本地初值偏差，需后续获授权质量评估，不是已证明的最优切片。

20 条标注样例记录实际 chunk ID、来源行号及支持摘录，见 `tests/fixtures/rag/retrieval-v1.jsonl`。原 [离线标注核对](rag-evidence/local-20261207/retrieval-evaluation.json) 只验证支持关系，不测语义检索。后续 [真实 query embedding 评估](rag-evidence/real-smoke-20261207T053613Z/quality/top8-evaluation.json) 为 20/20 top8 命中、`top8_hit_rate=1.0`，20 请求、2280 tokens，全部 success，在这个集合上达到原 ≥90% 目标。问题为合成标注样例，不是独立人工语义审阅；不能外推一般检索质量或预测准确率提升。

## 分发：源码、测试与索引分别处理

- 核心 alias 位于 `config/rag/`，Dockerfile 显式复制；语料和版本包经受控 mounted staging 另行提供，不塞进默认镜像。
- 保持现有 `.gitignore`；不因测试被忽略就认定它们已随源码交付。**本地白名单归档已生成并逐项读回核对哈希**，未解压覆盖、未上传或生产分发；测试、证据和归档仍是被忽略的本地资产。
- 由交付者在 Agent 仓库根建立专用空 staging 目录，只逐文件复制经审核的测试、合成 fixture 和脱敏证据；**不要递归打包 tests、docs 或工作区**。审核 fixture 的来源摘录分发权利，不包含 25 篇原摘要、真实索引、`.env`、私有配置或凭据。

白名单覆盖下节命令中的 14 个测试模块、其辅助依赖 `tests/test_practice_summary.py`、`tests/fixtures/rag/retrieval-v1.jsonl`，以及逐项审核的脱敏精选日志、代码／语料身份清单和 `VERIFY.txt`；不能用通配符隐式纳入其他文件。完整重放标注核对及 150 项套件仍需另行受控暂存相邻 API 的冻结契约／匹配 lock 和工作区 `docs/rag/circuits/2026`。测试归档不包含 25 篇原文、真实索引或私密配置，不是独立自足的干净克隆测试包。

| 本地产物 | 核对信息 |
| --- | --- |
| [rag-local-tests-20261207.tar.gz](rag-evidence/local-20261207/rag-local-tests-20261207.tar.gz) | 26 个文件，104821 字节 |
| [归档 SHA-256](rag-evidence/local-20261207/rag-local-tests-20261207.tar.gz.sha256) | `61c6b2efa8159d88145e1eb40d9598e456a3054019e341d673c8a3cb9856e071` |
| [CONTENTS.json](rag-evidence/local-20261207/CONTENTS.json) | 逐文件哈希；实施者已从 tar 逐项读回比对通过 |
| [code-identity.json](rag-evidence/local-20261207/code-identity.json) | 19 个生产／配置／锁文件 SHA、Python 平台和依赖身份；不含 README，避免自引用 |

后续重制归档时，在已审核 staging 中保持相对仓库路径，生成逐文件哈希清单，并保留 `VERIFY.txt`（源码版本／哈希、Python 与锁文件身份、实际命令、退出码、无 skip／零发现的说明）。可在该 staging 目录执行以下标准归档操作；这是重制示例，不是本次打包命令的执行日志：

```bash
tar --exclude='.env*' --exclude='*secret*' --exclude='*credential*' \
  --exclude='environment_info*' --exclude='__pycache__' --exclude='*.pyc' \
  -czf ../rag-local-tests-20261207.tar.gz .
shasum -a 256 ../rag-local-tests-20261207.tar.gz > ../rag-local-tests-20261207.tar.gz.sha256
tar -tzf ../rag-local-tests-20261207.tar.gz
```

排除规则只是补充，不替代白名单与内容审核；测试文件本身也可能携带敏感值。记录归档及 SHA 文件的实际受控交付位置。接收者先校验外层 SHA，再在隔离位置解包、核对内部清单及源码身份，审阅后才运行定向离线测试。没有归档、清单和 SHA 就不能宣称测试可跨 clone 复现；本说明本身也须随交付显式保留。

## 验证现状与回滚

**当前完整定向回归**：年份 alias 修复后，按下文同一 14 模块完整命令执行，LOCAL_TEST 152 项、19.398 秒、无 skip、退出码 0，包含新增两个 Nacos key 测试及 alias 断言，见 [最终 alias 后回归](rag-evidence/real-prediction-20261207T054929Z/final-local-tests-after-alias.log)。37 项是 RAG 子集；以下 150 项及 31 项结果为各自阶段历史快照，不作为当前完整计数。文档核验未重跑测试。

**后续 Nacos 密钥配置补丁**：支持上述固定可选 secret 的改动发生在以下 150 项回归与测试归档生成之后。补丁定向回归为 LOCAL_TEST，31 项、11.480 秒、无 skip、退出码 0，见 [Nacos 密钥补丁日志](rag-evidence/nacos-key-20261207/local-tests.log)。覆盖旧配置兼容、固定 key 注入、repr 脱敏、非法值拒绝、校验失败不部分修改环境及 Chat／MCP 隔离。实施者在 Agent 仓库执行的准确命令为：

```bash
TMPDIR=/private/var/folders/tk/bg9p9_7903s472pgns813v1h0000gn/T/opencode .venv/bin/python -m unittest tests.test_nacos tests.test_rag_graph tests.test_container -v
```

此前 150 项日志、`code-identity.json` 和归档只证明当时快照，不覆盖这次 nacos.py／测试变更；旧归档及日志保留原样，不将它们冒充当前补丁的代码身份或验证证据。此次 31 项回归本身未访问真实 Nacos；后续真实联调范围另列如下，ARM 尚未验证。

本地已有 [uv lock 日志](rag-evidence/local-20261207/uv-lock.log)、[uv sync 日志](rag-evidence/local-20261207/uv-sync.log)，记录锁定安装 Chroma 1.5.9；执行者报告 Python 3.12.14、macOS ARM64、两命令及最终 `uv lock --check` 退出码 0，既有包版本没有变化。新增必要传递依赖包含 onnxruntime、huggingface-hub、tokenizers；安装它们不表示任务使用本地模型。代码显式传入向量并关闭默认嵌入函数，下面的 OS 断网测试核对了受测路径无需默认模型下载。该环境没有 Docker CLI，Linux ARM 镜像安装、持久化与重启尚未验证。

以下为实施者已执行并留存日志的命令，工作目录为 Agent 仓库；文档核验没有重新执行测试。**LOCAL_TEST 定向回归**退出码 0，150 项、18.085 秒、无 skip，见 [最终回归日志](rag-evidence/local-20261207/final-local-tests.log)：

```bash
TMPDIR=/private/var/folders/tk/bg9p9_7903s472pgns813v1h0000gn/T/opencode .venv/bin/python -m unittest tests.test_rag_ingest tests.test_rag_retrieval tests.test_rag_graph tests.test_mongo_research tests.test_research_evidence tests.test_practice_graph tests.test_news_research tests.test_news_cancellation tests.test_nacos tests.test_unscored_mq tests.test_v2_task_runtime tests.test_chat tests.test_container tests.test_daemon_reconnect -v
```

其中 RAG 新增测试为 9 项 ingest、20 项 retrieval、8 项 graph，共 37 项。图测试覆盖真实本地 Chroma 包构建（mock 向量）→检索→宿主证据登记→预测题 1 的模型替身输出，并让两个独立事件循环中的任务共用 `IndexManager`，不只是替换 retrieval 返回值。这不是付费嵌入或真实预测验收。

**OS 级断网验证**退出码 0、2 项，见 [网络隔离日志](rag-evidence/local-20261207/network-isolation.log)。在 macOS 禁止出站网络下执行真实 Chroma 构建、重开、查询及 CLI 路径，嵌入仍为 TEST_FIXTURE 替身，不只是 socket mock：

```bash
/usr/bin/sandbox-exec -p '(version 1)(allow default)(deny network-outbound)' /usr/bin/env TMPDIR=/private/var/folders/tk/bg9p9_7903s472pgns813v1h0000gn/T/opencode .venv/bin/python -m unittest tests.test_rag_retrieval.IndexTests.test_verify_reopen_exclusive_identity_and_loops tests.test_rag_retrieval.IndexTests.test_real_cli_offline_and_authorization -v
```

**OFFLINE_STATIC 冻结契约核对**退出码 0，194/194 fixture 匹配，冻结目录与唯一 lock 无差异，见 [契约日志](rag-evidence/local-20261207/contract-verify.log)：

```bash
.venv/bin/f1ap-contract-verify --contracts ../f1ap-api/contracts/v1 --lock contracts.lock.json --report docs/rag-evidence/local-20261207/contract-report.json --roundtrip-out docs/rag-evidence/local-20261207/contract-roundtrip
```

完整 25 篇只读复核命令与输出见 [final-corpus.log](rag-evidence/local-20261207/final-corpus.log)。以上为本地定向验证，不是所有仓库测试、真实服务联调、≥90% 检索质量或目标镜像验收。

### 获准付费的本地 REAL_SERVICE 联调

批次为 `real-smoke-20261207T053613Z`，证据为本地 ignored 资产，不在旧测试归档内：

- **配置**：首次 `NACOS_CONFIG_INVALID` 原因为 `api_key_env` 不是固定键且 secrets 缺 key；用户修正后，`f1ap-agent-mq --check-config` 与 `python -m f1ap_agent.mongo_research --check-config` 均输出 `NACOS_CONFIG_VALID`、退出码 0。检查只访问 Nacos，不连接 MQ／Mongo 或调用模型。见 [入口日志](rag-evidence/real-smoke-20261207T053613Z/entry-check-config.log)。
- **真实嵌入／构建**：北京 DashScope 原生端点、v4 模型，单个合成 query 返回 1024 维有限向量、14 tokens，见 [最小嵌入回执](rag-evidence/real-smoke-20261207T053613Z/embedding-smoke.json)。随后 236 个摘要片段实际发送云端，构建 `local-20261207-v1`（236 chunks、57 文件）；完整包离线 verify 退出码 0，验证前后身份哈希不变。语料指纹保持 `9ef95e50439d85ca8bb97bf8fd7a2eab7b778d5cb607cbe3510c82899dc8eaa6`。
- **真实检索**：[摘要回执](rag-evidence/real-smoke-20261207T053613Z/retrieval-real-smoke.json) 显示巴林大奖赛映射 Sepang，9 候选入选 5 条，全部为该赛道历史参考，16293 字节低于 18000；早 cutoff 为 empty、0 候选、无新增嵌入，未知目标 skip、无调用。不链接或另行归档含来源正文的检索回执。
- **图接入**：[图联调摘要](rag-evidence/real-smoke-20261207T053613Z/graph/graph-smoke.json) 使用真实 RAG 与替身 Mongo／DeepSeek，登记 5 个 RAG 证据（2–6）、`model_context_bytes=7444`、输出 10 题。没有连接真实 Mongo 或调用 DeepSeek，不是完整真实预测。
- **首批用量**：[汇总快照](rag-evidence/real-smoke-20261207T053613Z/embedding-usage.json) 共 48 次嵌入请求成功、60387 tokens，无 failed／unknown；包含上述 20 条评估的 20 请求／2280 tokens，不重复相加，不推算价格。此数为随后阿布扎比检索前的统计，不冒充后续累计用量。
- **后续阿布扎比检索**：用户启用 Nacos RAG 后，真实 query embedding 检索“阿布扎比大奖赛”映射 `yas-marina`，8 候选、6 入选、17446 字节，全部同站，包含轮胎策略、预测使用提示、历史资料边界和赛道特性，见 [阿布扎比检索摘要](rag-evidence/real-smoke-20261207T053613Z/abu-dhabi/summary.json)。不链接含来源正文的 retrieval.json。这只是背景检索，不是阿布扎比十题答案。

真实包位于 Agent 本机 `.omo/rag/bundles/local-20261207-v1`，运行副本位于 `.omo/rag/runtime/local-20261207-v1`，均为本地 ignored 目录，不适用于远端容器。用户已将 Nacos RAG 改为 `true` 且加载有效；随后完成下述一次真实十题预测。Linux ARM 和独立人工语义质量审阅仍未完成。真实发送片段不等于已解决公开转载／发布权利。

### 阿布扎比一次本地真实十题预测

证据批次 `real-prediction-20261207T054929Z`，见 [脱敏最终说明](rag-evidence/real-prediction-20261207T054929Z/FINAL.md) 与 [最终预测摘要](rag-evidence/real-prediction-20261207T054929Z/prediction-summary-managed.json)。不链接真实题面、模型正文或 practice 查询明细。

- 用户授权后从 MySQL 只读导出 `round_id=3`、`2026 Abu Dhabi Grand Prix`、版本 1、`LOCKED` 的十题定义，经 `ANSWERS_V2` 校验；参照锁定 `run_id=71`，参考会话 `11431`，cutoff 为 `2026-12-05T13:30:00Z`，已验证 deadline 为当日 `14:00:00Z`。未写 MySQL 或修改定义。
- 真实 Mongo MCP 使用本地 `.omo` 安装的 `mongodb-mcp-server@3.3.0`，未更改源码依赖；真实 DeepSeek 调用 1 次，输入 28148／输出 1851 tokens，10 题全为 `PREDICTED`。未使用 RabbitMQ，也未部署或 commit。
- 最终 `run-managed` 使用 `IndexManager`：RAG `empty/no_eligible_chunks`、`yas-marina`、0 候选，236 个片段全被时间过滤。语料 12 月 7 日导入，晚于有效 cutoff 及 12 月 5 日 14:00 截止，是正确时间隔离，不是索引故障。没有 RAG 证据，模型只引用 practice `evidence_id=1`。先前缺 manager 的 `run-unmanaged-diagnostic` 所记 `index_unavailable` 仅为诊断，不能当最终结果。
- 与锁定 run71 比较，8/10 题选项完全一致；832 本次 Nico Hulkenberg（`4:111`），锁定 Gabriel Bortoleto（`4:11051`）；833 本次 19（`6:6`），锁定 18（`6:5`）。该轮 `f1_official_result` 无行，不能称为官方正确率。当前 cutoff 下检索出的 6 个背景片段没有回灌本次历史截止预测，不能声称 RAG 提升该场。
- 真实目标名称的年份前缀曾导致 alias 不匹配；修复仅剥离与目标 season 相同的数字前缀，`2026 Abu Dhabi Grand Prix` 可映射，错误年份不映射。`tests.test_rag_ingest tests.test_rag_retrieval tests.test_rag_graph` 定向 37 项、退出码 0，见 [alias 修复回归日志](rag-evidence/real-prediction-20261207T054929Z/rag-regression.log)。旧归档及代码身份清单早于此修复，保留历史快照，不代表最新源码。

这是赛后按历史 cutoff 过滤的一次本地真实预测，不是当时运行记录的可重放保证，也不是 MQ／API 写入链路验收。

停用时将实际使用配置源的 RAG `enabled=false`，在获准窗口停止接新任务、排空在途后重启 MQ，恢复不使用背景检索的预测链。若重启同容器入口，还会影响现有 Chat，须遵守联合停止边界。不要删历史回执，不自动补跑结果未知的模型调用。

切回旧索引须保留其完整发布包及匹配配置／依赖，确认没有目录使用者后切换到独立运行副本并重启；不得热替换或原地覆盖运行集合。本轮没有部署，无需执行线上回滚、DDL 或共享拓扑操作。真实服务、付费调用、上传、部署和 commit/push 均需另获当次授权。
