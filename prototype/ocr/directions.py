"""Classify isolated printed direction glyphs; abstain on weak matches."""

from functools import lru_cache

import cv2
import numpy as np


def feature(g):
    v = 255 - g
    x, y, w, h = cv2.boundingRect((v > v.max() * 0.34).astype(np.uint8))
    if min(w, h) < 6 or not 0.6 < w / h < 1.5:
        return None
    f = cv2.resize(
        v[y : y + h, x : x + w], (24, 24), interpolation=cv2.INTER_AREA
    ).astype(np.float32)
    f = cv2.GaussianBlur(f, (3, 3), 0.8)
    f -= f.mean()
    return f.ravel() / max(1, np.linalg.norm(f))


@lru_cache(maxsize=1)
def templates():
    import pymupdf as pdf

    refs = {}
    for glyph in "借贷平":
        bank = []
        for size in [16, 18, 20, 23, 26]:
            with pdf.open() as d:
                page = d.new_page(width=48, height=48)
                page.insert_text((9, 33), glyph, fontname="china-s", fontsize=size)
                pix = page.get_pixmap(colorspace=pdf.csGRAY)
                img = np.frombuffer(pix.samples, np.uint8).reshape(48, 48)
                for sigma in [0.5, 1, 1.5, 2]:
                    f = feature(cv2.GaussianBlur(img, (0, 0), sigma))
                    if f is not None:
                        bank.append(f)
        refs[glyph] = np.stack(bank)
    return refs


def identify(g):
    f = feature(g)
    if f is None:
        return {"label": None}
    ranked = sorted(
        [(float((bank @ f).max()), key) for key, bank in templates().items()],
        reverse=True,
    )
    score, key = ranked[0]
    gap = score - ranked[1][0]
    accepted = score >= 0.72 and gap >= 0.09
    if not accepted and score >= 0.94 and gap >= 0.035:
        # Recheck faint strokes after local contrast enhancement.
        votes = []
        for strength in (1.5, 3.0):
            view = cv2.addWeighted(
                g, 1 + strength, cv2.GaussianBlur(g, (0, 0), 2), -strength, 0
            )
            vec = feature(view)
            if vec is None:
                continue
            alt = sorted(
                [(float((bank @ vec).max()), k) for k, bank in templates().items()],
                reverse=True,
            )
            votes.append(
                alt[0][1] == key
                and alt[0][0] >= 0.87
                and alt[0][0] - alt[1][0] >= 0.055
            )
        accepted = votes == [True, True]
    return {
        "label": key if accepted else None,
        "enhanced": accepted and gap < 0.09,
        "score": round(score, 4),
        "margin": round(gap, 4),
    }


def read_directions(a, g, boxes):
    from amounts import groups

    rows = {}
    for i, k, box in boxes:
        rows.setdefault(i, {})[k] = box
    results = {}
    for i, c in rows.items():
        if not {4, 9, 11} <= c.keys():
            continue
        _, y, _, b = c[4]
        top = max(0, y - 6)
        bottom = min(a.shape[0], b + 6)
        result = {}
        for name, left, right in [
            ("opening", 0, c[4][0] - 3),
            ("closing", c[9][2] + 3, c[11][0] - 3),
        ]:
            result[name] = {"label": None}
            if right <= left:
                continue
            spans = groups((a[top:bottom, left:right] < 165).any(axis=0), 6)
            if not spans:
                continue
            x, r = spans[-1]
            if not 0.48 * (b - y) < r - x < 1.65 * (b - y):
                continue
            result[name] = identify(g[top:bottom, max(0, left + x - 3) : left + r + 3])
        results[i] = result
    return results
