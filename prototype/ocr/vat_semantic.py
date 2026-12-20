"""Text-anchored VAT declaration reader (no template grid).

Used only when the template register cannot match a page. Rows are anchored by
the 栏次 number, columns by their printed header text. Works on native text
words; for scans it runs the full-page OCR first (slow, fallback only).
"""

import re

from money_format import money

SUBS = ("本月数", "本年累计")
GROUPS = ("一般项目", "即征即退项目")
# printed header text -> canonical column scope used by the existing schema
SYNONYMS = {
    "期初余额": "期初余额",
    "本期发生额": "本期发生额",
    "本期应抵减税额": "本期应抵减税额",
    "本期实际抵减税额": "本期实际抵减税额",
    "期末余额": "期末余额",
    "免税销售额": "免税销售额",
    "本期实际扣除金额": "本期实际扣除金额",
    "扣除后免税销售额": "扣除后免税销售额",
    "对应进项税额": "对应进项税额",
    "免税额": "免税额",
    "免征增值税项目销售额": "免税销售额",
    "免税销售额扣除项目本期实际扣除金额": "本期实际扣除金额",
    "免税销售额对应的进项税额": "对应进项税额",
    "份数": "份数",
    "金额": "金额",
    "税额": "税额",
}
TAG = re.compile(r"^(\d{1,2}[a-z]?)(?=$|[=（(])")


def native_words(page):
    return [
        (w[0], w[1], w[2], w[3], w[4].strip())
        for w in page.get_text("words")
        if w[4].strip()
    ]


def ocr_words(page, model):
    from main import recognize

    data = recognize(page, model)
    sc = data["scale"]
    out = []
    for ln in data["lines"]:
        b = ln["box_px"]
        xs = [q[0] for q in b]
        ys = [q[1] for q in b]
        out.append(
            (
                min(xs) / sc,
                min(ys) / sc,
                max(xs) / sc,
                max(ys) / sc,
                ln["text"].strip(),
                ln.get("confidence"),
            )
        )
    return [w for w in out if w[4]]


def cx(w):
    return (w[0] + w[2]) / 2


def cy(w):
    return (w[1] + w[3]) / 2


def cluster_rows(words, tol=4.0):
    rows, cur, last = [], [], None
    for w in sorted(words, key=lambda w: cy(w)):
        y = cy(w)
        if cur and y - last > tol:
            rows.append(cur)
            cur = []
        cur.append(w)
        last = y
    if cur:
        rows.append(cur)
    return rows


def join_text(words):
    return "".join(w[4] for w in sorted(words, key=lambda w: (round(cy(w), 1), w[0])))


def classify(words):
    """Pick the 2021 profile key from visible text (None = not ours)."""
    text = "".join(w[4] for w in words)
    text = re.sub(r"\s", "", text)
    small = "小规模" in text
    if small and "一般纳税人" in text:
        return None
    part = re.search(r"(?:附列资料|附表)[（(]?([一二三四五12345])", text)
    if small and "增值税" in text and "申报表" in text:
        if part:
            return {"一": "S1", "二": "S2", "1": "S1", "2": "S2"}.get(part[1])
        if "附列资料" in text or "附表" in text:
            return None
        return "S"
    if "增值税" in text and "减免税申报明细表" in text:
        return "R"
    if "增值税" in text and "申报表" in text:
        if part:
            return "G" + str(
                "一二三四五".index(part[1]) + 1 if not part[1].isdigit() else part[1]
            )
        if re.search(r"(附列资料|附表)[（(]?二[）)]?", text) or "进项税额明细" in text:
            return "G2"
        if (
            re.search(r"(附列资料|附表)[（(]?[一1][）)]?", text)
            or "销售情况明细" in text
        ):
            return "G1"
        if re.search(r"(附列资料|附表)[（(]?三[）)]?", text):
            return "G3"
        if re.search(r"(附列资料|附表)[（(]?四[）)]?", text):
            return "G4"
        if ("一般纳税人" in text or "小规模" in text) and not re.search(
            r"附列资料|附表", text
        ):
            return "S" if "小规模" in text else "G"
    return None


