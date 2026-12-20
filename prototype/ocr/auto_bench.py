import json
import resource
import sys
from pathlib import Path
from time import perf_counter, process_time

import cv2

from admission import review
from auto_fields import KINDS, Automatic
from finance import ledger_sum
from main import engine, pdf
from pages import read_page
from target_fields import MONEY, norm


def save(path, d):
    path.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf8")


if __name__ == "__main__":
    cv2.setNumThreads(1)
    out = Path("output") / sys.argv[1]
    out.mkdir(parents=True, mode=0o700)
    scores = []
    start = perf_counter()
    with engine() as reader:
        t = Automatic(reader)
        print("init", perf_counter() - start)
        for group in sys.argv[2:] or ["shuffled", ".", "unseen"]:
            for src in sorted((Path("field_samples") / group).glob("*.pdf")):
                k = src.stem
                if k not in KINDS:
                    continue
                refs = json.loads(src.with_suffix(".json").read_text())
                with pdf.open(src) as doc:
                    assert len(doc) == len(refs)
                    pages = []
                    for i, ref in enumerate(refs):
                        begin = perf_counter()
                        cpu = process_time()
                        d = read_page(t, doc[i])
                        pages.append(d)
                        if i + 1 == len(doc):
                            ledger_sum(pages)
                        decision = review(
                            [("anonymous", None, [d])],
                            "模拟星澜商贸有限公司",
                            "91310000SIM20260901",
                            "2026-09-01",
                            "2026-09-30",
                        )["files"][0]
                        elapsed = perf_counter() - begin
                        cpu = process_time() - cpu
                        name = f"{group.strip('.') or 'base'}-{k}-{i + 1}"
                        save(out / (name + ".json"), d)
                        f = d["fields"]
                        err = [
                            a
                            for a, b in ref.items()
                            if a not in f
                            or f[a]["value"] != norm(a, b)
                            or f[a]["value"] is None
                        ]
                        extra = sorted(f.keys() - ref.keys())
                        m = [a for a in ref if a.split(".")[-1] in MONEY]
                        scores.append(
                            {
                                "name": name,
                                "kind": KINDS[k],
                                "correct": d["kind"] == KINDS[k],
                                "n": len(ref),
                                "errors": err,
                                "extra": extra,
                                "money": len(m),
                                "wrong_money": len(set(err) & set(m)),
                                "alerts": d["alerts"],
                                "sec": elapsed,
                                "decision": decision,
                                "cpu": cpu,
                                "rss": resource.getrusage(
                                    resource.RUSAGE_SELF
                                ).ru_maxrss
                                / 1024,
                            }
                        )
                        print(
                            name,
                            round(d["seconds"], 3),
                            len(err),
                            err[:3],
                            extra[:2],
                            d["alerts"][:2],
                            d["evidence"]["header"] if not f else "",
                        )
                        save(out / "score.json", scores)
