"""Offline, reversible identity projection of material-data.v1. Still financial data."""

import argparse
import base64
from collections import defaultdict
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sys

from dataclasses import dataclass, field
from decimal import Decimal
from pydantic import BaseModel
if __package__:
    from .privacy_fields import (
        PAIRS,
        SECTIONS,
        CHECKS,
        PATTERNS,
        keep,
        strategy,
    )
    from .privacy_text import Excerpts, business_rows
    from .privacy_chat import Dialogue
else:
    from privacy_fields import (
        PAIRS,
        SECTIONS,
        CHECKS,
        PATTERNS,
        keep,
        strategy,
    )
    from privacy_text import Excerpts, business_rows
    from privacy_chat import Dialogue
from src.core_dedup import canonical, token
from webapp.sensitive_storage import Codec, SensitiveStorageError

from src.kg_retrieval.outbound import sensitive_reasons


class Vault(Codec):
    """Use the project's envelope with an isolated context, never its database keys."""

    @staticmethod
    def context(table, column, identity):
        if (
            (table, column) != ("ocr_identity_v1", "map")
            or len(identity) != 1
            or not re.fullmatch("[a-f0-9]{32}", identity[0])
        ):
            raise SensitiveStorageError("Invalid local mapping context")
        return [table, column, *identity]


def groups(data):
    yield ("task",), data["task"]
    for i, r in enumerate(data["records"]):
        for k in SECTIONS:
            if k in r:
                yield ("records", i, k), r[k]


def digest(view):
    return hashlib.sha256(canonical(view).encode()).hexdigest()


@dataclass(frozen=True)
class Packet:
    view: dict = field(repr=False)
    sealed: str = field(repr=False)


def _plain(value):
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json", by_alias=False)
    if isinstance(value, dict):
        if not all(isinstance(k, str) for k in value):
            raise ValueError("Expected string keys")
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    if isinstance(value, Decimal):
        return str(value)
    return value


def _project(data, raw, rules, rows, section=None):
    if isinstance(raw, list):
        return [_project(obj, row, rules, rows, section) for obj, row in zip(data, raw, strict=True)]
    if not isinstance(raw, dict):
        raise ValueError("Expected structured records")
    model = type(data).model_fields if isinstance(data, BaseModel) else {}
    result = {}
    fields = {}
    for name, value in raw.items():
        if value is None or value == "":
            continue
        metadata = model[name].json_schema_extra if name in model else None
        declared = metadata.get("privacy") if isinstance(metadata, dict) else None
        if section == "sources":
            if name == "name":
                fields[name] = "文件"
            continue
        rule = strategy(name, declared if declared is not None else rules.get(name))
        if rule == "deny":
            continue
        if rule == "nested":
            child = getattr(data, name) if name in model else data[name]
            result[name] = _project(child, value, rules, rows, name)
        elif isinstance(value, (dict, list)):
            raise ValueError("Expected scalar field")
        elif rule in PATTERNS or rule == "enum":
            if keep(rule, name, value):
                result[name] = value
            elif name == "material_type":
                raise ValueError("Unknown material")
        elif token(value):
            fields[name] = rule
    rows.append((raw, fields, result))
    return result


def _pairs(row, fields):
    ids = [k for k, rule in fields.items() if rule == "tax_id"]
    for k, rule in fields.items():
        if rule == "company":
            # Never infer a missing buyer's ID from the seller's only ID.
            t = PAIRS.get(k)
            if t is None or (t == "tax_no" and t not in fields and "tax_id" in ids):
                t = ids[0] if len(ids) == 1 else None
            yield k, token(row[k]), token(row[t]) if t in ids else ""


def _seal(data, view, key, task, values):
    edits = []

    def diff(original, public, path):
        if isinstance(public, dict):
            for k, v in original.items():
                if k not in public:
                    edits.append([path + [k], v])
                else:
                    diff(v, public[k], path + [k])
        elif isinstance(public, list):
            for i, (a, b) in enumerate(zip(original, public, strict=True)):
                diff(a, b, path + [i])
        elif original != public:
            edits.append([path, original])

    diff(data, view, [])
    payload = canonical({"hash": digest(view), "edits": edits, "values": values})
    return Vault(key).seal(payload, "ocr_identity_v1", "map", task)


