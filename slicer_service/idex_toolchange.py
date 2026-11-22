"""Coordinated IDEX tool changes for preFlight G-code (Fleet protocol 1).

The printer's T0/T1 macros can't see where the slicer goes next. After a tool change preFlight
forgets the nozzle position and travels straight to the next start point at layer height, so a
macro that returns the incoming nozzle to the outgoing nozzle's last XY and lowers there leaves
that travel crossing the part. preFlight's toolchange_gcode placeholders don't include the next
position (only previous_extruder, next_extruder, layer_num, layer_z, toolchange_z, max_layer_z),
so this post-processor supplies it.

Each real mid-print change `Tn` becomes

    IDEX_TOOLCHANGE TOOL=n X=<next X> Y=<next Y> Z=<next Z> CLEAR_Z=<highest printed Z>

and the Klipper macro (fleet IDEX include, protocol 1) lifts above everything printed so far,
parks the outgoing carriage, moves the incoming nozzle straight from park to the destination while
raised, and lowers to the destination Z. Every other line is kept byte for byte, so positioning and
extrusion modes, feed rates, retractions, layer Z changes and the slicer's own travel (now a
zero-length move that still sets its feed rate) behave as before. No priming is added.

Selections before the first extrusion (startup) and re-selections of the tool already in use are
left as they are. Anything the processor can't prove safe is rejected with the line number rather
than rewritten: unknown positions or modes, relative positioning, a first move that extrudes or
arcs, Z dips below the destination before the travel, commands that could move the head, more
than two tools, inch units or a file processed before.

A processed file starts with a guard that fails on printers without the protocol 1 macros:
Klipper only warns about unknown commands, but SET_GCODE_VARIABLE errors on an unknown variable,
which stops the print before it heats or moves.

Command line (existing files):  python3 idex_toolchange.py input.gcode [output.gcode]
"""
from __future__ import annotations

import math
import os
import re
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

PROTOCOL = 1
MARKER = f"; fleet_idex_toolchange = {PROTOCOL}"
GUARD = f"SET_GCODE_VARIABLE MACRO=_IDEX_STATE VARIABLE=toolchange_protocol VALUE={PROTOCOL}"
HEADER = [MARKER,
          "; Requires the Fleet IDEX tool-change macros (protocol 1); the next line stops the print on printers without them.",
          GUARD]
# Lines a slicer may put between a tool change and its travel: comments, E resets and moves that
# don't move the head. A long gap means something unexpected; reject rather than search on.
MAX_WINDOW = 200

# Commands that neither move the head nor change positioning state. Anything else outside a
# tool-change window makes the position and modes unknown; inside a window it is rejected.
STATELESS = {
    "M104", "M109", "M140", "M190", "M141", "M191", "M106", "M107", "M204", "M205", "M220", "M221",
    "M117", "M73", "M400", "M486", "G4", "G10", "G11", "M900",
    "SET_PRESSURE_ADVANCE", "SET_VELOCITY_LIMIT", "SET_PRINT_STATS_INFO", "SET_FAN_SPEED",
    "SET_HEATER_TEMPERATURE", "EXCLUDE_OBJECT_DEFINE", "EXCLUDE_OBJECT_START", "EXCLUDE_OBJECT_END",
    "RESPOND", "M118", "SET_RETRACTION",
}
TOOL = re.compile(r"T(\d+)")
TRADITIONAL = re.compile(r"[A-Z]\d+(?:\.\d+)?")
WORD = re.compile(r"([A-Z])\s*([-+]?(?:\d+\.?\d*|\.\d+))")


class ToolchangeError(ValueError):
    def __init__(self, line: int, reason: str):
        super().__init__(f"line {line}: {reason}")
        self.line, self.reason = line, reason


@dataclass
class Report:
    changes: int = 0          # tool changes rewritten
    initial: int = 0          # startup selections left as they are
    repeated: int = 0         # re-selections of the active tool left as they are
    replacements: dict[int, str] = field(default_factory=dict)  # 1-based line -> new line

    @property
    def processed(self) -> bool:
        return self.changes > 0


def split(raw: str) -> tuple[str, str, dict[str, float]]:
    """(command, rest, numeric words) of a line without its comment; ('', '', {}) for none."""
    code = raw.split(";", 1)[0].strip()
    if not code:
        return "", "", {}
    head, _, rest = code.partition(" ")
    command = head.upper()
    if not TRADITIONAL.fullmatch(command):
        return command, rest, {}
    if "." in command:  # G1.1 and the like are not plain moves
        return command, rest, {}
    words = {letter: float(value) for letter, value in WORD.findall(rest.upper())}
    return command, rest, words


