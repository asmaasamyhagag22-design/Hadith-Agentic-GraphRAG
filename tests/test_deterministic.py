import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src import answer
from src.chain_eval import score_routing
from src.deterministic import try_direct
from src.deterministic.executor import execute, project
from src.deterministic.parser import parse_query
from tests.test_build_sanad_graph import build, fixture


@pytest.fixture
def graph(tmp_path):
    path = tmp_path / "fixture with spaces.sqlite"
    build(path, *fixture())
    return path


def change(graph, sql):
    with closing(sqlite3.connect(graph)) as db:
        db.executescript(sql)


def fail(*args, **kwargs):
    pytest.fail("Unexpected model, router, retrieval, or network call")


@pytest.mark.parametrize("q,expected", [
    ("أسانيد الحديث 100", [["1", "2", "3"], ["4", "2"]]),
    ("مين رواة الحديث 100؟", [["1", "2", "3"], ["4", "2"]]),
    ("هات الطريق التاني للحديث 100", [["4", "2"]]),
    ("مين أول راو في سند الحديث 100؟", [["1"], ["4"]]),
    ("مين آخر راو في إسناد الحديث 100؟", [["3"], ["2"]]),
    ("كم إسناد للحديث 100؟", []),
])
def test_offline_auto(q, expected, graph, monkeypatch):
    monkeypatch.delenv("MUSNAD_AGENT", raising=False)
    for attr in ("resolve_agent_enabled", "get_client", "_call_agent", "generate", "build_pipeline", "attach_sanad"):
        monkeypatch.setattr(answer, attr, fail)
    retriever = SimpleNamespace(agent_mode="auto", search=fail, get_query_embedding=fail)
    details = answer.answer_with_details(q, retriever, self_correct=True, sanad_db_path=graph)
    json.dumps(details)
    assert details["execution"] == "direct"
    assert details["raw"] == details["answer"]
    assert not details["chunks"] and not details["tool_calls"]
    assert answer.cited_ids(details["answer"]) == {100}
    result = details["result"]
    assert result["isnad_count"] == 2
    assert result["evidence"]["linkage"]["linkage_artifact_sha256"] == "fixture-sha"
    assert [[n["narrator_id"] for n in c["narrators"]] for c in result["chains"]] == expected
    if "التاني" in q:
        assert "الإسناد رقم 1" not in details["answer"]
        assert "الإسناد رقم 2" in details["answer"]
    if "آخر" in q:
        assert "3. ج" in details["answer"] and "2. ب" in details["answer"]


def test_distinct_absence_states_and_no_wrong_chain(graph):
    for hid, status in [(102, "VALID_LOCAL_HADITH_BUT_NO_ACCEPTED_MIS_LINK"), (999, "INVALID_LOCAL_HADITH_ID")]:
        out = try_direct(f"عدد طرق الحديث {hid}", graph)
        assert out["result"]["status"] == status
        assert "isnad_count" not in out["result"]
        assert "هو 0" not in out["answer"]
    invalid = try_direct("اعرض الإسناد 3 للحديث 100", graph)
    assert invalid["result"]["status"] == "INVALID_SANAD_NO"
    assert invalid["result"]["available"] == ["1", "2"]
    assert "1، 2" in invalid["answer"]
    change(graph, "DELETE FROM transmission; DELETE FROM isnad;")
    assert try_direct("اعرض سند الحديث 100", graph)["result"]["status"] == "LINKED_BUT_NO_RECORDED_ISNAD"


def test_no_assumption_about_first_narrator(graph):
    change(graph, "UPDATE mis_narrator SET generation='NotMapped' WHERE narrator_id='4';")
    out = try_direct("من الصحابي الذي روى حديث 100؟", graph)
    assert out["result"]["status"] == "ROLE_NOT_ESTABLISHED"
    assert not out["result"]["chains"]
    assert len(try_direct("من أول راوي في سند الحديث 100", graph)["result"]["chains"]) == 2


def test_specific_chain_by_number_not_offset(graph):
    change(graph, """UPDATE isnad SET sanad_no='7' WHERE sanad_no='2';
                     UPDATE transmission SET sanad_no='7' WHERE sanad_no='2';""")
    assert try_direct("اعرض السند الثاني للحديث 100", graph)["result"]["status"] == "INVALID_SANAD_NO"
    assert try_direct("اعرض السند 7 للحديث 100", graph)["result"]["chains"][0]["sanad_no"] == "7"


@pytest.mark.parametrize("sql", [
    "UPDATE transmission SET position=3 WHERE position=2",
    "UPDATE transmission SET from_narrator_id='4' WHERE position=2",
    "UPDATE mis_hadith SET declared_sanad_count=3",
    "UPDATE isnad SET narrator_count=9, step_count=8",
    "DELETE FROM mis_narrator WHERE narrator_id='1'",
    "DELETE FROM transmission WHERE position=2",
])
def test_corrupt_record_fails_closed(graph, sql):
    change(graph, sql)
    details = try_direct("مين رواة الحديث 100", graph)
    assert details["result"] == {"status": "INCONSISTENT_EVIDENCE"}
    assert not details["sanad"] and not details["isnad_results"]


def test_reject_invalid_evidence_or_non_execution(graph):
    query = parse_query("مين رواة الحديث 100")
    evidence = execute(query, graph)["evidence"]
    bad = {"status": "INCONSISTENT_EVIDENCE"}
    assert project(query, dict(evidence, requested_local_id=101)) == bad
    assert project(query, dict(evidence, linkage=None)) == bad
    evidence["isnads"][0]["narrators"][0]["chain_position"] = 4
    assert project(query, evidence) == bad
    with pytest.raises(ValueError):
        execute(parse_query("قارن بين الحديثين 100 و101"), graph)


