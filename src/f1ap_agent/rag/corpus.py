"""确定性本地 Markdown 导入，不读取远程来源。

alias schema: {version: 1, seasons: {"2026": {circuits: [
{circuit_id, path, calendar_status, aliases: [事件或显式赛道名称]}]}}, sources: [URL]}。
测试可用同一 schema 的 1–2 篇 TEST_FIXTURE 清单；清单即严格输入边界。
"""

from datetime import datetime
import hashlib
import json
from pathlib import Path
import re
from urllib.parse import urlsplit

from f1ap_agent.contracts.verifier import parse


def _hash(value: str | bytes) -> str:
    return hashlib.sha256(value.encode("utf-8") if isinstance(value, str) else value).hexdigest()


def _utc(value: str) -> datetime:
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|\+00:00)", value):
        raise ValueError("需要精确 UTC 时间")
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def load_aliases(path: Path) -> dict:
    aliases = parse(path.read_bytes())
    if not isinstance(aliases, dict) or set(aliases) != {"version", "seasons", "sources"} or type(aliases['version']) is not int or aliases["version"] != 1:
        raise ValueError("非法 alias schema")
    if not isinstance(aliases['sources'], list) or not aliases['sources'] or not all(
        isinstance(url, str) and urlsplit(url).scheme == 'https' and urlsplit(url).hostname
        and not urlsplit(url).username and not urlsplit(url).password
        for url in aliases['sources']
    ) or not isinstance(aliases['seasons'], dict) or not aliases['seasons']:
        raise ValueError('非法 alias 来源或赛季')
    for season, data in aliases["seasons"].items():
        if not isinstance(season, str) or not re.fullmatch(r"\d{4}", season) or not isinstance(data, dict) or set(data) != {"circuits"} or not isinstance(data['circuits'], list) or not data['circuits']:
            raise ValueError("非法 alias 赛季")
        ids, paths = set(), set()
        for item in data["circuits"]:
            if not isinstance(item, dict) or set(item) != {"circuit_id", "path", "calendar_status", "aliases"}:
                raise ValueError("非法赛道元数据")
            if not all(isinstance(item[key], str) for key in ('circuit_id', 'path', 'calendar_status')) or not re.fullmatch(r'[a-z0-9]+(?:-[a-z0-9]+)*', item['circuit_id']) or not re.fullmatch(r'(?:original-calendar/)?[a-z0-9]+(?:-[a-z0-9]+)*\.md', item['path']):
                raise ValueError('非法赛道身份或路径')
            path_value = Path(item["path"])
            if path_value.is_absolute() or ".." in path_value.parts or path_value.suffix != ".md" or path_value.name == "README.md":
                raise ValueError("非法语料路径")
            if item["circuit_id"] in ids or item["path"] in paths or not item["circuit_id"]:
                raise ValueError("重复赛道身份")
            if item["calendar_status"] not in ("active_2026", "original_calendar_only") or not isinstance(item["aliases"], list) or not all(isinstance(a, str) and a.strip() for a in item["aliases"]):
                raise ValueError("非法赛道别名")
            ids.add(item["circuit_id"])
            paths.add(item["path"])
    return aliases


def resolve_target(aliases: dict, target: dict | None) -> str | None:
    if not isinstance(target, dict) or type(target.get("season_year")) is not int or not isinstance(target.get("event_name"), str):
        return None
    circuits = aliases["seasons"].get(str(target["season_year"]), {}).get("circuits", [])
    name = target["event_name"].strip().casefold()
    # 真实任务的事件名可能带当季年份前缀（如 “2026 Abu Dhabi Grand Prix”）；
    # 只剥离与 target 赛季相同的数字前缀，避免跨年事件被错误归一化。
    prefix = str(target["season_year"]) + " "
    if name.startswith(prefix):
        name = name[len(prefix):].strip()
    matches = {c["circuit_id"] for c in circuits if name in {a.strip().casefold() for a in c["aliases"]}}
    return next(iter(matches)) if len(matches) == 1 else None


def _source(line: str, observed_at: str) -> dict:
    match = re.match(r"- \[(S\d+)\]", line)
    urls = re.findall(r"https://[^\s)）]+", line)
    if not match or not urls:
        raise ValueError("来源缺少编号或 URL")
    dates = {}
    for label, field in ((r"发布(?:／更新)?", "published_at"), ("更新", "modified_at"), ("访问", "accessed_at")):
        found = re.search(r"(?:^|[；;])" + label + r"[：:]([^；;。]+)", line)
        dates[field] = found.group(1).strip() if found else None
    available_at = observed_at
    for field in ('published_at', 'modified_at'):
        date_match = re.match(r'\d{4}-\d\d-\d\d', dates[field] or '')
        if date_match and datetime.fromisoformat(date_match.group()).date() > _utc(observed_at).date():
            available_at = None
    return {"source_id": match.group(1), "urls": urls, **dates, "timezone_basis": "unknown", "first_observed_at": dates["accessed_at"], "version_first_observed_at": observed_at, "available_at": available_at, "citation": line}


def _parts(text: str) -> list[str]:
    if len(text) <= 600:
        return [text]
    sentences = re.findall(r"[^。！？!?]+[。！？!?]?(?:\[S\d+\])*|[。！？!?]", text)
    result, current = [], ""
    for sentence in sentences:
        while len(sentence) > 600:
            if current:
                result.append(current)
                current = ""
            result.append(sentence[:600])
            sentence = sentence[600:]
        if len(current) + len(sentence) > 600:
            result.append(current)
            current = ""
        current += sentence
    if current:
        result.append(current)
    return result