# --------------------------------------------------------------------------
# 主表（一般纳税人）: 4 columns under 一般项目 / 即征即退项目 × 本月数 / 本年累计
# --------------------------------------------------------------------------
def structure_main(words):
    rows = cluster_rows(words)
    anchor = None
    for i, r in enumerate(rows):
        if any("栏次" in w[4] for w in r):
            anchor = i
            break
    if anchor is None:
        return None
    tag_w = next(w for w in rows[anchor] if "栏次" in w[4])
    tag_cx = cx(tag_w)
    hdr_idx = [anchor]
    if anchor > 0 and any(w[4] in GROUPS for w in rows[anchor - 1]):
        hdr_idx.insert(0, anchor - 1)
    for j in range(anchor + 1, min(len(rows), anchor + 4)):
        if any(w[4] in SUBS or w[4] in GROUPS for w in rows[j]):
            hdr_idx.append(j)
        else:
            break
    hdr = [w for j in hdr_idx for w in rows[j]]
    groups = [w for w in hdr if w[4] in GROUPS]
    subs = [w for w in hdr if w[4] in SUBS]
    if not groups or len(subs) < 2:
        return None
    cols, seen = [], set()
    for w in sorted(subs, key=cx):
        g = min(groups, key=lambda g: abs(cx(g) - cx(w)))[4]
        name = g.replace("即征即退项目", "即征即退") + w[4]
        if name not in seen:
            seen.add(name)
            cols.append((name, cx(w)))
    centers = [c[1] for c in cols]
    bounds = []
    for i, c in enumerate(centers):
        left = (centers[i - 1] + c) / 2 if i else tag_cx + (c - tag_cx) / 2
        right = (c + centers[i + 1]) / 2 if i + 1 < len(centers) else c + 80
        bounds.append((left, right))
    data = []
    seen_tags = set()
    issues = []
    pending = []
    for r in rows[max(hdr_idx) + 1 :]:
        tags = [w for w in r if tag_cx - 60 < w[0] < tag_cx + 35 and w[4][0].isdigit()]
        m = re.match(r"^(\d+)", min(tags, key=lambda w: w[0])[4]) if tags else None
        tag = m.group(1) if m else None
        tw = min(tags, key=lambda w: w[0]) if m else None
        if tag is None or tag in seen_tags:
            if any(
                bounds[0][0] <= cx(w) < bounds[-1][1]
                and money(w[4], repair=True) is not None
                for w in r
            ):
                issues.append("duplicate_tag:" + tag if tag else "unassigned_row")
                pending.append(r)
            continue
        seen_tags.add(tag)
        row = {
            "tag": tag,
            "y": round(cy(tw), 1) if tw else round(cy(r[0]), 1),
            "cells": {},
        }
        for w in r:
            if w is tw or not any(ch.isdigit() for ch in w[4]):
                continue
            for (name, _), (l, rr) in zip(cols, bounds):
                if l <= cx(w) < rr:
                    val = money(w[4], repair=True)
                    if val is not None:
                        if name in row["cells"]:
                            issues.append("duplicate_cell:" + tag + "|" + name)
                            pending.append(r)
                        else:
                            row["cells"][name] = (val, w)
        data.append(row)
    return {"cols": cols, "rows": data, "issues": issues, "pending": pending}


