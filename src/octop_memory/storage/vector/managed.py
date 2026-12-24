"""Optional, revision-checked Atom projection into persistent Chroma."""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from octop_memory.domain.retention import eligible_origins
from octop_memory.storage.backends import RecallBatchBackend
from octop_memory.storage.driver_errors import vector_errors

if TYPE_CHECKING:
    from octop_memory.storage.vector import EmbeddingProvider
    from octop_memory.storage.vector.chroma import ChromaVectorIndex
    from octop_memory.types import AtomCard

_log = logging.getLogger(__name__)


@runtime_checkable
class AtomProjectionSource(Protocol):
    def embedding_store_id(self, proposed: str) -> str: ...
    def scan_live_atoms(self, after_id: str, *, limit: int) -> list[AtomCard]: ...
    def get_atom(self, atom_id: str) -> AtomCard | None: ...


def revision(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


@dataclass(frozen=True)
class ManagedEmbedding:
    source: AtomProjectionSource
    index: ChromaVectorIndex
    provider: EmbeddingProvider
    min_similarity: float
    query_budget_ms: int

    @classmethod
    def open(cls, source: object, config: dict[str, Any]) -> ManagedEmbedding:
        from octop_memory.storage.vector.chroma import ChromaVectorIndex
        from octop_memory.storage.vector.embeddings import OpenAIEmbeddingProvider

        if not isinstance(source, AtomProjectionSource):
            raise ValueError("configured embeddings require a backend supporting Atom projection")
        model = config.get("model")
        size = config.get("dimensions")
        if not isinstance(model, str) or not model.strip() or type(size) is not int or size < 1:
            raise ValueError("embedding.model and a positive integer embedding.dimensions are required")
        minimum = float(config.get("min_similarity", 0.75))
        budget = config.get("query_budget_ms", 1500)
        timeout = float(config.get("timeout_seconds", 3))
        if not -1 <= minimum <= 1 or type(budget) is not int or budget < 1:
            raise ValueError("embedding.min_similarity must be in [-1,1] and query_budget_ms must be positive")
        if not timeout > 0 or not math.isfinite(timeout):
            raise ValueError("embedding.timeout_seconds must be finite and positive")
        provider: EmbeddingProvider
        kind = config.get("provider", "openai")
        endpoint: object
        if kind == "onnx":
            from octop_memory.storage.vector.onnx import OnnxEmbeddingProvider

            local = OnnxEmbeddingProvider(
                model,
                size,
                max_length=config.get("max_length", 256),
                threads=config.get("threads", 2),
                query_prefix=config.get("query_prefix", ""),
                document_prefix=config.get("document_prefix", ""),
            )
            provider = local
            endpoint = local.identity
        elif kind in ("openai", "openai-compatible", "openai_compatible"):
            base_url = str(config.get("base_url", "https://api.openai.com/v1")).rstrip("/")
            key_name = config.get("api_key_env", "OPENAI_API_KEY")
            key = os.environ.get(key_name)
            if not key:
                raise ValueError(f"missing embedding credential in environment variable {key_name}")
            provider = OpenAIEmbeddingProvider(
                api_key=key, model=model, vector_size=size, base_url=base_url, timeout=timeout
            )
            endpoint = base_url
        else:
            raise ValueError("embedding.provider must be openai or onnx")
        store = source.embedding_store_id(uuid.uuid4().hex)
        identity = json.dumps([store, endpoint, model, size, config.get("revision", "1")])
        index = ChromaVectorIndex(
            "atoms-" + revision(identity)[:48], persist_directory=config.get("directory", "~/.octop-memory/chroma")
        )
        try:
            index.ensure_collection(size)
        except BaseException:
            index.close()
            raise
        return cls(source, index, provider, minimum, budget)

    def publish(self, atom: AtomCard, vector: list[float]) -> bool:
        """Recheck the immutable Atom after inference and after publishing a derived record."""
        live = self.source.get_atom(atom.id)
        if live is None or live.assertion != atom.assertion or atom.id not in eligible_origins(self.source, [live]):
            return False
        self.index.upsert(atom.id, vector, {"revision": revision(atom.assertion), "entity_id": atom.entity_id})
        live = self.source.get_atom(atom.id)
        if live is None or live.assertion != atom.assertion or atom.id not in eligible_origins(self.source, [live]):
            self.index.remove(atom.id)
            return False
        return True

    def sync(self, batch_size: int = 128, *, status_only: bool = False) -> dict[str, int]:
        """Reconcile a generation in bounded batches. Committed fingerprints survive interrupts."""
        if batch_size < 1:
            raise ValueError("batch_size must be positive")
        counts = dict(indexed=0, current=0, removed=0, failed=0, pending=0, stale=0)
        after = ""
        while atoms := self.source.scan_live_atoms(after, limit=batch_size):
            allowed = eligible_origins(self.source, atoms)
            revisions = self.index.revisions([atom.id for atom in atoms])
            for atom in atoms:
                # Never send a legacy withdrawal request to the embedding provider.
                if atom.id not in allowed:
                    continue
                digest = revision(atom.assertion)
                if revisions.get(atom.id) == digest:
                    counts["current"] += 1
                    continue
                if status_only:
                    counts["pending"] += 1
                    continue
                try:
                    vector = self.provider.embed(atom.assertion)
                    if self.publish(atom, vector):
                        counts["indexed"] += 1
                except vector_errors():
                    _log.warning("failed to index atom %s", atom.id, exc_info=True)
                    counts["failed"] += 1
                    counts["pending"] += 1
            after = atoms[-1].id
        offset = 0
        while ids := self.index.indexed_ids(offset, batch_size):
            kept = len(ids)
            if isinstance(self.source, RecallBatchBackend):
                current = list(self.source.live_atoms_by_id(ids).values())
            else:
                current = [a for key in ids if (a := self.source.get_atom(key)) is not None]
            valid = eligible_origins(self.source, current)
            for atom_id in ids:
                if atom_id not in valid:
                    if status_only:
                        counts["stale"] += 1
                        continue
                    self.index.remove(atom_id)
                    counts["removed"] += 1
                    kept -= 1
            offset += kept
        return counts
