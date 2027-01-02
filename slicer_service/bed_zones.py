"""Heat only the bed zones a print occupies.

The printer profile's `bedZones` {x: columns, y: rows} splits the build volume into equal heater
zones, numbered for M140/M190's T parameter from 1, left to right and then front to back (BFP:
2 x 2, T1 front left, T2 front right, T3 back left, T4 back right; T0 or no T is every zone).

The footprint is read from the finished G-code's extrusion moves, so skirts, brims, supports and
purge lines count. Each bed command for every zone then becomes per-zone commands: unused zones
off, used ones at its temperature. The file is left as it is (every zone heats) when the print
uses all zones or its footprint can't be known.
"""
from __future__ import annotations

import math
import os
import re
import tempfile
from pathlib import Path
from typing import Any, Iterable

MAX_ZONES_PER_AXIS = 8
WORD = re.compile(r"([A-Z])\s*([-+]?(?:\d+\.?\d*|\.\d+))")
MOTION = re.compile(r"[GM]\d+")
# Commands that don't move the head. After any other command the position is unknown.
STATIONARY = {
    "M73", "M82", "M83", "M104", "M106", "M107", "M109", "M117", "M118", "M140", "M141", "M190", "M191",
    "M201", "M203", "M204", "M205", "M220", "M221", "M400", "M486", "M572", "M593", "M900", "G4", "G10", "G11", "G17", "G21",
    "SET_PRESSURE_ADVANCE", "SET_VELOCITY_LIMIT", "SET_PRINT_STATS_INFO", "SET_FAN_SPEED",
    "SET_HEATER_TEMPERATURE", "EXCLUDE_OBJECT_DEFINE", "EXCLUDE_OBJECT_START", "EXCLUDE_OBJECT_END",
    "RESPOND", "SET_RETRACTION",
}


class UnknownFootprint(ValueError):
    pass


def zone_grid(profile: dict[str, Any]) -> tuple[int, int] | None:
    """(columns, rows) when the printer has several bed zones this module can address."""
    zones = profile.get("bedZones")
    if zones is None:
        return None
    if not isinstance(zones, dict):
        raise ValueError("Bed heater zones must give x and y counts")
    counts = tuple(zones.get(axis, 1) for axis in "xy")
    if any(isinstance(n, bool) or not isinstance(n, int) or not 1 <= n <= MAX_ZONES_PER_AXIS for n in counts):
        raise ValueError(f"Bed heater zones must be 1 to {MAX_ZONES_PER_AXIS} along each axis")
    if counts not in ((1, 1), (2, 2)):
        raise ValueError("Bed heater zones support only a 2 × 2 layout")
    flavor = profile.get("gcodeFlavor") or "klipper"
    if counts == (1, 1):
        return None
    if flavor != "klipper" or profile.get("bedShape") == "circular":
        raise ValueError("Bed heater zones require a rectangular Klipper printer")
    return counts


def split(raw: str) -> tuple[str, str]:
    code = raw.split(";", 1)[0].strip()
    match = re.match(r"^([GM]\d+)(?=\s|[A-Za-z]|$)(.*)$", code, re.I)
    if match:
        return match.group(1).upper(), match.group(2).upper()
    parts = code.split(None, 1)
    return (parts[0].upper(), parts[1].upper() if len(parts) > 1 else "") if parts else ("", "")


class Footprint:
    def __init__(self, grid: tuple[int, int], width: float, depth: float, margin: float):
        self.columns, self.rows = grid
        self.cell_x, self.cell_y = width / self.columns, depth / self.rows
        self.margin = margin
        self.used: set[int] = set()

    def cells(self, low: float, high: float, size: float, count: int) -> range:
        # Beyond the bed's edge counts as the edge zone.
        first, last = (min(count - 1, max(0, math.floor(v / size))) for v in (low - self.margin, high + self.margin))
        return range(first, last + 1)

    def add(self, x0: float, y0: float, x1: float, y1: float) -> None:
        columns = self.cells(min(x0, x1), max(x0, x1), self.cell_x, self.columns)
        rows = self.cells(min(y0, y1), max(y0, y1), self.cell_y, self.rows)
        single = len(columns) == 1 or len(rows) == 1
        for row in rows:
            for column in columns:
                if single or self.crosses(x0, y0, x1, y1, column, row):
                    self.used.add(row * self.columns + column + 1)

    def crosses(self, x0: float, y0: float, x1: float, y1: float, column: int, row: int) -> bool:
        """Whether a segment enters a zone widened by the margin (edge zones have no outer edge)."""
        start, end = 0.0, 1.0
        for p, d, index, size, count in ((x0, x1 - x0, column, self.cell_x, self.columns),
                                         (y0, y1 - y0, row, self.cell_y, self.rows)):
            low = -math.inf if index == 0 else index * size - self.margin
            high = math.inf if index == count - 1 else (index + 1) * size + self.margin
            if d == 0:
                if not low <= p <= high:
                    return False
                continue
            enter, leave = sorted(((low - p) / d, (high - p) / d))
            start, end = max(start, enter), min(end, leave)
        return start <= end


def arc_points(x0: float, y0: float, x1: float, y1: float, words: dict[str, float], clockwise: bool):
    if "R" in words or not ("I" in words or "J" in words):
        raise UnknownFootprint("an arc without a centre offset")
    cx, cy = x0 + words.get("I", 0.0), y0 + words.get("J", 0.0)
    radius = math.hypot(x0 - cx, y0 - cy)
    a0, a1 = math.atan2(y0 - cy, x0 - cx), math.atan2(y1 - cy, x1 - cx)
    sweep = ((a0 - a1) if clockwise else (a1 - a0)) % math.tau or math.tau
    steps = max(1, math.ceil(sweep / math.radians(2)))
    sign = -1 if clockwise else 1
    for step in range(1, steps):
        angle = a0 + sign * sweep * step / steps
        yield cx + radius * math.cos(angle), cy + radius * math.sin(angle)
    yield x1, y1


