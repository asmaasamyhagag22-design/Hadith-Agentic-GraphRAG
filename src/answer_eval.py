"""
قياس أخطاء الإجابة — مش الاسترجاع.

`evaluate.py` بيقول هل الحديث الصح وصل للسياق. الملف ده
بيقول إيه اللي حصل بعد كده: هل استشهد برقم مش موجود؟ هل
رفض وهو شايف الإجابة؟ هل رفض في السؤال اللي مالوش إجابة؟

**حساب المقاييس** هنا برمجي بالكامل — مفيش حَكَم LLM —
فهو محتوم ومتكرر ومجاني.

**تشغيل التقييم نفسه مش مجاني.** الملف ده بينادي مولّد
الإجابة (Gemini عبر Vertex) لكل سؤال في كل إعداد، فبيستهلك
حصة وتكلفة. الجزء المجاني هو تحويل المخرَج لأرقام، مش
إنتاج المخرَج.

ملاحظة على التصميم: `invalid_citation_attempts` بتتقاس على
**مخرَج الموديل الخام** قبل أي تصفية. لو قِسناها بعد
التصفية هتطلع صفر دايمًا بحكم البناء، وده رقم بلا معنى.
"""

import sys
import re
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from config import GOLDEN_PATH, VECTORS_MATN_GEMINI001
from evaluate import load_golden
from pipeline import DEFAULT_K, RERANK_MODEL, build_pipeline
from rerank import DEFAULT_MODEL, RerankingRetriever
from sanad_context import LINKED_WITH_RECORDED_ISNAD
from answer import (
    MODEL,
    answer_with_details,
    cited_ids,
    validate_answer,
    REFUSAL,
    VALID_ANSWER,
    VALID_REFUSAL,
)

DEFAULT_RERANKERS = (RERANK_MODEL,)


def is_refusal(answer):

    return REFUSAL.split("لا تجيب")[0].strip() in answer or REFUSAL in answer


class Counter:

    def __init__(self):
        self.rows = []

    def add(self, **kwargs):
        self.rows.append(kwargs)

    def rate(self, key, among=None):

        rows = [r for r in self.rows if among is None or r.get(among)]

        if not rows:
            return None, 0, 0

        hits = sum(1 for r in rows if r.get(key))
        return hits / len(rows), hits, len(rows)


def evaluate_answers(
    retriever,
    items,
    k=DEFAULT_K,
    enforce_citations=True,
    self_correct=False,
    model=MODEL,
):

    counter = Counter()

    for idx, item in enumerate(items, start=1):

        details = answer_with_details(
            item["question"],
            retriever,
            k=k,
            enforce_citations=enforce_citations,
            self_correct=self_correct,
            model=model,
        )

        answer = details["answer"]
        raw = details["raw"]
        chunks = details["chunks"]

        context_ids = {c["hadith_id"] for c in chunks}
        gold_ids = set(item.get("hadith_ids", []))

        cited = cited_ids(answer)
        refused = is_refusal(answer)
        # A direct lookup has no retrieved matn chunks. Its only valid source
        # is the local record in the returned evidence, never the requested ID alone.
        if details.get("execution") == "direct":
            result = details["result"]
            local = result.get("evidence", {}).get("local_hadith")
            context_ids = {local["local_id"]} if local else set()
            refused = result["status"] != LINKED_WITH_RECORDED_ISNAD

        old_invalid = bool(cited_ids(raw) - context_ids)
        raw_status = validate_answer(raw, context_ids)
        if details.get("execution") == "direct" and refused and not cited:
            raw_status = VALID_REFUSAL
        verification = details.get("verification")
        structured = verification is not None and details.get("execution") != "direct"
        new_invalid = (verification["invalid_selection_attempt"] if structured
                       else raw_status not in (VALID_ANSWER, VALID_REFUSAL))
        loophole = not structured and not old_invalid and new_invalid
        generation_calls = details.get("generation_calls")
        if generation_calls is None:
            generation_calls = int(bool(chunks) and not details.get("agent_used")) + int(
                details["regenerated"] and not details.get("agent_used"))
        generation_calls += details.get("pro_calls_used", 0)

        counter.add(
            index=idx,
            question=item["question"],
            answerable=item.get("answerable", True),
            refusal_test=item.get("type") == "refusal",
            gold_in_context=bool(gold_ids & context_ids),
            refused=refused,
            cited_anything=bool(cited),
            # على المحاولة الخام قبل التصفية — ده الرقم
            # اللي بيقيس تحسّن حقيقي
            invalid_citation=details["invalid_citation_attempt"],
            missing_citation=details["missing_citation_attempt"],
            loose_out_of_context=details["loose_out_of_context_attempt"],
            mixed_refusal=details["mixed_refusal_attempt"],
            loophole=loophole,
            raw_status=(("invalid_selection" if new_invalid else "valid_selection")
                        if structured else raw_status.value),
            extra_ids=sorted(cited - gold_ids),
            extra_citation=bool(cited - gold_ids),
            verification=verification,
            generation_calls=generation_calls,
            regenerated=details["regenerated"],
            # استشهاد بحديث موجود في السياق لكنه مش الصح
            wrong_citation=bool(cited and cited <= context_ids
                                and not (cited & gold_ids)),
            correct_citation=bool(cited & gold_ids),
            answer=answer,
            raw=raw,
            retried=details.get("retried", False),
        )

    return counter


