from copy import deepcopy
import unittest
from unittest.mock import Mock

from cross_checks import reconcile
from local_inputs import second_read
from main import pdf
from readiness import Controls, decision
from test_readiness import TASK


class CrossTests(unittest.TestCase):
    def setUp(self):
        self.data = {"task": dict(TASK), "records": []}
        self.vat = {}
        self.ready = {
            "scope_errors": {},
            "coverage": {},
            "issues": [],
            "fields": {
                "vat_declaration": self.vat,
                "output": {"amount_excluding_tax": decision("100.00", [], ["ticket"])},
                "account_balance": {"营业收入": decision("110.00", [], ["book"])},
            },
        }
        self.controls = Controls(scope=TASK, reviewed=[], sales_comparable=True)
        self.vat["G|1|一般项目本月数"] = decision("90.00", [], ["return"])
        self.vat["G|1|一般项目本年累计"] = decision("900.00", [], ["ytd"])
        self.vat["G|1|即征即退本月数"] = decision("10.00", [], ["refund"])

    def compare(self):
        result = reconcile(self.data, self.ready, self.controls)
        return next(
            c
            for c in result["checks"]
            if c["metric"] == "sales" and c["left"] == "output"
        ), result

    def test_difference_is_not_a_source_error(self):
        before = deepcopy(self.ready)
        check, result = self.compare()
        self.assertEqual(check["difference"], "0.00")
        self.assertEqual(
            result["facts"]["sales"]["return"]["source_ids"], ["refund", "return"]
        )
        self.assertTrue(
            any(a["route"] == "explain_difference" for a in result["actions"])
        )
        self.assertFalse(any(a["route"] == "risk_review" for a in result["actions"]))
        self.assertEqual(before, self.ready)

    def test_blank_withheld_and_wrong_period(self):
        for reasons in (["blank"], ["unit"], ["withheld"]):
            self.vat["G|1|即征即退本月数"] = decision(None, reasons)
            check, _ = self.compare()
            self.assertEqual(check["status"], "insufficient")
            self.assertIsNone(check["difference"])
        self.data["task"]["start_date"] = "2026-07-01"
        result = reconcile(self.data, self.ready)
        self.assertFalse(any(c["right"] == "return" for c in result["checks"]))
        self.assertTrue(
            any(a["reason"] == "monthly_layout_only" for a in result["actions"])
        )

    def test_routes(self):
        self.ready["coverage"] = {
            "input": ["invoice_entity", "invoice_period"],
            "output": ["register_unverified"],
        }
        self.data["records"] = [
            {
                "id": "a",
                "material_type": "invoice_detail",
                "quality": {"withheld_fields": ["tax_amount"]},
                "source": {"fields": {"tax_amount": {"origin": "digits"}}},
            }
        ]
        self.ready["fields"]["output"] = {}
        result = reconcile(self.data, self.ready)
        self.assertTrue(
            {"reject_scope", "request_evidence", "ocr_review"}
            <= {a["route"] for a in result["actions"]}
        )

    def test_reread_is_only_a_candidate(self):
        t = Mock()
        t.chinese.return_value = [("510.27", 0.99)]
        cell = {
            "value": None,
            "withheld": ["uncertain"],
            "box_pt": [[5, 5], [80, 5], [80, 20], [5, 20]],
        }
        d = {
            "kind": "declaration",
            "fields": {"1|金额": cell},
            "evidence": {"units": {"source_unit": "元"}},
        }
        with pdf.open() as doc:
            p = doc.new_page()
            p.insert_text((7, 18), "510.27")
            second_read(t, p, d)
        self.assertIsNone(cell["value"])
        self.assertEqual(cell["withheld"], ["uncertain"])
        self.assertEqual(cell["second_read"]["value"], "510.27")
