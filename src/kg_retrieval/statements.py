"""Read reviewed monthly statements only when the printed scope and columns agree."""
from calendar import monthrange
from datetime import date
from decimal import Decimal
import re


# Worksheet, row label column and value column. Never substitute a prior-year
# comparator, a year-to-date amount, or an empty cell for a monthly amount.
_FIELDS = {
    "资产负债表": {
        "资产总计": (0, 1, "资产负债表.资产总额"),
        "负债合计": (3, 4, "资产负债表.负债总额"),
        "所有者权益合计": (3, 4, "资产负债表.所有者权益"),
        "未分配利润": (3, 4, "权益.期末未分配利润"),
        "存货": (0, 1, "存货.期末余额"),
    },
    "利润表": {
        "营业收入": (0, 2, "利润表.营业收入"),
        "销售费用": (0, 2, "利润表.销售费用"),
        "财务费用": (0, 2, "利润表.财务费用"),
        "管理费用": (0, 2, "利润表.管理费用"),
        "营业成本": (0, 2, "利润表.营业成本"),
        "利润总额": (0, 2, "利润表.利润总额"),
        "净利润": (0, 2, "利润表.净利润"),
        "所得税费用": (0, 2, "利润表.所得税费用"),
    },
    "现金流量表": {
        "经营活动产生的现金流量净额": (0, 1, "现金流量表.经营净额"),
        "投资活动产生的现金流量净额": (0, 1, "现金流量表.投资净额"),
        "筹资活动产生的现金流量净额": (0, 1, "现金流量表.筹资净额"),
        "汇率变动对现金的影响": (0, 1, "现金流量表.汇率影响"),
        "期初现金及现金等价物余额": (0, 1, "现金.期初现金及等价物"),
        "期末现金及现金等价物余额": (0, 1, "现金.期末现金及等价物"),
    },
}


def _matches(sheet, rows, company, end):
    title, scope, headings = (rows.get(i, []) for i in (1, 3, 4))
    if not title or title[0] != sheet or not scope or scope[0] != "编制单位:" + company:
        return False
    month = f"{end.year}年{end.month}月"
    if "单位:元" not in scope:
        return False
    if sheet == "资产负债表":
        return (len(scope) > 2 and scope[2] == month + f"{end.day}日"
                and headings[:6] == ["资产", "期末余额", "期初余额", "负债及所有者权益", "期末余额", "期初余额"])
    expected = ["项目", "", "本期金额"] if sheet == "利润表" else ["项目", "本期金额"]
    return len(scope) > 1 and scope[1] == month and headings[:len(expected)] == expected


def reviewed_amounts(payload):
    task = payload["task"]
    if not all(task.get(k) for k in ("company_name", "start_date", "end_date")):
        return {}
    try:
        end = date.fromisoformat(task["end_date"])
    except (ValueError, TypeError):
        return {}
    if end.day != monthrange(end.year, end.month)[1] or task["start_date"] != end.replace(day=1).isoformat():
        return {}
    result = {}
    for doc in payload.get("documents", []):
        if (doc.get("material_type") != "supporting_material" or not doc.get("source_reviewed")
                or doc.get("issues") or payload.get("source_options", {}).get(doc["id"], {}).get("excluded")
                or not doc.get("name", "").lower().endswith((".xlsx", ".xls"))):
            continue
        sheets = {}
        for line in doc.get("excerpts", []):
            sheet, _, pos = line["source_position"].rpartition("!")
            match = re.fullmatch(r"第([0-9]{1,5})行", pos)
            if sheet not in _FIELDS or not match or line.get("origin") != "source_text":
                continue
            cells = [c.strip().replace("：", ":") for c in line["text"].split("\t")]
            n = int(match[1])
            if n <= 4:
                cells = ["".join(c.split()) for c in cells]
            sheets.setdefault(sheet, {})[n] = cells
        for sheet, rows in sheets.items():
            if not _matches(sheet, rows, "".join(task["company_name"].split()), end):
                continue
            for n, cells in rows.items():
                if n <= 4:
                    continue
                for label, (key, col, name) in _FIELDS[sheet].items():
                    if len(cells) <= key:
                        continue
                    text = re.sub(r"^(?:[一二三四五六七八九十]+、|减:|加:)", "", cells[key])
                    text = re.sub(r"[(（](?:净)?亏损以[“\"]-['”\"]填列[)）]$", "", text)
                    if text != label:
                        continue
                    fields = [(col, name)]
                    if name == "存货.期末余额":
                        fields.append((2, "存货.期初余额"))
                    elif name == "权益.期末未分配利润":
                        fields.append((5, "权益.期初未分配利润"))
                    for col, name in fields:
                        raw = cells[col] if len(cells) > col else ""
                        # Two possible sources require manual reconciliation, even if they agree.
                        if name in result or not re.fullmatch(r"-?[0-9]{1,18}(?:\.[0-9]{1,2})?", raw):
                            result[name] = None
                            continue
                        result[name] = {"state": "known", "value": str(Decimal(raw)), "unit": "元",
                                        "source_record_ids": ["file:" + doc["id"]],
                                        "calculation": f"{sheet}!{chr(65 + col)}{n} {label}（元）"}
    return {k: v for k, v in result.items() if v}
