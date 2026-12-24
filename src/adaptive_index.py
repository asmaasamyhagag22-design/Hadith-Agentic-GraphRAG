"""Versioned OpenAI and Gemini matn indexes. No Vertex, query fixtures or labels in serving."""
import argparse
import base64
import hashlib
import json
import os
import time
from contextlib import contextmanager
from zipfile import BadZipFile

import httpx
import numpy as np

from src.config import PROCESSED_CHUNKS_PATH, PROCESSED_DIR
from src.utils import split_isnad_matn, strip_diacritics

SMALL = "text-embedding-3-small"
LARGE = "text-embedding-3-large"
GEMINI_001 = "gemini-embedding-001"
GEMINI_2 = "gemini-embedding-2"
GEMINI_MODELS = (GEMINI_001, GEMINI_2)
DIMS = {SMALL: 1536, LARGE: 3072, GEMINI_001: 3072, GEMINI_2: 3072}
ROOT = PROCESSED_DIR / "adaptive"
VERSION = "matn-strip-v1"


class IndexMismatch(ValueError):
    """Missing, stale, or incompatible retrieval data."""


class EmbeddingError(RuntimeError):
    pass


def fingerprint(obj):
    return hashlib.sha256(json.dumps(obj, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def documents(path=PROCESSED_CHUNKS_PATH):
    chunks = [c for c in json.loads(path.read_bytes()) if not c["metadata"]["reference_only"]]
    texts = [strip_diacritics(split_isnad_matn(c["text"])).strip() for c in chunks]
    ids = [c["id"] for c in chunks]
    if not ids or len(ids) != len(set(ids)) or not all(texts):
        raise IndexMismatch("Duplicate IDs or empty text")
    return chunks, texts, {"ids": ids, "corpus": fingerprint(chunks),
                           "texts": fingerprint(texts), "version": VERSION}


def manifest(source, model):
    if model in GEMINI_MODELS:
        return {**source, "provider": "google", "model": model, "dimensions": DIMS[model],
                "format": "retrieval-v1" if model == GEMINI_001 else "search-prefix-v1",
                "normalization": "l2"}
    return {**source, "provider": "openai", "model": model,
            "dimensions": DIMS[model], "normalization": "l2"}


def validate(matrix, n, model):
    if (matrix.shape != (n, DIMS[model]) or matrix.dtype != np.float32
            or not np.isfinite(matrix).all()
            or not np.allclose(np.linalg.norm(matrix, axis=1), 1, atol=1e-4)):
        raise IndexMismatch("Invalid vector shape, norm or values")
    return matrix


def save(path, matrix, metadata):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with tmp.open("wb") as f:
        np.savez(f, vectors=matrix, metadata=json.dumps(metadata),
                 digest=hashlib.sha256(matrix.tobytes()).hexdigest())
    tmp.replace(path)


def read(path, expected):
    try:
        return _read(path, expected)
    except (BadZipFile, EOFError, KeyError, TypeError) as exc:
        raise IndexMismatch("Corrupt index") from exc


def _read(path, expected):
    with np.load(path, allow_pickle=False) as archive:
        meta = json.loads(str(archive["metadata"]))
        if meta != expected:
            raise IndexMismatch("Index and current corpus/model disagree. Rebuild separately.")
        matrix = archive["vectors"]
        if hashlib.sha256(matrix.tobytes()).hexdigest() != str(archive["digest"]):
            raise IndexMismatch("Index checksum mismatch")
    return validate(matrix, len(meta["ids"]), meta["model"])


def record_usage(event, root=ROOT):
    root.mkdir(parents=True, exist_ok=True)
    with (root / "usage.jsonl").open("a", encoding="utf-8") as f:
        print(json.dumps({"timestamp": time.time(), **event}), file=f)


def embed(texts, model, purpose):
    if model in GEMINI_MODELS:
        from src.studio_embeddings import embed_studio
        return embed_studio(texts, model, purpose)
    if model not in (LARGE, SMALL):
        raise ValueError("Unsupported embedding model")
    key = os.getenv("OPENAI_API_KEY")
    if not key:
        raise EmbeddingError("Missing OPENAI_API_KEY")
    for attempt in range(3):
        try:
            response = httpx.post("https://api.openai.com/v1/embeddings",
                                  headers={"Authorization": "Bearer " + key}, timeout=60,
                                  json={"input": texts, "model": model, "encoding_format": "base64"})
        except httpx.HTTPError as exc:
            raise EmbeddingError(type(exc).__name__) from exc
        if response.is_success:
            break
        if response.status_code not in (429, 500, 502, 503, 504) or attempt == 2 or purpose == "query":
            raise EmbeddingError(f"HTTP {response.status_code}")
        time.sleep(min(30, 3 ** (attempt+1)))
    try:
        return decode(response.json(), model, len(texts), purpose)
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise EmbeddingError("Malformed embeddings response") from exc


def decode(data, model, count, purpose):
    record_usage({"model": model, "stage": purpose, "n": count,
                  "input": data["usage"]["total_tokens"]})
    rows = sorted(data["data"], key=lambda r: r["index"])
    if data["model"] != model or [r["index"] for r in rows] != list(range(count)):
        raise EmbeddingError("Unexpected response ordering or model")
    vectors = np.stack([np.frombuffer(base64.b64decode(r["embedding"], validate=True), dtype="<f4") for r in rows])
    norms = np.linalg.norm(vectors, axis=1, keepdims=True)
    if not np.isfinite(norms).all() or (norms <= 0).any():
        raise EmbeddingError("Invalid embedding norm")
    vectors /= norms
    return validate(vectors, count, model)


def batch_size(model, maximum):
    if model in GEMINI_MODELS:
        from src.studio_embeddings import BATCH_LIMIT
        return min(maximum, BATCH_LIMIT)
    return maximum


@contextmanager
def build_lock(model):
    """Local writers share a lock, including the manual Gemini 2 builder."""
    if model != GEMINI_2:
        yield
        return
    import fcntl
    root = ROOT / model
    root.mkdir(parents=True, exist_ok=True)
    with (root / ".build.lock").open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def batch_files(meta, batch):
    root = ROOT / meta["model"] / fingerprint(meta)
    for start in range(0, len(meta["ids"]), batch):
        partial = {**meta, "ids": meta["ids"][start:start + batch]}
        yield start, root / f"batch-{start}-{batch}.npz", partial


def build(model, batch=192):
    with build_lock(model):
        return _build(model, batch)


def _build(model, batch):
    batch = batch_size(model, batch)
    _, texts, source = documents()
    meta = manifest(source, model)
    root = ROOT / model / fingerprint(meta)
    path = root / "index.npz"
    if path.exists():
        read(path, meta)
        return path
    parts = []
    for start, part, partial in batch_files(meta, batch):
        end = start + batch
        if part.exists():
            vectors = read(part, partial)
        else:
            vectors = embed(texts[start:end], model, "index")
            save(part, vectors, partial)
        parts.append(vectors)
        print(f"{min(end, len(texts))}/{len(texts)}", flush=True)
    save(path, np.concatenate(parts), meta)
    read(path, meta)
    return path


if __name__ == "__main__":
    from dotenv import load_dotenv
    load_dotenv()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", choices=DIMS, default=LARGE)
    print(build(parser.parse_args().model))
