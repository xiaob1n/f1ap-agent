"""仅显式授权的任务外构建与纯离线校验入口。"""

import argparse
import asyncio
import json
from pathlib import Path
import tomllib
import sys
import hashlib

from f1ap_agent.runtime import RuntimeFault
from .embedding import EmbeddingUnavailable
from .config import from_config
from .index import build_bundle, verify_bundle


def _summary(result: dict) -> dict:
    digest = hashlib.sha256(json.dumps(result, sort_keys=True).encode()).hexdigest()
    return {key: result[key] for key in ("index_version", "corpus_fingerprint")} | {
        "chunk_count": result["chunk_count"], "manifest_identity_hash": digest,
        "file_count": len(result["files"])}


def main() -> int:
    parser = argparse.ArgumentParser(description="构建需当次用户授权付费嵌入及摘要云端传输；开关不替代授权")
    commands = parser.add_subparsers(dest="command", required=True)
    build = commands.add_parser("build")
    for name in ("source", "output", "aliases", "config"):
        build.add_argument("--" + name, required=True, type=Path)
    build.add_argument("--authorize-embedding", action="store_true")
    build.add_argument("--authorize-upload", action="store_true")
    verify = commands.add_parser("verify")
    verify.add_argument("--bundle", type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.command == "verify":
            result = verify_bundle(args.bundle)
        else:
            if not args.authorize_embedding or not args.authorize_upload:
                print("RAG_BUILD_AUTHORIZATION_REQUIRED", file=sys.stderr)
                return 2
            values = tomllib.loads(args.config.read_text(encoding="utf-8"))
            if set(values) != {"rag"}:
                raise ValueError("配置文件必须只包含 [rag] 表")
            result = asyncio.run(build_bundle(args.source, args.output, args.aliases, from_config(values["rag"])))
    except RuntimeFault as exc:
        print(exc.code, file=sys.stderr)
        return 2
    except EmbeddingUnavailable:
        print("RAG_EMBEDDING_UNAVAILABLE", file=sys.stderr)
        return 2
    except (OSError, ValueError):
        print("RAG_BUILD_INPUT_INVALID", file=sys.stderr)
        return 2
    print(json.dumps(_summary(result), ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
