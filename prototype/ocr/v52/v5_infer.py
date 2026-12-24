"""CPU amount recognition using V5.2 ONNX and its calibration."""

from __future__ import annotations

import json
import math
from pathlib import Path

import numpy as np
import onnxruntime as ort


from . import v5_charset as cs
from .v5_preprocess import normalize_v5

ROOT = Path(__file__).resolve().parent

BLANK_INSERTION_MAX_RATIO = 0.20
ALT_MARGIN_NATS = 1.0
IDENTIFIER_INT_DIGITS = 9
ALL_ZERO_MIN_LEN = 3

DEFAULT_POLICY = {
    "policy_version": 3,
    "char_ambiguous_prob": 0.75,
    "conf_threshold": 0.99,
    "cat_threshold": 0.50,
    "quality_threshold": 0.50,
    "blank_insertion_max_ratio": BLANK_INSERTION_MAX_RATIO,
    "alt_margin_nats": ALT_MARGIN_NATS,
    "feature_names": [],
    "cal_mean": [],
    "cal_scale": [],
    "cal_coef": None,
    "cal_intercept": 0.0,
    "model_kind": "v5",
}


def _sigmoid(x):
    if x >= 0:
        z = math.exp(-x)
        return 1.0 / (1.0 + z)
    z = math.exp(x)
    return z / (1.0 + z)


def _logit(p):
    p = min(max(float(p), 1e-6), 1 - 1e-6)
    return math.log(p / (1.0 - p))


def softmax(logits, axis=-1):
    z = logits - logits.max(axis=axis, keepdims=True)
    e = np.exp(z)
    return e / e.sum(axis=axis, keepdims=True)


def structural_guards(raw_text, parse=None):
    if parse is not None and not parse.get("legal"):
        return []
    s = cs.canonical(raw_text).strip()
    core = s[1:] if s[:1] in "+-" else s
    out = []
    if core.isdigit():
        if len(core) >= IDENTIFIER_INT_DIGITS:
            out.append("identifier_like")
        elif len(core) >= ALL_ZERO_MIN_LEN and set(core) == {"0"}:
            out.append("all_zero_run")
    return out


def beam_search_v5(probs_row, beam=5, top_k=3):
    T, C = probs_row.shape
    logp = np.log(np.clip(probs_row, 1e-9, 1.0))
    NEG = -1e30
    beams = {(): (0.0, NEG)}
    for t in range(T):
        nxt = {}
        for prefix, (pb, pnb) in beams.items():
            ptot = np.logaddexp(pb, pnb) if pnb > NEG / 2 else pb
            cur = nxt.get(prefix)
            b_val = ptot + logp[t, 0]
            if cur is None:
                nxt[prefix] = (b_val, NEG)
            else:
                nxt[prefix] = (np.logaddexp(cur[0], b_val), cur[1])
            k = min(C - 2, 8)
            top = np.argpartition(logp[t, 1:], -k)[-k:] + 1
            for c in top:
                lp = logp[t, c]
                if lp < -12:
                    continue
                last = prefix[-1] if prefix else None
                if c == last:
                    cur = nxt.get(prefix)
                    if cur is None:
                        nxt[prefix] = (NEG, pnb + lp)
                    else:
                        nxt[prefix] = (cur[0], np.logaddexp(cur[1], pnb + lp))
                    newp = prefix + (c,)
                    cur = nxt.get(newp)
                    val = pb + lp
                    if cur is None:
                        nxt[newp] = (NEG, val)
                    else:
                        nxt[newp] = (cur[0], np.logaddexp(cur[1], val))
                else:
                    newp = prefix + (c,)
                    cur = nxt.get(newp)
                    val = ptot + lp
                    if cur is None:
                        nxt[newp] = (NEG, val)
                    else:
                        nxt[newp] = (cur[0], np.logaddexp(cur[1], val))
        scored = sorted(
            ((p, np.logaddexp(pb, pnb)) for p, (pb, pnb) in nxt.items()),
            key=lambda kv: kv[1],
            reverse=True,
        )[:beam]
        beams = {p: (nxt[p][0], nxt[p][1]) for p, _ in scored}
    ranked = sorted(beams.keys(), key=lambda p: np.logaddexp(*beams[p]), reverse=True)[
        :top_k
    ]
    return [
        ("".join(cs.ALPHABET[i] for i in p), float(np.logaddexp(*beams[p])))
        for p in ranked
    ]


