"""Cold checks: compute new query vectors in batches, with no persisted evaluation vectors."""
from collections import Counter
import json
import numpy as np

from src.adaptive import AdaptiveRetriever
from src.adaptive_index import LARGE, DIMS
from src.adaptive_router import batch_vectors, classify, rows
from src.deterministic.parser import parse_query
from src.deterministic.models import Decision
from src.lexical import reciprocal_rank_fusion
from src.utils import strip_diacritics


def router_scores(model):
    scores = {}
    for split in ("router_fresh2", "chain_eval_test", "golden"):
        items = rows(split)
        vectors = batch_vectors([strip_diacritics(i["question"]) for i in items], model, "routing_test")
        results = {}
        for name in ("char", "dense"):
            errors = []
            paths = Counter()
            for item, v in zip(items, vectors, strict=True):
                q = item["question"]
                expected = item.get("expected_intent", "text" if split == "golden" and item["type"] != "narrator" else "chain")
                if parse_query(q).decision != Decision.DEFER:
                    decision = {"path": "direct", "intent": "chain"}
                else:
                    decision = classify(q, model, lambda _: v if name == "dense" else None)
                paths[decision["path"]] += 1
                if decision["intent"] != expected:
                    errors.append(item.get("id", q))
            results[name] = {"n": len(items), "correct": len(items)-len(errors), "errors": errors, "paths": paths}
        scores[split] = results
    return scores


def metrics(ranks):
    return {**{f"hit@{k}": sum(r <= k for r in ranks) for k in [1, 5, 10, 20, 50]},
            "n": len(ranks), "mrr10": round(sum(1/r for r in ranks if r <= 10)/len(ranks), 4)}


def evaluate(model, split="synthetic_eval"):
    pipeline = AdaptiveRetriever(model=model)
    if pipeline.index_error or pipeline.expansion_error:
        raise ValueError("Expected both indexes for the benchmark")
    matrix = pipeline.matrix
    items = [r for r in rows(split) if r["type"] == "matn"]
    q = [strip_diacritics(r["question"]) for r in items]
    queries = batch_vectors(q, model, "retrieval_" + split)
    ids = pipeline.ids
    lexical = pipeline.lexical
    # Share each freshly computed vector across all variants of the same query.
    fresh = {r["question"]: v for r, v in zip(items, queries, strict=True)}
    pipeline.vector = fresh.__getitem__
    selected = []
    ranks = {k: [] for k in ("dense", "bm25", "rrf_1", "rrf_2", "rrf_4", "rrf_8")}
    for item, scores in zip(items, queries @ matrix.T, strict=True):
        dense = [ids[i] for i in np.argsort(-scores, kind="stable")[:50]]
        sparse = lexical.ranked_ids(item["question"], 50)
        orders = {"dense": dense, "bm25": sparse}
        for w in (1, 2, 4, 8):
            orders[f"rrf_{w}"] = reciprocal_rank_fusion([dense,sparse], weights=[w, 1])[:50]
        hits = pipeline.search(item["question"], k=5, diversify=True)
        selected.append(next((i for i, hit in enumerate(hits, 1)
                              if hit["hadith_id"] in item["hadith_ids"]), 999))
        for name, order in orders.items():
            rank = next((i for i, cid in enumerate(order, 1)
                         if int(cid.split("_")[0]) in item["hadith_ids"]), 999)
            ranks[name].append(rank)
    report = {name: metrics(r) for name, r in ranks.items()}
    report["adaptive_initial"] = {"n": len(selected), "hit@1": selected.count(1),
                                  "hit@5": sum(r <= 5 for r in selected),
                                  "in_pool": sum(r < 999 for r in selected)}
    return report


if __name__ == "__main__":
    from dotenv import load_dotenv
    import argparse
    load_dotenv()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", choices=DIMS, default=LARGE)
    parser.add_argument("--router", action="store_true")
    opts = parser.parse_args()
    report = {"model": opts.model, "dev": evaluate(opts.model)}
    if opts.router:
        report["router"] = router_scores(opts.model)
    print(json.dumps(report, ensure_ascii=False, indent=2))
