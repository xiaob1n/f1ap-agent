# ARM64 Agent：现有 MQ 拓扑、MongoDB MCP 与真实模型研究。
# uv清单已核验包含linux/arm64；固定摘要避免标签漂移。
FROM node:22-bookworm-slim AS node-runtime
FROM ghcr.io/astral-sh/uv:0.9.5-python3.12-bookworm-slim@sha256:f4a1d5fb780441a485a8e3f88b30344ab858ed8acde3cc35f1ef59516b253ec8

# 与 Python 阶段使用同一 Debian 系列，Node 为 MCP 子进程运行依赖。
COPY --from=node-runtime /usr/local/bin/node /usr/local/bin/node
COPY --from=node-runtime /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/npm
RUN node /usr/local/lib/node_modules/npm/bin/npm-cli.js install \
    --prefix /opt/mongodb-mcp --omit=dev --no-audit --no-fund mongodb-mcp-server@3.3.0

# 时区固定 UTC；契约目录与唯一权威锁（f1ap-agent/contracts.lock.json）成对指向 /app；
# 禁止 uv 下载其他解释器，镜像内仅使用自带 Python 3.12。
ENV TZ=UTC \
    F1AP_CONTRACTS_DIR=/app/contracts/v1 \
    F1AP_CONTRACTS_LOCK=/app/contracts.lock.json \
    UV_PYTHON_DOWNLOADS=never \
    UV_PYTHON=/usr/local/bin/python3 \
    PATH=/opt/mongodb-mcp/node_modules/.bin:$PATH

WORKDIR /app

# 仅复制锁定文件、干净源树与暂存进上下文的只读契约；
# uv sync --frozen --no-dev 按目标平台标记安装锁定依赖；
# Chroma 仅由 MQ 按开关加载，不含默认模型权重、语料、答案或运行索引。
COPY pyproject.toml uv.lock contracts.lock.json ./
COPY src/ src/
COPY config/hourly-prediction.docker.toml /app/config/hourly-prediction.toml
COPY config/rag/ /app/config/rag/
COPY contracts/v1/ /app/contracts/v1/

RUN uv sync --frozen --no-dev

# 非 root 运行身份（10001:10001）；/data/runtime 与 /data/output 仅 Agent 独占可写。
RUN groupadd --gid 10001 app \
    && useradd --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin app \
    && mkdir -p /data/runtime /data/output \
    && chown -R 10001:10001 /data/runtime /data/output
USER 10001:10001

# 联合探针：MQ 订阅就绪及本机 Chat 存活，不调用模型或外部服务。
HEALTHCHECK --start-period=30s CMD [".venv/bin/python","-m","f1ap_agent.container","--healthcheck"]

# 常驻守护入口：复用既有 runtime 卷幂等启动（--ensure-runtime），
# 绝不声明 MQ 拓扑（--existing-topology）；先写 output/ 再 ACK。
ENTRYPOINT [".venv/bin/python","-m","f1ap_agent.container"]
CMD ["--runtime-dir","/data/runtime","--output","/data/output"]
