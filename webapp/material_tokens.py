"""One local identity dictionary for a material snapshot. No mapping leaves this process."""

from contextvars import ContextVar
import re
import secrets

from fastapi import HTTPException
from prototype.ocr.privacy import PrivacyService, mapping
from prototype.ocr.privacy_chat import REF, SELF
from prototype.ocr.privacy_fields import PAIRS, KINDS, TEXT_FIELDS, NUMBERS
from prototype.ocr.privacy_text import Excerpts, HIDDEN, normalize
from src.kg_retrieval.outbound import sensitive_reasons

ACTIVE = ContextVar("material_tokens", default=None)
IDENTITY = {*PAIRS, *PAIRS.values(), "tax_id", *KINDS}
PRIVATE = re.compile(
    r"(?P<email>[A-Za-z0-9_.+-]+@[A-Za-z0-9.-]+\.[a-zA-Z]{2,})"
    r"|(?P<mobile>(?<![0-9.])1[3-9][0-9]{9}(?![0-9.%％元万亿]))"
    r"|(?P<company>[\u4e00-\u9fffA-Za-z（）()]{2,45}?(?:有限责任公司|股份有限公司|有限公司|合伙企业|会计师事务所))"
)
LABEL = re.compile(
    r"(?P<label>税号|纳税人识别号|统一社会信用代码|发票号码?|银行账号|合同编号|开票人|联系人|地址)(?P<sep>[：:\s]*)(?P<value>[A-Za-z0-9_-]{5,32}|[\u4e00-\u9fff]{2,30})"
)
TOKEN = re.compile("【(" + REF.pattern + ")】")
UNBOUND = re.compile(r"(?P<known>【" + REF.pattern + r"】)|(?P<labelled>" + LABEL.pattern + r")|" + PRIVATE.pattern)
SELF_REF = re.compile("|".join(map(re.escape, sorted(SELF - {"我们"}, key=len, reverse=True))))
LABEL_FIELD = {
    "税号": "tax_no",
    "纳税人识别号": "tax_no",
    "统一社会信用代码": "tax_no",
    "发票号": "invoice_no",
    "发票号码": "invoice_no",
    "银行账号": "bank_account",
    "合同编号": "contract_no",
    "开票人": "issuer",
    "联系人": "contact",
    "地址": "address",
}


def _project(row):
    return {k: v for k, v in row.items() if k in IDENTITY and isinstance(v, str) and v.strip()}


def _walk(value, fn, key=""):
    if isinstance(value, dict):
        return {k: _walk(v, fn, k) for k, v in value.items()}
    if isinstance(value, list):
        return [_walk(v, fn, key) for v in value]
    return fn(key, value) if isinstance(value, str) else value


