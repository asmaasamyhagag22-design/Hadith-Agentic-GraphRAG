"""Independent SQL oracle over the entire local corpus, including missing links."""

from collections import defaultdict
from contextlib import closing
import sqlite3

import pytest

from src.config import GRAPH_DB_PATH
from src.deterministic import try_direct
from src.deterministic.executor import project
from src.deterministic.parser import parse_query


@pytest.mark.requires_data
@pytest.mark.skipif(not GRAPH_DB_PATH.exists(), reason="MIS graph unavailable")
def test_every_local_record_and_each_addressable_chain():
    with closing(sqlite3.connect(GRAPH_DB_PATH.as_uri() + "?mode=ro", uri=True)) as db:
        links = {lid: (book, hadith) for lid, book, hadith in db.execute("""
            SELECT local_id, mis_book_no, mis_hadith_no
            FROM local_hadith LEFT JOIN hadith_mis_link USING (local_id)
        """)}
        names = dict(db.execute("SELECT narrator_id, COALESCE(NULLIF(name_ar_mapped, ''), name_ar) FROM mis_narrator"))
        expected = defaultdict(dict)
        for lid, number, pos, sender, receiver in db.execute("""
            SELECT l.local_id, t.sanad_no, t.position, t.from_narrator_id, t.to_narrator_id
            FROM transmission t JOIN hadith_mis_link l
              ON l.mis_book_no = t.book_no AND l.mis_hadith_no = t.hadith_no
            ORDER BY l.local_id, CAST(t.sanad_no AS INTEGER), t.position
        """):
            seq = expected[lid].setdefault(number, [sender])
            assert len(seq) == pos and seq[-1] == sender
            seq.append(receiver)

    assert len(links) == 7459 and len(expected) == 7015
    assert sum(len(chains) for chains in expected.values()) == 12841
    assert sum(len(chains) > 1 for chains in expected.values()) == 3280

    for hid, (book, hadith) in links.items():
        answer = try_direct(f"اعرض جميع أسانيد الحديث {hid}")
        result = answer["result"]
        ctx = result["evidence"]
        assert ctx["local_hadith"]["local_id"] == hid
        if book is None:
            assert result["status"] == "VALID_LOCAL_HADITH_BUT_NO_ACCEPTED_MIS_LINK"
            assert "isnad_count" not in result and not result["chains"]
            assert "لا يوجد ربط معتمد" in answer["answer"]
            continue

        assert result["status"] == "LINKED_WITH_RECORDED_ISNAD"
        assert (ctx["mis_hadith"]["book_no"], ctx["mis_hadith"]["hadith_no"]) == (book, hadith)
        routes = expected[hid]
        assert [c["sanad_no"] for c in result["chains"]] == list(routes)
        assert project(parse_query(f"كم إسناد للحديث {hid}"), ctx)["isnad_count"] == len(routes)
        lines = []
        for chain in result["chains"]:
            number = chain["sanad_no"]
            ids = routes[number]
            lines.append(f"الإسناد رقم {number}")
            lines.extend(f"  {i}. {names[nid]}" for i, nid in enumerate(ids, 1))
            assert [(n["chain_position"], n["narrator_id"]) for n in chain["narrators"]] == list(enumerate(ids, 1))
            assert project(parse_query(f"هات السند رقم {number} للحديث {hid}"), ctx)["chains"] == [chain]
        assert answer["answer"].splitlines()[1:-1] == lines
        assert project(parse_query(f"مين رواة الحديث {hid}"), ctx)["chains"] == result["chains"]
        for word, index in [("أول", 0), ("آخر", -1)]:
            projected = project(parse_query(f"مين {word} راوي في سند الحديث {hid}"), ctx)
            assert [(c["sanad_no"], c["narrators"][0]["narrator_id"]) for c in projected["chains"]] == [
                (number, ids[index]) for number, ids in routes.items()
            ]
