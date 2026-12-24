"""Pure analysis of selected, already validated chains. No graph or model access."""

from itertools import combinations

from .alignment import compare_pair


class InvalidComparison(ValueError):
    """A comparison cannot be traced back to the selected paths."""


def index_paths(paths: dict[str, tuple[str, ...]]) -> tuple[list, list]:
    """Index distinct paths per identity and per directed transmission.

    Edge positions refer to the sender. Its receiver is always at position + 1.
    """
    nodes, edges = {}, {}
    for number, path in paths.items():
        for pos, identity in enumerate(path, 1):
            nodes.setdefault(identity, {}).setdefault(number, []).append(pos)
            if pos < len(path):
                edge = identity, path[pos]
                edges.setdefault(edge, {}).setdefault(number, []).append(pos)

    def support(positions):
        n = len(positions)
        scope = "all" if n == len(paths) else "exclusive" if n == 1 else "some"
        return {"scope": scope, "positions": positions}

    return (
        [{"narrator_id": key, **support(pos)} for key, pos in nodes.items()],
        [{"from_id": a, "to_id": b, **support(pos)} for (a, b), pos in edges.items()],
    )


def compare(chains: list[dict], ambiguous_names: set[str]) -> dict:
    """Compare paths from a single context. Identity and order come solely from MIS."""
    paths = {}
    warnings = {}
    for chain in sorted(chains, key=lambda c: int(c["sanad_no"])):
        number = chain["sanad_no"]
        rows = chain["narrators"]
        if number in paths or len(rows) < 2:
            raise InvalidComparison("Duplicate or incomplete chain")
        paths[number] = tuple(row["narrator_id"] for row in rows)
        for pos, row in enumerate(rows, 1):
            if row["chain_position"] != pos:
                raise InvalidComparison("Invalid source position")
            reasons = []
            if row["name_ar_mapped"] in ambiguous_names:
                reasons.append("SHARED_SHORT_NAME")
            if row["generation"] == "NotMapped":
                reasons.append("NOT_MAPPED")
            if reasons:
                warnings[row["narrator_id"]] = reasons
    if len(paths) < 2:
        raise InvalidComparison("At least two distinct paths required")

    nodes, edges = index_paths(paths)
    pairs = [{"left": a, "right": b, **compare_pair(paths[a], paths[b])}
             for a, b in combinations(paths, 2)]
    result = {
        "selected_chain_ids": list(paths),
        "chain_lengths": {s: len(path) for s, path in paths.items()},
        "nodes": nodes, "edges": edges, "pairs": pairs,
        "identity_sensitive": bool(warnings), "identity_warnings": warnings,
        "shared_identity_status": "SHARED" if any(n["scope"] == "all" for n in nodes)
                                  else "NOT_ESTABLISHED",
    }
    validate(result, paths)
    return result


def validate(result: dict, paths: dict[str, tuple[str, ...]]) -> None:
    """Fail closed if a displayed position, step, or alignment loses its source."""
    for field in ("nodes", "edges"):
        for row in result[field]:
            count = len(row["positions"])
            scope = "exclusive" if count == 1 else "all" if count == len(paths) else "some"
            if not count or row["scope"] != scope:
                raise InvalidComparison("Incorrect path support")
            expected = ((row["narrator_id"],) if field == "nodes"
                        else (row["from_id"], row["to_id"]))
            for s, positions in row["positions"].items():
                if s not in paths or not positions:
                    raise InvalidComparison("Missing source path")
                for p in positions:
                    if p < 1 or paths[s][p-1:p-1+len(expected)] != expected:
                        raise InvalidComparison("Occurrence outside its source path")
    if [(p["left"], p["right"]) for p in result["pairs"]] != list(combinations(paths, 2)):
        raise InvalidComparison("Unexpected or missing pair")
    for pair in result["pairs"]:
        left, right = paths[pair["left"]], paths[pair["right"]]
        columns = pair["columns"]
        for side, path in enumerate((left, right)):
            if [c[side] for c in columns if c[side] is not None] != list(range(1, len(path)+1)):
                raise InvalidComparison("Alignment lost or reordered positions")
        if [(i, j) for i, j in columns if i and j and left[i-1] == right[j-1]] != pair["matches"]:
            raise InvalidComparison("Anchor is not shared")
        # Only adjacent anchors separated by unmatched columns delimit a region.
        matches = set(pair["matches"])
        start = None
        gaps = []
        regions = iter(pair["regions"])
        for column in [*columns, None]:
            if column is not None and column not in matches:
                gaps.append(column)
                continue
            if gaps:
                region = next(regions, None)
                if (not region or region["after"] != start or region["before"] != column
                        or region["left_positions"] != [i for i, _ in gaps if i]
                        or region["right_positions"] != [j for _, j in gaps if j]):
                    raise InvalidComparison("Inconsistent difference boundaries")
                gaps.clear()
            start = column
        if next(regions, None) is not None:
            raise InvalidComparison("Extra difference region")
