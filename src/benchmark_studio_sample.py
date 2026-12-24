"""Compare dense retrieval on a common prefix while the Gemini 2 index is building.

This diagnostic uses only queries whose reference occurs in the prefix.
It does not estimate whole-corpus recall. Never serve incomplete indexes.
"""
import argparse
import json

import numpy as np
from dotenv import load_dotenv

from src.adaptive_index import (
    GEMINI_001, GEMINI_2, LARGE, ROOT, documents, fingerprint, manifest, read,
)
from src.adaptive_router import batch_vectors, rows
from src.benchmark_adaptive import metrics
from src.utils import strip_diacritics


def prefix_matrix(source, model, size):
    meta = manifest(source, model)
    root = ROOT / model / fingerprint(meta)
    path = root / "index.npz"
    if path.exists():
        return read(path, meta)[:size]
    if model != GEMINI_2:
        raise FileNotFoundError(path)
    parts = [read(root / f"batch-{i}-100.npz", {**meta, "ids": source["ids"][i:i+100]})
             for i in range(0, size, 100)]
    return np.concatenate(parts)


def sample(size):
    chunks, _, source = documents()
    if not 100 <= size <= len(chunks) or size % 100:
        raise ValueError("Use a positive multiple of 100 within the corpus")
    ids = [c["metadata"]["parent_id"] for c in chunks[:size]]
    present = set(ids)
    groups = {s: [r for r in rows(s) if r["type"] == "matn"
                  and present.intersection(r["hadith_ids"])] for s in ("synthetic_eval", "golden")}
    items = [r for group in groups.values() for r in group]
    questions = [strip_diacritics(r["question"]) for r in items]
    matrices = {m: prefix_matrix(source, m, size) for m in (GEMINI_2, GEMINI_001, LARGE)}
    report = {"documents": size, "prefix": fingerprint(source["ids"][:size]),
              "queries": fingerprint(questions), "models": {}}
    for model, matrix in matrices.items():
        vectors = batch_vectors(questions, model, "prefix_diagnostic")
        ranks = []
        for item, scores in zip(items, vectors @ matrix.T, strict=True):
            order = np.argsort(-scores, kind="stable")
            ranks.append(next(i for i, j in enumerate(order, 1) if ids[j] in item["hadith_ids"]))
        split = len(groups["synthetic_eval"])
        report["models"][model] = {s: metrics(r) for s, r in
                                    [("synthetic_eval", ranks[:split]), ("golden", ranks[split:])] if r}
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True)
    parser.add_argument("--size", type=int, default=800)
    args = parser.parse_args()
    load_dotenv()
    print(json.dumps(sample(args.size), indent=2))
