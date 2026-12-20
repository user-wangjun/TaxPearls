"""Map text-layer or full-page OCR boxes to the declared field schema."""

import re

from amount_tools import canonical


def map_lines(lines, profile):
    from target_fields import HEAD, TABLES, norm

    _, _, top, bottom, edges, columns = TABLES[profile]
    results = {}
    grouped = []

    def save(key, text, l):
        if not text:
            return
        if key in results:
            results[key]["duplicate"] = True
            results[key]["value"] = None
            return
        results[key] = {**l, "text": text, "value": norm(key, text)}

    for l in sorted(lines, key=lambda t: sum(p[1] for p in t["box_pt"])):
        x, y = [sum(v) / 4 for v in zip(*l["box_pt"])]
        text = canonical(l["text"]).strip()
        if top <= y <= bottom and edges[0] <= x < edges[-1]:
            if not grouped or abs(y - grouped[-1][0]) > 6:
                grouped.append((y, []))
            grouped[-1][1].append((x, text, l))
            continue
        if profile == "ledger" and 43 <= y < 76:
            for key, pattern in [
                ("company", r"企业名称:(.*?)(?:纳税人识别号|$)"),
                ("tax_id", r"纳税人识别号:(\w+)"),
                ("period", r"统计期间:(.*?)(?:金额单位|$)"),
            ]:
                m = re.search(pattern, text)
                if m:
                    save(key, m[1].strip(), l)
            continue
        for key, left, t, right, b in HEAD[profile]:
            if left <= x <= right and t <= y <= b:
                if profile == "vat":
                    text = text.split(":")[-1].replace("(小写)", "")
                save(key, text, l)
                break
    for i, (_, row) in enumerate(grouped, 1):
        for x, text, l in row:
            for k, left, right in zip(
                columns.split(), edges[:-1], edges[1:], strict=True
            ):
                if left <= x < right:
                    save(f"{i}.{k}", text, l)
                    break
    return results
