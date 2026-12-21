"""Run with the OCR venv from crop_samples. Isolated crops have no accounting evidence."""

from pathlib import Path
import sys, time, json


from joint_amounts import consensus, evidence
from target_fields import Target
from main import engine
from money_format import money
from crop_samples import cases
import cv2


def main():
    cv2.setNumThreads(1)
    results = {}
    with engine() as reader:
        target = Target(reader)
        for key, items in cases():
            t = time.perf_counter()
            pairs = []
            for i in range(0, len(items), 48):
                pairs.extend(evidence(target, [a for a, _ in items[i : i + 48]]))
            elapsed = time.perf_counter() - t
            n = good = agreed = wrong = negative = negmiss = 0
            for (_, s), p in zip(items, pairs, strict=True):
                y = money(s)
                assert y
                n += 1
                good += money(p["digits"]) == y
                v = consensus(p)
                if v:
                    agreed += 1
                    wrong += v != y
                if y.startswith("-"):
                    negative += 1
                    negmiss += not set(p["ink"]).intersection({"minus", "parentheses"})
            results[key] = dict(
                n=n,
                v52=good,
                consensus=agreed,
                consensus_errors=wrong,
                negative=negative,
                no_visual_sign=negmiss,
                sec=elapsed,
            )
            print(key, results[key])
    with Path(sys.argv[1]).open("x", encoding="utf8") as out:
        json.dump(results, out, indent=2)


if __name__ == "__main__":
    main()