class PrivacyService:
    """One instance per local analysis task. Reuse sequentially across rounds."""

    def __init__(self, key, *, rules=None):
        if not isinstance(key, bytes) or len(key) != 32:
            raise ValueError("Expected independent 32-byte key")
        self._key = key
        self._task = secrets.token_hex(16)
        self._rules = dict(rules or {})
        self._names = defaultdict(set)
        self._taxes = defaultdict(set)
        self._ids = {}
        self._values = defaultdict(list)
        self._chat = None

    def _alias(self, kind, identity, raw):
        pair = (kind, identity)
        ref = self._ids.get(pair)
        if ref is None:
            ref = f"{kind}-{self._task[:12]}-{len(self._ids) + 1:04d}"
            self._ids[pair] = ref
        if raw not in self._values[ref]:
            self._values[ref].append(raw)
        return ref

    def _company(self, name, tax, raw):
        matches = self._names.get(name, ())
        tax = tax or (next(iter(matches)) if len(matches) == 1 else "")
        if len(self._taxes.get(tax, ())) > 1 or (len(matches) > 1 and not tax):
            return self._alias("待核主体", (name, tax), raw)
        # A later batch can supply the unique tax ID for a previous name-only record.
        by_name = ("企业", ("name", name))
        if tax and len(matches) == 1 and by_name in self._ids:
            self._ids.setdefault(("企业", ("tax", tax)), self._ids[by_name])
        return self._alias("企业", ("tax", tax) if tax else ("name", name), raw)

    def mask(self, data):
        raw = _plain(data)
        canonical(raw)
        rows = []
        legacy = isinstance(raw, dict) and "schema_version" in raw
        if legacy and raw["schema_version"] != "taxpearls.material-data.v1":
            raise ValueError("Unknown material version")
        preview = _project(data, raw, self._rules, rows)
        if not legacy:
            raw, preview = {"data": raw}, {"data": preview}
        for row, fields, _ in rows:
            for _, name, tax in _pairs(row, fields):
                if tax:
                    self._names[name].add(tax)
                    self._taxes[tax].add(name)
        refs = set()
        for row, fields, out in rows:
            for k, name, tax in _pairs(row, fields):
                out[k] = self._company(name, tax, row[k])
            for k, kind in fields.items():
                v = row[k]
                if kind == "tax_id":
                    out[k] = self._alias("税号", token(v), v)
                elif kind == "free_text":
                    continue
                elif kind != "company":
                    out[k] = self._alias(kind, str(v), v)
                if out[k] in self._values:
                    refs.add(out[k])
        # The text may precede the structured identity that it mentions.
        excerpts = Excerpts(self._values)
        for row, fields, out in rows:
            for k, kind in fields.items():
                if kind == "free_text":
                    out[k], used = excerpts.render(row[k])
                    refs.update(used)
        preview["mapping_id"] = self._task
        preview["conflicts"] = {
            "same_name": sum(len(s) > 1 for s in self._names.values()),
            "same_tax": sum(len(s) > 1 for s in self._taxes.values()),
        }
        return Packet(preview, _seal(raw, preview, self._key, self._task, {r: self._values[r] for r in refs}))

    def restore(self, packet):
        if packet.view["mapping_id"] != self._task:
            raise ValueError("Foreign task")
        data = restore(packet.view, packet.sealed, self._key)
        return data if "schema_version" in data else data["data"]

    def resolve(self, ref):
        return _unique(self._values, ref)

    def outbound(self, packet):
        """Serialize only verified checks and explicitly requested relationship edges."""
        if not isinstance(packet, Packet) or packet.view.get("mapping_id") != self._task:
            raise ValueError("Expected a local packet")
        view = deepcopy(packet.view)
        mapping(view, packet.sealed, self._key)
        context = view.get("data")
        if not isinstance(context, dict):
            raise ValueError("Expected analysis context")
        body = {}
        if "checks" in context:
            checks = context["checks"]
            if not isinstance(checks, list) or any(
                not isinstance(c, dict) or not CHECKS.keys() <= c.keys() for c in checks
            ):
                raise ValueError("Incomplete check")
            body["checks"] = [{k: c[k] for k in CHECKS} for c in checks]
        if "relationships" in context:
            edges = context["relationships"]
            if (
                not isinstance(edges, list)
                or any(view["conflicts"].values())
                or any(len(v) > 1 for v in (*self._names.values(), *self._taxes.values()))
            ):
                raise ValueError("Review identities first")
            body["relationships"] = []
            for edge in edges:
                if not isinstance(edge, dict) or not {"buyer_name", "seller_name"} <= edge.keys():
                    raise ValueError("Incomplete relationship")
                body["relationships"].append(
                    {k: edge[k] for k in ("buyer_name", "seller_name", "invoice_no") if k in edge}
                )
        if "business" in context:
            body["business"] = business_rows(context["business"], self._values)
        if not any(body.values()) or sensitive_reasons(body):
            raise ValueError("Blocked analysis payload")
        return canonical(body)

    def start_chat(self, packet):
        """Bind one conversation to this task's verified local material snapshot."""
        self._chat = None
        if not isinstance(packet, Packet) or packet.view.get("mapping_id") != self._task:
            raise ValueError("Foreign task")
        view = deepcopy(packet.view)
        values = mapping(view, packet.sealed, self._key)["values"]
        self._chat = Dialogue(view, values)

    def dispatch(self, context, transport):
        """Single analysis boundary. The test transport only receives serialized JSON."""
        if isinstance(context, str):
            if self._chat is None or any(len(v) > 1 for v in (*self._names.values(), *self._taxes.values())):
                raise ValueError("请先绑定已核对的企业材料")
            return self._chat.ask(context, transport)
        if isinstance(context, Packet):
            packet = context
        else:
            if isinstance(context, dict):
                if "schema_version" in context:
                    raise ValueError("Raw materials are local only")
                context = {k: context[k] for k in ("checks", "relationships", "business") if k in context}
            packet = self.mask(context)
        return transport(self.outbound(packet))


