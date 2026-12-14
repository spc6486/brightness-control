"""Desktop integration checks with no real inputs, settings or PWM changes."""
import importlib.util
from pathlib import Path
import sys
import tempfile
from unittest.mock import Mock

root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root))
spec = importlib.util.spec_from_file_location("bright", root / "brightness-control.py")
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
m.PWMController = Mock()
m.IdleWatcher = Mock()
m.HDMIManager = Mock()
m.BrightnessApp._build_indicator = lambda a: setattr(a, "indicator", None)
m.detect_power = lambda: None
with tempfile.TemporaryDirectory() as tmp:
    m.CONFIG_DIR = Path(tmp)
    m.SETTINGS_FILE = m.CONFIG_DIR / "settings.json"
    a = m.BrightnessApp()
    a._show_settings()
    assert a.active == "ac"
    a._controls["battery", "brightness"].set_value(25)
    a._controls["battery", "auto_dim_enabled"].set_active(True)
    a._controls["battery", "auto_dim_minutes"].set_value(2)
    assert a.settings["brightness"] == 100
    a._detect = lambda: "battery"
    a._check_power()
    assert a.active == "battery" and a.settings["brightness"] == 25
    a.idle_watcher.update_timeout.assert_called_with(2)
    a._show_brightness_window()
    a.slider.set_value(31)
    a._detect = lambda: "ac"
    a._check_power()
    assert a.settings["profiles"]["battery"]["brightness"] == 31
    assert a.settings["brightness"] == 100
    a._controls["ac", "auto_dim_enabled"].set_active(True)
    a._controls["ac", "hdmi_off_delay_minutes"].set_value(0)
    a._on_idle()
    assert a.hdmi_off_timer is None
    a._hdmi_power_off()
    a.pwm.reset_mock()
    a._detect = lambda: "battery"
    a._check_power()
    a.pwm.set_brightness.assert_not_called()
    a._on_active()
    a.pwm.set_brightness.assert_called_with(31)
    assert a.settings["profiles"]["ac"]["brightness"] == 100
    a._detect = lambda: None
    a._check_power()
    assert a.active == "ac"
    print("PASS GTK profile controls, slider, source changes and wake")
