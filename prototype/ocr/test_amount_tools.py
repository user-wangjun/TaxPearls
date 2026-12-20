"""Geometry and signed amount regression tests. No model required."""

import unittest

from amount_tools import deskew, restore, values


def box(text, x, y=0, w=10):
    pts = [[x, y], [x + w, y], [x + w, y + 10], [x, y + 10]]
    return {"text": text, "box_pt": pts, "box_px": pts, "confidence": 0.97}


class AmountTest(unittest.TestCase):
    def test_restore(self):
        import cv2
        import numpy as np

        image = np.full((500, 700), 255, dtype=np.uint8)
        image[90:430:25, 100:600] = 0
        mat = cv2.getRotationMatrix2D((350, 250), 3, 1)
        scan = cv2.warpAffine(image, mat, (700, 500), borderValue=255)
        fixed, angle, inverse = deskew(scan)
        self.assertAlmostEqual(angle, -3, delta=0.12)
        y, x = np.where(fixed < 100)
        self.assertLess(abs(x.min() + x.max() - fixed.shape[1]), 4)
        pts = [
            (x.min(), y.min()),
            (x.max(), y.min()),
            (x.max(), y.max()),
            (x.min(), y.max()),
        ]
        lines = [{"box_px": pts}]
        restore(lines, inverse, 2, 700, 500)
        expected = mat @ np.array([100, 90, 1])
        np.testing.assert_allclose(lines[0]["box_px"][0], expected, atol=2)
        np.testing.assert_allclose(lines[0]["box_pt"][0], expected / 2, atol=1)
        self.assertEqual(deskew(image)[1], 0)

    def test_sign(self):
        for text in ["(35.50)", "（￥35.50）", "−35.50", "( 35.50 )"]:
            self.assertEqual(values([box(text, 0)])[0]["amount"], "-35.50")
        self.assertEqual(values([box("（小写）￥35.50", 0)])[0]["amount"], "35.50")

    def test_join(self):
        for items, expected in [
            (["48,", "000.", "00"], "48,000.00"),
            (["(", "3,", "120.", "00", ")"], "-3,120.00"),
            (["-", "12.", "34"], "-12.34"),
            (["1.2", "3"], "1.23"),
        ]:
            lines = [box(t, i * 11) for i, t in enumerate(items)]
            got = values(lines[::-1])
            self.assertEqual([x["amount"] for x in got], [expected])
            self.assertEqual(got[0]["fragments"], items)
            self.assertEqual(got[0]["box_pt"][2], lines[-1]["box_pt"][2])

    def test_separation(self):
        self.assertEqual(values([box("12.", 0), box("00", 11, 12)]), [])
        self.assertEqual(values([box("12.", 0), box("00", 30)]), [])
        self.assertEqual(
            [x["amount"] for x in values([box("12.00", 0), box("13.00", 11)])],
            ["12.00", "13.00"],
        )


if __name__ == "__main__":
    unittest.main()
