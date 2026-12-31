import tempfile
import unittest
from pathlib import Path

import bed_zones

BFP = {"bedZones": {"x": 2, "y": 2}, "buildVolume": {"x": 800, "y": 800, "z": 800},
       "nozzleDiameter": 0.4, "gcodeFlavor": "klipper"}


def run(body, profile=BFP, start="M190 S60\nSTART_PRINT BED_TEMP=60\nM83\n"):
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "a.gcode"
        path.write_text(start + body + "M140 S0\nEND_PRINT\n")
        return bed_zones.process_file(path, profile), path.read_text()


def line(x0, y0, x1, y1):
    return f"G1 X{x0} Y{y0} F9000\nG1 X{x1} Y{y1} E1\n"


class BedZoneTests(unittest.TestCase):
    def test_each_quadrant_heats_only_its_zone(self):
        for zone, (x, y) in enumerate(((100, 100), (500, 100), (100, 500), (500, 500)), start=1):
            report, text = run(line(x, y, x + 50, y))
            self.assertEqual(report, {"total": 4, "heated": [zone]})
            off = "".join(f"M140 S0 T{other}\n" for other in range(1, 5) if other != zone)
            self.assertTrue(text.startswith(off + f"M190 S60 T{zone}\nSTART_PRINT"), text)
            self.assertIn("M140 S0\nEND_PRINT", text)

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

    def test_travels_and_retractions_do_not_heat(self):
        report, _ = run("G1 X700 Y700\nG1 E1\nG1 E-1\n" + line(10, 10, 20, 20) + "G1 X700 Y10\nG1 X690 Y10 E-0.5\n")
        self.assertEqual(report["heated"], [1])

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
        self.assertEqual(run("DEACTIVATE_COPY_MIRROR\n" + line(10, 10, 20, 10))[0]["heated"], [1])

    def test_printers_without_zones_are_untouched(self):
        for profile in ({}, {**BFP, "bedZones": {"x": 1, "y": 1}}, {**BFP, "gcodeFlavor": "marlin"}):
            report, text = run(line(10, 10, 20, 10), profile)
            self.assertIsNone(report)
            self.assertTrue(text.startswith("M190 S60\n"))
        with self.assertRaises(ValueError):
            bed_zones.zone_grid({"bedZones": {"x": 0, "y": 2}})


if __name__ == "__main__":
    unittest.main()
