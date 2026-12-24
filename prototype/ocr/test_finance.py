import unittest

from finance import ledger_sum, reconcile


def cells(values):
    return {
        k: {"value": v, "text": v or "?", "source": "ch", "confidence": 0.96}
        for k, v in values.items()
    }


def run(f, alts, profile="vat"):
    def read(keys):
        return [
            [{"text": s, "confidence": 0.96} for s in alts.get(k, [])] for k in keys
        ]

    return reconcile(f, profile, read)


class TestFinance(unittest.TestCase):
    def setUp(self):
        self.f = cells(
            {
                "1.net": "9489.73",
                "2.net": "508.27",
                "sum_net": "10000.00",
                "1.tax": "100.00",
                "2.tax": "20.00",
                "sum_tax": "120.00",
                "gross": "10120.00",
            }
        )

    def test_wrong(self):
        result = run(self.f, {"2.net": ["510,27"]})
        self.assertEqual(result["corrected"], ["2.net"])
        self.assertEqual(self.f["2.net"]["before_finance"]["value"], "508.27")
        self.assertEqual(self.f["2.net"]["value"], "510.27")
        self.assertEqual(result["checks"]["net"]["calculated"], "10000.00")

    def test_missing(self):
        self.f["2.net"]["value"] = None
        result = run(self.f, {"2.net": ["508.27", "510.27"]})
        self.assertEqual(result["corrected"], ["2.net"])
        self.assertEqual(self.f["2.net"]["value"], "510.27")

    def test_absent(self):
        del self.f["2.net"]
        result = run(self.f, {})
        self.assertEqual(result["checks"]["net"]["suggestion"], {"2.net": "510.27"})
        self.assertNotIn("2.net", self.f)

    def test_ambiguous(self):
        self.assertFalse(
            run(self.f, {"1.net": ["9491.73"], "2.net": ["510.27"]})["corrected"]
        )

    def test_conflicting_gross(self):
        self.assertFalse(run(self.f, {"sum_net": ["9998.00"]})["corrected"])

    def test_negative_bank(self):
        values = cells(
            {
                "opening": "11.00",
                "1.amount": "10.50",
                "1.balance": "0.50",
                "2.amount": "2.50",
                "2.balance": "3.00",
            }
        )
        result = run(values, {"1.amount": ["(10.50)"]}, "signed")
        self.assertEqual(result["corrected"], ["1.amount"])
        self.assertEqual(values["1.amount"]["value"], "-10.50")

    def test_cross_page(self):
        def page(code, amount):
            f = cells(
                {
                    "1.code": code,
                    "company": "甲",
                    "tax_id": "01",
                    "period": "2026-09",
                    **{
                        "1." + k: amount
                        for k in ["credit", "debit", "cum_dr", "cum_cr"]
                    },
                }
            )
            return {"profile": "ledger", "alerts": [], "fields": f, "finance": {}}

        pages = [page("1001", "10.00"), page("100101", "10.00"), page("合计", "10.00")]
        ledger_sum(pages)
        self.assertFalse(pages[-1]["alerts"])
        self.assertEqual(pages[-1]["finance"]["document_sum"]["credit"]["accounts"], 1)
        pages[-1]["fields"]["1.credit"]["value"] = "20.00"
        ledger_sum(pages)
        self.assertEqual(pages[-1]["alerts"], ["sum:credit"])

    def test_scan_retry(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import patch

        import make_field_samples as samples

        import cv2

        from auto_fields import Automatic
        from main import engine, pdf

        def inject(fields, profile, reread):
            fields["1.net"].update(text="683.12", value="683.12")
            fields["2.tax"].update(text="?", value=None)
            return reconcile(fields, profile, reread)

        cv2.setNumThreads(1)
        folder = Path(self.enterContext(TemporaryDirectory()))
        with patch.object(samples, "target", folder), patch.object(
            samples, "rng", samples.random.Random(410792)
        ):
            samples.make("service")
        with (
            engine() as reader,
            pdf.open(folder / "service.pdf") as doc,
            patch("target_fields.reconcile", inject),
        ):
            page = Automatic(reader).detect(doc[0])
        self.assertEqual(page["finance"]["corrected"], ["1.net", "2.tax"])
        self.assertEqual(page["fields"]["1.net"]["value"], "683.42")
        self.assertEqual(page["fields"]["2.tax"]["value"], "483.31")
