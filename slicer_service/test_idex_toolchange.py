"""Coordinated IDEX tool changes: real preFlight output and every sequence the processor must reject."""
import gzip
import re
from pathlib import Path

import pytest

import idex_toolchange as idex
from idex_toolchange import GUARD, MARKER, ToolchangeError, process_file, process_text

DATA = Path(__file__).with_name("testdata")
# Two boxes, perimeters on T0 and infill on T1, sliced by preFlight 1.4.1 for a Klipper IDEX printer:
# absolute E with G1 retractions, and relative E with firmware retraction (G10/G11).
FIXTURES = ["idex_absolute.gcode.gz", "idex_relative_fw.gcode.gz"]
CHANGE = re.compile(r"^IDEX_TOOLCHANGE TOOL=(\d) X=(\S+) Y=(\S+) Z=(\S+) CLEAR_Z=(\S+) ; was T\1$")
START = "G90\nM82\nG92 E0\nT0\nG1 Z.3 F600\nG1 X10 Y10 F6000\nG1 X20 Y10 E1 F1200\n"


def lines(text):
    return text.splitlines()


@pytest.mark.parametrize("name", FIXTURES)
def test_preflight_output_changes_both_ways_and_keeps_every_other_line(name):
    original = gzip.decompress((DATA / name).read_bytes()).decode()
    processed, report = process_text(original)
    assert (report.changes, report.initial, report.repeated) == (40, 1, 0)
    before, after = lines(original), lines(processed)
    # The guard goes before the first command, so it stops a print before any heater or move.
    first_command = next(i for i, line in enumerate(before) if line and not line.startswith(";"))
    assert after[first_command:first_command + 3] == idex.HEADER and before[first_command].startswith("M104 ")
    assert first_command < before.index("START_PRINT")
    after = after[:first_command] + after[first_command + 3:]
    assert len(after) == len(before)
    changed = [(b, a) for b, a in zip(before, after) if b != a]
    assert len(changed) == 40 and {b for b, _ in changed} == {"T0", "T1"}, "only real changes are rewritten"
    tools = [int(CHANGE.match(a).group(1)) for _, a in changed]
    assert tools == [1, 0] * 20, "T0 -> T1 and T1 -> T0 alternate"
    assert before[before.index("T0")] == "T0", "the startup selection stays plain"
    # Each change goes to the slicer's own next travel, at its Z.
    for index, (b, a) in enumerate(zip(before, after)):
        if b == a or not b.startswith("T"):
            continue
        _, x, y, z, clear = CHANGE.match(a).groups()
        travel = next(line for line in before[index + 1:] if re.match(r"G1 X\S+ Y\S+", line))
        assert travel.split()[1:3] == [f"X{x}", f"Y{y}"]
        assert float(clear) >= float(z)


def test_files_are_processed_once_and_written_only_when_valid(tmp_path):
    source = tmp_path / "part.gcode"
    source.write_bytes(gzip.decompress((DATA / FIXTURES[0]).read_bytes()))
    target = tmp_path / "out.gcode"
    assert process_file(source, target).changes == 40
    assert MARKER in target.read_text()
    with pytest.raises(ToolchangeError, match="already processed"):
        process_file(target)
    bad = tmp_path / "bad.gcode"
    bad.write_text(START + "T1\nG1 X40 Y10 E2\n")
    with pytest.raises(ToolchangeError):
        process_file(bad, tmp_path / "never.gcode")
    assert not (tmp_path / "never.gcode").exists() and bad.read_text().endswith("E2\n")
    assert [p.name for p in tmp_path.iterdir() if p.name.startswith(".idex-")] == []
    single = tmp_path / "single.gcode"
    single.write_text(START + "G1 X30 Y10 E2\n")
    report = process_file(single)
    assert not report.processed and single.read_text() == START + "G1 X30 Y10 E2\n", "single-tool files are left alone"


def test_startup_and_repeated_selections_stay_plain():
    text = "START_PRINT\nG90\nM82\nT1\nG1 Z.3\nT0\nG1 X10 Y10\nG1 X20 Y10 E1\nT0\nG1 X30 Y10 E2\n"
    processed, report = process_text(text)
    assert (report.changes, report.initial, report.repeated) == (0, 2, 1)
    assert processed == text and GUARD not in processed


