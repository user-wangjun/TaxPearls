import unittest
from unittest.mock import patch
import cv2
import numpy as np
import joint_amounts as j


def pair(raw, ink=("point",)):
    return dict(ch=raw, digits=raw, cq=0.99, dq=0.96, ambiguous=False, ink=list(ink))


class JointTests(unittest.TestCase):
    def test_missing_header_requires_three_matching_totals(self):
        from material_worker import read_material
        from unittest.mock import Mock

        target = Mock()
        totals = {
            k: dict(value=v)
            for k, v in zip(("sum_net", "sum_tax", "gross"), ("10.00", "1.00", "11.00"))
        }
        d = dict(
            profile="electronic_amounts",
            route="ocr",
            alerts=["amounts_only"],
            fields=totals.copy(),
        )
        other = dict(
            kind="invoice",
            fields=dict(
                totals, number=dict(value="12345678"), gross=dict(value="12.00")
            ),
        )
        target.detect.return_value = other
        with patch.object(j, "joint_page", return_value=d):
            self.assertNotIn("number", read_material(target, None)["fields"])
            other["fields"]["gross"]["value"] = "11.00"
            self.assertEqual(
                read_material(target, None)["fields"]["number"]["value"], "12345678"
            )

    def test_marks(self):
        for s, marks in [
            ("- 510.27", {"point", "minus"}),
            ("(510.27)", {"point", "parentheses"}),
            ("51027", set()),
            ("510.27", {"point"}),
        ]:
            im = np.full((44, 204), 255, np.uint8)
            cv2.putText(im, s, (5, 32), cv2.FONT_HERSHEY_SIMPLEX, 1, 0, 2)
            self.assertEqual(j.symbols(im), marks)
        self.assertEqual(j.symbols(im[:, 7:]).intersection({"minus"}), set())

    def test_sign_and_format(self):
        self.assertEqual(
            j.consensus(pair("(510.27)", ["point", "parentheses"])), "-510.27"
        )
        for p in [
            pair("510.27", ["minus", "point"]),
            pair("-510.27"),
            pair("510,27"),
            pair("51O.27"),
            pair("510.27", ["point", "edge"]),
            pair("51027"),
            pair("510.27", []),
            dict(pair("510.27"), ch="508.27"),
        ]:
            self.assertIsNone(j.consensus(p))

    def scan(self, observed, evidence, hold=False, en=None):
        fields = {
            k: dict(
                value=v,
                text=v or "",
                confidence=0.95,
                source="test",
                box_pt=[[1, 1], [55, 12]],
            )
            for k, v in zip(
                ("opening", "1.amount", "1.balance"), ("100.00", observed, "130.00")
            )
        }
        if hold:
            fields["1.amount"]["withheld"] = ["blur"]
        d = dict(profile="signed", route="ocr", fields=fields, alerts=[])
        with (
            patch.object(j, "cross_read", return_value=en or {}),
            patch.object(j, "read_page", return_value=d),
            patch.object(j, "patch", return_value=np.full((14, 80), 255, np.uint8)),
            patch.object(
                j,
                "evidence",
                side_effect=[
                    [pair("100.00"), evidence, pair("130.00")],
                    [pair("100.00"), evidence, pair("130.00")]
                    if observed != "30.00"
                    else [evidence],
                ],
            ),
        ):
            return j.joint_page(None, None)["fields"]["1.amount"]

    def test_sharpen_gate(self):
        a = np.full((12, 64), 255, np.uint8)
        self.assertIsNone(j.sharpen_crop(a))
        a[:, 15:20] = 0
        self.assertEqual(j.sharpen_crop(a).shape, (24, 128))
        self.assertIsNone(j.sharpen_crop(np.tile(a, (3, 1))))

    def test_sharp_recovery_needs_independent_confirmation(self):
        reading = dict(raw_text="30.00", confidence=0.99, is_ambiguous=False)
        with patch.object(j, "blur_reads", return_value={"1.amount": reading}):
            c = self.scan(None, pair("???"))
            self.assertEqual(c["value"], "30.00")
            self.assertFalse(c["auto_amount"])
            reading["is_ambiguous"] = True
            self.assertIsNone(self.scan(None, pair("???"))["value"])
            reading.update(is_ambiguous=False, raw_text="31.00")
            c = self.scan(None, pair("30.00"))
            self.assertFalse(c["auto_amount"])

    def test_english_cannot_outvote_or_grant_access(self):
        en = {"1.amount": dict(value="30.00", confidence=0.99)}
        result = self.scan(None, pair("???"), en=en)
        self.assertEqual(result["value"], "30.00")
        self.assertFalse(result["auto_amount"])
        en["1.amount"]["value"] = "-30.00"
        self.assertFalse(self.scan(None, pair("30.00"), en=en)["auto_amount"])
        self.assertEqual(j.cross_read(None, {}), {})

    def test_no_residual_insertion(self):
        c = self.scan(None, pair("???"))
        self.assertIsNone(c["value"])
        self.assertFalse(c["auto_amount"])

    def test_repair_has_source(self):
        c = self.scan("300.00", pair("30.00"))
        self.assertEqual(c["value"], "30.00")
        self.assertEqual(c["before_finance"]["value"], "300.00")
        self.assertTrue(c["auto_amount"])

    def test_hold_and_sign_veto(self):
        self.assertFalse(self.scan("30.00", pair("30.00"), True)["auto_amount"])
        self.assertFalse(
            self.scan("30.00", pair("30.00", ["point", "minus"]))["auto_amount"]
        )

    def test_no_signless_ledger(self):
        self.assertFalse(j.checked({"1.opening": {"value": "4.00"}}, "ledger"))

    def test_electronic_and_native_routes(self):
        fields = {
            k: dict(
                value=v,
                text=v,
                confidence=0.99,
                source="ocr",
                box_pt=[[1, 1], [50, 10]],
            )
            for k, v in zip(
                ("1.net", "1.tax", "sum_net", "sum_tax", "gross"),
                ("10.00", "1.00", "10.00", "1.00", "11.00"),
            )
        }
        d = dict(profile="electronic", route="native", fields=fields, alerts=[])
        with (
            patch.object(j, "cross_read", return_value={}),
            patch.object(j, "read_page", return_value=d),
            patch.object(j, "patch", return_value=True) as crop,
            patch.object(
                j, "evidence", return_value=[pair(c["value"]) for c in fields.values()]
            ),
        ):
            self.assertIs(j.joint_page(None, None), d)
            crop.assert_not_called()
            d["route"] = "ocr"
            j.joint_page(None, None)
            self.assertTrue(all(c["auto_amount"] for c in fields.values()))
        fields["gross"]["value"] = "111.00"
        self.assertNotIn("sum_net", j.checked(fields, "vat"))

    def test_document_hold(self):
        page = {
            "profile": "ledger",
            "fields": {"1.debit": {"auto_amount": True, "value": "1.00"}},
            "alerts": ["sum:debit"],
        }
        with patch.object(j, "joint_page", return_value=page):
            j.joint_document(None, [None])
        self.assertFalse(page["fields"]["1.debit"]["auto_amount"])
