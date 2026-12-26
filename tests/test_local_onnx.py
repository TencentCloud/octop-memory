"""A tiny deterministic graph stand-in. No models, downloads or remote services."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from octop_memory.storage.vector.onnx import OnnxEmbeddingProvider, OnnxReranker


@pytest.fixture
def encoder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    np = pytest.importorskip("numpy")
    (tmp_path / "onnx").mkdir()
    (tmp_path / "onnx/model.onnx").write_bytes(b"fake")
    (tmp_path / "tokenizer.json").write_text("{}")
    state = SimpleNamespace(
        path=str(tmp_path),
        calls=[],
        lengths=[],
        kinds=["input_ids", "attention_mask", "token_type_ids"],
        hidden=np.asarray([[[3, 0], [0, 4], [1000, 2000]]], dtype=np.float32),
        shape=[None, None, 2],
        input_shape=[None, None],
        error="",
    )

    class Session:
        def __init__(self, path: str, *, sess_options: Any, providers: list[str]) -> None:
            assert Path(path).is_file() and providers == ["CPUExecutionProvider"]
            assert sess_options.inter_op_num_threads == 1
            assert sess_options.intra_op_num_threads == 2

        def get_inputs(self) -> list[Any]:
            return [SimpleNamespace(name=k, type="tensor(int64)", shape=state.input_shape) for k in state.kinds]

        def get_outputs(self) -> list[Any]:
            return [SimpleNamespace(name="tokens", shape=state.shape, type="tensor(float)")]

        def run(self, names: list[str], arrays: dict[str, Any]) -> list[Any]:
            assert names == ["tokens"]
            assert set(arrays) == set(state.kinds)
            assert all(a.dtype == np.int64 for a in arrays.values())
            if state.error == "inference":
                raise Exception("native execution failed")
            return [state.hidden]

    class Tokenizer:
        @classmethod
        def from_file(cls, path: str) -> Tokenizer:
            assert Path(path) == tmp_path / "tokenizer.json"
            return cls()

        def no_padding(self) -> None:
            pass

        def enable_truncation(self, max_length: int) -> None:
            self.max_length = max_length

        def token_to_id(self, token: str) -> int | None:
            return 0 if token == "[PAD]" and state.error != "no_padding" else None

        def enable_padding(self, *, pad_id: int) -> None:
            assert pad_id == 0

        def encode_batch(self, pairs: list[tuple[str, str]]) -> list[Any]:
            return [self.encode(f"{query} | {text}") for query, text in pairs]

        def encode(self, text: str) -> Any:
            state.calls.append(text)
            state.lengths.append(self.max_length)
            if state.error == "tokenization":
                raise Exception("native tokenizer failed")
            if state.error == "by_length":
                count = len(text)
                return SimpleNamespace(ids=[3] * count, attention_mask=[1] * count, type_ids=[1] * count)
            if state.error == "masked_first":
                return SimpleNamespace(ids=[0, 2, 1], attention_mask=[0, 1, 1], type_ids=[0, 0, 0])
            return SimpleNamespace(ids=[1, 2, 0], attention_mask=[1, 1, 0], type_ids=[0, 0, 0])

    ort = SimpleNamespace(
        SessionOptions=lambda: SimpleNamespace(add_session_config_entry=lambda *args: None), InferenceSession=Session
    )
    monkeypatch.setitem(sys.modules, "onnxruntime", ort)
    monkeypatch.setitem(sys.modules, "tokenizers", SimpleNamespace(Tokenizer=Tokenizer))
    return state


def test_local_model_is_required(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="local directory"):
        OnnxEmbeddingProvider(str(tmp_path), 8)
    for kwargs in [{"max_length": 7}, {"threads": True}, {"query_prefix": 42}]:
        with pytest.raises(ValueError):
            OnnxEmbeddingProvider(str(tmp_path), 8, **kwargs)


@pytest.mark.parametrize("invalid", [0, 7, True, 256.0, 257, "128"])
def test_invalid_query_limit_is_rejected_before_loading(tmp_path: Path, invalid: Any) -> None:
    with pytest.raises(ValueError, match="query_max_length"):
        OnnxEmbeddingProvider(str(tmp_path), 8, query_max_length=invalid)


def test_query_limit_leaves_documents_and_collection_identity_intact(encoder: SimpleNamespace) -> None:
    base = OnnxEmbeddingProvider(encoder.path, 2)
    fast = OnnxEmbeddingProvider(encoder.path, 2, query_max_length=128)
    assert base._query_tokenizer is base._tokenizer
    assert fast._query_tokenizer is not fast._tokenizer
    assert base.identity == fast.identity
    assert base._session is fast._session
    fast.embed("before")
    fast.embed_query("short")
    fast.embed("after")
    base.embed_query("normal")
    assert encoder.lengths == [256, 128, 256, 256]


@pytest.mark.parametrize("pooling", ["last", "", None, True, ["cls"]])
def test_invalid_pooling_is_rejected_before_loading(tmp_path: Path, pooling: Any) -> None:
    with pytest.raises(ValueError, match="pooling"):
        OnnxEmbeddingProvider(str(tmp_path), 8, pooling=pooling)


def test_cls_pooling_has_a_separate_projection_and_preserves_mean_default(encoder: SimpleNamespace) -> None:
    original = OnnxEmbeddingProvider(encoder.path, 2)
    mean = OnnxEmbeddingProvider(encoder.path, 2, pooling="mean")
    first = OnnxEmbeddingProvider(encoder.path, 2, pooling="cls")
    assert original.identity == mean.identity
    assert original.identity[0] == "onnx-mean-v1"
    assert first.identity != original.identity
    assert first._session is original._session
    assert original.embed("text") == pytest.approx([0.6, 0.8])
    assert first.embed("text") == first.embed_query("topic") == [1.0, 0.0]
    encoder.error = "masked_first"
    with pytest.raises(ValueError, match="unmasked"):
        first.embed_query("topic")
    encoder.error = ""
    encoder.hidden[0, 0, :] = 0
    with pytest.raises(ValueError, match="nonzero"):
        first.embed_query("topic")


def test_cpu_mask_pooling_and_generation_identity(encoder: SimpleNamespace) -> None:
    provider = OnnxEmbeddingProvider(encoder.path, 2, document_prefix="d: ", query_prefix="q: ")
    assert provider.vector_size == 2
    assert provider.embed("document") == pytest.approx([0.6, 0.8])
    assert provider.embed_query("问题") == pytest.approx([0.6, 0.8])
    assert encoder.calls == ["d: document", "q: 问题"]
    assert (
        provider.identity == OnnxEmbeddingProvider(encoder.path, 2, document_prefix="d: ", query_prefix="q: ").identity
    )
    other = OnnxEmbeddingProvider(encoder.path, 2)
    assert other.identity != provider.identity
    (Path(encoder.path) / "tokenizer.json").write_text('{"revision":2}')
    encoder.kinds.remove("token_type_ids")
    after = OnnxEmbeddingProvider(encoder.path, 2)
    assert after.identity != other.identity
    assert after.embed_query("plain") == pytest.approx([0.6, 0.8])


def test_open_spaces_reuse_the_cpu_graph_but_not_tokenizers_or_text(encoder: SimpleNamespace) -> None:
    import gc
    import weakref

    a = OnnxEmbeddingProvider(encoder.path, 2, document_prefix="left: ")
    b = OnnxEmbeddingProvider(encoder.path, 2, query_prefix="right: ", max_length=256)
    assert a._session is b._session
    assert a._tokenizer is not b._tokenizer
    assert a.identity != b.identity
    assert a.embed("apple") == pytest.approx(b.embed_query("pear"))
    assert encoder.calls == ["left: apple", "right: pear"]
    assert b._session is not OnnxEmbeddingProvider(encoder.path, 2, revision="new")._session
    graph = Path(encoder.path) / "onnx/model.onnx"
    graph.write_bytes(b"replacement")
    assert b._session is not OnnxEmbeddingProvider(encoder.path, 2)._session
    handle = weakref.ref(a._session)
    del a, b
    gc.collect()
    assert handle() is None


def test_rejects_incompatible_and_nonfinite_outputs(encoder: SimpleNamespace) -> None:
    with pytest.raises(ValueError, match="dimensions"):
        OnnxEmbeddingProvider(encoder.path, 3)
    provider = OnnxEmbeddingProvider(encoder.path, 2)
    encoder.hidden[:] = 0
    with pytest.raises(ValueError, match="finite"):
        provider.embed("test")
    encoder.hidden[:] = float("nan")
    with pytest.raises(ValueError, match="finite"):
        provider.embed_query("test")
    encoder.hidden = encoder.hidden[:, :2, :]
    with pytest.raises(ValueError, match="shape"):
        provider.embed("test")
    encoder.kinds.append("image")
    with pytest.raises(ValueError, match="inputs"):
        OnnxEmbeddingProvider(encoder.path, 2)


@pytest.mark.parametrize("error", ["tokenization", "inference"])
def test_native_failures_are_recoverable(encoder: SimpleNamespace, error: str) -> None:
    encoder.error = error
    with pytest.raises(RuntimeError, match=error):
        OnnxEmbeddingProvider(encoder.path, 2).embed_query("test")


def test_local_reranker_validates_inputs_and_all_scores(encoder: SimpleNamespace) -> None:
    with pytest.raises(ValueError, match="threads"):
        OnnxReranker(encoder.path, threads=True)
    with pytest.raises(ValueError, match="logit"):
        OnnxReranker(encoder.path)
    encoder.shape = [1, 1]
    with pytest.raises(ValueError, match="dynamic batch"):
        OnnxReranker(encoder.path)
    encoder.shape = [None, 1]
    encoder.input_shape = [1, "length"]
    with pytest.raises(ValueError, match="dynamic batch"):
        OnnxReranker(encoder.path)
    encoder.input_shape = ["batch", "length"]
    encoder.error = "no_padding"
    with pytest.raises(ValueError, match="padding"):
        OnnxReranker(encoder.path)
    encoder.error = ""
    model = OnnxReranker(encoder.path)
    other = OnnxReranker(encoder.path)
    assert model._session is other._session and model._tokenizer is not other._tokenizer
    encoder.hidden = encoder.hidden[0, :2, :1]
    assert model.score("query", ["first", "second"]) == [3.0, 0.0]
    assert encoder.calls == ["query | first", "query | second"]
    assert encoder.lengths == [128, 128]
    with pytest.raises(ValueError, match="scores"):
        model.score("query", ["one"])
    encoder.hidden[1, 0] = float("nan")
    with pytest.raises(ValueError, match="scores"):
        model.score("query", ["one", "two"])
    for error in ("tokenization", "inference"):
        encoder.error = error
        with pytest.raises(RuntimeError, match="reranking"):
            model.score("query", ["one", "two"])


def test_query_pair_uses_one_masked_pass_with_independent_normalization(
    encoder: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    np = pytest.importorskip("numpy")
    encoder.error = "by_length"
    provider = OnnxEmbeddingProvider(encoder.path, 2, query_prefix="q", query_max_length=64)
    calls = []

    def run(names: list[str], data: dict[str, Any]) -> list[Any]:
        calls.append(data)
        return [np.array([[[3, 0], [0, 4], [90, 90]], [[0, 2], [0, 2], [0, 2]]], dtype=np.float32)]

    monkeypatch.setattr(provider._session, "run", run)
    result = provider.embed_query_pair("a", "ab")
    assert result is not None
    assert result[0] == pytest.approx([0.6, 0.8])
    assert result[1] == pytest.approx([0.0, 1.0])
    assert encoder.calls == ["qa", "qab"] and encoder.lengths == [64, 64]
    assert len(calls) == 1
    assert calls[0]["input_ids"].tolist() == [[3, 3, 0], [3, 3, 3]]
    assert calls[0]["attention_mask"].tolist() == calls[0]["token_type_ids"].tolist() == [[1, 1, 0], [1, 1, 1]]
    assert provider.embed_query_pair("a", "a" * 30) is None
    assert len(calls) == 1


def test_query_pair_optional_for_fixed_or_unpadded_exports(encoder: SimpleNamespace) -> None:
    encoder.error = "no_padding"
    assert OnnxEmbeddingProvider(encoder.path, 2).embed_query_pair("abc", "def") is None
    encoder.error = ""
    assert OnnxEmbeddingProvider(encoder.path, 2, pooling="cls").embed_query_pair("abc", "def") is None
    encoder.shape = [1, None, 2]
    fixed = OnnxEmbeddingProvider(encoder.path, 2)
    assert fixed.embed_query_pair("abc", "def") is None
    assert not encoder.calls
    assert fixed.embed_query("abc") == pytest.approx([0.6, 0.8])
    encoder.shape = [None, None, 2]
    dynamic = OnnxEmbeddingProvider(encoder.path, 2)
    with pytest.raises(ValueError, match="shape"):
        dynamic.embed_query_pair("abc", "def")