def mask(data, key):
    packet = PrivacyService(key).mask(data)
    return packet.view, packet.sealed


def _unique(values, ref):
    variants = values.get(ref, [])
    if len(variants) != 1:
        raise ValueError("Unknown or ambiguous reference")
    return variants[0]


def mapping(view, sealed, key):
    if len(key) != 32 or not isinstance(sealed, str) or not sealed:
        raise ValueError("Invalid mapping")
    raw, _ = Vault(key).open(sealed, "ocr_identity_v1", "map", [view["mapping_id"]])
    result = json.loads(raw)
    if result["hash"] != digest(view):
        raise ValueError("Modified preview")
    return result


def resolve(view, sealed, key, ref):
    return _unique(mapping(view, sealed, key)["values"], ref)


def restore(view, sealed, key):
    payload = mapping(view, sealed, key)
    data = deepcopy(view)
    del data["mapping_id"], data["conflicts"]
    for path, value in payload["edits"]:
        node = data
        for p in path[:-1]:
            node = node[p]
        node[path[-1]] = value
    return data


if __name__ == "__main__":
    from admission import offline

    sys.addaudithook(offline)
    parser = argparse.ArgumentParser()
    parser.add_argument("materials", type=Path)
    parser.add_argument("out", type=Path)
    args = parser.parse_args()
    secret = base64.b64decode(os.environ["OCR_TEST_MAPPING_KEY"], validate=True)
    original = json.loads(args.materials.read_text(encoding="utf8"))
    preview, envelope = mask(original, secret)
    if canonical(restore(preview, envelope, secret)) != canonical(original):
        raise ValueError("Roundtrip mismatch")
    args.out.mkdir(mode=0o700, exist_ok=False)
    (args.out / "mapping.enc").write_text(envelope, encoding="ascii")
    (args.out / "identity.json").write_text(canonical(preview), encoding="utf8")
    print("Verified", len(preview["records"]), "records", preview["conflicts"])
