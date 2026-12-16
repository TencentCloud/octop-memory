"""ChromaDB vector index implementation.

Dependency: chromadb >= 0.4
Install: pip install 'octop-memory[chroma]'

ChromaDB characteristics:
- Runs locally in-process, no Docker required
- Data persisted to a local directory
- Suitable for dev/test, and can also be used in production (single machine)
- Built-in sentence-transformers support (optional)

Usage example:
    from octop_memory.storage.vector.chroma import ChromaVectorIndex

    index = ChromaVectorIndex(
        collection_name="my_agent",
        persist_directory="~/.octop-memory/chroma",
    )
    index.ensure_collection(vector_size=1536)
    index.upsert("atom-123", [0.1, 0.2, ...], {"entity_id": "proj-A"})
    atom_ids = index.search([0.1, 0.2, ...], limit=5)
"""

from __future__ import annotations

import importlib
import logging
import os
from typing import Any

try:
    chromadb = importlib.import_module("chromadb")

    _CHROMA_AVAILABLE = True
except ImportError:
    _CHROMA_AVAILABLE = False

from octop_memory.storage.driver_errors import vector_errors

logger = logging.getLogger(__name__)


class ChromaVectorIndex:
    """ChromaDB vector index.

    Args:
        collection_name: ChromaDB collection name; recommended to match the Memory namespace.
        persist_directory: data persistence directory. Defaults to ``~/.octop-memory/chroma``.
        host: if using ChromaDB in HTTP server mode, specify the host (persist_directory is
            ignored in this case).
        port: ChromaDB HTTP server port, default 8000.
    """

    def __init__(
        self,
        collection_name: str,
        *,
        persist_directory: str = "~/.octop-memory/chroma",
        host: str | None = None,
        port: int = 8000,
    ) -> None:
        if not _CHROMA_AVAILABLE:
            raise ImportError(
                "ChromaVectorIndex requires chromadb to be installed.\nPlease run: pip install 'octop-memory[chroma]'"
            )

        self._collection_name = collection_name
        self._collection: Any = None  # lazily initialized; only available after ensure_collection

        if host is not None:
            # HTTP client mode (connects to a remote ChromaDB server)
            self._client = chromadb.HttpClient(host=host, port=port)
        else:
            # Local persistent mode (dev / single-machine production)
            expanded = os.path.expanduser(persist_directory)
            os.makedirs(expanded, exist_ok=True)
            self._client = chromadb.PersistentClient(path=expanded)

    # ------------------------------------------------------------------
    # VectorIndex Protocol implementation
    # ------------------------------------------------------------------

    def ensure_collection(self, vector_size: int) -> None:
        """Initialize or fetch the collection (idempotent).

        Repeated calls with the same size neither error out nor clear existing data.

        Raises:
            ValueError: the collection already stores vectors of another size.
        """
        # embedding_function=None tells ChromaDB that we manage vectors ourselves and
        # don't want its built-in embedding
        collection = self._client.get_or_create_collection(
            name=self._collection_name,
            metadata={
                "hnsw:space": "cosine",  # cosine similarity, suitable for text embeddings
                "vector_size": vector_size,
            },
            embedding_function=None,
        )
        # ChromaDB fixes the dimension on the first insert. Without this check a new
        # embedding size would make every later upsert and query fail. Read a stored
        # vector, not the metadata: chromadb 0.4 overwrites metadata on this call.
        sample = collection.get(limit=1, include=["embeddings"])["embeddings"]
        stored_size = len(sample[0]) if sample is not None and len(sample) else None
        if stored_size is not None and stored_size != vector_size:
            raise ValueError(
                f"Chroma collection {self._collection_name!r} holds {stored_size}-dimension vectors, "
                f"not {vector_size}. Use a new collection name when the embedding model changes."
            )
        self._collection = collection

    def upsert(
        self,
        atom_id: str,
        embedding: list[float],
        payload: dict[str, object],
    ) -> None:
        """Write or update a single vector record."""
        if self._collection is None:
            raise RuntimeError("Call ensure_collection() first to initialize the collection")

        # ChromaDB metadata only supports str/int/float/bool; filter out unsupported types
        safe_meta = {k: v for k, v in payload.items() if isinstance(v, str | int | float | bool)}

        # ChromaDB rejects an empty metadata dict, so leave it out when nothing is left.
        record: dict[str, Any] = {"ids": [atom_id], "embeddings": [embedding]}
        if safe_meta:
            record["metadatas"] = [safe_meta]
        self._collection.upsert(**record)

    def search(
        self,
        embedding: list[float],
        *,
        limit: int = 10,
        where: dict[str, object] | None = None,
    ) -> list[str]:
        """Semantic similarity search; returns a list of atom_ids (descending by similarity).

        ``where`` takes ChromaDB filter syntax. Several top-level keys must all
        match, as in the Qdrant adapter. A failed query is logged and returns [].
        """
        if self._collection is None:
            raise RuntimeError("Call ensure_collection() first to initialize the collection")
        if limit <= 0:
            return []

        kwargs: dict[str, Any] = {
            "query_embeddings": [embedding],
            "n_results": limit,
            "include": [],  # only ids are needed, not documents/embeddings/distances
        }
        if where:
            kwargs["where"] = _chroma_where(where)

        try:
            result = self._collection.query(**kwargs)
        except vector_errors():
            # ChromaDB raises when the collection is empty; degrade to an empty list.
            logger.warning("chroma query failed for %s", self._collection_name, exc_info=True)
            return []

        ids = result.get("ids", [[]])[0]
        return list(ids)

    def semantic_hits(self, embedding: list[float], limit: int, minimum: float) -> list[tuple[str, str]]:
        result = self._collection.query(
            query_embeddings=[embedding], n_results=limit, include=["distances", "metadatas"]
        )
        return [
            (atom_id, metadata["revision"])
            for atom_id, distance, metadata in zip(
                result["ids"][0], result["distances"][0], result["metadatas"][0], strict=True
            )
            if 1.0 - distance >= minimum and metadata and "revision" in metadata
        ]

    def close(self) -> None:
        close = getattr(self._client, "close", None)
        if close is not None:
            close()

    def revisions(self, ids: list[str]) -> dict[str, str]:
        result = self._collection.get(ids=ids, include=["metadatas"])
        return {
            key: (meta or {}).get("revision", "") for key, meta in zip(result["ids"], result["metadatas"], strict=True)
        }

    def indexed_ids(self, offset: int, limit: int) -> list[str]:
        return list(self._collection.get(offset=offset, limit=limit, include=[])["ids"])

    def remove(self, atom_id: str) -> None:
        """Strict deletion for maintenance, which must report a failed operation."""
        self._collection.delete(ids=[atom_id])

    def delete(self, atom_id: str) -> None:
        """Delete a single vector record."""
        if self._collection is None:
            return
        try:
            self._collection.delete(ids=[atom_id])
        except vector_errors():
            logger.warning("chroma delete failed for %s", atom_id, exc_info=True)

    # ------------------------------------------------------------------
    # Convenience properties
    # ------------------------------------------------------------------

    @property
    def collection_name(self) -> str:
        return self._collection_name

    def __repr__(self) -> str:
        return f"ChromaVectorIndex(collection={self._collection_name!r})"


def _chroma_where(where: dict[str, object]) -> dict[str, object]:
    """Join several top-level filters with ``$and``.

    ChromaDB accepts one top-level key per filter and rejects
    ``{"entity_id": "a", "importance": "high"}``. Each key/value pair is a
    valid filter on its own, including operators such as ``{"$or": [...]}``.
    ``$and`` needs at least two of them, so single-key filters pass through.
    """
    if len(where) < 2:
        return where
    return {"$and": [{key: value} for key, value in where.items()]}


__all__ = ["ChromaVectorIndex"]