def test_graph_failure_and_clarification_are_local(tmp_path, monkeypatch):
    monkeypatch.setattr(answer, "resolve_agent_enabled", fail)
    path = tmp_path / "missing.sqlite"
    for text, status in [("عدد أسانيد الحديث 100", "GRAPH_UNAVAILABLE"),
                         ("مين رواة الحديث ده؟", "CLARIFY"),
                         ("اعرض الإسناد رقم كام للحديث 100", "CLARIFY")]:
        out = answer.answer_with_details(text, None, use_agent="auto", sanad_db_path=path)
        assert out["result"]["status"] == status
        assert str(path) not in out["answer"]
    assert not path.exists()
    path.write_text("garbage")
    assert try_direct("طرق الحديث 100", path)["sanad_error"] == "GRAPH_UNAVAILABLE"


def test_explicit_modes_override_auto(graph, monkeypatch):
    q = "كم إسناد للحديث 100؟"
    monkeypatch.setenv("MUSNAD_AGENT", "auto")
    pipeline = SimpleNamespace(agent_mode="auto", search=Mock(return_value=[]))
    monkeypatch.setattr(answer, "_call_agent", lambda *a, **k: {"agent": True})
    monkeypatch.setattr(answer, "generate", lambda *a, **k: answer.REFUSAL)
    assert answer.answer_with_details(q, pipeline, use_agent="on") == {"agent": True}
    assert answer.answer_with_details(q, pipeline, use_agent=False)["answer"] == answer.REFUSAL
    pipeline.search.assert_called_once()
    monkeypatch.setenv("MUSNAD_AGENT", "on")
    assert answer.answer_with_details(q, pipeline) == {"agent": True}
    assert answer.answer_with_details(q, pipeline, use_agent="auto", sanad_db_path=graph)["execution"] == "direct"


def test_cli_lazy_once_and_no_extra_attachment(graph, monkeypatch, capsys):
    monkeypatch.setenv("MUSNAD_AGENT", "auto")
    monkeypatch.setattr("src.deterministic.executor.GRAPH_DB_PATH", graph)
    builder = Mock(return_value=SimpleNamespace(agent_mode="auto"))
    monkeypatch.setattr(answer, "build_pipeline", builder)
    monkeypatch.setattr(answer, "_call_agent", lambda *a, **k: {"answer": "وكيل", "chunks": []})
    other = "هل ورد اسم نافع في سند الحديث 100؟"
    answer.main(["-q", "اعرض الإسناد الثاني للحديث 100", "-q", other,
                 "-q", "كم إسناد للحديث 100", "-q", other])
    builder.assert_called_once_with()
    text = capsys.readouterr().out
    assert text.count("Retrieved Hadiths:") == text.count("وكيل") == 2
    assert text.count("الإسناد رقم 2") == 1 and "الإسناد رقم 1" not in text
    assert "هو 2." in text


def test_cold_cli_has_no_model_imports_or_network(graph):
    program = """
import sys
def reject(event, args):
    if event in ("socket.connect", "socket.getaddrinfo"):
        raise AssertionError(event)
sys.addaudithook(reject)
from src import answer
import src.deterministic.executor as executor
executor.GRAPH_DB_PATH = sys.argv[1]
answer.main(["-q", "مين رواة الحديث 100؟", "-q", "اعرض السند الثاني للحديث 100"])
assert not {"faiss", "torch", "google.genai", "pipeline", "src.pipeline", "numpy"} & set(sys.modules)
"""
    run = subprocess.run([sys.executable, "-c", program, str(graph)], text=True,
                         capture_output=True, env={**os.environ, "MUSNAD_AGENT": "auto"}, timeout=10)
    assert run.returncode == 0, run.stderr
    assert run.stdout.count("الإسناد رقم 2") == 2 and "Retrieved Hadiths:" not in run.stdout


def test_evaluator_requires_real_direct_evidence(graph):
    pred = try_direct("كم إسناد للحديث 100", graph)
    item = {"type": "isnad_count", "hadith_ids": [100], "graph_status": "LINKED_WITH_RECORDED_ISNAD"}
    score = score_routing(item, pred)
    assert score["routing_correct"] and not score["isnad_called"]
    for bad in [dict(item, hadith_ids=[101]), dict(item, requires_search=True),
                dict(item, type="who_narrated_teacher"), dict(item, graph_status="INVALID_LOCAL_HADITH_ID")]:
        assert not score_routing(bad, pred)["routing_correct"]
    assert not score_routing(item, dict(pred, isnad_results=[]))["routing_correct"]


def test_answer_eval_uses_sql_evidence_not_empty_matn_context(graph, monkeypatch):
    from src import answer_eval

    monkeypatch.setenv("MUSNAD_AGENT", "auto")
    monkeypatch.setattr("src.deterministic.executor.GRAPH_DB_PATH", graph)
    rows = answer_eval.evaluate_answers(None, [
        {"question": "كم طريق للحديث 100", "hadith_ids": [100]},
        {"question": "مين رواة الحديث 102", "hadith_ids": [102]},
        {"question": "مين رواة الحديث 999", "hadith_ids": [999]},
    ]).rows
    assert rows[0]["correct_citation"] and rows[0]["gold_in_context"]
    assert rows[0]["raw_status"] == "valid_answer"
    assert rows[1]["refused"] and rows[1]["raw_status"] == "valid_refusal"
    assert rows[2]["refused"] and not rows[2]["gold_in_context"]
