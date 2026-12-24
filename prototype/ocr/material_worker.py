"""Serial resident CPU worker. PDF bytes and results travel only through pipes."""

import contextlib
import json
import sys
import struct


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
            value(fields, k) and value(fields, k) == value(other["fields"], k) for k in totals
        ):
            for key in ("number", "date", "buyer", "buyer_id", "seller", "seller_id"):
                if key in other["fields"]:
                    fields[key] = other["fields"][key]
            if fields.get("number", {}).get("value"):
                data["alerts"] = [a for a in data["alerts"] if a != "amounts_only"]
                data["alerts"].append("verify_header")
    return data


def process(target, raw, number):
    from main import pdf

    try:
        with pdf.open(stream=raw, filetype="pdf") as doc:
            if not 1 <= number <= len(doc):
                raise ValueError("invalid page")
            page = doc[number - 1]
            if not 0 < max(page.rect.width, page.rect.height) <= 2400:
                raise ValueError("oversized page")
            return json.dumps(read_material(target, page), ensure_ascii=False, allow_nan=False).encode()
    finally:
        # Retain model sessions only, never image keys or text from the previous page.
        target.crop_cache.clear()
        if hasattr(target, "english"):
            target.english.crop_cache.clear()
        pdf.TOOLS.store_shrink(100)


def main():
    output = sys.stdout.buffer
    with contextlib.redirect_stdout(sys.stderr):
        from main import Reader
        from auto_fields import Automatic
        import cv2

        cv2.setNumThreads(1)
        target = Automatic(Reader())
        source = sys.stdin.buffer
        while header := source.read(8):
            size, number = struct.unpack("!II", header)
            if not 0 < size <= 100 * 1024 * 1024:
                return
            raw = source.read(size)
            if len(raw) != size:
                return
            result = process(target, raw, number)
            del raw
            output.write(result + b"\n")
            output.flush()
            del result


if __name__ == "__main__":
    main()
