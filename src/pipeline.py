"""
مسار الاسترجاع وإعادة الترتيب الموحّد — نفس الإعداد المقيس في
evaluate.py و answer_eval.py والـ CLI و smoke_test.py.
"""

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from agent_mode import AGENT_ENV_VAR, DEFAULT_AGENT_MODE, resolve_agent_enabled, resolve_agent_mode
from config import (
    API_TIMEOUT_MS,
    use_openai,
    DOC_EXPANSIONS_G38_PATH,
    IDS_MATN,
    PROCESSED_CHUNKS_PATH,
    QUERIES_GEMINI001_CACHE_PATH,
    QUERIES_HYDE_G38_CACHE_PATH,
    VECTORS_EXPANSION_G38_GEMINI001,
    VECTORS_MATN,
    VECTORS_MATN_GEMINI001,
)
from experiment_variants import variant_text
from lexical import BM25Index
from rerank import DEFAULT_MODEL, DEFAULT_TOP_K_IN, RerankingRetriever
from retrieve import (
    HybridRetriever,
    Retriever,
    UpgradedRetriever,
    load_chunk_lookup,
)
from utils import MODEL_NAME

DEFAULT_MODE = "upgraded"
VALID_MODES = ("upgraded", "legacy", "adaptive")

VARIANT = "matn"
CANDIDATES = 50
RRF_K = 60
DENSE_WEIGHT = 1.0
BM25_WEIGHT = 1.0
RERANK_MODEL = DEFAULT_MODEL
TOP_K_IN = DEFAULT_TOP_K_IN
DEFAULT_K = 5

UPGRADED_WEIGHTS = (1.0, 0.0, 0.0, 0.0)
UPGRADED_HYDE_ALPHA = 0.7


def resolve_pipeline_mode(mode=None):
    """يحدد وضع المسار الفعّال (`upgraded` افتراضيًا، أو `legacy`)."""
    raw = mode if mode is not None else os.environ.get(
        "MUSNAD_RETRIEVAL_PIPELINE", DEFAULT_MODE
    )
    normalized = str(raw).strip().lower()
    if normalized not in VALID_MODES:
        raise ValueError(
            f"Unknown pipeline mode: {mode!r}. Expected one of {VALID_MODES}."
        )
    return normalized


def build_bm25(chunk_ids, variant, chunk_lookup):

    texts = [
        variant_text(chunk_lookup[chunk_id], variant)
        for chunk_id in chunk_ids
    ]

    bm25 = BM25Index(chunk_ids, texts)
    bm25.variant = variant

    return bm25


def build_legacy_pipeline(
    vectors_path=VECTORS_MATN,
    ids_path=IDS_MATN,
    chunks_path=PROCESSED_CHUNKS_PATH,
    chunk_lookup=None,
    rerank_model=RERANK_MODEL,
    top_k_in=TOP_K_IN,
    candidates=CANDIDATES,
    rrf_k=RRF_K,
    dense_weight=DENSE_WEIGHT,
    bm25_weight=BM25_WEIGHT,
):
    """
    يبني المسار المحلي التوافقي (بدون API للاسترجاع):
    - بحث دلالي على المتن فقط (multilingual-e5-base + FAISS IndexFlatIP)
    - BM25 على المتن فقط
    - دمج هجين بالـ RRF (candidates=50, rrf_k=60, أوزان متساوية)
    - إعادة ترتيب بـ mmarco-mMiniLMv2-L12-H384-v1 على أول 10 مرشحين
    """

    if chunk_lookup is None:
        chunk_lookup = load_chunk_lookup(chunks_path)

    matn_dense = Retriever.from_files(
        vectors_path=vectors_path,
        ids_path=ids_path,
        chunks_path=chunks_path,
        chunk_lookup=chunk_lookup,
    )

    bm25 = build_bm25(matn_dense.chunk_ids, VARIANT, chunk_lookup)

    hybrid = HybridRetriever(
        matn_dense,
        bm25,
        candidates=candidates,
        rrf_k=rrf_k,
        dense_weight=dense_weight,
        bm25_weight=bm25_weight,
    )

    pipeline = RerankingRetriever(
        hybrid,
        model_name=rerank_model,
        top_k_in=top_k_in,
        chunk_lookup=chunk_lookup,
    )
    pipeline.default_k = DEFAULT_K
    pipeline.mode = "legacy"

    return pipeline


