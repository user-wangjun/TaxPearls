"""审计报告渲染。

流程：Finding 列表 → 视图模型 → Jinja2 渲染 HTML → Playwright 驱动本机 Chrome 导出 A4 PDF。

排版要点（中文正式报告规范）：
    - 正文宋体 10.5pt / 行距 1.75 / 首行缩进 2em / 两端对齐
    - 标题黑体，与正文形成字重与字形对比
    - 表格数字使用等宽数字（tabular-nums），金额右对齐便于纵向比对
    - 风险卡片 break-inside: avoid，避免跨页断裂
    - 页眉页脚由 Chromium 打印模板提供，含页码「第 X 页 / 共 Y 页」
"""
from __future__ import annotations

import hashlib
import os
from html import escape
from datetime import datetime
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape

from . import __version__
from .models import (
    SEVERITY_LABEL,
    STATUS_LABEL,
    Dataset,
    Finding,
)

ROOT = Path(__file__).resolve().parent.parent
TEMPLATE_DIR = ROOT / "templates"
OUTPUT_DIR = ROOT / "output"

SEVERITY_CSS = {"高风险": "high", "中风险": "medium", "低风险": "low"}


def make_report_no(company_name: str, when: datetime) -> str:
    """报告编号：TP-日期-指纹，同一企业同日生成结果稳定。"""
    digest = hashlib.sha1(company_name.encode("utf-8")).hexdigest()[:4].upper()
    return f"TP-{when:%Y%m%d}-{digest}"


def _evidence_dict(f: Finding) -> list[dict]:
    return [
        {
            "label": e.label,
            "value": e.value,
            "source": e.source,
            "emphasis": e.emphasis,
        }
        for e in f.evidence
    ]


def _finding_dict(f: Finding) -> dict:
    sev_label = SEVERITY_LABEL.get(f.rule.severity, f.rule.severity)
    return {
        "id": f.rule.id,
        "name": f.rule.name,
        "category": f.rule.category,
        "tax_type": f.rule.tax_type,
        "severity": SEVERITY_CSS.get(sev_label, "low"),
        "severity_label": sev_label,
        "status": f.status,
        "status_label": STATUS_LABEL.get(f.status, f.status),
        "conclusion": f.conclusion,
        "calculation": f.calculation,
        "threshold_desc": f.threshold_desc,
        "description": f.rule.description,
        "scope": f.rule.scope,
        "threshold_basis": f.rule.threshold_basis,
        "references": f.rule.references,
        "version": f.rule.version,
        "effective_from": f.rule.effective_from,
        "effective_to": f.rule.effective_to,
        "evidence": _evidence_dict(f),
        "legal_basis": f.rule.legal_basis,
        "suggestion": f.rule.suggestion,
        "skip_reason": f.skip_reason,
    }


def material_sources(dataset: Dataset) -> list[str]:
    """Use captured material names; never invent missing legacy provenance."""
    if dataset.sources is not None:
        return list(dict.fromkeys(dataset.sources)) or ["未记录材料来源"]
    sources = []
    if dataset.accounts:
        sources.append("已保存的科目余额记录")
    if dataset.declarations:
        sources.append("已保存的申报记录")
    if dataset.metrics:
        sources.append("已保存的指标及取数证据")
    if dataset.related_graph is not None:
        sources.append("已保存的关联主体、关系及交易证据")
    return sources + ["历史记录未保存完整材料清单；具体来源见证据卡"]


def build_view_model(dataset: Dataset, findings: list[Finding]) -> dict:
    vm_findings = [_finding_dict(f) for f in findings]
    hit = [f for f in vm_findings if f["status"] == "hit"]
    passed = [f for f in vm_findings if f["status"] == "pass"]
    skipped = [f for f in vm_findings if f["status"] == "skipped"]

    return {
        "company": dataset.company,
        "policy_assessment": dataset.policy_assessment,
        "findings": vm_findings,
        "hit_findings": hit,
        "pass_findings": passed,
        "skipped_findings": skipped,
        "sources": material_sources(dataset),
        # Frozen accepted values, including unused/derived metrics. This is
        # not proof that every item was executed or independently verified.
        "input_metrics": [{"name": name, "value": str(metric.value),
                           "source": metric.source or "未记录原始取数来源，不补造。",
                           "detail": metric.detail}
                          for name, metric in sorted(dataset.metrics.items())],
        "summary": {
            "total": len(vm_findings),
            "hit": len(hit),
            "pass": len(passed),
            "skipped": len(skipped),
            "high": sum(1 for f in hit if f["severity"] == "high"),
            "medium": sum(1 for f in hit if f["severity"] == "medium"),
            "low": sum(1 for f in hit if f["severity"] == "low"),
        },
        "engine_version": __version__,
    }


