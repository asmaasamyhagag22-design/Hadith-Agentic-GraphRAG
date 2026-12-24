"""Paid cold end-to-end validation. Use a new output log per run."""
import argparse
import json
import os
from time import perf_counter
from pathlib import Path
from unittest.mock import patch

from src import answer
from src.adaptive_index import DIMS, GEMINI_MODELS, ROOT, record_usage
from src.adaptive_router import rows
from src.openai_generation import DEFAULT_MODEL, usage_log

# Diagnostic probes only. No training/tuning labels or production lookups.
PROBES = [
    ("إيه أجر واحد صام شهر رمضان بإيمان واحتسب الأجر عند ربنا؟", "matn", [8950]),
    ("لو حد أكل وهو ناسي إنه صايم، يكمل صيامه؟", "matn", []),
    ("إيه اللي بيقوله الحديث عن اللي بيدل الناس على الخير؟", "matn", []),
    ("ايه ثواب صيام رمضات ايمانا واحتسابا؟", "matn", [8950]),
    ("ما ثواب الصدقة يوم الأربعاء تحديدًا؟", "refusal", []),
    ("كم ركعة في صلاة الاستسقاء يوم الثلاثاء تحديدًا؟", "refusal", []),
    ("إيه ثواب حفظ أول عشر آيات من سورة الكهف؟", "matn", [9052]),
    ("مين الصحابي اللي نقل لنا حديث الأعمال بالنيات؟", "narrator", [12068]),
    ("مين اللي روى حديث كافل اليتيم عن النبي؟", "narrator", [14561]),
    ("ما عدد الطرق المسجلة للحديث 9007؟", "direct", [9007]),
]


def fixed_hits(items, path):
    """Freeze the Sprint 3 text candidates and compare evidence selection alone."""
    from src.verification.source import load_corpus
    records = [r for r in map(json.loads, path.read_text().splitlines())
               if r["mode"] == "on" and r["type"] in ("matn", "refusal")]
    corpus = load_corpus()
    for item, record in zip(items, records, strict=True):
        if record["question"] != item["question"] or len(record["retrieved"]) != 5:
            raise ValueError("Unexpected paired run")
        yield [{"chunk_id": cid, "text": corpus.chunks[cid]["text"],
                "hadith_id": corpus.chunks[cid]["metadata"]["parent_id"]}
               for cid in record["retrieved"]]


def run(pipeline, item, label, fixed=None):
    q = item["question"]
    pipeline.vector.cache_clear()
    usage_dir = ROOT / "studio" if pipeline.model in GEMINI_MODELS else ROOT
    tokens = []
    token = usage_log.set(tokens)
    start = perf_counter()
    try:
        routes = []
        route = pipeline.route

        def trace(question):
            result = route(question)
            routes.append(result)
            return result

        if fixed is not None:
            with patch.object(pipeline, "search", return_value=fixed):
                out = answer.answer_with_details(q, pipeline, use_agent=False)
        else:
            with patch.object(pipeline, "route", trace):
                out = answer.answer_with_details(q, pipeline, use_agent="auto")
    finally:
        usage_log.reset(token)
        for usage in tokens:
            record_usage({"model": DEFAULT_MODEL, "stage": label, "input": usage.get("input_tokens", 0),
                          "cached": (usage.get("input_tokens_details") or {}).get("cached_tokens", 0),
                          "output": usage.get("output_tokens", 0)}, root=usage_dir)
    ms = (perf_counter()-start)*1000
    ids = answer.cited_ids(out["answer"])
    report = out["verification"]
    chunks = out["chunks"]
    info = pipeline.vector.cache_info()
    warm = None
    if routes and routes[0]["intent"] == "text" and chunks and not chunks[0].get("fallback"):
        start = perf_counter()
        repeated = pipeline.search(q, k=5, diversify=True)
        warm = {"ms": round((perf_counter() - start)*1000, 3),
                "same": repeated == chunks[:len(repeated)],
                "extra_misses": pipeline.vector.cache_info().misses - info.misses}
    return {"embedding_model": pipeline.model, "route": routes, "warm_retrieval": warm, "version": pipeline.version,
            "question": q, "type": item["type"], "gold": item["hadith_ids"],
            "displayed_ids": [claim["hadith_id"] for claim in report["claims"]
                              if claim["type"] == "quote"],
            "cited": sorted(ids), "refused": out["answer"] == answer.REFUSAL,
            "answer": out["answer"], "verification": report,
            "agent": out.get("agent_used", False), "fallback": out.get("agent_fallback", False),
            "direct": out.get("execution") == "direct", "regenerated": out["regenerated"],
            "elapsed_ms": round(ms, 3), "usage": tokens,
            "query_cache": info._asdict(),
            "candidates": [{k:c.get(k) for k in ("chunk_id","hadith_id","rank","score","bm25",
                            "dense_rank","lexical_rank","expanded_rank","fallback")} for c in chunks]}


if __name__ == "__main__":
    from src.pipeline import build_pipeline
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--embedding-model", choices=DIMS)
    parser.add_argument("--live", type=Path, required=True)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--probes", action="store_true")
    group.add_argument("--fixed", type=Path, help="Sprint 3 paired run to replay (text only)")
    args = parser.parse_args()
    os.environ.update(MUSNAD_PROVIDER="openai", MUSNAD_VERIFICATION="on")
    pipeline = build_pipeline(mode="adaptive", agent="auto", embedding_model=args.embedding_model)
    if not args.fixed and (pipeline.index_error or pipeline.expansion_error):
        raise RuntimeError(pipeline.index_error or pipeline.expansion_error)
    items = rows("golden")
    if args.probes:
        previous = {r["question"] for split in ("router_train", "golden", "synthetic_eval",
                    "router_fresh2","chain_eval_test") for r in rows(split)}
        items = [{"question":q,"type":t,"hadith_ids":ids} for q,t,ids in PROBES]
        if any(i["question"] in previous for i in items):
            raise ValueError("Repeated question in diagnostic set")
    if args.fixed:
        items = [r for r in items if r["type"] in ("matn", "refusal")]
        evidence = list(fixed_hits(items, args.fixed))
    with args.live.open("x") as f:
        for i, item in enumerate(items, 1):
            r = run(pipeline, item, args.live.stem, evidence[i-1] if args.fixed else None)
            print(json.dumps(r, ensure_ascii=False), file=f, flush=True)
            print(i, r["verification"]["status"], r["cited"], len(r["usage"]), flush=True)
