"""Generate synthetic image-only test pages and separate labels for scoring."""

import json
import random
import sys
from pathlib import Path

import cv2
import numpy as np
import pymupdf as pdf

from main import native_lines

root = Path("field_samples")
unseen = "--unseen" in sys.argv
target = root / "unseen" if unseen else root
rng = random.Random(841685 if unseen else 410792)
cv2.setNumThreads(1)


holdout = "--holdout" in sys.argv
shuffle = "--shuffle" in sys.argv or holdout
if shuffle:
    target = root / ("holdout" if holdout else "shuffled")
    rng = random.Random(237717 if holdout else 819634)
alt = dict(
    zip(
        [
            "服务项目",
            "数量",
            "不含税金额",
            "税率",
            "科目编码",
            "科目名称",
            "本期借方",
            "本期贷方",
            "记账日期",
            "时间",
            "交易金额",
            "余额",
            "交易摘要",
            "对方账号",
            "交易日期",
            "对方户名",
            "摘要",
            "支出",
            "收入",
            "账户余额",
            "发票号码",
            "开票日期",
            "期间",
            "银行账号",
            "期初余额",
        ],
        [
            "品名",
            "开票数量",
            "未税金额",
            "征收率",
            "科目代码",
            "会计科目",
            "借方发生额",
            "贷方发生额",
            "入账日期",
            "交易时间",
            "发生金额",
            "交易余额",
            "用途",
            "对手账号",
            "日期",
            "对方名称",
            "附言",
            "出账金额",
            "入账金额",
            "余额",
            "票号",
            "开具日期",
            "会计期间",
            "账号",
            "上期余额",
        ],
        strict=True,
    )
)


def cash(n):
    return f"{n / 100:,.2f}"


