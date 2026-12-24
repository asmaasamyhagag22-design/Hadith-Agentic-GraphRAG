"""No network: verify the two OpenAI transports and cache-only search fallback."""
from unittest.mock import Mock

import pytest

from src import answer, openai_generation
from src.agent import run_agent


def reply(*output):
    data = {"status": "completed", "output": list(output), "usage": {"total_tokens": 12}}
    return Mock(is_success=True, json=Mock(return_value=data))


def message(text):
    return reply({"type": "message", "content": [{"type": "output_text", "text": text}]})


@pytest.fixture
def post(monkeypatch):
    monkeypatch.setenv("MUSNAD_PROVIDER", "openai")
    monkeypatch.setenv("OPENAI_API_KEY", "fake-test-key")
    mock = Mock()
    monkeypatch.setattr(openai_generation.httpx, "post", mock)
    return mock


def test_text_history_and_usage(post):
    post.return_value = message("إجابة")
    log = []
    token = openai_generation.usage_log.set(log)
    try:
        assert answer.generate("تصحيح", "تعليمات", [("user", "س"), ("model", "ج")]) == "إجابة"
    finally:
        openai_generation.usage_log.reset(token)
    body = post.call_args.kwargs["json"]
    assert [m["role"] for m in body["input"]] == ["user", "assistant", "user"]
    assert body["store"] is False and "fake-test-key" not in str(body)
    assert log == [{"total_tokens": 12}]


def test_tool_round_trip_preserves_call_id_and_refuses_free_text(post, monkeypatch):
    monkeypatch.setenv("MUSNAD_VERIFICATION", "on")
    post.side_effect = [
        reply({"type": "function_call", "call_id": "call_1", "name": "search_hadith",
               "arguments": '{"query":"سؤال"}'}),
        message("نص بلا دليل"),
    ]
    out = run_agent("سؤال", None, search_fn=lambda q, k: [])
    assert out["answer"] == answer.REFUSAL and not out["agent_fallback"]
    assert post.call_count == 2
    body = post.call_args.kwargs["json"]
    assert body["input"][-1]["type"] == "function_call_output"
    assert body["input"][-1]["call_id"] == body["input"][-2]["call_id"] == "call_1"
    assert len(body["tools"]) == 2


def test_no_credentials_in_error(post):
    post.return_value = Mock(is_success=False, status_code=401)
    post.return_value.json.return_value = {"error": {"message": "fake-test-key", "code": "denied"}}
    with pytest.raises(RuntimeError, match="401") as exc:
        answer.generate("س")
    assert "fake-test-key" not in str(exc.value)


def test_cache_only_retrieval_isolated_from_vertex(monkeypatch):
    import numpy as np
    from src.retrieve import UpgradedRetriever
    from google import genai
    monkeypatch.setattr(genai, "Client", Mock(side_effect=AssertionError("No Vertex")))
    fallback = Mock()
    fallback.search.return_value = ["local"]
    v = np.array([1., 0.])
    r = UpgradedRetriever(matn_vectors=np.array([v]), query_vec_cache={"س": v},
                           chunk_ids=["9_0"], chunk_lookup={"9_0": {
                               "id": "9_0", "text": "نص", "metadata": {"hadith_number": 9}}},
                           fallback_retriever=fallback)
    r.cache_only = True
    assert r.search("س")[0]["hadith_id"] == 9
    assert r.get_query_embedding("غير محفوظ") is None
    assert r.search("غير محفوظ") == ["local"]
