"""V5 character inventory and rule parsing (backward-compatible with V1/V4).

The V5 recogniser keeps the original 60-symbol inventory (blank + UNKNOWN +
digits/punctuation/currency + old confusables + full-width forms) and adds the
four high-risk confusables Q, D, ! and : requested for the V5 safety audit.
Adding them as explicit classes lets the recogniser emit the true visible
glyph instead of forcing it onto 0/1/8 and accidentally producing a legal
number.  The financial grammar itself is unchanged (re-used from charset.py).
"""

from __future__ import annotations


from . import charset as _base

BLANK_CHAR = _base.BLANK_CHAR
UNKNOWN_CHAR = _base.UNKNOWN_CHAR

EXTRA_CONFUSABLES = list("QD!:")
ALPHABET = list(_base.ALPHABET) + EXTRA_CONFUSABLES
CHAR_TO_ID = {c: i for i, c in enumerate(ALPHABET) if i > 0}
ID_TO_CHAR = list(ALPHABET)
NUM_CLASSES = len(ALPHABET)  # 64

CONFUSABLE_SET = set(_base.CONFUSABLE_SET) | set(EXTRA_CONFUSABLES)
CONFUSABLES = list(_base.CONFUSABLES) + EXTRA_CONFUSABLES

CAT_LEGAL = _base.CAT_LEGAL
CAT_INVALID = _base.CAT_INVALID
CAT_CONFUSABLE = _base.CAT_CONFUSABLE
CAT_NONNUMERIC = _base.CAT_NONNUMERIC
CAT_UNREADABLE = _base.CAT_UNREADABLE
CATEGORY_NAMES = list(_base.CATEGORY_NAMES)
NUM_CATEGORIES = len(CATEGORY_NAMES)

QUAL_CLEAN = _base.QUAL_CLEAN
QUAL_SCAN = _base.QUAL_SCAN
QUAL_LOW = _base.QUAL_LOW
QUAL_UNREADABLE = _base.QUAL_UNREADABLE
QUALITY_NAMES = list(_base.QUALITY_NAMES)
NUM_QUALITIES = len(QUALITY_NAMES)

# 7-level readability strata used for dataset metadata / reporting (not model classes)
READABILITY_LEVELS = [
    "clear",
    "normal_scan",
    "low_readable",
    "high_blur",
    "severe_occlusion",
    "unreadable",
    "ambiguous",
]


def canonical(text: str) -> str:
    return _base.canonical(text)


def has_unknown(text: str) -> bool:
    return UNKNOWN_CHAR in (text or "")


def has_confusable(text: str) -> bool:
    return any(c in CONFUSABLE_SET for c in (text or ""))


def is_legal(text: str) -> bool:
    return _base.is_legal(text)


def parse(text: str) -> dict:
    """Parse raw OCR text; identical semantics to charset.parse plus V5 confusables."""
    raw = text or ""
    res = _base.parse(raw)
    conf = has_confusable(raw)
    res["has_confusable"] = conf
    # extra confusables are never part of the legal regex, so legal is unaffected;
    # numeric_like means "only numeric punctuation/signs and not legal".
    s = res["canonical_text"]
    numeric_like = (
        bool(s) and not res["has_unknown"] and all(c in "0123456789.,+-()¥%" for c in s)
    )
    res["numeric_like"] = numeric_like and not res["legal"]
    return res


def encode_ctc(text: str):
    return [CHAR_TO_ID[c] for c in text]


def in_charset(text: str) -> bool:
    return all(c in CHAR_TO_ID for c in text)


def decode_ids(ids):
    return "".join(ALPHABET[i] for i in ids)


def greedy_one(probs_row):
    """Greedy CTC decode on one [T,C] probability row -> (text, char_probs, steps)."""
    ids = probs_row.argmax(axis=1)
    chars, confs, steps = [], [], []
    prev = -1
    for t in range(probs_row.shape[0]):
        k = int(ids[t])
        p = float(probs_row[t, k])
        if k == prev:
            if k != 0 and p > confs[-1]:
                confs[-1] = p
            continue
        if k != 0:
            chars.append(ALPHABET[k])
            confs.append(p)
            steps.append(t)
        prev = k
    return "".join(chars), confs, steps
