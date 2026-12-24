"""Gemini Developer API embeddings. Authentication is independent of Vertex and generation."""
import os
import re
import time

import httpx
import numpy as np

from src.adaptive_index import (
    DIMS, GEMINI_001, GEMINI_2, ROOT, EmbeddingError, record_usage, validate,
)

BATCH_LIMIT = 100
ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/models/"
USAGE_DIR = ROOT / "studio"


class DailyQuota(EmbeddingError):
    """Stop until the Pacific day changes."""


class RetryableError(EmbeddingError):
    """A request may have reached Gemini. Retain its quota reservation."""


class ConnectionFailed(RetryableError):
    """No connection was established, so no batch could have been sent."""


class RateLimit(EmbeddingError):
    def __init__(self, delay):
        super().__init__("Gemini HTTP 429")
        self.delay = delay


def request_item(text, model, document):
    item = {"model": f"models/{model}", "outputDimensionality": DIMS[model]}
    if model == GEMINI_001:
        item["taskType"] = "RETRIEVAL_DOCUMENT" if document else "RETRIEVAL_QUERY"
    elif model == GEMINI_2:
        text = ("title: none | text: " if document else "task: search result | query: ") + text
    else:
        raise ValueError("Unknown Gemini embedding model")
    item["content"] = {"parts": [{"text": text}]}
    return item


def retry_delay(response):
    """A daily quota is not recoverable by a brief retry. Never log the response body."""
    try:
        details = response.json()["error"]["details"]
        for detail in details:
            for rule in detail.get("violations", []):
                if "perday" in rule.get("quotaId", "").lower():
                    raise DailyQuota("Gemini daily embedding quota exhausted")
        for detail in details:
            match = re.fullmatch(r"([0-9]+(?:[.][0-9]+)?)s", detail.get("retryDelay", ""))
            if match:
                return min(90, float(match[1]) + 1)
    except (KeyError, ValueError, AttributeError, TypeError):
        pass
    return 60


def embed_studio(texts, model, purpose, *, key=None, attempt_id=None):
    key = key if key is not None else os.getenv("GEMINI_API_KEY")
    if not key:
        raise EmbeddingError("Missing GEMINI_API_KEY")
    if not 1 <= len(texts) <= BATCH_LIMIT:
        raise ValueError("Expected 1 to 100 Gemini inputs")
    items = [request_item(t, model, purpose in ("index", "compatibility")) for t in texts]
    url = ENDPOINT + model + ":batchEmbedContents"
    for attempt in range(3):
        try:
            response = httpx.post(url, json={"requests": items}, timeout=20 if purpose == "query" else 90,
                                  headers={"x-goog-api-key": key})
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
            raise ConnectionFailed(type(exc).__name__) from None
        except httpx.TransportError as exc:
            raise RetryableError(type(exc).__name__) from None
        except httpx.HTTPError as exc:
            raise EmbeddingError(type(exc).__name__) from None
        if response.is_success:
            break
        status = response.status_code
        # The daily runner budgets and records each HTTP attempt separately.
        if attempt_id is not None:
            if status == 429:
                raise RateLimit(retry_delay(response))
            if status in (408, 500, 502, 503, 504):
                raise RetryableError(f"Gemini HTTP {status}")
            raise EmbeddingError(f"Gemini HTTP {status}")
        if status not in (429, 500, 502, 503, 504) or attempt == 2 or purpose == "query":
            raise EmbeddingError(f"Gemini HTTP {status}")
        time.sleep(retry_delay(response) if status == 429 else 2 ** attempt)
    try:
        data = response.json()
        count = (data.get("usageMetadata") or {}).get("promptTokenCount")
        record_usage({"model": model, "stage": purpose, "n": len(items), "input": count,
                      **({"attempt_id": attempt_id} if attempt_id is not None else {}),
                      "characters": sum(len(i["content"]["parts"][0]["text"]) for i in items)},
                     root=USAGE_DIR)
        vectors = np.asarray([r["values"] for r in data["embeddings"]], dtype=np.float32)
        if vectors.shape != (len(items), DIMS[model]):
            raise EmbeddingError("Gemini batch shape mismatch")
        norms = np.linalg.norm(vectors, axis=1, keepdims=True)
        if not np.isfinite(norms).all() or (norms <= 0).any():
            raise EmbeddingError("Invalid Gemini vector")
        return validate(vectors / norms, len(items), model)
    except (KeyError, ValueError, TypeError, AttributeError):
        raise EmbeddingError("Malformed Gemini embedding response") from None