def render_html(
    dataset: Dataset,
    findings: list[Finding],
    when: datetime | None = None,
    write: bool = True,
    org_name: str = "税海拾珠",
    report_title: str = "税务风险审计报告",
    footer_text: str = "",
    logo_data_uri: str = "",
    ai_narrative: dict | None = None,
    template_source: str | None = None,
    protect: bool = True,
    material_reference: dict | None = None,
) -> tuple[str, Path | None]:
    """渲染报告 HTML。write=True 时落盘供浏览器预览（CLI 路径），
    write=False 仅返回 HTML 字符串（Web 路径：产物按需生成，不覆盖已有预览）。
    org_name / report_title / logo_data_uri 来自机构设置，缺省用平台默认抬头。"""
    when = when or datetime.now()
    env = Environment(
        loader=FileSystemLoader(str(TEMPLATE_DIR)),
        autoescape=select_autoescape(["html"]),
        trim_blocks=True,
        lstrip_blocks=True,
    )
    tpl = env.from_string(template_source) if template_source is not None else env.get_template("report.html")

    vm = build_view_model(dataset, findings)
    vm["report_no"] = make_report_no(dataset.company.name, when)
    vm["generated_date"] = f"{when:%Y年%m月%d日}"
    vm["generated_at"] = f"{when:%Y-%m-%d %H:%M:%S}"
    vm["org_name"] = org_name
    vm["report_title"] = report_title
    vm["footer_text"] = footer_text
    vm["logo_data_uri"] = logo_data_uri
    vm["ai_narrative"] = ai_narrative
    vm['material_reference'] = material_reference

    html = tpl.render(**vm)
    if protect:
        from .report_protection import protect_html
        html, _ = protect_html(html,dataset.company.name,when.date().isoformat(),vm["report_no"])

    if not write:
        return html, None

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    html_path = OUTPUT_DIR / "report.html"
    html_path.write_text(html, encoding="utf-8")
    return html, html_path


def _header_template(verification_id: str = "") -> str:
    """Use the reserved print header for reports with a header marker."""
    if not verification_id:
        return '<div style="height:0"></div>'
    note=("登录工作台核对原件；标识/水印可复制，不是第三方签名，不能阻止转发。"
          if verification_id.startswith("TPV-") else "本地文件未登记服务器原件；不是服务器来源认证。")
    return ('<div style="width:100%;padding:0 20mm;font-size:7pt;color:#63758b;'
            'font-family:Microsoft YaHei,sans-serif;">'
            f'追溯标识 {escape(verification_id)}<br>{note}</div>')


def _footer_template(
    report_no: str,
    footer_text: str = "",
    report_title: str = "税务风险审计报告",
    page_number: int = 1,
    page_count: int = 1,
) -> str:
    """Footer block stamped onto every page. Page numbers are rendered here
    instead of Chromium's running footer, whose vertical position shifts with
    fallback font metrics across environments."""
    # ⚠️ 页码文本必须显式 font-size，且 footer_text 必须转义，防止注入页脚
    safe_footer = escape(" ".join(footer_text.split()))
    suffix = f"　{safe_footer}" if safe_footer else ""
    # 页码不参与流式宽度：用 flex 时，右栏 nowrap 文本在字体回退环境里会被
    # 量得过宽，把左栏（min-width:0 + overflow-wrap:anywhere）挤到一两个
    # 字符宽，整块逐字断行成十来行，页脚高度从 1 行涨到 30mm，页码于是
    # 顶进末页说明。改成绝对定位后左栏独占固定版心，右侧再宽也不挤压它。
    return (
        '<div style="box-sizing:border-box;width:210mm;padding:0 65mm 0 20mm;position:relative;'
        'font-size:8pt;line-height:1.3;color:#8A94A6;'
        "font-family:'Microsoft YaHei','PingFang SC',sans-serif;\">"
        f'<span style="overflow-wrap:anywhere">税海拾珠 · {escape(report_title)}　{escape(report_no)}{suffix}</span>'
        f'<span style="position:absolute;right:20mm;bottom:0;white-space:nowrap">第 {page_number} 页 / 共 {page_count} 页</span>'
        "</div>"
    )


def _footer_height_mm(page, footer: str) -> float:
    # page.pdf() 按 print 媒体排版，而 getBoundingClientRect 默认量的是 screen
    # 媒体；字体需要回退时才看得出差别（Linux runner 上没有微软雅黑）。
    # 测量与渲染必须同媒体，否则页脚高度差一行，页码就被顶进末页说明。
    page.emulate_media(media="print")
    page.set_content('<!doctype html><meta charset="utf-8"><body style="width:210mm;margin:0">' + footer)
    # 与盖章渲染同样等待字体就绪，避免用回退字体的行盒量出偏小的高度
    page.wait_for_function("document.fonts.status === 'loaded'", timeout=15_000)
    # 读一次布局再量，逼浏览器用最终字体完成一次排版
    page.evaluate("document.body.offsetHeight")
    height = page.locator("body > div").evaluate("footer => footer.getBoundingClientRect().height")
    return height * 25.4 / 96


