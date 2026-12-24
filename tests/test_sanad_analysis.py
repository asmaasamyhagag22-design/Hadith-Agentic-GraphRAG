"""Small independent oracles also exercise cases absent from the frozen MIS snapshot."""

from itertools import combinations, product

import pytest

from src.sanad_analysis.alignment import align, compare_pair, lcs
from src.sanad_analysis.comparison import InvalidComparison, compare, validate


def all_optimal_pairs(x, y):
    for k in range(min(len(x), len(y)), -1, -1):
        solutions = {
            tuple(zip(a, b))
            for a in combinations(range(1, len(x)+1), k)
            for b in combinations(range(1, len(y)+1), k)
            if all(x[i-1] == y[j-1] for i, j in zip(a, b))
        }
        if solutions:
            return solutions


def test_all_short_binary_sequences_and_ties():
    sequences = [s for n in range(5) for s in product("AB", repeat=n)]
    for x, y in product(sequences, repeat=2):
        expected = all_optimal_pairs(x, y)
        actual = align(x, y)
        assert tuple(actual.matches) in expected
        assert actual.ambiguous == (len(expected) > 1)
        assert lcs(x, y) == actual
        assert len(align(y, x).matches) == len(actual.matches)
        assert len(align(x, x).matches) == len(x)
        pair = compare_pair(x, y)
        assert [i for i, _ in pair["columns"] if i] == list(range(1, len(x)+1))
        assert [j for _, j in pair["columns"] if j] == list(range(1, len(y)+1))
        reverse = compare_pair(y, x)
        assert pair["shared_edges"] == reverse["shared_edges"]
        assert pair["shared_narrators"] == reverse["shared_narrators"]


@pytest.mark.parametrize("x,y,boundaries", [
    ("ABCDE", "AXCYE", [((1, 1), (3, 3)), ((3, 3), (5, 5))]),
    ("ABCD", "AXBCD", [((1, 1), (2, 3))]),
    ("ABC", "XBC", [(None, (2, 2))]),
    ("ABC", "ABX", [((2, 2), None)]),
    ("AB", "XYZ", [(None, None)]),
    ("AB", "AB", []),
    ("XYABCZ", "ABC", [(None, (3, 1)), ((5, 3), None)]),
])
def test_maximal_regions(x, y, boundaries):
    pair = compare_pair(x, y)
    assert [(r["after"], r["before"]) for r in pair["regions"]] == boundaries


def test_crossing_order_and_repeated_ids():
    pair = compare_pair("ABCD", "ACBD")
    assert pair["shared_narrators"] == list("ABCD")
    assert not pair["shared_edges"]
    assert pair["matches"] == [(1, 1), (2, 3), (4, 4)]
    assert pair["ambiguous"]
    assert align("AAB", "AB").ambiguous
    assert not align("AAB", "AAB").ambiguous


def chain(number, ids):
    return {"sanad_no": str(number), "narrators": [
        {"narrator_id": x, "chain_position": pos, "generation": "NotMapped" if x == "NM" else "g",
         "name_ar_mapped": "alias" if x in {"56", "56_1"} else x}
        for pos, x in enumerate(ids, 1)
    ]}


def test_support_counts_chains_not_occurrences_and_preserves_ids():
    paths = {"1": ("56", "B", "56", "B"), "2": ("56_1", "B", "NM"), "10": ("B", "NM")}
    rows = [chain(k, v) for k, v in paths.items()]
    data = compare(rows, {"alias"})
    assert compare(rows[::-1], {"alias"}) == data
    assert data["selected_chain_ids"] == ["1", "2", "10"]
    assert data["identity_warnings"] == {
        "56": ["SHARED_SHORT_NAME"], "56_1": ["SHARED_SHORT_NAME"], "NM": ["NOT_MAPPED"]
    }
    nodes = {n["narrator_id"]: n for n in data["nodes"]}
    assert nodes["56"]["scope"] == nodes["56_1"]["scope"] == "exclusive"
    assert nodes["56"]["positions"] == {"1": [1, 3]}
    assert nodes["NM"]["scope"] == "some"
    assert nodes["B"]["scope"] == "all"
    assert data["edges"][0]["positions"] == {"1": [1, 3]}
    assert data["edges"][0]["scope"] == "exclusive"
    data["edges"][0]["positions"]["1"] = [2]
    with pytest.raises(InvalidComparison):
        validate(data, paths)


def test_reject_duplicate_or_unordered_chains():
    one = chain(1, "AB")
    with pytest.raises(InvalidComparison):
        compare([one, one], set())
    two = chain(2, "AB")
    two["narrators"][0]["chain_position"] = 2
    with pytest.raises(InvalidComparison):
        compare([one, two], set())


def test_invented_boundaries_fail_validation():
    paths = {"1": tuple("ABC"), "2": tuple("AXC")}
    data = compare([chain(key, path) for key, path in paths.items()], set())
    data["pairs"][0]["regions"][0]["after"] = (2, 2)
    with pytest.raises(InvalidComparison, match="boundaries"):
        validate(data, paths)
