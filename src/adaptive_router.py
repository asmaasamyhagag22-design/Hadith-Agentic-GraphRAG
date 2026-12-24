"""Fit only on router_train. Keep the v2 fast path and a local fallback on embedding failure."""
from functools import lru_cache
from zipfile import BadZipFile

from src.utils import strip_diacritics
import json
import re
import numpy as np

from src.adaptive_index import ROOT, LARGE, DIMS, batch_size, embed, fingerprint, EmbeddingError
from src.config import RAW_DIR
from src.router import matched_chain_rule, normalize_for_routing


def rows(split):
    return [json.loads(line) for line in (RAW_DIR / f"{split}.jsonl").read_text().splitlines() if line]


def batch_vectors(questions, model, stage):
    size = batch_size(model, 128)
    return np.concatenate([embed(questions[i:i+size], model, stage)
                           for i in range(0, len(questions), size)])


def make_local():
    from sklearn.pipeline import make_pipeline
    from sklearn.feature_extraction.text import TfidfVectorizer
    from sklearn.linear_model import LogisticRegression
    return make_pipeline(TfidfVectorizer(analyzer="char_wb", ngram_range=(2, 5),
                                         preprocessor=normalize_for_routing, sublinear_tf=True),
                         LogisticRegression(C=5, class_weight="balanced", max_iter=500))


@lru_cache(maxsize=1)
def local():
    train = rows("router_train")
    return make_local().fit([r["question"] for r in train],
                            [int(r["expected_intent"] == "chain") for r in train])


def chain_rule(question):
    # Reuse the existing high-precision rules for colloquial "who" questions.
    rule = matched_chain_rule(question)
    if rule:
        return rule
    normalized = normalize_for_routing(question)
    if normalized.startswith("مين "):
        formal = re.sub(r"\bاللي\b", "الذي", "من " + normalized[4:])
        return matched_chain_rule(formal)
    return None


def train(model=LARGE):
    from sklearn.linear_model import LogisticRegression
    from sklearn.model_selection import StratifiedKFold, cross_val_predict
    from sklearn.metrics import balanced_accuracy_score
    train = rows("router_train")
    questions = [r["question"] for r in train]
    labels = np.array([int(r["expected_intent"] == "chain") for r in train])
    rules = np.array([bool(chain_rule(q)) for q in questions])
    vectors = batch_vectors([strip_diacritics(q) for q in questions], model, "router_train")
    cv = StratifiedKFold(5, shuffle=True, random_state=42)
    dense = LogisticRegression(C=5, class_weight="balanced", max_iter=500)
    report = {}
    for name, clf, x in [
        ("char", make_local(), questions),
        ("dense", dense, vectors),
    ]:
        pred = cross_val_predict(clf, x, labels, cv=cv, method="predict_proba")[:, 1]
        score, specificity, _, threshold = max(
            (balanced_accuracy_score(labels, rules | (pred >= t)),
             np.mean(~(rules | (pred >= t))[labels == 0]), -abs(t-.5), t)
            for t in np.arange(.25, .76, .01).round(2))
        report[name] = {"cv": score, "text_specificity": specificity, "threshold": threshold}
    final = dense.fit(vectors, labels)
    path = ROOT / model / "router.npz"
    path.parent.mkdir(exist_ok=True, parents=True)
    tmp = path.with_suffix(".tmp")
    with tmp.open("wb") as f:
        np.savez(f, model=model, training=fingerprint(train), w=final.coef_[0],
                 b=final.intercept_[0], report=json.dumps(report))
    tmp.replace(path)
    weights.cache_clear()
    return report


@lru_cache(maxsize=2)
def weights(model):
    with np.load(ROOT / model / "router.npz", allow_pickle=False) as data:
        if (str(data["model"]) != model or data["w"].shape != (DIMS[model],)
                or not np.isfinite(data["w"]).all() or not np.isfinite(float(data["b"]))
                or str(data["training"]) != fingerprint(rows("router_train"))):
            raise ValueError("Router model or training fingerprint mismatch")
        report = json.loads(str(data["report"]))
        if not all(0 <= report[k]["threshold"] <= 1 for k in ("dense", "char")):
            raise ValueError("Invalid router threshold")
        return data["w"], float(data["b"]), report


def classify(question, model, get_vector):
    if rule := chain_rule(question):
        return {"intent": "chain", "path": "rule", "matched_rule": rule}
    try:
        w, b, report = weights(model)
    except (OSError, ValueError, KeyError, TypeError, BadZipFile, EOFError):
        report = {"char": {"threshold": .5}}
    if "dense" in report:
        try:
            vector = get_vector(question)
            if vector is not None:
                p = float(1 / (1 + np.exp(-(vector @ w + b))))
                return decision(p, "dense", report)
        except (EmbeddingError, ValueError):
            pass
    return decision(float(local().predict_proba([question])[0, 1]), "char", report)


def decision(p, path, report):
    threshold = report[path]["threshold"]
    return {"intent": "chain" if p >= threshold else "text", "path": path,
            "probability": p, "threshold": threshold}


if __name__ == "__main__":
    from dotenv import load_dotenv
    load_dotenv()
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", choices=DIMS, default=LARGE)
    print(train(parser.parse_args().model))