# 末页生成说明的排版节奏：说明块距版心底线 NOTE_BODY_GAP_MM，其下再留 2mm
# 与页脚块（贴页面底边）隔开；说明页至少 NOTE_MIN_HEIGHT_MM 高，避免裁掉行。
NOTE_BODY_GAP_MM = 4.5
NOTE_MIN_HEIGHT_MM = 6
NOTE_WIDTH_MM = 170
NOTE_STYLE = (
    'body{margin:0;width:170mm;color:#6B7280;'
    'font:8.5pt/1.4 "Noto Sans SC","Microsoft YaHei","PingFang SC",sans-serif}'
)


def _note_height_mm(page, note: str) -> float:
    """量说明块在盖章宽度下的实际高度。

    必须在 170mm 版心宽下测量：盖章页若按浏览器视口宽排版，文字不换行，
    量出的高度偏小，最终 170mm 页面里换行后就会裁行并压到页脚。
    """
    page.emulate_media(media="print")
    page.set_content(
        f'<!doctype html><meta charset="utf-8"><style>{NOTE_STYLE}</style>'
        f"<body>{escape(note)}</body>",
        wait_until="load",
    )
    page.wait_for_function("document.fonts.status === 'loaded'", timeout=15_000)
    page.evaluate("document.body.offsetHeight")
    height = page.locator("body").evaluate("el => el.getBoundingClientRect().height")
    return height * 25.4 / 96


def _bottom_margin_mm(footer_mm: float, note_mm: float) -> int:
    """Keep the final-page note clear of both the body area and the stamped footer."""
    from math import ceil

    # 版心底线 = 页脚块 + 说明页 + 版心与说明的间隔 + 与页脚之间保留的 2mm。
    return max(18, ceil(footer_mm + note_mm + NOTE_BODY_GAP_MM + 2))


def _stamp_footer_and_note(
    stamp_page,
    pdf_bytes: bytes,
    output: Path,
    report_no: str,
    footer_text: str,
    report_title: str,
    note: str,
    bottom_margin: int,
    footer_mm: float,
    note_mm: float,
) -> None:
    """Stamp the running footer on every page and the generation note on the
    last page, at positions we control instead of Chromium's margin boxes."""
    from contextlib import closing
    from pypdfium2 import PdfDocument, PdfMatrix

    points_per_mm = 72 / 25.4
    # The stamp page gets extra headroom and is shifted DOWN so its overflow
    # region lands below the report page edge; the text at the stamp top stays
    # fully on-page even if the rendered block is taller than any measurement.
    footer_slack_mm = 8
    footer_bytes = None

    with PdfDocument(pdf_bytes) as report:
        page_count = len(report)
        if footer_mm > 0:
            wrappers = "".join(
                f'<div style="break-after:page">{_footer_template(report_no, footer_text, report_title, index + 1, page_count)}</div>'
                if index < page_count - 1
                else f"<div>{_footer_template(report_no, footer_text, report_title, index + 1, page_count)}</div>"
                for index in range(page_count)
            )
            stamp_page.emulate_media(media="print")
            stamp_page.set_content(
                '<!doctype html><meta charset="utf-8"><style>body{margin:0;width:210mm}</style>'
                f"<body>{wrappers}</body>",
                wait_until="load",
            )
            stamp_page.wait_for_function("document.fonts.status === 'loaded'", timeout=15_000)
            # 在同一份排版里现场量首个页脚块的实际高度，再定盖章页高，
            # 保证「测量」与「渲染」出自同一个布局，不会因字体状态差异被裁尾行。
            stamp_page.evaluate("document.body.offsetHeight")
            rendered_mm = stamp_page.locator("body > div").first.evaluate(
                "footer => footer.getBoundingClientRect().height"
            ) * 25.4 / 96
            stamp_height_mm = max(rendered_mm, footer_mm) + footer_slack_mm
            footer_bytes = stamp_page.pdf(width="210mm", height=f"{stamp_height_mm:.2f}mm")

        note_bytes = None
        note_bottom = bottom_margin
        if note:
            stamp_page.set_content(
                f'<!doctype html><meta charset="utf-8"><style>{NOTE_STYLE}</style>'
                f"<body>{escape(note)}</body>",
                wait_until="load",
            )
            stamp_page.wait_for_function("document.fonts.status === 'loaded'", timeout=15_000)
            note_bytes = stamp_page.pdf(width=f"{NOTE_WIDTH_MM}mm", height=f"{note_mm:.2f}mm")
            note_bottom = bottom_margin - note_mm - NOTE_BODY_GAP_MM

        footer_doc = PdfDocument(footer_bytes) if footer_bytes else None
        note_doc = PdfDocument(note_bytes) if note_bytes else None
        if footer_doc is not None and len(footer_doc) != page_count:
            raise RuntimeError(
                f"页脚盖章页数不匹配：报告 {page_count} 页，页脚 {len(footer_doc)} 页。"
            )
        try:
            for index, target_page in enumerate(report):
                with closing(target_page) as target:
                    if footer_doc is not None:
                        with closing(footer_doc.page_as_xobject(index, report)) as form:
                            stamp = form.as_pageobject()
                            # 缓冲区压到报告页底边之外，文字仍完整落在页内
                            stamp.transform(PdfMatrix().translate(0, -footer_slack_mm * points_per_mm))
                            target.insert_obj(stamp)
                    if note_doc is not None and index == page_count - 1:
                        with closing(note_doc.page_as_xobject(0, report)) as form:
                            stamp = form.as_pageobject()
                            stamp.transform(PdfMatrix().translate(20 * points_per_mm, note_bottom * points_per_mm))
                            target.insert_obj(stamp)
                    target.gen_content()
            report.save(output)
        finally:
            if footer_doc is not None:
                footer_doc.close()
            if note_doc is not None:
                note_doc.close()


