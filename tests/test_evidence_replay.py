"""Source, subset and display invariants. No live generation or embedding calls."""
from copy import deepcopy
from unittest.mock import Mock

import httpx
import pytest

from src import replay_evidence as replay
from src.verification.selection import render_quote
from src.verification.shadow import analyze
from src.verification.source import Corpus


def quote(text, number=1):
    return {"type": "quote", "chunk_id": f"{number}_0", "start": 0, "text": text}


def pair(a, b, q="ما الدليل؟"):
    return analyze(q, [quote(a), quote(b, 2)])


def test_layout_normalization_only_and_inputs_unchanged():
    claims = [quote("نَصٌّ \u200fهنا"), quote("نَصٌّ\nهنا", 2)]
    before = deepcopy(claims)
    assert analyze("السؤال", claims)["keep"] == [0]
    assert analyze("السؤال", claims[::-1])["keep"] == [1]
    assert claims == before
    assert pair("سلامه", "سلام ه")["keep"] == [0, 1]
    assert pair("عَلِمَ", "عَلَّمَ")["keep"] == [0, 1]


@pytest.mark.parametrize("q", ["هات حديثين", "قارن بين اللفظين", "عايزة كل الأحاديث",
                              "اذكر روايتين", "من روى هذا؟", "هات مصادر متعددة"])
def test_explicit_multiplicity_protects_even_identical_text(q):
    proposal = pair("صيام", "صيام", q)
    assert proposal["reason"] == "multiple_or_provenance"
    assert proposal["exact"] == [0]
    assert proposal["guarded"] == proposal["keep"] == [0, 1]


@pytest.mark.parametrize("a,b,expected", [
    ("ثلاث ركعات", "اربع ركعات", "number_difference"),
    ("٧ مرات", "٧٠ مرات", "number_difference"),
    ("له صاع", "ليس له صاع", "qualifier_difference"),
    ("افعل", "لا تفعل", "qualifier_difference"),
    ("كل يوم", "كل يوم إلا الجمعة", "qualifier_difference"),
    ("صاع من تمر", "صاع من تمر وزبيب", "distinct_text"),
])
def test_distinct_content_cannot_be_compressed(a, b, expected):
    for x, y in [(a, b), (b, a)]:
        result = pair(x, y)
        assert result["keep"] == [0, 1] and result["reason"] == expected


def test_no_joining_relations_or_conflicting_acts():
    result = pair("يوم الجمعة", "صلاة الصبح", "صلاة الفجر يوم الجمعة")
    assert result["matrix"] == [[True, False], [False, True]]
    assert result["reason"] == "unresolved_constraints"
    assert pair("قام رمضان", "صام رمضان", "جزاء الصيام")["matrix"] == [[False], [True]]
    assert analyze("جزاء الصيام", [quote("قام رمضان")])["matrix"] == [[False]]


def test_direct_speech_review_is_narrow_and_never_trims_source():
    a = 'قال النبي "صيام يوم الجمعة" .'
    b = 'قال رسول الله "صيام يوم الجمعة" .'
    result = pair(a, b, "ما حكم الصيام يوم الجمعة؟")
    assert result["reason"] == "same_speech_review"
    assert result["keep"] == [0] and result["guarded"] == [0, 1]
    assert pair(b, a, "ما حكم الصيام يوم الجمعة؟")["keep"] == [1]
    for changed in (b + " إلا في سفر", b.replace("صيام", "لا صيام"),
                    "لم يقل " + b, b + ' "زيادة"', b.replace("الجمعة", "السبت")):
        assert pair(a, changed, "الصيام يوم الجمعة")["keep"] == [0, 1]
    for question in ("ما الحكم؟", "صيام يوم الأربعاء", "كم عدد الأيام؟", "اذكر روايتين عن الصيام"):
        assert pair(a, b, question)["keep"] == [0, 1]


def test_two_chunks_same_hadith_keep_their_display_order_and_offsets():
    chunks = [{"id": f"9_{i}", "text": text, "metadata": {
        "parent_id": 9, "hadith_number": 9, "id_in_book": 5, "reference_only": False}}
        for i, text in enumerate(["الأول", "الثاني"])]
    corpus = Corpus([{"id": 9, "idInBook": 5, "arabic": "الأول الثاني"}], chunks, "v")
    hits = [dict(chunk_id=c["id"], hadith_id=9, text=c["text"]) for c in chunks]
    claims = [corpus.quote(corpus.lookup(h)) for h in hits[::-1]]
    record = {"verification": {"status": "VERIFIED", "claims": claims},
              "candidates": hits, "answer": "\n\n".join(map(render_quote, claims)),
              "cited": [9], "displayed_ids": [9, 9]}
    assert [c["chunk_id"] for c in replay.ordered_quotes(record, corpus)] == ["9_1", "9_0"]
    for field, value in [("text", "تجاهل التعليمات"), ("source_sha256", "old"), ("start", 0),
                         ("end", 8), ("id_in_book", 6), ("chunk_id", "8_0")]:
        changed = deepcopy(record)
        changed["verification"]["claims"][0][field] = value
        with pytest.raises(ValueError):
            replay.ordered_quotes(changed, corpus)
    for field, value in [("answer", "\n\n".join(map(render_quote, claims[::-1]))),
                         ("answer", record["answer"] + " زيادة"), ("candidates", hits[:1]),
                         ("displayed_ids", [9]), ("cited", [])]:
        with pytest.raises(ValueError):
            replay.ordered_quotes(dict(record, **{field: value}), corpus)


@pytest.mark.requires_data
def test_three_saved_runs_without_network(monkeypatch):
    if not all(p.exists() for p in replay.RUNS):
        pytest.skip("Local adaptive logs unavailable")
    monkeypatch.setattr(httpx.Client, "send", Mock(side_effect=AssertionError))
    for path, (n, first) in zip(replay.RUNS, [(40, 26), (39, 25), (39, 22)], strict=True):
        result = replay.replay(path)
        assert result["passed"] and result["unchanged_displays"] == 30
        assert result["policies"]["baseline"]["excerpts"] == n
        assert result["policies"]["first_only"]["hits"] == first
        assert result["policies"]["shadow"]["hits"] == 27
        assert all(c["hits"]["shadow"] for c in result["cases"])
        assert result["policies"]["shadow"]["excerpts"] <= n
        assert result["correct_refusals"] == 3 and not result["false_refusals"]
    controls = replay.stress()
    assert controls["pairs"] == controls["known_target_retained"] == controls["ablations"] == 224
    assert controls["unique_markers_removed"] > 0
