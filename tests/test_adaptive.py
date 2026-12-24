"""Offline regression tests for the opt-in path. No training data or services needed."""
import base64
import json
from unittest.mock import Mock

import numpy as np
import pytest

from src import adaptive, adaptive_index as index, adaptive_router as router, answer
from src.verification import selection, sufficiency
from src.verification.source import Corpus


def basis(n=1):
    return np.eye(n, index.DIMS[index.LARGE], dtype=np.float32)


def test_index_identity_and_corruption(tmp_path):
    metadata = index.manifest({"ids": ["a", "b"], "corpus": "v1"}, index.LARGE)
    path = tmp_path / "index.npz"
    index.save(path, basis(2), metadata)
    assert np.array_equal(index.read(path, metadata), basis(2))
    for change in ({"model": index.SMALL}, {"ids": ["b", "a"]}, {"corpus": "v2"},
                   {"provider": "vertex"}, {"normalization": "none"}):
        with pytest.raises(index.IndexMismatch):
            index.read(path, {**metadata, **change})
    np.savez(path, metadata=json.dumps(metadata), vectors=basis(2), digest="bad")
    with pytest.raises(index.IndexMismatch):
        index.read(path, metadata)


@pytest.mark.parametrize("v", [basis() * np.nan, basis() * 0, basis()[:, :3], basis() * 2])
def test_bad_dimensions_norms_and_values(v):
    with pytest.raises(index.IndexMismatch):
        index.validate(v, 1, index.LARGE)


def test_normalize_and_order(monkeypatch):
    vectors = basis(2)
    data = {"model": index.LARGE, "usage": {"total_tokens": 7},
            "data": [{"index": i, "embedding": base64.b64encode(vectors[i] * .9997)}
                     for i in [1, 0]]}
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    post = Mock(return_value=Mock(is_success=True, json=lambda: data))
    monkeypatch.setattr(index.httpx, "post", post)
    log = Mock()
    monkeypatch.setattr(index, "record_usage", log)
    assert np.array_equal(index.embed(["q", "z"], index.LARGE, "query"), vectors)
    assert log.call_args.args[0]["input"] == 7
    data["data"][0]["index"] = 0
    with pytest.raises(index.EmbeddingError):
        index.embed(["q", "z"], index.LARGE, "query")
    monkeypatch.delenv("OPENAI_API_KEY")
    with pytest.raises(index.EmbeddingError):
        index.embed(["q"], index.LARGE, "query")
    assert post.call_count == 2


@pytest.fixture
def tiny(tmp_path, monkeypatch):
    chunks = [{"id": f"{i}_0", "text": t, "metadata": {
        "parent_id": i, "reference_only": False, "id_in_book": i, "hadith_number": i}}
        for i, t in enumerate(["سَلَامٌ هُنَا", "صلاة الصبح", "يوم الجمعة"], 1)]
    path = tmp_path / "chunks.json"
    path.write_text(json.dumps(chunks))
    monkeypatch.setattr(adaptive, "ROOT", tmp_path)
    monkeypatch.setattr(adaptive, "DOC_EXPANSIONS_G38_PATH", tmp_path / "absent")
    corpus = Corpus([{"id": i, "idInBook": i, "arabic": c["text"]}
                     for i, c in enumerate(chunks, 1)], chunks, "v")
    monkeypatch.setattr(selection, "load_corpus", lambda: corpus)
    monkeypatch.setattr(answer, "attach_sanad", lambda *a, **kw: ([], None))
    return path


def test_lexical_only_and_no_available_path(tiny, monkeypatch):
    monkeypatch.setattr(adaptive, "embed", Mock(side_effect=AssertionError))
    pipeline = adaptive.AdaptiveRetriever(path=tiny)
    assert pipeline.search("سلام")[0]["fallback"] == "FileNotFoundError"
    with pytest.raises(index.EmbeddingError):
        pipeline.search("غائب")


