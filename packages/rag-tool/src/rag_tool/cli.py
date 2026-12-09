"""Standalone local ingestion, search and passage-level evaluation."""

import argparse
import json
from dataclasses import asdict
from pathlib import Path
from time import perf_counter

from .retrieval import Index


def main() -> int:
    parser = argparse.ArgumentParser(prog="rag-tool")
    parser.add_argument("--db", type=Path, default=Path("rag.sqlite3"))
    commands = parser.add_subparsers(dest="command", required=True)
    ingest = commands.add_parser("ingest")
    ingest.add_argument("--scope", required=True)
    ingest.add_argument("--document", required=True)
    ingest.add_argument("--replace", action="store_true")
    ingest.add_argument("--parser", choices=("mineru", "pypdf"), default="mineru")
    ingest.add_argument("--preview-only", action="store_true")
    ingest.add_argument("file", type=Path)
    search = commands.add_parser("search")
    search.add_argument("--scope", required=True)
    search.add_argument("--top-k", type=int, default=5)
    search.add_argument("--document", action="append")
    search.add_argument("--versions", type=json.loads, help="选中文档及版本的 JSON 对象")
    search.add_argument("question")
    resolve = commands.add_parser("resolve")
    for name in ("scope", "document", "version", "id"):
        resolve.add_argument("--" + name, required=True)
    evaluate = commands.add_parser("eval")
    evaluate.add_argument("--scope", required=True)
    evaluate.add_argument("--top-k", type=int, default=5)
    evaluate.add_argument("dataset", type=Path)
    args = parser.parse_args()
    index = Index(args.db)
    match args.command:
        case "ingest":
            result = asdict(
                index.ingest(
                    args.file,
                    scope=args.scope,
                    document=args.document,
                    replace=args.replace,
                    parser=args.parser,
                    evidence_eligible=not args.preview_only,
                )
            )
        case "resolve":
            hit = index.resolve(args.scope, args.document, args.version, args.id)
            result = hit.model_dump() if hit else None
        case "search":
            if args.versions is not None and not isinstance(args.versions, dict):
                parser.error("--versions 需要包含文档和版本的 JSON 对象。")
            result = [
                d.model_dump()
                for d in index.query(
                    args.question,
                    args.scope,
                    args.top_k,
                    documents=args.document,
                    versions=args.versions,
                )
            ]
        case "eval":
            rows = [
                json.loads(line)
                for line in args.dataset.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            if not rows:
                parser.error("Empty evaluation set.")
            ranks, latency_ms = [], []
            for row in rows:
                started = perf_counter()
                hits = index.query(
                    row["query"],
                    args.scope,
                    args.top_k,
                    documents=row.get("selected_documents"),
                    versions=row.get("versions"),
                )
                latency_ms.append(round((perf_counter() - started) * 1000, 2))
                rank = next(
                    (
                        i
                        for i, d in enumerate(hits, 1)
                        if d.metadata["document"] == row["document"]
                        and row["quote"] in d.page_content
                        and ("version" not in row or d.metadata["version"] == row["version"])
                        and ("page" not in row or d.metadata["page"] == row["page"])
                    ),
                    None,
                )
                ranks.append(rank)
            result = {
                "mode": index.hybrid.mode,
                "index_type": index.hybrid.index_type if index.hybrid.mode == "hybrid" else None,
                "hit_at_k": sum(rank is not None for rank in ranks) / len(ranks),
                "mrr_at_k": sum(1 / rank for rank in ranks if rank) / len(ranks),
                "ranks": ranks,
                "latency_ms": latency_ms,
            }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
