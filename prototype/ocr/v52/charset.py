"""Character inventory, canonicalisation and financial-token grammar.

The network emits *visible characters* (including full-width forms, Unicode
minus, confusable Latin letters and an explicit UNKNOWN token).  Everything
that interprets those characters -- NFKC canonicalisation, financial-token
validity, sign/bracket/currency semantics -- lives here as rule-based
post-processing and is shared by the data generator, the evaluator and the
inference wrapper.  No model output is ever "repaired" by inventing digits.
"""

import re
import unicodedata

# Index 0 of the CTC output layer is reserved for the CTC blank.  The
# UNKNOWN token is a real, non-blank class used for content that is not in
# the visible character inventory (Chinese text, stamps, unreadable blobs...).
BLANK_CHAR = "<blank>"
UNKNOWN_CHAR = "\u25a1"  # WHITE SQUARE, never produced by a real glyph

CORE = list("0123456789.,-+()%\u00a5")  # digits + ASCII symbols + ¥
CONFUSABLES = list("OoIli|ZzBSsGbTAgq\u3007")  # 18 confusable glyphs
FULLWIDTH_DIGITS = list("\uff10\uff11\uff12\uff13\uff14\uff15\uff16\uff17\uff18\uff19")
FULLWIDTH_SYMBOLS = list("\uff08\uff09\uff0c\uff0e\uff0d\uffe5\uff05")  # （），．－￥％
DASH_VARIANTS = ["\u2212", "\u2013", "\u2014", "_"]  # − – — _
CJK_MARKS = ["\u3002"]  # 。

ALPHABET = (
    [BLANK_CHAR, UNKNOWN_CHAR]
    + CORE
    + CONFUSABLES
    + FULLWIDTH_DIGITS
    + FULLWIDTH_SYMBOLS
    + DASH_VARIANTS
    + CJK_MARKS
)
CHAR_TO_ID = {c: i for i, c in enumerate(ALPHABET) if i > 0}
ID_TO_CHAR = list(ALPHABET)
NUM_CLASSES = len(ALPHABET)  # 60

# V1 inventory, kept only to train the Scheme-C digit-only baseline and to
# interpret V1 outputs with the same downstream parser.
V1_ALPHABET = list("_0123456789.,-()")
V1_CHAR_TO_ID = {c: i for i, c in enumerate(V1_ALPHABET) if i > 0}

# Characters that look like digits/signs but are *not* legal financial text.
CONFUSABLE_SET = set(CONFUSABLES) | set(DASH_VARIANTS) | set(CJK_MARKS) | {"\u3007"}

CAT_LEGAL = 0
CAT_INVALID = 1
CAT_CONFUSABLE = 2
CAT_NONNUMERIC = 3
CAT_UNREADABLE = 4
CATEGORY_NAMES = [
    "legal_numeric",
    "invalid_format",
    "confusable",
    "non_numeric",
    "unreadable",
]
NUM_CATEGORIES = 5

QUAL_CLEAN = 0
QUAL_SCAN = 1
QUAL_LOW = 2
QUAL_UNREADABLE = 3
QUALITY_NAMES = ["clean", "scan", "low", "unreadable"]
NUM_QUALITIES = 4


def canonical(text):
    """Rule-level text normalisation: NFKC plus Unicode minus -> hyphen."""
    return unicodedata.normalize("NFKC", text).replace("\u2212", "-")


_INT = r"(?:\d+|\d{1,3}(?:,\d{3})+)"
_NUM = r"(?:" + _INT + r"(?:\.\d{1,6})?|\.\d{1,6})"
_LEGAL_PATTERNS = [
    r"[+-]?¥?" + _NUM,  # 1,280.00  -¥500.00  +12.50
    r"¥[+-]?" + _NUM,  # ¥-500.00
    r"\(¥?" + _NUM + r"\)",  # (1,280.00)  (¥1,280.00)
    _NUM + r"%",  # 13%  0.13%  100.0000%
]
_LEGAL_RE = re.compile("^(?:" + "|".join(_LEGAL_PATTERNS) + ")$")


def has_unknown(text):
    return UNKNOWN_CHAR in text


def has_confusable(text):
    return any(c in CONFUSABLE_SET for c in text)


def is_legal(text):
    """True iff the *canonical* token is a well-formed financial numeric."""
    s = canonical(text).strip()
    if not s or any(c.isspace() for c in s):
        return False
    return bool(_LEGAL_RE.fullmatch(s))


def parse(text):
    """Parse raw OCR text into rule-level facts (never repairs characters)."""
    raw = text or ""
    s = canonical(raw).strip()
    unknown = has_unknown(raw)
    confusable = has_confusable(raw)
    adjustments = []
    warnings = []
    if s != raw:
        if unicodedata.normalize("NFKC", raw) != raw:
            adjustments.append("nfkc_normalized")
        if "\u2212" in raw:
            adjustments.append("unicode_minus_to_hyphen")
    legal = bool(s) and not unknown and bool(_LEGAL_RE.fullmatch(s))
    normalized = None
    if legal:
        body = s
        neg = False
        if body.startswith("(") and body.endswith(")"):
            neg = True
            body = body[1:-1]
            adjustments.append("brackets_to_negative")
        if body.startswith("¥"):
            body = body[1:]
            adjustments.append("currency_symbol_removed")
        if body and body[0] in "+-":
            if body[0] == "-":
                neg = True
            else:
                adjustments.append("explicit_plus_removed")
            adjustments.append(
                "minus_sign_applied" if body[0] == "-" else "plus_sign_applied"
            )
            body = body[1:]
            if body.startswith("¥"):
                body = body[1:]
                adjustments.append("currency_symbol_removed")
        percent = body.endswith("%")
        if percent:
            body = body[:-1]
            warnings.append("percent_value")
        if "," in body:
            body = body.replace(",", "")
            adjustments.append("grouping_commas_removed")
        if body.startswith("."):
            warnings.append("leading_dot_no_integer_part")
        frac = body.split(".")[1] if "." in body else ""
        if len(frac) > 2:
            warnings.append("more_than_two_decimals")
        if body.startswith("0") and len(body) > 1 and body[1].isdigit():
            warnings.append("leading_zeros")
        if neg and re.fullmatch(r"0+(?:\.0+)?", body):
            warnings.append("negative_zero")
        normalized = ("-" if neg else "") + body + ("%" if percent else "")
    numeric_like = bool(s) and not unknown and all(c in "0123456789.,+-()¥%" for c in s)
    return {
        "canonical_text": s,
        "legal": legal,
        "normalized_value": normalized,
        "adjustments": adjustments,
        "warnings": warnings,
        "has_unknown": unknown,
        "has_confusable": confusable,
        "numeric_like": numeric_like and not legal,
    }


def encode_ctc(text):
    """Encode a label string (visible chars) to CTC class ids."""
    return [CHAR_TO_ID[c] for c in text]


def encode_v1(text):
    return [V1_CHAR_TO_ID[c] for c in text]


def in_charset(text, alphabet=None):
    allowed = (
        CHAR_TO_ID
        if alphabet is None
        else ({c: i for i, c in enumerate(alphabet) if i > 0})
    )
    return all(c in allowed for c in text)


def decode_ids(ids):
    return "".join(ALPHABET[i] for i in ids)
