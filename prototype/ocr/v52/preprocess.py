"""Local background and text box detection for V5.2."""
import cv2
import numpy as np

OUT_H = 24
OUT_W = 192
_MAX_LUT = np.arange(256, dtype=np.float32)


def _to_gray(g):
    if g.ndim == 3:
        if g.shape[2] == 4:
            g = cv2.cvtColor(g, cv2.COLOR_BGRA2GRAY)
        else:
            g = cv2.cvtColor(g, cv2.COLOR_BGR2GRAY)
    if g.dtype != np.uint8:
        g = np.clip(g, 0, 255).astype(np.uint8)
    return g


_V3_DEFAULTS = {
    "k_frac": 0.36,  # closing kernel as fraction of crop height
    "thr_lo_k": 0.30,  # weak mask threshold as fraction of smoothed peak
    "thr_hi_k": 0.46,  # strong mask threshold
    "thr_lo_min": 14.0,
    "thr_hi_min": 20.0,
    "span_frac": 0.86,  # row/col covered this much => full-span rule
    "run_frac": 0.55,  # horizontal opening length (fraction of height)
    "band_frac": 0.10,  # row counted as text band if >= frac * max row
    "col_k": 0.45,  # column merge gap (fraction of band height)
    "col_mass_k": 0.04,  # neighbour cluster min mass as fraction of max
    "emulate_v2_shift": True,  # reproduce normalize_v2's +1 px run shift
}


_KERNEL_CACHE = {}


def _rect_ones(shape):
    ker = _KERNEL_CACHE.get(shape)
    if ker is None:
        ker = np.ones(shape, np.uint8)
        _KERNEL_CACHE[shape] = ker
    return ker


def _long_run_erase(mask, run_len):
    """Erase thin near-horizontal structures (rules, long pen strokes) from a
    binary mask in place.  A rotated rule becomes a staircase whose horizontal
    runs are ~ thickness / |slope| px long, well above glyph stroke lengths."""
    if run_len < 3 or mask.size == 0:
        return mask
    opened = cv2.morphologyEx(mask, cv2.MORPH_OPEN, _rect_ones((1, run_len)))
    if cv2.countNonZero(opened):
        opened = cv2.dilate(opened, _rect_ones((3, 1)))
        mask[opened > 0] = 0
    return mask


def _grow_band(rsum, anchor, lo, n):
    """Grow a row band from `anchor` while rows stay >= lo (gap <= 1 row)."""
    y0 = anchor
    gap = 0
    y = anchor
    while y - 1 >= 0:
        y -= 1
        if rsum[y] >= lo:
            y0 = y
            gap = 0
        else:
            gap += 1
            if gap > 1:
                break
    y1 = anchor
    gap = 0
    y = anchor
    while y + 1 < n:
        y += 1
        if rsum[y] >= lo:
            y1 = y
            gap = 0
        else:
            gap += 1
            if gap > 1:
                break
    return y0, y1


