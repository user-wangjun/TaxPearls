"""Read-only HTML rendering for retained Excel originals."""

from contextlib import closing
from html import escape

from fastapi.responses import HTMLResponse
from openpyxl.utils import get_column_letter

from src.input_errors import InputError
from src.workbooks import open_workbook

PAGE_ROWS = 30
CELL_CHAR_LIMIT = 512


def _cell_text(value):
    if value is None:
        return ""
    text = str(value)
    if len(text) > CELL_CHAR_LIMIT:
        text = text[:CELL_CHAR_LIMIT] + "…"
    return escape(text)


def _worksheet(book, sheet_index, page, position=""):
    sheets = [sheet for sheet in book.worksheets if sheet.sheet_state == "visible"]
    if not sheets:
        raise ValueError("No visible worksheets")
    import re
    match = re.fullmatch(r"(.+)!([A-Z]{1,3})([1-9][0-9]{0,6})", position)
    if match and match[1] in [s.title for s in sheets]:
        sheet_index = next(i for i,s in enumerate(sheets) if s.title == match[1])
        page = (int(match[3])-1)//PAGE_ROWS + 1
    sheet_index = min(max(0, sheet_index), len(sheets) - 1)
    sheet = sheets[sheet_index]
    page_count = max(1, (sheet.max_row + PAGE_ROWS - 1) // PAGE_ROWS)
    page = min(max(1, page), page_count)
    start = (page - 1) * PAGE_ROWS + 1
    end = min(start + PAGE_ROWS - 1, sheet.max_row)
    options = "".join(
        f'<option value="{index}"{" selected" if index == sheet_index else ""}>{escape(tab.title)}</option>'
        for index, tab in enumerate(sheets)
    )
    columns = "".join(f'<th scope="col">{get_column_letter(i)}</th>' for i in range(1, sheet.max_column + 1))
    rows = []
    for number, row in enumerate(sheet.iter_rows(min_row=start, max_row=end, values_only=True), start):
        cells = "".join(('<td id="target">' if position == f"{sheet.title}!{get_column_letter(i)}{number}" else '<td>')
                        + _cell_text(value) + '</td>' for i,value in enumerate(row,1))
        rows.append(f'<tr><th scope="row">{number}</th>{cells}</tr>')
    controls = [
        f'<a href="?preview=true&amp;sheet={sheet_index}&amp;page={target}">{label}</a>'
        for target, label in ((page - 1, "上一页"), (page + 1, "下一页"))
        if 1 <= target <= page_count
    ]
    return f"""
      <form method="get">
        <input type="hidden" name="preview" value="true">
        <label>工作表 <select name="sheet">{options}</select></label>
        <button type="submit">查看工作表</button>
      </form>
      <nav aria-label="行分页">
        <span>第 {page} / {page_count} 页</span> {" ".join(controls)}
      </nav>
      <div class="grid" role="region" aria-label="{escape(sheet.title)}单元格" tabindex="0">
        <table><thead><tr><th scope="col">行</th>{columns}</tr></thead>
        <tbody>{"".join(rows)}</tbody></table>
      </div>
      <p>公式仅显示文件中已保存的结果。完整格式和较长的单元格内容可下载查看。</p>"""


def workbook_preview(filename, raw, sheet, page, position=""):
    status = 200
    try:
        with closing(open_workbook(raw, read_only=True, data_only=True)) as book:
            content = _worksheet(book, sheet, page, position)
    except (InputError, ValueError):
        status = 422
        content = "<p>无法预览此工作簿，请下载原件后查看。</p>"
    title = escape(filename)
    return HTMLResponse(f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title} · 原件预览</title>
<style>
:root {{ color-scheme: light dark; font: 15px/1.5 system-ui, sans-serif; }}
body {{ max-width: 1450px; margin: auto; padding: 16px; }}
h1 {{ font-size: clamp(18px, 4vw, 24px); overflow-wrap: anywhere; }}
header, form, nav {{ display: flex; flex-wrap: wrap; align-items: center; gap: 12px; margin-block: 12px; }}
header h1 {{ margin: 0; }}
select, button {{ font: inherit; max-width: 100%; padding: 4px 8px; }}
.grid {{ overflow: auto; max-height: 70vh; }}
#target {{ background:#fde68a;color:#422006;outline:2px solid #ca8a04; }}
table {{ border-spacing: 0; }}
th, td {{ min-width: 5ch; padding: 6px 10px; border-block-end: 1px solid GrayText; border-inline-end: 1px solid GrayText; }}
th {{ background: Canvas; position: sticky; }}
thead th {{ inset-block-start: 0; }}
tbody th {{ inset-inline-start: 0; }}
td {{ min-width: 9ch; max-width: 35ch; white-space: pre-wrap; overflow-wrap: anywhere; }}
</style></head><body>
<header><h1>{title}</h1><a href="?preview=false">下载原件</a></header>
<main>{content}</main></body></html>""", status_code=status, headers={
        "Cache-Control": "private, no-store",
        "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'",
        "Referrer-Policy": "no-referrer",
        "X-Content-Type-Options": "nosniff",
    })
