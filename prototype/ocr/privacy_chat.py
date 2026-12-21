"""One bounded dialogue. Only masked messages ever reach the injected test transport."""

import re
import secrets

if __package__:
    from .privacy_text import TERMS, normalize, MAX_LENGTH
else:
    from privacy_text import TERMS, normalize, MAX_LENGTH
from src.core_dedup import canonical
from src.material_security import detect
from src.kg_retrieval.outbound import sensitive_reasons

# References are validated against this conversation, not the whole task.
REF = re.compile(r"[\u4e00-\u9fff]{2,4}-[a-f0-9]{12}-[0-9]{4,}")
TAG = re.compile(r"【([^【】]+)】")
PRIVATE = re.compile(r"[\w.+-]*[A-Za-z0-9._+-]@[A-Za-z0-9.-]+|[A-Za-z0-9][A-Za-z0-9._+-]*", re.ASCII)
NUMBER = re.compile(r"[0-9]{1,4}(?:个月|年|月|日|天|张|次|季度)")
NEW = re.compile(r"[\u4e00-\u9fffA-Z0-9()]{2,40}?(?:股份有限公司|有限责任公司|有限公司)")
SELF = {"我司", "我们公司", "我们企业", "本公司", "本企业", "我公司", "我们这家公司", "我们"}
FOLLOW = {
    "这家公司": "企业",
    "该公司": "企业",
    "这家": "企业",
    "这家企业": "企业",
    "对方": "企业",
    "这家供应商": "供应商",
    "该供应商": "供应商",
    "这个客户": "客户",
    "这家客户": "客户",
    "这张发票": "发票",
    "那张发票": "发票",
    "上一张发票": "发票",
    "这张票": "发票",
    "该发票": "发票",
    "它": "企业",
}
WORDS = (
    TERMS
    | set(
        """
请 请问 帮我 帮 看 看看 查 查一下 帮忙 分析 一下 一下子 解释 判断 核实 核对
为什么 怎么 如何 什么 哪些 有哪些 怎么办 多少 是否 有没有 能不能 可不可以 需要 应该 可以 能
如果 是不是 还有 再 继续 之前 以前 历史 最近 这个月 本季度 今年 去年 上个月 上季度 期间
能否 能够 可能性 这里 上一条 上一个 第二个 第一个 具体 详细 简单 说明 涉及 判断 有关 影响 现在 目前 后续 其他 类似 同样 一样 相关 情况 问题 异常 原因 建议 风险 税务风险 财税风险
金额 比例 万元 元 % 税负率 纳税 销项税额 进项税额 进销项 余额表 科目 纳税申报表 申报表 全部 总共 合计 开具了 咨询服务费 费 发票 票 票据 增值税 专票 普票 进项 销项 所得税 企业所得税 抵扣 入账 扣除 税前扣除
政策 适用 优惠 申报 收入 成本 费用 销售额 开票 交易 业务 交易记录 流水 采购 合同 发票抬头 比较 对比 哪些地方 该怎么办 这两家 两家 他们的 有什么 为什么 会不会 多少笔 之前的
材料 资料 补充 证明 凭证 单据 证据 存在 可能 虚开 虚开发票 核查 关注 重点 注意
签订 签 签了 准备 合作 支付 付了 开 开了 收到 购买 出售 笔 数量 符合 要求
这个 那个 那种 这些 那些 这张 这笔 这类 这种 这次 这么 多 这么多 一 二 三 四 五 六 七 八 九 十 个月
个 月 年 日 张 次 销售方 购买方 名称 税号 发票号 发票号码 开票人 电话 手机号 邮箱 账号
我 你 他 她 他们 从 对 给 跟 和 与 向 由 在 为 是 有 也 还 都 会 要 的 了 吗 呢 吧 那 又 该
并 及 或 以及 所以 因为 比如 对应 核算 不一致 差异 处理 一致 哪家 谁 哪张 哪个
""".split()
    )
    | set("，。！？、；：,.!?;:()“”‘’")
)
LITERALS = sorted(SELF | FOLLOW.keys() | WORDS, key=len, reverse=True)


def _safe(text):
    if not isinstance(text, str) or not text or len(text) > MAX_LENGTH or detect(text) or detect(normalize(text)):
        raise ValueError("文本过长、为空或需要安全复核")


