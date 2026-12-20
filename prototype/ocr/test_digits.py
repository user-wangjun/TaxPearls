import unittest

import numpy as np

from digits import read
from numeric_route import grade
from reconciliation import check


class NumericTests(unittest.TestCase):
    def test_trimmed_bottom_margin(self):
        from numeric_route import grid_for

        a = np.full((400, 1000), 255, np.uint8)
        for y in [110, 175, 240, 305, 370]:
            for x in range(40, 941, 90):
                a[y : y + 14, x : x + 24] = 0
        n, boxes = grid_for(a)
        self.assertEqual((n, len(boxes)), (11, 28))
        self.assertEqual(boxes[-1][2][1], 370)

    def test_blank(self):
        self.assertEqual(list(read([np.full((22, 40), 255, np.uint8)])), [("", 0.0)])

    def test_missing(self):
        lines = [
            {"row": 1, "column": "amount", "amount": "2.00"},
            {"row": 1, "column": "tax", "amount": "0.00"},
            {"row": 2, "column": "sum_tax", "amount": "0.00"},
            {"row": 3, "column": "total", "amount": "2.00"},
        ]
        audit = check(lines, "invoice", [(2, "sum_amount")])
        pending = [{"cell": [2, "sum_amount"]}]
        alerts = grade(lines, audit, pending, False, "hybrid_roi")
        self.assertEqual(audit["status"], "incomplete")
        self.assertIn({"code": "missing", "cell": (2, "sum_amount")}, alerts)
        self.assertEqual(pending[0]["trust"], "review")
        self.assertTrue(all(l["trust"] == "review" for l in lines))

    def test_conflict(self):
        lines = [
            {"row": 1, "column": k, "amount": v, "confidence": 1}
            for k, v in zip([3, 5, 6, 7], ["1.00", "0.01", "0.00", "1.00"], strict=True)
        ]
        audit = check(lines, "split")
        alerts = grade(lines, audit, [], False, "hybrid_roi")
        self.assertEqual(alerts[0]["difference"], "0.01")
        self.assertTrue(all("check_failed" in l["flags"] for l in lines))

    def test_trust(self):
        lines = [
            {"confidence": 0.999, **extra}
            for extra in [
                {},
                {"source": "image_match"},
                {"candidates": [{"amount": "1.00"}, {"amount": "1.01"}]},
            ]
        ]
        grade(lines, {"status": "consistent", "checks": []}, [], False, "hybrid_roi")
        self.assertEqual([l["trust"] for l in lines], ["trusted", "confirm", "review"])
        grade(lines, {"status": "conditional", "checks": []}, [], True, "hybrid_roi")
        self.assertTrue(all(l["trust"] != "trusted" for l in lines))