def report(label, counter):

    print(f"\n{label}")
    print("-" * len(label))

    metrics = [
        ("invalid citation attempts", "invalid_citation", None),
        ("missing citation attempts", "missing_citation", None),
        ("loose out-of-context attempts", "loose_out_of_context", None),
        ("mixed refusal attempts", "mixed_refusal", None),
        ("wrong citation (in context)", "wrong_citation", None),
        ("extra non-gold citation", "extra_citation", None),
        ("correct citation", "correct_citation", "answerable"),
        ("false refusal (gold was there)", "refused", "gold_in_context"),
        ("refusal on refusal tests", "refused", "refusal_test"),
        ("cited a source while refusing", "cited_anything", "refused"),
    ]

    for name, key, among in metrics:

        rate, hits, total = counter.rate(key, among)

        if rate is None:
            print(f"  {name:<32} n/a")
            continue

        print(f"  {name:<32} {rate:>5.0%}   ({hits}/{total} questions)")

    loopholes = [r for r in counter.rows if r["loophole"]]
    regenerated = sum(1 for r in counter.rows if r["regenerated"])
    calls = sum(r["generation_calls"] for r in counter.rows)
    print(f"  {'loophole cases (old pass, new fail)':<32} {len(loopholes)}/{len(counter.rows)}")
    print(f"  {'regenerated (retried once)':<32} {regenerated}/{len(counter.rows)}")
    print(f"  {'gemini calls used':<32} {calls}")


def main(k=DEFAULT_K, rerankers=DEFAULT_RERANKERS, include_crag=False):
    """
    بيقارن نفس المولّد على إعدادات استرجاع مختلفة — السؤال
    اللي بيجاوب عنه: هل تحسين الاسترجاع بيتحوّل فعلاً
    لإجابات أصح، ولا الطبقة اللغوية هي عنق الزجاجة؟
    """

    items = load_golden(GOLDEN_PATH)

    # أسئلة الرواة مالهاش إجابة نصية دلوقتي — بتتقاس
    # في أسبوع 2 لما الجراف يشتغل.
    items = [i for i in items if i.get("type") != "narrator"]

    from answer import MODEL

    print(f"Answer evaluation — {len(items)} questions, k={k}")
    print(f"Generator: {MODEL}")

    wanted = ["Hybrid: dense + BM25"] + [
        f"Hybrid + {name.split('/')[-1]}" for name in rerankers
    ]

    legacy_pipeline = build_pipeline(mode="legacy")
    hybrid = legacy_pipeline.base

    retrievers = {
        "Hybrid: dense + BM25": hybrid,
        f"Hybrid + {legacy_pipeline.model_name.split('/')[-1]}": legacy_pipeline,
    }

    for name in rerankers:
        label = f"Hybrid + {name.split('/')[-1]}"
        if label not in retrievers:
            retrievers[label] = RerankingRetriever(
                hybrid, model_name=name, top_k_in=legacy_pipeline.top_k_in
            )

    if VECTORS_MATN_GEMINI001.exists():
        retrievers["Upgraded (E5)"] = build_pipeline(
            mode="upgraded", chunk_lookup=hybrid.chunk_lookup
        )
        wanted.append("Upgraded (E5)")

    configurations = [(label, retrievers[label], False) for label in wanted]

    if include_crag:
        configurations.append(
            (f"{wanted[-1]} + CRAG", retrievers[wanted[-1]], True)
        )

    for label, retriever, self_correct in configurations:

        counter = evaluate_answers(
            retriever, items, k=k, self_correct=self_correct
        )

        report(label, counter)

        if self_correct:
            retried = sum(1 for r in counter.rows if r["retried"])
            print(f"  {'rewrote and retried':<32} {retried} questions")

        for row in counter.rows:
            if row["invalid_citation"]:
                print(f"\n  invented a citation: #{row['index']} {row['question']}")
                print(f"    {row['raw'][:200]}")
            if row["loophole"]:
                print(
                    f"\n  loophole caught ({row['raw_status']}): "
                    f"#{row['index']} {row['question']}"
                )
                print(f"    raw   : {row['raw']}")
                print(f"    final : {row['answer']}")


if __name__ == "__main__":

    args = sys.argv[1:]

    main(
        k=int(args[0]) if args else DEFAULT_K,
        rerankers=args[1:] if len(args) > 1 else DEFAULT_RERANKERS,
    )
