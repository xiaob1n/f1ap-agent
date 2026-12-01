"""宿主固定计划的全车手练习观测摘要，不作模型调用或经验节奏排名。"""
import json
import re
import unicodedata
from dataclasses import replace
from datetime import UTC, datetime

from mcp import ClientSession

from f1ap_agent.runtime import Json, RuntimeFault, atomic_json, json_object

from .config import Config, Request
from .query import Query, _event_time


def _name(value: str) -> str:
    return ' '.join(''.join(c for c in unicodedata.normalize('NFKD', value)
                           if not unicodedata.combining(c)).casefold().split())


def _cursor(value: Json) -> tuple[str, int]:
    if isinstance(value, dict) and len(value) == 1:
        oid = value.get('$oid')
        if isinstance(oid, str) and re.fullmatch(r'[0-9a-fA-F]{24}', oid):
            return 'oid', int(oid, 16)
        number = value.get('$numberLong')
        if (isinstance(number, str) and len(number) <= 20
                and re.fullmatch(r'0|-?[1-9][0-9]*', number)):
            integer = int(number)
            if -(2 ** 63) <= integer < 2 ** 63:
                return 'long', integer
    raise RuntimeFault('PRACTICE_ROSTER_INCOMPLETE')


def _stints(rows: list[Json]) -> list[dict[str, Json]]:
    groups = {}
    for value in rows:
        row = json_object(value)
        if any(type(row.get(k)) is not int or row[k] < 1 for k in ('stint_number', 'lap_start')):
            continue
        key = (row['driver_number'], row['stint_number'], row['lap_start'])
        groups.setdefault(key, []).append(row)
    result = []
    for group in groups.values():
        row = {k: group[0][k] for k in ('driver_number', 'stint_number', 'lap_start')}
        for field in ('compound', 'tyre_age_at_start'):
            known = {item[field] for item in group if item.get(field) not in (None, 'UNKNOWN')}
            row[field] = next(iter(known)) if len(known) == 1 else None
        result.append(row)
    return sorted(result, key=lambda row: (row['lap_start'], row['stint_number']))


def _driver(driver: dict[str, Json], laps: dict[str, Json], stints: dict[str, Json],
            definition: dict[str, Json]) -> dict[str, Json]:
    rows = sorted(laps['documents'], key=lambda row: (row['lap_duration'], row['lap_number']))
    tyres = _stints(stints['documents'])
    def annotated(lap):
        result = {k: lap[k] for k in ('lap_number', 'date_start', 'lap_duration')}
        eligible = [s for s in tyres if s['lap_start'] <= lap['lap_number']]
        result.update({k: eligible[-1][k] if eligible else None
                       for k in ('compound', 'tyre_age_at_start')})
        return result
    samples = []
    for index, stint in enumerate(tyres):
        end = tyres[index + 1]['lap_start'] if index + 1 < len(tyres) else float('inf')
        observed = sorted([r for r in rows if stint['lap_start'] <= r['lap_number'] < end],
                          key=lambda row: row['lap_number'])
        if observed:
            samples.append({**stint, 'samples': [[r['lap_number'], r['lap_duration']] for r in observed[:8]],
                            'truncated': len(observed) > 8})
    options = []
    for question in definition.get('questions', []):
        for option in question.get('options', []):
            if (option.get('source_type') == 'DRIVER' and isinstance(option.get('label'), str)
                    and _name(option['label']) == _name(driver['full_name'])):
                options.append({'source_question_id': question['source_question_id'],
                                'option_key': option['option_key'], 'label': option['label']})
    return {**{k: driver[k] for k in ('driver_number', 'full_name', 'team_name')},
            **({'option_keys': options} if definition else {}),
            'best_lap': annotated(rows[0]) if rows else None,
            'fastest_three': [[row['lap_number'], row['lap_duration']] for row in rows[:3]],
            'timed_lap_count': len(rows),
            'sample_truncated': bool(laps['truncated'] or stints['truncated']),
            'duplicates_removed': laps['duplicates_removed'], 'conflicting_laps': laps['conflicting_laps'],
            'stint_samples': samples[:3], 'stint_samples_truncated': len(samples) > 3}