def _bbox_v3(g, cfg):
    """Return (ink, metrics_dict) with the text box decided, or (None, info)."""
    g = _to_gray(g)
    h0, w0 = g.shape
    info = {"h": int(h0), "w": int(w0)}
    if h0 < 4 or w0 < 4:
        info["reason"] = "tiny"
        return None, info
    k = int(round(cfg["k_frac"] * h0)) | 1
    k = max(5, min(23, k))
    ker = _KERNEL_CACHE.get(("close", k))
    if ker is None:
        ker = cv2.getStructuringElement(cv2.MORPH_RECT, (k, k))
        _KERNEL_CACHE[("close", k)] = ker
    bg = cv2.morphologyEx(g, cv2.MORPH_CLOSE, ker)
    ink = cv2.subtract(bg, g)
    peak = float(ink.max())
    if peak < 26.0:
        info["reason"] = "no_ink"
        return None, info
    ink_s = cv2.blur(ink, (3, 3))
    peak_s = float(ink_s.max())
    if peak_s < 18.0:
        info["reason"] = "low_peak"
        return None, info
    thr_lo = max(cfg["thr_lo_min"], cfg["thr_lo_k"] * peak)
    thr_hi = max(cfg["thr_hi_min"], cfg["thr_hi_k"] * min(peak, peak_s * 1.15))
    weak = cv2.threshold(ink, thr_lo, 1, cv2.THRESH_BINARY)[1]
    strong = cv2.threshold(ink, thr_hi, 1, cv2.THRESH_BINARY)[1]
    if cv2.countNonZero(weak) < 6:
        info["reason"] = "empty_weak"
        return None, info
    # --- drop full-span rules from both masks
    span_r = max(1, int(cfg["span_frac"] * w0))
    span_c = max(1, int(cfg["span_frac"] * h0))
    for m in (weak, strong):
        rl = cv2.reduce(m, 1, cv2.REDUCE_SUM, dtype=cv2.CV_32S).ravel() >= span_r
        if rl.any():
            m[rl, :] = 0
        cl = cv2.reduce(m, 0, cv2.REDUCE_SUM, dtype=cv2.CV_32S).ravel() >= span_c
        if cl.any():
            m[:, cl] = 0
    # --- erase long near-horizontal structures (rotated rules / strokes)
    run_len = max(6, int(round(cfg["run_frac"] * h0)))
    _long_run_erase(weak, run_len)
    _long_run_erase(strong, run_len)
    if cv2.countNonZero(weak) < 6:
        info["reason"] = "empty_after_rules"
        return None, info
    use_mask = strong if cv2.countNonZero(strong) >= 6 else weak
    rsum = (
        cv2.reduce(use_mask, 1, cv2.REDUCE_SUM, dtype=cv2.CV_32S)
        .ravel()
        .astype(np.float32)
    )
    anchor = int(np.argmax(rsum))
    rmax = float(rsum[anchor])
    if rmax <= 0.0:
        info["reason"] = "no_rows"
        return None, info
    lo = max(1.5, cfg["band_frac"] * rmax)
    y0, y1 = _grow_band(rsum, anchor, lo, h0)
    if y1 - y0 + 1 < 3:
        y0 = max(0, anchor - 1)
        y1 = min(h0 - 1, anchor + 1)
    bh = y1 - y0 + 1
    # --- columns inside the band
    band_w = weak[y0 : y1 + 1, :]
    band_s = use_mask[y0 : y1 + 1, :]
    col_w = (
        cv2.reduce(band_w, 0, cv2.REDUCE_SUM, dtype=cv2.CV_32S)
        .ravel()
        .astype(np.float64)
    )
    col_s = (
        cv2.reduce(band_s, 0, cv2.REDUCE_SUM, dtype=cv2.CV_32S)
        .ravel()
        .astype(np.float64)
    )
    nz = col_w > 0
    if not nz.any():
        info["reason"] = "no_cols"
        return None, info
    gt = max(2, int(round(cfg["col_k"] * bh)))
    idx = np.flatnonzero(nz)
    clusters = []
    s = p = int(idx[0])
    for v in idx[1:]:
        v = int(v)
        if v - p - 1 <= gt:
            p = v
        else:
            clusters.append((s, p))
            s = p = v
    clusters.append((s, p))
    masses = [float(col_s[a : b + 1].sum()) for a, b in clusters]
    ci = int(np.argmax(masses))
    main = max(1.0, masses[ci])
    x0, x1 = clusters[ci]
    gmerge = int(1.6 * gt)
    while (
        ci > 0
        and clusters[ci][0] - clusters[ci - 1][1] - 1 <= gmerge
        and masses[ci - 1] >= max(2.0, cfg["col_mass_k"] * main)
    ):
        ci -= 1
        x0 = clusters[ci][0]
    while (
        ci < len(clusters) - 1
        and clusters[ci + 1][0] - clusters[ci][1] - 1 <= gmerge
        and masses[ci + 1] >= max(2.0, cfg["col_mass_k"] * main)
    ):
        ci += 1
        x1 = clusters[ci][1]
    # --- extend over directly adjacent weak ink (anti-alias fringe, descenders)
    for _ in range(64):
        weak_rows = cv2.reduce(
            weak[:, x0 : x1 + 1], 1, cv2.REDUCE_SUM, dtype=cv2.CV_32S
        ).ravel()
        weak_cols = cv2.reduce(
            weak[y0 : y1 + 1, :], 0, cv2.REDUCE_SUM, dtype=cv2.CV_32S
        ).ravel()
        ny0, ny1, nx0, nx1 = y0, y1, x0, x1
        while ny0 > 0 and weak_rows[ny0 - 1] > 0:
            ny0 -= 1
        while ny1 + 1 < h0 and weak_rows[ny1 + 1] > 0:
            ny1 += 1
        while nx0 > 0 and weak_cols[nx0 - 1] > 0:
            nx0 -= 1
        while nx1 + 1 < w0 and weak_cols[nx1 + 1] > 0:
            nx1 += 1
        if (ny0, ny1, nx0, nx1) == (y0, y1, x0, x1):
            break
        y0, y1, x0, x1 = ny0, ny1, nx0, nx1
    bh = y1 - y0 + 1
    bw = x1 - x0 + 1
    if bw < 1 or bh < 1:
        info["reason"] = "bad_box"
        return None, info
    if cfg.get("emulate_v2_shift", True):
        # normalize_v2's speckle filter used a 2-px even kernel whose anchor
        # shifts every kept run by +1 px; the V2 models were trained on that
        # framing, so v3 reproduces it to stay distribution-compatible.
        y0 = min(h0 - 1, y0 + 1)
        y1 = min(h0 - 1, y1 + 1)
        x0 = min(w0 - 1, x0 + 1)
        x1 = min(w0 - 1, x1 + 1)
        bh = y1 - y0 + 1
        bw = x1 - x0 + 1
    region_peak = float(ink[y0 : y1 + 1, x0 : x1 + 1].max())
    if region_peak < 20.0:
        info["reason"] = "low_region_peak"
        return None, info
    info.update(
        {
            "x0": int(x0),
            "y0": int(y0),
            "x1": int(x1),
            "y1": int(y1),
            "bh": int(bh),
            "bw": int(bw),
            "peak": peak,
            "peak_s": peak_s,
            "thr_lo": float(thr_lo),
            "thr_hi": float(thr_hi),
            "k": int(k),
            "reason": "ok",
            "n_clusters": len(clusters),
            "main_mass": float(main),
        }
    )
    return (ink, x0, y0, x1, y1, bh, bw, peak, region_peak, thr_lo), info
