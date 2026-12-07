"""版本包构建、离线校验与单进程独占运行副本。"""

from datetime import datetime, timezone
import asyncio
import fcntl
import hashlib
import json
import math
from pathlib import Path
import shutil
import threading
import tempfile

import anyio
from chromadb.errors import NotFoundError, VersionMismatchError
from f1ap_agent.runtime import RuntimeFault, atomic_json
from f1ap_agent.contracts.verifier import parse, Rejection
from .config import RagConfig, from_config
from .corpus import load_aliases, load_corpus, corpus_fingerprint
from .embedding import embed


class IndexUnavailable(RuntimeFault):
    """索引不存在、污染或身份不符。"""

    def __init__(self, detail=""):
        super().__init__("RAG_INDEX_UNAVAILABLE")


def _hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _files(path):
    files = {}
    for item in sorted(path.rglob("*")):
        if item.is_symlink():
            raise IndexUnavailable("索引不允许符号链接")
        if item.is_file() and item.name not in ("manifest.json", "COMPLETE.json"):
            files[item.relative_to(path).as_posix()] = _hash(item)
    return files


def _client(path):
    import chromadb
    from chromadb.config import Settings
    return chromadb.PersistentClient(path=str(path), settings=Settings(anonymized_telemetry=False))


def _parameters() -> dict:
    return {"space": "cosine", "collection": "rag_chunks",
            "corpus_algorithm": "markdown-sections-paragraphs-v1",
            "target_max_characters": 600, "split": "deterministic-sentence"}


def _identity(config: RagConfig) -> dict:
    return {"provider": "dashscope", "endpoint": config.endpoint, "region": config.api_region,
            "model": config.model, "dimension": config.dimension, "text_type": "document",
            "normalization": "none", "chroma_version": "1.5.9", "index_version": config.index_version,
            "query_text_type": "query", "build_parameters": _parameters()}


def _overlap(first: Path, second: Path) -> bool:
    return first == second or first in second.parents or second in first.parents


def _protected() -> list[Path]:
    repo = Path(__file__).resolve().parents[3]
    return [repo / "contracts.lock.json", repo.parent / "f1ap-api/contracts/v1",
            repo.parent / "docs/rag/circuits/2026"]


def _strict(path: Path):
    return parse(path.read_bytes())


def verify_bundle(path: Path) -> dict:
    try:
        if path.is_symlink():
            raise IndexUnavailable("包目录为链接")
        manifest = _strict(path / "manifest.json")
        complete = _strict(path / "COMPLETE.json")
        fields = set(_identity(RagConfig())) | {"built_at", "corpus_fingerprint", "files", "chunk_count"}
        if not isinstance(manifest, dict) or set(manifest) != fields:
            raise IndexUnavailable()
        if complete != {"manifest_hash": _hash(path / "manifest.json")} or manifest["files"] != _files(path):
            raise IndexUnavailable("包哈希不符")
        chunks = [parse(line) for line in (path / "chunks.jsonl").read_bytes().splitlines()]
        if manifest["chunk_count"] != len(chunks) or len({c["chunk_id"] for c in chunks}) != len(chunks) or corpus_fingerprint(chunks) != manifest["corpus_fingerprint"]:
            raise IndexUnavailable("片段身份不符")
        aliases = load_aliases(path / "circuit-aliases.json")
        if chunks != load_corpus(path / "sources", aliases, manifest["built_at"]):
            raise IndexUnavailable("片段与来源重建不符")
        from_config({"api_region": manifest["region"], "endpoint": manifest["endpoint"],
                     "model": manifest["model"], "dimension": manifest["dimension"]})
        required = {"provider", "endpoint", "region", "model", "dimension", "text_type", "normalization", "chroma_version", "index_version", "build_parameters"}
        if not required <= manifest.keys() or manifest["dimension"] != 1024 or manifest["model"] != "text-embedding-v4" or manifest["chroma_version"] != "1.5.9":
            raise IndexUnavailable("包元数据不符")
        if manifest["provider"] != "dashscope" or manifest["text_type"] != "document" or manifest["query_text_type"] != "query" or manifest["normalization"] != "none" or manifest["build_parameters"] != _parameters():
            raise IndexUnavailable("构建参数不符")
        for chunk in chunks:
            snapshot = path / "sources" / chunk["source_path"]
            if (path / "sources").resolve() not in snapshot.resolve().parents or not snapshot.is_file() or _hash(snapshot) != chunk["source_snapshot_hash"]:
                raise IndexUnavailable("来源快照不符")
        # 在临时副本核验数据库，避免离线校验改变发布包日志。
        with tempfile.TemporaryDirectory() as temporary:
            database = Path(temporary) / "chroma"
            shutil.copytree(path / "chroma", database)
            db = _client(database)
            try:
                collection = db.get_collection("rag_chunks", embedding_function=None)
                data = collection.get(include=["embeddings", "metadatas"])
                expected = {c["chunk_id"]: c for c in chunks}
                if set(data["ids"]) != set(expected) or collection.configuration["hnsw"]["space"] != "cosine":
                    raise IndexUnavailable("集合身份不符")
                for cid, vector, metadata in zip(data["ids"], data["embeddings"], data["metadatas"]):
                    c = expected[cid]
                    if len(vector) != 1024 or not all(math.isfinite(float(v)) for v in vector) or metadata != {"chunk_id": cid, "circuit_id": c["circuit_id"], "season_year": c["season_year"]}:
                        raise IndexUnavailable("向量元数据不符")
            finally:
                db.close()
        return manifest
    except RuntimeFault as exc:
        if exc.code in {"RAG_CONFIG_FIELDS", "RAG_CONFIG_VALUES", "RAG_CONFIG_ENDPOINT"}:
            raise IndexUnavailable() from None
        raise
    except (OSError, ValueError, KeyError, TypeError, Rejection, NotFoundError, VersionMismatchError) as exc:
        raise IndexUnavailable("包缺失或非法") from exc


