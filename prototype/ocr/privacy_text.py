"""Closed vocabulary for local evidence excerpts. Never pass through unmatched text."""

from collections import defaultdict
import re
import unicodedata

if __package__:
    from .privacy_fields import WORDS, TEXT_FIELDS
else:
    from privacy_fields import WORDS, TEXT_FIELDS
from src.material_security import detect

# Whole business terms only. Keep qualifiers (especially negatives) attached.
TERMS = WORDS | set(
    """
未分配利润 职工薪酬 租赁费 折旧费 办公费 差旅费 业务招待费 研发费用 其他应收款
其他应付款 预付账款 预收账款 财务费用 应付职工薪酬 运输费 会议费 广告费
生产生活服务 信息技术服务 软件开发服务 技术服务费 技术服务 信息服务费 信息服务
软件服务 软件开发 软件维护 系统维护 咨询服务 咨询费 现代服务 商务辅助服务
会议服务 会展服务 设计服务 广告服务 市场推广服务 建筑服务 运输服务 货物运输服务
办公用品 电子设备 计算机设备 仓储服务 餐饮服务 住宿服务 住宿费 运费
模拟商品 货物甲 货物乙 服务费 货款 材料款 加工费 工程款 预付款 尾款 定金
结算款 保证金 押金 退款 退货 折扣 折让 红冲 作废 部分退款 预收款 分期付款 货物运输 建筑安装服务 冲销 冲红 红字发票 蓝字发票
未开票 已开票 未付款 已付款 未收款 已收款 尚未验收 未验收 已验收
未抵扣 已抵扣 不得抵扣 未确认 已确认 本期抵扣 免税 不含税 含税 税率
进项税额转出 不征税 差额征税 不予抵扣 不可抵扣 未支付 已支付 未结算 已结算 不适用 暂不确认 采购 销售 支付 收到 提供 开具 结算 代收 代付
项目名称 合同编号 订单编号 合同 订单 客户 供应商 项目 部门 员工 联系人
根据 按照 年度 本期 上期 本月 上月 分期 非 并非 不属于 不含 不得 取消 尚未 未 不 无
""".split()
)
SEPARATORS = set("*-/—_·,.;:()【】、")
NUMBER = re.compile(r"[+-]?(?:[0-9]{1,3}(?:,[0-9]{3}){1,3}|[0-9]{1,12})(?:\.[0-9]{1,8})?(?:万元|元|%)")
# A registered business name may contain a product category. Do not infer a
# transaction from such a category when there is no structured party match.
ORG_TAIL = re.compile(r"[\u4e00-\u9fff()]{0,14}?(?:公司|事务所|合伙企业|合作社|研究院|大学)")
CUES = {"收到", "提供", "支付", "根据", "按照", "客户", "供应商", "联系人", "开具"}
HIDDEN = "〔已隐去〕"
BLOCKED = "〔待复核〕"
MAX_LENGTH = 4096


def normalize(text):
    return "".join(
        c for c in unicodedata.normalize("NFKC", text) if not c.isspace() and unicodedata.category(c) != "Cf"
    )


class Excerpts:
    """Index structured aliases once, then match the longest phrase at each offset."""

    def __init__(self, values, *, public=False):
        self.public = public
        matches = defaultdict(set)
        for ref, variants in values.items():
            for raw in [ref] if public else variants:
                name = normalize(str(raw)).upper()
                if 2 <= len(name) <= MAX_LENGTH:
                    matches[name].add(ref)
        self.index = {}
        for word in TERMS:
            self._add(word, word)
        for name, refs in matches.items():
            self._add(name, next(iter(refs)) if not public and len(refs) == 1 else HIDDEN)

    def _add(self, word, replacement):
        node = self.index
        for c in word:
            node = node.setdefault(c, {})
        node[None] = replacement

    def render(self, value):
        if not isinstance(value, str) or len(value) > MAX_LENGTH:
            return BLOCKED, set()
        text = normalize(value)
        if detect(value) or detect(text):
            return BLOCKED, set()
        text = text.upper()
        chunks = []
        refs = set()
        i = 0
        while i < len(text):
            node = self.index
            j = i
            result = None
            while j < len(text) and text[j] in node:
                node = node[text[j]]
                j += 1
                if None in node:
                    result, end = node[None], j
            if result is not None:
                if (
                    result in TERMS
                    and result not in CUES
                    and result not in WORDS
                    and (org := ORG_TAIL.match(text, end))
                ):
                    result, end = HIDDEN, org.end()
                if result not in TERMS and result != HIDDEN:
                    refs.add(result)
                i = end
            elif (m := NUMBER.match(text, i)) and (not i or text[i - 1] not in "0123456789."):
                result = HIDDEN if self.public else m.group()
                i = m.end()
            else:
                result = text[i] if text[i] in SEPARATORS else HIDDEN
                i += 1
            if result != HIDDEN or not chunks or chunks[-1] != HIDDEN:
                chunks.append(result)
        return "".join(chunks) or HIDDEN, refs


def business_rows(rows, values):
    """Only explicit, recognizable excerpts. Remove identifiers and figures from this request."""
    if not isinstance(rows, list):
        raise ValueError("Expected business rows")
    result = []
    scrub = Excerpts(values, public=True)
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Expected business fields")
        out = {}
        for field in TEXT_FIELDS.intersection(row):
            text = row[field]
            if not isinstance(text, str) or text == BLOCKED:
                raise ValueError("Review text first")
            text, _ = scrub.render(text)
            if any(len(term) > 1 and term in text for term in TERMS):
                out[field] = text
        if not out:
            raise ValueError("No confirmed business terms")
        result.append(out)
    return result
