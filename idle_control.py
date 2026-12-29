"""Input hotplug and Wayland output management for Brightness Control."""

import ddc
import logging
import re
import select
import subprocess
import threading
import time


class IdleWatcher(threading.Thread):
    """Keep a changing set of evdev handles without grabbing any devices."""

    def __init__(self, on_idle, on_active, dispatch):
        super().__init__(daemon=True, name="idle-watcher")
        self._on_idle = on_idle
        self._on_active = on_active
        self._dispatch = dispatch
        self._stopped = threading.Event()
        self.timeout_sec = 300
        self.last_input = time.monotonic()
        self._idle = False

    def update_timeout(self, minutes):
        self.timeout_sec = max(60, minutes * 60)

    def stop(self):
        self._stopped.set()

    def _notify(self, callback):
        # A settings change can retire this watcher before GTK runs the callback.
        def deliver():
            if not self._stopped.is_set():
                callback()
            return False
        self._dispatch(deliver)

    def run(self):
        try:
            import evdev
        except ImportError:
            logging.error("python3-evdev missing, idle detection disabled")
            return

        poller = select.poll()
        devices = {}
        next_scan = 0

        def discard(fd):
            device = devices.pop(fd)
            poller.unregister(fd)
            logging.info("Input disconnected: %s", device.path)
            try:
                device.close()
            except OSError:
                pass

        try:
            while not self._stopped.is_set():
                now = time.monotonic()
                if now >= next_scan:
                    next_scan = now + 2
                    watched = {d.path for d in devices.values()}
                    try:
                        paths = set(evdev.list_devices())
                    except OSError:
                        paths = set()
                    for path in paths - watched:
                        try:
                            device = evdev.InputDevice(path)
                        except OSError:
                            continue
                        devices[device.fd] = device
                        poller.register(device.fd, select.POLLIN)
                        logging.info("Monitoring input: %s (%s)", path, device.name)

                activity = False
                for fd, flags in poller.poll(1000):
                    # A removed node remains readable forever, even if the
                    # kernel has already reused its /dev/input/eventN name.
                    if flags & (select.POLLERR | select.POLLHUP | select.POLLNVAL):
                        discard(fd)
                        continue
                    try:
                        events = list(devices[fd].read())
                    except BlockingIOError:
                        events = []
                    except OSError:
                        discard(fd)
                        continue
                    if not events:
                        # Reopen on the next bounded scan instead of spinning.
                        discard(fd)
                    elif any(event.type != evdev.ecodes.EV_SYN for event in events):
                        activity = True

                now = time.monotonic()
                if activity:
                    self.last_input = now
                    if self._idle:
                        self._idle = False
                        self._notify(self._on_active)
                elif devices and not self._idle and now - self.last_input >= self.timeout_sec:
                    self._idle = True
                    self._notify(self._on_idle)
        finally:
            for device in devices.values():
                device.close()


class _WakeCheck(threading.Thread):
    """One bounded panel check. Only the owner thread changes HDMIManager."""

    def __init__(self, name, token, notify):
        super().__init__(name="ddc-wake")
        self.output = name
        self.token = token
        self.notify = notify
        self.cancelled = threading.Event()
        self.confirmed = False

    def _settle(self):
        return not self.cancelled.wait(2)

    def run(self):
        try:
            if not self._settle():
                return
            self.confirmed = bool(ddc.request("check", self.output, self.token))
            if self.confirmed or self.cancelled.is_set():
                return
            # Some controllers only accept DDC once HDMI is transmitting.
            ddc.request("on", self.output, self.token)
            # The connector may briefly disappear after D6 on. Allow one
            # extra read after settling, never another recovery write.
            for _ in range(2):
                if not self._settle():
                    return
                if ddc.request("check", self.output, self.token):
                    self.confirmed = True
                    logging.info("DDC panel wake recovered on %s", self.output)
                    return
        except Exception:
            logging.exception("DDC wake check failed on %s", self.output)
        finally:
            self.notify(self)


