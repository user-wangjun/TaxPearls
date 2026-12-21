from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys
import tempfile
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
            patch.object(
                local_ocr,
                "_exchange",
                side_effect=response if isinstance(response, Exception) else None,
                return_value=response,
            ) as worker,
            patch("src.core_materials.chat_content") as cloud,
        ):
            doc = core_materials.parse(self.raw, "scan.pdf", kind, "id", self.mapper, ocr=True)
            cloud.assert_not_called()
            self.assertEqual(worker.call_args.args[0], self.raw)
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


class ResidentWorkerTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        script = Path(folder.name) / "worker.py"
        script.write_text(
            """import json,sys,struct,time
while header:=sys.stdin.buffer.read(8):
    n,i=struct.unpack("!II",header)
    data=sys.stdin.buffer.read(n)
    if data==b"slow":
        time.sleep(10)
    if data==b"exit":
        break
    print(json.dumps(dict(page=i,size=len(data))),flush=True)
""",
            encoding="utf8",
        )
        self.enterContext(patch.object(local_ocr, "WORKER", script))
        self.enterContext(patch.object(local_ocr, "interpreter", return_value=sys.executable))
        self.addCleanup(local_ocr.shutdown)

    def test_serializes_concurrent_requests_and_restarts_dead_worker(self):
        read = local_ocr._exchange
        self.assertEqual(read(b"start", 1)["size"], 5)
        proc = local_ocr._worker
        with ThreadPoolExecutor(4) as pool:
            results = list(pool.map(lambda n: read(b"test" * n, n), range(1, 10)))
        self.assertEqual(results, [dict(page=i, size=4 * i) for i in range(1, 10)])
        self.assertIs(local_ocr._worker, proc)
        proc.kill()
        proc.wait()
        self.assertEqual(read(b"new", 2)["page"], 2)
        self.assertIsNot(local_ocr._worker, proc)

    def test_no_stale_reply_on_timeout_or_eof(self):
        read = local_ocr._exchange
        read(b"first", 1)
        with patch.object(local_ocr, "_TIMEOUT", 0.15), self.assertRaises(ValueError):
            read(b"slow", 2)
        self.assertIsNone(local_ocr._worker)
        with self.assertRaises(ValueError):
            read(b"exit", 3)
        self.assertEqual(read(b"next", 4), dict(size=4, page=4))
