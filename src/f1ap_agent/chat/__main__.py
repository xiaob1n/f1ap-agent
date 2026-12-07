"""独立环境变量配置；固定单 worker，不读取 Nacos。"""
import argparse
import os
from contextlib import asynccontextmanager

import uvicorn

from f1ap_agent.mongo_research.config import Config
from f1ap_agent.mongo_research.mcp_session import connect
from .app import create_app
from .model import Model
from .tools import Tools


@asynccontextmanager
async def session_factory():
    config = Config(row_limit=50, byte_limit=16384, news_enabled=False)
    with open(os.devnull, 'w') as errors:
        async with connect(config, errors) as session:
            yield session


@asynccontextmanager
async def tool_factory():
    yield Tools(session_factory=session_factory)


def main():
    parser = argparse.ArgumentParser(description='仅内存单进程聊天；不支持多 worker/多实例')
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=8091)
    args = parser.parse_args()
    if not all(os.environ.get(key) for key in
               ('F1AP_CHAT_SERVICE_TOKEN', 'DEEPSEEK_API_KEY', 'MDB_MCP_CONNECTION_STRING')):
        parser.exit(2, 'CHAT_UNAVAILABLE: 缺少必需环境变量\n')
    for key in ('LANGCHAIN_TRACING_V2', 'LANGSMITH_TRACING', 'LANGCHAIN_TRACING'):
        os.environ[key] = 'false'
    app = create_app(os.environ['F1AP_CHAT_SERVICE_TOKEN'], Model(), tool_factory)
    uvicorn.run(app, host=args.host, port=args.port, workers=1, access_log=False, log_level='critical')


if __name__ == '__main__':
    main()
