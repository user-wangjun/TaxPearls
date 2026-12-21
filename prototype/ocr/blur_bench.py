"""Compare original and sharpened V5.2 readings on synthetic crops only."""

import json, random, sys, time
from pathlib import Path
import cv2


from crop_samples import cases
from crop_samples import TEST, sample
from joint_amounts import blur_reads, model
from money_format import money


def samples():
    yield from cases()
    for seed in (71294563, 493705):
        rng = random.Random(seed)
        if seed == 71294563:
            from crop_samples import table_batch

            for _ in range(15):
                list(table_batch(rng, 40, dpi=95))
            for _ in range(600):
                sample(rng, TEST)
        for h, sigma in [(12, 0.68)] if seed == 71294563 else [(12, 0.68), (10, 0.8), (16, 0.9)]:
            batch = []
            for _ in range(600):
                a, y = sample(rng, TEST)
                a = cv2.resize(
                    a,
                    (max(8, round(h * a.shape[1] / a.shape[0])), h),
                    interpolation=cv2.INTER_AREA,
                )
                batch.append((cv2.GaussianBlur(a, (3, 3), sigma), y))
            yield f"{seed}_{h}", batch


def run(items):
    base = sharp = lost = reads = negative = neg_ok = neg_before = 0
    extra = 0
    for i in range(0, len(items), 48):
        xs, ys = zip(*items[i : i + 48])
        first = model().batch_analyze(xs)
        t = time.perf_counter()
        second = blur_reads(dict(enumerate(xs)))
        extra += time.perf_counter() - t
        reads += len(second)
        for j, y in enumerate(ys):
            v = money(y)
            assert v
            b = money(first[j]["raw_text"]) == v
            s = money(second.get(j, first[j])["raw_text"]) == v
            base += b
            sharp += s
            lost += b and not s
            if v.startswith("-"):
                negative += 1
                neg_ok += s
                neg_before += b
    return dict(
        n=len(items),
        base=base,
        sharp=sharp,
        lost=lost,
        reads=reads,
        negative=negative,
        neg_before=neg_before,
        neg_ok=neg_ok,
        extra_sec=round(extra, 4),
    )


if __name__ == "__main__":
    cv2.setNumThreads(1)
    rows = {}
    for name, items in samples():
        rows[name] = run(items)
        print(name, rows[name])
    with Path(sys.argv[1]).open("x", encoding="utf8") as f:
        json.dump(rows, f, indent=2)
