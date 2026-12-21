"""Shared printed VAT columns and geometry, without the inference runtime."""
import json
from pathlib import Path

LAYOUTS = json.loads(
    Path(__file__).with_name("return_layouts.json").read_text(encoding="utf8")
)


LAYOUTS.update(
    json.loads(Path(__file__).with_name("legacy_grid.json").read_text(encoding="utf8"))
)
