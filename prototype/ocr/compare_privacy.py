"""Re-extract the same independent fixtures, without writing intermediate data."""

import secrets
import sys
from pathlib import Path
from collections import Counter
from admission import offline
from compare_sources import sample, select
from privacy import PrivacyService, groups, token, canonical
from readiness import assess
from cross_checks import reconcile
import json
from privacy_fields import NUMBERS, KINDS, PAIRS, TEXT_FIELDS


def check(data, service=None):
    before = canonical(data)
    service = service or PrivacyService(secrets.token_bytes(32))
    packet = service.mask(data)
    view = packet.view
    assert canonical(service.restore(packet)) == before == canonical(data)
    text = token(canonical(view))
    counts = Counter()
    seen = {}
    reverse = {}
    for (path, row), (p, out) in zip(groups(data), groups(view), strict=True):
        assert path == p
        for n, t in PAIRS.items():
            if row.get(n) and row.get(t):
                tax = token(row[t])
                assert seen.setdefault(tax, out[n]) == out[n]
                assert reverse.setdefault(out[n], tax) == tax
        for k, v in row.items():
            if v is None or v == "":
                continue
            if k in TEXT_FIELDS:
                counts[k] += 1
                if out[k] != v:
                    counts[k + "_changed"] += 1
            if k in NUMBERS or k in {"amount_in_words", "item_key", "item_label", "column_scope"}:
                assert out.get(k) == v, k
                if k in {"item_key", "item_label", "column_scope"}:
                    counts["vat_labels"] += 1
                elif k not in {"invoice_line_no", "conversion_factor", "quantity"}:
                    counts["amount_or_rate"] += 1
            if k in KINDS or any(k in pair for pair in PAIRS.items()):
                assert k in out and out[k] != v, k
                if len(token(v)) >= 2:
                    assert token(v) not in text, k
                counts[k] += 1
    for source in data["sources"]:
        assert token(source["name"]) not in text
    print(len(data["records"]), dict(counts), view["conflicts"], flush=True)
    return seen


def mixed_text(data, service):
    # Add labelled challenges to copies of the actual extracted rows, not the fixtures.
    rows = []
    expected = []
    for r in data["records"]:
        f = r["fields"]
        if f.get("seller_name") and r["context"].get("grain") == "line":
            rows.append(
                {
                    "item_name": "*现代服务*" + f["seller_name"] + "软件开发服务",
                    "remarks": f"根据合同HT-991108向{f['buyer_name']}提供技术服务；联系人周小梅 13800001111；尚未验收",
                    "seller_name": f["seller_name"],
                    "buyer_name": f["buyer_name"],
                    "tax_rate": r["invoice"].get("tax_rate"),
                    "amount_excluding_tax": f["amount_excluding_tax"],
                }
            )
            expected.append({"item_name": ["现代服务", "软件开发服务"], "remarks": ["技术服务", "尚未验收"]})
        elif f.get("account_name"):
            rows.append(
                {
                    "account_name": f["account_name"] + "—" + data["task"]["company_name"],
                    "auxiliary_name": "客户：" + data["task"]["company_name"] + "；账号6222020000111122223",
                }
            )
            expected.append({"account_name": [f["account_name"]], "auxiliary_name": ["客户"]})
    packet = service.mask({"business": rows})
    assert service.restore(packet) == {"business": rows}
    public = json.loads(service.outbound(packet))["business"]
    secrets_to_check = {"HT-991108", "周小梅", "13800001111", "6222020000111122223", data["task"]["company_name"]}
    secrets_to_check.update(r[k] for r in rows for k in ("buyer_name", "seller_name") if k in r)
    for result in (packet.view["data"]["business"], public):
        text = token(canonical(result))
        assert all(token(v) not in text for v in secrets_to_check)
        for row, want in zip(result, expected, strict=True):
            for field, terms in want.items():
                assert all(t in row[field] for t in terms), field
    assert all(set(r) == set(w) for r, w in zip(public, expected, strict=True))
    print("Synthetic challenges", len(rows), "fields", sum(map(len, expected)))


if __name__ == "__main__":
    sys.addaudithook(offline)
    data = sample(Path(sys.argv[1]))
    service = PrivacyService(secrets.token_bytes(32))
    subjects = {}
    report = reconcile(data, assess(data))
    sent = []
    service.dispatch(report, sent.append)
    checks = json.loads(sent[0])["checks"]
    assert checks == [{k: c[k] for k in ("metric", "basis", "left", "right", "status")} for c in report["checks"]]
    print("Local check-only requests", len(checks))
    for route in ("xlsx", "native", "ocr", "summary"):
        print(route, flush=True)
        for tax, ref in check(select(data, [route]), service).items():
            assert subjects.setdefault(tax, ref) == ref
    assert check(data, service) == subjects
    clean = [
        {k: r[k] for k in ("item_name", "account_name") if r.get(k)}
        for _, r in groups(data)
        if r.get("item_name") or r.get("account_name")
    ]
    packet = service.mask({"business": clean})
    assert packet.view["data"]["business"] == clean
    assert json.loads(service.outbound(packet))["business"] == clean
    print("Unchanged business labels", len(clean))
    print("Stable subject links", len(subjects))
    mixed_text(data, service)
