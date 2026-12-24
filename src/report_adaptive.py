"""Offline audit of saved Sprint 3.1 runs and API token usage."""
import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path
from statistics import median
from math import ceil

from src import answer
from src.adaptive_index import ROOT, LARGE, SMALL, GEMINI_001, GEMINI_2, GEMINI_MODELS
from src.adaptive_router import rows
from src.run_adaptive_eval import PROBES
from src.replay_evidence import ordered_quotes
from src.verification.source import load_corpus

# Standard USD / million tokens: uncached input, cached input, output.
RATES = {GEMINI_001: (.15, 0, 0), GEMINI_2: (.20, 0, 0),
         LARGE: (.13, 0, 0), SMALL: (.02, 0, 0), "gpt-4.1-mini": (.40, .10, 1.60)}


def ledger(path):
    stages = defaultdict(Counter)
    for row in map(json.loads, path.read_text().splitlines()):
        key = row["model"] + "/" + row["stage"]
        a, b, c = RATES[row["model"]]
        if row["model"] in GEMINI_MODELS:
            stages[key].update(texts=row["n"], characters=row["characters"])
            if row["input"] is None:
                stages[key].update(calls=1, unmetered_texts=row["n"])
                continue
        cached, output = row.get("cached", 0), row.get("output", 0)
        cost = ((row["input"] - cached)*a + cached*b + output*c) / 1_000_000
        stages[key].update(calls=1, input=row["input"], output=output, cached=cached, usd=cost)
    total = sum(stage["usd"] for stage in stages.values())
    if any(k.startswith(GEMINI_MODELS) for k in stages):
        # Standard-rate equivalents only. A free-tier key may pay nothing for embeddings.
        generation_cost = sum(s["usd"] for k, s in stages.items() if k.startswith("gpt-"))
        for k, stage in stages.items():
            if k.startswith(GEMINI_MODELS) and "usd" in stage:
                stage["metered_paid_equivalent_usd"] = round(stage.pop("usd"), 8)
            if "usd" in stage:
                stage["usd"] = round(stage["usd"], 8)
        return {"stages": stages, "generation_usd": round(generation_cost, 8),
                "google_metered_paid_equivalent_usd": round(total-generation_cost, 8),
                "google_unmetered_texts": sum(s["unmetered_texts"] for s in stages.values())}
    for stage in stages.values():
        stage["usd"] = round(stage["usd"], 8)
    return {"stages": stages, "estimated_usd": round(total, 8)}


def timing(numbers):
    if not numbers:
        return {}
    return {"median_ms": round(median(numbers), 2),
            "p95_ms": round(sorted(numbers)[ceil(.95*len(numbers))-1], 2)}


def audit(path):
    records = list(map(json.loads, path.read_text().splitlines()))
    items = rows("golden")
    if len(records) == len(PROBES):
        items = [dict(question=q, type=t, hadith_ids=h) for q, t, h in PROBES]
    elif len(records) == 30 and all(not r.get("route") and not r["query_cache"]["misses"] for r in records):
        items = [i for i in items if i["type"] in ("matn", "refusal")]
    corpus = load_corpus()
    quotes, extras, failures, warm = 0, {}, [], []
    display_order = {}
    for i, (item, r) in enumerate(zip(items, records, strict=True), 1):
        ids = set(r["cited"])
        if (item["question"] != r["question"] or item["type"] != r["type"]
                or set(item["hadith_ids"]) != set(r["gold"])
                or ids != answer.cited_ids(r["answer"])
                or r["refused"] != (r["answer"] == answer.REFUSAL)):
            raise ValueError(f"Invalid evaluation record at {i}")
        if r["type"] == "matn" and r["verification"]["status"] == "VERIFIED":
            ordered = ordered_quotes(r, corpus)
            display_order[i] = [claim["hadith_id"] for claim in ordered]
            quotes += len(ordered)
        for claim in ([] if i in display_order else r["verification"]["claims"]):
            if claim["type"] != "quote":
                continue
            cid = claim["chunk_id"]
            hit = {"chunk_id": cid, "text": corpus.chunks[cid]["text"],
                   "hadith_id": claim["hadith_id"]}
            expected = corpus.quote(corpus.lookup(hit))
            if (cid not in [c["chunk_id"] for c in r["candidates"]]
                    or expected["text"] not in r["answer"]
                    or any(claim.get(k) != v for k, v in expected.items())):
                raise ValueError(f"Unverified quote {cid} at {i}")
            quotes += 1
        if r["type"] == "matn" and r["gold"]:
            if not ids.intersection(r["gold"]):
                failures.append(i)
            if diff := ids.difference(r["gold"]):
                extras[i] = sorted(diff)
        if w := r.get("warm_retrieval"):
            warm.append(w)
    text = [r for r in records if r["type"] == "matn"]
    labeled = [r for r in text if r["gold"]]
    refusal = [r for r in records if r["type"] == "refusal"]
    return {"n": len(records), "matn_with_gold": len(labeled),
            "hit": len(labeled)-len(failures), "misses": failures,
            "retrieved": sum(bool(set(r["gold"]) & {c["hadith_id"] for c in r["candidates"]})
                             for r in labeled),
            "extras": sum(map(len, extras.values())), "extra_ids": extras,
            "matn_cited": sum(len(r["cited"]) for r in text),
            "false_refusals": sum(r["refused"] for r in text),
            "refusals": [sum(r["refused"] for r in refusal), len(refusal)],
            "display_order": display_order,
            "quotes_checked": quotes, "status": Counter(r["verification"]["status"] for r in records),
            "calls": sum(len(r["usage"]) for r in records),
            "graph": [{"cited": r["cited"], "claims": [c["type"] for c in r["verification"]["claims"]],
                       "status": r["verification"]["status"]} for r in records if r["type"] == "narrator"],
            "direct_calls": sum(len(r["usage"])+r["query_cache"]["misses"] for r in records if r["direct"]),
            "route_paths": Counter(route["path"] for r in records for route in r.get("route", [])),
            "fallbacks": sum(r["fallback"] or any(c["fallback"] for c in r["candidates"])
                             for r in records),
            "first_ms": records[0]["elapsed_ms"], **timing([r["elapsed_ms"] for r in records]),
            "warm": {"n": len(warm), "stable": sum(w["same"] and not w["extra_misses"] for w in warm),
                     **timing([w["ms"] for w in warm])}}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("runs", type=Path, nargs="*")
    parser.add_argument("--usage", type=Path, default=ROOT / "usage.jsonl")
    args = parser.parse_args()
    print(json.dumps({**ledger(args.usage), "runs": {str(p): audit(p) for p in args.runs}},
                     indent=2, ensure_ascii=False))