# --------------------------------------------------------------------------
# 附表二 / 减免税明细表: repeated section headers, each has 项目 / 栏次 / ...
# --------------------------------------------------------------------------
def structure_sectioned(words):
    rows = cluster_rows(words)
    header_idx = [i for i, r in enumerate(rows) if any("栏次" in w[4] for w in r)]
    if not header_idx:
        return None
    sections = []
    issues = []
    pending = []
    seen_tags = set()
    for k, h in enumerate(header_idx):
        hw = rows[h]
        tag_w = next(w for w in hw if "栏次" in w[4])
        tag_cx = cx(tag_w)
        hc = cy(tag_w)
        # header words: Chinese column names within the header band; formulas
        # like "3=1+2" are excluded because they contain digits.
        band = [
            w
            for i in range(max(0, h - 2), h + 1)
            for w in rows[i]
            if -17 <= cy(w) - hc <= 7
            and any("\u4e00" <= ch <= "\u9fff" for ch in w[4])
            and not any(ch.isdigit() for ch in w[4])
            and "栏次" not in w[4]
            and w[4] not in ("项目",)
            and not re.match(r"^[一二三四五六]、", w[4])
        ]
        clusters = []
        for w in sorted(band, key=cx):
            if clusters and cx(w) - cx(clusters[-1][-1]) <= 18:
                clusters[-1].append(w)
            else:
                clusters.append([w])
        columns = []
        for cl in clusters:
            name = join_text(cl)
            canon = SYNONYMS.get(name)
            if canon is None:
                for key, val in SYNONYMS.items():
                    if name.endswith(key) or key in name:
                        canon = val
                        break
            if canon:
                columns.append((canon, sum(cx(w) for w in cl) / len(cl)))
        # column bounds = midpoints between header centers (values are not centred)
        ordered = sorted(columns, key=lambda c: c[1])
        bounds = []
        for i, (name, c) in enumerate(ordered):
            gap = (ordered[i + 1][1] - c) if i + 1 < len(ordered) else 60
            prev = (c - ordered[i - 1][1]) if i else 60
            right = c + gap / 2 if i + 1 < len(ordered) else max(c + gap / 2, 620)
            bounds.append((name, c - prev / 2, right))
        # data rows before the next section header
        end = header_idx[k + 1] if k + 1 < len(header_idx) else len(rows)
        for r in rows[h + 1 : end]:
            tags = [
                w for w in r if tag_cx - 45 < w[0] < tag_cx + 20 and TAG.match(w[4])
            ]
            if not tags:
                if any(
                    any(l <= cx(w) < rr for _, l, rr in bounds)
                    and money(w[4], repair=True) is not None
                    for w in r
                ):
                    issues.append("unassigned_row")
                    pending.append(r)
                continue
            tw = min(tags, key=lambda w: w[0])
            tag = TAG.match(tw[4]).group(1)
            if tag in seen_tags:
                issues.append("duplicate_tag:" + tag)
                pending.append(r)
                continue
            seen_tags.add(tag)
            cells = {}
            for w in r:
                if w is tw or not any(ch.isdigit() for ch in w[4]):
                    continue
                for name, l, rr in bounds:
                    if l <= cx(w) < rr:
                        if name in cells:
                            issues.append("duplicate_cell:" + tag + "|" + name)
                            pending.append(r)
                            break
                        txt = w[4].strip()
                        if name == "份数":
                            # scan OCR sometimes prefixes a column rule as "-"
                            t2 = txt.strip("-")
                            v = t2 if re.fullmatch(r"[0-9]+", t2) else None
                        else:
                            v = money(txt, repair=True)
                        if v is not None:
                            cells[name] = (v, w)
                        break
            sections.append(
                {
                    "tag": tag,
                    "y": round(cy(tw), 1),
                    "cells": cells,
                    "cols": [(name, round(c, 1)) for name, c in ordered],
                }
            )
    return {"rows": sections, "issues": issues, "pending": pending}


def read_words(words, source="native"):
    from schema import field

    profile = classify(words)
    if not profile:
        return None
    reader = {
        "G": structure_main,
        "G2": structure_sectioned,
        "R": structure_sectioned,
    }.get(profile)
    st = reader(words) if reader else None
    if not st:
        return profile, {}, {}
    fields = {}
    for row in st["rows"]:
        for col, (val, w) in row["cells"].items():
            box = [[w[0], w[1]], [w[2], w[1]], [w[2], w[3]], [w[0], w[3]]]
            tag = row["tag"]
            fields[tag + "|" + col] = field(
                text=w[4],
                value=val,
                confidence=w[5] if len(w) > 5 else None,
                box_pt=box,
                source=source,
                item_key=tag,
                item_label=None,
                column_scope=col,
            )
    return profile, fields, st


def fallback(t, page, native):
    from schema import page as make_page
    from vat_forms import LAYOUTS

    words = native_words(page) if native else ocr_words(page, t.reader.load())
    route = "native" if native else "ocr"
    result = read_words(words, route)
    if not result:
        return None
    key, fields, st = result
    alerts = [
        "verify_declaration_identity_period",
        "semantic_reader",
        *st.get("issues", []),
    ]
    if not fields:
        alerts.append("empty_declaration")
    return make_page(
        kind="declaration",
        route=route,
        profile=key,
        form={
            "name": LAYOUTS[key]["title"],
            "type": "main" if key in ("G", "S") else "supplement",
            "title": None,
        },
        fields=fields,
        alerts=alerts,
        evidence={"method": "semantic", "pending": st.get("pending", [])},
    )
