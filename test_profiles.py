import json
from pathlib import Path
import tempfile
import time
import unittest

from power_profiles import detect_power, migrate, select


class Sources(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.path = Path(root.name)
        self.status = self.path / "monitor.json"
        self.supplies = self.path / "power_supply"

    def source(self):
        return detect_power(self.status, self.supplies)

    def write(self, **extra):
        data = dict(telemetry_valid=True, ac_power=False, sample_monotonic=time.monotonic())
        data.update(extra)
        self.status.write_text(json.dumps(data))

    def device(self, name, **fields):
        path = self.supplies / name
        path.mkdir(parents=True, exist_ok=True)
        for key, value in fields.items():
            (path / key).write_text(value)

    def test_standalone(self):
        self.assertIsNone(self.source())
        settings = migrate({"brightness": 47})
        self.assertEqual(select(settings, self.source()), "ac")
        settings["power_mode"] = "battery"
        self.assertEqual(select(settings, True), "battery")
        self.assertEqual(select(settings, self.source()), "battery")

    def test_invalid(self):
        for text in ("", "{", "[]", "null", "false", "42"):
            self.status.write_text(text)
            self.assertIsNone(self.source())
        for kw in (dict(telemetry_valid=False), dict(ac_power=0),
                   dict(sample_monotonic=time.monotonic()-10),
                   dict(sample_monotonic=time.monotonic()+100)):
            self.write(**kw)
            self.assertIsNone(self.source())

    def test_sysfs(self):
        self.device("mouse", type="Battery", scope="Device", status="Discharging")
        self.assertIsNone(self.source())
        self.device("BAT", type="Battery", status="Discharging")
        self.assertEqual(self.source(), "battery")
        self.device("AC", type="Mains", online="1")
        self.assertEqual(self.source(), "ac")
        self.write()
        self.assertEqual(self.source(), "battery")
        self.write(telemetry_valid=False)
        self.assertEqual(self.source(), "ac")
        self.device("AC", online="0")
        self.assertEqual(self.source(), "battery")
        self.device("BAT", status="Charging")
        self.assertEqual(self.source(), "ac")

    def test_migration_and_legacy_writes(self):
        settings = migrate(dict(brightness=49, auto_dim_minutes=8, gpio_pin=18))
        ac, battery = (settings["profiles"][k] for k in ("ac", "battery"))
        self.assertEqual(ac, battery)
        battery["brightness"] = 25
        self.assertEqual(ac["brightness"], 49)
        settings["brightness"] = 51
        settings = migrate(settings)
        self.assertEqual(settings["profiles"]["ac"]["brightness"], 51)
        self.assertEqual(settings["profiles"]["battery"]["brightness"], 25)
        self.assertEqual(settings["gpio_pin"], 18)

    def test_invalid_profiles(self):
        s = migrate({"profiles": {"ac": False, "battery": {"auto_dim_minutes": -5}},
                     "power_mode": "x", "active_profile": None})
        self.assertEqual(s["profiles"]["battery"]["auto_dim_minutes"], 5)
        self.assertEqual(s["power_mode"], "auto")
