"""单容器双独立进程；不重启子进程，由容器平台统一重启。"""
import argparse
import asyncio
import http.client
import json
import os
import signal
import sys
from pathlib import Path

from f1ap_agent.messaging.health import check_health

CHAT_KEYS = ('F1AP_CHAT_SERVICE_TOKEN', 'DEEPSEEK_API_KEY', 'MDB_MCP_CONNECTION_STRING')
# 聊天服务访问 Java 只读分站接口的基址；缺省时工具会安全报错，不阻断启动。
CHAT_OPTIONAL = ('F1AP_API_BASE_URL',)
OS_KEYS = ('PATH', 'HOME', 'TMPDIR', 'LANG', 'LC_ALL', 'TZ', 'PYTHONPATH',
           'PYTHONUNBUFFERED', 'SSL_CERT_FILE', 'SSL_CERT_DIR')


def environments(source: dict[str, str]) -> tuple[dict[str, str], dict[str, str]]:
    if not all(source.get(key) for key in CHAT_KEYS):
        raise ValueError('CHAT_CONFIG_MISSING')
    mq = {key: value for key, value in source.items() if key != 'F1AP_CHAT_SERVICE_TOKEN'}
    chat = {key: source[key] for key in (*OS_KEYS, *CHAT_KEYS, *CHAT_OPTIONAL) if key in source}
    chat.update({key: 'false' for key in
                 ('LANGSMITH_TRACING', 'LANGCHAIN_TRACING', 'LANGCHAIN_TRACING_V2')})
    return mq, chat


def commands(runtime: Path, output: Path) -> list[list[str]]:
    return [[sys.executable, '-m', 'f1ap_agent.messaging', '--run', '--daemon',
             '--ensure-runtime', '--existing-topology', '--runtime-dir', str(runtime),
             '--output', str(output), '--shutdown-timeout', '30'],
            [sys.executable, '-m', 'f1ap_agent.chat', '--host', '0.0.0.0', '--port', '8091']]


def signal_group(process: asyncio.subprocess.Process, signum: int) -> None:
    try:
        os.killpg(process.pid, signum)
    except ProcessLookupError:
        pass


async def supervise(child_commands: list[list[str]], child_envs: list[dict[str, str]],
                    shutdown_timeout: float = 40, stop: asyncio.Event | None = None) -> int:
    loop = asyncio.get_running_loop()
    stop = stop if stop is not None else asyncio.Event()
    requested_signal = signal.SIGTERM
    processes = []
    waits = []
    installed = []
    failed = False

    def shutdown(signum):
        nonlocal requested_signal
        requested_signal = signum
        stop.set()

    try:
        for signum in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(signum, shutdown, signum)
            installed.append(signum)
        for command, env in zip(child_commands, child_envs, strict=True):
            if stop.is_set():
                break
            # 启动不因信号取消，确保取得 PID 后统一清理进程组。
            process = await asyncio.create_subprocess_exec(*command, env=env, start_new_session=True)
            processes.append(process)
            waits.append(asyncio.create_task(process.wait()))
            if any(task.done() for task in waits):
                failed = True
                break
        if processes and not stop.is_set() and not failed:
            stopping = asyncio.create_task(stop.wait())
            try:
                done, _ = await asyncio.wait([*waits, stopping], return_when=asyncio.FIRST_COMPLETED)
                failed = any(task in done for task in waits)
            finally:
                stopping.cancel()
                await asyncio.gather(stopping, return_exceptions=True)
    except (OSError, ValueError):
        failed = True
    finally:
        for process in processes:
            try:
                # 先通知 leader，保留 MQ 排空期间的 MCP 在途子进程。
                process.send_signal(requested_signal)
            except ProcessLookupError:
                pass
        if waits:
            _, pending = await asyncio.wait(waits, timeout=shutdown_timeout)
            if pending:
                failed = True
            # 即使直接子进程已退出，也清理其同组 MCP 等后代。
            for process in processes:
                signal_group(process, signal.SIGKILL)
            await asyncio.gather(*waits)
            allowed = {0, -requested_signal} if stop.is_set() else {0}
            if any(process.returncode not in allowed for process in processes):
                failed = True
        for signum in installed:
            loop.remove_signal_handler(signum)
    return int(failed)


def health(runtime: Path) -> int:
    if check_health(runtime / '.agent-health.json', True):
        return 1
    connection = http.client.HTTPConnection('127.0.0.1', 8091, timeout=3)
    try:
        connection.request('GET', '/healthz')
        response = connection.getresponse()
        body = response.read(1025)
        return int(response.status != 200 or len(body) > 1024 or json.loads(body) != {'status': 'UP'})
    except (OSError, ValueError, http.client.HTTPException):
        return 1
    finally:
        connection.close()


def main() -> int:
    parser = argparse.ArgumentParser(description='MQ 与 Chat 单容器独立进程；scheduler 保持独立')
    parser.add_argument('--runtime-dir', type=Path, default=Path('/data/runtime'))
    parser.add_argument('--output', type=Path, default=Path('/data/output'))
    parser.add_argument('--healthcheck', action='store_true')
    args = parser.parse_args()
    if args.healthcheck:
        return health(args.runtime_dir)
    try:
        envs = environments(dict(os.environ))
    except ValueError:
        print('CHAT_CONFIG_MISSING', file=sys.stderr)
        return 2
    return asyncio.run(supervise(commands(args.runtime_dir, args.output), list(envs)))


if __name__ == '__main__':
    sys.exit(main())
