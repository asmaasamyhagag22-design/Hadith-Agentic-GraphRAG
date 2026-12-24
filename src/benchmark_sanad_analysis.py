"""Offline algorithm timings and optional end-to-end replay of every selected pair."""

import argparse
from collections import defaultdict
from contextlib import closing
from itertools import combinations
import json
import math
from statistics import median
from time import perf_counter_ns
import tracemalloc

from src.deterministic import try_direct
from src.sanad_analysis.alignment import align, lcs
from src.sanad_analysis.comparison import index_paths
from src.sanad_context import open_graph


def summary(samples):
    return {"n": len(samples), "median_ms": round(median(samples) / 1e6, 6),
            "p95_ms": round(sorted(samples)[math.ceil(.95 * len(samples))-1] / 1e6, 6)}


def load_paths():
    paths = defaultdict(dict)
    with closing(open_graph(read_only=True)) as db:
        for hid, s, x, y in db.execute("""
            SELECT local_id, sanad_no, from_narrator_id, to_narrator_id
            FROM transmission JOIN hadith_mis_link
              ON book_no=mis_book_no AND hadith_no=mis_hadith_no
            ORDER BY local_id, CAST(sanad_no AS INTEGER), position
        """):
            paths[hid].setdefault(s, [x]).append(y)
    return {hid: {s: tuple(ids) for s, ids in group.items()}
            for hid, group in paths.items() if len(group) > 1}


def exhaustive_length(a, b):
    small, large = sorted((a, b), key=len)
    for size in range(len(small), -1, -1):
        for subseq in combinations(small, size):
            remaining = iter(large)
            if all(value in remaining for value in subseq):
                return size


def benchmark_algorithms(groups):
    samples = defaultdict(list)
    positional_errors = 0
    for paths in groups.values():
        start = perf_counter_ns()
        index_paths(paths)
        samples["index_per_group"].append(perf_counter_ns() - start)
        for a, b in combinations(paths.values(), 2):
            start = perf_counter_ns()
            same = sum(x == y for x, y in zip(a, b))
            samples["positional"].append(perf_counter_ns() - start)
            start = perf_counter_ns()
            common = set(a) & set(b)
            samples["set"].append(perf_counter_ns() - start)
            start = perf_counter_ns()
            reference = lcs(a, b)
            samples["lcs"].append(perf_counter_ns() - start)
            start = perf_counter_ns()
            guarded = align(a, b)
            samples["guarded"].append(perf_counter_ns() - start)
            start = perf_counter_ns()
            length = exhaustive_length(a, b)
            samples["exhaustive"].append(perf_counter_ns() - start)
            if reference != guarded or len(reference.matches) != length:
                raise ValueError(f"Alignment mismatch for {a!r} and {b!r}")
            positional_errors += same != len(common)
    return {"timings": {name: summary(rows) for name, rows in samples.items()},
            "positional_undercounts": positional_errors}


def timed_direct(text, samples):
    start = perf_counter_ns()
    response = try_direct(text)
    samples.append(perf_counter_ns() - start)
    if not response or "comparison" not in response["result"]:
        raise ValueError(f"Direct comparison failed for {text!r}")
    return response["result"]["comparison"]


def replay(groups):
    """Check each explicit pair against the corresponding multi-path projection."""
    samples = []
    for hid, paths in groups.items():
        whole = try_direct(f"قارن أسانيد الحديث {hid}")["result"]["comparison"]
        expected = list(combinations(paths, 2))
        for (s, t), pair in zip(expected, whole["pairs"], strict=True):
            selected = timed_direct(f"قارن بين الطريقين {s} و{t} للحديث {hid}", samples)
            if selected["selected_chain_ids"] != [s, t] or selected["pairs"] != [pair]:
                raise ValueError(f"Selection mismatch at {hid}/{s}/{t}")
    return summary(samples)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--all-pairs", action="store_true", help="Replay all selected pairs through Arabic queries")
    args = parser.parse_args()
    groups = load_paths()
    result = benchmark_algorithms(groups)
    for question in ("قارن بين الطريقين 1 و2 للحديث 9007", "قارن أسانيد الحديث 11723"):
        timed_direct(question, [])
        samples = []
        for _ in range(100):
            comparison = timed_direct(question, samples)
        tracemalloc.start()
        timed_direct(question, [])
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        result[question] = {**summary(samples), "pairs": len(comparison["pairs"]), "peak_python_bytes": peak}
    if args.all_pairs:
        result["all_selected_pairs"] = replay(groups)
    print(json.dumps(result, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
