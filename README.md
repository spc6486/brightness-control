# Brightness Control

**Version 1.5.2**

Display backlight brightness control for Raspberry Pi 5 using RP1 hardware PWM.

## Overview

Controls LCD backlight via a hardware PWM signal from the Pi 5's RP1 chip,
driven through a GPIO pin to a display controller board's DIM/PWM input.
Designed for portable Pi builds using third-party LCD controller boards
(TLT-IPAD3, VS-RTD2556, and similar) with a PWM-capable dimming input.

The RP1's hardware PWM runs entirely in silicon — no CPU involvement, no
jitter, no flicker — producing a clean 25 kHz signal independent of system
load.

## Features

- **System tray indicator** with vertical slider and quick presets
- **AC and battery profiles** with independent brightness, idle timeout, dim level and HDMI-off delay
- **Automatic or manual selection** without a required battery service
- **Hardware PWM** at 25 kHz via sysfs (flicker-free, CPU-independent)
- **Auto-dim** on idle with configurable timeout
- **HDMI power-off** after extended idle, with full display state restore
- **Optional DDC/CI standby** with early backlight restoration and asynchronous panel verification
- **Brightness persistence** across reboots
- **Boot-dark support** — backlight held OFF until Plymouth splash via
  `gpio=` firmware directive and two-stage systemd startup
- **Shared sysfs interface** — any process can set brightness by writing to
  `/sys/class/pwm/.../duty_cycle` (last write wins)
- **Configurable GPIO pin** (12, 13, 18, or 19)
- **StatusIcon fallback** for X11 sessions

## Power profiles

Open **Settings** to edit the AC and Battery columns. Edits save immediately.
Changing an inactive profile leaves the current display alone. Tray presets,
the slider and external PWM changes while awake update the active profile.
The dim level also sets the slider minimum. The dimmer never raises brightness.
The HDMI delay starts after dimming. Set it to **0** to stay dimmed until input.
Turning off auto-dim disables both idle actions for that profile.

**Automatic** checks power alongside the existing two-second PWM check.
The first usable source wins.

1. A valid, up-to-five-second-old Battery Monitor snapshot at
   `/run/battery-monitor/status.json` with a boolean `ac_power` value.
2. Linux system power supplies under `/sys/class/power_supply`. Online mains
   or a charging battery selects AC. Discharging selects Battery. Device-scoped
   peripheral batteries are ignored.
3. AC as a standalone default if power is unknown. Missing, stale, malformed
   or inaccessible Battery Monitor data is normal and needs no setup.

Choose **Always AC** or **Always battery** to use either profile without
automatic detection. Neither Battery Monitor nor Emulator Manager is required.
Profiles do not select display timings, CPU policies or battery shutdown actions.
PWM frequency and GPIO settings are shared across profiles.

On upgrade, each profile starts with your previous settings. The tray stores
both under `profiles.ac` and `profiles.battery` in `settings.json`. It also
keeps the active values at the top level for the boot script and existing
clients. The boot script uses the last saved level until the desktop tray
selects the current profile. A source change while HDMI is off leaves it off.
The next input restores the new profile's brightness and the saved layout.

## Idle and wake behavior

The idle watcher drops disconnected input handles and checks for new
devices every two seconds. Restarting Emulator Manager's idle bridge can
reuse an event number. The watcher reopens the replacement device without
counting the disconnect as input. It waits for devices if none are present
at startup. Auto-dim requires at least one accessible input device.

On Wayland, extended idle turns the backlight off. When all active outputs are
HDMI, `wlopm` switches off their power while preserving the desktop. With a
non-HDMI display still active, the app disables HDMI through `wlr-randr`.
Wake restores each HDMI output’s resolution, refresh rate, position,
transform and scale when available. If the saved layout
fails, the app tries a simple enable and retries failed wake requests.
Previously disabled and non-HDMI outputs are left alone. When output
control is unavailable, backlight dimming and wake still work.

## Optional DDC/CI accelerated standby

Off by default. Some HDMI controllers keep drawing power for about a
minute after signal loss. DDC/CI can put a compatible controller into
standby immediately. One approval applies to both profiles. The existing
dim and HDMI timers still decide **when** to sleep. No Battery Monitor,
refresh-rate change or extra background service is needed.

1. Use Wayland with one active HDMI display. On an HDMI-only desktop,
   check that `wlopm` lists the active display as on. Enable DDC/CI in the
   display menu if required. Install `python3-smbus2` with
   `sudo apt install python3-smbus2` if missing. The desktop user needs
   access to the HDMI connector's DDC adapter. The installer does not
   grant access to I²C devices.
2. With the display power switch accessible, choose **Settings → Test and
   enable DDC/CI standby…**. Confirm to start. The app checks the display's
   advertised power modes, turns the screen off for six seconds and then
   automatically requests wake.
3. Verify that the panel actually slept, the picture returned and the
   orientation is correct. Choose **Yes** within 20 seconds to save. A
   failed test, cancellation or timeout leaves ordinary standby in place.
   If the panel stays dark, power-cycle the display. Use **Disable DDC/CI
   standby** to clear approval.

