"""Replay saved adaptive text selections against their exact source. No model calls."""
import argparse
from collections import Counter
from hashlib import sha256
import json
import math
from pathlib import Path
from statistics import median
from time import perf_counter_ns

from src.config import GOLDEN_PATH, PROCESSED_DIR
from src.verification.selection import render_quote
from src.verification.source import load_corpus
from src.verification.shadow import analyze

ROOT = PROCESSED_DIR / "adaptive"
RUNS = [ROOT / name for name in ("studio/golden001.jsonl", "cold6.jsonl", "cold7.jsonl")]


def ordered_quotes(record, corpus):
    """Fail closed on stale spans, unoffered passages and changed display order."""
    report = record["verification"]
    claims = report["claims"]
    if report["status"] != "VERIFIED" or not claims:
        raise ValueError("Expected verified text selections")
    offered = {(c["chunk_id"], c["hadith_id"]) for c in record["candidates"]}
    for claim in claims:
        cid = claim["chunk_id"]
        if (cid, claim["hadith_id"]) not in offered or cid not in corpus.chunks:
            raise ValueError("Missing source candidate")
        span = corpus.lookup({"chunk_id": cid, "hadith_id": claim["hadith_id"],
                              "text": corpus.chunks[cid]["text"]})
        expected = corpus.quote(span)
        if any(claim.get(k) != v for k, v in expected.items()):
            raise ValueError("Claim differs from its source")
    if record["answer"] != "\n\n".join(map(render_quote, claims)):
        raise ValueError("Displayed excerpt or order differs from verified claims")
    order = [c["hadith_id"] for c in claims]
    if sorted(set(order)) != record["cited"] or record.get("displayed_ids", order) != order:
        raise ValueError("Inconsistent citation metadata")
    return claims


def verified_rows(path):
    from src.answer import REFUSAL
    corpus = load_corpus()
    items = list(map(json.loads, GOLDEN_PATH.read_text(encoding="utf-8").splitlines()))
    records = list(map(json.loads, path.read_text(encoding="utf-8").splitlines()))
    for n, (item, r) in enumerate(zip(items, records, strict=True), 1):
        if (item["question"] != r["question"] or item["type"] != r["type"]
                or item["hadith_ids"] != r["gold"] or r["refused"] != (r["answer"] == REFUSAL)):
            raise ValueError(f"Evaluation record mismatch at {n}")
        if item["type"] == "narrator":
            continue
        if r["refused"]:
            if (r["verification"]["claims"] or r["cited"]
                    or r["verification"]["status"] != "INSUFFICIENT_EVIDENCE"):
                raise ValueError(f"Invalid refusal at {n}")
        else:
            ordered_quotes(r, corpus)
        yield n, r


def replay_display(record):
    """Exercise the real serving path with recorded final choices, never an API.

    Old runs have no pre-filter selections or original retry hints. Rebuild only
    the saved added chunks per round and map final passages to fresh handles.
    """
    from src.answer import REFUSAL
    from src.verification.sufficiency import answer_from_evidence

    corpus = load_corpus()
    attempts = record["verification"]["attempts"]
    candidates = record["candidates"]
    final = record["verification"]["claims"]

    class RecordedPool:
        turn = 0
        offset = 0

        def search(self, question, **kwargs):
            count = attempts[self.turn]["added"]
            self.turn += 1
            part = candidates[self.offset:self.offset+count]
            self.offset += count
            return [dict(c, text=corpus.chunks[c["chunk_id"]]["text"]) for c in part]

    pool = RecordedPool()

    def choose(question, *, system_instruction, model):
        options = json.loads(system_instruction.rsplit("\n", 1)[1])
        ids = []
        if pool.turn == len(attempts):
            for c in final:
                matches = [o["id"] for o in options if o["hadith_id"] == c["hadith_id"]
                           and o["matn"] == c["text"]]
                if len(matches) != 1:
                    raise ValueError("Cannot uniquely recover a final selection")
                ids.append(matches[0])
        return json.dumps({"decision": "answer" if ids else "insufficient", "ids": ids, "hint": ""})

    result = answer_from_evidence(record["question"], pool, 5, None, choose, "offline",
                                  lambda *a, **kw: ([], None), REFUSAL)
    verified = result["verification"]
    if (result["answer"] != record["answer"] or pool.offset != len(candidates)
            or pool.turn != len(attempts) or verified["status"] != record["verification"]["status"]
            or [c["chunk_id"] for c in verified["claims"]] != [c["chunk_id"] for c in final]):
        raise ValueError("Offline display replay diverged from the recorded answer")
    return verified.get("evidence_shadow")