class Dialogue:
    def __init__(self, view, values):
        self.own = view.get("task", {}).get("company_name")
        if not self.own or self.own not in values or any(view["conflicts"].values()):
            raise ValueError("请先核对当前企业主体")
        self.values = values
        self.roles = {"供应商": set(), "客户": set()}
        for record in view["records"]:
            f = record.get("fields", {})
            buyer, seller = f.get("buyer_name"), f.get("seller_name")
            if buyer and seller:
                if buyer == self.own:
                    self.roles["供应商"].add(seller)
                if seller == self.own:
                    self.roles["客户"].add(buyer)
        self.history = []
        self.focus = {}
        self.names = {}
        for ref, variants in values.items():
            if not ref.startswith(("企业-", "发票-", "人员-")):
                continue
            for v in variants:
                name = normalize(str(v)).upper()
                if len(name) >= 2:
                    self.names.setdefault(name, set()).add(ref)
        self.ordered = {}
        for name in sorted(self.names, key=len, reverse=True):
            self.ordered.setdefault(name[0], []).append(name)
        self.pending = {}

    def _follow(self, role):
        choices = self.focus.get("发票" if role == "发票" else "企业", set())
        if role in self.roles:
            choices = choices & self.roles[role]
        if len(choices) != 1:
            raise ValueError("指代不明确，请指定" + role)
        return next(iter(choices))

    def _question(self, text, pending):
        _safe(text)
        original = normalize(text)
        text = original.upper()
        if not text or "【" in text or "】" in text or REF.search(text.lower()):
            raise ValueError("请使用原始名称提问")
        chunks = []
        i = 0
        while i < len(text):
            ref = None
            name = next((n for n in self.ordered.get(text[i], ()) if text.startswith(n, i)), None)
            word = next((w for w in LITERALS if text.startswith(w, i)), None)
            if name and not (name.isdigit() and i + len(name) < len(text) and text[i + len(name)].isdigit()):
                matches = self.names[name]
                if len(matches) != 1:
                    raise ValueError("名称对应多个主体，请先核实")
                ref = next(iter(matches))
                i += len(name)
            elif word:
                if word in SELF:
                    chunks.append("本企业")
                    ref = self.own
                elif word in FOLLOW:
                    chunks.append(word)
                    ref = self._follow(FOLLOW[word])
                else:
                    chunks.append(word)
                i += len(word)
            elif m := NEW.match(text, i):
                # A new name is not a verified counterparty. Never bind it to an existing tax ID.
                ref = pending.setdefault(original[i : m.end()], "待核企业-" + secrets.token_hex(6) + "-0001")
                i = m.end()
            elif m := NUMBER.match(text, i):
                chunks.append(m.group())
                i = m.end()
            elif m := PRIVATE.match(text, i):
                chunks.append("〔已隐去〕")
                i = m.end()
            else:
                raise ValueError("含未识别的名称或表述，请核对后再提问")
            if ref:
                chunks.append("【" + ref + "】")
        masked = "".join(chunks)
        if not masked.replace("〔已隐去〕", "").strip("?!.,"):
            raise ValueError("请提供可分析的问题")
        return masked

    def _replayable(self, part):
        text = normalize(part)
        upper = text.upper()
        i = 0
        while i < len(text):
            if any(upper.startswith(n, i) for n in self.ordered.get(upper[i], ())):
                return False
            word = next((w for w in LITERALS if text.startswith(w, i)), None)
            if not word:
                return False
            i += len(word)
        return True

    def ask(self, question, transport):
        pending = self.pending.copy()
        masked = self._question(question, pending)
        values = {**self.values, **{ref: [name] for name, ref in pending.items()}}
        messages = self.history + [{"role": "user", "content": masked}]
        if sensitive_reasons(messages):
            raise ValueError("问答内容需要复核")
        allowed = set(TAG.findall(canonical(messages)))
        reply = transport(canonical({"messages": messages}))
        _safe(reply)
        plain = TAG.sub("", reply)
        if "【" in plain or "】" in plain or REF.search(plain) or sensitive_reasons(plain):
            raise ValueError("回答含无效引用或敏感信息")

        def restore(match):
            ref = match[1]
            if ref not in allowed or ref not in values:
                raise ValueError("回答引用超出当前对话")
            return str(values[ref][0])

        shown = TAG.sub(restore, reply)
        # Fall back to verified references for unfamiliar prose.
        refs = TAG.findall(reply)
        summary = "".join("【" + r + "】" for r in dict.fromkeys(refs))
        # Retain normal in-vocabulary answers, never the locally restored reply.
        parts = TAG.split(reply)
        if all(self._replayable(part) for part in parts[::2]):
            summary = normalize(reply)
        self.history = (messages + [{"role": "assistant", "content": summary or "已答复"}])[-12:]
        active = set(TAG.findall(canonical(self.history)))
        self.pending = {name: ref for name, ref in pending.items() if ref in active}
        for kind in tuple(self.focus):
            if not self.focus[kind] <= active:
                del self.focus[kind]
        current = set(TAG.findall(masked) + refs)
        for kind in ("企业", "发票"):
            hits = {
                r
                for r in current
                if r.startswith((kind + "-", "待核企业-") if kind == "企业" else "发票-") and r != self.own
            }
            if hits:
                if kind == "企业" and hits != self.focus.get("企业"):
                    self.focus.pop("发票", None)
                self.focus[kind] = hits
        return shown