The saved `ddc_approval` fingerprint combines the machine ID, connector name
and EDID. Repeat the test after changing hardware. Identical controllers
may report the same EDID, especially on cloned systems. Disable the option
before swapping panels or copying a system image.

### Wake and recovery in 1.5.2

On HDMI-only desktops, Brightness Control keeps the output in the desktop
layout even when DDC/CI is disabled or its preflight check fails. This
preserves fullscreen focus. If the compositor cannot confirm power-off,
the app falls back to backlight-only standby. Look for
`HDMI power off with layout retained` in the log.

The app uses the DRM connector's `ddc` link to select the bus and checks
the display fingerprint before each command. After a successful preflight,
it turns off HDMI, sends D6 value 04 and leaves the sleeping monitor alone.

On wake, the app sends D6 value 01 and allows 550 ms for controller startup.
It restores the backlight as soon as the HDMI restore attempt finishes.
A temporary worker waits two seconds and checks panel power while the tray
stays responsive. If power is unconfirmed, it sends one recovery command
and checks again after two seconds. A final read two seconds later allows
time for a brief disconnect without repeating the power command.

- A failed preflight skips both the standby write and initial wake command.
  The approved panel still gets the background check and recovery.
- An uncertain standby write still arms wake recovery. A failed write or
  unconfirmed wake suspends acceleration for the session.
- If restoring the saved HDMI layout fails, the app tries a simple enable
  and up to three delayed retries.
- The compatibility test waits for verification before offering to save
  approval. Disabling DDC/CI cancels pending checks. Exiting the app lets
  outstanding wake recovery finish.

## Testing

Run the following checks from the checkout. The unit suite covers profile
migration, missing or stale telemetry, Linux power detection, input hotplug
and display restoration, DDC identity checks, recovery after a disconnect,
and cancellation of asynchronous checks. The GTK check needs a desktop
session and uses temporary settings and simulated PWM, HDMI and input devices.

```sh
python3 -B -m unittest
python3 -B tests/gtk_profiles.py
```

To check hardware wake, select each profile manually and wait for both
timers to expire. Use a key press or touch to wake the display. Check that
the selected brightness returns. On Wayland compare the active mode,
position, transform and scale in `wlr-randr` before and after wake. Return
profile selection to its previous setting when finished.

On installations with Emulator Manager, you can also simulate input with
`systemctl --user kill --kill-whom=main --signal=USR1 emulator-manager-idle.service`.
Check `~/.config/brightness-control/log.txt` for dim, HDMI and wake events.
`Active: restored` records the brightness setting. `DDC panel power confirmed`
records the later panel response. Neither measures when the picture becomes visible.

## Boot Sequence

The backlight stays OFF during early boot and turns on when the Plymouth
splash screen appears:

1. **`gpio=N=op,dl`** (VideoCore firmware) — drives GPIO LOW milliseconds after power-on
2. **`brightness-pwm.service`** (early boot) — initializes hardware PWM, backlight OFF
3. **`brightness-pwm-on.service`** (after Plymouth) — restores saved brightness
4. **Tray app autostart** (after GUI login) — takes over brightness control

## Installation

```bash
# Default GPIO12 (physical pin 32):
sudo bash install.sh

# Specify a different hardware PWM pin:
sudo bash install.sh 13    # GPIO13, physical pin 33
sudo bash install.sh 18    # GPIO18, physical pin 12
sudo bash install.sh 19    # GPIO19, physical pin 35
```

### Upgrade and verify

Quit the tray app, update the checkout and run the installer with your
existing GPIO pin. Omitting the pin selects GPIO12 even on upgrade.
The installer copies `ddc.py`, `power_profiles.py` and `idle_control.py` alongside
the tray script. Run `brightness-control` as your desktop user or log in
again to start the updated tray.

Check that `cat /opt/brightness-control/VERSION` prints `1.5.2`. The tray
menu shows the active profile. Open **Settings** to verify the two columns.
If automatic detection reports that the power source is unavailable,
the AC profile remains usable without installing any additional services.

## Uninstallation

```bash
sudo /opt/brightness-control/install.sh --uninstall
```

## Finding the DIM Pin

Most LCD controller boards (TLT-IPAD3, VS-RTD2556, etc.) have a DIM or
PWM pad that controls the backlight LED driver's duty cycle. To locate it:

1. **Check the board silkscreen** — look for pads or pins labeled DIM,
   PWM, ADJ, or BL_PWM near the backlight LED driver IC or the panel
   connector.

2. **Identify the LED driver IC** — look for a small IC near an inductor
   (often marked 2R2 or 4R7) and a large capacitor. The DIM/PWM input
   is usually one of its pins.

3. **Verify the pad with a manual test** — with the board powered and
   EN held HIGH, briefly connect the candidate pad to GND through a
   1kΩ resistor. If the backlight turns off, you've found the DIM pin.