def number(value: float) -> str:
    text = f"{value:.4f}".rstrip("0").rstrip(".")
    return "0" if text in ("-0", "") else text


class State:
    """Positioning state in G-code coordinates as the slicer intends it (None = unknown)."""

    def __init__(self) -> None:
        self.x = self.y = self.z = None
        self.e = 0.0
        self.absolute = True       # Klipper starts in G90 and M82
        self.absolute_e = True
        self.tool: int | None = None
        self.printed_z: float | None = None   # highest Z any extrusion has reached
        self.extruded = False

    def unknown(self) -> None:
        self.x = self.y = self.z = None
        self.absolute = self.absolute_e = None

    def target(self, words: dict[str, float]) -> tuple[float | None, float | None, float | None]:
        out = []
        for axis in "XYZ":
            current = getattr(self, axis.lower())
            if axis not in words:
                out.append(current)
            elif self.absolute:
                out.append(words[axis])
            elif self.absolute is False and current is not None:
                out.append(current + words[axis])
            else:
                out.append(None)
        return tuple(out)

    def extrudes(self, words: dict[str, float]) -> bool:
        if "E" not in words:
            return False
        if self.absolute_e is None:
            return True  # can't tell; callers treat it as extruding
        return words["E"] > (self.e if self.absolute_e else 0) + 1e-5

    def apply(self, command: str, words: dict[str, float], line: int) -> None:
        if command in ("G0", "G1", "G2", "G3"):
            x, y, z = self.target(words)
            extruding = self.extrudes(words)
            if extruding:
                if z is None:
                    raise ToolchangeError(line, "extrusion at an unknown Z; the printed height can't be tracked")
                self.printed_z = z if self.printed_z is None else max(self.printed_z, z)
                self.extruded = True
            if "E" in words and self.absolute_e is not None:
                self.e = words["E"] if self.absolute_e else self.e + words["E"]
            self.x, self.y, self.z = x, y, z
        elif command == "G90":
            self.absolute = True
        elif command == "G91":
            self.absolute = False
        elif command == "M82":
            self.absolute_e = True
        elif command == "M83":
            self.absolute_e = False
        elif command == "G92":
            if not words:
                raise ToolchangeError(line, "G92 without axes resets every axis; not supported")
            for axis in "XYZ":
                if axis in words:
                    setattr(self, axis.lower(), words[axis])
            if "E" in words:
                self.e = words["E"]
        elif command == "G28":
            self.x = self.y = self.z = None
        elif command == "G20":
            raise ToolchangeError(line, "inch units (G20) are not supported")


