"""Synthetic fixtures for the two crop benchmarks (Windows test fonts)."""

import random, re
from pathlib import Path
import pymupdf as fitz
from functools import lru_cache
import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

TEST = "cambria.ttc tahoma.ttf verdana.ttf cour.ttf".split()


@lru_cache(None)
def font(name, size):
    return ImageFont.truetype("C:/Windows/Fonts/" + name, size)


def sample(r, fonts):
    n = r.randint(1, 9)
    whole = r.randint(10 ** (n - 1), 10**n - 1)
    if r.random() < 0.45:
        unit = 10 ** r.randint(1, min(5, n))
        whole = whole // unit * unit
    s = format(whole, r.choice([",d", ",d", "d"]))
    s += "." + r.choice(["00", f"{r.randrange(100):02d}", f"{r.randrange(100):02d}"])
    s = r.choice(["{}", "{}", "{}", "-{}", "({})"]).format(s)
    f = font(r.choice(fonts), r.randint(26, 46))
    x, y, w, h = f.getbbox(s)
    im = Image.new("L", (w - x + 24, h - y + 24), 255)
    ImageDraw.Draw(im).text((12 - x, 12 - y), s, font=f, fill=0)
    scale = r.choice([9, 10, 11, 12, 14, 17, 21, 25]) / (h - y)
    a = cv2.resize(
        np.asarray(im),
        None,
        fx=scale * r.uniform(0.86, 1.13),
        fy=scale,
        interpolation=cv2.INTER_AREA,
    )
    if r.random() < 0.8:
        a = cv2.GaussianBlur(a, (3, 3), r.uniform(0.35, 0.8))
    return a, s


def table_batch(r, count, dpi=None):
    # Reuse only the font resource of the synthetic ledger, never its data.
    import pymupdf as pdf

    source = next((Path(__file__).resolve().parents[2] / "samples/合成测试数据").glob("01*.pdf"))
    with pdf.open(source) as doc:
        page = doc[0]
        name = next(f[4] for f in page.get_fonts() if f[3] == "STSong-Light")
        stream = doc.get_new_xref()
        doc.update_object(stream, "<<>>")
        commands = []
        amounts = []
        for i in range(count):
            n = r.randint(1, 8)
            v = r.randint(10 ** (n - 1), 10**n - 1)
            if r.random() < 0.55:
                unit = 10 ** r.randint(1, min(n, 5))
                v = v // unit * unit
            s = format(v, r.choice([",d", ",d", "d"])) + "." + r.choice(["00", f"{r.randrange(100):02d}"])
            s = r.choice(["{}", "{}", "{}", "-{}", "({})"]).format(s)
            x = 10 + i % 5 * 110 + r.random()
            y = 20 + i // 5 * 21 + r.random()
            size = r.uniform(7.1, 9.5)
            commands.append(f"BT /{name} {size:.2f} Tf {x:.2f} {y:.2f} Td <{s.encode('utf-16-be').hex()}> Tj ET")
            amounts.append(s)
        doc.update_stream(stream, "\n".join(commands).encode())
        page.set_contents(stream)
        dl = page.get_displaylist()
        words = page.get_text("words")
        assert [w[4] for w in words] == amounts
        for w in words:
            z = (dpi or r.choice([90, 95, 100, 105, 110, 120, 135, 160])) / 72
            pm = dl.get_pixmap(
                matrix=pdf.Matrix(z, z),
                clip=pdf.Rect(w[:4]) + (-1, -0.5, 1, 0.5),
                colorspace=pdf.csGRAY,
                alpha=False,
            )
            a = np.frombuffer(pm.samples, np.uint8).reshape(pm.height, pm.width)
            yield cv2.GaussianBlur(a, (3, 3), r.uniform(0.4, 0.8)), w[4]


def business(keys, dpi):
    for key in keys:
        with fitz.open(next((Path(__file__).resolve().parents[2] / "samples/合成测试数据").glob(key + "*.pdf"))) as doc:
            for page in doc:
                for w in page.get_text("words"):
                    if re.fullmatch(r"[0-9,]+\.[0-9]{2}", w[4]):
                        pm = page.get_pixmap(
                            dpi=dpi,
                            clip=fitz.Rect(w[:4]) + (-1, -0.5, 1, 0.5),
                            colorspace=fitz.csGRAY,
                        )
                        a = np.frombuffer(pm.samples, np.uint8).reshape(pm.height, pm.width)
                        if dpi == 100:
                            a = cv2.GaussianBlur(a, (3, 3), 0.65)
                        yield a, w[4]


def cases():
    for dpi in [180, 100]:
        for keys in [["01"], ["03", "04"]]:
            yield f"{keys[0]}_{dpi}", list(business(keys, dpi))
    r = random.Random(741868)
    yield (
        "new_ledger",
        [item for _ in range(50) for item in table_batch(r, 40, dpi=100)],
    )
    yield "heldout_fonts", [sample(r, TEST) for _ in range(2000)]
