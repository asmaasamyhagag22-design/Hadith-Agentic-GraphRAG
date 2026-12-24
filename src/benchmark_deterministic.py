"""Offline Sprint 1 benchmark. Never run a deferred request through a live model."""

import argparse
from collections import Counter
import hashlib
import json
import math
import os
from statistics import median
import subprocess
import sys
from time import perf_counter
from unittest.mock import patch

from src import answer
from src.chain_eval import DIRECT_OPERATIONS, evaluate_chain_predictions, load_chain_eval
from src.config import BASE_DIR, PROCESSED_DIR, RAW_DIR
from src.deterministic import Decision, parse_query
from src.router import classify_intent


def summary(times):
    return {
        "n": len(times),
        "median_ms": round(median(times), 4),
        "p95_ms": round(sorted(times)[math.ceil(.95 * len(times)) - 1], 4),
    }


def baseline(path, subset):
    """Compare exactly the same questions against the archived C5 agent run."""
    name = "c5_dev_results.json" if path.stem.endswith("dev") else "c5_chain_test_results.json"
    archive = PROCESSED_DIR / name
    if not archive.is_file():
        return None
    data = json.loads(archive.read_text(encoding="utf-8"))
    if data["dataset_sha256"] != hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest():
        raise ValueError("Archived baseline belongs to a different split")
    records = {row["id"]: row for row in data["runs"]["agent_on"]["records"]}
    rows = [records[item["id"]] for item in subset]
    if any(row["question"] != item["question"] for row, item in zip(rows, subset)):
        raise ValueError("Baseline question mismatch")
    return {
        **summary([r["latency_ms"] for r in rows]),
        **{key: sum(r[key] for r in rows) for key in ("pro_calls", "flash_calls", "embed_calls")},
    }


def measure_split(split, repeats):
    path = RAW_DIR / f"chain_eval_{split}.jsonl"
    all_items = load_chain_eval(path)
    decisions = [parse_query(i["question"]).decision for i in all_items]
    selected = [i for i, d in zip(all_items, decisions) if d == Decision.EXECUTE]
    if not selected:
        raise RuntimeError("No direct queries matched")
    warm = []
    predictions = []
    # Prevent any accidental fallback, including calls to the embedding router.
    with patch.object(answer, "resolve_agent_enabled", side_effect=AssertionError("deferred request")):
        for run in range(repeats + 1):
            for item in selected:
                start = perf_counter()
                out = answer.answer_with_details(item["question"], None, use_agent="auto")
                ms = (perf_counter() - start) * 1000
                if run == 0:
                    predictions.append(out)
                else:
                    warm.append(ms)

    scores = evaluate_chain_predictions(selected, predictions)
    old = baseline(path, selected)
    timing = summary(warm)
    return {
        "decisions": dict(Counter(decisions)),
        "by_type": dict(Counter(i["type"] for i in selected)),
        "correct": scores["answer_correct"],
        "routed": scores["routing_correct"],
        "no_extra_names": scores["no_hallucinated_narrators"],
        "abstention_correct": scores["abstention_correct"],
        "abstention_total": scores["abstention_total"],
        "failed_ids": [r["id"] for r in scores["rows"] if not (r["answer_correct"] and r["routing_correct"])],
        "warm": timing,
        "archived_agent_on": old,
        "median_reduction_pct": round(100 * (1 - timing["median_ms"] / old["median_ms"]), 4) if old else None,
    }


def regression():
    """Evaluate the composed route with local vectors only. No cache filling."""
    from src.train_router import CACHE_PATH, load_embedding_cache

    cache = load_embedding_cache() if CACHE_PATH.is_file() else {}
    report = {}
    for name in ("golden", "router_fresh2", "chain_eval_test"):
        rows = load_chain_eval(RAW_DIR / f"{name}.jsonl")
        counts = Counter()
        for row in rows:
            text = row["question"]
            q = parse_query(text)
            expected = row.get("expected_intent", "text" if name == "golden" and row["type"] != "narrator" else "chain")
            if q.decision != Decision.DEFER:
                counts["intercepted"] += 1
                if (expected != "chain" or q.decision != Decision.EXECUTE
                        or row["hadith_ids"] != [q.hadith_id]
                        or q.operation != DIRECT_OPERATIONS.get(row["type"])):
                    counts["wrong_intercepts"] += 1
            if text in cache:
                old = classify_intent(text, embedding=cache[text], version="v3")
                new = old if q.decision == Decision.DEFER else "chain"
                counts["cached"] += 1
                counts["v3_correct"] += old == expected
                counts["composed_correct"] += new == expected
        report[name] = {"n": len(rows), "wrong_intercepts": 0, **counts}
    return report


def cold_cli(runs):
    # Include interpreter startup and printing. Use a known direct question only.
    question = "مين رواة الحديث 9008؟"
    if parse_query(question).decision != Decision.EXECUTE:
        raise RuntimeError("Cold-start query no longer matches the offline path")
    times = []
    for _ in range(runs):
        start = perf_counter()
        proc = subprocess.run(
            [sys.executable, "-m", "src.answer", "-q", question],
            cwd=BASE_DIR, env={**os.environ, "MUSNAD_AGENT": "auto"},
            capture_output=True, text=True, check=True, timeout=10,
        )
        times.append((perf_counter() - start) * 1000)
        if "سجل MIS 2/1875" not in proc.stdout:
            raise RuntimeError("Unexpected cold CLI result")
    return summary(times)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--split", choices=("dev", "test"), default="dev")
    parser.add_argument("--repeats", type=int, default=30)
    parser.add_argument("--cold-runs", type=int, default=0)
    parser.add_argument("--regression", action="store_true")
    args = parser.parse_args()
    if args.repeats < 1 or args.cold_runs < 0:
        parser.error("Use positive repeats and non-negative cold runs")
    result = measure_split(args.split, args.repeats)
    if args.cold_runs:
        result["cold_cli"] = cold_cli(args.cold_runs)
    if args.regression:
        result["regression"] = regression()
    print(json.dumps(result, indent=2))
    if result["failed_ids"] or any(r["wrong_intercepts"] for r in result.get("regression", {}).values()):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