async def build_bundle(source: Path, output: Path, aliases: Path, config: RagConfig, *, client=None) -> dict:
    if output.is_symlink():
        raise IndexUnavailable()
    source, output, aliases = source.resolve(), output.resolve(), aliases.resolve()
    protected = [source, aliases, *_protected()]
    if any((parent / "chroma").is_dir() for parent in output.parents):
        raise IndexUnavailable()
    if output.exists() or any(output == p or output in p.parents or p in output.parents for p in protected):
        raise ValueError("输出已存在或与受保护输入重叠")
    if config.runtime_path:
        runtime = Path(config.runtime_path).resolve()
        if output == runtime or output in runtime.parents or runtime in output.parents:
            raise ValueError("构建不能使用运行目录")
    mapping = load_aliases(aliases)
    if any(item.is_symlink() for item in source.rglob("*")):
        raise ValueError("来源快照不允许符号链接")
    observed = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    chunks = load_corpus(source, mapping, observed)
    if not chunks or not config.index_version:
        raise ValueError("构建需要非空语料与版本")
    output.mkdir(parents=True)
    atomic_json(output / "build-receipt.json", {"status": "intent", "observed_at": observed})
    for name in sorted({c["source_path"] for c in chunks}):
        destination = output / "sources" / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source / name, destination)
    shutil.copyfile(aliases, output / "circuit-aliases.json")
    (output / "chunks.jsonl").write_text("".join(json.dumps(c, ensure_ascii=False, sort_keys=True) + "\n" for c in chunks))
    vectors = await embed([c["text"] for c in chunks], "document", output, config, client)
    db = _client(output / "chroma")
    try:
        collection = db.create_collection("rag_chunks", embedding_function=None, configuration={"hnsw": {"space": "cosine"}})
        for start in range(0, len(chunks), 100):
            batch = chunks[start:start + 100]
            collection.add(ids=[c["chunk_id"] for c in batch], embeddings=vectors[start:start + 100],
                           metadatas=[{"chunk_id": c["chunk_id"], "circuit_id": c["circuit_id"], "season_year": c["season_year"]} for c in batch])
        if collection.count() != len(chunks):
            raise IndexUnavailable("构建片段计数不符")
    finally:
        db.close()
    atomic_json(output / "build-receipt.json", {"status": "success", "observed_at": observed, "chunks": len(chunks)})
    manifest = {**_identity(config), "built_at": observed, "chunk_count": len(chunks),
                "corpus_fingerprint": corpus_fingerprint(chunks), "files": _files(output)}
    atomic_json(output / "manifest.json", manifest)
    atomic_json(output / "COMPLETE.json", {"manifest_hash": _hash(output / "manifest.json")})
    return verify_bundle(output)


