"""Single-page CPU worker. PDF bytes and results travel only through pipes."""

import contextlib
import json
import sys


def read_material(target, page):
    from joint_amounts import joint_page
    from money_format import money

    data = joint_page(target, page)
    if data.get("profile") == "electronic_amounts" and data["route"] == "ocr":
        # The fast totals detector can recognise the amounts on a different invoice layout.
        other = target.detect(page)
        fields = data["fields"]
        totals = ("sum_net", "sum_tax", "gross")

        def value(cells, k):
            return money(cells.get(k, {}).get("value") or "")

        if other["kind"] == "invoice" and all(
            value(fields, k) and value(fields, k) == value(other["fields"], k)
            for k in totals
        ):
            for key in ("number", "date", "buyer", "buyer_id", "seller", "seller_id"):
                if key in other["fields"]:
                    fields[key] = other["fields"][key]
            if fields.get("number", {}).get("value"):
                data["alerts"] = [a for a in data["alerts"] if a != "amounts_only"]
                data["alerts"].append("verify_header")
    return data


def main():
    with contextlib.redirect_stdout(sys.stderr):
        from main import engine, pdf
        from auto_fields import Automatic
        import cv2

        cv2.setNumThreads(1)
        with (
            engine() as reader,
            pdf.open(stream=sys.stdin.buffer.read(), filetype="pdf") as doc,
        ):
            page = doc[int(sys.argv[1]) - 1]
            if not 0 < max(page.rect.width, page.rect.height) <= 2400:
                raise ValueError("oversized page")
            data = read_material(Automatic(reader), page)
    sys.stdout.buffer.write(
        json.dumps(data, ensure_ascii=False, allow_nan=False).encode()
    )


if __name__ == "__main__":
    main()
