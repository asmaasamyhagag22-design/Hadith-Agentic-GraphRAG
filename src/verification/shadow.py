"""Read-only comparison of subsets of one or two source-verified excerpts.

No labels, retriever scores, generation, or edits to the displayed answer.
A marker match is a necessary lexical observation, never a relevance verdict.
"""
from itertools import combinations
import re

from src.router import normalize_for_routing
from .constraints import acts, constraints, supports

_MULTIPLE = re.compile(
    r"\b(?:[وبف]?(?:ال)?(?:روايتين|حديثين|دليلين|مصدرين|طرق|اسانيد|روايات|احاديث|ادلة|مصادر|"
    r"الفاظ|اختلاف|قارن|مقارنة|جميع|كافة|كل|سند|اسناد|راوي|رواة|روايتان|حديثان|مصدران|"
    r"رواية|لفظ|نصوص|طريقين|شواهد|دليلان)|اكثر من|من روى|[٢2] نص)\b")
_NUMBER = re.compile(
    r"\b(?:\d+|[وف]?(?:ال)?(?:واحد[ة]?|اثن[اي]ن|اثنت[اي]ن|ثلاث|اربع|خمس|ست|سبع|ثماني?|تسع|عشر)"
    r"(?:ة|ون|ين)?|مائة|الف|بضع)\b")
_POLARITY = re.compile(r"\b[وف]?(?:لا|لم|لن|ليس|ليست|الا|غير|دون|انما|او)\b")
_COUNT_REQUEST = re.compile(r"\b(?:كم|عدد|مقدار|قد ايه|كام)\b")
_UNIT = re.compile(r"\b[وفب]?(?:ركعة|ركعتين|ركعتان|صاع|صاعين|مد|نصف|ربع|ثلث)\b")
# Only a single complete direct quotation with a plain reporting formula. No
# removing arbitrary prefixes, trailing qualifications, or nested quotations.
_FRAME = re.compile(r'(?:قال رسول الله|قال النبي|عن النبي)(?: صلى الله عليه وسلم)?(?: قال)?')
_LAYOUT = str.maketrans("", "", "\u200e\u200f")


def layout(text):
    return " ".join(text.translate(_LAYOUT).split())


def direct_speech(text):
    parts = text.split('"')
    if (len(parts) == 3 and parts[2].strip() in ("", ".")
            and not re.search(r"[^\w\s\u064b-\u065f\u0670]", parts[0])
            and _FRAME.fullmatch(normalize_for_routing(parts[0]))):
        return parts[1].strip()
    return None


def coverage(question, texts):
    """Return a matrix of observed signals. Never pool constraints across spans."""
    groups = constraints(question)
    requested = sorted(acts(question))
    count = _COUNT_REQUEST.search(normalize_for_routing(question))
    labels = [g[0] for g in groups] + requested + (["quantity"] if count else [])
    if not labels:
        return [], [[] for _ in texts]
    matrix = []
    for text in texts:
        found = acts(text) if requested else set()
        row = [supports(text, [g]) for g in groups] + [act in found for act in requested]
        if count:
            norm = normalize_for_routing(text)
            row.append(bool(_NUMBER.search(norm) or _UNIT.search(norm)))
        matrix.append(row)
    return labels, matrix


def analyze(question, claims):
    """Indices refer to the original display order. Never return new source text."""
    if len(claims) not in (1, 2) or any(c["type"] != "quote" for c in claims):
        raise ValueError("Expected one or two verified excerpts")
    texts = [layout(c["text"]) for c in claims]
    if not all(texts):
        raise ValueError("Empty excerpt")
    indices = list(range(len(texts)))
    labels, matrix = coverage(question, texts)
    result = {"requirements": labels, "matrix": matrix, "keep": indices,
              "exact": indices, "guarded": indices, "reason": "single"}
    if len(texts) == 1:
        return result
    # Stable tie-break among equivalent copies only. Rank, IDs and lexical
    # similarity cannot establish equivalence.
    def key(i):
        return len(texts[i]), texts[i], claims[i]["chunk_id"], claims[i]["start"]

    exact = texts[0] == texts[1]
    if exact:
        result["exact"] = [min(indices, key=key)]
    if _MULTIPLE.search(normalize_for_routing(question)):
        return {**result, "reason": "multiple_or_provenance"}
    if labels and not all(all(row) for row in matrix):
        return {**result, "reason": "unresolved_constraints"}
    if exact:
        result["guarded"] = result["exact"]
    bodies = [direct_speech(t) for t in texts]
    same_body = bool(bodies[0] and bodies[0] == bodies[1])
    # Losing a distinct passage is forbidden. Shared speech is an exploratory
    # shadow candidate, only when explicit markers survive in the body itself.
    units = texts
    reason = "same_text" if exact else "distinct_text"
    if not exact and same_body:
        if labels and all(coverage(question, bodies)[1][0]):
            units, reason = bodies, "same_speech_review"
        else:
            reason = "unresolved_meaning"
    elif not exact:
        normalized = [normalize_for_routing(t) for t in texts]
        for pattern, flag in ((_NUMBER, "number_difference"), (_POLARITY, "qualifier_difference")):
            if pattern.findall(normalized[0]) != pattern.findall(normalized[1]):
                reason = flag
                break

    # Full passages are indivisible units, except for the strict speech-only
    # experiment above. Keep every distinct unit and its joint marker support.
    required = set(zip(units, map(tuple, matrix), strict=True))
    subsets = (subset for size in (1, 2) for subset in combinations(sorted(indices, key=key), size))
    keep = next(subset for subset in subsets
                if {(units[i], tuple(matrix[i])) for i in subset} == required)
    return {**result, "keep": sorted(keep), "reason": reason}