def export_pdf(
    html: str,
    out_path: str | Path,
    report_no: str = "",
    footer_text: str = "",
    report_title: str = "税务风险审计报告",
) -> Path:
    """Use installed Chrome locally or bundled Chromium in the deployment image."""
    from playwright.sync_api import sync_playwright
    from .report_protection import verification_id_from_html

    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as p:
        try:
            browser_kind = os.getenv("TAXPEARLS_PDF_BROWSER", "chrome" if os.name == "nt" else "chromium")
            if browser_kind not in {"chrome", "chromium"}:
                raise ValueError("TAXPEARLS_PDF_BROWSER 仅支持 chrome / chromium")
            browser = p.chromium.launch(**({"channel": "chrome"} if browser_kind == "chrome" else {}), headless=True)
        except Exception as e:  # noqa: BLE001
            raise RuntimeError(
                "未能启动报告浏览器。Chrome 模式需安装 Google Chrome；"
                f"Chromium 模式需执行 python -m playwright install chromium。原始错误：{e}"
            ) from e

        try:
            page = browser.new_page()
            page.set_content(html, wait_until="load")
            page.emulate_media(media="print")
            final_note = page.evaluate("""() => {
                const note = document.querySelector("[data-report-final-note]");
                if (!note) return "";
                note.closest(".report-generation-note").hidden = true;
                return note.textContent.trim();
            }""")
            stamp_page = browser.new_page()
            stamp_page.emulate_media(media="print")
            footer_mm = _footer_height_mm(stamp_page, _footer_template(report_no, footer_text, report_title))
            note_mm = 0.0
            if final_note:
                from math import ceil

                note_mm = max(NOTE_MIN_HEIGHT_MM, ceil(_note_height_mm(stamp_page, final_note)) + 1)
            bottom_margin = _bottom_margin_mm(footer_mm, note_mm)
            # 等待字体加载完成，避免中文回退或字重错乱
            page.wait_for_function("document.fonts.status === 'loaded'", timeout=15_000)
            settings = dict(
                format="A4",
                print_background=True,
                display_header_footer=True,
                header_template=_header_template(verification_id_from_html(html)),
                footer_template='<div style="height:0"></div>',
                margin={"top": "18mm", "bottom": f"{bottom_margin}mm", "left": "20mm", "right": "20mm"},
            )
            _stamp_footer_and_note(
                stamp_page,
                page.pdf(**settings),
                out_path,
                report_no,
                footer_text,
                report_title,
                final_note,
                bottom_margin,
                footer_mm,
                note_mm,
            )
        finally:
            browser.close()

    return out_path


def build(
    dataset: Dataset,
    findings: list[Finding],
    pdf_name: str | None = None,
    when: datetime | None = None,
) -> tuple[Path, Path]:
    """一站式：渲染 HTML 并导出 PDF。返回 (html_path, pdf_path)。"""
    when = when or datetime.now()
    html, html_path = render_html(dataset, findings, when)

    report_no = make_report_no(dataset.company.name, when)
    if pdf_name is None:
        short = dataset.company.name.replace("（仿真样例）", "")[:12]
        pdf_name = f"税务风险审计报告-{short}-{when:%Y%m%d}.pdf"

    pdf_path = export_pdf(
        html,
        OUTPUT_DIR / pdf_name,
        report_no=report_no,
    )
    return html_path, pdf_path
