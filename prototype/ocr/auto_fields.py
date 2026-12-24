"""Content-based PDF table discovery. No filename, test labels or upload slot as input."""

import itertools
import re
from time import perf_counter

import cv2
import numpy as np

from amount_tools import canonical, deskew
from amounts import groups
from main import MB, pdf, psutil
from schema import normalize
from schema import page as make_page
from target_fields import HEAD, TABLES, Target, crop

KINDS = {
    "service": "invoice",
    "vat": "invoice",
    "ledger": "balance",
    "split": "balance",
    "signed": "bank",
    "statement": "bank",
}
WORDS = {
    "item": "项目名称 服务项目 项目 品名 货物名称 商品名称 应税服务名称",
    "model": "规格型号 规格",
    "unit": "单位 计量单位",
    "qty": "数量 开票数量",
    "price": "单价 不含税单价",
    "net": "不含税金额 未税金额",
    "rate": "税率 税率/征收率 征收率",
    "tax": "税额 税款 税金",
    "code": "编码 科目编码 科目代码 账号编码 科目编号",
    "name": "科目名称 会计科目 科目",
    "year": "年初余额 年初数",
    "opening": "期初余额 期初数",
    "closing": "期末余额 期末数",
    "debit": "借方发生额 本期借方 借方发生 本月借方 本期借 本期借方发生额",
    "credit": "贷方发生额 本期贷方 贷方发生 本月贷方 本期贷 本期贷方发生额",
    "open_dr": "期初借方 期初借 期初借方余额",
    "open_cr": "期初贷方 期初贷 期初贷方余额",
    "close_dr": "期末借方 期末借 期末借方余额",
    "close_cr": "期末贷方 期末贷 期末贷方余额",
    "cum_dr": "借方累计 累计借方",
    "cum_cr": "贷方累计 累计贷方",
    "date": "记账日期 交易日期 日期 入账日期 发生日期",
    "time": "时间 记账时间 交易时间",
    "amount": "交易金额 发生金额 金额 本次金额",
    "balance": "余额 账户余额 交易余额 交易后余额 可用余额",
    "memo": "交易摘要 摘要 附言 用途 交易说明",
    "other": "对方账号 对手账号 对方账户",
    "party": "对方户名 对方名称 对手名称 对方账户名",
    "income": "收入 收入金额 存入 入账金额",
    "expense": "支出 支出金额 取出 出账金额",
}
LEX = {w: k for k, ws in WORDS.items() for w in ws.split()}
META = {
    "发票号码": "number",
    "票号": "number",
    "开票日期": "date",
    "开具日期": "date",
    "单位": "company",
    "企业名称": "company",
    "期间": "period",
    "会计期间": "period",
    "银行账号": "account",
    "账号": "account",
    "期初余额": "opening",
    "上期余额": "opening",
    "金额合计": "sum_net",
    "合计金额": "sum_net",
    "税额合计": "sum_tax",
    "合计税额": "sum_tax",
    "价税合计": "gross",
}


def clean(text):
    return re.sub(r"[\s:|]", "", canonical(text))


def decode(words):
    cols = []
    for word in map(clean, words):
        if word in ("借/贷", "借贷", "方向", "余额方向"):
            key = "end" if "start" in cols else "start"
        else:
            key = LEX.get(word)
        cols.append(key)
    if "tax" in cols and ("rate" in cols or "item" in cols):
        cols = ["net" if c == "amount" else c for c in cols]
    if None in cols or len(cols) != len(set(cols)):
        return None, cols
    if set(cols) == {"item", "qty", "price", "net", "tax"}:
        return "service", cols
    for profile, template in TABLES.items():
        if set(cols) == set(template[-1].split()):
            return profile, cols
    return None, cols


