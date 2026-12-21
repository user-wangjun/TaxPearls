"""V5 normalisation: same local-background / robust text-box detector as
normalize_v3, parameterised by output canvas and cap height.

24x192 reproduces normalize_v3 pixel-for-pixel (same cap 16 px, left margin
6 px, 180 px max text width).  32x192 and 32x224 render the same detected
text box at 24 px cap height, giving the network 1.5x more vertical stroke
resolution for thin / low-DPI scans while keeping the CPU budget bounded.
"""

from __future__ import annotations

import cv2
import numpy as np

from .preprocess import _bbox_v3, _V3_DEFAULTS, _MAX_LUT

OUT_H = 24
OUT_W = 192
CANVAS_CFG = {
    (24, 192): {"cap_h": 16.0, "margin_x": 6.0, "max_w": 180.0},
    (32, 192): {"cap_h": 24.0, "margin_x": 6.0, "max_w": 180.0},
    (32, 224): {"cap_h": 24.0, "margin_x": 6.0, "max_w": 212.0},
}


def normalize_v5(g, out_size=(24, 192), debug=False, **overrides):
    out_h, out_w = int(out_size[0]), int(out_size[1])
    cfg = dict(_V3_DEFAULTS)
    if overrides:
        cfg.update(overrides)
    res, info = _bbox_v3(g, cfg)
    out = np.zeros((out_h, out_w), np.uint8)
    if res is None:
        return (out, info) if debug else out
    ink, x0, y0, x1, y1, bh, bw, peak, region_peak, thr_lo = res
    c = CANVAS_CFG[(out_h, out_w)]
    cap_h, margin_x, max_w = float(c["cap_h"]), float(c["margin_x"]), float(c["max_w"])
    scale = min(cap_h / max(1, bh), max_w / max(1, bw))
    sub = max(3.0, min(thr_lo * 0.55, 0.22 * peak))
    alpha = (
        255.0 / region_peak
        if region_peak >= 48.0
        else min(255.0 / region_peak, 255.0 / 48.0)
    )
    mat = np.array(
        [
            [scale, 0.0, margin_x - scale * x0],
            [0.0, scale, out_h / 2.0 - scale * (y0 + bh / 2.0)],
        ],
        dtype=np.float64,
    )
    warped = cv2.warpAffine(
        ink, mat, (out_w, out_h), flags=cv2.INTER_LINEAR, borderValue=0
    )
    lut = np.clip(_MAX_LUT * alpha - sub * alpha, 0, 255).astype(np.uint8)
    out = cv2.LUT(warped, lut)
    return (out, info) if debug else out
