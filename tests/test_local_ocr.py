import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

from src import core_materials, local_ocr
from tests.test_core_inputs import mapper, invoice_pdf


class LocalOCRTests(unittest.TestCase):
    def setUp(self):
        db, self.mapper = mapper()
        self.addCleanup(db.close)
        self.raw = (Path(__file__).parent / "fixtures/materials-scanned.pdf").read_bytes()

    def parse(self, kind, response):
        with (
            patch.object(local_ocr, "interpreter", return_value="ocr-python"),
            patch(
                "src.local_ocr.subprocess.run",
                side_effect=response if isinstance(response, Exception) else None,
                return_value=subprocess.CompletedProcess(
                    [], 0, json.dumps(response if isinstance(response, dict) else {}).encode()
                ),
            ) as worker,
            patch("src.core_materials.chat_content") as cloud,
        ):
            doc = core_materials.parse(self.raw, "scan.pdf", kind, "id", self.mapper, ocr=True)
            cloud.assert_not_called()
            self.assertEqual(worker.call_args.kwargs["input"], self.raw)
            return doc

    def test_scan_candidate_never_sets_status(self):
        page = dict(
            kind="invoice",
            profile="vat",
            route="ocr",
            alerts=["review_amounts"],
            fields={
                k: dict(text=v, value=v)
                for k, v in dict(
                    number="12345678901234567890", date="2026-01-02", sum_net="100.00", sum_tax="13.00", gross="113.00"
                ).items()
            },
        )
        page["fields"]["gross"].update(text="￥113.00", joint={"english": {}}, withheld=["blur"])
        doc = self.parse("invoice_detail", page)
        r = doc["records"][0]
        self.assertTrue(r["requires_source_review"])
        self.assertEqual(r["amount_including_tax"], "113.00")
        source = r["field_sources"]["amount_including_tax"]
        self.assertEqual(source["quote"], "￥113.00")
        self.assertTrue(source["ocr_cross_checked"])
        self.assertEqual(source["ocr_review"], ["blur"])
        self.assertIn("invoice_status_missing", {i["code"] for i in doc["issues"]})
        self.assertFalse(self.parse("account_balance", page)["records"])

    def test_timeout_never_sends_page_to_cloud(self):
        for kind in ("account_balance", "vat_declaration", "invoice_detail"):
            doc = self.parse(kind, subprocess.TimeoutExpired("ocr", 60))
            self.assertFalse(doc["records"])
            self.assertIn("ocr_failed", {i["code"] for i in doc["issues"]})

    def test_text_pdf_skips_worker(self):
        with (
            patch.object(local_ocr, "interpreter", return_value="ocr-python"),
            patch.object(local_ocr, "read") as worker,
        ):
            doc = core_materials.parse(invoice_pdf(), "invoice.pdf", "invoice_detail", "id", self.mapper, ocr=True)
            worker.assert_not_called()
            self.assertTrue(doc["records"])

    def test_declaration_and_ledger(self):
        page = dict(
            kind="declaration",
            profile="G",
            route="ocr",
            alerts=[],
            form=dict(name="主表", type="main"),
            fields={
                "1|本月数": dict(
                    item_key="1", item_label="销售额", column_scope="本月数", value="-100.00", text="-100.00"
                )
            },
        )
        self.assertEqual(self.parse("vat_declaration", page)["records"][0]["declared_value"], "-100.00")
        page.update(
            kind="balance",
            profile="ledger",
            fields={
                "1." + k: dict(value=v, text=v)
                for k, v in dict(
                    name="银行存款",
                    opening="100.00",
                    closing="110.00",
                    debit="10.00",
                    credit="0.00",
                    start="借",
                    end="借",
                ).items()
            },
        )
        r = self.parse("account_balance", page)["records"][0]
        self.assertEqual(r["current_debit"], "10.00")
        self.assertTrue(r["requires_source_review"])
