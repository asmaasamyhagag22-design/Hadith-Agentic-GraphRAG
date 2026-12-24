"""Independent SQLite, subsequence-enumeration and interval oracles for Sprint 2."""

from bisect import bisect_left
from collections import Counter, defaultdict
from contextlib import closing
from itertools import combinations
import sqlite3

import pytest

from src.config import GRAPH_DB_PATH
from src.deterministic import try_direct
from src.sanad_analysis.alignment import lcs


def source_data(db):
    # Read both endpoints and their original SQL positions without going
    # through the application graph reader or using its reconstructed chains.
    links = dict(db.execute("""
        SELECT h.local_id, l.mis_hadith_no FROM local_hadith h
        LEFT JOIN hadith_mis_link l USING (local_id)
    """))
    nodes = defaultdict(lambda: defaultdict(dict))
    edges = defaultdict(lambda: defaultdict(dict))
    for h, s, p, x, y in db.execute("""
        SELECT l.local_id, t.sanad_no, t.position, t.from_narrator_id, t.to_narrator_id
        FROM transmission t JOIN hadith_mis_link l
        ON l.mis_book_no=t.book_no AND l.mis_hadith_no=t.hadith_no
        ORDER BY l.local_id, CAST(t.sanad_no AS INTEGER), t.position
    """):
        edges[h][s][p] = (x, y)
        nodes[h][s][p] = x
        nodes[h][s][p+1] = y
    collisions = {x for x, in db.execute("""
        SELECT DISTINCT a.narrator_id FROM mis_narrator a JOIN mis_narrator b
          ON a.name_ar_mapped=b.name_ar_mapped AND a.narrator_id<>b.narrator_id
    """)}
    unmapped = {x for x, in db.execute("SELECT narrator_id FROM mis_narrator WHERE generation='NotMapped'")}
    return links, nodes, edges, collisions, unmapped


def check_index(records, raw, fields):
    expected = defaultdict(lambda: defaultdict(list))
    for s, values in raw.items():
        for pos, key in values.items():
            expected[key][s].append(pos)
    assert len(records) == len(expected)
    for row in records:
        key = row[fields[0]] if len(fields) == 1 else tuple(row[f] for f in fields)
        support = expected.pop(key)
        assert row["positions"] == support
        assert row["scope"] == ("exclusive" if len(support) == 1 else "all" if support.keys() == raw.keys() else "some")
    assert not expected


def subsequences(seq):
    return {values for length in range(len(seq)+1) for values in combinations(seq, length)}


def check_pair(pair, nodes, edges, subs):
    s, t = pair["left"], pair["right"]
    x, y = tuple(nodes[s].values()), tuple(nodes[t].values())
    common = set(x) & set(y)
    assert pair["shared_narrators"] == sorted(common)
    assert pair["shared_edges"] == sorted(set(edges[s].values()) & set(edges[t].values()))
    # The linked snapshot contains no repeated ID within a chain. Thus
    # each enumerated sequence uniquely identifies both lists of positions.
    assert len(x) == len(set(x)) and len(y) == len(set(y))
    candidates = subs[s] & subs[t]
    best = max(map(len, candidates))
    winners = {seq for seq in candidates if len(seq) == best}
    matches = pair["matches"]
    assert tuple(nodes[s][i] for i, _ in matches) in winners
    assert tuple(nodes[s][i] for i, _ in matches) == tuple(nodes[t][j] for _, j in matches)
    assert pair["ambiguous"] == (len(winners) > 1)
    assert lcs(x, y) == (matches, pair["ambiguous"])
    assert [i for i, _ in pair["columns"] if i] == list(nodes[s])
    assert [j for _, j in pair["columns"] if j] == list(nodes[t])
    assert [(i, j) for i, j in pair["columns"] if i and j and nodes[s][i] == nodes[t][j]] == matches

    # Independently assign unmatched positions to bins by the number of
    # preceding matches. Empty bins are not differences.
    bins = defaultdict(lambda: [[], []])
    for side, number in enumerate((s, t)):
        anchors = [p[side] for p in matches]
        for pos in nodes[number]:
            if pos not in anchors:
                bins[bisect_left(anchors, pos)][side].append(pos)
    assert pair["regions"] == [
        {"after": matches[k-1] if k else None, "before": matches[k] if k < best else None,
         "left_positions": bins[k][0], "right_positions": bins[k][1]}
        for k in sorted(bins)
    ]
    return Counter(pairs=1, disjoint=int(not common), unequal=int(len(x) != len(y)),
                   shifted=int(any(i != j for i, j in matches)))


@pytest.mark.requires_data
@pytest.mark.skipif(not GRAPH_DB_PATH.exists(), reason="MIS graph unavailable")
def test_every_comparison_against_sql_and_exhaustive_subsequences():
    with closing(sqlite3.connect(GRAPH_DB_PATH.as_uri() + "?mode=ro", uri=True)) as db:
        links, nodes, edges, collisions, unmapped = source_data(db)
    totals = Counter()
    for hid, mis in links.items():
        out = try_direct(f"قارن بين أسانيد الحديث {hid}")
        result = out["result"]
        if mis is None:
            assert result["status"] == "VALID_LOCAL_HADITH_BUT_NO_ACCEPTED_MIS_LINK"
            assert "comparison" not in result
            totals["unlinked"] += 1
            continue
        paths = nodes[hid]
        assert result["evidence"]["mis_hadith"]["hadith_no"] == mis
        if len(paths) == 1:
            assert result["status"] == "PARTIAL" and len(result["chains"]) == 1
            assert "comparison" not in result
            totals["single"] += 1
            continue
        totals["multi"] += 1
        report = result["comparison"]
        assert report["selected_chain_ids"] == list(paths)
        assert report["chain_lengths"] == {s: len(path) for s, path in paths.items()}
        check_index(report["nodes"], paths, ["narrator_id"])
        check_index(report["edges"], edges[hid], ["from_id", "to_id"])
        ids = {nid for path in paths.values() for nid in path.values()}
        warnings = report["identity_warnings"]
        assert {k for k, v in warnings.items() if "SHARED_SHORT_NAME" in v} == ids & collisions
        assert {k for k, v in warnings.items() if "NOT_MAPPED" in v} == ids & unmapped
        assert report["identity_sensitive"] == bool(ids & (unmapped | collisions))
        totals["sensitive_names"] += bool(ids & collisions)
        totals["unmapped"] += bool(ids & unmapped)
        no_global = not set.intersection(*(set(path.values()) for path in paths.values()))
        assert (report["shared_identity_status"] == "NOT_ESTABLISHED") == no_global
        totals["no_global"] += no_global
        subs = {s: subsequences(path.values()) for s, path in paths.items()}
        assert [(p["left"], p["right"]) for p in report["pairs"]] == list(combinations(paths, 2))
        for pair in report["pairs"]:
            totals.update(check_pair(pair, paths, edges[hid], subs))
    assert totals == Counter(multi=3280, single=3735, unlinked=444, pairs=11271,
                             shifted=759, disjoint=30, unequal=1809, sensitive_names=1252,
                             unmapped=67, no_global=5)
