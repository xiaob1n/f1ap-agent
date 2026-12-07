"""RAG 的严格、默认关闭配置。"""

from dataclasses import dataclass, fields
from pathlib import Path
import math
import re
from urllib.parse import urlsplit
from f1ap_agent.runtime import RuntimeFault


@dataclass(frozen=True)
class RagConfig:
    enabled: bool = False
    bundle_path: str = ""
    runtime_path: str = ""
    index_version: str = ""
    model: str = "text-embedding-v4"
    dimension: int = 1024
    api_region: str = "cn-beijing"
    endpoint: str = "https://dashscope.aliyuncs.com/api/v1/services/embeddings/text-embedding/text-embedding"
    api_key_env: str = "DASHSCOPE_API_KEY"
    top_k: int = 3
    max_chunks: int = 8
    context_byte_limit: int = 18000
    timeout_seconds: float = 15

    @classmethod
    def from_config(cls, values: dict) -> 'RagConfig':
        return from_config(values)


def from_config(values: dict) -> RagConfig:
    if not isinstance(values, dict) or set(values) - {f.name for f in fields(RagConfig)}:
        raise RuntimeFault('RAG_CONFIG_FIELDS')
    config = RagConfig(**values)
    if type(config.enabled) is not bool:
        raise RuntimeFault('RAG_CONFIG_VALUES')
    for name in ("bundle_path", "runtime_path", "index_version", "model", "api_region", "endpoint", "api_key_env"):
        if not isinstance(getattr(config, name), str):
            raise RuntimeFault('RAG_CONFIG_VALUES')
    if config.model != "text-embedding-v4" or type(config.dimension) is not int or config.dimension != 1024:
        raise RuntimeFault('RAG_CONFIG_VALUES')
    hosts = {"cn-beijing": "dashscope.aliyuncs.com", "cn-singapore": "dashscope-intl.aliyuncs.com"}
    try:
        endpoint = urlsplit(config.endpoint)
    except ValueError:
        raise RuntimeFault('RAG_CONFIG_ENDPOINT') from None
    workspace = re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\." + re.escape(config.api_region) + r"\.maas\.aliyuncs\.com", endpoint.netloc)
    if config.api_region not in hosts or endpoint.scheme != "https" or not (endpoint.netloc == hosts.get(config.api_region) or workspace) or endpoint.path != "/api/v1/services/embeddings/text-embedding/text-embedding" or endpoint.query or endpoint.fragment:
        raise RuntimeFault('RAG_CONFIG_ENDPOINT')
    if config.api_key_env != "DASHSCOPE_API_KEY":
        raise RuntimeFault('RAG_CONFIG_VALUES')
    for name, maximum in (("top_k", 100), ("max_chunks", 100), ("context_byte_limit", 1000000)):
        value = getattr(config, name)
        if type(value) is not int or not 1 <= value <= maximum:
            raise RuntimeFault('RAG_CONFIG_VALUES')
    if type(config.timeout_seconds) not in (int, float) or not math.isfinite(config.timeout_seconds) or not 0 < config.timeout_seconds <= 300:
        raise RuntimeFault('RAG_CONFIG_VALUES')
    if config.enabled:
        if "endpoint" not in values:
            raise RuntimeFault('RAG_CONFIG_ENDPOINT')
        if not all((config.bundle_path.strip(), config.runtime_path.strip(), config.index_version.strip())):
            raise RuntimeFault('RAG_CONFIG_VALUES')
        bundle, runtime = Path(config.bundle_path).resolve(), Path(config.runtime_path).resolve()
        if bundle == runtime or bundle in runtime.parents or runtime in bundle.parents:
            raise RuntimeFault('RAG_CONFIG_VALUES')
    return config