def build_pipeline(
    mode=None,
    vectors_path=VECTORS_MATN,
    ids_path=IDS_MATN,
    chunks_path=PROCESSED_CHUNKS_PATH,
    chunk_lookup=None,
    rerank_model=RERANK_MODEL,
    top_k_in=TOP_K_IN,
    candidates=CANDIDATES,
    rrf_k=RRF_K,
    dense_weight=DENSE_WEIGHT,
    bm25_weight=BM25_WEIGHT,
    matn_vectors_path=VECTORS_MATN_GEMINI001,
    exp_vectors_path=VECTORS_EXPANSION_G38_GEMINI001,
    expansions_jsonl_path=DOC_EXPANSIONS_G38_PATH,
    query_cache_path=QUERIES_GEMINI001_CACHE_PATH,
    hyde_cache_path=QUERIES_HYDE_G38_CACHE_PATH,
    weights=UPGRADED_WEIGHTS,
    hyde_alpha=UPGRADED_HYDE_ALPHA,
    api_timeout_ms=API_TIMEOUT_MS,
    fallback_retriever=None,
    agent=None,
    embedding_model=None,
):
    """
    نقطة بناء مسار الاسترجاع الموحّدة للنظام:
    - `mode="upgraded"` (الافتراضي): gemini-embedding-001 (3072d) للمتن + HyDE (0.7:0.3)
      بأوزان (1:0:0:0) دون BM25 أو توسيع وثائق، مع رجوع تلقائي للمسار المحلي `legacy` عند فشل أو انتهاء مهلة API.
    - `mode="adaptive"`: OpenAI أو Gemini للتضمين مع BM25 مع التحقق الإلزامي من الاقتباسات.
    - `mode="legacy"`: المسار المحلي `multilingual-e5-base + BM25 + mmarco top-10`.
    """

    resolved_mode = resolve_pipeline_mode(mode)
    if resolved_mode == "adaptive":
        from src.adaptive import AdaptiveRetriever
        from src.adaptive_index import DIMS, LARGE
        selected = embedding_model or os.getenv("MUSNAD_EMBEDDING_MODEL", LARGE).strip()
        if selected not in DIMS:
            raise ValueError(f"Unsupported embedding model. Choose from {tuple(DIMS)}")
        if not use_openai():
            raise ValueError("Adaptive generation requires MUSNAD_PROVIDER=openai")
        pipeline = AdaptiveRetriever(model=selected, path=Path(chunks_path),
                                     expansions_path=Path(expansions_jsonl_path))
        pipeline.agent_mode = resolve_agent_mode(agent)
        pipeline.agent_enabled = resolve_agent_enabled(agent)
        return pipeline

    if chunk_lookup is None:
        chunk_lookup = load_chunk_lookup(chunks_path)

    def _legacy_factory():
        return build_legacy_pipeline(
            vectors_path=vectors_path,
            ids_path=ids_path,
            chunks_path=chunks_path,
            chunk_lookup=chunk_lookup,
            rerank_model=rerank_model,
            top_k_in=top_k_in,
            candidates=candidates,
            rrf_k=rrf_k,
            dense_weight=dense_weight,
            bm25_weight=bm25_weight,
        )

    agent_mode = resolve_agent_mode(agent)
    agent_enabled = resolve_agent_enabled(agent)

    if resolved_mode == "legacy":
        legacy_pipeline = _legacy_factory()
        legacy_pipeline.agent_mode = agent_mode
        legacy_pipeline.agent_enabled = agent_enabled
        return legacy_pipeline

    pipeline = UpgradedRetriever.from_files(
        matn_vectors_path=matn_vectors_path,
        exp_vectors_path=exp_vectors_path,
        expansions_jsonl_path=expansions_jsonl_path,
        ids_path=ids_path,
        chunks_path=chunks_path,
        query_cache_path=query_cache_path,
        hyde_cache_path=hyde_cache_path,
        chunk_lookup=chunk_lookup,
        weights=weights,
        hyde_alpha=hyde_alpha,
        candidates=candidates,
        rrf_k=rrf_k,
        api_timeout_ms=api_timeout_ms,
        fallback_retriever=fallback_retriever,
        fallback_factory=None if fallback_retriever is not None else _legacy_factory,
    )
    pipeline.default_k = DEFAULT_K
    if use_openai():
        from src.train_router import load_embedding_cache
        pipeline.cache_only = True
        for question, vec in load_embedding_cache().items():
            pipeline.query_vec_cache.setdefault(question, vec)
    pipeline.mode = "upgraded"
    pipeline.agent_mode = agent_mode
    pipeline.agent_enabled = agent_enabled

    return pipeline


