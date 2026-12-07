"""固定数据库的有界只读工具；授权仅来自本请求的唯一查找。"""
import json
import os
from datetime import UTC, datetime
from contextlib import asynccontextmanager
from pathlib import Path

import httpx

from f1ap_agent.mongo_research.config import Config, Request
from f1ap_agent.mongo_research.query import FIELDS, Query, _event_time


def schema(name, properties, required):
    return {'type': 'function', 'function': {'name': name,
        'description': '只读有界样本；年份、地点和场次字段准确相等匹配。'
                       '不自动把前端分站当作查询目标；返回多个候选时，应结合用户已述的场次类型'
                       '（排位赛/正赛/冲刺赛/练习赛）补充 session_name 再次收窄，'
                       '直到唯一或确认仍无法唯一，才询问用户。',
        'parameters': {'type': 'object', 'additionalProperties': False,
                       'properties': properties, 'required': required}}}


TOOLS = [schema('look_up_sessions', {key: {'type': 'integer' if key == 'year' else 'string'}
          for key in ('year', 'circuit_short_name', 'country_name', 'session_name')}, ['year']),
         schema('query_data', {'session_key': {'type': 'integer'},
             'collection': {'type': 'string', 'enum': list(FIELDS)},
             **{key: {'type': 'integer'} for key in ('driver_number', 'lap_number', 'limit')}},
             ['session_key', 'collection']),
         {'type': 'function', 'function': {'name': 'look_up_rounds',
             'description': '按年份或关键词列出站内分站赛题，返回 round_id 与名称；用于定位分站。'
                            '名称通常为英文官方名（如 Abu Dhabi Grand Prix），中文分站名需先翻译为英文再检索。',
             'parameters': {'type': 'object', 'additionalProperties': False, 'properties': {
                 'year': {'type': 'integer'}, 'keyword': {'type': 'string'},
                 'limit': {'type': 'integer'}}, 'required': []}}},
         {'type': 'function', 'function': {'name': 'query_round_questions',
             'description': '读取指定分站的赛题定义：题干、选项与规则。round_id 必须来自 look_up_rounds。',
             'parameters': {'type': 'object', 'additionalProperties': False, 'properties': {
                 'round_id': {'type': 'integer'}, 'question_no': {'type': 'integer'}},
                 'required': ['round_id']}}}]


