#!/usr/bin/env python3
"""
Brightness Control — Pi 5 Hardware PWM Backlight Controller

System tray app for controlling display backlight via RP1 hardware PWM.
Designed for Raspberry Pi 5 builds using third-party LCD controller
boards (TLT-IPAD3, VS-RTD2556, etc.) that accept a PWM signal on
their DIM/PWM input.

Brightness is set by writing to /sys/class/pwm sysfs files — no
external microcontroller or daemon required. Any process can write
to the same sysfs file; last write wins.

Install:    sudo /opt/brightness-control/install.sh
Uninstall:  sudo /opt/brightness-control/install.sh --uninstall
"""

import os
import sys
import json
import signal
import time
import tempfile
from power_profiles import DEFAULT_PROFILE, NAMES, detect_power, migrate, select
import fcntl
from idle_control import HDMIManager, IdleWatcher
import logging
from pathlib import Path

import gi
gi.require_version("Gtk", "3.0")
from gi.repository import Gtk, GLib, Gdk

try:
    gi.require_version("AyatanaAppIndicator3", "0.1")
    from gi.repository import AyatanaAppIndicator3 as AppIndicator3
except (ValueError, ImportError):
    AppIndicator3 = None

# ── Constants ─────────────────────────────────────────────────────────

APP_ID = "brightness-control"
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
ICON_SVG = os.path.join(SCRIPT_DIR, "brightness-control.svg")
ICON_NAME = "brightness-control"

CONFIG_DIR = Path.home() / ".config" / "brightness-control"
SETTINGS_FILE = CONFIG_DIR / "settings.json"
LOCK_FILE = CONFIG_DIR / ".lock"
LOG_FILE = CONFIG_DIR / "log.txt"

DEFAULT_SETTINGS = {
    "gpio_pin": 12,
    "pwm_frequency": 25000,
    **DEFAULT_PROFILE,
}


# ── PWM Controller ────────────────────────────────────────────────────

class PWMController:
    """Read/write RP1 hardware PWM via sysfs."""

    def __init__(self, frequency=25000):
        self.channel_path = None
        self.set_frequency(frequency)
        self._find_channel()

    def set_frequency(self, frequency):
        """Update PWM frequency (Hz). Recalculates period."""
        self.frequency = max(1, int(frequency))
        self.period_ns = 1000000000 // self.frequency

    def _find_channel(self):
        base = Path("/sys/class/pwm")
        for chip in sorted(base.glob("pwmchip*")):
            candidate = chip / "pwm0"
            if (candidate / "duty_cycle").exists():
                self.channel_path = candidate
                return
        logging.warning("PWM channel not found — "
                        "brightness control unavailable")

    def is_ready(self):
        return (self.channel_path is not None
                and (self.channel_path / "duty_cycle").exists())

    def apply_frequency(self):
        """Write the current period to sysfs. Call after changing frequency."""
        if not self.is_ready():
            return False
        try:
            # Must set duty to 0 before changing period
            (self.channel_path / "duty_cycle").write_text("0")
            (self.channel_path / "period").write_text(
                str(self.period_ns))
            return True
        except OSError as e:
            logging.error("Failed to set PWM period: %s", e)
            return False

    def get_brightness(self):
        if not self.is_ready():
            return 100
        try:
            duty = int(
                (self.channel_path / "duty_cycle").read_text().strip())
            return max(0, min(100, round(duty * 100 / self.period_ns)))
        except (OSError, ValueError):
            return 100

    def set_brightness(self, pct):
        pct = max(0, min(100, int(pct)))
        if not self.is_ready():
            logging.error("PWM not ready, cannot set brightness")
            return False
        duty = self.period_ns * pct // 100
        try:
            (self.channel_path / "duty_cycle").write_text(str(duty))
            return True
        except PermissionError:
            logging.error("Permission denied writing to PWM sysfs. "
                          "Ensure user is in 'gpio' group and "
                          "brightness-pwm.service is running.")
            return False
        except OSError as e:
            logging.error("Failed to set brightness: %s", e)
            return False


# ── Main Application ──────────────────────────────────────────────────

