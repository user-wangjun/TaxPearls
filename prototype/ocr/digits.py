from functools import lru_cache
from pathlib import Path

import cv2
import numpy as np

ALPHABET = "_0123456789.,-()"


def normalize(g):
    ink = 255 - g
    out = np.zeros((24, 192), np.uint8)
    peak = int(ink.max())
    if peak < 25:
        return out
    x, y, w, h = cv2.boundingRect((ink > peak * 0.31).astype(np.uint8))
    scale = min(16 / max(h, 1), 180 / max(w, 1))
    mat = np.array([[scale, 0, 6 - scale * x], [0, scale, 12 - scale * (y + h / 2)]])
    return cv2.convertScaleAbs(cv2.warpAffine(ink, mat, (192, 24)), alpha=255 / peak)


@lru_cache(maxsize=1)
def session():
    import onnxruntime as ort

    opts = ort.SessionOptions()
    opts.intra_op_num_threads = 2
    opts.inter_op_num_threads = 1
    return ort.InferenceSession(
        str(Path(__file__).parent / "models/digits.onnx"),
        opts,
        providers=["CPUExecutionProvider"],
    )


def read(crops):
    for start in range(0, len(crops), 32):
        x = (
            np.stack([normalize(g) for g in crops[start : start + 32]])[:, None].astype(
                np.float32
            )
            / 255
        )
        logits = session().run(None, {"image": x})[0]
        p = np.exp(logits - logits.max(2, keepdims=True))
        p /= p.sum(2, keepdims=True)
        for row, im in zip(p, x[:, 0]):
            xs = np.nonzero(im > 60 / 255)[1]
            if not len(xs):
                yield "", 0.0
                continue
            row = row[: 4 + int(xs.max()) // 4]
            ids = row.argmax(1)
            starts = np.flatnonzero(np.r_[True, ids[1:] != ids[:-1]])
            runs = [
                (ALPHABET[ids[i]], row[i:j, ids[i]].max())
                for i, j in zip(starts, [*starts[1:], len(row)])
                if ids[i]
            ]
            yield (
                "".join(c for c, _ in runs),
                float(min((v for _, v in runs), default=0)),
            )
