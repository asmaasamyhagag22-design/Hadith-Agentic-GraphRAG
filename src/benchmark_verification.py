"""Offline Sprint 3 checks by default. --live spends API quota on paired Golden runs."""
import argparse
from collections import Counter
import json
import os
from pathlib import Path
from time import perf_counter_ns
from unittest.mock import patch

from src import answer
from src.benchmark_sanad_analysis import summary
from src.config import GOLDEN_PATH, PROCESSED_DIR, use_openai
from src.verification.selection import Evidence
from src.verification.source import load_corpus


def _hit(c):
    return {"chunk_id": c["id"], "hadith_id": c["metadata"]["parent_id"], "text": c["text"]}


def offline(repeats):
    start = perf_counter_ns()
    corpus = load_corpus()
    cold = (perf_counter_ns() - start) / 1e6
    counts = Counter()
    affected = set()
    for cid, chunk in corpus.chunks.items():
        hid = chunk["metadata"]["parent_id"]
        if chunk["text"] not in corpus.records[hid]["arabic"]:
            counts["nonliteral"] += 1
            affected.add(hid)
        counts[corpus.excluded.get(cid, "mapped")] += 1
    if not corpus.spans or "UNRESOLVED_PARTITION" in counts:
        raise ValueError(f"Unresolved source partitions: {counts}")

    # Keep retrieval, generation and cold startup outside the local verification timer.
    hits = [_hit(corpus.chunks[cid]) for cid in corpus.spans]
    timings = []
    for i in range(repeats):
        group = [hits[(5*i+j) % len(hits)] for j in range(5)]
        start = perf_counter_ns()
        evidence = Evidence()
        options = evidence.search(group)
        raw = json.dumps([o["id"] for o in options])
        details = evidence.finish(raw, None, chunks=group, refusal=answer.REFUSAL, attach=answer.attach_sanad)
        timings.append(perf_counter_ns() - start)
        if (len(details["verification"]["claims"]) != 5 or details["sanad_error"]
                or details["verification"]["status"] != "VERIFIED"):
            raise ValueError("Incomplete verification batch")
    report = {"source_sha256": corpus.fingerprint, "source_load_ms": round(cold, 2),
              "chunks": len(corpus.chunks), "affected_parents": len(affected),
              "counts": dict(counts), "five_quotes_with_attachment": summary(timings)}
    archive = PROCESSED_DIR / "c5_golden_results.json"
    if archive.exists():
        rows = [r for run in json.loads(archive.read_bytes())["modes"]["off"]["runs"] for r in run["rows"]]
        report["archived_c5_off"] = {
            "n": len(rows), "answerable": sum(r["answerable"] for r in rows),
            "gold_hits": sum(bool(set(r["cited_ids"]) & set(r["gold_ids"])) for r in rows),
            "cited_ids_per_response_summed": sum(len(set(r["cited_ids"])) for r in rows),
            "rows_with_extra": sum(bool(set(r["cited_ids"]) - set(r["gold_ids"])) for r in rows),
            "extra_citations": sum(len(set(r["cited_ids"]) - set(r["gold_ids"])) for r in rows),
        }
    return report


def cached_golden(items):
    from src.pipeline import build_pipeline

    pipeline = build_pipeline(mode="upgraded")
    available = matched = total = 0
    for item in items:
        if item["type"] != "matn":
            continue
        total += 1
        q = item["question"]
        if q not in pipeline.query_vec_cache or q not in pipeline.hyde_vec_cache:
            continue
        hits = pipeline.search(q, k=5)
        options = Evidence().search(hits)
        available += 1
        matched += bool(set(item["hadith_ids"]) & {o["hadith_id"] for o in options})
    return {"total": total, "cached": available, "gold_id_quotable_at_5": matched}


def _live_row(item, pipeline, mode):
    from google.genai.models import Models
    from src.openai_generation import DEFAULT_MODEL, usage_log

    usage = Counter()
    original = Models.generate_content

    def measured(client, *args, **kwargs):
        result = original(client, *args, **kwargs)
        info = result.usage_metadata
        if info:
            usage[str(kwargs.get("model"))] += info.total_token_count or 0
        return result

    with patch.dict(os.environ, MUSNAD_VERIFICATION=mode), patch.object(Models, "generate_content", measured):
        start = perf_counter_ns()
        tokens = []
        token = usage_log.set(tokens)
        try:
            out = answer.answer_with_details(item["question"], pipeline, use_agent="auto")
        finally:
            usage_log.reset(token)
        if tokens:
            usage[DEFAULT_MODEL] = sum(t["total_tokens"] for t in tokens)
        elapsed = perf_counter_ns() - start
    ids = answer.cited_ids(out["answer"])
    gold = set(item["hadith_ids"])
    return {"mode": mode, "model": DEFAULT_MODEL if use_openai() else answer.MODEL,
            "usage": tokens, "type": item["type"], "cited": sorted(ids), "gold": sorted(gold),
            "extra": sorted(ids - gold), "gold_hit": bool(ids & gold),
            "refused": out["answer"] == answer.REFUSAL, "answer": out["answer"],
            "regenerated": out["regenerated"], "generation_tokens": dict(usage),
            "agent_fallback": out.get("agent_fallback", False),
            "retrieved": [c.get("chunk_id") for c in out["chunks"]],
            "verification": out.get("verification"), "elapsed_ns": elapsed}