4. **Check the pin behavior:**
   - DIM → GND (1kΩ): backlight OFF
   - DIM floating: may be ON or OFF depending on the board's pull-up
   - DIM → 3.3V (1kΩ): backlight ON

   If mid-level DC voltages (e.g., 1.5V) also turn the backlight off,
   the pin is **digital** (expects clean PWM edges, not analog levels).
   Hardware PWM from the Pi 5 is ideal for this.

5. **Measure the idle voltage** — with DIM disconnected, measure the
   voltage on the pad. If it reads ~4–5V, the board has an internal
   pull-up. The 1kΩ series resistor in the wiring section protects the
   Pi GPIO from this higher voltage.

## Wiring

Connect the chosen GPIO pin to your display controller board's DIM/PWM
input through a series resistor:

```
Pi GPIO ── 1kΩ ── DIM pad on LCD controller board
Pi GND  ── GND on LCD controller board (common ground)
```

**Resistor values:**

- **1kΩ series resistor** (required) — placed between the GPIO pin and the
  DIM pad. Protects the GPIO if the DIM pin has an internal pull-up to a
  higher voltage (e.g., 5V). Limits worst-case current to ~1.7mA at the
  5V/3.3V mismatch.

- **4.7kΩ pull-down resistor** (optional) — placed between the DIM pad and
  GND. Holds the backlight OFF when the Pi is powered down or the GPIO is
  not yet initialized. Without this, the display controller's internal
  pull-up keeps the backlight on whenever the board has power. The 4.7kΩ
  value is strong enough to overcome most internal pull-ups (~10kΩ) while
  being easily overpowered by the 1kΩ drive during normal PWM operation.

```
               1kΩ
Pi GPIO ──────┤├────┬──── DIM pad
                    │
                   4.7kΩ  (optional, for boot-dark)
                    │
                   GND
```

Keep the backlight driver's EN (enable) pin held HIGH as required by
your board.

**Hardware PWM-capable GPIO pins on the Pi 5:**

| GPIO | Physical Pin | PWM Channel |
|------|-------------|-------------|
| 12   | 32          | PWM0_CHAN0  |
| 13   | 33          | PWM0_CHAN1  |
| 18   | 12          | PWM0_CHAN2  |
| 19   | 35          | PWM0_CHAN3  |

## Configuration

The tray writes `~/.config/brightness-control/settings.json`. Each profile
stores the five brightness and idle fields below. The tray mirrors the
active profile at the top level for compatibility. Use **Settings** to edit
profiles so the mirrored values stay in sync.

| Key                   | Default | Description                          |
|-----------------------|---------|--------------------------------------|
| power_mode            | auto    | auto, ac or battery                  |
| active_profile        | ac      | Last selected profile                |
| gpio_pin              | 12      | Hardware PWM GPIO (12, 13, 18, 19)   |
| brightness            | 100     | Last-set brightness percentage       |
| pwm_frequency         | 25000   | PWM frequency in Hz (board-dependent)|
| auto_dim_enabled      | false   | Enable idle dimming                  |
| auto_dim_minutes      | 5       | Minutes of idle before auto-dim      |
| hdmi_off_delay_minutes| 2       | Minutes after dim, 0 keeps HDMI on   |
| min_brightness        | 10      | Minimum brightness percentage        |

### PWM Frequency

Different LCD backlight driver ICs respond differently to PWM signals.
The default 25 kHz works well for boards that accept digital PWM
directly (e.g., TLT-IPAD3), but some drivers internally sample the
PWM and quantize it into a limited number of brightness steps. If you
see staircase-like brightness changes instead of smooth dimming, try
lowering the frequency.

**General guidance:**

- **25,000 Hz** (default) — silent, works well with most digital DIM
  inputs. Start here.
- **1,000–10,000 Hz** — try if 25 kHz only produces a few brightness
  levels. May introduce audible coil whine on some boards.
- **60–200 Hz** — can unlock more brightness steps on boards with
  internal PWM sampling, at the cost of potential flicker at the
  lowest end of this range.

To find the best frequency for your board, adjust the value in
Settings and observe whether brightness transitions become smoother.
If you hear coil whine or see flicker, increase the frequency.

## Integration

Brightness can be controlled by any process that writes to the sysfs
PWM interface. The tray app polls for external changes every 2 seconds
and updates its slider accordingly.

```bash
# Set brightness to 50% from a script:
CHIP=$(ls -d /sys/class/pwm/pwmchip* | head -1)
echo 20000 > "$CHIP/pwm0/duty_cycle"   # 20000/40000 = 50%
```

## Dependencies

- Raspberry Pi 5 (RP1 chip required for hardware PWM)
- Raspberry Pi OS Bookworm (Wayland or X11)
- python3-gi, gir1.2-gtk-3.0
- gir1.2-ayatanaappindicator3-0.1, ayatana-indicator-application
- python3-evdev (idle detection)
- wlr-randr (HDMI power management, Wayland only)
- wlopm (optional, required for HDMI power-off on HDMI-only desktops)
- python3-smbus2 (optional, only for DDC/CI)

## License

MIT
