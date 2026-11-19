"""Extruder assignment for preFlight jobs, by feature.

Each kind of extrusion is printed by one tool, and preFlight inserts a tool change wherever
the G-code moves between features printed by different tools, including within a layer.

`print_extruder` is the model's tool: walls, infill and solid infill use it unless
`perimeter_extruder`, `infill_extruder` or `solid_infill_extruder` names another.
`support_extruder` prints support material and raft; `support_interface_extruder` prints
the interface layers between support and model and defaults to the support tool. Without a
support tool, support uses 0, preFlight's "current extruder", which avoids extra tool
changes (preFlight's own default of 1 would always use the first nozzle).
"""
from __future__ import annotations

import math
from typing import Any

# Request setting -> the preFlight config key it sets.
MODEL_FEATURES = {"perimeter_extruder": "perimeter_extruder", "infill_extruder": "infill_extruder",
                  "solid_infill_extruder": "solid_infill_extruder"}
SUPPORT_FEATURES = {"support_extruder": "support_material_extruder",
                    "support_interface_extruder": "support_material_interface_extruder"}
SETTINGS = ("print_extruder", *MODEL_FEATURES, *SUPPORT_FEATURES)
LABELS = {"print_extruder": "Print extruder", "perimeter_extruder": "Wall extruder", "infill_extruder": "Infill extruder",
          "solid_infill_extruder": "Solid infill extruder", "support_extruder": "Support extruder",
          "support_interface_extruder": "Support interface extruder"}
# Kept for callers that check which config keys this module owns.
REGION_EXTRUDER_KEYS = tuple(MODEL_FEATURES.values())
SUPPORT_EXTRUDER_KEYS = tuple(SUPPORT_FEATURES.values())


def _whole(value: Any, low: int, high: int, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or int(value) != value or not low <= value <= high:
        raise ValueError(f"{name} must be a whole number from {low} to {high}")
    return int(value)


def _tool(params: dict[str, Any], key: str, extruder_count: int) -> int | None:
    return _whole(params[key], 1, extruder_count, LABELS[key]) if key in params else None


def print_extruder(params: dict[str, Any], extruder_count: int) -> int:
    return _tool(params, "print_extruder", extruder_count) or 1


def uses_extruder_settings(params: dict[str, Any]) -> bool:
    # Old layer ranges are included so they are refused rather than silently ignored.
    return any(key in params for key in (*SETTINGS, "extruder_layer_ranges"))


def region_settings(params: dict[str, Any], extruder_count: int) -> dict[str, str]:
    """preFlight config keys assigning a tool to every model and support feature."""
    if "extruder_layer_ranges" in params:
        raise ValueError("Extruder layer ranges are no longer supported; assign extruders by feature instead")
    model = print_extruder(params, extruder_count)
    config = {key: str(_tool(params, setting, extruder_count) or model) for setting, key in MODEL_FEATURES.items()}
    support = _tool(params, "support_extruder", extruder_count)
    interface = _tool(params, "support_interface_extruder", extruder_count)
    config["support_material_extruder"] = str(support or 0)
    config["support_material_interface_extruder"] = str(interface or support or 0)
    return config
