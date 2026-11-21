"""Engine settings (params["config"]) are checked against the settings catalog and written safely."""
import pytest

from app import generate_preflight_config
from engine_config import CATALOG, OPTIONS, engine_config


def parse(text):
    return dict(line.split(" = ", 1) for line in text.strip().splitlines())


def lines(config, extruders=1):
    return engine_config({"config": config}, extruders)


def test_each_type_is_written_in_preflight_syntax():
    assert lines({
        "fill_pattern": "gyroid", "perimeters": 4, "ironing": True, "external_perimeter_speed": 35.5,
        "fill_density": 15, "top_solid_infill_speed": "60%", "infill_anchor": 2.5,
        "thumbnails": "48x48/PNG", "before_layer_gcode": ";layer\nG92 E0",
    }) == {
        "fill_pattern": "gyroid", "perimeters": "4", "ironing": "1", "external_perimeter_speed": "35.5",
        "fill_density": "15%", "top_solid_infill_speed": "60%", "infill_anchor": "2.5",
        "thumbnails": "48x48/PNG", "before_layer_gcode": ";layer\\nG92 E0",
    }


def test_per_extruder_values_accept_a_list_one_value_or_preflights_text():
    assert lines({"retract_before_travel": [1, 2.5]}, 2)["retract_before_travel"] == "1,2.5"
    assert lines({"wipe": True}, 3)["wipe"] == "1,1,1"
    assert lines({"machine_max_acceleration_x": "9000,1000"})["machine_max_acceleration_x"] == "9000,1000"
    assert lines({"extruder_offset": [[0, 0], [20.5, -1]]}, 2)["extruder_offset"] == "0x0,20.5x-1"
    assert lines({"start_filament_gcode": ["; one", 'M117 "two"\nG4']}, 2)["start_filament_gcode"] == '"; one";"M117 \\"two\\"\\nG4"'


def test_limits_choices_and_types_are_enforced():
    for config, message in (({"perimeters": 2.5}, "whole number"), ({"perimeters": -1}, "at least 0"),
                            ({"fill_pattern": "spiral"}, "one of"), ({"ironing": "yes"}, "on or off"),
                            ({"external_perimeter_speed": float("nan")}, "number"), ({"retract_before_travel": []}, "values"),
                            ({"before_layer_gcode": "x" * 20001}, "longer")):
        with pytest.raises(ValueError, match=message):
            lines(config)


def test_unknown_blocked_and_malformed_keys_are_refused():
    for key in ("post_process", "output_filename_format", "binary_gcode", "printhost_apikey", "not_a_setting", "layer_height\nx", "Fill"):
        with pytest.raises(ValueError, match="Unsupported engine setting"):
            lines({key: "1"})
    assert not set(CATALOG["blocked"]) & set(OPTIONS), "blocked keys never reach the catalog"


def test_engine_settings_override_fleets_and_cannot_add_lines():
    config = parse(generate_preflight_config({"print_speed": 60, "config": {
        "perimeter_speed": 45, "layer_gcode": "G1 Z5\npost_process = /bin/sh"}}, {"extruderCount": 1}))
    assert config["perimeter_speed"] == "45" and config["infill_speed"] == "60"
    assert "post_process" not in config, "a value's newline can't start another setting"
    assert config["layer_gcode"] == "G1 Z5\\npost_process = /bin/sh"


def test_requests_without_engine_settings_are_unchanged():
    assert engine_config({}, 1) == {}
    with pytest.raises(ValueError, match="object"):
        engine_config({"config": ["perimeters"]}, 1)
