"""Real sources as independent oracles. No calls to a model or embeddings."""
from contextlib import closing
from copy import deepcopy
import json
from types import SimpleNamespace

import pytest

from src.agent import run_agent
from src.answer import REFUSAL, attach_sanad
from src.config import GRAPH_DB_PATH, MUSLIM_JSON_PATH, PROCESSED_CHUNKS_PATH
from src.deterministic import try_direct
from src.sanad_context import context_for_local_hadith, open_graph
from src.verification.selection import Evidence
from src.verification.source import load_corpus

pytestmark = [pytest.mark.requires_data,
              pytest.mark.skipif(not (GRAPH_DB_PATH.exists() and PROCESSED_CHUNKS_PATH.exists()),
                                 reason="Requires graph and chunk store")]


def test_every_excerpt_matches_its_raw_record():
    originals = {h["id"]: h for h in json.loads(MUSLIM_JSON_PATH.read_bytes())["hadiths"]}
    parts = json.loads(PROCESSED_CHUNKS_PATH.read_bytes())
    c = load_corpus()
    checked = excluded = 0
    for part in parts:
        cid, meta = part["id"], part["metadata"]
        if meta["reference_only"]:
            assert c.excluded[cid] == "REFERENCE_ONLY"
            excluded += 1
            continue
        if cid in ("13610_1", "11824_6"):
            assert c.excluded[cid] == "NO_COMPLETE_WORD"
            continue
        hit = dict(hadith_id=meta["parent_id"], text=part["text"], chunk_id=cid)
        ev = Evidence()
        opt, = ev.search([hit])
        out = ev.finish(json.dumps([opt["id"]]), None, chunks=[hit], refusal=REFUSAL,
                        attach=lambda *args, **kwargs: ([], None))
        claim, = out["verification"]["claims"]
        assert out["verification"]["status"] == "VERIFIED"
        record = originals[meta["parent_id"]]
        a, b = claim["start"], claim["end"]
        assert 0 <= a < b <= len(record["arabic"])
        assert record["arabic"][a:b] == opt["matn"] == claim["text"]
        assert claim["text"] in out["answer"]
        assert claim["hadith_id"] == record["id"] and claim["id_in_book"] == record["idInBook"]
        assert ev.search([{**hit, "text": hit["text"] + "َ"}]) == []
        checked += 1
    assert (checked, excluded, len(parts)) == (7108, 460, 7570)


def context(hid=9007):
    with closing(open_graph(read_only=True)) as db:
        return context_for_local_hadith(db, hid)


def select(ev, keys):
    return ev.finish(json.dumps(keys), None, chunks=[], refusal=REFUSAL, attach=attach_sanad)


def test_path_identity_and_shared_edges(monkeypatch):
    monkeypatch.setenv("MUSNAD_VERIFICATION", "on")
    ev = Evidence()
    options = ev.isnad(9007, context())
    ids = [o["id"] for o in options if o["operation"] in {
        "COUNT_CHAINS", "SHARED_NARRATORS", "SHARED_TRANSMISSIONS", "GET_FIRST_NARRATOR"}]
    out = select(ev, ids)
    count, first, people, edges = out["verification"]["claims"]
    assert count["count"] == 2 and count["scope"] == ["1", "2"]
    assert [(o["chain"], o["position"], o["narrator_id"]) for o in first["occurrences"]] == [
        ("1", 1, "53"), ("2", 1, "53")]
    assert sum(n["scope"] == "all" for n in people["comparison"]["nodes"]) == 4
    assert sum(e["scope"] == "all" for e in edges["comparison"]["edges"]) == 2
    direct = try_direct("قارن بين أسانيد الحديث 9007")
    assert direct["verification"]["claims"][0]["comparison"] == people["comparison"]


@pytest.mark.parametrize("change", ["swap", "name", "order", "scope", "count", "linkage"])
def test_inconsistent_tool_never_becomes_a_claim(change):
    ctx = deepcopy(context())
    a, b = [path["narrators"] for path in ctx["isnads"]]
    if change == "swap":
        a[3] = b[3]
    elif change == "name":
        a[3]["name_ar_mapped"] = "اسم خاطئ"
    elif change == "order":
        a.reverse()
    elif change == "scope":
        ctx["isnads"].pop()
    elif change == "count":
        ctx["isnad_count"] = 10
    else:
        ctx["linkage"]["linkage_version"] = "wrong"
    ev = Evidence()
    out = select(ev, [opt["id"] for opt in ev.isnad(9007, ctx)])
    assert not out["verification"]["claims"] and out["answer"] == REFUSAL


def test_unlinked_can_still_quote():
    c = load_corpus()
    ev = Evidence()
    quote, = ev.search([dict(hadith_id=9263, chunk_id="9263_0", text=c.chunks["9263_0"]["text"])])
    info, = ev.isnad(9263, context(9263))
    out = select(ev, [quote["id"], info["id"]])
    assert out["verification"]["status"] == "PARTIAL"
    assert "count" not in out["verification"]["claims"][1]
    assert "لا يوجد ربط معتمد" in out["answer"] and quote["matn"] in out["answer"]


def test_real_agent_tool_with_retry(monkeypatch):
    monkeypatch.setenv("MUSNAD_VERIFICATION", "on")
    chosen = []

    def model(contents, *, allow_tools):
        if len(contents) == 1:
            call = SimpleNamespace(name="get_isnad", args={"hadith_id": 9007})
            return SimpleNamespace(function_calls=[call])
        if allow_tools:
            data = contents[-1].parts[0].function_response.response
            assert data["hadith_id"] == 9007
            chosen.extend(o["id"] for o in data["options"] if o["chain"] == 2)
            return SimpleNamespace(text='{"narrator":"اسم مختلق"}')
        return SimpleNamespace(text=json.dumps(chosen))

    out = run_agent("مين رواة الطريق الثاني؟", None, generate_fn=model)
    assert out["regenerated"] and out["pro_calls_used"] == 3
    assert out["verification"]["claims"][0]["scope"] == ["2"]
    assert "محمد بن خازم" in out["answer"] and "عبدة بن سليمان" not in out["answer"]


def test_compound_grading_request_is_partial_even_if_model_omits_missing_flag():
    ev = Evidence()
    opts = ev.isnad(12068, context(12068))
    chosen = [o["id"] for o in opts if o["operation"] == "LIST_NARRATORS"]
    result = ev.finish(json.dumps(chosen), None, chunks=[], refusal=REFUSAL,
                       attach=attach_sanad, question="من روى الحديث وما حكم رواته؟")
    assert result["verification"]["status"] == "PARTIAL"
    assert "GRADING_UNAVAILABLE" in result["verification"]["reasons"]
    assert "الجرح والتعديل غير متاحة" in result["answer"]