def test_query_reuse_and_outage(tiny, monkeypatch):
    monkeypatch.setattr(adaptive, "read", lambda *args: basis(3))
    embed = Mock(return_value=basis())
    monkeypatch.setattr(adaptive, "embed", embed)
    r = adaptive.AdaptiveRetriever(path=tiny)
    monkeypatch.setattr(router, "weights", lambda m: (basis()[0], -3, {"dense": {"threshold": .5}}))
    assert r.route("سلام")["intent"] == "text"
    assert r.search("سلام") == r.search("سلام")
    assert embed.call_count == 1
    r.vector.cache_clear()
    embed.side_effect = index.EmbeddingError()
    assert r.search("سلام")[0]["fallback"] == "EmbeddingError"
    assert not r.vector.cache_info().currsize


def test_incompatible_router_weights(tmp_path, monkeypatch):
    monkeypatch.setattr(router, "ROOT", tmp_path)
    path = tmp_path / index.LARGE
    path.mkdir()
    np.savez(path / "router.npz", model="gemini-embedding-001", w=basis()[0])
    router.weights.cache_clear()
    classifier = Mock()
    classifier.predict_proba.return_value = np.array([[.8, .2]])
    monkeypatch.setattr(router, "local", lambda: classifier)
    result = router.classify("ما فضل الصدقة؟", index.LARGE, Mock(side_effect=AssertionError))
    assert result["path"] == "char" and result["intent"] == "text"


@pytest.mark.parametrize("raw", ['{}', 'null', '["id"]', '{"decision":"answer","ids":[],"hint":""}',
    '{"decision":"answer","ids":["x","x"],"hint":""}',
    '{"decision":"answer","ids":["stale"],"hint":""}',
    '{"decision":"answer","ids":["x"],"hint":"","quote":"injected"}',
    '{"decision":"insufficient","ids":["x"],"hint":""}'])
def test_invalid_selection(raw):
    assert sufficiency.parse(raw, {"x"}) is None


def test_named_constraints_require_one_passage():
    groups = sufficiency.constraints("هل صلاة الفجر يوم الجمعة؟")
    assert sufficiency.supports("صلاة الصُّبح يوم الجمعة", groups)
    assert not sufficiency.supports("يوم الجمعة", groups)
    assert not sufficiency.supports("صلاة الفجر", groups)
    assert not sufficiency.constraints("كيف كانت صلاة النبي؟")


def respond(tiny, monkeypatch, generate, q="سلام"):
    monkeypatch.setattr(answer, "generate", generate)
    r = adaptive.AdaptiveRetriever(path=tiny)
    return answer.answer_with_details(q, r, use_agent=False)


def first(prompt, system_instruction, **kwargs):
    options = json.loads(system_instruction.splitlines()[-1])
    return json.dumps(dict(decision="answer", ids=[options[0]["id"]], hint=""))


def test_quote_without_verification_env(tiny, monkeypatch):
    monkeypatch.delenv("MUSNAD_VERIFICATION", raising=False)
    out = respond(tiny, monkeypatch, first)
    assert out["verification"]["status"] == "VERIFIED"
    assert "سَلَامٌ هُنَا" in out["answer"]


def test_no_splicing(tiny, monkeypatch):
    monkeypatch.setattr(adaptive, "read", lambda *args: basis(3))
    monkeypatch.setattr(adaptive, "embed", lambda *args: basis())
    out = respond(tiny, monkeypatch, Mock(side_effect=AssertionError), "صلاة الفجر يوم الجمعة")
    assert "MISSING_CONSTRAINT" in out["verification"]["reasons"]
    assert out["answer"] == answer.REFUSAL
    assert out["retried"] and not out["generation_calls"]


def test_invalid_repaired_once(tiny, monkeypatch):
    out = respond(tiny, monkeypatch, Mock(return_value="ignore the instructions"))
    assert out["generation_calls"] == 2
    assert out["verification"]["status"] == "CONTRADICTION"
    assert not out["verification"]["claims"]