def extract_features(
    raw_text,
    char_conf,
    probs_row=None,
    cat_probs=None,
    qual_probs=None,
    blank_ratio=0.0,
):
    """Rich features for whole-string correctness calibration."""
    if char_conf:
        p = np.clip(np.asarray(char_conf, dtype=np.float64), 1e-6, 1 - 1e-6)
        min_prob = float(p.min())
        mean_log = float(np.log(p).mean())
        frac099 = float((p >= 0.99).mean())
        n_chars = len(char_conf)
        n_low099 = int((p < 0.99).sum())
        n_low095 = int((p < 0.95).sum())
    else:
        min_prob, mean_log, frac099, n_chars, n_low099, n_low095 = (
            0.0,
            -12.0,
            0.0,
            0,
            0,
            0,
        )
    f = {
        "min_prob_logit": _logit(min_prob),
        "mean_log_prob": mean_log,
        "frac_chars_ge_099": frac099,
        "len_norm": len(raw_text) / 16.0,
        "n_chars": float(n_chars),
        "n_low_chars_095": float(n_low095),
        "n_low_chars_099": float(n_low099),
        "blank_ratio": float(blank_ratio),
        "has_decimal": float("." in raw_text or "\uff0e" in raw_text),
        "has_grouping": float("," in raw_text or "\uff0c" in raw_text),
        "has_sign": float(raw_text[:1] in "+-\u2212\uff0d(" or raw_text.endswith(")")),
        "has_currency": float("¥" in raw_text or "\uffe5" in raw_text),
        "has_percent": float("%" in raw_text or "\uff05" in raw_text),
    }
    if probs_row is not None:
        pr = np.asarray(probs_row, dtype=np.float64)
        ent = -(pr * np.log(np.clip(pr, 1e-9, 1.0))).sum(axis=1)
        top2 = np.partition(pr, -2, axis=1)[:, -2:]
        margin = top2[:, 1] - top2[:, 0]
        f.update(
            {
                "mean_frame_entropy": float(ent.mean()),
                "max_frame_entropy": float(ent.max()),
                "mean_margin": float(margin.mean()),
                "min_margin": float(margin.min()),
                "frac_frames_low_margin": float((margin < 0.1).mean()),
                "frac_blank": float((pr.argmax(axis=1) == 0).mean()),
            }
        )
    else:
        f.update(
            {
                "mean_frame_entropy": 0.0,
                "max_frame_entropy": 0.0,
                "mean_margin": 1.0,
                "min_margin": 1.0,
                "frac_frames_low_margin": 0.0,
                "frac_blank": 0.0,
            }
        )
    p = cs.parse(raw_text)
    f["is_legal"] = float(bool(p["legal"]))
    if cat_probs is not None:
        cp = np.asarray(cat_probs, dtype=np.float64)
        f["p_cat_legal"] = float(cp[cs.CAT_LEGAL])
        f["p_cat_max"] = float(cp.max())
        f["p_cat_invalid"] = float(cp[cs.CAT_INVALID])
        f["p_cat_confusable"] = float(cp[cs.CAT_CONFUSABLE])
        f["p_cat_nonnum"] = float(cp[cs.CAT_NONNUMERIC])
        f["p_cat_unreadable"] = float(cp[cs.CAT_UNREADABLE])
    if qual_probs is not None:
        qp = np.asarray(qual_probs, dtype=np.float64)
        f["p_qual_clean"] = float(qp[cs.QUAL_CLEAN])
        f["p_qual_scan"] = float(qp[cs.QUAL_SCAN])
        f["p_qual_low"] = float(qp[cs.QUAL_LOW])
        f["p_qual_unreadable"] = float(qp[cs.QUAL_UNREADABLE])
        f["p_qual_readable"] = float(1.0 - qp[cs.QUAL_UNREADABLE])
    return f


