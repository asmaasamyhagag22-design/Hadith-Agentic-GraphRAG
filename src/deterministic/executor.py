"""Execute a single parsed query within one read-only snapshot."""

from contextlib import closing
import sqlite3

from src.config import GRAPH_DB_PATH
from src.sanad_context import (
    GraphNotBuiltError, LINKED_WITH_RECORDED_ISNAD, SanadGraphError,
    context_for_local_hadith, open_graph,
)
from src.sanad_analysis.comparison import InvalidComparison, compare
from .models import COMPARISONS, Decision, Operation, Query
from .validation import consistent


def project(query: Query, ctx: dict, *, ambiguous_names: set[str] | None = None) -> dict:
    """Keep the evidence intact. A projected endpoint retains its original position."""
    if not consistent(ctx, query.hadith_id):
        return {"status": "INCONSISTENT_EVIDENCE"}

    result = {"status": ctx["status"], "evidence": ctx, "chains": []}
    if ctx["status"] != LINKED_WITH_RECORDED_ISNAD:
        return result

    chains = ctx["isnads"]
    result["isnad_count"] = len(chains)
    if query.operation in COMPARISONS:
        available = [c["sanad_no"] for c in chains]
        requested = [str(n) for n in query.sanad_nos]
        missing = [n for n in requested if n not in available]
        if missing:
            return {**result, "status": "INVALID_SANAD_NO", "missing": missing, "available": available}
        selected = [c for c in chains if not requested or c["sanad_no"] in requested]
        result["chains"] = selected
        if len(selected) == 1:
            return {**result, "status": "PARTIAL", "reason": "ONE_RECORDED_CHAIN"}
        if ambiguous_names is None:
            raise InvalidComparison("Comparison requires the graph-wide short-name check")
        result["comparison"] = compare(selected, ambiguous_names)
        return result
    if query.operation == Operation.COUNT_CHAINS:
        return result
    if query.operation == Operation.GET_CHAIN:
        chains = [c for c in chains if c["sanad_no"] == str(query.sanad_no)]
        if not chains:
            result["status"] = "INVALID_SANAD_NO"
            result["available"] = [c["sanad_no"] for c in ctx["isnads"]]
            return result

    # Position alone does not establish a Companion. Only render that label
    # when every selected record explicitly carries it in the MIS generation.
    if query.requires_companion:
        if any(c["narrators"][0]["generation"] != "Comp.(RA)" for c in chains):
            result["status"] = "ROLE_NOT_ESTABLISHED"
            return result

    for chain in chains:
        rows = chain["narrators"]
        if query.operation == Operation.GET_FIRST_NARRATOR:
            rows = rows[:1]
        elif query.operation == Operation.GET_LAST_NARRATOR:
            rows = rows[-1:]
        result["chains"].append({"sanad_no": chain["sanad_no"], "narrators": rows})
    return result


def execute(query: Query, db_path=None) -> dict:
    if query.decision != Decision.EXECUTE:
        raise ValueError("Only executable queries can access the graph")
    try:
        with closing(open_graph(GRAPH_DB_PATH if db_path is None else db_path, read_only=True)) as db:
            db.execute("BEGIN")
            ctx = context_for_local_hadith(db, query.hadith_id)
            ambiguous_names = None
            if query.operation in COMPARISONS and ctx["isnad_count"] >= 2:
                # Check the entire identity namespace, not only the current paths.
                ambiguous_names = {row[0] for row in db.execute("""
                    SELECT name_ar_mapped FROM mis_narrator
                    WHERE name_ar_mapped IS NOT NULL AND name_ar_mapped != ''
                    GROUP BY name_ar_mapped HAVING COUNT(*) > 1
                """)}
            return project(query, ctx, ambiguous_names=ambiguous_names)
    except (GraphNotBuiltError, sqlite3.Error, OSError):
        return {"status": "GRAPH_UNAVAILABLE"}
    except (SanadGraphError, InvalidComparison):
        return {"status": "INCONSISTENT_EVIDENCE"}