class BrightnessApp:

    def __init__(self):
        self.settings = migrate(self._load_settings())
        self._syncing = False
        self._dark = False
        self._dim_at = None
        self._stamp = None
        self._detect = detect_power
        self.detected = self._detect()
        self.active = select(self.settings, self.detected)
        self.settings.update(self.settings["profiles"][self.active])
        self._save_settings()
        self.pwm = PWMController(self.settings["pwm_frequency"])
        self.hdmi = HDMIManager(GLib.idle_add)
        token = self.settings.get("ddc_approval")
        if isinstance(token, str) and len(token) == 64:
            self.hdmi.approval = token
        self._testing_ddc = False
        self.idle_watcher = None
        self.hdmi_off_timer = None
        self.restore_timer = None
        self._is_dimmed = False
        self.pre_dim_brightness = self.settings["brightness"]
        self.slider = None
        self.brightness_window = None
        self.settings_window = None
        self._save_timer = None

        # Apply configured frequency and restore saved brightness.
        # The boot service may have used different settings if the
        # config was updated after last boot.
        if self.pwm.is_ready():
            self.pwm.apply_frequency()
            self.pwm.set_brightness(self.settings["brightness"])

        self._build_indicator()
        self._build_menu()
        self._sync_controls()

        if self.settings["auto_dim_enabled"]:
            self._start_idle_watcher()

        GLib.timeout_add_seconds(2, self._poll_external_changes)

    # ── Settings ──────────────────────────────────────────────────

    def _load_settings(self):
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        if SETTINGS_FILE.exists():
            try:
                with open(SETTINGS_FILE) as f:
                    saved = json.load(f)
                merged = dict(DEFAULT_SETTINGS)
                if isinstance(saved, dict):
                    merged.update(saved)
                return merged
            except (json.JSONDecodeError, OSError):
                logging.warning("Could not read settings, using defaults")
        return dict(DEFAULT_SETTINGS)

    def _save_settings(self):
        self.settings["active_profile"] = self.active
        self.settings["profiles"][self.active].update(
            {key: self.settings[key] for key in DEFAULT_PROFILE})
        tmp = None
        try:
            with tempfile.NamedTemporaryFile("w", dir=CONFIG_DIR, delete=False) as f:
                tmp = Path(f.name)
                json.dump(self.settings, f, indent=2)
            tmp.replace(SETTINGS_FILE)
            self._stamp = SETTINGS_FILE.stat().st_mtime_ns
        except OSError as e:
            logging.error("Failed to save settings: %s", e)
            if tmp:
                tmp.unlink(missing_ok=True)

    def _source_label(self):
        if self.settings["power_mode"] != "auto":
            return "Manual"
        return "Automatic" if self.detected else "Default (power source unavailable)"

    def _sync_controls(self):
        self._syncing = True
        try:
            label = "AC" if self.active == "ac" else "Battery"
            self.profile_label.set_label(f"{label} · {self._source_label()}")
            self.auto_dim_item.set_label("Auto-dim (%d min)" % self.settings["auto_dim_minutes"])
            self.auto_dim_item.set_active(self.settings["auto_dim_enabled"])
            if self.slider:
                self.slider.get_adjustment().set_lower(self.settings["min_brightness"])
            if self.settings_window:
                self._source.set_text(self.profile_label.get_label())
                for (name, key), control in self._controls.items():
                    value = self.settings["profiles"][name][key]
                    if key == "auto_dim_enabled":
                        control.set_active(value)
                    else:
                        control.set_value(value)
        finally:
            self._syncing = False

    def _apply_profile(self, name):
        self.active = name
        self.settings.update(self.settings["profiles"][name])
        self._save_settings()
        self._sync_controls()
        self.pre_dim_brightness = self.settings["brightness"]
        enabled = self.settings["auto_dim_enabled"]
        if enabled:
            if self.idle_watcher:
                self.idle_watcher.update_timeout(self.settings["auto_dim_minutes"])
            else:
                self._start_idle_watcher()
        # Source changes never light a sleeping panel. Keep the watcher until wake.
        if self._dark:
            return
        if not enabled:
            self._stop_idle_watcher()
        if self._is_dimmed:
            self._apply_dim()
        else:
            self.pwm.set_brightness(self.pre_dim_brightness)
            self._update_ui(self.pre_dim_brightness)

    def _check_power(self):
        detected = self._detect()
        changed = detected != self.detected
        self.detected = detected
        target = select(self.settings, detected)
        if target != self.active:
            self._save_settings()
            self._apply_profile(target)
            logging.info("Selected %s profile", target)
        elif changed:
            self._sync_controls()

    def _external_settings(self):
        # Serial clients write the active flat fields alongside their PWM change.
        try:
            stamp = SETTINGS_FILE.stat().st_mtime_ns
            if stamp == self._stamp:
                return
            saved = json.loads(SETTINGS_FILE.read_text())
        except (OSError, ValueError):
            return
        if not isinstance(saved, dict):
            return
        self._stamp = stamp
        enabled = saved.get("auto_dim_enabled")
        if type(enabled) is bool and enabled != self.settings["auto_dim_enabled"]:
            self.auto_dim_item.set_active(enabled)

    # ── Indicator / tray icon ─────────────────────────────────────

    def _build_indicator(self):
        if AppIndicator3:
            self.indicator = AppIndicator3.Indicator.new(
                APP_ID, ICON_NAME,
                AppIndicator3.IndicatorCategory.HARDWARE)
            self.indicator.set_icon_theme_path(SCRIPT_DIR)
            self.indicator.set_status(AppIndicator3.IndicatorStatus.ACTIVE)
            self.status_icon = None
        else:
            self.indicator = None
            self.status_icon = Gtk.StatusIcon.new_from_file(ICON_SVG)
            self.status_icon.set_tooltip_text("Brightness Control")
            self.status_icon.connect("popup-menu", self._on_status_popup)
            self.status_icon.connect("activate", self._on_status_activate)

    def _on_status_popup(self, icon, button, time):
        self.menu.popup(None, None, Gtk.StatusIcon.position_menu,
                        icon, button, time)

    def _on_status_activate(self, icon):
        self._show_brightness_window()

    # ── Menu ──────────────────────────────────────────────────────

    def _build_menu(self):
        # Touch-friendly CSS (matches volume-control styling)
        screen = Gdk.Screen.get_default()
        if screen:
            css = Gtk.CssProvider()
            css.load_from_data(b"""
                scale trough { min-width: 480px; min-height: 48px; }
                scale slider { min-width: 48px;  min-height: 48px; }
            """)
            Gtk.StyleContext.add_provider_for_screen(
                screen, css,
                Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

        self.menu = Gtk.Menu()

        self.profile_label = Gtk.MenuItem()
        self.profile_label.set_sensitive(False)
        self.menu.append(self.profile_label)

        # Brightness label (informational)
        pct = self.settings["brightness"]
        self.brightness_label = Gtk.MenuItem(
            label="Brightness: %d%%" % pct)
        self.brightness_label.set_sensitive(False)
        self.menu.append(self.brightness_label)

        # Open slider window
        adjust_item = Gtk.MenuItem(label="Adjust Brightness\u2026")
        adjust_item.connect("activate",
                            self._show_brightness_window)
        self.menu.append(adjust_item)

        self.menu.append(Gtk.SeparatorMenuItem())

        # Quick presets
        for level in (25, 50, 75, 100):
            item = Gtk.MenuItem(label="%d%%" % level)
            item.connect("activate", self._on_preset, level)
            self.menu.append(item)

        self.menu.append(Gtk.SeparatorMenuItem())

        # Auto-dim toggle
        mins = self.settings["auto_dim_minutes"]
        self.auto_dim_item = Gtk.CheckMenuItem(
            label="Auto-dim (%d min)" % mins)
        self.auto_dim_item.set_active(
            self.settings["auto_dim_enabled"])
        self.auto_dim_item.connect("toggled",
                                   self._on_auto_dim_toggled)
        self.menu.append(self.auto_dim_item)

        self.menu.append(Gtk.SeparatorMenuItem())

        settings_item = Gtk.MenuItem(label="Settings\u2026")
        settings_item.connect("activate", self._show_settings)
        self.menu.append(settings_item)

        self.menu.append(Gtk.SeparatorMenuItem())

        quit_item = Gtk.MenuItem(label="Quit")
        quit_item.connect("activate", self._on_quit)
        self.menu.append(quit_item)

        self.menu.show_all()
        if self.indicator:
            self.indicator.set_menu(self.menu)

    # ── Brightness Control ────────────────────────────────────────

    def _set_brightness(self, pct):
        pct = max(self.settings["min_brightness"],
                  min(100, int(pct)))
        if self.pwm.set_brightness(pct):
            self.settings["brightness"] = pct
            self._save_settings()
            self._update_ui(pct)
            self._sync_controls()

    def _update_ui(self, pct):
        if self.brightness_label:
            self.brightness_label.set_label(
                "Brightness: %d%%" % pct)
        if self.slider and abs(self.slider.get_value() - pct) > 0.5:
            self.slider.handler_block_by_func(
                self._on_slider_changed)
            self.slider.set_value(pct)
            self.slider.handler_unblock_by_func(
                self._on_slider_changed)

    def _on_preset(self, widget, pct):
        self._set_brightness(pct)

    def _poll_external_changes(self):
        """Detect brightness changes made by other processes."""
        self._external_settings()
        if self.pwm.is_ready() and not self._is_dimmed:
            actual = self.pwm.get_brightness()
            if actual != self.settings["brightness"]:
                self.settings["brightness"] = actual
                self._save_settings()
                self._update_ui(actual)
                self._sync_controls()
        self._check_power()
        return True

    # ── Brightness Window ─────────────────────────────────────────

    def _show_brightness_window(self, widget=None):
        if self.brightness_window:
            self.brightness_window.present()
            return

        win = Gtk.Window(title="Brightness")
        win.set_border_width(12)
        win.set_keep_above(True)
        win.set_resizable(False)
        win.set_type_hint(Gdk.WindowTypeHint.DIALOG)
        win.set_skip_taskbar_hint(True)
        win.set_skip_pager_hint(True)
        win.connect("delete-event", self._on_brightness_window_close)

        col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                      spacing=10)
        win.add(col)

        lbl = Gtk.Label(label="Brightness")
        lbl.set_xalign(0.0)
        col.pack_start(lbl, False, False, 0)

        self.slider = Gtk.Scale.new_with_range(
            Gtk.Orientation.HORIZONTAL,
            self.settings["min_brightness"], 100, 1)
        self.slider.set_value(self.settings["brightness"])
        self.slider.set_digits(0)
        self.slider.set_draw_value(True)
        self.slider.connect("value-changed",
                            self._on_slider_changed)
        col.pack_start(self.slider, False, False, 0)

        win.show_all()
        self.brightness_window = win

    def _on_brightness_window_close(self, widget, event):
        self.brightness_window.hide()
        self.brightness_window = None
        self.slider = None
        return True

    def _on_slider_changed(self, widget):
        if self._syncing:
            return
        pct = int(widget.get_value())
        self.pwm.set_brightness(pct)
        self.settings["brightness"] = pct
        self.brightness_label.set_label("Brightness: %d%%" % pct)

        # Debounce settings save
        if self._save_timer:
            GLib.source_remove(self._save_timer)
        self._save_timer = GLib.timeout_add(500,
                                            self._deferred_save)

    def _deferred_save(self):
        self._save_settings()
        self._sync_controls()
        self._save_timer = None
        return False

    # ── Settings Dialog ───────────────────────────────────────────

    def _show_settings(self, widget=None):
        if self.settings_window:
            self.settings_window.present()
            return

        win = Gtk.Window(title="Brightness Settings")
        win.set_default_size(320, -1)
        win.set_keep_above(True)
        win.set_type_hint(Gdk.WindowTypeHint.DIALOG)
        win.set_resizable(False)
        win.connect("delete-event", self._on_settings_close)

        grid = Gtk.Grid(column_spacing=12, row_spacing=10)
        grid.set_margin_top(16)
        grid.set_margin_bottom(16)
        grid.set_margin_start(16)
        grid.set_margin_end(16)
        row = 0

        grid.attach(Gtk.Label(label="Profile selection", xalign=0), 0, row, 1, 1)
        mode = Gtk.ComboBoxText()
        for key, title in (("auto", "Automatic"), ("ac", "Always AC"), ("battery", "Always battery")):
            mode.append(key, title)
        mode.set_active_id(self.settings["power_mode"])
        mode.connect("changed", self._change_mode)
        grid.attach(mode, 1, row, 2, 1)
        row += 1
        self._source = Gtk.Label(xalign=0)
        grid.attach(self._source, 0, row, 3, 1)
        row += 1
        self._controls = {}
        for col, title in enumerate(("AC", "Battery"), 1):
            grid.attach(Gtk.Label(label=title), col, row, 1, 1)
        row += 1
        for key, title, lo, hi in (
                ("brightness", "Brightness (%)", 1, 100),
                ("auto_dim_enabled", "Auto-dim on idle", 0, 1),
                ("auto_dim_minutes", "Idle before dim (min)", 1, 60),
                ("min_brightness", "Dim level (%)", 1, 50),
                ("hdmi_off_delay_minutes", "HDMI off after dim (min)", 0, 30)):
            grid.attach(Gtk.Label(label=title, xalign=0), 0, row, 1, 1)
            for col, name in enumerate(NAMES, 1):
                if key == "auto_dim_enabled":
                    control = Gtk.Switch()
                    control.set_halign(Gtk.Align.CENTER)
                    control.connect("notify::active", self._profile_switch, name)
                else:
                    control = Gtk.SpinButton.new_with_range(lo, hi, 1)
                    control.connect("value-changed", self._profile_spin, name, key)
                self._controls[name, key] = control
                grid.attach(control, col, row, 1, 1)
            row += 1
        grid.attach(Gtk.Label(label="Set HDMI delay to 0 to stay dimmed.", xalign=0),
                    0, row, 3, 1)
        row += 1

        self._ddc_button = Gtk.Button()
        self._ddc_button.connect("clicked", self._configure_ddc)
        self._ddc_label()
        grid.attach(self._ddc_button, 0, row, 3, 1)
        row += 1

        # PWM frequency
        lbl = Gtk.Label(label="PWM frequency (Hz):", xalign=0)
        grid.attach(lbl, 0, row, 1, 1)
        self._settings_frequency = Gtk.SpinButton.new_with_range(
            25, 100000, 25)
        self._settings_frequency.set_value(
            self.settings["pwm_frequency"])
        self._settings_frequency.connect(
            "value-changed", self._on_settings_frequency)
        grid.attach(self._settings_frequency, 1, row, 2, 1)
        row += 1

        hint = Gtk.Label(xalign=0)
        hint.set_markup(
            '<small>Lower values may improve dimming range.\n'
            'Increase if you hear whine or see flicker.</small>')
        hint.set_opacity(0.6)
        grid.attach(hint, 0, row, 3, 1)
        row += 1

        # GPIO pin (informational)
        lbl = Gtk.Label(label="GPIO pin:", xalign=0)
        grid.attach(lbl, 0, row, 1, 1)
        pin_label = Gtk.Label(label="GPIO%d" % self.settings["gpio_pin"], xalign=0)
        pin_label.set_opacity(0.6)
        grid.attach(pin_label, 1, row, 1, 1)

        win.add(grid)
        self.settings_window = win
        self._sync_controls()
        win.show_all()

    def _ddc_label(self):
        self._ddc_button.set_label("Disable DDC/CI standby" if self.settings.get("ddc_approval")
                                   else "Test and enable DDC/CI standby…")

    def _ddc_dialog(self, text, confirm=False):
        dialog = Gtk.MessageDialog(transient_for=self.settings_window, modal=True,
                                   message_type=Gtk.MessageType.QUESTION if confirm else Gtk.MessageType.INFO,
                                   buttons=Gtk.ButtonsType.YES_NO if confirm else Gtk.ButtonsType.OK,
                                   text=text)
        dialog.set_default_response(Gtk.ResponseType.NO if confirm else Gtk.ResponseType.OK)
        timer = GLib.timeout_add_seconds(20, dialog.response, Gtk.ResponseType.NO)
        try:
            return dialog.run() == Gtk.ResponseType.YES
        finally:
            if GLib.MainContext.default().find_source_by_id(timer):
                GLib.source_remove(timer)
            dialog.destroy()

    def _configure_ddc(self, button):
        if self.settings.pop("ddc_approval", None):
            self.hdmi.finish_wake(cancel=True)
            self.hdmi.approval = None
            self._save_settings()
            self._ddc_label()
            return
        if self._is_dimmed or self.hdmi.saved_states or self._testing_ddc:
            return
        if not self._ddc_dialog("Test standby for six seconds? The display should wake automatically. "
                                "Only test with physical access to the display power switch.", True):
            return
        token = self.hdmi.probe()
        if not token:
            self._ddc_dialog("Cannot verify one compatible HDMI display. Check DDC/CI support, "
                             "I²C permissions and python3-smbus2. Standard standby remains active.")
            return
        self._testing_ddc = True
        self.settings_window.set_sensitive(False)
        self.hdmi.approval = token
        self._on_idle()
        if self.hdmi_off_timer:
            GLib.source_remove(self.hdmi_off_timer)
        self._hdmi_power_off()
        GLib.timeout_add(6000, self._finish_ddc_test, token)

    def _finish_ddc_test(self, token):
        try:
            # The user may have woken the panel before the trial timer fired.
            # Never approve an interrupted trial or an unverified power state.
            interrupted = not self._dark
            if not interrupted:
                self._on_active()
            self.hdmi.finish_wake()
            if interrupted:
                return False
            passed = (self.hdmi.accelerated and not self.hdmi.saved_states
                      and self.hdmi.approval == token)
            self.hdmi.approval = None
            if not passed:
                self._ddc_dialog("Standby or wake could not be verified. Standard standby remains active.")
            elif self._ddc_dialog("Did the display sleep and wake correctly? Choose Yes within "
                                  "20 seconds to enable DDC/CI for this display.", True):
                self.settings["ddc_approval"] = token
                self.hdmi.approval = token
                self._save_settings()
        finally:
            self._testing_ddc = False
            self.hdmi.approval = self.settings.get("ddc_approval")
            if self.settings_window:
                self.settings_window.set_sensitive(True)
                self._ddc_label()
        return False

    def _on_settings_close(self, widget, event):
        if self._testing_ddc:
            return True
        self.settings_window = None
        self._controls = {}
        return False

    def _change_mode(self, combo):
        self.settings["power_mode"] = combo.get_active_id()
        self._save_settings()
        self._check_power()
        self._sync_controls()

    def _profile_switch(self, switch, _param, name):
        self._edit_profile(name, "auto_dim_enabled", switch.get_active())

    def _profile_spin(self, spin, name, key):
        self._edit_profile(name, key, spin.get_value_as_int())

    def _edit_profile(self, name, key, value):
        if self._syncing:
            return
        profile = self.settings["profiles"][name]
        profile[key] = value
        if profile["min_brightness"] > profile["brightness"]:
            if key == "brightness":
                profile["min_brightness"] = value
            else:
                profile["brightness"] = profile["min_brightness"]
        if name == self.active:
            self._apply_profile(name)
        else:
            self._save_settings()
            self._sync_controls()

    def _on_settings_frequency(self, spin):
        val = int(spin.get_value())
        self.settings["pwm_frequency"] = val
        self.pwm.set_frequency(val)
        self.pwm.apply_frequency()
        # Reapply current brightness at new frequency
        self.pwm.set_brightness(self.settings["brightness"])
        self._save_settings()
        logging.info("PWM frequency changed to %d Hz", val)

    # ── Auto-Dim / Idle ───────────────────────────────────────────

    def _on_auto_dim_toggled(self, widget):
        self._edit_profile(self.active, "auto_dim_enabled", widget.get_active())

    def _start_idle_watcher(self):
        self._stop_idle_watcher()
        self.idle_watcher = IdleWatcher(self._on_idle, self._on_active, GLib.idle_add)
        self.idle_watcher.update_timeout(self.settings["auto_dim_minutes"])
        self.idle_watcher.start()

    def _stop_idle_watcher(self):
        if self.idle_watcher:
            self.idle_watcher.stop()
            self.idle_watcher = None
        if self._is_dimmed:
            self._on_active()

    def _on_idle(self):
        if self._is_dimmed:
            return
        self.pre_dim_brightness = self.settings["brightness"]
        self._is_dimmed = True
        self._dim_at = time.monotonic()
        self._apply_dim()

    def _apply_dim(self):
        if self.hdmi_off_timer:
            GLib.source_remove(self.hdmi_off_timer)
            self.hdmi_off_timer = None
        level = min(self.settings["brightness"], self.settings["min_brightness"])
        self.pwm.set_brightness(level)
        self._update_ui(level)
        logging.info("Idle: dimmed to %d%%", level)
        delay = self.settings["hdmi_off_delay_minutes"] * 60
        if delay:
            remaining = max(1, int(self._dim_at + delay - time.monotonic() + 0.999))
            self.hdmi_off_timer = GLib.timeout_add_seconds(remaining, self._hdmi_power_off)

    def _on_active(self):
        self._dark = False
        if self.hdmi_off_timer:
            GLib.source_remove(self.hdmi_off_timer)
            self.hdmi_off_timer = None
        if self.hdmi.saved_states:
            if self.hdmi.outputs_restore():
                logging.info("HDMI enabled")
            elif not self.restore_timer:
                self._retries_left = 3
                self.restore_timer = GLib.timeout_add_seconds(3, self._retry_restore)
        self._restore_brightness()
        if not self.settings["auto_dim_enabled"] and self.idle_watcher:
            self._stop_idle_watcher()

    def _retry_restore(self):
        if not self._is_dimmed and not self.hdmi.outputs_restore():
            self._retries_left -= 1
            if self._retries_left > 0:
                return True
            logging.error("HDMI wake retries exhausted, retaining layout for next wake")
        self.restore_timer = None
        return False

    def _restore_brightness(self):
        self._is_dimmed = False
        self.pwm.set_brightness(self.pre_dim_brightness)
        self.settings["brightness"] = self.pre_dim_brightness
        self._save_settings()
        self._update_ui(self.pre_dim_brightness)
        logging.info("Active: restored to %d%%", self.pre_dim_brightness)

    def _hdmi_power_off(self):
        self._dark = True
        self.pwm.set_brightness(0)
        self.hdmi_off_timer = None
        if self.hdmi.outputs_off():
            logging.info("Extended idle: HDMI off%s", " (DDC/CI)" if self.hdmi.accelerated else "")
        else:
            logging.warning("Extended idle: backlight off, HDMI off unconfirmed")
        return False

    # ── Lifecycle ─────────────────────────────────────────────────

    def _on_quit(self, widget):
        self._stop_idle_watcher()
        Gtk.main_quit()

    def run(self):
        Gtk.main()


# ── Entry Point ───────────────────────────────────────────────────────

def acquire_lock():
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    fd = open(LOCK_FILE, "w")
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd
    except IOError:
        print("Another instance is already running.", file=sys.stderr)
        sys.exit(1)


def setup_logging():
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    if LOG_FILE.exists() and LOG_FILE.stat().st_size > 1_000_000:
        LOG_FILE.with_suffix(".log.old").unlink(missing_ok=True)
        LOG_FILE.rename(LOG_FILE.with_suffix(".log.old"))
    logging.basicConfig(
        filename=str(LOG_FILE), level=logging.INFO,
        format="%(asctime)s %(levelname)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S")


def main():
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    signal.signal(signal.SIGTERM, lambda *_: Gtk.main_quit())
    setup_logging()
    lock = acquire_lock()
    logging.info("Brightness Control starting")
    try:
        app = BrightnessApp()
        try:
            app.run()
        finally:
            if app._dark:
                app._on_active()
            app._stop_idle_watcher()
            app.hdmi.finish_wake()
    except Exception as e:
        logging.exception("Fatal error: %s", e)
        raise
    finally:
        lock.close()
        logging.info("Brightness Control stopped")


if __name__ == "__main__":
    main()