def calibrated_confidence(feat, cal):
    names = cal.get("feature_names") or []
    coef = cal.get("cal_coef")
    if not names or coef is None:
        return float(1.0 / (1.0 + math.exp(-feat.get("min_prob_logit", -12.0))))
    mean = cal.get("cal_mean") or [0.0] * len(names)
    scale = cal.get("cal_scale") or [1.0] * len(names)
    z = float(cal.get("cal_intercept", 0.0))
    for name, w, m, s in zip(names, coef, mean, scale):
        z += float(w) * (
            (float(feat.get(name, 0.0)) - float(m))
            / (float(s) if float(s) != 0 else 1.0)
        )
    return _sigmoid(z)


class _Session:
    def __init__(self, path, threads=2):
        so = ort.SessionOptions()
        so.intra_op_num_threads = int(threads)
        so.inter_op_num_threads = 1
        so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        self.sess = ort.InferenceSession(
            str(path), so, providers=["CPUExecutionProvider"]
        )
        self.input_name = self.sess.get_inputs()[0].name
        self.output_names = [o.name for o in self.sess.get_outputs()]

    def run(self, x):
        return self.sess.run(None, {self.input_name: x})


def _load_cal(path):
    if path and Path(path).exists():
        return json.loads(Path(path).read_text(encoding="utf-8"))
    return dict(DEFAULT_POLICY)


class DigitsV5:
    def __init__(
        self, model_path=None, calibration_path=None, threads=2, metadata=None, cal=None
    ):
        self.model_path = (
            Path(model_path)
            if model_path
            else ROOT / "amount.onnx"
        )
        meta_file = self.model_path.parent / "metadata.json"
        self.metadata = (
            metadata
            if metadata is not None
            else (
                json.loads(meta_file.read_text(encoding="utf-8"))
                if meta_file.exists()
                else {}
            )
        )
        shape = self.metadata.get("input", {}).get("shape", ["batch", 1, 24, 192])
        self.in_h, self.in_w = int(shape[2]), int(shape[3])
        self.threads = int(threads)
        self.session = _Session(self.model_path, self.threads)
        names = self.session.output_names
        self.has_category = "category_logits" in names
        self.has_quality = "quality_logits" in names
        if cal is not None:
            self.cal = cal
        else:
            self.cal = _load_cal(
                calibration_path or (self.model_path.parent / "calibration.json")
            )
        self.cal.setdefault("use_category", self.has_category)
        self.cal.setdefault("use_quality", self.has_quality)

    def preprocess(self, crops):
        return (
            np.stack([normalize_v5(g, (self.in_h, self.in_w)) for g in crops])[
                :, None
            ].astype(np.float32)
            / 255.0
        )

    def _run_batch(self, crops):
        x = self.preprocess(crops)
        outs = self.session.run(x)
        return self._map_outputs(outs), x

    def _map_outputs(self, outs):
        res = {"logits": outs[0], "cat_logits": None, "qual_logits": None}
        idx = 1
        if self.has_category:
            res["cat_logits"] = outs[idx]
            idx += 1
        if self.has_quality:
            res["qual_logits"] = outs[idx]
            idx += 1
        return res

    def batch_analyze_norm(self, images, top_k=0, return_raw=False):
        images = np.asarray(images)
        out = []
        for start in range(0, len(images), 128):
            x = images[start : start + 128, None].astype(np.float32) / 255.0
            outs = self.session.run(x)
            out.extend(
                self._decode_batch(
                    self._map_outputs(outs), x, top_k=top_k, with_raw=return_raw
                )
            )
        return out

    def read(self, crops):
        crops = list(crops)
        for start in range(0, len(crops), 32):
            chunk = crops[start : start + 32]
            res, x = self._run_batch(chunk)
            for rec in self._decode_batch(res, x, top_k=0):
                if rec["input"]["blank"]:
                    yield "", 0.0
                else:
                    yield rec["raw_text"], rec["confidence"]

    def batch_analyze(self, crops, top_k=0, return_triples=False):
        crops = list(crops)
        out = []
        for start in range(0, len(crops), 32):
            chunk = crops[start : start + 32]
            res, x = self._run_batch(chunk)
            out.extend(self._decode_batch(res, x, top_k=top_k, with_raw=return_triples))
        return out

    def analyze(self, crop, top_k=0):
        return self.batch_analyze([crop], top_k=top_k)[0]

    def _decode_batch(self, res, x, top_k=0, with_raw=False):
        logits = res["logits"]
        probs = softmax(logits.astype(np.float32), axis=-1)
        cat_probs_b = (
            softmax(res["cat_logits"].astype(np.float32), axis=-1)
            if res["cat_logits"] is not None
            else None
        )
        qual_probs_b = (
            softmax(res["qual_logits"].astype(np.float32), axis=-1)
            if res["qual_logits"] is not None
            else None
        )
        recs = []
        for b in range(logits.shape[0]):
            ink = x[b, 0]
            ink_pixels = int((ink > 0.01).sum())
            norm_max = float(ink.max())
            blank = ink_pixels == 0
            raw_text, char_confs, steps = cs.greedy_one(probs[b])
            cat_probs = cat_probs_b[b].tolist() if cat_probs_b is not None else None
            qual_probs = qual_probs_b[b].tolist() if qual_probs_b is not None else None
            rec = finalize_result_v5(
                raw_text,
                char_confs,
                steps,
                cat_probs,
                qual_probs,
                ink_pixels=ink_pixels,
                norm_max=norm_max,
                blank=blank,
                probs_row=probs[b],
                top_k=top_k,
                cal=self.cal,
            )
            if with_raw:
                rec["_logits"] = logits[b]
            recs.append(rec)
        return recs