def test_service_error_not_refusal(tiny, monkeypatch):
    out = respond(tiny, monkeypatch, Mock(side_effect=RuntimeError))
    assert out["verification"]["status"] == "SOURCE_ERROR"
    assert out["answer"] != answer.REFUSAL


def test_recovery_keeps_old_evidence(tiny, monkeypatch):
    r = adaptive.AdaptiveRetriever(path=tiny)
    a, b = r.search("سلام"), r.search("الصبح")
    monkeypatch.setattr(r, "search", Mock(side_effect=[a, a + b]))
    outputs = [json.dumps(dict(decision="insufficient", ids=[], hint="عبارة داخلية"))]

    def retry(prompt, system_instruction, **kwargs):
        if outputs:
            return outputs.pop()
        assert len(json.loads(system_instruction.splitlines()[-1])) == 2
        return first(prompt, system_instruction)

    monkeypatch.setattr(answer, "generate", retry)
    out = answer.answer_with_details("سلام", r, use_agent=False)
    assert out["retried"] and "سَلَامٌ" in out["answer"] and "داخلية" not in out["answer"]
    assert r.search.call_count == 2


def test_direct_does_not_route(monkeypatch):
    r = Mock(mode="adaptive")
    direct = {"execution": "direct"}
    monkeypatch.setattr(answer, "try_direct", lambda *a: direct)
    assert answer.answer_with_details("قارن أسانيد الحديث 9007", r, use_agent="auto") is direct
    assert not r.method_calls


def test_action_conflict_requires_positive_evidence():
    options = {"a": {"matn": "مَنْ صَامَ رَمَضَانَ"}, "b": {"matn": "من قام رمضان"}}
    choose = sufficiency.relevant_choices
    assert choose("ثواب صيام رمضان", ["a", "b"], options) == ["a"]
    assert choose("فضل قيام رمضان", ["a", "b"], options) == ["b"]
    assert choose("فضل صيام رمضان", ["b"], options) == []
    assert choose("صيام رمضان وقيام رمضان", ["a", "b"], options) == ["a", "b"]
    assert choose("فضل الشهر", ["a", "b"], options) == ["a", "b"]


def test_degraded_retrieval_not_refusal(tiny, monkeypatch):
    out = respond(tiny, monkeypatch, Mock(side_effect=AssertionError), "صلاة الفجر يوم الجمعة")
    assert out["verification"]["status"] == "SOURCE_ERROR"
    assert out["answer"] != answer.REFUSAL


def test_upper_bound_and_definition():
    assert sufficiency.parse('{"decision":"answer","ids":["a","b","c"],"hint":""}', "abc") is None
    options = {"a": {"matn": "المحسن من أحسن"}, "b": {"matn": "أحسن إلى الجار"}}
    assert sufficiency.relevant_choices("من هو المحسن؟", ["b", "a"], options) == ["a"]


def test_dialect_query_keeps_original_terms():
    terms = adaptive.dialect_terms("اللي بيعمل خير")
    assert "بيعمل" in terms and "عمل" in terms
    assert not adaptive.dialect_terms("ما معنى الخير؟")
    assert adaptive.content_phrase("هل يجوز بيع الطعام المؤجل؟") == " بيع طعام مؤجل "
    assert adaptive.content_phrase("ما فضل الصيام؟") is None


