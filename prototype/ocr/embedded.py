"""Read labelled controls from document margins, never infer a monthly register from bills."""

import re
import unicodedata
from collections import defaultdict

from cleaning import amount
from src.financial_import import _period_metadata
from src.periods import parse_period
from src.input_errors import InputError


def extract(page, lines, remarks=()):
    kind = page["kind"]
    found = defaultdict(set)
    evidence = page["evidence"].setdefault("printed", {})

    def add(key, value):
        found[key].add(value)

    lines = list(lines)
    for index, raw in enumerate([*lines, *remarks]):
        line = re.sub(r"\s+", "", unicodedata.normalize("NFKC", raw))
        if kind == "invoice":
            for k, label, options in (
                ("red_letter_status", "红字状态", "蓝字|红字|蓝票|红票"),
                ("void_status", "发票状态|作废状态", "正常|未作废|作废|已作废"),
            ):
                for value in re.findall(
                    rf"(?:^|[;。])(?:{label}):({options})(?=[;。]|$)", line
                ):
                    add(k, value)
            if "全月资料覆盖范围须" in line:
                add("coverage_unconfirmed", True)
            if index >= len(lines):
                continue
            # A period control must be explicitly labelled and independent of the ticket totals.
            m = re.fullmatch(
                r"全期(销项|进项)汇总:(\d{4}-\d\d-\d\d)至(\d{4}-\d\d-\d\d);发票份数:(\d{1,6});不含税金额:([-\d,.]+);税额:([-\d,.]+)",
                line,
            )
            if not m and line.startswith(("全期销项汇总:", "全期进项汇总:")):
                page["alerts"].append("printed_conflict")
            if m:
                values = [amount(v, "元")[0] for v in m.groups()[-2:]]
                if all(values):
                    add(
                        "register",
                        (
                            "output" if m[1] == "销项" else "input",
                            m[2],
                            m[3],
                            int(m[4]),
                            *values,
                        ),
                    )
                else:
                    page["alerts"].append("printed_conflict")
        if kind == "balance":
            m = re.fullmatch(r"本期零发生额科目:([0-9,、]+)", line)
            if m:
                add("inactive", tuple(sorted(re.split("[,、]", m[1]))))
            for k, label, options in (
                ("range", "科目范围", "全部科目|全部|部分"),
                ("filter", "隐藏本期零发生额科目|无发生额不显示", "是|否"),
                ("count", "导出科目数", r"\d{1,6}"),
            ):
                for v in re.findall(rf"(?:^|;)(?:{label}):({options})(?=;|$)", line):
                    add(k, v)
        if kind == "declaration":
            for v in re.findall(
                r"(?:纳税人识别号(?:\(统一社会信用代码\))?|统一社会信用代码):([A-Za-z0-9]{8,20})(?![A-Za-z0-9])",
                line,
            ):
                add("tax_no", v.upper())
            m = re.fullmatch(r"纳税人名称:([^();:]{2,100})(?:\(公章\))?", line)
            if m:
                add("company", m[1])
            m = re.search(r"税款所属(?:期|时间):自?([^;]+)", line)
            if m and re.search(r"\d{4}", m[1]):
                try:
                    info = _period_metadata(m[1], "VAT")
                    if info["period_unresolved"] or info["as_of"] or not info["period"]:
                        raise ValueError
                    span = parse_period(info["period"], "VAT")
                    add("period_start", span.start.isoformat())
                    add("period_end", span.end.isoformat())
                except (ValueError, InputError):
                    page["alerts"].append("printed_conflict")
            m = re.fullmatch(r"本期报送表单:([A-Z0-9,、-]+)", line)
            if m:
                add("forms", tuple(sorted(re.split("[,、]", m[1]))))
    for k, values in found.items():
        existing = (
            page["form"].get(k)
            if kind == "declaration"
            else page["fields"].get(k, {}).get("value")
        )
        if len(values) != 1 or (existing and existing not in values):
            page["alerts"].append("printed_conflict")
            continue
        value = next(iter(values))
        evidence[k] = value
        if kind == "declaration" and k != "forms":
            page["form"][k] = value


def capture(pages):
    """Preserve the printed totals and page-level provenance before projection drops total rows."""
    checks = []
    for index, p in enumerate(pages, 1):
        values = p["evidence"].get("printed", {})
        sums = p.get("finance", {}).get("document_sum")
        checks.append(
            {
                "page": index,
                "route": p["route"],
                "printed": values,
                "totals": sums,
                "conflict": "printed_conflict" in p["alerts"],
            }
        )
    return checks
