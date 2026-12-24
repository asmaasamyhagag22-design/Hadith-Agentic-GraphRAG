"""Offline Gemini Developer API tests. Never inspect real credentials or send text."""
from unittest.mock import Mock

import httpx
import numpy as np
import pytest

from src import adaptive_index as idx, adaptive_router, import_vertex_index, pipeline
from src import studio_embeddings as studio
from src.report_adaptive import ledger


@pytest.fixture
def transport(monkeypatch, tmp_path):
    monkeypatch.setenv("GEMINI_API_KEY", "not-a-real-key")
    monkeypatch.setenv("GOOGLE_GENAI_USE_VERTEXAI", "true")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setattr(studio, "USAGE_DIR", tmp_path)
    mock = Mock()
    monkeypatch.setattr(studio.httpx, "post", mock)
    return mock


@pytest.mark.parametrize("model", idx.GEMINI_MODELS)
@pytest.mark.parametrize("purpose", ["index", "query", "router_train", "retrieval_synthetic_eval"])
def test_studio_batch_contract(transport, tmp_path, model, purpose):
    inputs = ["س١", "س٢"]
    vectors = np.eye(2, 3072, dtype=np.float32)
    resp = {"embeddings": [{"values": (r*2).tolist()} for r in vectors]}
    if model == idx.GEMINI_2:
        resp["usageMetadata"] = {"promptTokenCount": 50}
    transport.return_value = httpx.Response(200, json=resp)
    assert np.array_equal(idx.embed(inputs, model, purpose), vectors)
    args, kwargs = transport.call_args
    assert args[0] == f"https://generativelanguage.googleapis.com/v1beta/models/{model}:batchEmbedContents"
    assert kwargs["headers"] == {"x-goog-api-key": "not-a-real-key"}
    requests = kwargs["json"]["requests"]
    assert len(requests) == 2
    for item, text in zip(requests, inputs, strict=True):
        assert item["model"] == "models/" + model
        assert item["outputDimensionality"] == 3072
        if model == idx.GEMINI_001:
            assert item["taskType"] == ("RETRIEVAL_DOCUMENT" if purpose == "index" else "RETRIEVAL_QUERY")
        else:
            assert "taskType" not in item
            text = ("title: none | text: " if purpose == "index" else "task: search result | query: ") + text
        assert item["content"] == {"parts": [{"text": text}]}
    log = tmp_path / "usage.jsonl"
    assert "not-a-real-key" not in log.read_text() and "س" not in log.read_text()
    report = ledger(log)
    assert report["google_unmetered_texts"] == (2 if model == idx.GEMINI_001 else 0)
    assert report["google_metered_paid_equivalent_usd"] == (0 if model == idx.GEMINI_001 else .00001)


@pytest.mark.parametrize("values", [[], [1]*3072, [0]*3072, [2]*1024])
def test_no_merged_or_invalid_vectors(transport, values):
    transport.return_value = httpx.Response(200, json={"embeddings": [{"values": values}]})
    with pytest.raises(idx.EmbeddingError):
        idx.embed(["a", "b"] if len(values) and values[0] == 1 else ["a"], idx.GEMINI_2, "query")


def test_rate_limit_and_safe_error(transport, monkeypatch):
    transport.return_value = httpx.Response(429, json={"error": {"details": [
        {"violations": [{"quotaId": "RequestsPerDay-FreeTier"}]}]}})
    with pytest.raises(idx.EmbeddingError, match="daily"):
        idx.embed(["a"], idx.GEMINI_2, "index")
    with pytest.raises(idx.EmbeddingError, match="HTTP 429"):
        idx.embed(["a"], idx.GEMINI_2, "query")
    assert transport.call_count == 2
    monkeypatch.delenv("GEMINI_API_KEY")
    with pytest.raises(idx.EmbeddingError, match="Missing"):
        idx.embed(["a"], idx.GEMINI_2, "query")
    assert transport.call_count == 2


