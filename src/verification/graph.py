"""Only offer computations on an actual get_isnad result. Never accept model-supplied facts."""
from src.deterministic.executor import execute
from src.deterministic.models import Decision, Operation, Query
from src.deterministic.renderer import render
from src.deterministic.validation import consistent
from src.sanad_context import INVALID_LOCAL_HADITH_ID, LINKED_WITH_RECORDED_ISNAD


def choices(hid, ctx):
    if (ctx.get("requested_local_id") != hid or ctx.get("status") == INVALID_LOCAL_HADITH_ID
            or not consistent(ctx, hid)):
        return []
    ops = [Operation.COUNT_CHAINS]
    if ctx["isnads"]:
        ops.extend([Operation.GET_FIRST_NARRATOR, Operation.GET_LAST_NARRATOR,
                    Operation.LIST_NARRATORS])
    if len(ctx["isnads"]) > 1:
        ops.extend([Operation.SHARED_NARRATORS, Operation.SHARED_TRANSMISSIONS,
                    Operation.COMPARE_CHAINS])
    queries = [Query(Decision.EXECUTE, "verified", op, hid) for op in ops]
    queries.extend(Query(Decision.EXECUTE, "verified", Operation.GET_CHAIN, hid,
                         sanad_no=int(ch["sanad_no"])) for ch in ctx["isnads"])
    return queries


def graph_claim(query, result):
    ctx = result["evidence"]
    chains = result.get("chains", [])
    claim = {
        "type": query.operation.value, "hadith_id": query.hadith_id,
        "status": result["status"], "linkage": ctx["linkage"],
        "scope": [c["sanad_no"] for c in chains or ctx["isnads"]],
        "occurrences": [
            {"chain": chain["sanad_no"], "position": n["chain_position"],
             "narrator_id": n["narrator_id"], "name": n["name_ar_mapped"] or n["name_ar"],
             "unmapped": n["generation"] == "NotMapped"}
            for chain in chains for n in chain["narrators"]
        ],
    }
    if result.get("comparison"):
        claim["comparison"] = result["comparison"]
    if query.operation == Operation.COUNT_CHAINS and ctx["status"] == LINKED_WITH_RECORDED_ISNAD:
        claim["count"] = len(ctx["isnads"])
    return claim


def resolve_graph(query, observed, db_path):
    # Check the entire tool snapshot, including linkage and ordered positions,
    # against the authoritative reader. Reuse the Sprint 2 projection and validation.
    result = execute(query, db_path)
    if result["status"] == "GRAPH_UNAVAILABLE":
        return None, "SOURCE_ERROR"
    if result.get("evidence") != observed:
        return None, "CONTRADICTION"
    claim = graph_claim(query, result)
    text = render(query, result)
    if result["status"] != LINKED_WITH_RECORDED_ISNAD:
        return claim, text
    if claim["occurrences"] and "comparison" not in claim:
        # Always show IDs, even when two names would look identical.
        lines = [text.splitlines()[0], "المعرّفات حسب MIS ولا تثبت الهوية التاريخية."]
        for row in claim["occurrences"]:
            warning = " (غير معيّن)" if row["unmapped"] else ""
            lines.append(f"الطريق {row['chain']}، الموضع {row['position']} — "
                         f"{row['name']} [{row['narrator_id']}]{warning}")
        text = "\n".join([*lines, text.splitlines()[-1]])
    return claim, text


def direct_report(query, result):
    """Project the same checked SQLite snapshot without another graph/model call."""
    state = result["status"]
    if state == LINKED_WITH_RECORDED_ISNAD:
        status = "VERIFIED"
    elif state == "GRAPH_UNAVAILABLE":
        status = "SOURCE_ERROR"
    elif state == "INCONSISTENT_EVIDENCE":
        status = "CONTRADICTION"
    elif state == "CLARIFY":
        status = "AMBIGUOUS"
    elif state == "PARTIAL":
        status = "PARTIAL"
    else:
        status = "INSUFFICIENT_EVIDENCE"
    return {
        "status": status,
        "claims": [graph_claim(query, result)] if status in ("VERIFIED", "PARTIAL") else [],
        "reasons": [] if status == "VERIFIED" else [state], "excluded": [],
        "invalid_selection_attempt": False,
    }