class IndexManager:
    def __init__(self, config: RagConfig):
        self.config = config
        self._mutex = threading.RLock()
        self._db = None
        self._lock = None
        self.aliases = {}
        self.chunks = []

    def open(self) -> None:
        with self._mutex:
            if self._db is not None:
                return
            if Path(self.config.runtime_path).is_symlink():
                raise IndexUnavailable()
            bundle, runtime = Path(self.config.bundle_path).resolve(), Path(self.config.runtime_path).resolve()
            if any(_overlap(runtime, protected) for protected in _protected()):
                raise IndexUnavailable()
            if runtime == bundle or bundle in runtime.parents or runtime in bundle.parents:
                raise IndexUnavailable("运行目录重叠")
            manifest = verify_bundle(bundle)
            if any(manifest.get(k) != v for k, v in _identity(self.config).items()):
                raise IndexUnavailable("索引配置身份不符")
            try:
                runtime.parent.mkdir(parents=True, exist_ok=True)
                lock_path = runtime.parent / (runtime.name + ".lock")
                if lock_path.is_symlink():
                    raise IndexUnavailable()
                lock = lock_path.open("a+")
            except OSError:
                raise IndexUnavailable() from None
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                lock.close()
                raise IndexUnavailable("运行目录已被占用") from None
            self._lock = lock
            initialized = False
            try:
                if not runtime.exists():
                    shutil.copytree(bundle, runtime)
                if runtime.is_symlink() or (runtime / "manifest.json").read_bytes() != (bundle / "manifest.json").read_bytes():
                    raise IndexUnavailable("运行副本身份冲突")
                if any(item.is_symlink() for item in runtime.rglob("*")):
                    raise IndexUnavailable("运行目录禁止符号链接")
                for name, digest in manifest["files"].items():
                    if not name.startswith("chroma/") and _hash(runtime / name) != digest:
                        raise IndexUnavailable("运行副本源数据污染")
                self.aliases = load_aliases(runtime / "circuit-aliases.json")
                self.chunks = [parse(line) for line in (runtime / "chunks.jsonl").read_bytes().splitlines()]
                self._db = _client(runtime / "chroma")
                self._collection = self._db.get_collection("rag_chunks", embedding_function=None)
                if self._collection.configuration["hnsw"]["space"] != "cosine":
                    raise IndexUnavailable("距离配置不符")
                if self._collection.count() != len(self.chunks) or set(self._collection.get(include=[])["ids"]) != {c["chunk_id"] for c in self.chunks}:
                    raise IndexUnavailable("运行向量目录不符")
                vectors = self._collection.get(include=["embeddings"])["embeddings"]
                if any(len(vector) != self.config.dimension or not all(math.isfinite(float(v)) for v in vector) for vector in vectors):
                    raise IndexUnavailable()
                initialized = True
            except (OSError, ValueError, Rejection, IndexUnavailable, NotFoundError, VersionMismatchError):
                raise IndexUnavailable("运行副本不可用") from None
            finally:
                if not initialized:
                    self.close()

    def _query(self, vectors, eligible_ids, top_k):
        with self._mutex:
            self.open()
            if not eligible_ids:
                return []
            try:
                return self._collection.query(query_embeddings=vectors, where={"chunk_id": {"$in": sorted(eligible_ids)}},
                                              n_results=min(top_k, len(eligible_ids)), include=[])["ids"]
            except (OSError, NotFoundError, VersionMismatchError):
                raise IndexUnavailable() from None

    async def query(self, vectors: list[list[float]], eligible_ids: set[str], top_k: int) -> list[list[str]]:
        return await self._run(lambda: self._query(vectors, eligible_ids, top_k))

    async def ensure_open(self) -> None:
        await self._run(self.open)

    async def _run(self, call):
        work = asyncio.create_task(anyio.to_thread.run_sync(call, abandon_on_cancel=False))
        try:
            return await asyncio.shield(work)
        except asyncio.CancelledError:
            # asyncio 原生取消同样必须等到线程放下句柄，不能假装线程已停止。
            with anyio.CancelScope(shield=True):
                while not work.done():
                    try:
                        await asyncio.shield(work)
                    except asyncio.CancelledError:
                        continue
                work.result()
            raise

    def close(self) -> None:
        with self._mutex:
            try:
                if self._db is not None:
                    self._db.close()
            finally:
                self._db = None
                self._collection = None
                if self._lock is not None:
                    fcntl.flock(self._lock, fcntl.LOCK_UN)
                    self._lock.close()
                    self._lock = None