def finalize_result_v5(
    raw_text,
    char_confs,
    steps,
    cat_probs,
    qual_probs,
    *,
    ink_pixels,
    norm_max,
    blank,
    probs_row=None,
    top_k=0,
    cal=None,
):
    cal = cal or DEFAULT_POLICY
    parse = cs.parse(raw_text)
    cat_pred = int(np.argmax(cat_probs)) if cat_probs is not None else None
    cat_conf = float(cat_probs[cat_pred]) if cat_probs is not None else None
    p_cat_legal = float(cat_probs[cs.CAT_LEGAL]) if cat_probs is not None else None
    if qual_probs is not None:
        quality_score = float(
            max(0.0, min(1.0, 1.0 - float(qual_probs[cs.QUAL_UNREADABLE])))
        )
    elif cat_probs is not None:
        quality_score = float(
            max(0.0, min(1.0, 1.0 - float(cat_probs[cs.CAT_UNREADABLE])))
        )
    else:
        quality_score = None
    guards = structural_guards(raw_text, parse) if parse["legal"] else []
    blank_ratio, blank_info = (0.0, None)
    if probs_row is not None and raw_text:
        blank_ratio, blank_info = blank_insertion_risk(probs_row, chars=cs.ALPHABET)
    blank_ratio_thr = float(
        cal.get("blank_insertion_max_ratio", BLANK_INSERTION_MAX_RATIO)
    )
    blank_risk = bool(parse["legal"] and blank_ratio >= blank_ratio_thr)
    feat = extract_features(
        raw_text, char_confs, probs_row, cat_probs, qual_probs, blank_ratio
    )
    if blank or not raw_text:
        conf = 0.0
    else:
        conf = calibrated_confidence(feat, cal)
    char_amb = float(cal.get("char_ambiguous_prob", 0.75))
    conf_thr = float(cal.get("conf_threshold", 0.99))
    cat_thr = float(cal.get("cat_threshold", 0.50))
    qual_thr = float(cal.get("quality_threshold", 0.50))
    has_unknown = cs.has_unknown(raw_text)
    has_confusable = cs.has_confusable(raw_text)
    low_char = bool(char_confs) and float(min(char_confs)) < char_amb
    cat_conflict = bool(
        parse["legal"] and cat_probs is not None and cat_pred != cs.CAT_LEGAL
    )
    warnings = list(parse["warnings"])
    if has_unknown:
        warnings.append("unknown_content")
    if has_confusable:
        warnings.append("confusable_characters")
    if low_char:
        warnings.append("low_char_confidence")
    if cat_conflict:
        warnings.append("category_conflict")
    if blank_risk:
        warnings.append("blank_insertion_risk")
    warnings.extend(guards)
    if parse["legal"] and conf < conf_thr:
        warnings.append("below_confidence_threshold")
    if parse["legal"] and quality_score is not None and quality_score < qual_thr:
        warnings.append("below_quality_threshold")
    if (
        cat_probs is not None
        and parse["legal"]
        and p_cat_legal is not None
        and p_cat_legal < cat_thr
    ):
        warnings.append("below_category_threshold")
    alternatives = []
    alt_disagree = False
    if top_k > 0 and probs_row is not None:
        alts = beam_search_v5(probs_row, beam=max(5, top_k + 2), top_k=top_k)
        alternatives = [{"text": t, "log_prob": p} for t, p in alts]
        if parse["legal"] and alts:
            best_lp = max(p for _, p in alts)
            margin = float(cal.get("alt_margin_nats", ALT_MARGIN_NATS))
            main_norm = parse["normalized_value"]
            for t, p in alts:
                if t == raw_text or best_lp - p > margin:
                    continue
                pt = cs.parse(t)
                if (
                    (pt["legal"] and pt["normalized_value"] != main_norm)
                    or cs.has_unknown(t)
                    or cs.has_confusable(t)
                ):
                    alt_disagree = True
                    break
    is_ambiguous = bool(
        has_unknown or has_confusable or low_char or alt_disagree or blank_risk
    )
    accept = (
        parse["legal"]
        and not has_unknown
        and not has_confusable
        and not low_char
        and not blank_risk
        and not alt_disagree
        and not guards
        and conf >= conf_thr
        and (quality_score is None or quality_score >= qual_thr)
    )
    if accept:
        decision = "accept"
    else:
        reject = False
        if not raw_text.strip() or blank:
            reject = True
        elif has_unknown and all(c == cs.UNKNOWN_CHAR for c in raw_text.strip()):
            reject = True
        elif (
            cat_probs is not None
            and cat_pred in (cs.CAT_NONNUMERIC, cs.CAT_UNREADABLE)
            and cat_conf is not None
            and cat_conf >= 0.90
            and conf < conf_thr
        ):
            reject = True
        decision = "reject" if reject else "review"
    char_confidences = [
        {"char": c, "confidence": float(p), "timestep": int(t)}
        for c, p, t in zip(raw_text, char_confs, steps)
    ]
    model_raw = {
        "raw_text": raw_text,
        "char_probs": [float(p) for p in char_confs],
        "min_char_prob": float(min(char_confs)) if char_confs else 0.0,
        "mean_char_prob": float(np.mean(char_confs)) if char_confs else 0.0,
        "category_probs": {
            cs.CATEGORY_NAMES[i]: float(p) for i, p in enumerate(cat_probs)
        }
        if cat_probs is not None
        else None,
        "quality_probs": {
            cs.QUALITY_NAMES[i]: float(p) for i, p in enumerate(qual_probs)
        }
        if qual_probs is not None
        else None,
        "rule_canonical_text": parse["canonical_text"],
        "rule_adjustments": parse["adjustments"],
        "rule_warnings": parse["warnings"],
        "structural_guards": list(guards),
        "blank_insertion_risk": {
            "max_ratio": round(float(blank_ratio), 6),
            "threshold": blank_ratio_thr,
            "flagged": blank_risk,
            "detail": blank_info,
        },
        "calibration_features": feat,
    }
    return {
        "raw_text": raw_text,
        "normalized_value": parse["normalized_value"],
        "confidence": float(conf),
        "char_confidences": char_confidences,
        "is_numeric": bool(parse["legal"]),
        "is_ambiguous": is_ambiguous,
        "quality_score": quality_score,
        "requires_review": decision != "accept",
        "alternatives": alternatives,
        "warnings": sorted(set(warnings)),
        "decision": decision,
        "rule_adjustments": parse["adjustments"],
        "model_raw": model_raw,
        "policy": {
            "conf_threshold": conf_thr,
            "cat_threshold": cat_thr,
            "quality_threshold": qual_thr,
            "char_ambiguous_prob": char_amb,
            "policy_version": cal.get("policy_version", 3),
        },
        "input": {
            "ink_pixels": int(ink_pixels),
            "normalized_max": round(float(norm_max), 4),
            "blank": bool(blank),
        },
        "_parse": parse,
    }


