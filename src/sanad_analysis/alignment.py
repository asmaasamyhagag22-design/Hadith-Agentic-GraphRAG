"""Pairwise alignment. Coordinates are one-based positions in the original paths."""

from itertools import zip_longest
from typing import NamedTuple, Sequence


class Alignment(NamedTuple):
    matches: list[tuple[int, int]]
    ambiguous: bool


def lcs(left: Sequence[str], right: Sequence[str]) -> Alignment:
    """Exact LCS and multiplicity of optimal *position* matches in O(n*m).

    Skipping either endpoint overlaps on the diagonal. Subtract that overlap
    to avoid counting different orders of gap operations as ambiguous matches.
    Matching the two endpoints is disjoint from both skip cases.
    """
    n, m = len(left), len(right)
    lengths = [[0] * (m + 1) for _ in range(n + 1)]
    ways = [[1] * (m + 1) for _ in range(n + 1)]
    for i, x in enumerate(left, 1):
        for j, y in enumerate(right, 1):
            up, prev, diag = lengths[i-1][j], lengths[i][j-1], lengths[i-1][j-1]
            best = diag + 1 if x == y else max(up, prev)
            lengths[i][j] = best
            ways[i][j] = (
                (ways[i-1][j] if up == best else 0)
                + (ways[i][j-1] if prev == best else 0)
                - (ways[i-1][j-1] if diag == best else 0)
                + (ways[i-1][j-1] if x == y else 0)
            )

    # Stable tie rule: match equal endpoints, otherwise skip left on ties.
    i, j = n, m
    matches = []
    while i and j:
        if left[i-1] == right[j-1]:
            matches.append((i, j))
            i -= 1
            j -= 1
        elif lengths[i-1][j] >= lengths[i][j-1]:
            i -= 1
        else:
            j -= 1
    matches.reverse()
    return Alignment(matches, ways[n][m] > 1)


def align(left: Sequence[str], right: Sequence[str]) -> Alignment:
    """All common IDs form the unique LCS iff distinct and consistently ordered.

    Fall back to the reference DP for repeated IDs or crossing matches.
    """
    positions = {value: i for i, value in enumerate(right, 1)}
    if len(positions) != len(right) or len(set(left)) != len(left):
        return lcs(left, right)
    matches = []
    last = 0
    for i, value in enumerate(left, 1):
        j = positions.get(value)
        if j is not None:
            if j <= last:
                return lcs(left, right)
            matches.append((i, j))
            last = j
    return Alignment(matches, False)


def compare_pair(left: Sequence[str], right: Sequence[str]) -> dict:
    """Split both sequences into equal anchors and maximal differing intervals.

    None denotes an open boundary or display gap, never an inferred narrator.
    """
    matches, ambiguous = align(left, right)
    columns, regions = [], []
    previous = None
    for following in [*matches, None]:
        a, b = previous or (0, 0)
        x, y = following or (len(left) + 1, len(right) + 1)
        if x > a + 1 or y > b + 1:
            first, second = list(range(a + 1, x)), list(range(b + 1, y))
            regions.append({"after": previous, "before": following,
                            "left_positions": first, "right_positions": second})
            columns.extend(zip_longest(first, second))
        if following:
            columns.append(following)
        previous = following

    return {
        "matches": matches, "ambiguous": ambiguous, "columns": columns, "regions": regions,
        "shared_narrators": sorted(set(left).intersection(right)),
        "shared_edges": sorted(set(zip(left, left[1:])).intersection(zip(right, right[1:]))),
    }
