import tempfile
import unittest
from pathlib import Path

import bed_zones

BFP = {"bedZones": {"x": 2, "y": 2}, "buildVolume": {"x": 800, "y": 800, "z": 800},
       "nozzleDiameter": 0.4, "gcodeFlavor": "klipper"}


def run(body, profile=BFP, start="M190 S60\nM83\n"):
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "a.gcode"
        path.write_text(start + body + "M140 S0\n")
        return bed_zones.process_file(path, profile), path.read_text()


def line(x0, y0, x1, y1):
    return f"G1 X{x0} Y{y0} F9000\nG1 X{x1} Y{y1} E1\n"


class BedZoneTests(unittest.TestCase):
    def test_each_quadrant_heats_only_its_zone(self):
        for zone, (x, y) in enumerate(((100, 100), (500, 100), (100, 500), (500, 500)), start=1):
            report, text = run(line(x, y, x + 50, y))
            self.assertEqual(report, {"total": 4, "heated": [zone]})
            off = "".join(f"M140 S0 T{other}\n" for other in range(1, 5) if other != zone)
            self.assertTrue(text.startswith(off + f"M190 S60 T{zone}\nM83"), text)
            self.assertTrue(text.endswith("M140 S0\n"))

    def test_several_zones_are_set_before_waiting(self):
        report, text = run(line(350, 100, 450, 100) + "M140 S55\n")
        self.assertEqual(report["heated"], [1, 2])
        self.assertIn("M140 S60 T1\nM190 S60 T2\n", text)
        self.assertIn("M140 S55 T1\nM140 S55 T2\n", text)

    def test_boundary_width_diagonals_and_all_zones(self):
        self.assertEqual(run(line(399.8, 10, 399.8, 50))[0]["heated"], [1, 2])
        self.assertEqual(run(line(100, 10, 700, 500))[0]["heated"], [1, 2, 4])
        report, text = run(line(100, 100, 700, 100) + line(100, 700, 700, 700))
        self.assertEqual(report["heated"], [1, 2, 3, 4])
        self.assertTrue(text.startswith("M190 S60\n"), "left as sliced")

    def test_compact_commands_select_crossed_zones(self):
        report, text = run("G1X350Y100\nG1X450Y100E1\n", start="M190S60\nM83\n")
        self.assertEqual(report["heated"], [1, 2])
        self.assertIn("M190 S60 T2", text)

    def test_travels_and_retractions_do_not_heat(self):
        report, _ = run("G1 X700 Y700\nG1 E1\nG1 E-1\n" + line(10, 10, 20, 20) + "G1 X700 Y10\nG1 X690 Y10 E-0.5\n")
        self.assertEqual(report["heated"], [1, 4])
        report, _ = run("G1 E1\n" + line(10, 10, 20, 20))
        self.assertEqual(report["heated"], [1, 2, 3, 4])
        self.assertIn("unknown position", report["reason"])

    def test_arcs_relative_moves_and_absolute_extrusion(self):
        # A counterclockwise half circle below (390, 100) bulges to x 410.
        self.assertEqual(run("G1 X390 Y80\nG3 X390 Y120 I0 J20 E1\n")[0]["heated"], [1, 2])
        self.assertEqual(run("G1 X390 Y80\nG2 X390 Y120 I0 J20 E1\n")[0]["heated"], [1])
        self.assertEqual(run("G1 X390 Y80\nG91\nG1 X20 E1\nG90\n")[0]["heated"], [1, 2])
        self.assertEqual(run("M82\nG92 E0\nG1 X10 Y10\nG1 X20 E5\nG1 X700 E4\n")[0]["heated"], [1])

    def test_unknown_footprints_heat_every_zone(self):
        for body in ("ACTIVATE_COPY_MODE\n" + line(10, 10, 20, 10),
                     "SET_DUAL_CARRIAGE CARRIAGE=1 MODE=MIRROR\n" + line(10, 10, 20, 10),
                     line(10, 10, 20, 10) + "PRIME\nG1 X30 E1\n",
                     "G1 X10 Y10\nG92 X0\n"):
            report, text = run(body)
            self.assertEqual(report["heated"], [1, 2, 3, 4], body)
            self.assertIn("reason", report)
            self.assertTrue(text.startswith("M190 S60\n"))
        for command in ("START_PRINT BED_TEMP=60", "DEACTIVATE_COPY_MIRROR", "PRIME"):
            report, text = run(line(10, 10, 20, 10) + command + "\n" + line(30, 30, 40, 30))
            self.assertEqual(report["heated"], [1, 2, 3, 4])
            self.assertIn(command.split()[0], report["reason"])
            self.assertTrue(text.startswith("M190 S60\n"))

    def test_explicit_heater_target_is_rejected(self):
        for body in (line(10, 10, 20, 10), "", "ACTIVATE_COPY_MODE\n" + line(10, 10, 20, 10),
                     line(100, 100, 700, 100) + line(100, 700, 700, 700)):
            with self.assertRaisesRegex(ValueError, "explicitly targeted"):
                run(body + "M140 S60 T2\n")

    def test_bpm_set_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "BPM_SET"):
            run(line(10, 10, 20, 10) + "BPM_SET Z=ALL S=60\n")

    def test_direct_bed_heater_command_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "direct bed heater"):
            run(line(10, 10, 20, 10) + "SET_HEATER_TEMPERATURE HEATER=heater_bed_FL TARGET=60\n")
        report, _ = run(line(10, 10, 20, 10) + "SET_HEATER_TEMPERATURE HEATER=extruder TARGET=200\n")
        self.assertEqual(report["heated"], [1])

    def test_empty_footprint_reports_all_zone_fallback(self):
        report, text = run("")
        self.assertEqual(report["heated"], [1, 2, 3, 4])
        self.assertIn("no identifiable extrusion footprint", report["reason"])
        self.assertTrue(text.startswith("M190 S60\n"))

    def test_printers_without_zones_are_untouched(self):
        for profile in ({}, {**BFP, "bedZones": {"x": 1, "y": 1}}):
            report, text = run(line(10, 10, 20, 10), profile)
            self.assertIsNone(report)
            self.assertTrue(text.startswith("M190 S60\n"))
        for extra in ({"gcodeFlavor": "marlin"}, {"bedShape": "circular"}):
            with self.assertRaisesRegex(ValueError, "rectangular Klipper"):
                bed_zones.zone_grid({**BFP, **extra})
        with self.assertRaises(ValueError):
            bed_zones.zone_grid({"bedZones": {"x": 0, "y": 2}})
        for zones in ({"x": 3, "y": 2}, {"x": 1, "y": 2}, {"x": 2, "y": 1}, {"x": 4, "y": 1}):
            with self.assertRaisesRegex(ValueError, "2 × 2 layout"):
                bed_zones.zone_grid({"bedZones": zones})


if __name__ == "__main__":
    unittest.main()