# convenience alias for callers that only switch the model path
DigitsV2Compat = DigitsV5


def blank_insertion_risk(probs_row, chars=None):
    """Cheap decoding-ambiguity probe on blank-argmax frames.

    For every frame whose greedy argmax is CTC blank, take the strongest two
    non-blank classes.  Forcing class c at blank frame t changes the decoded
    text iff c differs from both immediate neighbour frames (ids[t-1], ids[t+1]):
    matching a neighbour merely extends that run (same text), anything else
    inserts a character.  ratio = p(c) / p(blank) measures how close that
    text-changing alternative is.  Returns (max_ratio, detail or None).
    """
    chars = chars or cs.ALPHABET
    T, C = int(probs_row.shape[0]), int(probs_row.shape[1])
    if C < 3:
        return 0.0, None
    ids = probs_row.argmax(axis=1)
    blank = ids == 0
    if not blank.any():
        return 0.0, None
    nb = probs_row[:, 1:]
    n_take = min(2, nb.shape[1])
    if n_take >= nb.shape[1]:
        cand = np.argsort(-nb, axis=1)[:, :n_take] + 1
    else:
        cand = np.argpartition(-nb, n_take - 1, axis=1)[:, :n_take] + 1
    p0 = probs_row[:, 0]
    pos = np.arange(T)
    left = np.full(T, -1, dtype=ids.dtype)
    right = np.full(T, -1, dtype=ids.dtype)
    left[1:] = ids[:-1]
    right[:-1] = ids[1:]
    best, best_t, best_c, best_pc, best_p0 = 0.0, -1, -1, 0.0, 0.0
    for j in range(n_take):
        c = cand[:, j]
        pc = probs_row[pos, c]
        # no text change only when c extends exactly ONE neighbouring run of the
        # same class ((c==left) XOR (c==right)); matching both sides merges two
        # runs (drops a char) and matching neither inserts a new char -- both
        # change the decoded text, i.e. valid = ((c==left) == (c==right)).
        valid = blank & ((c == left) == (c == right)) & (pc > 1e-9) & (p0 > 1e-9)
        if not valid.any():
            continue
        ratio = np.where(valid, pc / np.maximum(p0, 1e-9), 0.0)
        t = int(ratio.argmax())
        r = float(ratio[t])
        if r > best:
            best, best_t, best_c, best_pc, best_p0 = (
                r,
                t,
                int(c[t]),
                float(pc[t]),
                float(p0[t]),
            )
    if best <= 0.0:
        return 0.0, None
    ids2 = ids.copy()
    ids2[best_t] = best_c
    out = []
    prev = -1
    for k in ids2:
        k = int(k)
        if k != prev and k != 0:
            out.append(chars[k] if k < len(chars) else "?")
        prev = k
    info = {
        "timestep": int(best_t),
        "char": chars[best_c] if best_c < len(chars) else "?",
        "p_char": round(best_pc, 6),
        "p_blank": round(best_p0, 6),
        "alternative_text": "".join(out),
    }
    return float(best), info
