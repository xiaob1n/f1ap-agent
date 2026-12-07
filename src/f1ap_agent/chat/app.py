"""内部 ASGI 接口。占用由响应外层 finally 释放，覆盖首帧前断开。"""
import asyncio
import hmac
import json
import re
import uuid

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from .engine import LimitReached, run


def canonical(value):
    return isinstance(value, str) and str(uuid.UUID(value)) == value


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError()
        result[key] = value
    return result


def validate(raw):
    if not isinstance(raw, dict) or set(raw) != {'request_id', 'messages'}:
        raise ValueError()
    if not canonical(raw['request_id']):
        raise ValueError()
    messages = raw['messages']
    if not isinstance(messages, list) or not 1 <= len(messages) <= 40 or len(messages) % 2 != 1:
        raise ValueError()
    total = 0
    for index, message in enumerate(messages):
        if not isinstance(message, dict) or set(message) != {'role', 'content'}:
            raise ValueError()
        content = message['content']
        if message['role'] != ('user' if index % 2 == 0 else 'assistant'):
            raise ValueError()
        if not isinstance(content, str) or not content.strip() or len(content.encode()) > 8192:
            raise ValueError()
        total += len(content.encode())
    if total > 65536:
        raise ValueError()
    messages = list(messages)
    truncated = False
    while len(messages) > 16 or total > 32768:
        total -= sum(len(item['content'].encode()) for item in messages[:2])
        messages = messages[2:]
        truncated = True
    return raw['request_id'], messages, truncated


class Active:
    def __init__(self, user, request_id):
        self.user = user
        self.request_id = request_id
        self.cancelled = asyncio.Event()


class Stream(Response):
    def __init__(self, active, messages, truncated, owner):
        super().__init__(media_type='text/event-stream', headers={'Cache-Control': 'no-store'})
        self.raw_headers = [(k, v) for k, v in self.raw_headers if k != b'content-length']
        self.active, self.messages, self.truncated, self.owner = active, messages, truncated, owner

    async def __call__(self, scope, receive, send):
        active = self.active
        tasks = []
        async def emit(name, data):
            body = ('event: ' + name + '\ndata: ' + json.dumps(data, ensure_ascii=False,
                    separators=(',', ':')) + '\n\n').encode()
            await send({'type': 'http.response.body', 'body': body, 'more_body': True})

        async def generate():
            async with self.owner.tool_factory() as tools:
                await run(self.messages, self.owner.model, tools, emit)

        async def disconnected():
            while True:
                if (await receive())['type'] == 'http.disconnect':
                    return

        try:
            await send({'type': 'http.response.start', 'status': 200, 'headers': self.raw_headers})
            await emit('meta', {'request_id': active.request_id, 'context_truncated': self.truncated})
            code = None
            if active.cancelled.is_set():
                code = 'CHAT_CANCELLED'
            else:
                generation = asyncio.create_task(generate())
                cancellation = asyncio.create_task(active.cancelled.wait())
                disconnect = asyncio.create_task(disconnected())
                tasks = [generation, cancellation, disconnect]
                finished, _ = await asyncio.wait(tasks, timeout=self.owner.deadline,
                                               return_when=asyncio.FIRST_COMPLETED)
                if disconnect in finished:
                    return
                if cancellation in finished:
                    code = 'CHAT_CANCELLED'
                elif generation not in finished:
                    code = 'CHAT_TIMEOUT'
                else:
                    try:
                        generation.result()
                    except LimitReached:
                        code = 'CHAT_LIMIT_REACHED'
                    except Exception:
                        code = 'CHAT_UPSTREAM_ERROR'
            # 在终止事件前停止生成，避免错误之后又追加正文。
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if code:
                await emit('error', {'request_id': active.request_id, 'code': code,
                                     'message': '生成已停止，请稍后重试'})
            else:
                await emit('done', {'request_id': active.request_id})
            await send({'type': 'http.response.body', 'body': b'', 'more_body': False})
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self.owner.users.pop(active.user, None)
            self.owner.requests.pop(active.request_id, None)


def create_app(token: str, model, tool_factory, deadline: float = 120) -> Starlette:
    class Owner:
        pass
    owner = Owner()
    owner.users, owner.requests = {}, {}
    owner.model, owner.tool_factory, owner.deadline = model, tool_factory, deadline

    def user(request):
        for key in ('authorization', 'x-f1ap-user-id'):
            if len(request.headers.getlist(key)) != 1:
                return None
        authorization = request.headers.get('authorization', '')
        identity = request.headers.get('x-f1ap-user-id', '')
        if not token or not hmac.compare_digest(authorization.encode(), ('Bearer ' + token).encode()):
            return None
        return identity if re.fullmatch('[1-9][0-9]*', identity) else None

    async def stream(request: Request):
        identity = user(request)
        if identity is None:
            return JSONResponse({'error': 'CHAT_UNAVAILABLE'}, status_code=401)
        try:
            if request.url.query or request.headers.getlist('content-type') != ['application/json']:
                raise ValueError()
            body = bytearray()
            async for chunk in request.stream():
                if len(body) + len(chunk) > 98304:
                    raise ValueError()
                body.extend(chunk)
            request_id, messages, truncated = validate(json.loads(body.decode('utf-8'), object_pairs_hook=unique_object))
        except (ValueError, TypeError, KeyError, UnicodeError):
            return JSONResponse({'error': 'CHAT_INVALID_REQUEST'}, status_code=400)
        if identity in owner.users or request_id in owner.requests:
            return JSONResponse({'error': 'CHAT_BUSY'}, status_code=409)
        active = Active(identity, request_id)
        owner.users[identity] = owner.requests[request_id] = active
        return Stream(active, messages, truncated, owner)

    async def cancel(request: Request):
        identity = user(request)
        if identity is None:
            return JSONResponse({'error': 'CHAT_UNAVAILABLE'}, status_code=401)
        try:
            request_id = request.path_params['request_id']
            if request.url.query or not canonical(request_id):
                raise ValueError()
            async for chunk in request.stream():
                if chunk:
                    raise ValueError()
        except (ValueError, TypeError):
            return JSONResponse({'error': 'CHAT_INVALID_REQUEST'}, status_code=400)
        active = owner.requests.get(request_id)
        if active is not None and active.user != identity:
            return JSONResponse({'error': 'CHAT_NOT_FOUND'}, status_code=404)
        if active:
            active.cancelled.set()
        return Response(status_code=204)

    async def health(request: Request):
        async for chunk in request.stream():
            if chunk:
                return JSONResponse({'error': 'CHAT_INVALID_REQUEST'}, status_code=400)
        return JSONResponse({'status': 'UP'})

    app = Starlette(routes=[Route('/healthz', health, methods=['GET']),
        Route('/internal/v1/chat/stream', stream, methods=['POST']),
        Route('/internal/v1/chat/{request_id}/cancel', cancel, methods=['POST'])])
    app.state.chat = owner
    return app
