"""固定五主题检索；关键词与向量共享同一个合格候选池。"""

from dataclasses import dataclass
from datetime import datetime
import json
from pathlib import Path
import re

from f1ap_agent.runtime import atomic_json
from .corpus import eligible, resolve_target
from .embedding import embed, EmbeddingUnavailable
from .index import IndexUnavailable


@dataclass
class RetrievalResult:
    chunks: list[dict]
    receipt: dict


def _time(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


async def retrieve(config, manager, *, target_event: dict | None, cutoff: str, output: Path,
                   questions: list[str], deadline_at: str | None = None,
                   deadline_verified: bool = False) -> RetrievalResult:
    effective = min((cutoff, deadline_at), key=_time) if deadline_verified and deadline_at else cutoff
    receipt = {"status": "skip", "reason": None, "target": target_event, "circuit_id": None,
               "cutoff": effective, "index_version": config.index_version, "candidate_count": 0,
               "selected_ids": [], "context_bytes": 0, "truncated": False}

    def finish(chunks, status, reason):
        receipt.update(status=status, reason=reason, selected_ids=[c["chunk_id"] for c in chunks])
        atomic_json(output / "rag-retrieval.json", receipt)
        return RetrievalResult(chunks, receipt)

    if not config.enabled:
        return finish([], "skip", "disabled")
    if not target_event:
        return finish([], "skip", "missing_target")
    if manager is None:
        return finish([], "skip", "index_unavailable")
    try:
        await manager.ensure_open()
    except IndexUnavailable:
        return finish([], "skip", "index_unavailable")
    circuit = resolve_target(manager.aliases, target_event)
    receipt["circuit_id"] = circuit
    if circuit is None:
        return finish([], "skip", "unresolved_target")
    candidates = {c["chunk_id"]: c for c in manager.chunks if eligible(c, circuit, target_event["season_year"], effective)}
    receipt["total_chunks"] = len(manager.chunks)
    receipt["candidate_count"] = len(candidates)
    receipt["filtered_count"] = len(manager.chunks) - len(candidates)
    if not candidates:
        return finish([], "empty", "no_eligible_chunks")
    themes = ["赛道表面", "负荷与暖胎", "磨耗与热衰减", "干地策略", "条件与历史"]
    question = " ".join(q[:300] for q in questions[:10])[:1500]
    queries = [f"{circuit} {theme} {question}" for theme in themes]
    rankings = []
    degraded = False
    try:
        vectors = await embed(queries, "query", output, config)
        rankings.extend(await manager.query(vectors, set(candidates), config.top_k))
    except EmbeddingUnavailable:
        degraded = True
    except IndexUnavailable:
        return finish([], "skip", "index_unavailable")
    for query in queries:
        # 中文二字项与英文词仅作有界补充，不以假向量证明语义质量。
        terms = set(re.findall(r"[a-zA-Z]{2,}|[\u4e00-\u9fff]{2}", query.casefold()))
        scored = [(sum(term in c["text"].casefold() for term in terms), cid) for cid, c in candidates.items()]
        rankings.append([cid for score, cid in sorted(scored, key=lambda pair: (-pair[0], pair[1])) if score > 0][:config.top_k])
    scores = {}
    for ranking in rankings:
        for rank, cid in enumerate(dict.fromkeys(ranking)):
            if cid in candidates and eligible(candidates[cid], circuit, target_event["season_year"], effective):
                scores[cid] = scores.get(cid, 0) + 1 / (60 + rank + 1)
    selected = []
    for cid in sorted(scores, key=lambda cid: (-scores[cid], cid)):
        if len(selected) >= min(8, config.max_chunks):
            receipt["truncated"] = True
            break
        chunk = candidates[cid]
        proposed = selected + [chunk]
        size = len(json.dumps(proposed, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        if size > config.context_byte_limit:
            receipt["truncated"] = True
            continue
        selected = proposed
        receipt["context_bytes"] = size
    receipt["sources"] = [{"chunk_id": c["chunk_id"], "document_id": c["document_id"],
                           "line_start": c["line_start"], "line_end": c["line_end"],
                           "historical_reference": c["historical_reference"], "sources": c["sources"]} for c in selected]
    return finish(selected, "degraded" if degraded else ("success" if selected else "empty"),
                  "semantic_embedding_unavailable" if degraded else (None if selected else "no_matches"))
