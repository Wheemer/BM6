"""Editable voltage-to-state-of-charge curves for BM6 batteries."""

from __future__ import annotations

import json
import logging
import math
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

CURVE_FILE = "battery_curves.json"
VoltageCurve = tuple[tuple[float, float], ...]
VoltageCurves = dict[str, dict[str, VoltageCurve]]
_CURVES: VoltageCurves | None = None


def _curve_file_path() -> Path:
    """Return the editable BM6 battery curve file path."""
    return Path(__file__).with_name(CURVE_FILE)


def _read_battery_curves() -> VoltageCurves | None:
    """Validate the entire editable file before publishing any curve."""
    try:
        raw = json.loads(_curve_file_path().read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or not isinstance(raw.get("curves"), dict):
            raise ValueError("Expected a curves object")
        curves: VoltageCurves = {}
        for voltage, types in raw["curves"].items():
            if not isinstance(types, dict) or not types:
                raise ValueError(f"No curves for {voltage}")
            curves[voltage] = {}
            for chemistry, points in types.items():
                if not isinstance(points, list) or len(points) < 2:
                    raise ValueError(f"Curve {chemistry} needs at least two points")
                curve = []
                for point in points:
                    if not isinstance(point, list) or len(point) != 2:
                        raise ValueError(f"Invalid curve point for {chemistry}")
                    v, p = map(float, point)
                    if (
                        not math.isfinite(v)
                        or not math.isfinite(p)
                        or v <= 0
                        or not 0 <= p <= 100
                    ):
                        raise ValueError(f"Invalid voltage/percentage for {chemistry}")
                    curve.append((v, p))
                curve.sort(reverse=True)
                if any(
                    v1 <= v2 or p1 < p2 for (v1, p1), (v2, p2) in zip(curve, curve[1:])
                ):
                    raise ValueError(
                        f"Curve {chemistry} must have unique voltages and monotonic percentages"
                    )
                curves[voltage][chemistry] = tuple(curve)
        if not curves:
            raise ValueError("No battery curves")
        return curves
    except (OSError, ValueError, TypeError) as err:
        _LOGGER.warning("BM6 curve file rejected; keeping last valid curves: %s", err)
        return None


async def async_load_battery_curves(hass: "HomeAssistant") -> bool:
    """Refresh JSON on each poll, outside the event loop, without a reload."""
    global _CURVES
    curves = await hass.async_add_executor_job(_read_battery_curves)
    if curves is None:
        if _CURVES is None:
            raise ValueError("BM6 has no valid battery curve file")
        return False
    changed = curves != _CURVES
    _CURVES = curves
    return changed


def load_battery_curves() -> VoltageCurves:
    """Return editable battery curves loaded during BM6 setup."""
    if _CURVES is None:
        _LOGGER.debug("BM6 battery curves have not been loaded yet")
        return {}
    return _CURVES


def available_battery_voltages() -> list[str]:
    """Return battery voltages that have at least one configured curve."""
    return list(load_battery_curves())


def available_battery_types(voltage: str | None) -> list[str]:
    """Return battery types that have a configured curve for a voltage."""
    curves = load_battery_curves()
    if voltage in curves:
        return list(curves[voltage])
    if curves:
        first_voltage = next(iter(curves))
        return list(curves[first_voltage])
    return []


def get_battery_curve(voltage: str, battery_type: str) -> VoltageCurve | None:
    """Return the configured battery curve for a voltage and type."""
    return load_battery_curves().get(voltage, {}).get(battery_type)
