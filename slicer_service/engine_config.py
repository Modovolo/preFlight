"""Any preFlight setting from a request: params["config"] maps option keys to values.

The settings catalog (settings_catalog.json, built from the release binary's own definitions by
tools/build_settings_catalog.py) lists every option the web UI shows, with its type, limits and
choices. A value is checked against that definition and written in preFlight's config syntax,
so a request can't add lines, unknown keys or out-of-range values to the job's config. Keys that
run programs, rename or re-encode the output the worker collects, or hold credentials are
refused even though preFlight defines them.

Values: a number, string or boolean for scalar options. Per-extruder (vector) options take a
list with one value per extruder, a single value for every extruder, or preFlight's own
comma-separated text (machine limits, for example, are "normal,stealth" pairs).
"""
from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Any

CATALOG_PATH = Path(__file__).with_name("settings_catalog.json")
CATALOG: dict[str, Any] = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))
OPTIONS: dict[str, dict[str, Any]] = CATALOG["options"]
# The catalog leaves these out; refused here too in case a later catalog lists one.
BLOCKED = set(CATALOG.get("blocked", [])) | {"post_process", "output_filename_format", "binary_gcode", "printer_technology"}

MAX_ENTRIES = 600
MAX_TEXT = 20000
MAX_ITEMS = 64
VECTORS = {"floats", "ints", "bools", "percents", "floats_or_percents", "strings", "points", "other"}


def ini_string(value: str) -> str:
    """One config line: preFlight unescapes \\n, \\r and \\\\ (unescape_string_cstyle)."""
    return value.replace("\\", "\\\\").replace("\r", "\\r").replace("\n", "\\n")


def fmt(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else f"{value:.10g}"


class Setting:
    def __init__(self, key: str):
        self.key, self.option = key, OPTIONS[key]
        self.label = self.option.get("full_label") or self.option.get("label") or key

    def fail(self, problem: str) -> ValueError:
        return ValueError(f"{self.label} ({self.key}) {problem}")

    def bounded(self, value: Any, integer: bool = False) -> float:
        if isinstance(value, str) and value.strip():
            try: value = float(value)
            except ValueError: raise self.fail("must be a number") from None
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise self.fail("must be a number")
        if integer and int(value) != value: raise self.fail("must be a whole number")
        low, high = self.option.get("min"), self.option.get("max")
        if low is not None and value < low: raise self.fail(f"must be at least {fmt(low)}")
        if high is not None and value > high: raise self.fail(f"must be at most {fmt(high)}")
        return value

    def percent(self, value: Any) -> str:
        if isinstance(value, str): value = value.strip().removesuffix("%")
        return fmt(self.bounded(value)) + "%"

    def float_or_percent(self, value: Any) -> str:
        if isinstance(value, str) and value.strip().endswith("%"):
            return self.percent(value)
        return fmt(self.bounded(value))

    def choice(self, value: Any) -> str:
        choices = [entry[0] for entry in self.option.get("enum", [])]
        if value not in choices: raise self.fail("must be one of " + ", ".join(choices))
        return value

    def boolean(self, value: Any) -> str:
        if isinstance(value, bool): return "1" if value else "0"
        if value in (0, 1, "0", "1"): return str(int(value))
        raise self.fail("must be on or off")

    def text(self, value: Any) -> str:
        if not isinstance(value, str): raise self.fail("must be text")
        if len(value) > MAX_TEXT: raise self.fail(f"is longer than {MAX_TEXT} characters")
        if "\0" in value: raise self.fail("contains an invalid character")
        return value.replace("\r\n", "\n")

    def scalar(self, kind: str, value: Any) -> str:
        if kind in ("float", "floats"): return fmt(self.bounded(value))
        if kind in ("int", "ints"): return fmt(self.bounded(value, integer=True))
        if kind in ("percent", "percents"): return self.percent(value)
        if kind in ("float_or_percent", "floats_or_percents"): return self.float_or_percent(value)
        if kind in ("bool", "bools"): return self.boolean(value)
        if kind == "enum" or (kind == "other" and self.option.get("enum")): return self.choice(value)
        if kind == "points":
            items = value if isinstance(value, (list, tuple)) else str(value).split("x")
            if len(items) != 2: raise self.fail("needs X and Y values")
            return "x".join(fmt(self.bounded(item)) for item in items)
        raise self.fail("can't be set from Fleet")

    def items(self, value: Any, extruders: int) -> list[Any]:
        """A vector's values: a list as given; preFlight's comma-separated text split; a single
        value repeated for each extruder."""
        if isinstance(value, list): items = value
        elif isinstance(value, str) and self.option["type"] not in ("strings",) and "," in value: items = value.split(",")
        else: items = [value] * extruders
        if not 1 <= len(items) <= MAX_ITEMS: raise self.fail(f"needs 1–{MAX_ITEMS} values")
        return items

    def serialize(self, value: Any, extruders: int) -> str:
        kind = self.option["type"]
        if self.option.get("readonly"): raise self.fail("is read-only")
        if kind == "string": return ini_string(self.text(value))
        if kind == "strings":
            # preFlight's quoted, semicolon-separated list (escape_strings_cstyle).
            values = [self.text(item) for item in self.items(value, extruders)]
            return ";".join('"' + item.replace("\\", "\\\\").replace('"', '\\"').replace("\r", "\\r").replace("\n", "\\n") + '"' for item in values)
        if kind in VECTORS:
            return ",".join(self.scalar(kind, item.strip() if isinstance(item, str) else item) for item in self.items(value, extruders))
        return self.scalar(kind, value)


def engine_config(params: dict[str, Any], extruders: int) -> dict[str, str]:
    """The request's `config` as preFlight config lines, applied after Fleet's own settings."""
    config = params.get("config")
    if config is None: return {}
    if not isinstance(config, dict): raise ValueError("Engine settings must be an object")
    if len(config) > MAX_ENTRIES: raise ValueError(f"At most {MAX_ENTRIES} engine settings can be sent")
    lines = {}
    for key, value in config.items():
        if not isinstance(key, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,80}", key) or key in BLOCKED or key not in OPTIONS:
            raise ValueError(f"Unsupported engine setting: {str(key)[:80]}")
        lines[key] = Setting(key).serialize(value, extruders)
    return lines


def catalog() -> dict[str, Any]:
    return CATALOG