async def collect(request: Request, config: Config, session: ClientSession,
                  definition: dict[str, Json]) -> dict[str, Json]:
    sources: list[Json] = []

    async def find(query, arguments):
        name = f'practice-query-{len(sources) + 1:03d}.json'
        sources.append(name)
        receipt = {'arguments': arguments, 'outcome': 'UNKNOWN',
                   'observed_at': datetime.now(UTC).isoformat()}
        atomic_json(request.output / name, receipt)
        try:
            result = await query.execute(session, arguments)
        except Exception as error:
            reason = error.code if isinstance(error, RuntimeFault) else (
                'MCP_TIMEOUT' if isinstance(error, TimeoutError) else 'MCP_FIND_FAILED')
            atomic_json(request.output / name, {**receipt, 'outcome': 'FAILED', 'reason': reason})
            raise
        atomic_json(request.output / name, {**receipt, 'outcome': 'SUCCEEDED', 'result': result})
        return result

    query = Query(request, config)
    reference_result = await find(query, query.arguments({'collection': 'sessions'}))

    def valid_session(row):
        return (row.get('session_key') == request.session_key
                and type(row.get('meeting_key')) is int and type(row.get('year')) is int
                and isinstance(row.get('session_type'), str) and bool(row['session_type'].strip())
                and _event_time(row.get('date_start')) is not None
                and _event_time(row['date_start']) <= _event_time(request.cutoff))

    if (reference_result['truncated'] or len(reference_result['documents']) != 1
            or not valid_session(reference_result['documents'][0])):
        raise RuntimeFault('PRACTICE_REFERENCE_INCOMPLETE')
    reference = reference_result['documents'][0]
    sessions = [reference]
    if reference.get('session_type') == 'Practice':
        arguments = query.arguments({'collection': 'sessions'})
        arguments['filter'] = {'meeting_key': reference['meeting_key'], 'year': reference['year'],
                               'session_type': 'Practice', 'date_start': {
                                   '$type': 'date', '$lte': {'$date': request.cutoff}}}
        arguments['limit'] = min(4, config.row_limit)
        siblings = await find(query, arguments)
        rows = siblings['documents']
        if (siblings['truncated'] or len(rows) > 3
                or sum(r.get('session_key') == request.session_key for r in rows) != 1):
            raise RuntimeFault('PRACTICE_SESSIONS_INCOMPLETE')
        if any(type(r.get('session_key')) is not int or _event_time(r.get('date_start')) is None
               or r.get('meeting_key') != reference['meeting_key'] or r.get('year') != reference['year']
               or r.get('session_type') != 'Practice'
               or _event_time(r['date_start']) > _event_time(request.cutoff) for r in rows):
            raise RuntimeFault('PRACTICE_SESSIONS_INCOMPLETE')
        sibling_reference = next(r for r in rows if r['session_key'] == request.session_key)
        if sibling_reference != reference or len({r['session_key'] for r in rows}) != len(rows):
            raise RuntimeFault('PRACTICE_SESSIONS_INCOMPLETE')
        sessions = sorted([r for r in rows if _event_time(r['date_start']) <=
                           _event_time(reference['date_start'])],
                          key=lambda row: _event_time(row['date_start']))[-2:]
    documents = []
    reference_numbers = []
    for metadata in sessions:
        current = Query(replace(request, session_key=metadata['session_key']), config)
        by_number = {}
        last_id = None
        last_key = None
        raw_count = 0
        for page in range(1, 11):
            arguments = current.arguments({'collection': 'drivers'})
            arguments['projection']['_id'] = 1
            arguments['sort'] = {'_id': 1}
            if last_id is not None:
                # 表达式跨 BSON 类型比较，避免普通谓词类型分组隐藏异类游标。
                arguments['filter']['$expr'] = {'$gt': ['$_id', {'$literal': last_id}]}
            roster_result = await find(current, arguments)
            rows = roster_result['documents']
            if roster_result['applied_limits']:
                raise RuntimeFault('PRACTICE_ROSTER_INCOMPLETE')
            raw_count += len(rows)
            for row in rows:
                cursor = row.get('_id')
                current_key = _cursor(cursor)
                if last_key is not None and (current_key[0] != last_key[0]
                        or current_key[1] <= last_key[1]):
                    raise RuntimeFault('PRACTICE_ROSTER_INCOMPLETE')
                last_key = current_key
                last_id = cursor
                number = row.get('driver_number')
                if (type(number) is not int or number < 1
                        or row.get('session_key') != metadata['session_key']
                        or any(not isinstance(row.get(field), str) or not row[field].strip()
                               for field in ('full_name', 'team_name'))):
                    raise RuntimeFault('PRACTICE_ROSTER_INCOMPLETE')
                driver = {k: row[k] for k in ('session_key', 'driver_number', 'full_name', 'team_name')}
                if number in by_number and by_number[number] != driver:
                    raise RuntimeFault('PRACTICE_ROSTER_INCOMPLETE')
                by_number[number] = driver
            # 满页仅表示还有可能存在数据；必须读到无服务端截断的短页才确认结束。
            if len(rows) < arguments['limit']:
                break
        else:
            raise RuntimeFault('PRACTICE_ROSTER_INCOMPLETE')
        roster = list(by_number.values())
        numbers = [r.get('driver_number') for r in roster]
        if not roster:
            raise RuntimeFault('PRACTICE_ROSTER_INCOMPLETE')
        if metadata['session_key'] == request.session_key:
            reference_numbers = sorted(numbers)
        drivers = []
        for driver in sorted(roster, key=lambda row: row['driver_number']):
            results = []
            for collection in ('laps', 'stints'):
                args = current.arguments({'collection': collection, 'driver_number': driver['driver_number']})
                results.append(await find(current, args))
            drivers.append(_driver(driver, *results,
                           definition if metadata['session_key'] == request.session_key else {}))
        drivers.sort(key=lambda row: (row['best_lap'] is None,
                     row['best_lap']['lap_duration'] if row['best_lap'] else 0, row['driver_number']))
        documents.append({'session': metadata, 'drivers': drivers, 'coverage': {
            'roster_raw_count': raw_count, 'roster_pages': page,
            'roster_duplicates_removed': raw_count - len(roster),
            'roster_count': len(roster), 'drivers_with_timed_laps': sum(r['best_lap'] is not None for r in drivers),
            'drivers_without_timed_laps': sorted(r['driver_number'] for r in drivers if r['best_lap'] is None),
            'speed_evidence_available': any(r['best_lap'] is not None for r in drivers),
            'sample_truncated': any(r['sample_truncated'] for r in drivers)}})
    summary = {'documents': documents, 'driver_numbers': reference_numbers, 'source_queries': sources,
               'sample_only': True, 'historical_availability_guaranteed': False, 'limitations': [
                   '参考会话观测，不冒充目标分站；截止时间不保证历史可用性。',
                   '名单分页仅覆盖当前观测，不是事务或历史快照；分页期间来源记录可能变化。',
                   '有界计时圈样本；缺圈不等于慢，不保证圈有效性或已知燃油和引擎模式。',
                   '轮胎段按已观察起始圈匹配，混合时间类型排序非完整快照；样本非长距离节奏排名。',
                   '每段最多8圈、最多3段；UNKNOWN不覆盖已知值，轮胎字段冲突标为空。',
                   'speed_evidence_available=false时仅有身份观测，无计时圈不能作速度排名。']}
    if len(json.dumps(summary, ensure_ascii=False).encode()) > config.byte_limit:
        raise RuntimeFault('PRACTICE_SUMMARY_BYTE_LIMIT')
    atomic_json(request.output / 'practice-summary.json', summary)
    return summary