class HDMIManager:
    """Disable only active HDMI outputs and remember their Wayland layout."""

    def __init__(self, dispatch=None):
        self._dispatch = dispatch
        self._wake_check = None
        self.saved_states = {}
        self.approval = None
        self.pending = {}
        self.verify_after_restore = {}
        self.powered_down = set()
        self.accelerated = False

    def probe(self):
        """Test one unambiguous active display. Never scan unrelated buses."""
        try:
            active = [name for name, state in self._query().items()
                      if name.startswith("HDMI-") and state["enabled"]]
        except (OSError, subprocess.SubprocessError):
            return None
        return ddc.request("probe", active[0]) if len(active) == 1 else None

    def _standby(self, name):
        token = self.approval
        # Even a timed-out write may have put the panel to sleep.
        self.pending[name] = token
        time.sleep(.25)
        self.accelerated = bool(ddc.request("off", name, token))
        if not self.accelerated:
            self.approval = None
            logging.warning("DDC suspended for this session, retaining wake recovery")

    def _confirm_wake(self, name, token):
        self.finish_wake()

        def notify(check):
            self._dispatch(lambda: self._complete_wake(check))

        check = _WakeCheck(name, token, notify if self._dispatch else self._complete_wake)
        self._wake_check = check
        if self._dispatch:
            try:
                check.start()
                return
            except RuntimeError:
                logging.exception("Cannot start wake worker, checking synchronously")
                check.notify = self._complete_wake
        check.run()

    def _complete_wake(self, check):
        # A queued GTK callback may arrive after cancellation or another cycle.
        if check is not self._wake_check:
            return False
        self._wake_check = None
        if not check.cancelled.is_set():
            if check.confirmed:
                logging.info("DDC panel power confirmed on %s", check.output)
            else:
                logging.warning("DDC wake unconfirmed, using standard HDMI for this session")
                self.accelerated = False
                self.approval = None
        return False

    def finish_wake(self, cancel=False):
        """Serialize a new standby, compatibility decision or exit with pending DDC."""
        check = self._wake_check
        if check is not None:
            if cancel:
                check.cancelled.set()
            check.join()
            self._complete_wake(check)

    @staticmethod
    def _parse(text):
        states = {}
        state = None
        for line in text.splitlines():
            if not line.strip():
                continue
            if not line[0].isspace():
                state = {"enabled": "(enabled)" in line}
                states[line.split()[0]] = state
                continue
            if state is None:
                continue
            key, _, value = line.strip().partition(":")
            if key == "Enabled":
                state["enabled"] = value.strip().lower() == "yes"
            elif key in ("Position", "Transform", "Scale"):
                field = "pos" if key == "Position" else key.lower()
                state[field] = value.strip().replace(" ", "")
            elif "current" in line:
                mode = re.match(r"\s*(\d+x\d+)(?:\s*px,\s*|\s*@\s*)([\d.]+)\s*Hz", line)
                if mode:
                    state["mode"] = f"{mode[1]}@{mode[2]}Hz"
        return states

    def _query(self):
        text = subprocess.check_output(["wlr-randr"], text=True, timeout=5)
        return self._parse(text)

    def _set(self, name, enabled, layout=None):
        cmd = ["wlr-randr", "--output", name, "--on" if enabled else "--off"]
        for field, value in (layout or {}).items():
            if field != "enabled":
                cmd.extend(["--" + field, value])
        try:
            subprocess.run(cmd, check=True, capture_output=True, timeout=5)
            observed = self._query().get(name, {})
            return observed.get("enabled") == enabled
        except (OSError, subprocess.SubprocessError) as exc:
            logging.warning("Output change failed for %s: %s", name, exc)
            return False

    @staticmethod
    def _power_state():
        try:
            return subprocess.check_output(["wlopm"], text=True, timeout=1).splitlines()
        except (OSError, subprocess.SubprocessError):
            return []

    def _power(self, name, on):
        action = "on" if on else "off"
        try:
            subprocess.run(["wlopm", "--" + action, name], check=True,
                           capture_output=True, timeout=2)
            return f"{name} {action}" in self._power_state()
        except (OSError, subprocess.SubprocessError):
            return False

    def _power_off(self, name):
        # Removing the last logical output can orphan keyboard focus.
        if f"{name} on" not in self._power_state():
            return False
        self.powered_down.add(name)
        if self._power(name, False):
            logging.info("HDMI power off with layout retained on %s", name)
            return True
        # A timeout can leave the display off. Reverse it before falling
        # back and remember any uncertain state for the wake retries.
        if self._power(name, True):
            self.powered_down.discard(name)
        return False

    def _restore(self, name, state):
        if name in self.powered_down:
            if self._power(name, True):
                try:
                    if self._query().get(name) == state:
                        return True
                except (OSError, subprocess.SubprocessError):
                    pass
            logging.warning("Power-only wake unconfirmed on %s, restoring layout", name)
        restored = self._set(name, True, state)
        if not restored:
            self.accelerated = False
            restored = self._set(name, True)
        # A logically enabled output can still have its power switched off.
        if restored and name in self.powered_down and f"{name} on" not in self._power_state():
            return self._power(name, True)
        return restored

    def outputs_off(self):
        self.finish_wake()
        self.accelerated = False
        if self.saved_states:
            return False
        try:
            states = self._query()
        except (OSError, subprocess.SubprocessError) as exc:
            logging.warning("Cannot query HDMI: %s", exc)
            return False
        active = [n for n, state in states.items() if n.startswith("HDMI-") and state["enabled"]]
        # DDC approval controls only the extra panel command. Never remove
        # the last desktop output, even if DDC fails or has been suspended.
        retain_layout = len(active) == sum(state["enabled"] for state in states.values())
        if active and retain_layout and sorted(self._power_state()) != sorted(
                f"{name} on" for name in active):
            logging.warning("Cannot confirm display power state, retaining layout")
            return False
        target = None
        if self.approval and len(active) == 1:
            if ddc.request("check", active[0], self.approval):
                target = active[0]
        for name, state in states.items():
            if name.startswith("HDMI-") and state["enabled"]:
                self.saved_states[name] = state
                if retain_layout:
                    if self._power_off(name):
                        continue
                    if name not in self.powered_down:
                        del self.saved_states[name]
                    self.outputs_restore()
                    return False
                if not self._set(name, False):
                    # A timeout can leave a partially applied change.
                    logging.warning("Could not confirm HDMI off for %s", name)
                    self.outputs_restore()
                    return False
        if target:
            self._standby(target)
        elif self.approval and len(active) == 1:
            # A failed preflight rules out D6 off. The panel may still enter
            # standby on signal loss and need D6 on after HDMI returns.
            self.verify_after_restore[active[0]] = self.approval
        return bool(self.saved_states)

    def outputs_restore(self):
        for name, state in list(self.saved_states.items()):
            token = self.pending.pop(name, None)
            if token:
                ddc.request("on", name, token)
                time.sleep(.55)
            restored = self._restore(name, state)
            if token:
                self._confirm_wake(name, token)
            if restored:
                fallback = self.verify_after_restore.pop(name, None)
                if fallback and fallback == self.approval:
                    # The helper revalidates the display identity on every call.
                    self._confirm_wake(name, fallback)
                self.powered_down.discard(name)
                del self.saved_states[name]
            else:
                logging.error("Could not re-enable %s", name)
        return not self.saved_states
