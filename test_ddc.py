"""DDC/CI tests use fake DRM files and no hardware."""
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

import ddc
from idle_control import HDMIManager


class ProtocolTests(unittest.TestCase):
    def test_binding(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            machine = root / "machine"
            machine.write_text("pi")
            port = root / "card1-HDMI-A-1"
            port.mkdir()
            (port / "status").write_text("connected")
            (root / "i2c-22").mkdir()
            (port / "ddc").symlink_to(root / "i2c-22")
            edid = bytearray(128)
            edid[1:7] = b"\xff" * 6
            edid[-1] = -sum(edid) % 256
            (port / "edid").write_bytes(edid)
            bus, token = ddc.identify("HDMI-A-1", root, machine)
            self.assertEqual(bus, 22)
            machine.write_text("other-pi")
            self.assertNotEqual(token, ddc.identify("HDMI-A-1", root, machine)[1])
            edid[10] += 1
            (port / "edid").write_bytes(edid)
            with self.assertRaises(ValueError):
                ddc.identify("HDMI-A-1", root, machine)

    @patch("ddc.time.sleep")
    def test_caps(self, sleep):
        for values in (b"01 04 05", b"01 05", b"04"):
            data = b"vcp(D6(" + values + b"))"
            replies = [b"\xe3\0\0" + data, b"\xe3\0" + bytes([len(data)])]
            with patch("ddc.exchange", side_effect=replies):
                if values == b"01 04 05":
                    ddc.capabilities(None)
                else:
                    with self.assertRaises(ValueError):
                        ddc.capabilities(None)

    @patch("ddc.time.sleep")
    def test_only_retry_reads(self, sleep):
        with patch("ddc._exchange", side_effect=[ValueError(), b"ok"]) as exchange:
            self.assertEqual(ddc.exchange(None, [1, 0xd6], 11), b"ok")
            self.assertEqual(exchange.call_count, 2)
        with patch("ddc._exchange", side_effect=OSError()) as exchange:
            with self.assertRaises(OSError):
                ddc.exchange(None, [3, 0xd6, 0, 4])
            self.assertEqual(exchange.call_count, 1)

    def test_timeout(self):
        with patch("subprocess.run", side_effect=subprocess.TimeoutExpired("ddc", 2)):
            with self.assertLogs(level="WARNING"):
                self.assertIsNone(ddc.request("probe", "HDMI-A-1"))


class StandbyTests(unittest.TestCase):
    def setUp(self):
        self.m = HDMIManager()
        self.outputs = {"HDMI-A-1": {"enabled": True}}
        self.events = []
        self.m._power_state = lambda: [f"{n} on" for n, s in self.outputs.items() if s["enabled"]]
        def power(name, on):
            self.events.append("power-on" if on else "power-off")
            return True
        self.m._power = power
        self.m._query = lambda: self.outputs

        def change(name, enabled, layout=None):
            self.events.append("enable" if enabled else "disable")
            return True

        self.m._set = change
        self.fail = set()

        def request(action, output, token):
            self.events.append(action)
            return None if action in self.fail else "token"

        for mock in (patch("ddc.request", side_effect=request), patch("time.sleep"),
                     patch("idle_control._WakeCheck._settle", return_value=True)):
            mock.start()
            self.addCleanup(mock.stop)

    def cycle(self):
        self.assertTrue(self.m.outputs_off())
        self.assertTrue(self.m.outputs_restore())

    def test_default(self):
        self.cycle()
        self.assertEqual(self.events, ["power-off", "power-on"])

    def test_multiple_outputs(self):
        self.m.approval = "token"
        self.outputs["HDMI-A-2"] = {"enabled": True}
        self.assertIsNone(self.m.probe())
        self.cycle()
        self.assertEqual(self.events, ["power-off"] * 2 + ["power-on"] * 2)

    def test_preflight_failure_panel_already_awake(self):
        self.m.approval = "token"
        self.fail.add("check")
        self.assertTrue(self.m.outputs_off())
        self.fail.clear()
        self.assertTrue(self.m.outputs_restore())
        self.assertEqual(self.events, ["check", "power-off", "power-on", "check"])

    def test_preflight_failure_panel_asleep(self):
        self.m.approval = "token"
        with patch("ddc.request", side_effect=[None, None, "token", "token"]) as req:
            self.cycle()
        self.assertEqual([c.args[0] for c in req.call_args_list], ["check", "check", "on", "check"])
        self.assertTrue(all(c.args[1:] == ("HDMI-A-1", "token") for c in req.call_args_list))
        self.assertFalse(self.m.verify_after_restore)

    def test_revoked_approval(self):
        self.m.approval = "token"
        self.fail.add("check")
        self.assertTrue(self.m.outputs_off())
        self.m.approval = None
        self.assertTrue(self.m.outputs_restore())
        self.assertEqual(self.events, ["check", "power-off", "power-on"])

    def test_disconnect_after_recovery_rechecks_without_rewriting(self):
        self.m.approval = "token"
        with patch("ddc.request", side_effect=[None, None, "token", None, "token"]) as req:
            self.cycle()
        self.assertEqual([c.args[0] for c in req.call_args_list],
                         ["check", "check", "on", "check", "check"])
        self.assertEqual(self.m.approval, "token")

    def test_no_power_tool_keeps_desktop(self):
        self.m._power_state = lambda: []
        self.m.approval = "token"
        with self.assertLogs(level="WARNING"):
            self.assertFalse(self.m.outputs_off())
        self.assertFalse(self.events)
        self.assertFalse(self.m.saved_states)

    def test_second_display_failure_restores_first(self):
        self.outputs["HDMI-A-2"] = {"enabled": True}
        self.m._power = Mock(side_effect=[True, False, True, True])
        self.assertFalse(self.m.outputs_off())
        self.assertEqual([c.args for c in self.m._power.call_args_list], [
            ("HDMI-A-1", False), ("HDMI-A-2", False),
            ("HDMI-A-2", True), ("HDMI-A-1", True)])
        self.assertFalse(self.events)
        self.assertFalse(self.m.saved_states)
        self.assertFalse(self.m.powered_down)

    def test_order(self):
        self.m.approval = "token"
        self.cycle()
        self.assertEqual(self.events, ["check", "power-off", "off", "on", "power-on", "check"])
        self.assertTrue(self.m.accelerated)

    def test_ambiguous_write(self):
        self.m.approval = "token"
        self.fail.add("off")
        with self.assertLogs(level="WARNING"):
            self.cycle()
        self.assertIn("on", self.events)
        self.assertIsNone(self.m.approval)
        self.assertFalse(self.m.accelerated)

    def test_failed_confirmation(self):
        self.m.approval = "token"
        self.assertTrue(self.m.outputs_off())
        self.fail.update(["on", "check"])
        with self.assertLogs(level="WARNING"):
            self.assertTrue(self.m.outputs_restore())
        self.assertEqual(self.events.count("on"), 2)
        self.assertIn("power-on", self.events)
        self.assertIsNone(self.m.approval)

    def test_async_restore_returns_before_panel_check(self):
        queued = []
        self.m._dispatch = queued.append
        self.m.approval = "token"
        gate = threading.Event()
        with patch("idle_control._WakeCheck._settle", side_effect=lambda: gate.wait(2)):
            try:
                self.cycle()
                self.assertFalse(self.m.saved_states)
                self.assertEqual(self.events, ["check", "power-off", "off", "on", "power-on"])
                self.assertTrue(self.m._wake_check.is_alive())
            finally:
                gate.set()
                self.m.finish_wake()
        self.assertEqual(self.events[-1], "check")
        self.assertFalse(queued.pop()())

    def test_async_failure_applied_only_on_owner_thread(self):
        queued = []
        self.m._dispatch = queued.append
        self.m.approval = "token"
        self.fail.add("check")
        self.cycle()
        self.m._wake_check.join(2)
        self.assertEqual(self.events, ["check", "power-off", "power-on", "check", "on", "check", "check"])
        self.assertEqual(self.m.approval, "token")
        with self.assertLogs(level="WARNING"):
            self.assertFalse(queued.pop()())
        self.assertIsNone(self.m.approval)
        self.assertIsNone(self.m._wake_check)

    def test_cancel_during_check_prevents_recovery_write(self):
        queued = []
        self.m._dispatch = queued.append
        self.m.approval = "token"
        self.fail.add("check")
        self.assertTrue(self.m.outputs_off())
        entered = threading.Event()

        def stalled_check(*args):
            entered.set()
            self.m._wake_check.cancelled.wait(2)

        with patch("ddc.request", side_effect=stalled_check) as req:
            self.assertTrue(self.m.outputs_restore())
            self.assertTrue(entered.wait(2))
            self.m.finish_wake(cancel=True)
            req.assert_called_once_with("check", "HDMI-A-1", "token")
        self.m.approval = "replacement"
        self.assertFalse(queued.pop()())
        self.assertEqual(self.m.approval, "replacement")

    def test_new_standby_consumes_previous_failure_once(self):
        queued = []
        self.m._dispatch = queued.append
        self.m.approval = "token"
        self.fail.add("check")
        self.cycle()
        with self.assertLogs(level="WARNING"):
            self.assertTrue(self.m.outputs_off())
        self.assertIsNone(self.m.approval)
        self.assertEqual(self.events[-2:], ["check", "power-off"])
        self.m.approval = "replacement"
        self.assertFalse(queued.pop()())
        self.assertEqual(self.m.approval, "replacement")

    def test_async_worker_unavailable_keeps_recovery(self):
        self.m._dispatch = Mock()
        self.m.approval = "token"
        with patch("idle_control._WakeCheck.start", side_effect=RuntimeError()), \
                self.assertLogs(level="ERROR"):
            self.cycle()
        self.assertEqual(self.events[-2:], ["power-on", "check"])
        self.m._dispatch.assert_not_called()
        self.assertIsNone(self.m._wake_check)

    def power_mock(self, results):
        self.m.approval = "token"
        self.m._power_state = lambda: ["HDMI-A-1 on"]
        responses = iter(results)
        def power(name, enabled):
            self.events.append("power-on" if enabled else "power-off")
            return next(responses)
        self.m._power = power

    def test_retain_single_output(self):
        self.power_mock([True, True])
        self.cycle()
        self.assertEqual(self.events, ["check", "power-off", "off", "on", "power-on", "check"])
        self.assertFalse(self.m.powered_down)

    def test_uncertain_power_off(self):
        self.power_mock([False, True])
        self.assertFalse(self.m.outputs_off())
        self.assertFalse(self.m.saved_states)
        self.assertEqual(self.events, ["check", "power-off", "power-on"])

    def test_disabled_connector_and_suspended_ddc(self):
        self.outputs["HDMI-A-2"] = {"enabled": False}
        self.fail.add("off")
        self.m.approval = "token"
        with self.assertLogs(level="WARNING"):
            self.cycle()
        self.events.clear()
        self.cycle()
        self.assertEqual(self.events, ["power-off", "power-on"])

    def test_unknown_wake(self):
        self.power_mock([True, False, False, True])
        self.assertTrue(self.m.outputs_off())
        self.m._power_state = lambda: []
        with self.assertLogs(level="WARNING"):
            self.assertFalse(self.m.outputs_restore())
        self.assertTrue(self.m.outputs_restore())

    def test_power_restore_layout(self):
        self.power_mock([True, True])
        self.assertTrue(self.m.outputs_off())
        self.outputs["HDMI-A-1"] = {"enabled": True, "scale": "1"}
        with self.assertLogs(level="WARNING"):
            self.assertTrue(self.m.outputs_restore())
        self.assertIn("enable", self.events)

    def test_keep_failed_wake_for_retry(self):
        self.power_mock([True, False, False, True])
        self.assertTrue(self.m.outputs_off())
        self.m._power_state = lambda: ["HDMI-A-1 off"]
        with self.assertLogs(level="WARNING"):
            self.assertFalse(self.m.outputs_restore())
        self.assertTrue(self.m.saved_states)
        self.assertTrue(self.m.powered_down)
        self.assertTrue(self.m.outputs_restore())
        self.assertFalse(self.m.powered_down)
        self.assertEqual(self.events.count("on"), 1)

    def test_ambiguous_display(self):
        self.power_mock([])
        self.m._power_state = lambda: ["HDMI-A-1 on", "DP-1 on"]
        with self.assertLogs(level="WARNING"):
            self.assertFalse(self.m.outputs_off())
        self.assertFalse(self.events)

    def test_optional_power_tool(self):
        m = HDMIManager()
        with patch("subprocess.check_output", side_effect=FileNotFoundError()):
            self.assertFalse(m._power_off("HDMI-A-1"))
        with patch("subprocess.run", side_effect=subprocess.TimeoutExpired("wlopm", 2)):
            self.assertFalse(m._power("HDMI-A-1", True))