def test_destination_includes_intermediate_moves_z_and_highest_printed_point():
    text = (START + "G1 Z5\nG1 X25 Y10 E2\nG1 Z.6\nG1 X26 Y10 E3\n"  # printed up to Z5, now at .6
            "G1 E2 F2400\nG92 E0\nT1\n; comment\nG92 E0\nM106 S255\nG1 E-.8\nG1 Z1.2\nG1 F18000\nG1 X50.5 Y-3 Z1.2\nG1 E.8\nG1 X51 Y-3 E1\n")
    processed, report = process_text(text)
    assert report.changes == 1
    change = next(line for line in lines(processed) if line.startswith("IDEX_TOOLCHANGE"))
    assert change == "IDEX_TOOLCHANGE TOOL=1 X=50.5 Y=-3 Z=1.2 CLEAR_Z=5 ; was T1"
    assert "G1 E-.8\nG1 Z1.2\nG1 F18000\nG1 X50.5 Y-3 Z1.2\nG1 E.8\n" in processed, "retraction, Z, feed and travel lines are kept"


def test_relative_extrusion_and_firmware_retraction():
    text = "G90\nM83\nT0\nG1 Z.3\nG1 X0 Y0\nG1 X5 Y0 E.5\nG10\nT1\nG10\nG1 X8 Y8\nG11\nG1 X9 Y8 E.1\nG10\nT0\nG10\nG1 X1 Y1 F300\nG11\nG1 X2 Y1 E.1\n"
    processed, report = process_text(text)
    assert report.changes == 2
    assert [line for line in lines(processed) if line.startswith("IDEX")] == [
        "IDEX_TOOLCHANGE TOOL=1 X=8 Y=8 Z=0.3 CLEAR_Z=0.3 ; was T1", "IDEX_TOOLCHANGE TOOL=0 X=1 Y=1 Z=0.3 CLEAR_Z=0.3 ; was T0"]


@pytest.mark.parametrize("tail, reason", [
    ("T1\nG1 X40\n", "must give both X and Y"),
    ("T1\nG1 X40 Y10 E2\n", "extrudes or retracts while moving"),
    ("T1\nG1 X40 Y10 E0.5\n", "extrudes or retracts while moving"),
    ("T1\nG2 X40 Y10 I5 J0 E2\n", "an arc follows T1"),
    ("T1\nG1 Z.1\nG1 X40 Y10 Z.6\n", "below the destination Z"),
    ("T1\nG91\nG1 X5 Y5\n", "relative positioning after T1"),
    ("T1\nG92 X0 Y0\nG1 X5 Y5\n", "G92 resets X/Y/Z"),
    ("T1\nPARK_T0\nG1 X5 Y5\n", "PARK_T0 after T1"),
    ("T1\nT0\nG1 X5 Y5\n", "follows T1"),
    ("T1\n", "never followed by a travel"),
    ("T1\n" + "M117 waiting\n" * (idex.MAX_WINDOW + 1) + "G1 X5 Y5\n", "no travel within"),
    ("T2\nG1 X5 Y5\n", "two tools"),
    ("T1 S1\nG1 X5 Y5\n", "with parameters"),
    ("G91\nT1\nG1 X5 Y5\n", "relative or unknown positioning"),
    ("START_MACRO\nT1\nG1 X5 Y5\n", "relative or unknown positioning"),
    ("CUSTOM_MOVE\nG90\nT1\nG1 X5 Y5\n", "not fully known"),
    ("G20\n", "inch units"),
])
def test_ambiguous_or_unsupported_sequences_are_rejected(tail, reason):
    with pytest.raises(ToolchangeError, match=re.escape(reason)):
        process_text(START + tail)


def test_rejections_name_the_line():
    with pytest.raises(ToolchangeError) as error:
        process_text(START + "T1\nG1 X40 Y10 E2\n")
    assert error.value.line == 9 and str(error.value).startswith("line 9: ")


def test_command_line(tmp_path, capsys):
    source = tmp_path / "part.gcode"
    source.write_bytes(gzip.decompress((DATA / FIXTURES[1]).read_bytes()))
    assert idex.main(["idex_toolchange.py", str(source), str(tmp_path / "out.gcode")]) == 0
    assert "40 tool changes coordinated" in capsys.readouterr().out
    assert idex.main(["idex_toolchange.py", str(tmp_path / "out.gcode")]) == 1
    assert "already processed" in capsys.readouterr().err
