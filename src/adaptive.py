"""Cold-capable retrieval with bounded, model-local caching and observable fallback."""
from functools import lru_cache
import numpy as np
import json
import re

from src.router import normalize_for_routing

from src import adaptive_router
from src.adaptive_index import (
    ROOT, LARGE, EmbeddingError, IndexMismatch, documents, embed, fingerprint, manifest, read,
)
from src.config import PROCESSED_CHUNKS_PATH, DOC_EXPANSIONS_G38_PATH
from src.lexical import BM25Index, reciprocal_rank_fusion, tokenize
from src.utils import strip_diacritics


# Ignore question framing only at the start. Keep negations and restrictions.
FRAMING = re.compile(r"^(?:هل يجوز |ما (?:هو |هي )?(?:حكم |فضل |ثواب |جزاء )?|هل |ايه (?:حكم |فضل |ثواب )?)")


def content_phrase(question):
    terms = tokenize(FRAMING.sub("", normalize_for_routing(question)))
    return " " + " ".join(terms) + " " if len(terms) >= 3 else None


def dialect_terms(question):
    """Supplement BM25 with Egyptian present-tense stems. Never replace the original."""
    tokens = tokenize(question)
    stems = [t[2:] for t in tokens if t.startswith("بي") and len(t) >= 4]
    return tokens + stems if stems else []


class AdaptiveRetriever:
    mode = "adaptive"
    default_k = 5

    def __init__(self, model=LARGE, path=PROCESSED_CHUNKS_PATH, cache_size=128,
                 expansions_path=None):
        self.model = model
        self.chunks, texts, source = documents(path)
        self.ids = source["ids"]
        self.by_id = {cid: i for i, cid in enumerate(self.ids)}
        self.lexical = BM25Index(self.ids, texts)
        self.normalized = [normalize_for_routing(t) for t in texts]
        self.expanded = None
        self.descriptions = {}
        self.expansion_error = None
        expansions_path = expansions_path or DOC_EXPANSIONS_G38_PATH
        try:
            exp = {r["chunk_id"]: r["expansion_text"] for r in map(
                json.loads, expansions_path.read_text().splitlines())}
            if set(exp) != set(self.ids):
                raise IndexMismatch("Unexpected expansion IDs")
            self.expanded = BM25Index(self.ids, [exp[i] for i in self.ids])
            self.descriptions = exp
        except (OSError, KeyError, ValueError, TypeError, AttributeError, ZeroDivisionError) as exc:
            self.expansion_error = type(exc).__name__
        meta = manifest(source, model)
        self.version = fingerprint(meta)
        self.index_error = None
        try:
            self.matrix = read(ROOT / model / self.version / "index.npz", meta)
        except (OSError, ValueError, KeyError) as exc:
            self.index_error = type(exc).__name__
            self.matrix = None
        self.vector = lru_cache(maxsize=cache_size)(self._vector)

    def _vector(self, question):
        return embed([strip_diacritics(question)], self.model, "query")[0]

    def route(self, question):
        return adaptive_router.classify(question, self.model, self.vector if self.matrix is not None else lambda _: None)

    def search(self, question, k=5, *, hint=None, diversify=False):
        scores = None
        error = self.index_error
        if self.matrix is not None:
            try:
                vector = self.vector(question)
                if hint:
                    vector = .7 * vector + .3 * self.vector(hint)
                    vector = vector / np.linalg.norm(vector)
                scores = self.matrix @ vector
            except (EmbeddingError, IndexMismatch) as exc:
                error = type(exc).__name__
        bm25 = self.lexical.bm25.get_scores(tokenize(question))
        lexical = [self.ids[i] for i in np.argsort(-bm25, kind="stable")[:50] if bm25[i] > 0]
        if scores is None and not lexical:
            raise EmbeddingError("No available retrieval path")
        semantic = [] if scores is None else [self.ids[i] for i in np.argsort(-scores, kind="stable")[:50]]
        expanded = []
        if self.expanded:
            s = self.expanded.bm25.get_scores(tokenize(question))
            expanded = [self.ids[i] for i in np.argsort(-s, kind="stable")[:50] if s[i] > 0]
        lists, weights = [semantic, lexical, expanded], [4, 1, 1]
        if hint:
            # A generated query is a recall aid only, never a source for rendering.
            phrase = self.lexical.bm25.get_scores(tokenize(hint))
            lists.append([self.ids[i] for i in np.argsort(-phrase, kind="stable")[:50] if phrase[i] > 0])
            weights.append(2)
        order = reciprocal_rank_fusion(lists, weights=weights) if semantic else lexical
        order = order[:k]
        if diversify:
            # Reserve independent slots. A rare phrase can disappear in rank fusion.
            order.extend(expanded[:3])
            definition = re.match(r"من (?:هو |هي )?(ال[ء-ي]+)\b", normalize_for_routing(question))
            if definition:
                pattern = re.compile(r"\b" + definition[1] + r" من\b")
                matches = [i for i, text in enumerate(self.normalized) if pattern.search(text)]
                matches.sort(key=lambda i: len(self.normalized[i]))
                order.extend(self.ids[i] for i in matches[:2])
            if terms := dialect_terms(question):
                adjusted = self.lexical.bm25.get_scores(terms)
                order.extend(self.ids[i] for i in np.argsort(-adjusted, kind="stable")[:2]
                             if adjusted[i] > 0)
            # Rerank only within the pool. Descriptions are never sent as evidence.
            if phrase := content_phrase(question):
                def has_phrase(cid):
                    fields = (self.normalized[self.by_id[cid]], self.descriptions.get(cid, ""))
                    return any(phrase in " " + " ".join(tokenize(t)) + " " for t in fields)
                order.sort(key=has_phrase, reverse=True)
        results = []
        for rank, cid in enumerate(dict.fromkeys(order), 1):
            idx = self.by_id[cid]
            c = self.chunks[idx]
            results.append({
                "chunk_id": cid, "hadith_id": c["metadata"]["parent_id"],
                "rank": rank, "metadata": c["metadata"], "text": c["text"],
                "score": None if scores is None else float(scores[idx]),
                "bm25": float(bm25[idx]), "fallback": error,
                "expanded_rank": expanded.index(cid)+1 if cid in expanded else None,
                "dense_rank": semantic.index(cid)+1 if cid in semantic else None,
                "lexical_rank": lexical.index(cid)+1 if cid in lexical else None,
            })
        return results
