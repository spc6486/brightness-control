import errno
import select
import subprocess
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from idle_control import HDMIManager, IdleWatcher


LAYOUT = """HDMI-A-1 "BookMac"
  Enabled: yes
  Modes:
    720x400 px, 70.082001 Hz
    2048x1536 px, 59.994999 Hz (preferred, current)
  Position: 0,0
  Transform: 180
  Scale: 2.000000
HDMI-A-2
  Enabled: no
DP-1 (enabled)
  1920x1080@60Hz (current)
"""


class OutputTests(unittest.TestCase):
    def test_sleep_restore(self):
        manager = HDMIManager()
        off = LAYOUT.replace("Enabled: yes", "Enabled: no")
        with patch("subprocess.check_output", side_effect=[LAYOUT, off, LAYOUT]), \
                patch("subprocess.run") as run:
            self.assertTrue(manager.outputs_off())
            self.assertTrue(manager.outputs_restore())
            self.assertEqual(run.call_count, 2)
            self.assertEqual(run.call_args_list[0].args[0],
                             ["wlr-randr", "--output", "HDMI-A-1", "--off"])
            self.assertEqual(run.call_args.args[0], [
                "wlr-randr", "--output", "HDMI-A-1", "--on",
                "--mode", "2048x1536@59.994999Hz", "--pos", "0,0",
                "--transform", "180", "--scale", "2.000000"])
            self.assertFalse(manager.saved_states)

    def test_legacy(self):
        state = HDMIManager._parse(LAYOUT)["DP-1"]
        self.assertEqual(state, {"enabled": True, "mode": "1920x1080@60Hz"})

    def test_no_false_success(self):
        with patch("subprocess.check_output", return_value=LAYOUT), \
                patch("subprocess.run"):
            with self.assertLogs(level="WARNING"):
                self.assertFalse(HDMIManager().outputs_off())

    def test_retry_restore(self):
        manager = HDMIManager()
        manager.saved_states["HDMI-A-1"] = {"mode": "2048x1536"}
        with patch("subprocess.check_output", return_value=LAYOUT), \
                patch("subprocess.run", side_effect=[subprocess.TimeoutExpired("wlr-randr", 5),
                                                     OSError(), None]):
            with self.assertLogs(level="ERROR"):
                self.assertFalse(manager.outputs_restore())
            self.assertTrue(manager.saved_states)
            self.assertTrue(manager.outputs_restore())
            self.assertFalse(manager.saved_states)


class InputTests(unittest.TestCase):
    def test_reused_path(self):
        for flag, error in [(select.POLLHUP, None), (select.POLLERR, None),
                            (select.POLLNVAL, None),
                            (select.POLLIN, OSError(errno.ENODEV, "removed")),
                            (select.POLLIN, BlockingIOError()), (select.POLLIN, None)]:
            with self.subTest(flag=flag, error=error):
                path = "/dev/input/event12"
                old, new = Mock(fd=15, path=path), Mock(fd=15, path=path)
                old.read.side_effect = error
                old.read.return_value = []
                new.read.return_value = [SimpleNamespace(type=2)]
                evdev = Mock()
                evdev.ecodes.EV_SYN = 0
                evdev.list_devices.return_value = [path]
                evdev.InputDevice.side_effect = [old, new]
                idle, active = Mock(), Mock()
                watcher = IdleWatcher(idle, active, lambda fn: fn())
                watcher.last_input = 0
                watcher.timeout_sec = 60
                poller = Mock()
                events = iter([[], [(15, flag)], [], [(15, select.POLLIN)]])

                def poll(timeout):
                    self.assertEqual(timeout, 1000)
                    result = next(events, None)
                    if result is None:
                        watcher.stop()
                    return result or []

                poller.poll.side_effect = poll
                with patch.dict("sys.modules", evdev=evdev), \
                        patch("select.poll", return_value=poller), \
                        patch("time.monotonic", side_effect=range(70, 90)):
                    watcher.run()
                idle.assert_called_once()
                active.assert_called_once()
                old.close.assert_called_once()
                new.close.assert_called_once()
                poller.unregister.assert_called_once_with(15)
                new.read.assert_called_once()
                self.assertEqual(watcher.last_input, 77)

    def test_retired_watcher_cannot_dim(self):
        pending = []
        idle = Mock()
        watcher = IdleWatcher(idle, Mock(), pending.append)
        watcher._notify(idle)
        watcher.stop()
        pending.pop()()
        idle.assert_not_called()


if __name__ == "__main__":
    unittest.main()