class Tools:
    def __init__(self, session=None, config=None, session_factory=None):
        self.session = session
        self.session_factory = session_factory
        self.config = config or Config(row_limit=50, byte_limit=16384, news_enabled=False)
        self.trusted = set()
        self.needs_clarification = False
        self.cutoff = datetime.now(UTC).isoformat()
        # 分站赛题来自 Java API 的聊天只读接口；缺少配置时工具返回错误而不影响其他工具。
        self.api_base = os.environ.get('F1AP_API_BASE_URL', 'http://127.0.0.1:8080').rstrip('/')
        self.api_token = os.environ.get('F1AP_CHAT_SERVICE_TOKEN', '')

    @asynccontextmanager
    async def connection(self):
        if self.session is not None:
            yield self.session
        else:
            async with self.session_factory() as session:
                yield session

    async def execute(self, name: str, value: object) -> dict:
        try:
            if self.needs_clarification:
                return {'error': 'CLARIFICATION_REQUIRED', 'clarification_required': True}
            if not isinstance(value, dict):
                raise ValueError()
            if name == 'look_up_sessions':
                async with self.connection() as session:
                    return await self.lookup(value, session)
            if name == 'look_up_rounds':
                return await self.rounds(value)
            if name == 'query_round_questions':
                return await self.questions(value)
            if name != 'query_data' or type(value.get('session_key')) is not int:
                raise ValueError()
            key = value['session_key']
            if key not in self.trusted:
                raise ValueError()
            query = Query(Request('', key, self.cutoff, Path('__unused_chat_output__')), self.config)
            async with self.connection() as session:
                result = await query.execute(session, query.arguments(
                    {k: v for k, v in value.items() if k != 'session_key'}))
            if any(row.get('session_key') != key for row in result['documents']):
                raise ValueError()
            return {'session_key': key, 'empty': not result['documents'], **result}
        except Exception:
            return {'error': 'QUERY_REJECTED', 'sample_only': True}

    async def lookup(self, value: dict, session) -> dict:
        allowed = {'year', 'circuit_short_name', 'country_name', 'session_name'}
        if set(value) - allowed or type(value.get('year')) is not int:
            raise ValueError()
        if not 1950 <= value['year'] <= datetime.now(UTC).year:
            raise ValueError()
        for key, item in value.items():
            if key != 'year' and (not isinstance(item, str) or not item.strip()
                                  or len(item.encode()) > 128):
                raise ValueError()
        arguments = {'connectionId': 'preconfigured', 'database': 'openf1-livetiming',
            'collection': 'sessions', 'filter': {**value,
                'date_start': {'$type': 'date', '$lte': {'$date': self.cutoff}}},
            'projection': {**{field: 1 for field in FIELDS['sessions'].split()}, '_id': 1},
            'limit': self.config.row_limit, 'responseBytesLimit': self.config.byte_limit,
            'sort': {'date_start': -1}}
        response = await session.call_tool('find', arguments)
        if response.isError:
            raise ValueError()
        raw = response.structuredContent
        rows = raw['documents']
        if not isinstance(rows, list) or len(rows) > self.config.row_limit:
            raise ValueError()
        if len(json.dumps(raw, ensure_ascii=False).encode()) > self.config.byte_limit:
            raise ValueError()
        documents = []
        for row in rows:
            document = {k: v for k, v in row.items() if k in FIELDS['sessions'].split()}
            key = row.get('session_key', row.get('_id'))
            if type(key) is not int or key <= 0:
                raise ValueError()
            if '_id' in row and row['_id'] != key:
                raise ValueError()
            if any(row.get(field) != item for field, item in value.items()):
                raise ValueError()
            if any(not isinstance(row.get(field), str) or not row[field].strip()
                   for field in ('country_name', 'circuit_short_name', 'session_name')):
                raise ValueError()
            date = _event_time(row.get('date_start'))
            if date is None or date > _event_time(self.cutoff) or date.year != value['year']:
                raise ValueError()
            document['session_key'] = key
            documents.append(document)
        truncated = bool(raw.get('appliedLimits')) or len(rows) >= self.config.row_limit
        unique = len(documents) == 1 and not truncated
        # 只有截断才硬性中断：多候选交给模型结合用户已述条件（如 session_name）再次收窄。
        # 未唯一登记前不会写入 trusted，query_data 仍拒绝未经唯一查找的键。
        if truncated:
            self.needs_clarification = True
        if unique:
            self.trusted.add(documents[0]['session_key'])
        return {'documents': documents, 'empty': not documents, 'truncated': truncated,
                'unique': unique, 'clarification_required': self.needs_clarification, 'sample_only': True}

    async def _api_get(self, path: str, params: dict) -> dict:
        if not self.api_token:
            raise ValueError()
        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.get(self.api_base + path, params=params,
                headers={'Authorization': 'Bearer ' + self.api_token})
        if response.status_code != 200:
            raise ValueError()
        data = response.json()
        if not isinstance(data, dict):
            raise ValueError()
        return data

    async def rounds(self, value: dict) -> dict:
        if set(value) - {'year', 'keyword', 'limit'}:
            raise ValueError()
        params = {}
        if 'year' in value:
            if type(value['year']) is not int or not 1950 <= value['year'] <= 2100:
                raise ValueError()
            params['year'] = value['year']
        if 'keyword' in value:
            keyword = value['keyword']
            if not isinstance(keyword, str) or not keyword.strip() or len(keyword.encode()) > 64:
                raise ValueError()
            params['keyword'] = keyword.strip()
        if 'limit' in value:
            if type(value['limit']) is not int or not 1 <= value['limit'] <= 50:
                raise ValueError()
            params['limit'] = value['limit']
        data = await self._api_get('/internal/v1/chat/rounds', params)
        rows = data.get('rounds')
        if not isinstance(rows, list):
            raise ValueError()
        return {'rounds': rows, 'sample_only': True}

    async def questions(self, value: dict) -> dict:
        if set(value) - {'round_id', 'question_no'}:
            raise ValueError()
        key = value.get('round_id')
        if type(key) is not int or key <= 0:
            raise ValueError()
        params = {}
        if 'question_no' in value:
            if type(value['question_no']) is not int or not 1 <= value['question_no'] <= 10:
                raise ValueError()
            params['question_no'] = value['question_no']
        data = await self._api_get(f'/internal/v1/chat/rounds/{key}/questions', params)
        items = data.get('questions')
        if not isinstance(items, list):
            raise ValueError()
        return {'round_id': data.get('round_id'), 'display_name': data.get('display_name'),
                'deadline_at': data.get('deadline_at'), 'questions': items, 'sample_only': True}
