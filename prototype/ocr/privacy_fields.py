"""One field policy for both plain mappings and model declarations."""

import re
from pathlib import Path
if not __package__:
    import sys
    sys.path.append(str(Path(__file__).resolve().parents[2]))
from src.material_cleaning import CHART, ALIASES
from src.core_dedup import NUMERIC

if __package__:
    from .vat_layouts import LAYOUTS
else:
    from vat_layouts import LAYOUTS

PAIRS = {
    "company_name": "tax_no",
    "company": "tax_no",
    "seller_name": "seller_tax_no",
    "buyer_name": "buyer_tax_no",
}
TYPES = {
    "发票": "invoice_no blue_invoice_no red_invoice_no original_invoice_no",
    "票码": "invoice_code",
    "人员": "person issuer payee reviewer legal_representative contact employee_name",
    "账户": "bank_account account_no bank_account_no",
    "证件": "id_card id_no",
    "电话": "phone mobile",
    "邮箱": "email",
    "地址": "address",
    "合同": "contract_no",
    "订单": "order_no",
    "账簿": "ledger_id",
    "辅助": "auxiliary_code",
    "客户": "customer_code",
    "项目": "project_code",
    "部门": "department_code",
}
KINDS = {field: kind for kind, names in TYPES.items() for field in names.split()}
NUMBERS = NUMERIC | set(
    "amount total_excluding_tax total_including_tax total_tax year_opening ytd_debit ytd_credit quantity unit_price tax_rate ratio conversion_factor invoice_line_no".split()
)
WORDS = set(CHART.values()) | set(ALIASES)
DATES = {"issue_date", "period_start", "period_end", "start_date", "end_date"}
ENUMS = {
    "direction": {"input", "output"},
    "grain": {"invoice", "line"},
    "balance_direction": {"借", "贷", "平"},
    "opening_direction": {"借", "贷", "平"},
    "unit": {"元", "份", "万元", "千元"},
    "source_unit": {"元", "份", "万元", "千元"},
}
ENUMS.update(
    {
        "form_identity": set(LAYOUTS),
        "form_name": {d["title"] for d in LAYOUTS.values()},
        "red_letter_status": {"蓝字", "红字", "蓝票", "红票"},
        "void_status": {"正常", "未作废", "作废", "已作废"},
        "invoice_type": {
            "电子发票(普通发票)",
            "电子发票（普通发票）",
            "电子发票(增值税专用发票)",
            "电子发票（增值税专用发票）",
        },
    }
)
for i, key in enumerate(("item_key", "item_label", "column_scope")):
    ENUMS[key] = {str(c[i]) for d in LAYOUTS.values() for c in d["cells"]}
SECTIONS = ("fields", "invoice", "context", "balance")
ENUMS["material_type"] = {"invoice_detail", "account_balance", "vat_declaration"}


TEXT_FIELDS = {"item_name", "remarks", "account_name", "auxiliary_name", "auxiliary_account", "summary"}
# Rules describe meaning, never arbitrary callbacks or unrestricted passthrough.
RULES = {
    **{k: "company" for k in PAIRS},
    **{k: "tax_id" for k in (*PAIRS.values(), "tax_id")},
    **{k: "financial" for k in NUMBERS},
    **{k: "enum" for k in ENUMS},
    **{k: "date" for k in DATES},
    **{k: "nested" for k in (*SECTIONS, "task", "records", "items", "lines", "sources")},
    "account_code": "code",
    "amount_in_words": "words",
    "invoice_line_no": "line",
    "file_name": "file",
    **dict.fromkeys(TEXT_FIELDS, "free_text"),
    "source": "deny",
    "evidence": "deny",
    "quality": "deny",
}
ALIASES_BY_RULE = {
    "person": "人员",
    "phone": "电话",
    "email": "邮箱",
    "address": "地址",
    "bank_account": "账户",
    "id_card": "证件",
    "invoice_no": "发票",
    "file": "文件",
    "contract_no": "合同",
    "order_no": "订单",
}
PATTERNS = {
    "date": r"[0-9]{4}-[0-9]{2}-[0-9]{2}",
    "line": r"[0-9]{1,6}",
    "code": r"[0-9]{4,10}",
    "words": "[人民币负零壹贰叁肆伍陆柒捌玖拾佰仟万亿圆元角分整正]+",
    "financial": r"[+-]?[0-9]+(?:\.[0-9]+)?%?",
}


def strategy(name, declared):
    default = RULES.get(name, KINDS.get(name))
    if declared is None:
        return default or "deny"
    rule = ALIASES_BY_RULE.get(declared, declared)
    if rule == "deny":
        return rule
    if default and rule != default:
        raise ValueError("Cannot override protected field")
    if rule not in {"nested", "financial", "company", "tax_id", "free_text", *KINDS.values(), "文件"}:
        raise ValueError("Unknown privacy rule")
    return rule


def keep(rule, name, value):
    if rule == "enum":
        return str(value) in ENUMS[name]
    valid = re.fullmatch(PATTERNS[rule], str(value))
    if not valid and rule == "financial":
        raise ValueError("Invalid numeric field")
    return bool(valid)


SIDES = {"ledger", "output", "input", "return", "supplement", "declared", "output_minus_actual_deduction"}
CHECKS = {
    "metric": {"sales", "output_tax", "input_tax", "deduction", "payable"},
    "basis": {"reference", "formula", "confirmed", "unconfirmed"},
    "left": SIDES,
    "right": SIDES,
    "status": {"equal", "different", "insufficient", "not_comparable"},
}
ENUMS.update(CHECKS)
RULES.update(dict.fromkeys(CHECKS, "enum"))
RULES.update(checks="nested", relationships="nested", business="nested")
