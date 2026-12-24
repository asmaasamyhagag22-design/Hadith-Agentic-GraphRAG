"""Offline, explicit local-ID queries over recorded MIS chains."""

from dataclasses import asdict

from src.verification import enabled

from .executor import execute
from .models import Decision
from .parser import parse_query
from .renderer import render


def try_direct(question: str, db_path=None) -> dict | None:
    """Return answer_with_details-compatible evidence or defer without touching SQLite."""
    query = parse_query(question)
    if query.decision == Decision.DEFER:
        return None
    result = execute(query, db_path) if query.decision == Decision.EXECUTE else {"status": "CLARIFY"}
    text = render(query, result)
    ctx = result.get("evidence")
    sanad = []
    if ctx:
        sanad.append({
            "hadith_id": query.hadith_id,
            "status": ctx["status"],
            "isnad_count": ctx["isnad_count"],
            "isnads": [chain["narrators"] for chain in ctx["isnads"]],
        })
    details = {
        "execution": "direct", "query": asdict(query), "result": result,
        "answer": text, "raw": text, "chunks": [], "tool_calls": [],
        "isnad_results": [ctx] if ctx else [], "sanad": sanad,
        "sanad_error": result["status"] if result["status"] in {
            "GRAPH_UNAVAILABLE", "INCONSISTENT_EVIDENCE"
        } else None,
        "invalid_citation_attempt": False, "missing_citation_attempt": False,
        "loose_out_of_context_attempt": False, "mixed_refusal_attempt": False,
        "regenerated": False, "rewritten": None, "retried": False,
    }
    if enabled():
        from src.verification.graph import direct_report
        details["verification"] = direct_report(query, result)
    return details
