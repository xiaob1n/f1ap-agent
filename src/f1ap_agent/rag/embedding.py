"""百炼原生嵌入适配器；未知调用绝不自动重放。"""

import math
import hashlib
import json
import os
import re
from pathlib import Path
from uuid import uuid4

import httpx
import anyio

from f1ap_agent.runtime import atomic_json
from .config import RagConfig


class EmbeddingUnavailable(Exception):
    """已识别的嵌入服务不可用。"""


def _pairs(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError("duplicate_key")
        result[key] = value
    return result


def _constant(value):
    raise ValueError("nonfinite_number")


async def embed(texts: list[str], text_type: str, output: Path, config: RagConfig,
                client: httpx.AsyncClient | None = None) -> list[list[float]]:
    if text_type not in ("document", "query") or not texts or any(not isinstance(t, str) or not t.strip() or len(t.encode("utf-8")) > 24000 for t in texts):
        raise ValueError("非法或过长的嵌入文本")
    if client is None:
        async with httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=config.timeout_seconds) as owned:
            return await embed(texts, text_type, output, config, owned)
    key = os.environ.get(config.api_key_env)
    if not key:
        raise EmbeddingUnavailable("missing_key")
    vectors = []
    for start in range(0, len(texts), 10):
        batch = texts[start:start + 10]
        path = output / f"embedding-{uuid4().hex}.json"
        receipt = {"status": "intent", "outcome": "unknown", "text_type": text_type,
                   "count": len(batch), "model": config.model, "dimension": config.dimension,
                   "request_id": None, "total_tokens": None}
        receipt.update(input_sha256=hashlib.sha256(json.dumps(batch, ensure_ascii=False).encode()).hexdigest(),
                       region=config.api_region, endpoint=config.endpoint)
        atomic_json(path, receipt)
        try:
            with anyio.fail_after(config.timeout_seconds):
                response = await client.post(config.endpoint, headers={"Authorization": f"Bearer {key}"},
                    json={"model": config.model, "input": {"texts": batch},
                          "parameters": {"text_type": text_type, "dimension": 1024, "output_type": "dense"}},
                    timeout=config.timeout_seconds, follow_redirects=False)
        except (httpx.TransportError, TimeoutError):
            atomic_json(path, {**receipt, "status": "unknown"})
            raise EmbeddingUnavailable("transport_unknown") from None
        if not 200 <= response.status_code < 300:
            atomic_json(path, {**receipt, "status": "failed", "outcome": "known", "http_status": response.status_code})
            raise EmbeddingUnavailable("http_failure")
        try:
            data = json.loads(response.content, object_pairs_hook=_pairs, parse_constant=_constant)
            usage = data.get("usage")
            if usage is not None and not isinstance(usage, dict):
                raise ValueError("usage")
            tokens = usage.get("total_tokens") if usage is not None else None
            if tokens is not None and (type(tokens) is not int or tokens < 0):
                raise ValueError("usage")
            rows = data["output"]["embeddings"]
            ordered = {}
            for row in rows:
                index, vector = row["text_index"], row["embedding"]
                if type(index) is not int or index in ordered or not 0 <= index < len(batch):
                    raise ValueError("index")
                if not isinstance(vector, list) or len(vector) != 1024 or any(type(v) not in (int, float) or not math.isfinite(v) for v in vector):
                    raise ValueError("vector")
                ordered[index] = vector
            if len(ordered) != len(batch):
                raise ValueError("count")
            request_id = data.get("request_id")
            if request_id is not None and (not isinstance(request_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", request_id)):
                raise ValueError("request_id")
        except (ValueError, KeyError, TypeError, AttributeError):
            atomic_json(path, {**receipt, "status": "failed", "outcome": "known", "reason": "invalid_response"})
            raise EmbeddingUnavailable("invalid_response") from None
        atomic_json(path, {**receipt, "status": "success", "outcome": "known", "request_id": request_id, "total_tokens": tokens})
        vectors.extend(ordered[i] for i in range(len(batch)))
    return vectors