def count_selection(stats, record, claims):
    ids = {c["hadith_id"] for c in claims}
    matched = bool(ids.intersection(record["gold"]))
    stats.update(hits=int(matched), excerpts=len(claims), extra_ids=len(ids.difference(record["gold"])),
                 characters=sum(len(c["text"]) for c in claims))
    return matched


def replay(path):
    counters = {k: Counter() for k in ("baseline", "first_only", "exact", "guarded", "shadow")}
    losses = {k: [] for k in counters}
    cases, refusals, false_refusals = [], [], []
    timings, order_changes, lost_markers = [], [], []
    reasons = Counter()
    for n, r in verified_rows(path):
        try:
            observed = replay_display(r)
        except ValueError as exc:
            raise ValueError(f"{path.name}, row {n}: {exc}") from exc
        if r["type"] == "refusal":
            refusals.append(r["refused"])
            continue
        if r["refused"]:
            false_refusals.append(n)
            continue
        claims = r["verification"]["claims"]
        start = perf_counter_ns()
        proposal = analyze(r["question"], claims)
        timings.append(perf_counter_ns() - start)
        if observed != proposal:
            raise ValueError("Shadow results differ between replay and serving")
        reasons[proposal["reason"]] += 1
        variants = {"baseline": claims, "first_only": claims[:1]}
        for name, field in (("exact", "exact"), ("guarded", "guarded"), ("shadow", "keep")):
            variants[name] = [claims[i] for i in proposal[field]]
        hits = {name: count_selection(counters[name], r, kept) for name, kept in variants.items()}
        for name, hit in hits.items():
            if hits["baseline"] and not hit:
                losses[name].append(n)

        # Compare passages, not display positions, after reversing each pair.
        if len(claims) == 2:
            rev = claims[::-1]
            reverse = analyze(r["question"], rev)
            if sorted(rev[i]["chunk_id"] for i in reverse["keep"]) != sorted(
                    c["chunk_id"] for c in variants["shadow"]):
                order_changes.append(n)
        matrix = proposal["matrix"]
        # Every jointly observed group must still occur together in one passage.
        if any(not any(all(not a or b for a, b in zip(row, matrix[j], strict=True))
                       for j in proposal["keep"]) for row in matrix):
            lost_markers.append(n)
        ranks = {c["chunk_id"]: c["rank"] for c in r["candidates"]}
        cases.append({"row": n, "question": r["question"], "gold": r["gold"],
                      "displayed": [c["chunk_id"] for c in claims],
                      "retrieval_ranks": [ranks[c["chunk_id"]] for c in claims],
                      "positions": [[c["start"], c["end"]] for c in claims],
                      "model_order": [a.get("model_order") for a in r["verification"]["attempts"]],
                      "hits": hits, "proposal": proposal,
                      "proposed_chunks": [c["chunk_id"] for c in variants["shadow"]],
                      "excluded_chunks": [c["chunk_id"] for i, c in enumerate(claims)
                                          if i not in proposal["keep"]]})
    passed = (len(cases) == 27 and counters["shadow"]["hits"] == 27 and not false_refusals
              and len(refusals) == sum(refusals) == 3 and not losses["shadow"]
              and not order_changes and not lost_markers)
    return {"run": path.stem, "sha256": sha256(path.read_bytes()).hexdigest(),
            "matn": len(cases)+len(false_refusals), "false_refusals": false_refusals,
            "correct_refusals": sum(refusals), "refusal_count": len(refusals),
            "unchanged_displays": len(cases)+len(false_refusals)+len(refusals),
            "policies": counters, "lost_rows": losses, "reason_counts": reasons,
            "pairs_reversed": sum(len(c["displayed"]) == 2 for c in cases),
            "permutation_failures": order_changes, "lost_marker_rows": lost_markers,
            "policy_us": {"median": median(timings)/1000,
                          "p95": sorted(timings)[math.ceil(.95*len(timings))-1]/1000} if timings else {},
            "passed": passed, "cases": cases}


