"""Shared lexical signals. A match alone does not establish semantic support."""
import re

from src.router import normalize_for_routing

DAYS = r"السبت|الاحد|الاثنين|الثلاثاء|الاربعاء|الخميس|الجمعة"
PRAYER_ALIASES = {"الفجر": ("الصبح", "الغداة"), "الصبح": ("الفجر", "الغداة"),
                  "العشاء": ("العتمة",), "العتمة": ("العشاء",)}


NAMED_PRAYERS = set("الفجر الصبح الظهر العصر المغرب العشاء العتمة الجمعة العيد العيدين الضحى الاستسقاء الاستخارة التراويح الوتر الكسوف الخسوف الجنازة".split())


def constraints(question):
    """Only explicit named constraints. Never gate by similarity or overall word overlap."""
    q = normalize_for_routing(question)
    groups = [(day,) for day in re.findall(rf"\b(?:يوم|ليلة) ({DAYS})\b", q)]
    for name in re.findall(r"\bصلا[ةه] (ال[ء-ي]+)\b", q):
        if name in NAMED_PRAYERS:
            groups.append((name, *PRAYER_ALIASES.get(name, ())))
    return groups


def supports(text, groups):
    words = normalize_for_routing(text).split()
    return all(any(w in (name, "و"+name, "ب"+name, "ف"+name, "ل"+name[1:], name[2:])
                   for w in words for name in group) for group in groups)


# Positive evidence of a competing act, not an overall lexical threshold.
ACTS = {
    "fast": re.compile(r"\b[وف]?(?:ال)?(?:صام|صاموا|صيام|صوم|يصوم|تصوم|بيصوم|صائم|صايم)\b"),
    "vigil": re.compile(r"\b[وف]?(?:ال)?(?:قيام|قام|يقوم|بيقوم) (?:شهر )?(?:رمضان|الليل|ليلة)\b"),
}


def acts(text):
    text = normalize_for_routing(text)
    return {name for name, pattern in ACTS.items() if pattern.search(text)}
