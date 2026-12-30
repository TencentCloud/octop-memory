"""Local CPU inference for normalized token pooling and query-assertion reranking."""

from __future__ import annotations

import importlib
import os
import threading
import weakref
from collections.abc import Sequence
from pathlib import Path
from typing import Any

# A multi-space MCP server can load the same large CPU graph for every
# namespace. Share only the runtime session while at least one provider is
# alive. Tokenizers, prefix settings, inputs and vector stores remain local.
_SESSIONS: weakref.WeakValueDictionary[tuple[object, ...], Any] = weakref.WeakValueDictionary()
_SESSION_LOCK = threading.Lock()


def _assets(model: str) -> tuple[Path, Path]:
    root = Path(model).expanduser().resolve()
    tokenizer = root / "tokenizer.json"
    graph = root / "onnx" / "model.onnx"
    if not graph.is_file():
        graph = root / "model.onnx"
    if not tokenizer.is_file() or not graph.is_file():
        raise ValueError("Expected a local directory with tokenizer.json and an ONNX model")
    return graph, tokenizer


def _input_types(session: Any) -> bool:
    inputs = {node.name: node.type for node in session.get_inputs()}
    if set(inputs) - {"token_type_ids"} != {"input_ids", "attention_mask"} or set(inputs.values()) != {"tensor(int64)"}:
        raise ValueError("Unsupported ONNX inputs for a local text model")
    return "token_type_ids" in inputs


def _cpu_session(ort: Any, graph: Path, threads: int, revision: str) -> Any:
    info = graph.stat()
    key = (os.getpid(), graph, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns, threads, revision)
    with _SESSION_LOCK:
        if (session := _SESSIONS.get(key)) is None:
            options = ort.SessionOptions()
            options.inter_op_num_threads = 1
            options.intra_op_num_threads = threads
            options.add_session_config_entry("session.intra_op.allow_spinning", "0")
            session = ort.InferenceSession(str(graph), sess_options=options, providers=["CPUExecutionProvider"])
            _SESSIONS[key] = session
        return session


