"""Conservative whole-question grammar. Never infer an ID from an arbitrary number."""

import re

from src.router import normalize_for_routing
from .models import Decision, Operation, Query

_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")
_UNITS = "الاول الثاني الثالث الرابع الخامس السادس السابع الثامن التاسع".split()
_TEENS = ["الحادي", "الثاني", *_UNITS[2:]]
_ORDINALS = {
    **dict(enumerate(_UNITS, 1)),
    10: "العاشر",
    **{i: f"{unit} عشر" for i, unit in enumerate(_TEENS, 11)},
    20: "العشرون",
    **{i: f"{unit} والعشرون" for i, unit in enumerate(_TEENS[:4], 21)},
}
_NUMBERS = {word: number for number, word in _ORDINALS.items()}
_NUMBERS.update({"الثانى": 2, "التاني": 2, "التانى": 2, "التالت": 3})
_ORDINAL = "|".join(map(re.escape, sorted(_NUMBERS, key=len, reverse=True)))

# Missing refers to a standalone question without a resumable conversation.
_HADITH = (r"(?:(?:ال)?حديث(?: (?:رقم|صاحب المعرف|ذو المعرف|بالمعرف|المعرف)(?: المحلي)?)?"
      r"|المعرف(?: المحلي)?) (?:(?P<hid>[0-9]+)|ده|دا|هذا)")
_HADITH = rf"(?:{_HADITH}|هذا الحديث|الحديث)"
_SPECIFIC = rf"(?:ال)?(?:اسناد|سند|طريق) (?:رقم )?(?P<sanad>[0-9]+|{_ORDINAL}|كام)"
_SHOW = r"(?:(?:اعرض|هات|اذكر|وضح|بين|ورين[يى]|ما هي|ما هو|ما|ايه)(?: لي| لى)? )?"
_WHO = r"(?:من|مين)(?: هو| هي| هم| هوا)?"
_CHAINS = r"(?:ال)?(?:اسانيد|اسناد|سند|طرق|طريق|سلاسل الرواية)"
_REL = r"(?:لل?|في )?"
_COUNT = r"(?:كم|كام)(?: عدد)?|ما عدد|ايه عدد|عدد"
_WAYS = r"(?:ال)?(?:اسنادا?|اسانيد|طرق|طريقا?|سندا?)"
_END = r"(?: في (?:صحيح مسلم|قاعدة بيانات السند|قاعدة البيانات|mis))?"
_NARRATOR = r"راو[يى]?"
_POS = r"(?:في )?(?:(?:ال)?(?:اسناد|سند|طرق|اسانيد) )?"

