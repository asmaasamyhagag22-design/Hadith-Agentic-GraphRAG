"""Arabic rendering of comparison facts, always in MIS transmission order."""

from src.deterministic.models import Operation


def _boundaries(pair, paths, names, operation):
    a, b = pair["left"], pair["right"]
    lines = []
    if pair["ambiguous"]:
        lines.append("توجد محاذاة مثلى أخرى. المواضع التالية تخص المحاذاة المعروضة.")
    if not pair["matches"]:
        lines.append("لا يوجد معرّف مشترك، فلا يمكن تحديد نقطة افتراق أو التقاء.")
    elif not pair["regions"]:
        lines.append("يتطابق تسلسل المعرّفات بالكامل.")
    else:
        def anchor(positions):
            i, j = positions
            return f"{names[paths[a][i-1]]} (الموضع {i} في الطريق {a} و{j} في الطريق {b})"

        for index, region in enumerate(pair["regions"], 1):
            start, end = region["after"], region["before"]
            parts = []
            if operation != Operation.CONVERGENCE_POINTS:
                parts.append(f"الاختلاف بعد {anchor(start)}" if start else "الاختلاف من البداية")
            if operation != Operation.DIVERGENCE_POINTS:
                parts.append(f"الالتقاء عند {anchor(end)}" if end else "لا التقاء لاحق")
            lines.append(f"المنطقة {index} — " + "، ".join(parts) + ".")
    return lines


def render_comparison(operation: Operation, result: dict) -> str:
    analysis = result["comparison"]
    selected = analysis["selected_chain_ids"]
    pairs = analysis["pairs"]
    paths = {}
    names = {}
    warnings = analysis["identity_warnings"]
    for chain in result["chains"]:
        rows = chain["narrators"]
        paths[chain["sanad_no"]] = [n["narrator_id"] for n in rows]
        for row in rows:
            key = row["narrator_id"]
            label = row["name_ar_mapped"] or row["name_ar"]
            if "NOT_MAPPED" in warnings.get(key, ()):
                label = "سجل غير معيّن"
            names[key] = f"{label} [{key}]" if key in warnings else label

    full = operation in (Operation.COMPARE_CHAINS, Operation.COMPARE_SELECTED_CHAINS)
    lines = [
        f"الأسانيد المختارة ({len(selected)} من {result['isnad_count']}) — " + "، ".join(selected),
        "المقارنة بحسب معرّفات MIS وترتيب النقل المسجّل. لا تثبت الهوية التاريخية للرواة.",
    ]
    if warnings:
        lines.append("تنبيه • الأسماء المتشابهة والسجلات غير المعيّنة مميّزة بمعرّفاتها بين قوسين مربعين.")
    nodes, edges = analysis["nodes"], analysis["edges"]
    if full:
        lines.append("أطوال الأسانيد — " + "، ".join(
            f"الطريق {s} ({n})" for s, n in analysis["chain_lengths"].items()))
        lines.append(f"عدد المعرّفات المختلفة {len(nodes)}، وعدد المقارنات الثنائية {len(pairs)}.")

    def scope_list(title, records, scope, label):
        entries = []
        for record in records:
            if record["scope"] != scope:
                continue
            entry = label(record)
            if scope != "all":
                entry += " (طرق " + "، ".join(record["positions"]) + ")"
            entries.append(entry)
        if entries or scope != "some":
            lines.append(f"{title} ({len(entries)}) — " + ("، ".join(entries) or "لا يوجد"))

    if full or operation == Operation.SHARED_NARRATORS:
        scope_list("المشترك بين جميع الطرق المختارة", nodes, "all", lambda n: names[n["narrator_id"]])
        scope_list("المشترك بين بعض الطرق", nodes, "some", lambda n: names[n["narrator_id"]])
    if full or operation == Operation.UNIQUE_NARRATORS:
        scope_list("المعرّفات المنفردة بطريق واحد", nodes, "exclusive", lambda n: names[n["narrator_id"]])
    if full or operation == Operation.SHARED_TRANSMISSIONS:
        def transmission(edge):
            return f"من {names[edge['from_id']]} إلى {names[edge['to_id']]}"
        scope_list("علاقات النقل المشتركة بين الجميع", edges, "all", transmission)
        scope_list("علاقات النقل المشتركة جزئيًا", edges, "some", transmission)

    if full and len(pairs) == 1:
        pair = pairs[0]
        a, b = selected
        lines.append(f"محاذاة الطريق {a} | الطريق {b} (الشرطة تعني فجوة في العرض)")
        for i, j in pair["columns"]:
            x = f"{i}. {names[paths[a][i-1]]}" if i else "—"
            y = f"{j}. {names[paths[b][j-1]]}" if j else "—"
            lines.append(f"  {x} | {y}")
        lines.extend(_boundaries(pair, paths, names, operation))
    elif full:
        disjoint = sum(not p["matches"] for p in pairs)
        lines.append(f"أزواج بلا معرّف مشترك ({disjoint})، ومجموع مناطق الاختلاف في المقارنات الثنائية "
                     f"({sum(len(p['regions']) for p in pairs)}).")
        lines.append("لعرض المحاذاة ومواضع الاختلاف والالتقاء، حدّد طريقين للمقارنة.")
    elif operation in (Operation.DIVERGENCE_POINTS, Operation.CONVERGENCE_POINTS):
        for pair in pairs:
            lines.append(f"الطريقان {pair['left']} و{pair['right']}")
            lines.extend(_boundaries(pair, paths, names, operation))
    return "\n".join(lines)
