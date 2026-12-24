"""Paired test on labelled, synthetic, image-only PDF pages."""

import json, sys, random, tempfile
from pathlib import Path
from time import perf_counter
import cv2
import make_field_samples as fixtures
from auto_fields import Automatic, KINDS
from joint_amounts import joint_document
from main import engine, pdf
from pages import read_page
from target_fields import MONEY, norm


def run(root, folder, reader, enhanced):
    rows = []
    for group, base in [
        ("base", root),
        ("holdout", root / "holdout"),
        ("new", folder),
        ("parentheses", folder / "brackets"),
        ("shuffled", root / "shuffled"),
        ("unseen", root / "unseen"),
    ]:
        for src in sorted(base.glob("*.pdf")):
            if src.stem not in KINDS:
                continue
            refs = json.loads(src.with_suffix(".json").read_text(encoding="utf8"))
            target = Automatic(reader)
            with pdf.open(src) as doc:
                assert len(doc) == len(refs)
                t0 = perf_counter()
                pages = joint_document(target, doc) if enhanced else None
                overhead = (
                    max(0, perf_counter() - t0 - sum(p["seconds"] for p in pages))
                    if enhanced
                    else 0
                )
                for i, ref in enumerate(refs):
                    start = perf_counter()
                    d = pages[i] if enhanced else read_page(target, doc[i])
                    elapsed = (
                        (d["seconds"] + (overhead if i == len(refs) - 1 else 0))
                        if enhanced
                        else perf_counter() - start
                    )
                    truth = {
                        k: norm(k, s)
                        for k, s in ref.items()
                        if k.split(".")[-1] in MONEY and s
                    }
                    assert all(truth.values())
                    f = d["fields"]
                    errors = [
                        k
                        for k, v in truth.items()
                        if norm(k, f.get(k, {}).get("value") or "") != v
                    ]
                    accepted = [
                        k
                        for k, c in f.items()
                        if c.get("auto_amount") and not c.get("withheld")
                    ]
                    wrong = [k for k in accepted if k not in truth or k in errors]
                    row = dict(
                        retries=sum(
                            "retry" in (v.get("joint") or {}) for v in f.values()
                        ),
                        negatives=sum(v.startswith("-") for v in truth.values()),
                        neg_errors=sum(truth[k].startswith("-") for k in errors),
                        neg_auto=sum(
                            truth.get(k, "").startswith("-") for k in accepted
                        ),
                        group=group,
                        profile=src.stem,
                        page=i + 1,
                        n=len(truth),
                        errors=errors,
                        accepted=len(accepted),
                        wrong=wrong,
                        sec=elapsed,
                        alerts=d["alerts"],
                        audit={
                            k: [
                                v.get("value"),
                                v.get("source"),
                                v.get("joint"),
                                v.get("withheld"),
                            ]
                            for k, v in f.items()
                            if k.split(".")[-1] in MONEY
                        },
                    )
                    rows.append(row)
                    print(
                        group,
                        src.stem,
                        i + 1,
                        len(truth),
                        len(errors),
                        len(accepted),
                        wrong,
                        round(elapsed, 3),
                    )
    return rows


if __name__ == "__main__":
    cv2.setNumThreads(1)
    with tempfile.TemporaryDirectory() as folder, engine() as reader:
        fixtures.target = Path(folder)
        fixtures.shuffle = True
        fixtures.rng = random.Random(538132)
        for name in ["service", "split", "signed", "statement"]:
            fixtures.make(name)
        fixtures.target = Path(folder) / "brackets"
        fixtures.target.mkdir()
        fixtures.rng = random.Random(723851)
        original = fixtures.cash
        fixtures.cash = lambda n: "(" + original(-n) + ")" if n < 0 else original(n)
        for name in ["signed", "service"]:
            fixtures.make(name)
        data = run(Path(sys.argv[1]), Path(folder), reader, "--joint" in sys.argv)
        with Path(sys.argv[2]).open("x", encoding="utf8") as out:
            json.dump(data, out, ensure_ascii=False, indent=2)
