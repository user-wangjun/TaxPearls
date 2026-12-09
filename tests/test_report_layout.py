"""Exercise the actual print layout with the full synthetic audit evidence."""
from pathlib import Path
from decimal import Decimal
import tempfile
import unittest
from unittest.mock import patch

from playwright.sync_api import sync_playwright
from src import engine, render, exercise_generator
from src.models import Company, Dataset, Metric
from src.snapshots import serialize_dataset

ROOT = Path(__file__).resolve().parents[1]


class EvidencePrintLayout(unittest.TestCase):
    def test_confirmed_enterprise_pass_and_unused_inputs_keep_exact_frozen_sources(self):
        reference = {'batch_id': 'constructed-batch', 'analysis_revision': 2, 'confirmation_revision': 3}
        source = '合成原件.pdf [SHA256:' + 'a' * 64 + '] / PDF 第 8 页；本次仅解析原件第 8–8 页/共 97 页'
        detail = '合并资产负债表；本期栏次 期末数；报表时点 2024-12-31（不代表完整期间）；单位 人民币元；原页金额列 x=163.50–230.10'
        # Constructed evidence only, not an actual-original acceptance claim.
        metrics = {key: Metric(key, Decimal(value), source, detail) for key, value in
                   [('资产负债表.资产总额', '150'), ('资产负债表.负债总额', '90'), ('资产负债表.所有者权益', '60')]}
        metrics['现金.期初现金及等价物'] = Metric('现金.期初现金及等价物', Decimal('0'), source, '合成零值原行')
        metrics['现金流量表.经营净额'] = Metric('现金流量表.经营净额', Decimal('-12.34'), source, '合成负数原行')
        metrics['补充指标.未知来源'] = Metric('补充指标.未知来源', Decimal('1'), '', '<script>untrusted()</script>')
        dataset = Dataset(Company('合成企业', 'TEST-REPORT', '服务业', '2024'), [], {}, metrics, sources=['合成原件.pdf'])
        frozen = serialize_dataset(dataset)
        findings = engine.run(engine.load_rules(ROOT / 'rules'), dataset)
        html, _ = render.render_html(dataset, findings, write=False, protect=False, material_reference=reference)
        self.assertIn('附录：已确认输入指标与来源', html)
        self.assertIn('不等于所有指标都已执行检查或原件全部内容已读取', html)
        self.assertNotIn('<script>untrusted()</script>', html)
        self.assertIn('&lt;script&gt;untrusted()&lt;/script&gt;', html)
        self.assertEqual(serialize_dataset(dataset), frozen)
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel='chrome', headless=True)
            try:
                page = browser.new_page()
                page.set_content(html, wait_until='load')
                page.emulate_media(media='print')
                page.wait_for_function("document.fonts.status === 'loaded'")
                passed = page.locator('.confirmed-pass')
                self.assertEqual(passed.count(), sum(f.status == 'pass' for f in findings))
                self.assertIn('PDF 第 8 页', passed.inner_text())
                self.assertIn('本期栏次 期末数', passed.inner_text())
                self.assertIn('R-009', passed.locator('thead').inner_text())
                self.assertEqual(page.locator('.confirmed-pass-card').evaluate_all(
                    'cards => cards.map(c => getComputedStyle(c).breakInside)'), ['auto'])
                self.assertEqual(page.locator('.confirmed-pass-intro').evaluate_all(
                    'intros => intros.map(c => getComputedStyle(c).breakInside)'), ['avoid'])
                self.assertEqual(page.locator('.confirmed-section-lead').evaluate(
                    'p => getComputedStyle(p).breakAfter'), 'avoid')
                self.assertEqual(page.locator('.confirmed-input-heading').evaluate(
                    'h => getComputedStyle(h).breakBefore'), 'page')
                self.assertEqual(passed.locator('tbody tr').evaluate_all(
                    'rows => rows.map(r => getComputedStyle(r).breakInside)'), ['avoid'] * passed.locator('tbody tr').count())
                inputs = page.locator('.confirmed-inputs')
                self.assertEqual(inputs.locator('tbody tr').count(), len(metrics))
                self.assertEqual(inputs.locator('.report-table-tail tr').count(), 2)
                self.assertIn('现金流量表.经营净额', inputs.inner_text())
                self.assertIn('-12.34', inputs.inner_text())
                self.assertIn('未记录原始取数来源，不补造', inputs.inner_text())
                self.assertEqual(inputs.locator('tbody tr').filter(has_text='现金.期初现金及等价物').locator('td').nth(1).inner_text(), '0')
                self.assertNotIn('现金流量表.汇率影响', inputs.inner_text())
                self.assertFalse(inputs.locator('td').evaluate_all('cells => cells.some(c => c.scrollWidth > c.clientWidth + 2)'))
            finally:
                browser.close()
        # Shared teaching/legacy reports do not gain an enterprise-confirmed label.
        legacy, _ = render.render_html(dataset, findings, write=False, protect=False)
        self.assertNotIn('附录：已确认输入指标与来源', legacy)
        self.assertNotIn('class="evidence-table confirmed-pass"', legacy)

    def test_last_page_footer_and_judgment_pagination(self):
        from contextlib import closing
        import pypdfium2

        template = (render.TEMPLATE_DIR / 'report.html').read_text(encoding='utf-8')
        css = template.split('<style>', 1)[1].split('</style>', 1)[0]
        note = '本报告由AI辅助系统生成，风险判定依据规则计算，仅作辅助使用，请自行甄别'
        note_start = '本报告由AI辅助系统'
        note_block = f'<div class="report-generation-note"><span data-report-final-note>{note}</span></div>'

        def pdf_text(fragment, path, **report_settings):
            html = f'<!doctype html><meta charset="utf-8"><style>{css} body{{margin:0}}</style><body>{fragment}</body>'
            render.export_pdf(html, path, **report_settings)
            with pypdfium2.PdfDocument(path) as pdf:
                texts = []
                footers = []
                for page in pdf:
                    text = page.get_textpage()
                    try:
                        texts.append(''.join(text.get_text_bounded().split()))
                        footers.append(''.join(text.get_text_bounded(top=18 * 72 / 25.4).split()))
                    finally:
                        text.close()
                        page.close()
                return texts, footers

        def vertical_bounds(page, marker):
            # Read text and positions through the same PDF text engine.
            with closing(page.get_textpage()) as text, closing(text.search(marker)) as search:
                match = search.get_next()
                self.assertIsNotNone(match, marker)
                self.assertIsNone(search.get_next(), marker)
                start, count = match
                chars = text.get_text_range(start, count)
                boxes = [text.get_charbox(start + index)
                         for index, char in enumerate(chars) if char.strip()]
                # pypdfium2 对混合回退字体的文本返回字体 bbox 而不是字形框：
                # 「第 1 页」里落在其他字体上的「页」上界会比「第」高 8mm。
                # 同一行文本取最小上界/下界才是真实行框，否则正常页脚会被
                # 误判成压住了末页说明。
                return min(box[1] for box in boxes), min(box[3] for box in boxes)

        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            full_page = ('<div style="height:258mm;display:flex;flex-direction:column;justify-content:space-between">'
                         '<div>正文起始</div><div>正文末行</div></div>')
            before, _ = pdf_text(full_page + note_block.replace(' data-report-final-note', ''), folder / 'inline.pdf')
            full_page_pdf = folder / 'reserved-footer.pdf'
            after, footers = pdf_text(full_page + note_block, full_page_pdf)
            self.assertEqual(len(before), 2)
            self.assertEqual(len(after), 1)
            self.assertIn('正文末行', after[0])
            self.assertIn(note, footers[0])
            self.assertIn('第1页/共1页', footers[0])
            with pypdfium2.PdfDocument(full_page_pdf) as pdf, closing(pdf[0]) as page:
                note_bottom, note_top = vertical_bounds(page, note_start)
                body_end_bottom, _ = vertical_bounds(page, '正文末行')
                _, page_number_top = vertical_bounds(page, '第 1 页')
                self.assertGreaterEqual(18 * 72 / 25.4 - note_top, 4 * 72 / 25.4)
                self.assertGreaterEqual(body_end_bottom - note_top, 4 * 72 / 25.4)
                self.assertGreaterEqual(
                    note_bottom - page_number_top, 2 * 72 / 25.4,
                    f'末页说明压到页码：note_bottom={note_bottom:.2f}mm '
                    f'note_top={note_top:.2f}mm page_number_top={page_number_top:.2f}mm '
                    f'body_end_bottom={body_end_bottom:.2f}mm pages={len(after)} '
                    f'page_size_pt={page.get_size()}')

            filler = '<div style="height:247mm">前页正文</div>'
            judgment = ('<section class="report-closing">'
                        '<div style="height:8mm;break-inside:avoid">核查依据测试</div>'
                        '<div style="height:8mm;break-inside:avoid">风险判断测试</div></section>')
            split, _ = pdf_text(filler + judgment.replace(' class="report-closing"', ''), folder / 'split.pdf')
            grouped, footers = pdf_text(filler + judgment + note_block, folder / 'grouped.pdf')
            self.assertEqual(len(split), 2)
            self.assertIn('核查依据测试', split[0])
            self.assertIn('风险判断测试', split[1])
            self.assertEqual(len(grouped), 2)
            self.assertIn('核查依据测试', grouped[-1])
            self.assertIn('风险判断测试', grouped[-1])
            self.assertNotIn(note, footers[0])
            self.assertIn(note, footers[-1])

            custom = folder / 'long-custom-footer.pdf'
            footer_text = ('自定义页脚起点' + '机构页脚内容核查' * 40)[:290] + '页脚末字校验'
            custom_text, _ = pdf_text('<p>短正文</p>' + note_block, custom, footer_text=footer_text)
            self.assertEqual(len(custom_text), 1)
            self.assertIn(footer_text, custom_text[0])
            with pypdfium2.PdfDocument(custom) as pdf, closing(pdf[0]) as page:
                note_bottom, _ = vertical_bounds(page, note_start)
                _, custom_top = vertical_bounds(page, '自定义页脚起点')
                self.assertGreaterEqual(note_bottom - custom_top, 2 * 72 / 25.4)

    def test_no_executable_checks_is_not_clean_and_missing_sources_are_not_invented(self):
        dataset = Dataset(Company('仿真企业', 'TEST-REPORT', '服务业', '2026-01'), [], {}, {}, sources=['仅有不完整底稿.pdf'])
        rules = engine.load_rules(ROOT / 'rules')
        findings = engine.run(rules, dataset)
        html, _ = render.render_html(dataset, findings, write=False)
        self.assertIn('实际完成 0 项', html)
        self.assertIn('本次没有完成可形成判定的检查，不能据此判断是否存在风险', html)
        self.assertNotIn('提供的科目余额表与增值税纳税申报表', html)
        self.assertNotIn('共执行 24 项', html)
        self.assertNotIn('本次审计未发现超出阈值', html)
        self.assertIn('仅有不完整底稿.pdf', html)

    def test_long_threshold_and_source_do_not_collapse_evidence_columns(self):
        rules = engine.load_rules(ROOT / 'rules')
        values = {key: Decimal(str(value)) for key, value in exercise_generator.BASE.items()}
        values.update({'营业收入': Decimal('1280000'), '增值税.一般计税应纳税额': Decimal('10000'),
                       '增值税.应纳税额': Decimal('10000'), '人力.社保参保人数': Decimal('40')})
        dataset = exercise_generator.materialize(values, Company('纯仿真布局测试', 'TEST-LAYOUT',
            '批发和零售业', '2026', '仿真地区', '一般纳税人（仿真）', '商品销售（仿真）'), rules)
        for metric in dataset.metrics.values():
            metric.source += '；纯仿真长证据来源及金额栏次核对说明' * 20
        findings = engine.run(rules, dataset)
        hits = sum(f.hit for f in findings)
        self.assertGreaterEqual(hits, 4)
        self.assertFalse(any(f.status == 'skipped' for f in findings))
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(render, "OUTPUT_DIR", Path(directory)):
                html, _ = render.render_html(dataset, findings)
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(channel="chrome", headless=True)
                try:
                    page = browser.new_page()
                    page.set_content(html, wait_until="load")
                    page.emulate_media(media="print")
                    page.wait_for_function("document.fonts.status === 'loaded'")
                    tables = page.locator(".evidence-table").evaluate_all("""tables => tables.map(table => {
                        const row = table.querySelector('tr:nth-child(2)');
                        const width = table.getBoundingClientRect().width;
                        return {
                            columns: [...row.cells].map(cell => cell.getBoundingClientRect().width / width),
                            overflow: [...table.querySelectorAll('td')].some(cell => cell.scrollWidth > cell.clientWidth + 2)
                        };
                    })""")
                    self.assertEqual(len(tables), hits)
                    for table in tables:
                        self.assertGreater(table["columns"][0], .20)
                        self.assertLess(table["columns"][1], .32)
                        self.assertGreater(table["columns"][2], .44)
                        self.assertFalse(table["overflow"])
                finally:
                    browser.close()


if __name__ == "__main__":
    unittest.main()
