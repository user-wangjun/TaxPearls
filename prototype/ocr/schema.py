"""Canonical page/field schema shared by every OCR entry point.

All page results (declarations, invoices, ledgers, bank statements) expose the
same top-level keys, and every field item exposes the same five keys::

    page:  kind, route, profile, form, fields, alerts, evidence, seconds
    field: text, value, confidence, box_pt, source

Producers may attach extra metadata (``item_key``/``item_label``/
``column_scope`` on declaration cells, ``alternative``/``original`` on retried
cells, ``finance`` at page level) but the common keys are always present.
"""

from __future__ import annotations

KINDS = {"invoice", "balance", "bank", "declaration", "unknown"}
ROUTES = {"native", "ocr", "xlsx", "abstain"}
ROUTE_ALIASES = {"target": "ocr", "scan": "ocr", "blank": "abstain"}
FORM_TYPES = {"main", "supplement"}

PAGE_KEYS = (
    "kind",
    "route",
    "profile",
    "form",
    "fields",
    "alerts",
    "evidence",
    "seconds",
)
FIELD_KEYS = ("text", "value", "confidence", "box_pt", "source")


def field(
    *,
    text=None,
    value=None,
    confidence=None,
    box_pt=None,
    source=None,
    **meta,
):
    """Return a field item with the common keys first, then extras."""
    item = {
        "text": text,
        "value": value,
        "confidence": confidence,
        "box_pt": box_pt,
        "source": source,
    }
    for key, val in meta.items():
        if key not in item:
            item[key] = val
    return item


def page(
    *,
    kind,
    route,
    profile=None,
    form=None,
    fields=None,
    alerts=(),
    evidence=None,
    seconds=0.0,
    **extra,
):
    """Return a normalized page with the canonical keys."""
    result = {
        "kind": kind,
        "route": route,
        "profile": profile,
        "form": form,
        "fields": fields or {},
        "alerts": list(alerts),
        "evidence": evidence if evidence is not None else {},
        "seconds": round(float(seconds), 6),
    }
    result.update(extra)
    return normalize(result)


def normalize(result):
    """Fill missing common keys, map route aliases and copy extra field keys.

    Accepts legacy dicts produced before this module existed and returns a new
    dict; input is never mutated.
    """
    out = dict(result)
    out["route"] = ROUTE_ALIASES.get(out.get("route"), out.get("route"))
    out["kind"] = out.get("kind") or "unknown"
    out["profile"] = out.get("profile")
    out["form"] = out.get("form")
    out["alerts"] = list(out.get("alerts") or [])
    out["evidence"] = out.get("evidence") or {}
    out["seconds"] = round(float(out.get("seconds") or 0.0), 6)
    fields = {}
    for key, item in (out.get("fields") or {}).items():
        fixed = {name: item.get(name) for name in FIELD_KEYS}
        for name, val in item.items():
            if name not in fixed:
                fixed[name] = val
        fields[key] = fixed
    out["fields"] = fields
    return out


def problems(result):
    """Return a list of human-readable schema violations (empty when valid)."""
    issues = []
    if not isinstance(result, dict):
        return ["not a dict"]
    for key in PAGE_KEYS:
        if key not in result:
            issues.append("missing page key: " + key)
    if result.get("kind") not in KINDS:
        issues.append("unknown kind: {!r}".format(result.get("kind")))
    if result.get("route") not in ROUTES:
        issues.append("unknown route: {!r}".format(result.get("route")))
    form = result.get("form")
    if form is not None:
        if not isinstance(form, dict):
            issues.append("form must be a dict or None")
        else:
            if form.get("type") not in FORM_TYPES:
                issues.append("bad form.type: {!r}".format(form.get("type")))
            if not isinstance(form.get("name"), str) or not form.get("name"):
                issues.append("form.name missing")
    fields = result.get("fields")
    if not isinstance(fields, dict):
        issues.append("fields must be a dict")
        fields = {}
    for key, item in fields.items():
        if not isinstance(item, dict):
            issues.append("field not a dict: " + str(key))
            continue
        for name in FIELD_KEYS:
            if name not in item:
                issues.append(f"field {key} missing {name}")
        conf = item.get("confidence")
        if conf is not None and not isinstance(conf, (int, float)):
            issues.append(f"field {key} bad confidence")
        box = item.get("box_pt")
        if box is not None and (
            not isinstance(box, list)
            or len(box) != 4
            or any(not isinstance(pt, (list, tuple)) or len(pt) != 2 for pt in box)
        ):
            issues.append(f"field {key} bad box_pt")
        if item.get("text") not in (None, "") and not isinstance(item.get("text"), str):
            issues.append(f"field {key} bad text")
    alerts = result.get("alerts")
    if not isinstance(alerts, list) or any(not isinstance(a, str) for a in alerts):
        issues.append("alerts must be a list of str")
    if not isinstance(result.get("evidence"), dict):
        issues.append("evidence must be a dict")
    if not isinstance(result.get("seconds"), (int, float)):
        issues.append("seconds must be a number")
    return issues


if __name__ == "__main__":
    import json
    import sys
    from pathlib import Path

    bad = 0
    for name in sys.argv[1:]:
        path = Path(name)
        for target in sorted(path.glob("*.json") if path.is_dir() else [path]):
            if target.name in (
                "score.json",
                "review.json",
                "materials.json",
                "preview.json",
            ):
                continue
            data = json.loads(target.read_text(encoding="utf8"))
            pages = data if isinstance(data, list) else [data]
            for i, page in enumerate(pages):
                for issue in problems(page):
                    print(f"{target.name}[{i}]: {issue}")
                    bad += 1
    print("schema problems:", bad)
    sys.exit(1 if bad else 0)
