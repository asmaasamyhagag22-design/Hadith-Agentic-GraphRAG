"""Arabic templates over validated rows, in recorded transmission order."""

from src.sanad_context import (
    INVALID_LOCAL_HADITH_ID, LINKED_BUT_NO_RECORDED_ISNAD,
    LINKED_WITH_RECORDED_ISNAD, NO_ACCEPTED_MIS_LINK,
)
from .models import COMPARISONS, Decision, Operation, Query


def render(query: Query, result: dict) -> str:
    if query.decision == Decision.CLARIFY:
        if query.matched_rule == "distinct_chains_required":
            return "حدّد رقمَي إسناد مختلفين على الأقل من الحديث نفسه للمقارنة."
        if query.matched_rule == "sanad_no_required":
            return f"ما رقم الإسناد المطلوب للحديث ذي المعرّف المحلي {query.hadith_id}؟"
        return "ما المعرّف المحلي للحديث في مسند؟"
    hid = query.hadith_id
    status = result["status"]
    if status == "GRAPH_UNAVAILABLE":
        return "تعذّر الوصول إلى قاعدة بيانات الأسانيد."
    if status == "INCONSISTENT_EVIDENCE":
        return "تعذّر التحقق من اتساق سجلات الإسناد."
    if status == INVALID_LOCAL_HADITH_ID:
        return f"المعرّف المحلي {hid} غير موجود في مجموعة مسند."
    if status == NO_ACCEPTED_MIS_LINK:
        return f"الحديث ذو المعرّف المحلي {hid} موجود، لكن لا يوجد ربط معتمد بينه وبين سجلات MIS."

    mis = result["evidence"]["mis_hadith"]
    source = (f"(المصدر: صحيح مسلم، حديث رقم {hid} بالمعرّف المحلي، "
              f"سجل MIS {mis['book_no']}/{mis['hadith_no']})")
    if status == LINKED_BUT_NO_RECORDED_ISNAD:
        return f"السجل مرتبط، لكن لا يوجد إسناد مسجّل فيه.\n{source}"
    if status == "INVALID_SANAD_NO":
        numbers = "، ".join(result["available"])
        if "missing" in result:
            missing = "، ".join(result["missing"])
            return f"تعذّرت المقارنة. الأرقام غير المتاحة هي {missing}. المتاح هو {numbers}.\n{source}"
        return f"الإسناد رقم {query.sanad_no} غير متاح. أرقام الأسانيد المتاحة هي {numbers}.\n{source}"
    if status == "ROLE_NOT_ESTABLISHED":
        return f"لا يمكن التحقق من صفة الصحابي في جميع الطرق من تصنيفات MIS.\n{source}"
    if status == LINKED_WITH_RECORDED_ISNAD and query.operation in COMPARISONS:
        from src.sanad_analysis.renderer import render_comparison

        return render_comparison(query.operation, result) + "\n" + source
    if status == "PARTIAL":
        heading = "يوجد إسناد واحد فقط، والمقارنة تتطلب إسنادين على الأقل"
    elif status != LINKED_WITH_RECORDED_ISNAD:
        raise ValueError(f"Unknown result status: {status}")
    elif query.operation == Operation.COUNT_CHAINS:
        return f"عدد الأسانيد المسجّلة في MIS هو {result['isnad_count']}.\n{source}"
    else:
        heading = {
            Operation.LIST_CHAINS: "الأسانيد بترتيب انتقال الرواية",
            Operation.GET_CHAIN: "الإسناد المطلوب بترتيب انتقال الرواية",
            Operation.LIST_NARRATORS: "الرواة بترتيب انتقال الرواية في كل إسناد",
            Operation.GET_FIRST_NARRATOR: "أول راوٍ في ترتيب النقل لكل إسناد",
            Operation.GET_LAST_NARRATOR: "آخر راوٍ في ترتيب النقل لكل إسناد",
        }[query.operation]
    if query.requires_companion:
        heading = "الراوي الأول المصنّف صحابيًا في كل إسناد"
    lines = [f"{heading} حسب سجلات MIS"]
    for chain in result["chains"]:
        lines.append(f"الإسناد رقم {chain['sanad_no']}")
        for row in chain["narrators"]:
            name = row["name_ar_mapped"] or row["name_ar"]
            lines.append(f"  {row['chain_position']}. {name}")
    lines.append(source)
    return "\n".join(lines)
