"""Offline CPU encoder for local Transformer ONNX exports with mean pooling."""

from __future__ import annotations

import importlib
import os
import threading
import weakref
from pathlib import Path
from typing import Any

# A multi-space MCP server can load the same large CPU graph for every
# namespace. Share only the runtime session while at least one provider is
# alive. Tokenizers, prefix settings, inputs and vector stores remain local.
_SESSIONS: weakref.WeakValueDictionary[tuple[object, ...], Any] = weakref.WeakValueDictionary()
_SESSION_LOCK = threading.Lock()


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
        max_length: int = 256,
        query_max_length: int | None = None,
        threads: int = 2,
        revision: str = "1",
    ):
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
        root = Path(model).expanduser().resolve()
        tokenizer_path = root / "tokenizer.json"
        graph = root / "onnx" / "model.onnx"
        if not graph.is_file():
            graph = root / "model.onnx"
        if not tokenizer_path.is_file() or not graph.is_file():
            raise ValueError("embedding.model must be a local directory with tokenizer.json and an ONNX model")
        try:
            ort = importlib.import_module("onnxruntime")
            tokens = importlib.import_module("tokenizers")
            self._np = importlib.import_module("numpy")
        except ImportError as exc:
            raise ImportError("Local ONNX embeddings require onnxruntime, tokenizers and numpy") from exc

        self._session = _cpu_session(ort, graph, threads, revision)
        inputs = {node.name: node.type for node in self._session.get_inputs()}
        self._type_ids = "token_type_ids" in inputs
        if set(inputs) - {"token_type_ids"} != {"input_ids", "attention_mask"} or set(inputs.values()) != {
            "tensor(int64)"
        }:
            raise ValueError("Unsupported ONNX inputs for a local text embedding model")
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
        self._size = vector_size
        self._query_prefix = query_prefix
        self._document_prefix = document_prefix
        # Keep projections isolated when moving models, changing input formatting,
        # or replacing files in place. Explicit revision still covers sidecars.
        self.identity = (
            "onnx-mean-v1",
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

    def _encode(self, text: str, tokenizer: Any) -> list[float]:
        np = self._np
        try:
            tokens = tokenizer.encode(text)
        except Exception as exc:
            # The Rust tokenizer exposes some failures as a plain Exception.
            raise RuntimeError("Local embedding tokenization failed") from exc
        inputs: dict[str, Any] = {
            "input_ids": np.asarray([tokens.ids], dtype=np.int64),
            "attention_mask": np.asarray([tokens.attention_mask], dtype=np.int64),
        }
        if self._type_ids:
            inputs["token_type_ids"] = np.asarray([tokens.type_ids], dtype=np.int64)
        try:
            hidden = self._session.run([self._output], inputs)[0]
        except Exception as exc:
            # Bindings raise several native exception types outside the Python
            # driver hierarchy. Isolate inference failure from durable writes.
            raise RuntimeError("Local ONNX embedding inference failed") from exc
        mask = inputs["attention_mask"]
        if hidden.shape != (*mask.shape, self._size):
            raise ValueError("Unexpected ONNX output shape")
        # Normalizing the masked sum gives the same direction as a masked mean.
        vector = (hidden.astype(np.float32) * mask.astype(np.float32)[:, :, None]).sum(axis=1)[0]
        norm = float(np.linalg.norm(vector))
        if not np.isfinite(norm) or norm <= 0:
            raise ValueError("ONNX embedding must be finite and nonzero")
        return [float(value) for value in vector / norm]