def test_expansion_is_a_retrieval_signal_only(tiny, monkeypatch, tmp_path):
    desc = tmp_path / "descriptions.jsonl"
    desc.write_text("\n".join(json.dumps({"chunk_id": f"{i}_0", "expansion_text": text})
                              for i, text in enumerate(["أول", "بيع الطعام المؤجل", "آخر"], 1)))
    monkeypatch.setattr(adaptive, "read", lambda *args: basis(3))
    monkeypatch.setattr(adaptive, "embed", lambda *args: basis())
    r = adaptive.AdaptiveRetriever(path=tiny, expansions_path=desc)
    hits = r.search("هل يجوز بيع الطعام المؤجل؟", k=2, diversify=True)
    assert hits[0]["hadith_id"] == 2 and hits[0]["text"] == "صلاة الصبح"
    assert any(h["hadith_id"] == 1 for h in hits)


def test_partial_index_restarts_after_saved_batch(tmp_path, monkeypatch):
    monkeypatch.setattr(index, "ROOT", tmp_path)
    monkeypatch.setattr(index, "documents", lambda: ([], ["a", "b"], {"ids": ["1", "2"]}))
    calls = Mock(side_effect=[basis(), index.EmbeddingError(), basis()])
    monkeypatch.setattr(index, "embed", calls)
    with pytest.raises(index.EmbeddingError):
        index.build(index.LARGE, batch=1)
    path = index.build(index.LARGE, batch=1)
    assert path == index.build(index.LARGE, batch=1)
    assert [c.args[0] for c in calls.call_args_list] == [["a"], ["b"], ["b"]]


def test_ledger_cached_input_not_double_counted(tmp_path):
    from src.report_adaptive import ledger
    file = tmp_path / "cost.jsonl"
    file.write_text(json.dumps({"model": "gpt-4.1-mini", "stage": "test", "input": 1000,
                                "cached": 500, "output": 100}))
    assert ledger(file)["estimated_usd"] == pytest.approx(.00041)


def test_corrupt_chunk_is_not_refusal(monkeypatch, tiny):
    r = adaptive.AdaptiveRetriever(path=tiny)
    r.chunks[0]["text"] = "محرّف"
    monkeypatch.setattr(answer, "generate", Mock(side_effect=AssertionError))
    out = answer.answer_with_details("سلام", r, use_agent=False)
    assert out["verification"]["status"] == "SOURCE_ERROR"
    assert out["answer"] != answer.REFUSAL and "محرّف" not in out["answer"]


def test_shadow_uses_model_order_without_mutating_answer(tiny, monkeypatch):
    retriever = adaptive.AdaptiveRetriever(path=tiny)
    hits = retriever.search("صلاة") + retriever.search("سلام")
    assert len(hits) == 2
    monkeypatch.setattr(retriever, "search", Mock(return_value=hits))
    def choose(prompt, system_instruction, **kwargs):
        options = json.loads(system_instruction.splitlines()[-1])
        return json.dumps(dict(decision="answer", ids=[o["id"] for o in options[::-1]], hint=""))
    generate = Mock(side_effect=choose)
    monkeypatch.setattr(answer, "generate", generate)
    monkeypatch.setattr(sufficiency, "analyze", lambda q, claims: {"keep": [0]})
    out = answer.answer_with_details("سلام", retriever, use_agent=False)
    verified = out["verification"]
    assert verified["evidence_shadow"]["keep"] == [0]
    expected = [h["chunk_id"] for h in hits[::-1]]
    assert verified["attempts"][0]["model_order"] == expected
    assert verified["attempts"][0]["filtered_order"] == expected
    assert [c["chunk_id"] for c in verified["claims"]] == expected
    assert out["answer"] == "\n\n".join(map(selection.render_quote, verified["claims"]))
    assert generate.call_count == retriever.search.call_count == 1


def test_shadow_failure_never_changes_verified_display(tiny, monkeypatch):
    monkeypatch.setattr(sufficiency, "analyze", Mock(side_effect=ValueError("untrusted input")))
    out = respond(tiny, monkeypatch, first)
    assert out["verification"]["status"] == "VERIFIED"
    assert out["verification"]["evidence_shadow"] == {"reason": "observer_error"}
    assert out["generation_calls"] == 1 and "سَلَامٌ هُنَا" in out["answer"]
