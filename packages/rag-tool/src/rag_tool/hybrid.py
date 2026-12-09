"""One scoped LangChain retrieval path for standalone and host-owned evidence."""

import hashlib
import json
import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from filelock import FileLock
from langchain_core.documents import Document

from .embedding import load_model, local_dir
from .retriever import EvidenceRetriever


class IndexUnavailable(ValueError):
    """The configured vector index cannot answer the requested scope yet."""


class Hybrid:
    def __init__(self, base: Path):
        self.directory = str(base.resolve()) + ".milvus"
        self.mode = os.getenv("RAG_TOOL_MODE", "hybrid")
        self.index_type = os.getenv("RAG_TOOL_INDEX", "FLAT").upper()
        if self.mode not in {"hybrid", "bm25"} or self.index_type not in {"FLAT", "HNSW"}:
            raise ValueError("未知的本地检索配置。")
        if self.mode == "bm25" and os.getenv("RAG_TOOL_RERANKER_DIR"):
            raise ValueError("本地重排要求混合检索。")

    @property
    def encoder(self):
        return load_model(local_dir("RAG_TOOL_EMBEDDING_DIR"))

    def spans(self, text: str) -> Iterator[tuple[int, int, str]]:
        if self.mode == "bm25":
            from .documents import spans

            yield from spans(text)
        else:
            yield from self.encoder.spans(text)

    @contextmanager
    def collection(self, *, create: bool):
        from milvus_lite import CollectionSchema, DataType, FieldSchema, MilvusLite

        name = "passages_" + self.encoder.identity[:24] + "_" + self.index_type
        with FileLock(self.directory + ".lock", timeout=15), MilvusLite(self.directory) as db:
            if db.has_collection(name):
                collection = db.get_collection(name)
            elif create:
                schema = CollectionSchema(
                    fields=[
                        FieldSchema(
                            name="id", dtype=DataType.VARCHAR, is_primary=True, max_length=256
                        ),
                        FieldSchema(name="digest", dtype=DataType.VARCHAR, max_length=64),
                        FieldSchema(name="vector", dtype=DataType.FLOAT_VECTOR, dim=384),
                    ]
                )
                collection = db.create_collection(name, schema)
            else:
                raise IndexUnavailable("当前模型或索引类型尚未建立索引，请重新索引所选材料。")
            if not collection.get_index_info("vector"):
                if not create:
                    raise IndexUnavailable("未完成向量索引，请重新索引所选材料。")
                params = {"M": 48, "efConstruction": 256} if self.index_type == "HNSW" else {}
                collection.create_index(
                    "vector",
                    {"index_type": self.index_type, "metric_type": "COSINE", "params": params},
                )
            collection.load()
            yield collection

    def stage(self, records: list[tuple[str, str]]) -> None:
        if self.mode == "bm25" or not records:
            return
        requested = {key: hashlib.sha256(text.encode()).hexdigest() for key, text in records}
        with self.collection(create=True) as collection:
            present = {
                r["id"]: r["digest"]
                for r in collection.get(list(requested), output_fields=["digest"])
            }
            if any(present[k] != requested[k] for k in present):
                raise ValueError("索引证据标识对应的原文已改变。")
            pending = [(key, text) for key, text in records if key not in present]
            for start in range(0, len(pending), 64):
                collection.insert(
                    [
                        {"id": key, "digest": requested[key], "vector": self.encoder.vector(text)}
                        for key, text in pending[start : start + 64]
                    ]
                )
            if pending:
                collection.flush()
            verified = {
                r["id"]: r["digest"]
                for r in collection.get(list(requested), output_fields=["digest"])
            }
            if requested != verified:
                raise ValueError("向量索引未通过发布校验。")

    def _vector_ids(self, question: str, ids: list[str], pool: int) -> list[str]:
        with self.collection(create=False) as collection:
            if len(collection.get(ids, output_fields=["id"])) != len(ids):
                raise IndexUnavailable("所选材料的向量索引不完整，请重新索引。")
            found = collection.search(
                [self.encoder.vector(question)],
                top_k=pool,
                expr="id in " + json.dumps(ids),
                output_fields=["id"],
                search_params={"ef": max(256, pool)} if self.index_type == "HNSW" else None,
            )[0]
        return [row["id"] for row in found]

    def retrieve(
        self,
        query: str,
        *,
        eligible: dict[str, Document],
        lexical: Callable[[str, int], list[Document]],
        limit: int,
        read_candidates: Callable[[list[Document]], list[Document]] | None = None,
    ) -> list[Document]:
        if not query.strip() or limit <= 0 or not eligible:
            return []

        def lookup(question: str) -> list[Document]:
            pool = limit if self.mode == "bm25" else max(16, 4 * limit)
            if self.mode == "bm25":
                return [eligible[d.id] for d in lexical(question, pool) if d.id in eligible][:limit]

            from langchain_classic.retrievers.ensemble import EnsembleRetriever
            from langchain_core.runnables import RunnableLambda

            def identities(keys: list[str]) -> list[Document]:
                # Both lanes rank immutable evidence IDs. Identical quotes in two
                # editions remain separate citations through LangChain fusion.
                return [
                    Document(id=key, page_content="", metadata={"id": key})
                    for key in dict.fromkeys(keys)
                    if key in eligible
                ]

            ensemble = EnsembleRetriever(
                retrievers=[
                    RunnableLambda(lambda q: identities([d.id for d in lexical(q, pool)])),
                    RunnableLambda(lambda q: identities(self._vector_ids(q, list(eligible), pool))),
                ],
                weights=[0.5, 0.5],
                c=60,
                id_key="id",
            )
            candidates = [d.id for d in ensemble.invoke(question)[:pool]]
            if os.getenv("RAG_TOOL_RERANKER_DIR"):
                texts = eligible
                if read_candidates is not None:
                    texts = {
                        d.id: d for d in read_candidates([eligible[key] for key in candidates])
                    }
                    candidates = [key for key in candidates if key in texts]
                model = load_model(local_dir("RAG_TOOL_RERANKER_DIR"))

                def relevance(key: str) -> float:
                    score = model.infer(question, texts[key].page_content, limit=512)
                    if score.shape != (1,):
                        raise ValueError("cross-encoder 必须输出单个相关性分数。")
                    return float(score[0])

                candidates.sort(key=relevance, reverse=True)
            return [eligible[key] for key in candidates[:limit]]

        return EvidenceRetriever(lookup=lookup).search_local(query)