# A rule consumes the entire prompt, including any optional qualifications.
# In particular, 'كم عدد الرواة' is not a request to count chains.
_RULES = [
    ("specific_chain", Operation.GET_CHAIN, rf"{_SHOW}{_SPECIFIC} {_REL}{_HADITH}(?: فقط| بس)?"),
    ("chain_count", Operation.COUNT_CHAINS,
     rf"(?:{_COUNT}) {_WAYS}(?: المسجلة| مسجلة)? (?:ورد بها اسناد |رو[يى] بها |وردت لل?|لل?|في )?{_HADITH}"),
    ("count_after_id", Operation.COUNT_CHAINS,
     rf"{_HADITH} (?:له |ليه |فيه )?(?:كم|كام) {_WAYS}(?: مسجلة)?"),
    ("count_trailing", Operation.COUNT_CHAINS, rf"(?:عدد )?{_CHAINS} {_HADITH} (?:كام|كم)"),
    ("all_chains", Operation.LIST_CHAINS,
     rf"{_SHOW}(?:(?:جميع|كل) )?{_CHAINS}(?: المسجلة)? {_REL}{_HADITH}(?: بالترتيب| كاملة)?"),
    ("narrators", Operation.LIST_NARRATORS,
     rf"(?:{_WHO} |{_SHOW})(?:كل |جميع )?(?:اسماء )?(?:سلسلة )?(?:ال)?روا[ةه] "
     rf"(?:(?:في )?(?:سند|اسناد|اسانيد) )?{_REL}{_HADITH}(?: بالترتيب)?"),
    ("first", Operation.GET_FIRST_NARRATOR, rf"(?:{_WHO} |{_SHOW})(?:اول {_NARRATOR}|ال{_NARRATOR} الاول) {_POS}{_HADITH}"),
    ("last", Operation.GET_LAST_NARRATOR, rf"(?:{_WHO} |{_SHOW})(?:اخر {_NARRATOR}|ال{_NARRATOR} الاخير) {_POS}{_HADITH}"),
    ("companion", Operation.GET_FIRST_NARRATOR,
     rf"(?:{_WHO}|ما هو|ما) (?:اسم )?الصحابي (?:الذي رو[ىي]|اللي رو[ىي]|راوي) {_HADITH}"
     r"(?: عن النبي(?: صلى الله عليه وسلم)?)?"),
    ("companion_by_role", Operation.GET_FIRST_NARRATOR, rf"{_WHO} رو[ىي] {_HADITH} من الصحابة"),
    ("teacher", Operation.GET_LAST_NARRATOR,
     rf"{_WHO} (?:شيخ (?:الامام )?مسلم الذي رو[ىي] عنه|الراوي المباشر ل(?:لامام )?مسلم في)"
     rf" {_HADITH}(?: مباشرة)?"),
    ("received_from", Operation.GET_LAST_NARRATOR,
     rf"(?:عمن|عن من) اخذ (?:الامام )?مسلم {_HADITH}(?: في سنده)?"),
]
_PATTERNS = [(name, op, re.compile(pattern + _END)) for name, op, pattern in _RULES]


# Parse chain numbers only inside an explicit chain phrase. In particular
# "الطريق الأول والثالث" must not be confused with two hadith identifiers.
_CHAIN_WORD = r"(?:ال)?(?:طريقين|طريق|طرق|اسنادين|اسناد|اسانيد|سندين|سند)"
_NUMBER = re.compile(rf"(?:(?:{_CHAIN_WORD}) )?(?:رقم )?([0-9]+|{_ORDINAL})(?= |$)")
_DIFFERENCES = r"(?:الالتقاء والاختلاف|الاختلاف والالتقاء|الاتفاق والاختلاف)"
_SUFFIXES = {
    Operation.COMPARE_CHAINS: rf"(?: وحدد (?:نقاط |مواضع )?{_DIFFERENCES}| واذكر الرواة المشتركين)?",
    Operation.CONVERGENCE_POINTS: r"(?: تاني| مرة تانية| مرة اخري| مرة اخرى)?",
}
_REQUESTS = [
    (Operation.COMPARE_CHAINS, rf"(?:(?:قارن|قارن لي|مقارنة|اعرض مقارنة)(?: بين)?|{_SHOW}نقاط {_DIFFERENCES} بين)"),
    (Operation.SHARED_NARRATORS,
     rf"(?:{_WHO} |{_SHOW}|هل هناك |هل يوجد )(?:ال)?روا[ةه] (?:ال)?مشترك(?:ون|ين)(?: بين| في)?"),
    (Operation.UNIQUE_NARRATORS,
     rf"(?:{_WHO} |{_SHOW})(?:ال)?روا[ةه] (?:المنفرد(?:ون|ين)|اللي انفرد بيهم كل طريق|الذين انفرد بهم كل طريق)(?: بين| في)?"),
    (Operation.SHARED_TRANSMISSIONS,
     rf"{_SHOW}(?:ال)?(?:علاقات|خطوات) النقل المشتركة(?: بين| في)?"),
    (Operation.DIVERGENCE_POINTS,
     rf"(?:{_SHOW}(?:نقاط|مواضع|مناطق) الاختلاف(?: بين| في)?|(?:اين|فين) (?:تختلف|بتختلف|تفترق|بتفترق))"),
    (Operation.CONVERGENCE_POINTS,
     rf"(?:{_SHOW}(?:نقاط|مواضع) الالتقاء(?: بين| في)?|(?:اين|فين) (?:تلتقي|بتلتقي|تلتقى|بتتلاقى))"),
]
_COMPARISON_PATTERNS = [
    (op, re.compile(
        rf"{prefix} (?:(?:جميع|كل) )?{_CHAIN_WORD}(?: (?P<selection>.+?))??"
        rf"(?: (?:من |{_REL}){_HADITH})?" + _SUFFIXES.get(op, "") + _END
    )) for op, prefix in _REQUESTS
]