def load_corpus(source: Path, aliases: dict, observed_at: str) -> list[dict]:
    _utc(observed_at)
    entries = [(int(year), c) for year, data in aliases["seasons"].items() for c in data["circuits"]]
    expected = {c["path"] for _, c in entries}
    actual = {p.relative_to(source).as_posix() for p in source.rglob("*.md") if p.name != "README.md"}
    if actual != expected:
        raise ValueError("语料与固定清单不一致")
    chunks = []
    for year, entry in sorted(entries, key=lambda pair: pair[1]["path"]):
        path = source / entry["path"]
        if path.is_symlink() or source.resolve() not in path.resolve().parents:
            raise ValueError("语料路径逃逸")
        raw = path.read_bytes()
        lines = raw.decode("utf-8").splitlines()
        if not lines or lines[0] != "---" or "---" not in lines[1:]:
            raise ValueError("缺少语料元数据")
        end = lines.index("---", 1)
        pairs = [line.split(':', 1) for line in lines[1:end] if ':' in line]
        if len(pairs) != end - 1 or len({pair[0] for pair in pairs}) != len(pairs):
            raise ValueError('重复或非法语料元数据')
        metadata = dict(pairs)
        metadata = {k: v.strip().strip("'\"") for k, v in metadata.items()}
        if set(metadata) != {"season", "circuit_id", "calendar_status", "as_of", "rag_status"} or metadata["season"] != str(year) or metadata["circuit_id"] != entry["circuit_id"] or metadata["calendar_status"] != entry["calendar_status"] or not metadata["as_of"] or not metadata["rag_status"]:
            raise ValueError("语料元数据不匹配或缺失")
        if metadata['rag_status'] not in ('research_only_pending_rights_review', 'TEST_FIXTURE') or not re.fullmatch(r'\d{4}-\d\d-\d\d', metadata['as_of']):
            raise ValueError('非法资料状态或日期')
        datetime.fromisoformat(metadata['as_of'])
        sources = {}
        for line in lines[end + 1:]:
            if re.match(r"- \[S\d+\]", line):
                item = _source(line, observed_at)
                if item["source_id"] in sources:
                    raise ValueError("重复来源编号")
                sources[item["source_id"]] = item
        if not sources:
            raise ValueError("缺少来源目录")
        headings, paragraph, start = [], [], 0

        def emit(stop: int) -> None:
            if not paragraph:
                return
            body = "\n".join(paragraph)
            refs = sorted(set(re.findall(r"\[(S\d+)\]", body)))
            if any(ref not in sources for ref in refs):
                raise ValueError("引用未登记来源")
            bound = [sources[ref] for ref in refs]
            # 无逐段引用不借整篇来源背书；多来源段落保守标记混合。
            kind = "mixed_unknown"
            if len(refs) == 1:
                if "赛后" in body:
                    kind = "post_race"
                elif "赛前" in body:
                    kind = "pre_race"
                elif "练习" in body or "周五" in body:
                    kind = "practice"
                elif "历史" in " / ".join(headings) or "2025" in body:
                    kind = "historical_background"
            for part_number, part in enumerate(_parts(body)):
                digest = _hash(part)
                identity = json.dumps([year, entry["path"], headings, start, stop, part_number, digest], ensure_ascii=False)
                chunks.append({"document_id": f"{year}/{entry['circuit_id']}", "chunk_id": _hash(identity), "content_hash": digest, "season_year": year, "applicable_seasons": [year], "circuit_id": entry["circuit_id"], "section_path": list(headings), "source_urls": sorted({url for s in bound for url in s["urls"]}), "source_published_at": [s["published_at"] for s in bound], "source_modified_at": [s["modified_at"] for s in bound], "source_first_observed_at": [s["first_observed_at"] for s in bound], "content_version_first_observed_at": observed_at, "collected_at": observed_at, "available_at": observed_at if bound else None, "availability_basis": "summary_version_first_observed" if bound else "unknown", "information_type": kind, "historical_reference": True, "line_start": start, "line_end": stop, "source_snapshot_hash": _hash(raw), "source_path": entry["path"], "sources": bound, "body": part, "text": " / ".join(headings) + "\n" + part + "\n出处：" + "\n".join(s["citation"] for s in bound)})

        for index in range(end + 1, len(lines)):
            line = lines[index]
            heading = re.match(r"^(#{1,6})\s+(.+)$", line)
            if heading or not line.strip():
                emit(index)
                paragraph = []
                if heading:
                    if heading.group(2) == "来源":
                        break
                    level = len(heading.group(1))
                    headings = headings[:level - 1] + [heading.group(2)]
            else:
                if not paragraph:
                    start = index + 1
                paragraph.append(line)
        else:
            emit(len(lines))
    return chunks


def corpus_fingerprint(chunks: list[dict]) -> str:
    return _hash(json.dumps(sorted((c["chunk_id"], c["content_hash"], c["source_snapshot_hash"]) for c in chunks), separators=(",", ":")))


def eligible(chunk: dict, circuit_id: str, season_year: int, cutoff: str) -> bool:
    limit = _utc(cutoff)
    if chunk.get("circuit_id") != circuit_id or type(season_year) is not int or season_year not in chunk.get("applicable_seasons", []) or chunk.get("season_year") != season_year:
        return False
    if not chunk.get("available_at") or chunk.get("availability_basis") == "unknown" or not chunk.get("historical_reference"):
        return False
    dependencies = [chunk["available_at"], chunk.get("content_version_first_observed_at")]
    sources = chunk.get("sources", [])
    if not sources:
        return False
    dependencies.extend(s.get("available_at") for s in sources)
    try:
        return all(value and _utc(value) <= limit for value in dependencies)
    except (TypeError, ValueError):
        return False