def stress():
    """Construct local controls from development records only. Never label a distractor false."""
    from src.router import normalize_for_routing
    corpus = load_corpus()
    items = list(map(json.loads, (GOLDEN_PATH.parent / "synthetic_eval.jsonl").read_text().splitlines()))
    spans = {}
    for cid, span in corpus.spans.items():
        spans.setdefault(span.hadith_id, []).append(cid)
    samples = []
    for item in items:
        cids = [cid for hid in item["hadith_ids"] for cid in spans.get(hid, [])]
        if len(cids) != 1:
            raise ValueError("Development control needs one known source passage")
        cid = cids[0]
        quote = corpus.quote(corpus.lookup({"chunk_id": cid, "hadith_id": corpus.spans[cid].hadith_id,
                                            "text": corpus.chunks[cid]["text"]}))
        samples.append((item["question"], quote, set(normalize_for_routing(quote["text"]).split())))
    counts = Counter()
    for question, target, words in samples:
        # Closest distinct development passage by token Jaccard, without a model.
        _, other, _ = max((s for s in samples if s[1]["hadith_id"] != target["hadith_id"]),
                          key=lambda s: len(words & s[2]) / len(words | s[2]))
        pair = [target, other]
        selection = analyze(question, pair)
        removed = analyze(question, [other])
        duplicate = analyze(question, [target, target])
        counts.update(pairs=1, known_target_retained=0 in selection["keep"],
                      duplicates_collapsed=len(duplicate["keep"]) == 1,
                      protected_duplicates=duplicate["reason"] == "multiple_or_provenance",
                      unresolved_duplicates=duplicate["reason"] == "unresolved_constraints",
                      observed_requirements=bool(selection["requirements"]))
        # Ablate the sole designated source. Observe loss of lexical signals
        # without inferring that the underlying question is unanswerable.
        for before, after in zip(selection["matrix"][0],
                                 removed["matrix"][0], strict=True):
            if before and not after:
                counts["unique_markers_removed"] += 1
        if (removed["keep"] != [0] or removed["matrix"] != selection["matrix"][1:]
                or removed["requirements"] != selection["requirements"]):
            raise ValueError("Coverage leaked from ablated source")
        counts["ablations"] += 1
    return dict(counts)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("runs", type=Path, nargs="*", default=RUNS)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    results = [replay(path) for path in args.runs]
    controls = stress()
    report = {"source_sha256": load_corpus().fingerprint,
              "golden_sha256": sha256(GOLDEN_PATH.read_bytes()).hexdigest(),
              "development": controls, "runs": results}
    if args.output:
        if args.output.suffix != ".json" or args.output.exists():
            parser.error("Choose a new .json report path")
        with args.output.open("x", encoding="utf-8") as stream:
            print(json.dumps(report, ensure_ascii=False, indent=2), file=stream)
    print(json.dumps(controls))
    for result in results:
        print(json.dumps({k: v for k, v in result.items() if k != "cases"}, ensure_ascii=False))
    if not all(r["passed"] for r in results) or controls["known_target_retained"] != controls["pairs"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
