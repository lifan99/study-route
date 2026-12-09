"""LangChain boundary for one scoped search, without model calls or Agent policy."""

from collections.abc import Callable

from langchain_core.documents import Document
from langchain_core.retrievers import BaseRetriever
from langsmith import tracing_context


class EvidenceRetriever(BaseRetriever):
    """The caller binds the corpus and scope before the model supplies a query."""

    lookup: Callable[[str], list[Document]]

    def _get_relevant_documents(self, query: str) -> list[Document]:
        return self.lookup(query)

    def search_local(self, query: str) -> list[Document]:
        with tracing_context(enabled=False):
            return self.invoke(query, config={"callbacks": []})
