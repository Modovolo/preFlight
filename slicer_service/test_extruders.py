"""Extruder assignment by feature: the config keys that tell preFlight which tool prints what."""
import pytest

import extruders
from app import generate_preflight_config


def parse(text):
    return dict(line.split(" = ", 1) for line in text.strip().splitlines())


PROFILE = {"buildVolume": {"x": 220, "y": 220, "z": 250}, "extruderCount": 3}
FEATURE_KEYS = ("perimeter_extruder", "infill_extruder", "solid_infill_extruder",
                "support_material_extruder", "support_material_interface_extruder")


def tools(config):
    return tuple(config[key] for key in FEATURE_KEYS)


def test_print_extruder_prints_the_model_and_support_follows_the_current_tool():
    # 0 is preFlight's "current extruder"; its default of 1 would print supports with the first nozzle.
    assert tools(parse(generate_preflight_config({"print_extruder": 2}, PROFILE))) == ("2", "2", "2", "0", "0")


def test_support_extruder_prints_all_support_and_interface_with_that_nozzle():
    config = parse(generate_preflight_config({"print_extruder": 1, "support_extruder": 2, "enable_support": True}, PROFILE))
    assert tools(config) == ("1", "1", "1", "2", "2")
    assert tools(parse(generate_preflight_config({"support_extruder": 3}, PROFILE)))[0] == "1", "the model defaults to extruder 1"


def test_each_feature_can_have_its_own_tool_so_changes_can_fall_within_a_layer():
    params = {"print_extruder": 1, "infill_extruder": 2, "solid_infill_extruder": 2, "support_extruder": 3, "support_interface_extruder": 1}
    assert tools(parse(generate_preflight_config(params, PROFILE))) == ("1", "2", "2", "3", "1")
    assert tools(parse(generate_preflight_config({"perimeter_extruder": 3}, PROFILE))) == ("3", "1", "1", "0", "0")


def test_requests_without_extruder_settings_keep_preflight_defaults():
    config = parse(generate_preflight_config({}, PROFILE))
    assert not set(FEATURE_KEYS) & set(config)


@pytest.mark.parametrize("key", extruders.SETTINGS)
@pytest.mark.parametrize("value", [0, 4, 1.5, True, "2", None])
def test_invalid_extruders_are_rejected_by_name(key, value):
    with pytest.raises(ValueError, match=extruders.LABELS[key]):
        generate_preflight_config({key: value}, PROFILE)


def test_layer_ranges_are_refused_rather_than_ignored():
    with pytest.raises(ValueError, match="assign extruders by feature"):
        generate_preflight_config({"extruder_layer_ranges": [{"from_layer": 1, "to_layer": 2, "extruder": 2}]}, PROFILE)


def test_each_extruder_gets_its_own_filament_temperature_cooling_and_retraction():
    params = {"nozzle_temp": 210, "nozzle_temps": [210, 210, 210], "filament_type": "PLA", "min_fan_speed": 100, "max_fan_speed": 100,
              "retract_length": 0.8, "retract_speed": 35, "retract_lift": 0.2,
              "extruder_filaments": [{"filament_type": "PLA", "nozzle_temp": 210},
                                     {"filament_type": "PVA", "nozzle_temp": 215, "min_fan_speed": 50, "max_fan_speed": 80, "retract_length": 1.5},
                                     {"filament_type": "FLEX", "nozzle_temp": 225, "retract_speed": 20, "retract_lift": 0}]}
    config = parse(generate_preflight_config(params, PROFILE))
    assert config["temperature"] == config["first_layer_temperature"] == "210,215,225"
    assert config["filament_type"] == "PLA;PVA;FLEX"
    assert (config["min_fan_speed"], config["max_fan_speed"]) == ("100,50,100", "100,80,100"), "unset values fall back to the shared ones"
    assert (config["retract_length"], config["retract_speed"], config["retract_lift"]) == ("0.8,1.5,0.8", "35,35,20", "0.2,0.2,0")


def test_without_extruder_filaments_every_extruder_shares_the_filament_settings():
    config = parse(generate_preflight_config({"nozzle_temps": [200, 200, 200], "filament_type": "PETG", "retract_length": 1}, PROFILE))
    assert (config["temperature"], config["filament_type"], config["retract_length"]) == ("200,200,200", "PETG;PETG;PETG", "1,1,1")


@pytest.mark.parametrize("value", [{"nozzle_temp": 200}, [1], "PLA"])
def test_malformed_extruder_filaments_are_rejected(value):
    with pytest.raises(ValueError, match="Extruder filaments"):
        generate_preflight_config({"extruder_filaments": value}, PROFILE)