def pipeline_config(retriever, k=DEFAULT_K):
    """وصف كامل قابل للمقارنة لإعداد مسار الاسترجاع وإعادة الترتيب."""

    if getattr(retriever, "mode", None) == "adaptive":
        from src.adaptive_index import GEMINI_MODELS
        return {"mode": "adaptive", "embedding_model": retriever.model, "k": k,
                "embedding_provider": "gemini" if retriever.model in GEMINI_MODELS else "openai",
                "generation_provider": "openai",
                "ntotal": len(retriever.ids), "version": retriever.version,
                "index_error": retriever.index_error, "expansion_error": retriever.expansion_error}
    if isinstance(retriever, UpgradedRetriever):
        return {
            "mode": "upgraded",
            "embedding_model": "gemini-embedding-001",
            "index_type": "dot_product_3072d",
            "vectors_path": retriever.matn_vectors_path,
            "exp_vectors_path": retriever.exp_vectors_path,
            "expansions_jsonl_path": retriever.expansions_jsonl_path,
            "ids_path": retriever.ids_path,
            "ntotal": int(retriever.matn_vectors.shape[0]),
            "chunk_ids": list(retriever.chunk_ids),
            "bm25_matn_chunk_ids": (
                list(retriever.bm25_matn.chunk_ids)
                if retriever.bm25_matn is not None
                else None
            ),
            "bm25_exp_chunk_ids": (
                list(retriever.bm25_exp.chunk_ids)
                if retriever.bm25_exp is not None
                else None
            ),
            "candidates": retriever.candidates,
            "rrf_k": retriever.rrf_k,
            "weights": tuple(retriever.weights),
            "hyde_alpha": retriever.hyde_alpha,
            "api_timeout_ms": retriever.api_timeout_ms,
            "rerank_model": None,
            "k": k,
        }

    hybrid = retriever.base
    dense = hybrid.dense
    bm25 = hybrid.bm25

    return {
        "mode": "legacy",
        "embedding_model": MODEL_NAME,
        "index_type": type(dense.index).__name__,
        "vectors_path": dense.vectors_path,
        "ids_path": dense.ids_path,
        "ntotal": dense.index.ntotal,
        "chunk_ids": list(dense.chunk_ids),
        "bm25_variant": getattr(bm25, "variant", None),
        "bm25_chunk_ids": list(bm25.chunk_ids),
        "candidates": hybrid.candidates,
        "rrf_k": hybrid.rrf_k,
        "dense_weight": hybrid.dense_weight,
        "bm25_weight": hybrid.bm25_weight,
        "rerank_model": retriever.model_name,
        "top_k_in": retriever.top_k_in,
        "k": k,
    }