def make(kind):
    out = pdf.open()
    refs = []
    for j in range(
        18
        if unseen and kind == "vat"
        else 4
        if kind == "vat"
        else 2
        if kind == "ledger"
        else 3
    ):
        truth = {}
        if kind in ("vat", "ledger"):
            n = "01" if kind == "ledger" else "03" if j < 2 else "04"
            if unseen:
                n = "03" if j < 10 else "04"
            doc = pdf.open(root / f"src{n}.pdf")
            pg = doc[(j + 2 if j < 10 else j - 8) if unseen else j % 2]
            lines = [l["text"] for l in native_lines(pg, 1)[0]]
            if kind == "vat":
                for k, i in zip(
                    [
                        "number",
                        "date",
                        "buyer",
                        "buyer_id",
                        "seller",
                        "seller_id",
                        "sum_net",
                        "sum_tax",
                        "gross",
                        "issuer",
                    ],
                    [4, 5, 16, 18, 19, 21, 48, 49, 52, 58],
                    strict=True,
                ):
                    truth[k] = lines[i].split("：")[-1].replace("（小写）", "")
                for i in range(2):
                    for c, key in enumerate(
                        ["item", "model", "unit", "qty", "price", "net", "rate", "tax"]
                    ):
                        truth[f"{i + 1}.{key}"] = lines[30 + i * 8 + c]
            else:
                truth["company"], truth["tax_id"] = [
                    s.split("：")[-1] for s in lines[1].split("    ")
                ]
                truth["period"] = lines[2].split("：")[1].split("    ")[0]
                for i in range(15):
                    for c, key in enumerate(
                        [
                            "code",
                            "name",
                            "start",
                            "year",
                            "opening",
                            "debit",
                            "credit",
                            "cum_dr",
                            "cum_cr",
                            "end",
                            "closing",
                        ]
                    ):
                        truth[f"{i + 1}.{key}"] = lines[15 + i * 11 + c]
                if j:
                    for c, key in enumerate(
                        ["code", "debit", "credit", "cum_dr", "cum_cr"]
                    ):
                        truth["16." + key] = lines[180 + c]
        else:
            doc = pdf.open()
            pg = doc.new_page(width=840, height=530)

            xs = (
                [34, 228, 322, 447, 591, 700]
                if kind == "service"
                else [30, 105, 238, 337, 435, 535, 632, 728]
                if kind == "split"
                else [32, 153, 241, 361, 476, 620]
                if kind == "signed"
                else [32, 152, 310, 450, 565, 675]
            )

            if shuffle:
                perm = {
                    "service": [0, 4, 2, 5, 1, 3],
                    "split": [0, 1, 3, 2, 5, 4, 7, 6],
                    "signed": [0, 1, 3, 2, 4, 5],
                    "statement": [0, 1, 2, 4, 3, 5],
                }[kind]
                if holdout:
                    perm = {
                        "service": [0, 2, 3, 4, 5, 1],
                        "split": [0, 1, 4, 5, 6, 7, 2, 3],
                        "signed": [0, 1, 4, 2, 3, 5],
                        "statement": [0, 2, 1, 5, 3, 4],
                    }[kind]
                xs = [xs[k] + (j * 4 - 3) for k in perm]
                if j == 1:
                    xs[-1], xs[-2] = xs[-2], xs[-1]

            def put(x, y, s, size=11, pg=pg, j=j):
                if shuffle:
                    s = alt.get(s, s)
                    y += (-12 + j * 2) if holdout else 8 + j * 3
                pg.insert_text(
                    (x, y),
                    s,
                    fontname="helv" if s.isascii() else "china-s",
                    fontsize=size,
                )

            def cell(x, y, key, value, truth=truth):
                put(x, y, value)
                truth[key] = value

            def row(i, names, values, xs=xs):
                for x, key, value in zip(xs, names.split(), values, strict=True):
                    if value:
                        cell(x, 165 + 32 * i, f"{i + 1}.{key}", value)

            def head(title, titles, xs=xs, pg=pg):
                put(285, 42, title + "（合成测试）", 17)
                for x, t in zip(xs, titles.split(), strict=True):
                    put(x, 130, t)
                for y in (95, 125) if holdout else (110, 140):
                    if shuffle and not holdout:
                        continue
                    pg.draw_line((22, y), (815, y), width=0.6)

            if kind == "service":
                head("电子普通发票", "服务项目 数量 单价 不含税金额 税率 税额")
                put(34, 83, "发票号码")
                cell(115, 83, "number", f"00{rng.randrange(10**16, 10**17)}")
                put(415, 83, "开票日期")
                cell(510, 83, "date", f"2026-05-{j + 12}")
                net = tax = 0
                for i in range(3 + j):
                    qty = -(i + 1) if j == 2 else i + 1
                    price = rng.randint(12500, 490500)
                    amount = price * qty
                    rate = [6, 9, 13][i % 3]
                    vat = round(amount * rate / 100)
                    net += amount
                    tax += vat
                    row(
                        i,
                        "item qty price net rate tax",
                        [
                            [
                                "技术咨询",
                                "设备维护",
                                "软件开发",
                                "系统集成",
                                "技术服务",
                            ][i],
                            str(qty),
                            cash(price),
                            cash(amount),
                            str(rate) + "%",
                            cash(vat),
                        ],
                    )
                for x, key, s, t in zip(
                    [34, 321, 590],
                    ["sum_net", "sum_tax", "gross"],
                    [net, tax, net + tax],
                    ["金额合计", "税额合计", "价税合计"],
                    strict=True,
                ):
                    put(x, 380, t)
                    cell(x + 80, 380, key, cash(s))
            elif kind == "split":
                head(
                    "科目余额表",
                    "科目编码 科目名称 期初借方 期初贷方 本期借方 本期贷方 期末借方 期末贷方",
                )
                put(34, 83, "单位")
                cell(
                    115,
                    83,
                    "company",
                    ["模拟商贸企业", "模拟软件企业", "模拟材料企业"][j],
                )
                put(415, 83, "期间")
                cell(510, 83, "period", f"2026-0{j + 1}")
                for i in range(7 + j):
                    a = rng.randrange(10000, 1200000) * (-1 if i % 2 else 1)
                    b = rng.randrange(500, 230000)
                    c = rng.randrange(100, 270000)
                    d = a + b - c
                    row(
                        i,
                        "code name open_dr open_cr debit credit close_dr close_cr",
                        [
                            f"{1010 + i:06}",
                            [
                                "银行存款",
                                "应付账款",
                                "应收账款",
                                "预收账款",
                                "原材料",
                                "其他应付款",
                                "库存商品",
                                "短期借款",
                                "固定资产",
                            ][i],
                            cash(a) if a >= 0 else "",
                            cash(-a) if a < 0 else "",
                            cash(b),
                            cash(c),
                            cash(d) if d >= 0 else "",
                            cash(-d) if d < 0 else "",
                        ],
                    )
            else:
                signed = kind == "signed"
                head(
                    "账户交易明细" if signed else "银行对账单",
                    "记账日期 时间 交易金额 余额 交易摘要 对方账号"
                    if signed
                    else "交易日期 对方户名 摘要 支出 收入 账户余额",
                )
                put(34, 83, "银行账号")
                cell(115, 83, "account", "00" + str(rng.randrange(10**14, 10**15)))
                put(415, 83, "期初余额")
                bal = rng.randint(9600000, 25000000)
                cell(510, 83, "opening", cash(bal))
                for i in range(7 + j):
                    delta = rng.randrange(101, 960000) * (-1 if (i + j) % 3 else 1)
                    bal += delta
                    day = f"2026-0{j + 1}-{i + 10}"
                    memo = ["货款", "服务费", "转账", "手续费"][i % 4]
                    if signed:
                        row(
                            i,
                            "date time amount balance memo other",
                            [
                                day,
                                f"{9 + i:02}:{rng.randrange(60):02}:00",
                                cash(delta),
                                cash(bal),
                                memo,
                                "00" + str(rng.randrange(10**12, 10**13)),
                            ],
                        )
                    else:
                        row(
                            i,
                            "date party memo expense income balance",
                            [
                                day,
                                ["测试甲公司", "模拟乙公司", "示例丙公司"][i % 3],
                                memo,
                                cash(-delta) if delta < 0 else "",
                                cash(delta) if delta >= 0 else "",
                                cash(bal),
                            ],
                        )
        scale = [2.5, 2, 2.25, 2][j % 4]
        pix = pg.get_pixmap(matrix=pdf.Matrix(scale, scale), colorspace=pdf.csGRAY)
        img = np.frombuffer(pix.samples, np.uint8).reshape(pix.height, pix.width)
        img = cv2.GaussianBlur(img, (0, 0), [0.35, 0.65, 0.85, 0.55][j % 4])
        data = cv2.imencode(".jpg", img, [1, 90])[1].tobytes()
        page = out.new_page(width=pg.rect.width, height=pg.rect.height)
        page.insert_image(page.rect, stream=data, keep_proportion=False)
        refs.append(truth)
        doc.close()
    out.save(target / (kind + ".pdf"))
    (target / (kind + ".json")).write_text(
        json.dumps(refs, ensure_ascii=False, indent=2), encoding="utf8"
    )


if __name__ == "__main__":
    for k in ["vat", "ledger", "service", "split", "signed", "statement"]:
        if shuffle and k in ("vat", "ledger"):
            continue
        if unseen and k == "ledger":
            continue
        if k in ("vat", "ledger"):
            required = ["01"] if k == "ledger" else ["03", "04"]
            if not all((root / f"src{n}.pdf").exists() for n in required):
                print(f"Skipping optional {k} source fixtures")
                continue
        target.mkdir(parents=True, exist_ok=True)
        make(k)