class OnnxEmbeddingProvider:
    """Open an existing model directory. Never download or run model Python code.

    The supported graph takes int64 token IDs, an attention mask and, optionally,
    token type IDs. The first output contains token embeddings, shape [1, T, D].
    For asymmetric models set query_prefix and document_prefix independently.
    """

    def __init__(
        self,
        model: str,
        vector_size: int,
        *,
        query_prefix: str = "",
        document_prefix: str = "",
        pooling: str = "mean",
        max_length: int = 256,
        query_max_length: int | None = None,
        threads: int = 2,
        revision: str = "1",
    ):
        if pooling not in ("mean", "cls"):
            raise ValueError("embedding.pooling must be mean or cls")
        if type(max_length) is not int or not 8 <= max_length <= 8192:
            raise ValueError("embedding.max_length must be an integer in [8,8192]")
        if query_max_length is not None and (
            type(query_max_length) is not int or not 8 <= query_max_length <= max_length
        ):
            raise ValueError("embedding.query_max_length must be an integer in [8, max_length]")
        if type(threads) is not int or not 1 <= threads <= 16:
            raise ValueError("embedding.threads must be an integer in [1,16]")
        if not isinstance(query_prefix, str) or not isinstance(document_prefix, str):
            raise ValueError("embedding prefixes must be strings")
        if type(vector_size) is not int or vector_size < 1:
            raise ValueError("vector_size must be a positive integer")
        graph, tokenizer_path = _assets(model)
        try:
            ort = importlib.import_module("onnxruntime")
            tokens = importlib.import_module("tokenizers")
            self._np = importlib.import_module("numpy")
        except ImportError as exc:
            raise ImportError("Local ONNX embeddings require onnxruntime, tokenizers and numpy") from exc

        self._session = _cpu_session(ort, graph, threads, revision)
        self._type_ids = _input_types(self._session)
        output = self._session.get_outputs()[0]
        if len(output.shape) != 3 or (isinstance(output.shape[2], int) and output.shape[2] != vector_size):
            raise ValueError("Expected ONNX token embeddings matching embedding.dimensions")
        self._output = output.name

        def tokenizer(length: int) -> Any:
            instance = tokens.Tokenizer.from_file(str(tokenizer_path))
            instance.no_padding()
            instance.enable_truncation(max_length=length)
            return instance

        self._tokenizer = tokenizer(max_length)
        # Query-only truncation changes no stored vectors. Avoid mutating
        # tokenizer state while an extraction worker is embedding a document.
        self._query_tokenizer = (
            self._tokenizer
            if query_max_length is None or query_max_length == max_length
            else tokenizer(query_max_length)
        )
        # Some exports have a fixed batch dimension or no right-padding
        # token. Keep independent encoding for those graphs and CLS models.
        self._pair_pad: int | None = None
        if (
            pooling == "mean"
            and not isinstance(output.shape[0], int)
            and all(len(node.shape) == 2 and not isinstance(node.shape[0], int) for node in self._session.get_inputs())
        ):
            self._pair_pad = self._query_tokenizer.token_to_id("[PAD]")
            if self._pair_pad is None:
                self._pair_pad = self._query_tokenizer.token_to_id("<pad>")
        self._size = vector_size
        self._query_prefix = query_prefix
        self._document_prefix = document_prefix
        self._pooling = pooling
        # Keep projections isolated when moving models, changing input formatting,
        # or replacing files in place. Explicit revision still covers sidecars.
        self.identity = (
            f"onnx-{pooling}-v1",
            [(str(path.resolve()), path.stat().st_size, path.stat().st_mtime_ns) for path in (graph, tokenizer_path)],
            max_length,
            query_prefix,
            document_prefix,
        )

    @property
    def vector_size(self) -> int:
        return self._size

    def embed(self, text: str) -> list[float]:
        return self._encode(self._document_prefix + text, self._tokenizer)

    def embed_query(self, text: str) -> list[float]:
        return self._encode(self._query_prefix + text, self._query_tokenizer)

    def embed_query_pair(self, focus: str, context: str) -> tuple[list[float], list[float]] | None:
        """Share one CPU pass for short, similarly sized views of one query."""
        if self._pair_pad is None:
            return None
        rows = [self._tokens(self._query_prefix + text, self._query_tokenizer) for text in (focus, context)]
        a, b = (len(row.ids) for row in rows)
        # Avoid a large attention matrix or padding away the batching gain.
        if max(a, b) > 128 or abs(a - b) > max(2, max(a, b) // 4):
            return None
        left, right = self._infer(rows, self._pair_pad)
        return left, right

    @staticmethod
    def _tokens(text: str, tokenizer: Any) -> Any:
        try:
            return tokenizer.encode(text)
        except Exception as exc:
            # The Rust tokenizer exposes some failures as a plain Exception.
            raise RuntimeError("Local embedding tokenization failed") from exc

    def _encode(self, text: str, tokenizer: Any) -> list[float]:
        return self._infer([self._tokens(text, tokenizer)], 0)[0]

    def _infer(self, rows: Sequence[Any], pad: int) -> list[list[float]]:
        np = self._np
        width = max(len(row.ids) for row in rows)

        def matrix(name: str, fill: int = 0) -> Any:
            # Do not mutate the tokenizer shared with document indexing.
            values = [getattr(row, name) for row in rows]
            return np.asarray([v + [fill] * (width - len(v)) for v in values], dtype=np.int64)

        inputs = {"input_ids": matrix("ids", pad), "attention_mask": matrix("attention_mask")}
        if self._type_ids:
            inputs["token_type_ids"] = matrix("type_ids")
        try:
            hidden = self._session.run([self._output], inputs)[0]
        except Exception as exc:
            # Bindings raise several native exception types outside the Python
            # driver hierarchy. Isolate inference failure from durable writes.
            raise RuntimeError("Local ONNX embedding inference failed") from exc
        mask = inputs["attention_mask"]
        if hidden.shape != (*mask.shape, self._size):
            raise ValueError("Unexpected ONNX output shape")
        if self._pooling == "cls":
            if not mask.shape[1] or not mask[:, 0].all():
                raise ValueError("CLS pooling requires an unmasked first token")
            vectors = hidden[:, 0].astype(np.float32)
        else:
            # Normalizing the masked sum gives the same direction as a masked mean.
            vectors = (hidden.astype(np.float32) * mask.astype(np.float32)[:, :, None]).sum(axis=1)
        result: list[list[float]] = []
        for vector in vectors:
            norm = float(np.linalg.norm(vector))
            if not np.isfinite(norm) or norm <= 0:
                raise ValueError("ONNX embedding must be finite and nonzero")
            result.append([float(value) for value in vector / norm])
        return result


class OnnxReranker:
    """Local pair classification. Only the runtime graph is shared across stores."""

    def __init__(self, model: str, *, threads: int = 2) -> None:
        if type(threads) is not int or not 1 <= threads <= 16:
            raise ValueError("embedding.reranker.threads must be an integer in [1,16]")
        graph, tokenizer_path = _assets(model)
        self._np = importlib.import_module("numpy")
        tokens = importlib.import_module("tokenizers")
        self._session = _cpu_session(importlib.import_module("onnxruntime"), graph, threads, "rerank")
        self._type_ids = _input_types(self._session)
        output = self._session.get_outputs()[0]
        if (
            output.type not in {"tensor(float)", "tensor(float16)", "tensor(double)"}
            or len(output.shape) != 2
            or output.shape[1] != 1
        ):
            raise ValueError("Expected one ONNX reranker logit per pair, shape [batch,1]")
        # A live shortlist has between two and ten pairs. Never accept
        # an export that silently fails for all but one batch length.
        if isinstance(output.shape[0], int) or any(
            len(node.shape) != 2 or any(isinstance(d, int) for d in node.shape) for node in self._session.get_inputs()
        ):
            raise ValueError("ONNX reranker inputs require dynamic batch and sequence dimensions")
        self._output = output.name
        self._tokenizer = tokens.Tokenizer.from_file(str(tokenizer_path))
        self._tokenizer.enable_truncation(max_length=128)
        pad = self._tokenizer.token_to_id("<pad>")
        if pad is None:
            pad = self._tokenizer.token_to_id("[PAD]")
        if pad is None:
            raise ValueError("The ONNX reranker tokenizer requires a padding token")
        self._tokenizer.enable_padding(pad_id=pad)

    def score(self, query: str, assertions: Sequence[str]) -> list[float]:
        """Return one ordered score per pair, or reject the entire batch."""
        np = self._np
        try:
            batch = self._tokenizer.encode_batch([(query, text) for text in assertions])
            inputs = {
                "input_ids": np.asarray([item.ids for item in batch], dtype=np.int64),
                "attention_mask": np.asarray([item.attention_mask for item in batch], dtype=np.int64),
            }
            if self._type_ids:
                inputs["token_type_ids"] = np.asarray([item.type_ids for item in batch], dtype=np.int64)
            scores = self._session.run([self._output], inputs)[0]
        except Exception as exc:
            # Tokenizers and native inference have no shared exception base.
            raise RuntimeError("Local ONNX reranking failed") from exc
        if scores.shape != (len(assertions), 1) or not np.isfinite(scores).all():
            raise ValueError("Invalid ONNX reranking scores")
        return [float(x) for x in scores[:, 0]]
