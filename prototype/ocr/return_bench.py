"""Score physical cells including lost pages and unexpected values."""

import json
import resource
import sys
from pathlib import Path
from time import perf_counter, process_time

import cv2

from admission import review
from auto_fields import Automatic
from main import engine, pdf
from pages import read_page
from raster_fixture import raster

root = Path("samples/returns")
out = Path("output") / sys.argv[1]
out.mkdir(parents=True, mode=0o700)
cv2.setNumThreads(1)
scores = []


def save(path, d):
    path.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf8")


with engine() as reader:
    t = Automatic(reader)
    for mode in sys.argv[2:] or ["native", "scan", "fax"]:
        for path in sorted(root.glob("*.pdf")) + sorted(
            Path("samples/returns_extra").glob("*.pdf")
        ):
            with pdf.open(path) as original:
                assert len(original) == 1
                doc = original if mode == "native" else raster(original[0], mode)
                name = (
                    mode + "-" + ("extra-" if path.parent != root else "") + path.stem
                )
                cpu = process_time()
                start = perf_counter()
                d = read_page(t, doc[0])
                review([(name, "declaration", [d])])
                elapsed = perf_counter() - start
                cpu = process_time() - cpu
                if doc is not original:
                    doc.close()
                save(out / (name + ".json"), d)
                truth = json.loads(path.with_suffix(".json").read_text())
                got = {
                    k: v["value"]
                    for k, v in d.get("fields", {}).items()
                    if v["value"] is not None
                }
                correct = d.get("profile") == path.stem.split("-")[-1]
                err = {
                    k: [v, got.get(k)]
                    for k, v in truth.items()
                    if not correct or got.get(k) != v
                }
                extra = sorted(got.keys() - truth.keys())
                print(
                    name,
                    round(elapsed, 3),
                    len(truth),
                    len(err),
                    len(extra),
                    list(err.items())[:2],
                    ((d.get("form") or {}).get("title") or "?")[:26],
                )
                scores.append(
                    {
                        "name": name,
                        "mode": mode,
                        "correct": correct,
                        "n": len(truth),
                        "counts": sum(k.endswith("|份数") for k in truth),
                        "errors": err,
                        "extra": extra,
                        "sec": elapsed,
                        "cpu": cpu,
                        "rss": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
                        / 1024,
                    }
                )
                save(out / "score.json", scores)
