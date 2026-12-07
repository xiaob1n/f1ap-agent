"""独立流式模型客户端，不重试、不保存推理或正文。"""
import json
import os

import httpx

from .tools import TOOLS
from .engine import LimitReached


class Model:
    async def stream(self, messages: list[dict]):
        finish = None
        has_content = False
        has_tools = False
        async with httpx.AsyncClient(timeout=120) as client:
            async with client.stream('POST', 'https://api.deepseek.com/chat/completions',
                headers={'Authorization': 'Bearer ' + os.environ['DEEPSEEK_API_KEY']},
                json={'model': 'deepseek-flash', 'thinking': {'type': 'disabled'},
                      'parallel_tool_calls': False, 'messages': messages, 'tools': TOOLS,
                      'stream': True, 'max_tokens': 4096}) as response:
                response.raise_for_status()
                async for line in response.aiter_lines():
                    if not line.startswith('data:'):
                        continue
                    payload = line[5:].strip()
                    if payload == '[DONE]':
                        if finish not in ('stop', 'tool_calls'):
                            raise ValueError('INCOMPLETE_STREAM')
                        return
                    raw = json.loads(payload)
                    choices = raw.get('choices')
                    if not isinstance(choices, list) or len(choices) != 1 or choices[0].get('index') != 0 or finish is not None:
                        raise ValueError('INVALID_CHOICE')
                    for choice in choices:
                        if choice.get('finish_reason') == 'length':
                            raise LimitReached()
                        delta = choice.get('delta', {})
                        has_content = has_content or bool(delta.get('content'))
                        has_tools = has_tools or bool(delta.get('tool_calls'))
                        reason = choice.get('finish_reason')
                        if reason is not None:
                            if reason not in ('stop', 'tool_calls') or (reason == 'tool_calls') != has_tools or not (has_content or has_tools):
                                raise ValueError('INVALID_FINISH')
                            finish = reason
                        # 只提取公开回答和工具调用，推理字段不进入图状态。
                        yield {k: delta[k] for k in ('content', 'tool_calls') if k in delta}
                raise ValueError('INCOMPLETE_STREAM')