class MaterialTokens:
    def __init__(self, payload):
        key = secrets.token_bytes(32)
        self.service = PrivacyService(key)
        rows = payload.get("processing", {}).get("records", [])
        identities = {}
        for row in rows:
            for source in (row, row.get("invoice"), row.get("balance"), row.get("fields")):
                if isinstance(source, dict) and (fields := _project(source)):
                    identities[tuple(sorted(fields.items()))] = fields
        data = {"task": _project(payload.get("task", {})), "records": list(identities.values())}
        packet = self.service.mask(data)
        self.own = packet.view["data"]["task"].get("company_name")
        self.values = mapping(packet.view, packet.sealed, key)["values"]
        self.excerpts = Excerpts(self.values)
        self.index = {}
        for ref, variants in self.values.items():
            for original in variants:
                name = normalize(original).upper()
                if len(name) < 2 or (name.isdigit() and len(name) < 8):
                    continue
                node = self.index
                for c in name:
                    node = node.setdefault(c, {})
                node.setdefault(None, set()).add(ref)

    def _known(self, text):
        # Match normalized characters while preserving untouched punctuation, whitespace and decimal strings.
        chars = []
        pos = []
        for i, c in enumerate(text):
            for u in normalize(c).upper():
                chars.append(u)
                pos.append(i)
        pieces = []
        offset = i = 0
        while i < len(chars):
            node = self.index
            j = i
            match = None
            while j < len(chars) and chars[j] in node:
                node = node[chars[j]]
                j += 1
                if None in node:
                    match = (j, node[None])
            if not match:
                i += 1
                continue
            j, refs = match
            start, end = pos[i], pos[j - 1] + 1
            if start < offset:
                i += 1
                continue
            if chars[i].isdigit() and (
                (start and text[start - 1].isdigit()) or (end < len(text) and text[end] in "0123456789.%％元万亿")
            ):
                i += 1
                continue
            # A company's legal name can double as the book label.
            companies = {ref for ref in refs if ref.startswith("企业-")}
            if len(companies) == 1 and all(ref.startswith(("企业-", "账簿-")) for ref in refs):
                refs = companies
            pieces.extend([text[offset:start], "【" + next(iter(refs)) + "】" if len(refs) == 1 else HIDDEN])
            offset = end
            i = j
        return "".join(pieces) + text[offset:]

    def protect(self, body):
        # New names and labelled identifiers are local to this request.
        def alias(field, value):
            ref = self.service.mask({field: value}).view["data"][field]
            variants = self.values.setdefault(ref, [])
            if value not in variants:
                variants.append(value)
            return "【" + ref + "】"

        def mask(k, s):
            if REF.search(s):
                raise HTTPException(422, "输入包含未经确认的身份令牌。")
            if k in NUMBERS | {"value", "ratio", "amount", "金额", "比例"} and re.fullmatch(r"[+-]?[0-9,.]+%?", s):
                return s
            if k in IDENTITY and s.strip():
                known = self._known(s)
                return known if TOKEN.fullmatch(known) else alias(k, s)
            if k in TEXT_FIELDS:
                text, _ = self.excerpts.render(s)
                return REF.sub(lambda m: "【" + m[0] + "】", text)
            text = self._known(s)

            def extra(m):
                if m.lastgroup == "known":
                    return m[0]
                if m.lastgroup == "labelled":
                    return m["label"] + m["sep"] + alias(LABEL_FIELD[m["label"]], m["value"])
                return alias(m.lastgroup, m[0])

            text = UNBOUND.sub(extra, text)
            if self.own and k in {"问题", "question", "answer"}:
                text = SELF_REF.sub("本企业【" + self.own + "】", text)
            return text

        def check_keys(value):
            if isinstance(value, dict):
                for key, child in value.items():
                    if isinstance(key, str) and (self._known(key) != key or REF.search(key) or PRIVATE.search(key)):
                        raise HTTPException(422, "字段名含敏感标识，请先核对。")
                    if key in IDENTITY and child is not None and not isinstance(child, str):
                        raise HTTPException(422, "身份字段不是文本，无法安全核对。")
                    check_keys(child)
            elif isinstance(value, list):
                for child in value:
                    check_keys(child)

        check_keys(body)
        wire = _walk(body, mask)
        if sensitive_reasons(wire):
            raise HTTPException(422, "材料中仍有敏感标识或凭证，已暂停发送。")
        return wire

    def restore(self, answer, wire):
        allowed = set()

        def collect(k, s):
            allowed.update(TOKEN.findall(s))

        _walk(wire, collect)

        def restore_text(k, s):
            def replace(m):
                if m[1] not in allowed or len(self.values.get(m[1], [])) != 1:
                    raise HTTPException(502, "回答引用的身份不在本次材料中或存在歧义。")
                return self.values[m[1]][0]

            if REF.search(TOKEN.sub("", s)):
                raise HTTPException(502, "回答包含无效身份令牌。")
            return TOKEN.sub(replace, s)

        return _walk(answer, restore_text)

    def call(self, transport, system, body, failure):
        wire = self.protect(body)
        result, model = transport(system, wire, failure)
        return self.restore(result, wire), model


def analyze_task(payload, analyze, package, prior=None, *, retriever=None, max_rounds=1):
    """Isolate each policy analysis, including all agent and review rounds."""
    scope = ACTIVE.set(MaterialTokens(payload))
    try:
        kwargs = {"prior": prior} if prior else {}
        if max_rounds > 1:
            kwargs.update(retriever=retriever, max_rounds=max_rounds)
        return analyze(package, **kwargs)
    finally:
        ACTIVE.reset(scope)
