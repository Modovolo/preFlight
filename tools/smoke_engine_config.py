"""Run inside the release image: every catalogued setting, as the worker writes it, loads in the real CLI.

Each option is sent at its catalog default (the values the web UI starts from), then a handful at
other values, and the cube is sliced both times; preFlight refuses a config line it can't parse.
"""
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, "/app")
from app import generate_preflight_config
from engine_config import OPTIONS

VECTORS = {"floats", "ints", "bools", "percents", "floats_or_percents", "strings", "points", "other"}


def ui_default(option):
    """The value the web UI holds for an option at its default (engine-settings.js defaultValues)."""
    text = option["default"]
    if option["type"] == "strings":
        values = [re.sub(r"\\(.)", lambda m: {"n": "\n", "r": "\r"}.get(m.group(1), m.group(1)), v) for v in re.findall(r'"((?:[^"\\]|\\.)*)"', text)]
        return values or [text]
    if option["type"] in VECTORS: return text.split(",")
    return text


def cube(root):
    vertices = [(x, y, z) for z in (0, 10) for y in (100, 110) for x in (100, 110)]
    mesh = root / "cube.stl"
    with mesh.open("w") as out:
        out.write("solid cube\n")
        for a, b, c, d in ((0, 2, 3, 1), (4, 5, 7, 6), (0, 1, 5, 4), (2, 6, 7, 3), (0, 4, 6, 2), (1, 3, 7, 5)):
            for tri in ((a, b, c), (a, c, d)):
                out.write("facet normal 0 0 0\nouter loop\n")
                for index in tri: out.write("vertex %g %g %g\n" % vertices[index])
                out.write("endloop\nendfacet\n")
        out.write("endsolid cube\n")
    return mesh


def slice_with(root, name, config):
    ini, output = root / f"{name}.ini", root / f"{name}.gcode"
    ini.write_text(generate_preflight_config({"layer_height": .2, "infill_density": 15, "config": config}, {"buildVolume": {"x": 220, "y": 220, "z": 250}}))
    run = subprocess.run([os.environ["PREFLIGHT_BIN"], "--export-gcode", "--dont-arrange", "--load", str(ini), "--output", str(output), str(mesh)],
                         capture_output=True, text=True, timeout=300)
    if run.returncode or not output.exists(): raise RuntimeError(f"{name}: " + (run.stdout + run.stderr)[-3000:])
    return output.read_text()


with tempfile.TemporaryDirectory() as temp:
    root = Path(temp)
    mesh = cube(root)
    defaults = {}
    for key, option in OPTIONS.items():
        if "nil" in option["default"]: continue  # "not set": the UI sends these only when overridden
        if key == "gcode_substitutions": continue  # a find/replace table the UI does not edit
        value = ui_default(option)
        choices = [entry[0] for entry in option.get("enum", [])]
        if option["type"] in ("enum", "other") and choices and any(item not in choices for item in (value if isinstance(value, list) else [value])): continue
        defaults[key] = value
    gcode = slice_with(root, "defaults", defaults)
    assert "G1 X" in gcode
    print(f"{len(defaults)} of {len(OPTIONS)} settings at their defaults: real slice passed")
    changed = {"perimeters": 4, "seam_position": "rear", "ironing": True, "fill_pattern": "gyroid", "external_perimeter_speed": "40%",
               "gcode_comments": True, "skirts": 2, "retract_before_travel": [3], "machine_max_jerk_x": "8,8",
               "before_layer_gcode": ";BEFORE_LAYER [layer_num]\n;second line", "filament_colour": ["#FF0000"], "extruder_offset": [[0, 0]]}
    gcode = slice_with(root, "changed", changed)
    assert ";BEFORE_LAYER" in gcode and ";second line" in gcode, "multi-line G-code arrives intact"
    assert "; perimeters = 4" in gcode and "; seam_position = rear" in gcode and "; ironing = 1" in gcode and "; fill_pattern = gyroid" in gcode
    print("changed settings: real slice passed and the G-code records them")
