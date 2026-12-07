"""固定数据库的有界只读工具；授权仅来自本请求的唯一查找。"""
import json
from datetime import UTC, datetime
from contextlib import asynccontextmanager
from pathlib import Path

from f1ap_agent.mongo_research.config import Config, Request
from f1ap_agent.mongo_research.query import FIELDS, Query, _event_time


def schema(name, properties, required):
    return {'type': 'function', 'function': {'name': name,
        'description': '只读有界样本；年份、地点和场次字段准确相等匹配。'
                       '不自动把前端分站当作查询目标；歧义场次必须询问用户，不可自行选择。',
        'parameters': {'type': 'object', 'additionalProperties': False,
                       'properties': properties, 'required': required}}}


TOOLS = [schema('look_up_sessions', {key: {'type': 'integer' if key == 'year' else 'string'}
          for key in ('year', 'circuit_short_name', 'country_name', 'session_name')}, ['year']),
         schema('query_data', {'session_key': {'type': 'integer'},
             'collection': {'type': 'string', 'enum': list(FIELDS)},
             **{key: {'type': 'integer'} for key in ('driver_number', 'lap_number', 'limit')}},
             ['session_key', 'collection'])]


class Tools:
    def __init__(self, session=None, config=None, session_factory=None):
        self.session = session
        self.session_factory = session_factory
        self.config = config or Config(row_limit=50, byte_limit=16384, news_enabled=False)
        self.trusted = set()
        self.needs_clarification = False
        self.cutoff = datetime.now(UTC).isoformat()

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
        if truncated or len(documents) > 1:
            self.needs_clarification = True
        if unique:
            self.trusted.add(documents[0]['session_key'])
        return {'documents': documents, 'empty': not documents, 'truncated': truncated,
                'unique': unique, 'clarification_required': self.needs_clarification, 'sample_only': True}
