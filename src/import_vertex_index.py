"""Import the known Vertex 001 snapshot only after a live Gemini API compatibility check."""
import argparse
import hashlib
import json

import numpy as np

from src.adaptive_index import (
    ROOT, GEMINI_001, IndexMismatch, documents, embed, fingerprint, manifest, read, save, validate,
)
from src.config import IDS_MATN, VECTORS_MATN_GEMINI001
from src.utils import split_isnad_matn, strip_diacritics

# Bind the opaque .npy snapshot to its known source and row order.
SNAPSHOT = "8fa8327f4d60f48873b2ea8d152eb8e1f9290227630c316684dec33be6a43e9e"
IDS = "b2bd56b81406156140f9afb9d300bb077a125cbe71ce2fd8fd42de27377321c5"
TEXTS = "5666d30fee9a14118b262f2239224ed6b821dbfd03c1452fc7bd4d3238f8a894"


def verify_sample(matrix, texts, changed):
    # Always re-embed the handful of changed texts. Validate on untouched rows.
    stable = np.setdiff1d(np.arange(len(texts)), changed)
    sample = stable[np.linspace(0, len(stable)-1, 32, dtype=int)]
    rows = [*sample, *changed]
    fresh = embed([texts[i] for i in rows], GEMINI_001, "compatibility")
    cosine = (fresh[:len(sample)] * matrix[sample]).sum(axis=1)
    if not np.all(cosine >= .995):
        raise IndexMismatch("Vertex and Gemini API embeddings disagree. Build a new index.")
    if changed:
        matrix[changed] = fresh[len(sample):]
    return {"checked": len(sample), "min_cosine": float(cosine.min()),
            "mean_cosine": float(cosine.mean()), "replaced": len(changed)}


def migrate():
    chunks, texts, source = documents()
    meta = manifest(source, GEMINI_001)
    path = ROOT / GEMINI_001 / fingerprint(meta) / "index.npz"
    if path.exists():
        read(path, meta)
        return {"existing": True, "version": fingerprint(meta)}
    original = [strip_diacritics(split_isnad_matn(c["text"])) for c in chunks]
    if (source["ids"] != json.loads(IDS_MATN.read_bytes()) or fingerprint(source["ids"]) != IDS
            or fingerprint(original) != TEXTS):
        raise IndexMismatch("Vertex corpus or row order changed")
    with VECTORS_MATN_GEMINI001.open("rb") as f:
        if hashlib.file_digest(f, "sha256").hexdigest() != SNAPSHOT:
            raise IndexMismatch("Unrecognized Vertex snapshot")
        f.seek(0)
        matrix = validate(np.load(f, allow_pickle=False), len(texts), GEMINI_001)
    changed = [i for i, t in enumerate(texts) if original[i] != t]
    report = verify_sample(matrix, texts, changed)
    save(path, matrix, meta)
    read(path, meta)
    report.update(version=fingerprint(meta), snapshot=SNAPSHOT)
    path.with_name("migration.json").write_text(json.dumps(report, indent=2))
    return report


if __name__ == "__main__":
    from dotenv import load_dotenv
    load_dotenv()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True)
    parser.parse_args()
    print(json.dumps(migrate()))