_COMPARISON_PATTERNS.extend([
    (Operation.UNIQUE_NARRATORS, re.compile(
        rf"(?:{_WHO} |{_SHOW})(?:ال)?روا[ةه] (?:اللي انفرد بيهم|الذين انفرد بهم) كل طريق (?:في |من )?{_HADITH}{_END}")),
    (Operation.DIVERGENCE_POINTS, re.compile(
        rf"(?:فين|اين) {_CHAIN_WORD} (?:بتختلف|تختلف|بتفترق) (?:في )?{_HADITH}{_END}")),
    (Operation.CONVERGENCE_POINTS, re.compile(
        rf"(?:فين|اين) {_CHAIN_WORD} (?:بتلتقي|تلتقي|بتتلاقى)(?: تاني| مرة تانية| مرة اخري| مرة اخرى)? (?:في )?{_HADITH}{_END}")),
])


def _selection(text: str) -> tuple[int, ...] | None:
    numbers = []
    pos = 0
    while pos < len(text):
        match = _NUMBER.match(text, pos)
        if not match:
            return None
        value = match[1]
        if len(value) > 18:
            return None
        numbers.append(int(value) if value.isdecimal() else _NUMBERS[value])
        pos = match.end()
        if pos == len(text):
            break
        if not text.startswith(" و", pos):
            return None
        pos += 2
        if text.startswith(" ", pos):
            pos += 1
        if pos == len(text):
            return None
    return tuple(numbers)


def _comparison(text: str) -> Query | None:
    for op, pattern in _COMPARISON_PATTERNS:
        match = pattern.fullmatch(text)
        if not match:
            continue
        selection = match.groupdict().get("selection")
        numbers = _selection(selection) if selection else ()
        if numbers is None:
            continue
        hid = match["hid"]
        if not hid or len(hid) > 18:
            return Query(Decision.CLARIFY, "local_id_required", op)
        if numbers:
            if len(numbers) < 2 or len(set(numbers)) != len(numbers):
                return Query(Decision.CLARIFY, "distinct_chains_required", op, int(hid))
            if op == Operation.COMPARE_CHAINS:
                op = Operation.COMPARE_SELECTED_CHAINS
        return Query(Decision.EXECUTE, op.value.lower(), op, int(hid), sanad_nos=numbers)
    return None


def parse_query(question: str) -> Query:
    raw = question.translate(_DIGITS)
    # Preserve numeric selection lists, but never coerce signed, decimal or MIS IDs.
    if re.search(r"[-+−/]\s*\d|\d\s*[/٫.:]\s*\d", raw):
        return Query(Decision.DEFER, "unsupported_number")
    scoped = re.sub(r"(?<=\d)[،,]\s*(?=\d)", " و", raw)
    text = normalize_for_routing(scoped).lower()
    request = _comparison(text)
    if request is not None:
        return request
    if re.search(r"\d\s*[,،]\s*\d", raw):
        return Query(Decision.DEFER, "unsupported_number")
    for name, op, pattern in _PATTERNS:
        match = pattern.fullmatch(text)
        if not match:
            continue
        hid = match["hid"]
        if not hid or len(hid) > 18:
            return Query(Decision.CLARIFY, "local_id_required", op)
        value = match.groupdict().get("sanad")
        number = None
        if value:
            if value == "كام" or len(value) > 18:
                return Query(Decision.CLARIFY, "sanad_no_required", op, int(hid))
            number = int(value) if value.isdecimal() else _NUMBERS[value]
        return Query(Decision.EXECUTE, name, op, int(hid), number)
    return Query(Decision.DEFER, "no_exact_match")
