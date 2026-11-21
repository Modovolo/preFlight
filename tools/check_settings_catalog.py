#!/usr/bin/env python3
"""Checks slicer_service/settings_catalog.json against the preFlight binary it will drive.

usage: <preflight> --dump-config-defs | check_settings_catalog.py <settings_catalog.json>

Run while building the worker image: a binary whose options no longer match the catalog (a key
removed or retyped, a default or choice changed) fails the build instead of rejecting or
mis-writing settings at slicing time. Regenerate the catalog with tools/build_settings_catalog.py.
"""
import json
import sys


def main() -> int:
    catalog = json.load(open(sys.argv[1]))
    defs = json.load(sys.stdin)
    problems = []
    for key, option in catalog["options"].items():
        found = defs.get(key)
        if found is None:
            problems.append(f"{key}: not defined by this binary")
            continue
        if found["type"] != option["type"]: problems.append(f"{key}: type {found['type']}, catalog has {option['type']}")
        if found["default"] != option["default"]: problems.append(f"{key}: default {found['default']!r}, catalog has {option['default']!r}")
        if [value for value, _ in option.get("enum", [])] != found.get("enum", []): problems.append(f"{key}: choices differ")
    for problem in problems: print(problem, file=sys.stderr)
    print(f"settings catalog {catalog['version']}: {len(catalog['options'])} options, {len(problems)} mismatch(es)")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
