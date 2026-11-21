#!/usr/bin/env python3
"""Builds slicer_service/settings_catalog.json: every preFlight setting with the desktop app's layout.

The catalog joins three sources so the web UI can render preFlight's settings the way its own
Settings tabs do:
  * the release binary's `--dump-config-defs` JSON: each option's type, default, limits, mode
    (Simple/Advanced/Expert), label and tooltip, exactly as the binary that slices understands it;
  * the settings specification (src/luminary/layer/settings_spec/SettingsSpec.cpp): the tab, page,
    group, order and shared-line label of every row, and the rules that grey rows out;
  * PrintConfig.cpp: the display labels of enum values, which the dump omits.

usage:
  docker run --rm --entrypoint /opt/preflight/squashfs-root/AppRun <worker image> --dump-config-defs > defs.json
  tools/build_settings_catalog.py defs.json [--ref v1.4.1] [--output slicer_service/settings_catalog.json]

The source files are read from git at --ref (the tag the release binary was built from), so the
working tree's checkout doesn't matter. Re-run whenever the worker's preFlight version changes;
the worker image checks the catalog against its binary at build time (tools/check_settings_catalog.py).
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SPEC = "src/luminary/layer/settings_spec/SettingsSpec.cpp"
CONFIG = "src/luminary/config/catalog/PrintConfig.cpp"
TABS = {"SettingPresetPrint": "print", "SettingPresetFilament": "filament", "SettingPresetPrinter": "printer"}
MODES = {0: "simple", 1: "advanced", 2: "expert"}

# Pages the web UI leaves out: preset bookkeeping (Notes, Dependencies) and the scripts that run
# programs on the worker (Preprocessing). Their keys are refused by the worker as well.
SKIPPED_PAGES = {"Notes", "Dependencies", "Preprocessing"}
# Settings the worker never accepts from a request: they run programs, rename or re-encode the
# output the worker collects, or hold print-host credentials. Mirrored in slicer_service/app.py.
BLOCKED = {
    "post_process", "export_script", "export_script_enabled", "output_filename_format", "binary_gcode",
    "gcode_binary", "printer_technology", "inherits", "bed_custom_texture", "bed_custom_model",
    "host_type", "print_host", "printhost_apikey", "printhost_cafile", "printhost_port", "printhost_user",
    "printhost_password", "printhost_authorization_type", "printhost_ssl_ignore_revoke", "print_host_webui",
    "compatible_printers", "compatible_printers_condition", "compatible_prints", "compatible_prints_condition",
    "notes", "filament_notes", "printer_notes",
}


def git_show(ref: str, path: str) -> str:
    return subprocess.run(["git", "-C", str(ROOT), "show", f"{ref}:{path}"], check=True, capture_output=True, text=True).stdout


TOKEN = re.compile(r'//[^\n]*|"(?:[^"\\]|\\.)*"|L\(|nullptr|true|false|-?\d+(?:\.\d+)?|[A-Za-z_][\w:]*|[{}(),|]|\s+|.', re.S)


def unescape(literal: str) -> str:
    return json.loads(literal) if "\\" in literal else literal[1:-1]


def tokens(text: str):
    for match in TOKEN.finditer(text):
        token = match.group(0)
        if token.isspace() or token.startswith("//"): continue
        yield token


def parse_table(text: str, start: str) -> list[list]:
    """The brace-initialized rows of `static const std::vector<T> name = {...};`: each row's
    fields in order, with L("..") and adjacent literals folded into strings and `A | B` into a list."""
    body = text[text.index(start) + len(start):]
    rows, row, depth, value, pending_or = [], None, 1, None, False
    stream = tokens(body)
    for token in stream:
        if token == "{":
            depth += 1
            if depth == 2: row = []
            continue
        if token == "}":
            if depth == 2:
                if value is not None: row.append(value)
                rows.append(row); row, value = None, None
            depth -= 1
            if depth == 0: break
            continue
        if depth != 2: continue
        if token == ",":
            row.append(value); value = None
        elif token in ("L(", ")"):
            continue
        elif token == "|":
            pending_or = True
        else:
            item = (unescape(token) if token.startswith('"') else None if token == "nullptr" else token == "true" if token in ("true", "false")
                    else int(token) if re.fullmatch(r"-?\d+", token) else token)
            if pending_or:
                value = [*(value if isinstance(value, list) else [value]), item]; pending_or = False
            elif isinstance(value, str) and isinstance(item, str) and token.startswith('"'):
                value += item  # adjacent string literals
            else:
                value = item
    return rows


ROW_FIELDS = ("key", "presets", "page", "group", "order", "line", "sidebar_page", "sidebar_label", "sidebar_order",
              "widget", "custom", "full_width", "extruder_indexed", "doc_path", "toggle_rule")


def padded(fields: list, size: int) -> list:
    """Trailing struct fields a row leaves out take their defaults (None)."""
    return [*fields, *[None] * (size - len(fields))]


def tabs_of(presets) -> list[str]:
    return [TABS[bit] for bit in (presets if isinstance(presets, list) else [presets]) if bit in TABS]


def parse_rules(text: str) -> dict:
    """Toggle rule ids, whether they apply per extruder, and the reason a disabled row shows.
    The rule bodies are C++; the web UI carries its own port of them (engine-settings.js)."""
    body = text[text.index("static const std::vector<ToggleRule> rules = {"):]
    body = body[:body.index("\n    };")]
    rules = {}
    for chunk in re.split(r"\n\s{8}(?=\{\")", body)[1:]:
        head = re.match(r'\{"(\w+)", (true|false),', chunk)
        reason = re.findall(r'L\(((?:\s*"(?:[^"\\]|\\.)*")+)\)', chunk)[-1]
        rules[head.group(1)] = {"per_extruder": head.group(2) == "true",
                                "reason": "".join(unescape(part) for part in re.findall(r'"(?:[^"\\]|\\.)*"', reason))}
    return rules


def enum_labels(text: str) -> dict:
    """`{"value", L("Label")}` pairs from each option's definition block."""
    labels = {}
    for block in re.split(r"\n\s*def = this->add(?:_nullable)?\(", text)[1:]:
        key = re.match(r'"(\w+)"', block)
        pairs = re.findall(r'\{"([^"]*)",\s*(?:L\()?"((?:[^"\\]|\\.)*)"\)?\}', block)
        if key and pairs: labels[key.group(1)] = dict(pairs)
    return labels