def test_retry_after(transport, monkeypatch):
    transport.side_effect = [
        httpx.Response(429, json={"error": {"details": [{"retryDelay": "2.2s"}]}}),
        httpx.Response(200, json={"embeddings": [{"values": [2]*3072}]})]
    sleep = Mock()
    monkeypatch.setattr(studio.time, "sleep", sleep)
    idx.embed(["a"], idx.GEMINI_001, "index")
    sleep.assert_called_once_with(3.2)


def test_batch_limit_and_model_boundaries(monkeypatch, tmp_path):
    calls = []
    def fake(texts, model, purpose):
        calls.append(len(texts))
        return np.zeros((len(texts), 3072))
    monkeypatch.setattr(adaptive_router, "embed", fake)
    assert len(adaptive_router.batch_vectors(["q"]*224, idx.GEMINI_2, "test")) == 224
    assert calls == [100, 100, 24]
    meta = {"ids": ["a"]}
    path = tmp_path / "index.npz"
    idx.save(path, np.eye(1, 3072, dtype=np.float32), idx.manifest(meta, idx.GEMINI_001))
    for model in (idx.GEMINI_2, idx.LARGE):
        with pytest.raises(idx.IndexMismatch):
            idx.read(path, idx.manifest(meta, model))


def test_migration_refuses_misaligned_snapshot(monkeypatch):
    matrix = np.eye(40, 3072, dtype=np.float32)
    def simulate(texts, model, stage):
        assert stage == "compatibility" and model == idx.GEMINI_001
        return matrix[[int(t) for t in texts]].copy()
    monkeypatch.setattr(import_vertex_index, "embed", simulate)
    texts = list(map(str, range(40)))
    texts[-1] = "5"
    assert import_vertex_index.verify_sample(matrix, texts, [39])["checked"] == 32
    assert np.array_equal(matrix[39], matrix[5])
    with pytest.raises(idx.IndexMismatch):
        import_vertex_index.verify_sample(matrix, texts[::-1], [])


def test_provider_independence(monkeypatch):
    from src import adaptive
    monkeypatch.setenv("MUSNAD_EMBEDDING_MODEL", idx.GEMINI_001)
    monkeypatch.setenv("MUSNAD_PROVIDER", "openai")
    fake = Mock()
    monkeypatch.setattr(adaptive, "AdaptiveRetriever", fake)
    pipeline.build_pipeline(mode="adaptive")
    assert fake.call_args.kwargs["model"] == idx.GEMINI_001
    pipeline.build_pipeline(mode="adaptive", embedding_model=idx.LARGE)
    assert fake.call_args.kwargs["model"] == idx.LARGE
    with pytest.raises(ValueError):
        pipeline.build_pipeline(mode="adaptive", embedding_model="../../wrong")


def test_colloquial_narrator_routes_without_vector():
    for q in ("مين الصحابي اللي نقل لنا حديث كذا؟", "مين اللي روى حديث كذا؟"):
        result = adaptive_router.classify(q, idx.GEMINI_001, Mock(side_effect=AssertionError))
        assert result["intent"] == "chain" and result["path"] == "rule"
    assert not adaptive_router.chain_rule("مين له أجر الصدقة؟")


@pytest.mark.parametrize("outage", ["lexical", "missing"])
def test_degraded_search_must_not_bind_a_chain(outage):
    from types import SimpleNamespace
    from src.agent import run_agent
    call = SimpleNamespace(name="search_hadith", args={"query": "عبارة"})
    reply = SimpleNamespace(text="", function_calls=[call])
    retriever = SimpleNamespace(mode="adaptive")
    def search(*args):
        if outage == "missing":
            raise idx.EmbeddingError()
        return [{"chunk_id": "9_0", "hadith_id": 9, "fallback": "EmbeddingError"}]
    out = run_agent("مين اللي روى الحديث؟", retriever, generate_fn=Mock(return_value=reply),
                    search_fn=search, isnad_fn=Mock(side_effect=AssertionError),
                    fallback_fn=Mock(side_effect=AssertionError))
    assert out["verification"]["status"] == "SOURCE_ERROR"
    assert out["verification"]["reasons"] == ["DEGRADED_RETRIEVAL"]
    assert not out["verification"]["claims"] and not out["sanad"]