def live(items, output):
    from src.pipeline import build_pipeline

    pipeline = build_pipeline(mode="upgraded")
    load_corpus()
    results = {"off": [], "on": []}
    # Replay the same original-query candidates for either tool's search, even
    # if the two model prompts would otherwise rewrite the query differently.
    # Alternate execution order to distribute first-request overhead.
    with output.open("x", encoding="utf-8") as log:
        for i, item in enumerate(items):
            hits = pipeline.search(item["question"], k=5)
            for mode in (("off", "on") if i % 2 == 0 else ("on", "off")):
                with patch.object(pipeline, "search", return_value=hits):
                    row = _live_row(item, pipeline, mode)
                results[mode].append(row)
                print(json.dumps({"question": item["question"], **row}, ensure_ascii=False),
                      file=log, flush=True)
    return summarize(results)


def summarize(results):
    report = {}
    for mode, rows in results.items():
        matn = [r for r in rows if r["type"] == "matn"]
        refusal = [r for r in rows if r["type"] == "refusal"]
        report[mode] = {
            "n": len(rows), "matn": len(matn), "gold_hits": sum(r["gold_hit"] for r in matn),
            "false_refusals": sum(r["refused"] for r in matn),
            "refusal_tests": len(refusal), "correct_refusals": sum(r["refused"] for r in refusal),
            "extra_ids": sum(len(r["extra"]) for r in rows),
            "matn_extra_ids": sum(len(r["extra"]) for r in matn),
            "calls": sum(len(r["usage"]) for r in rows) if use_openai() or any(r["usage"] for r in rows) else None,
            "agent_fallbacks": sum(r["agent_fallback"] for r in rows),
            "retries": sum(r["regenerated"] for r in rows),
            "latency": summary([r["elapsed_ns"] for r in rows]),
            "generation_tokens": sum(sum(r["generation_tokens"].values()) for r in rows),
        }
    report["changed_retrieval"] = [i for i, (a, b) in enumerate(zip(*results.values()), 1)
                                   if list(filter(None, a["retrieved"])) != list(filter(None, b["retrieved"]))]
    return report


def audit(items, path):
    """Check a saved paired run against the source and Golden without any model calls."""
    results = {"off": [], "on": []}
    corpus = load_corpus()
    n_quotes = 0
    for line in path.read_text(encoding="utf-8").splitlines():
        row = json.loads(line)
        rows = results[row["mode"]]
        item = items[len(rows)]
        gold = set(item["hadith_ids"])
        cited = answer.cited_ids(row["answer"])
        if (row["question"] != item["question"] or row["type"] != item["type"]
                or set(row["gold"]) != gold or set(row["cited"]) != cited
                or bool(gold & cited) != row["gold_hit"] or set(row["extra"]) != cited - gold
                or row["refused"] != (row["answer"] == answer.REFUSAL)):
            raise ValueError("Paired record does not match the question or answer")
        if row["mode"] == "on":
            for claim in row["verification"]["claims"]:
                if claim["type"] != "quote":
                    continue
                cid = claim["chunk_id"]
                expected = corpus.quote(corpus.lookup(_hit(corpus.chunks[cid])))
                if (cid not in row["retrieved"] or expected["text"] not in row["answer"]
                        or any(claim.get(k) != v for k, v in expected.items())):
                    raise ValueError(f"Quote mismatch for {cid}")
                n_quotes += 1
        rows.append(row)
    if any(len(rows) != len(items) for rows in results.values()):
        raise ValueError("Incomplete paired experiment")
    return {**summarize(results), "verified_quotes": n_quotes}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeats", type=int, default=200)
    parser.add_argument("--demo", action="store_true", help="Offline, preselected quote from 8950")
    parser.add_argument("--cached-golden", action="store_true", help="Use existing query vectors only")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--audit", type=Path, help="Offline check of saved paired results")
    mode.add_argument("--live", type=Path, metavar="NEW_JSONL", help="Paid paired run, 33 questions twice")
    args = parser.parse_args()
    if args.demo:
        if args.live or args.audit or args.cached_golden:
            parser.error("Run --demo separately")
        hit = _hit(load_corpus().chunks["8950_0"])
        evidence = Evidence()
        option, = evidence.search([hit])
        out = evidence.finish(json.dumps([option["id"]]), None, chunks=[hit],
                              refusal=answer.REFUSAL, attach=answer.attach_sanad)
        print(out["answer"])
        print(json.dumps(out["verification"], ensure_ascii=False, indent=2))
        return
    if args.repeats < 1:
        parser.error("Expected positive repeats")
    items = [json.loads(line) for line in GOLDEN_PATH.read_text(encoding="utf-8").splitlines() if line]
    if args.audit:
        report = audit(items, args.audit)
    elif args.live:
        report = live(items, args.live)
    else:
        report = offline(args.repeats)
    if args.cached_golden:
        report["offline_retrieval"] = cached_golden(items)
    print(json.dumps(report, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