def analyze(lines: Iterable[str]) -> Report:
    """Validate a file and work out each tool change's replacement. Raises ToolchangeError."""
    report = Report()
    state = State()
    window: dict | None = None  # the tool change waiting for its first XY move

    def finish(number_: int, words: dict[str, float]) -> None:
        nonlocal window
        w = window
        x, y, z = state.target(words)
        if "X" not in words or "Y" not in words:
            raise ToolchangeError(number_, f"the first move after T{w['tool']} (line {w['line']}) must give both X and Y")
        if state.extrudes(words) or "E" in words:
            raise ToolchangeError(number_, f"the first move after T{w['tool']} (line {w['line']}) extrudes or retracts while moving")
        if x is None or y is None or z is None:
            raise ToolchangeError(number_, f"the destination after T{w['tool']} (line {w['line']}) is not fully known")
        for low_line, low_z in w["z_moves"]:
            if low_z < z - 1e-6:
                raise ToolchangeError(low_line, f"Z {number(low_z)} before the travel after T{w['tool']} is below the destination Z {number(z)}")
        clear = max(value for value in (state.printed_z, w["z"], z) if value is not None)
        report.replacements[w["line"]] = (f"IDEX_TOOLCHANGE TOOL={w['tool']} X={number(x)} Y={number(y)} Z={number(z)} "
                                          f"CLEAR_Z={number(clear)} ; was {w['raw'].strip()}")
        report.changes += 1
        window = None

    for index, raw in enumerate(lines, start=1):
        if raw.startswith(MARKER):
            raise ToolchangeError(index, "this file was already processed for coordinated IDEX tool changes")
        command, rest, words = split(raw)
        if not command:
            continue

        tool = TOOL.fullmatch(command)
        if window is not None:
            if tool:
                raise ToolchangeError(index, f"T{tool.group(1)} follows T{window['tool']} (line {window['line']}) before any travel")
            if index - window["line"] > MAX_WINDOW:
                raise ToolchangeError(window["line"], f"no travel within {MAX_WINDOW} lines after T{window['tool']}")
            if command in ("G0", "G1") and ("X" in words or "Y" in words):
                if state.absolute is not True:
                    raise ToolchangeError(index, f"relative or unknown positioning at the travel after T{window['tool']}")
                finish(index, words)
                state.apply(command, words, index)
                continue
            if command in ("G0", "G1"):
                if state.absolute is not True and "Z" in words:
                    raise ToolchangeError(index, f"relative or unknown positioning before the travel after T{window['tool']}")
                if "Z" in words:
                    window["z_moves"].append((index, words["Z"]))
                state.apply(command, words, index)
                continue
            if command in ("G2", "G3"):
                raise ToolchangeError(index, f"an arc follows T{window['tool']} (line {window['line']}) before any travel")
            if command == "G92" and any(axis in words for axis in "XYZ"):
                raise ToolchangeError(index, f"G92 resets X/Y/Z after T{window['tool']} (line {window['line']})")
            if command in ("G91",):
                raise ToolchangeError(index, f"relative positioning after T{window['tool']} (line {window['line']})")
            if command in ("G92", "G90", "M82", "M83") or command in STATELESS:
                state.apply(command, words, index)
                continue
            raise ToolchangeError(index, f"{command} after T{window['tool']} (line {window['line']}) may move the head before its travel; not supported")

        if tool:
            if rest.strip():
                raise ToolchangeError(index, f"{raw.strip()}: tool selections with parameters are not supported")
            selected = int(tool.group(1))
            if selected > 1:
                raise ToolchangeError(index, f"T{selected}: this IDEX protocol has two tools (T0 and T1)")
            if not state.extruded:
                report.initial += 1          # startup: nothing printed to collide with
            elif selected == state.tool:
                report.repeated += 1         # no carriage change
            else:
                if state.absolute is not True:
                    raise ToolchangeError(index, f"T{selected} with relative or unknown positioning; not supported")
                window = {"tool": selected, "line": index, "raw": raw, "z": state.z, "z_moves": []}
            state.tool = selected
            continue

        if command in ("G0", "G1", "G2", "G3", "G90", "G91", "M82", "M83", "G92", "G28", "G20", "G21") or command in STATELESS:
            state.apply(command, words, index)
        else:
            # A macro or command that may move the head or change modes (START_PRINT, PAUSE, ...).
            state.unknown()

    if window is not None:
        raise ToolchangeError(window["line"], f"T{window['tool']} is never followed by a travel")
    return report


def rewrite(lines: Iterable[str], report: Report) -> Iterable[str]:
    """The processed file: the guard before the first command, each change replaced."""
    guarded = not report.processed
    for index, raw in enumerate(lines, start=1):
        if not guarded and split(raw)[0]:
            yield from (line + "\n" for line in HEADER)
            guarded = True
        replacement = report.replacements.get(index)
        if replacement is None:
            yield raw
        else:
            yield replacement + ("\n" if raw.endswith("\n") else "")


def process_text(text: str) -> tuple[str, Report]:
    lines = text.splitlines(keepends=True)
    report = analyze(lines)
    return "".join(rewrite(lines, report)), report


def process_file(source: str | os.PathLike, destination: str | os.PathLike | None = None) -> Report:
    """Process a G-code file (in place when no destination is given). Nothing is written unless
    the whole file is valid; unchanged files (no real tool changes) are left as they are."""
    source = Path(source)
    destination = Path(destination) if destination else source
    with source.open(encoding="utf-8", errors="surrogateescape", newline="") as handle:
        report = analyze(handle)
    if not report.processed:
        if destination != source:
            destination.write_bytes(source.read_bytes())
        return report
    fd, temporary = tempfile.mkstemp(dir=destination.parent, prefix=".idex-", suffix=".gcode")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", errors="surrogateescape", newline="") as out, \
                source.open(encoding="utf-8", errors="surrogateescape", newline="") as handle:
            out.writelines(rewrite(handle, report))
        os.replace(temporary, destination)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
    return report


def main(argv: list[str]) -> int:
    if len(argv) not in (2, 3) or argv[1] in ("-h", "--help"):
        print(__doc__.strip().splitlines()[0] + "\n\nUsage: idex_toolchange.py input.gcode [output.gcode]\n"
              "Writes output.gcode (or replaces input.gcode) only when the whole file is valid.", file=sys.stderr)
        return 2
    try:
        report = process_file(argv[1], argv[2] if len(argv) == 3 else None)
    except ToolchangeError as error:
        print(f"Rejected: {error}", file=sys.stderr)
        return 1
    print(f"{report.changes} tool changes coordinated, {report.initial} startup and {report.repeated} repeated selections left as they are"
          + ("" if report.processed else "; no changes needed, file left as it is"))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