def footprint(lines: Iterable[str], area: Footprint) -> set[int]:
    """The zones under every extrusion move. Raises UnknownFootprint when that can't be known."""
    x = y = None
    e, absolute, absolute_e = 0.0, True, True
    for raw in lines:
        command, rest = split(raw)
        if not command:
            continue
        # Copy and mirror modes print a second part the coordinates don't show.
        if (("COPY" in command or "MIRROR" in command) and not command.startswith("DEACTIVATE")) or (
                command == "SET_DUAL_CARRIAGE" and re.search(r"MODE\s*=\s*(COPY|MIRROR)", rest)):
            raise UnknownFootprint("copy or mirror mode")
        words = {k: float(v) for k, v in WORD.findall(rest)} if MOTION.fullmatch(command) else {}
        if command in ("G0", "G1", "G2", "G3"):
            nx, ny = (words[a] if a in words and absolute else
                      current + words[a] if a in words and current is not None else
                      None if a in words else current
                      for a, current in (("X", x), ("Y", y)))
            extruding = "E" in words and words["E"] > (e if absolute_e else 0) + 1e-5
            if "E" in words:
                e = words["E"] if absolute_e else e + words["E"]
            # A stationary extrusion can deposit material away from the next path.
            if extruding:
                if None in (x, y, nx, ny):
                    raise UnknownFootprint("extrusion from an unknown position")
                px, py = x, y
                for qx, qy in (arc_points(x, y, nx, ny, words, command == "G2") if command in ("G2", "G3") else ((nx, ny),)):
                    area.add(px, py, qx, qy)
                    px, py = qx, qy
            x, y = nx, ny
        elif command in ("G90", "G91"):
            absolute = command == "G90"
        elif command in ("M82", "M83"):
            absolute_e = command == "M82"
        elif command == "G92":
            if "X" in words or "Y" in words or not words:
                raise UnknownFootprint("G92 moves the bed coordinates")
            e = words.get("E", e)
        elif command in ("G20", "SET_GCODE_OFFSET") and (command == "G20" or re.search(r"\b[XY](_ADJUST)?\s*=", rest)):
            raise UnknownFootprint(f"{command} changes the bed coordinates")
        elif command not in STATIONARY and command != "SET_GCODE_OFFSET":
            raise UnknownFootprint(f"{command} may have an unknown extrusion footprint")
    return area.used


def number(value: float) -> str:
    return f"{value:.2f}".rstrip("0").rstrip(".")


def bed_command(raw: str) -> tuple[str, float] | None:
    """(command, temperature) of a line that heats every zone."""
    command, rest = split(raw)
    if command == "BPM_SET":
        raise ValueError("Cannot apply bed zones to G-code containing BPM_SET")
    if command == "SET_HEATER_TEMPERATURE" and re.search(r"\bHEATER\s*=\s*(?:HEATER_BED|BED)(?:\b|_)", rest):
        raise ValueError("Cannot apply bed zones to direct bed heater commands")
    if command not in ("M140", "M190"):
        return None
    words = {k: float(v) for k, v in WORD.findall(rest)}
    if words.get("S", 0) <= 0:
        return None
    if words.get("T", 0) != 0:
        raise ValueError("Cannot apply bed zones to an explicitly targeted bed temperature command")
    return command, words["S"]


def replacement(command: str, temperature: float, used: list[int], total: int) -> list[str]:
    """Unused zones off, used ones set; M190 last, as it waits for every zone that has a target."""
    lines = [f"M140 S0 T{zone}" for zone in range(1, total + 1) if zone not in used]
    heated = [f"M140 S{number(temperature)} T{zone}" for zone in used]
    if command == "M190":
        heated[-1] = f"M190 S{number(temperature)} T{used[-1]}"
    return lines + heated


def process_file(path: str | os.PathLike, profile: dict[str, Any]) -> dict[str, Any] | None:
    """Rewrite a finished file in place. None when the printer has no zones; otherwise the zones
    heated, with `reason` when every zone heats because the footprint is unknown."""
    grid = zone_grid(profile)
    if not grid:
        return None
    path = Path(path)
    total = grid[0] * grid[1]
    volume = profile.get("buildVolume") or {}
    area = Footprint(grid, float(volume.get("x", 250)), float(volume.get("y", 250)),
                     # Half an extrusion, generously: beads are under two nozzle widths.
                     float(profile.get("nozzleDiameter") or 0.4))
    options = {"encoding": "utf-8", "errors": "surrogateescape", "newline": ""}
    everything = {"total": total, "heated": list(range(1, total + 1))}
    with path.open(**options) as handle:
        for raw in handle:
            bed_command(raw)
    try:
        with path.open(**options) as handle:
            used = sorted(footprint(handle, area))
    except UnknownFootprint as error:
        return {**everything, "reason": str(error)}
    if not used:
        return {**everything, "reason": "the G-code has no identifiable extrusion footprint"}
    if len(used) == total:
        return everything
    changed = False
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".zones-", suffix=".gcode")
    try:
        with os.fdopen(fd, "w", **options) as out, path.open(**options) as handle:
            for raw in handle:
                heat = bed_command(raw)
                if not heat:
                    out.write(raw)
                    continue
                changed = True
                ending = raw[len(raw.rstrip("\r\n")):] or "\n"
                out.writelines(line + ending for line in replacement(*heat, used, total))
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
    if not changed:
        return {**everything, "reason": "the G-code has no bed temperature command"}
    return {"total": total, "heated": used}