def bands(a, threshold=170, remove_rules=False):
    h, _w = a.shape
    ink = a < threshold
    ink[:, ink.mean(0) > 0.28] = False
    if remove_rules:
        lines = cv2.morphologyEx(
            ink.astype(np.uint8),
            cv2.MORPH_OPEN,
            np.ones((max(45, h // 9), 1), np.uint8),
        )
        ink[lines > 0] = False
    ink[ink.mean(1) > 0.45] = False
    rows = []
    for y, b in groups(ink.any(1), 3):
        if b - y < 7 or b - y > h * 0.09:
            continue
        spans = groups(ink[y:b].any(0), max(10, int((b - y) * 0.66)))
        if spans:
            rows.append((y, b, spans))
    return rows


def boxes(row):
    y, b, spans = row
    return [(max(0, x - 2), max(0, y - 2), r + 2, b + 2) for x, r in spans]


def scan_header(t, a, rows):
    for i, (y, b, spans) in enumerate(rows):
        if y > 0.55 * a.shape[0]:
            break
        if not 5 <= len(spans) <= 14 or spans[-1][1] - spans[0][0] < 0.55 * a.shape[1]:
            continue
        layer = a
        if np.mean(a[y:b] < 170) < 0.035 and np.mean(a[y:b] < 215) > 0.07:
            layer = cv2.convertScaleAbs(a, alpha=2, beta=-255)
        cuts = [crop(layer, box) for box in boxes(rows[i])]
        if not all(cuts):
            continue
        if len(cuts) == 11:
            quick = [s for s, _ in t.chinese([c[0] for c in cuts], compact=True)]
            fast, cols = decode(quick)
            if fast == "ledger":
                return i, fast, quick, cols
        result = t.chinese([c[0] for c in cuts])
        words = [s for s, q in result]
        profile, cols = decode(words)
        if not profile and 0 < cols.count(None) <= len(cols) // 2:
            # Recheck hard-to-read header glyphs at softer contrast.
            ids = [j for j, c in enumerate(cols) if c is None]
            soft = [cv2.GaussianBlur(cuts[j][0], (0, 0), 1.25) for j in ids]
            for j, (token, q) in zip(ids, t.chinese(soft), strict=True):
                if q >= 0.80 and clean(token) in LEX:
                    words[j] = token
            profile, cols = decode(words)
        if not profile and cols.count(None) in (1, 2) and len(cols) >= 5:
            for idx, c in enumerate(cols):
                if c is None:
                    cut = cuts[idx][0]
                    for pad in (5, 6, 2):
                        val, q = t.chinese(
                            [
                                cv2.copyMakeBorder(
                                    cut,
                                    pad,
                                    pad,
                                    pad,
                                    pad,
                                    cv2.BORDER_CONSTANT,
                                    value=255,
                                )
                            ]
                        )[0]
                        if q >= 0.85 and clean(val) in LEX:
                            words[idx] = val
                            break
                    if clean(words[idx]) in LEX:
                        continue
                    for factor in [1.18, 0.85, 1.4]:
                        val = t.chinese(
                            [
                                cv2.resize(
                                    cut,
                                    None,
                                    fx=factor,
                                    fy=1,
                                    interpolation=cv2.INTER_CUBIC,
                                )
                            ]
                        )[0][0]
                        if clean(val) in LEX:
                            words[idx] = val
                            break
            profile, cols = decode(words)
        if profile or sum(c is not None for c in cols) >= 3:
            return i, profile, words, cols
        # Do not mistake dense body rows for an unlimited series of headers.
        if i >= 3:
            break
    return None, None, [], []


def rect(a, profile, k):
    w, h = TABLES[profile][:2]
    for name, x, y, r, b in HEAD[profile]:
        if k == name:
            return (
                round(a.shape[1] * x / w),
                round(a.shape[0] * y / h),
                round(a.shape[1] * r / w),
                round(a.shape[0] * b / h),
            )


def discover(t, a):
    sample = a[::3, ::3]
    faint = np.count_nonzero(sample < 145) < 0.29 * np.count_nonzero(sample < 215)
    for threshold in (215, 170) if faint else (170, 215):
        rows = bands(a, threshold)
        i, profile, words, cols = scan_header(t, a, rows)
        if profile or not rows:
            break
    if not profile and rows:
        # Short vertical dividers can fuse a gridded header and its detail rows.
        for threshold in (170, 215):
            alternate = bands(a, threshold, True)
            if alternate == rows:
                continue
            j, match, tokens, keys = scan_header(t, a, alternate)
            if match:
                rows, i, profile, words, cols = alternate, j, match, tokens, keys
                break
    info = {"header": words, "columns": cols, "issues": []}
    if not profile:
        return None, [], info
    y, b, spans = rows[i]
    h, w = a.shape
    info["header_px"] = boxes(rows[i])
    zones = []
    # Identify adjacent label/value pairs in sparse rows outside the body.
    if profile in ("vat", "ledger"):
        # Legacy multi-block forms have separate, non-tabular address panels.
        for k, *_ in HEAD[profile]:
            zones.append((k, rect(a, profile, k)))
    else:
        pairs = []
        for j in (i - 1, len(rows) - 1):
            if j < 0 or j >= len(rows) or j == i:
                continue
            sub = boxes(rows[j])
            if len(sub) not in (4, 6) or (j > i and profile != "service"):
                continue
            pairs.extend(zip(sub[::2], sub[1::2]))
        labels = [crop(a, p[0]) for p in pairs]
        if labels and all(labels):
            for (s, q), (_, v) in zip(
                t.chinese([c[0] for c in labels]), pairs, strict=True
            ):
                name = META.get(clean(s))
                if name:
                    if any(k == name for k, _ in zones):
                        info["issues"].append("duplicate_label")
                    zones.append((name, v))
    if profile == "service" and "rate" not in cols:
        info["issues"].append("missing_rate_column")
        for row in rows[i + 1 :]:
            sub = boxes(row)
            if len(sub) == 3 and row[2][0][0] < 0.2 * w and row[2][1][0] > 0.45 * w:
                zones.extend([("sum_net", sub[1]), ("sum_tax", sub[2])])
            if (
                len(sub) == 2
                and row[2][0][0] < 0.2 * w
                and row[2][1][0] > 0.4 * w
                and any(k == "sum_net" for k, _ in zones)
            ):
                zones.append(("gross", sub[1]))
                break
    left = [x for x, r in spans]
    centers = [(x + r) / 2 for x, r in spans]
    # Dense accounting forms center headers; borderless exports generally left-align.
    centered = profile in ("ledger", "vat") or (
        profile == "split" and i >= 2 and len(rows[i - 1][2]) == 3
    )
    edges = (
        [0]
        + (
            [round((x + y) / 2) for x, y in itertools.pairwise(centers)]
            if centered
            else [x - max(6, (b - y) // 3) for x in left[1:]]
        )
        + [w]
    )
    last = b
    n = 0
    for row in rows[i + 1 :]:
        if n >= 80:
            info["issues"].append("row_limit")
            break
        top, bot, parts = row
        if top - last > max((b - y) * 4, h * 0.084) or len(parts) < 3:
            break
        if profile in ("vat", "service") and len(parts) < len(cols) - 1:
            break
        if profile == "service" and any(
            top <= v[1] + 3 <= bot for k, v in zones if k == "gross"
        ):
            break
        if len(parts) == len(cols):
            n += 1
            for k, box in zip(cols, boxes(row), strict=True):
                zones.append((f"{n}.{k}", box))
            last = bot
            continue
        elif centered and len(parts) < len(cols):
            n += 1
            mapped = [
                int(np.argmin(np.abs(np.array(centers) - (x + r) / 2)))
                for x, r in parts
            ]
            if len(set(mapped)) < len(parts):
                info["issues"].append("ambiguous_column")
            for idx, box in zip(mapped, boxes(row), strict=True):
                zones.append((f"{n}.{cols[idx]}", box))
            last = bot
            continue
        else:
            limits = edges
        n += 1
        for k, l, r in zip(cols, limits[:-1], limits[1:], strict=True):
            zones.append((f"{n}.{k}", (l, max(0, top - 3), r, bot + 3)))
        last = bot
    if any(
        len(s) >= len(cols) - 1
        for t0, b0, s in rows[i + 1 + n :]
        if t0 > last and not any(t0 <= v[1] + 3 <= b0 for k, v in zones if k == "gross")
    ):
        info["issues"].append("unmapped_rows")
    info["row_count"] = n
    return profile, zones, info


class Automatic(Target):
    def detect(self, p):
        t = perf_counter()
        if psutil.virtual_memory().available < 900 * MB:
            raise MemoryError("Low available memory")
        if p.rect.is_empty or p.rect.is_infinite:
            raise ValueError("Empty page")
        scale = min(2.5, 2200 / max(p.rect.width, p.rect.height))
        pix = p.get_pixmap(matrix=pdf.Matrix(scale, scale), colorspace=pdf.csGRAY)
        a = np.frombuffer(pix.samples_mv, np.uint8).reshape(pix.height, pix.width)
        # Faint scans lose decimal points and minus signs at the crop threshold.
        edges = np.abs(np.diff(a[::5].astype(np.int16), axis=1))
        edges = edges[edges > 10]
        sharpen = bool(edges.size > 100 and np.percentile(edges, 95) < 42)
        original = a
        if sharpen:
            a = cv2.addWeighted(a, 3.0, cv2.GaussianBlur(a, (0, 0), 2.0), -2.0, 0)
        profile, zones, evidence = discover(self, a)
        if sharpen and not profile and evidence["header"]:
            fallback, other, info = discover(self, original)
            if fallback:
                profile, zones, evidence = fallback, other, info
                evidence["issues"].append("verify_header")
        inverse = None
        if not profile and min(a.shape) > 64:
            rotated, angle, inverse = deskew(a)
            if inverse is not None:
                a = rotated
                profile, zones, evidence = discover(self, a)
                evidence["correction_deg"] = angle
                evidence["inverse_px"] = inverse.tolist()
                evidence["issues"].append("verify_deskew")
        evidence["sharpen"] = sharpen
        if not profile:
            return make_page(
                kind="unknown",
                route="abstain",
                fields={},
                alerts=["unsupported_header"],
                evidence=evidence,
                seconds=perf_counter() - t,
            )
        result = self.from_boxes(a, scale, profile, zones, t)
        if inverse is not None:
            for item in result["fields"].values():
                points = np.array([item["box_pt"]], dtype=float) * scale
                item["box_pt"] = (
                    (cv2.transform(points, inverse)[0] / scale).round(3).tolist()
                )
        result["kind"] = KINDS[profile]
        result["evidence"] = evidence
        result["alerts"].extend(evidence["issues"])
        result["seconds"] = round(perf_counter() - t, 6)
        return normalize(result)