def humanize(value: str) -> str:
    return value.replace("_", " ").replace("-", " ").capitalize() if value else value


def number(value):
    """The dump's float sentinels (±3.40282e38) mean unbounded."""
    return None if value is None or abs(float(value)) >= 3e38 else value


def build(defs: dict, spec: str, config: str, version: str) -> dict:
    labels = enum_labels(config)
    pages = [{"tab": tab, "title": title, "icon": icon} for presets, title, icon in parse_table(spec, "std::vector<SettingPage> pages = {")
             for tab in tabs_of(presets) if title not in SKIPPED_PAGES]
    lines = [{"tab": tab, "page": page, "group": group, "label": label, "tooltip": tooltip or ""}
             for presets, page, group, label, tooltip in (padded(fields, 5) for fields in parse_table(spec, "std::vector<SettingLine> lines = {"))
             for tab in tabs_of(presets)]
    rows, keys = [], set()
    for fields in parse_table(spec, "std::vector<SettingRow> rows = {"):
        row = dict(zip(ROW_FIELDS, padded(fields, len(ROW_FIELDS))))
        if not row["page"] or row["page"] in SKIPPED_PAGES or row["key"] in BLOCKED: continue
        if row["key"] not in defs: raise SystemExit(f"{row['key']}: in the settings spec but not in the binary's definitions")
        for tab in tabs_of(row["presets"]):
            rows.append({"key": row["key"], "tab": tab, "page": row["page"], "group": row["group"], "order": row["order"],
                         "line": row["line"], "widget": row["widget"].split("::")[-1].lower(), "custom": row["custom"],
                         "extruder_indexed": bool(row["extruder_indexed"]), "rule": row["toggle_rule"]})
        keys.add(row["key"])
    options = {}
    for key in sorted(keys):
        d = defs[key]
        option = {"type": d["type"], "default": d["default"], "mode": MODES.get(d["mode"], "expert"), "scope": d["scope"],
                  "label": d["label"] or humanize(key), "tooltip": d.get("tooltip", "")}
        for name in ("full_label", "sidetext", "category"):
            if d.get(name): option[name] = d[name]
        if number(d.get("min")) is not None: option["min"] = d["min"]
        if number(d.get("max")) is not None: option["max"] = d["max"]
        if d.get("enum"): option["enum"] = [[value, labels.get(key, {}).get(value) or humanize(value)] for value in d["enum"]]
        if d.get("readonly"): option["readonly"] = True
        options[key] = option
    used = {(row["tab"], row["page"]) for row in rows}
    pages = [page for page in pages if (page["tab"], page["title"]) in used]
    return {"engine": "preflight", "version": version, "tabs": [["print", "Print"], ["filament", "Filament"], ["printer", "Printer"]],
            "pages": pages, "lines": lines, "rows": rows, "options": options, "rules": parse_rules(spec), "blocked": sorted(BLOCKED)}


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("defs", type=Path, help="JSON from the release binary's --dump-config-defs")
    parser.add_argument("--ref", default="v1.4.1", help="git ref of the source the binary was built from")
    parser.add_argument("--output", type=Path, default=ROOT / "slicer_service" / "settings_catalog.json")
    args = parser.parse_args()
    catalog = build(json.loads(args.defs.read_text()), git_show(args.ref, SPEC), git_show(args.ref, CONFIG), args.ref.lstrip("v"))
    args.output.write_text(json.dumps(catalog, indent=1, ensure_ascii=False) + "\n")
    print(f"{args.output}: {len(catalog['options'])} options, {len(catalog['rows'])} rows on {len(catalog['pages'])} pages, {len(catalog['rules'])} rules")


if __name__ == "__main__":
    main()
