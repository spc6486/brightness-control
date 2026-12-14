"""Optional power detection and settings migration. No GTK or UPS dependencies."""

import json
import time
from pathlib import Path

DEFAULT_PROFILE = {
    "brightness": 100,
    "auto_dim_enabled": False,
    "auto_dim_minutes": 5,
    "hdmi_off_delay_minutes": 2,
    "min_brightness": 10,
}
LIMITS = {"brightness": (0, 100), "auto_dim_minutes": (1, 60),
          "hdmi_off_delay_minutes": (0, 30), "min_brightness": (1, 50)}
NAMES = ("ac", "battery")
MONITOR = Path("/run/battery-monitor/status.json")
SUPPLIES = Path("/sys/class/power_supply")


def detect_power(status=MONITOR, supplies=SUPPLIES):
    """Return ac, battery, or None. Never infer battery from absent AC hardware."""
    try:
        data = json.loads(status.read_text())
        age = time.monotonic() - data["sample_monotonic"]
        if (0 <= age <= 5 and data.get("telemetry_valid") is True
                and type(data.get("ac_power")) is bool):
            return "ac" if data["ac_power"] else "battery"
    except (OSError, ValueError, KeyError, TypeError, OverflowError):
        pass

    try:
        entries = list(supplies.iterdir())
    except OSError:
        return None
    mains, batteries = set(), set()
    for path in entries:
        try:
            kind = (path / "type").read_text().strip()
            try:
                if (path / "scope").read_text().strip() == "Device":
                    continue  # Peripheral batteries do not power the host.
            except FileNotFoundError:
                pass
            if kind == "Mains":
                mains.add((path / "online").read_text().strip())
            elif kind == "Battery":
                batteries.add((path / "status").read_text().strip())
        except (OSError, ValueError):
            continue
    if "1" in mains or "Charging" in batteries:
        return "ac"
    if "Discharging" in batteries or (mains == {"0"} and batteries):
        return "battery"
    if "Full" in batteries:
        return "ac"
    return None


def profile(values, base=DEFAULT_PROFILE):
    result = base.copy()
    if isinstance(values, dict):
        for key, (lo, hi) in LIMITS.items():
            value = values.get(key)
            if type(value) is int and lo <= value <= hi:
                result[key] = value
        if type(values.get("auto_dim_enabled")) is bool:
            result["auto_dim_enabled"] = values["auto_dim_enabled"]
    return result


def migrate(settings):
    """Mirror the last active profile at the top level for existing PWM clients."""
    saved = settings.get("profiles")
    if not isinstance(saved, dict):
        saved = {}
    last = settings.get("active_profile")
    if last not in NAMES:
        last = "ac"
    if settings.get("power_mode") not in ("auto", *NAMES):
        settings["power_mode"] = "auto"
    legacy = profile(settings)
    profiles = {name: profile(saved.get(name), legacy) for name in NAMES}
    profiles[last] = profile(settings, profiles[last])
    settings.update(profiles=profiles, active_profile=last)
    settings.update(profiles[last])
    return settings


def select(settings, detected):
    mode = settings["power_mode"]
    return mode if mode in NAMES else (detected or "ac")
