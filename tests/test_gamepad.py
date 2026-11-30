# SPDX-License-Identifier: GPL-3.0-only
from __future__ import annotations

import os
import tempfile
import time
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from proton_launcher.gamepad import (  # noqa: E402
    ABS_HAT0X,
    ABS_HAT0Y,
    ABS_X,
    ABS_Y,
    BTN_DPAD_DOWN,
    BTN_DPAD_RIGHT,
    BTN_EAST,
    BTN_NORTH,
    BTN_SOUTH,
    BTN_START,
    BTN_WEST,
    EV_ABS,
    EV_KEY,
    EV_SYN,
    EVENT_SIZE,
    LONG_BITS,
    SYN_DROPPED,
    SYN_REPORT,
    AxisInfo,
    DirectionRepeater,
    GamepadMonitor,
    GamepadState,
    InputEvent,
    NavAction,
    capability_bits,
    find_gamepads,
    is_gamepad,
    pack_event,
    parse_events,
    stick_direction,
)

SYN = pack_event(EV_SYN, SYN_REPORT, 0)
# /sys/class/input/eventN/device/capabilities/key of an Xbox 360 pad (xpad).
XPAD_KEYS = "7cdb000000000000 0 0 0 0"
POWER_BUTTON_KEYS = "8000 10000000000000 0"


def feed_bytes(state: GamepadState, data: bytes, now: float) -> list[NavAction]:
    events, rest = parse_events(data)
    assert rest == b""
    return [action for event in events for action in state.feed(event, now)]


class ParsingTests(unittest.TestCase):
    def test_parse_events_decodes_kernel_layout_and_keeps_partial_tail(self):
        data = pack_event(EV_KEY, BTN_SOUTH, 1) + SYN
        events, rest = parse_events(data + data[:5])
        self.assertEqual(
            events,
            [InputEvent(EV_KEY, BTN_SOUTH, 1), InputEvent(EV_SYN, SYN_REPORT, 0)],
        )
        self.assertEqual(rest, data[:5])
        self.assertEqual(len(data), 2 * EVENT_SIZE)

    def test_event_size_matches_struct_input_event(self):
        # struct timeval is two longs, then __u16, __u16, __s32.
        self.assertEqual(EVENT_SIZE, 2 * (LONG_BITS // 8) + 8)

    def test_negative_values_survive(self):
        events, _ = parse_events(pack_event(EV_ABS, ABS_HAT0X, -1))
        self.assertEqual(events[0].value, -1)


class ButtonTests(unittest.TestCase):
    def test_face_buttons_map_to_actions_on_press_only(self):
        state = GamepadState()
        for code, action in (
            (BTN_SOUTH, NavAction.ACCEPT),
            (BTN_EAST, NavAction.BACK),
            (BTN_NORTH, NavAction.PROFILE),
            (BTN_WEST, NavAction.PROFILE),
            (BTN_START, NavAction.MENU),
        ):
            self.assertEqual(
                feed_bytes(state, pack_event(EV_KEY, code, 1) + SYN, 0.0), [action]
            )
            self.assertEqual(
                feed_bytes(state, pack_event(EV_KEY, code, 0) + SYN, 0), []
            )

    def test_kernel_autorepeat_does_not_launch_twice(self):
        state = GamepadState()
        self.assertEqual(feed_bytes(state, pack_event(EV_KEY, BTN_SOUTH, 2), 0.0), [])


class DirectionTests(unittest.TestCase):
    def test_hat_press_repeats_after_delay(self):
        state = GamepadState(repeater=DirectionRepeater(delay=0.4, interval=0.1))
        self.assertEqual(
            feed_bytes(state, pack_event(EV_ABS, ABS_HAT0X, 1) + SYN, 10.0),
            [NavAction.RIGHT],
        )
        self.assertEqual(state.poll(10.39), [])
        self.assertEqual(state.poll(10.41), [NavAction.RIGHT])
        self.assertEqual(state.poll(10.45), [])
        self.assertEqual(state.poll(10.52), [NavAction.RIGHT])
        # A long stall yields one repeat, not a burst.
        self.assertEqual(state.poll(15.0), [NavAction.RIGHT])
        self.assertEqual(
            feed_bytes(state, pack_event(EV_ABS, ABS_HAT0X, 0) + SYN, 15.01), []
        )
        self.assertEqual(state.poll(20.0), [])

    def test_hat_up_is_negative_y(self):
        state = GamepadState()
        self.assertEqual(
            feed_bytes(state, pack_event(EV_ABS, ABS_HAT0Y, -1) + SYN, 0.0),
            [NavAction.UP],
        )

    def test_changing_direction_presses_immediately(self):
        state = GamepadState()
        feed_bytes(state, pack_event(EV_ABS, ABS_HAT0X, 1) + SYN, 0.0)
        self.assertEqual(
            feed_bytes(
                state,
                pack_event(EV_ABS, ABS_HAT0X, 0)
                + pack_event(EV_ABS, ABS_HAT0Y, 1)
                + SYN,
                0.05,
            ),
            [NavAction.DOWN],
        )

    def test_dpad_buttons_and_diagonals_keep_the_held_direction(self):
        state = GamepadState()
        self.assertEqual(
            feed_bytes(state, pack_event(EV_KEY, BTN_DPAD_RIGHT, 1) + SYN, 0.0),
            [NavAction.RIGHT],
        )
        self.assertEqual(
            feed_bytes(state, pack_event(EV_KEY, BTN_DPAD_DOWN, 1) + SYN, 0.1), []
        )
        self.assertEqual(
            feed_bytes(state, pack_event(EV_KEY, BTN_DPAD_RIGHT, 0) + SYN, 0.2),
            [NavAction.DOWN],
        )

    def test_events_wait_for_the_report_boundary(self):
        state = GamepadState()
        self.assertEqual(feed_bytes(state, pack_event(EV_ABS, ABS_HAT0X, 1), 0.0), [])
        self.assertEqual(feed_bytes(state, SYN, 0.0), [NavAction.RIGHT])

    def test_dropped_events_release_everything(self):
        state = GamepadState()
        feed_bytes(state, pack_event(EV_ABS, ABS_HAT0X, 1) + SYN, 0.0)
        dropped = pack_event(EV_SYN, SYN_DROPPED, 0)
        self.assertEqual(
            feed_bytes(state, dropped + pack_event(EV_ABS, ABS_HAT0Y, 1) + SYN, 0.1),
            [],
        )
        self.assertIsNone(state.repeater.direction)
        self.assertEqual(state.poll(5.0), [])


class StickTests(unittest.TestCase):
    def test_axis_normalisation_uses_range_and_flat(self):
        dualsense = AxisInfo(0, 255, 0)
        self.assertAlmostEqual(dualsense.normalize(255), 1.0)
        self.assertAlmostEqual(dualsense.normalize(0), -1.0)
        self.assertAlmostEqual(dualsense.normalize(127.5), 0.0)
        xbox = AxisInfo(-32768, 32767, 128)
        self.assertEqual(xbox.normalize(100), 0.0)
        self.assertEqual(AxisInfo(5, 5).normalize(5), 0.0)

    def test_deadzone_and_release_hysteresis(self):
        self.assertIsNone(stick_direction(0.45, 0.0))
        self.assertEqual(stick_direction(0.6, 0.0), NavAction.RIGHT)
        self.assertEqual(stick_direction(0.4, 0.0, NavAction.RIGHT), NavAction.RIGHT)
        self.assertIsNone(stick_direction(0.3, 0.0, NavAction.RIGHT))
        self.assertEqual(stick_direction(0.2, -0.9), NavAction.UP)
        self.assertEqual(stick_direction(-0.9, 0.2), NavAction.LEFT)

    def test_stick_events_navigate_with_deadzone(self):
        state = GamepadState(axes={ABS_X: AxisInfo(0, 255, 0), ABS_Y: AxisInfo(0, 255)})
        # 180 is 41 % of the way out: inside the 50 % deadzone.
        self.assertEqual(
            feed_bytes(state, pack_event(EV_ABS, ABS_X, 180) + SYN, 0.0), []
        )
        self.assertEqual(
            feed_bytes(state, pack_event(EV_ABS, ABS_X, 230) + SYN, 0.1),
            [NavAction.RIGHT],
        )
        # Easing back to 41 % still holds; 29 % lets go.
        self.assertEqual(
            feed_bytes(state, pack_event(EV_ABS, ABS_X, 180) + SYN, 0.2), []
        )
        self.assertEqual(state.repeater.direction, NavAction.RIGHT)
        feed_bytes(state, pack_event(EV_ABS, ABS_X, 165) + SYN, 0.3)
        self.assertIsNone(state.repeater.direction)

    def test_dpad_wins_over_stick(self):
        state = GamepadState()
        feed_bytes(state, pack_event(EV_ABS, ABS_Y, 32767) + SYN, 0.0)
        self.assertEqual(state.repeater.direction, NavAction.DOWN)
        self.assertEqual(
            feed_bytes(state, pack_event(EV_ABS, ABS_HAT0X, -1) + SYN, 0.1),
            [NavAction.LEFT],
        )


class DiscoveryTests(unittest.TestCase):
    @unittest.skipUnless(LONG_BITS == 64, "sample bitmap is from a 64-bit kernel")
    def test_capability_bitmaps(self):
        self.assertTrue(is_gamepad(XPAD_KEYS))
        self.assertFalse(is_gamepad(POWER_BUTTON_KEYS))
        self.assertTrue(capability_bits("1 0") >> LONG_BITS & 1)

    def test_garbage_capabilities_are_not_a_gamepad(self):
        self.assertFalse(is_gamepad("not hex"))
        self.assertFalse(is_gamepad(""))

    def test_find_gamepads_reads_sysfs(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pad_bits = format(1 << (BTN_SOUTH % LONG_BITS), "x")
            pad = " ".join([pad_bits] + ["0"] * (BTN_SOUTH // LONG_BITS))
            for name, keys in (
                ("event10", pad),
                ("event2", pad),
                ("event3", "0"),
                ("mouse0", pad),
            ):
                capabilities = root / "sys" / name / "device" / "capabilities"
                capabilities.mkdir(parents=True)
                (capabilities / "key").write_text(keys + "\n")
            (root / "sys" / "event4").mkdir()
            found = find_gamepads(root / "sys", root / "dev")
        self.assertEqual(found, [root / "dev" / "event2", root / "dev" / "event10"])


class MonitorTests(unittest.TestCase):
    """Synthetic bytes through a FIFO standing in for /dev/input/eventN."""

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.sys_root = self.root / "sys"
        self.dev_root = self.root / "dev"
        self.dev_root.mkdir()
        self.writers: list[int] = []
        self.monitor = GamepadMonitor(dev_root=self.dev_root, sys_root=self.sys_root)
        self.actions: list[tuple[str, str]] = []
        self.monitor.action.connect(
            lambda name, path: self.actions.append((name, path))
        )

    def tearDown(self):
        self.monitor.stop()
        for fd in self.writers:
            os.close(fd)
        self.directory.cleanup()

    def add_pad(self, name: str) -> Path:
        pad_bits = format(1 << (BTN_SOUTH % LONG_BITS), "x")
        keys = " ".join([pad_bits] + ["0"] * (BTN_SOUTH // LONG_BITS))
        capabilities = self.sys_root / name / "device" / "capabilities"
        capabilities.mkdir(parents=True)
        (capabilities / "key").write_text(keys)
        node = self.dev_root / name
        os.mkfifo(node)
        return node

    def process_until(self, condition, timeout: float = 2.0) -> None:
        deadline = time.monotonic() + timeout
        while not condition() and time.monotonic() < deadline:
            QCoreApplication.processEvents()
            time.sleep(0.01)

    def test_reads_actions_from_a_device_and_drops_it_when_removed(self):
        node = self.add_pad("event7")
        self.monitor.start()
        self.assertIn(node, self.monitor.devices)
        writer = os.open(node, os.O_WRONLY | os.O_NONBLOCK)
        self.writers.append(writer)
        # Split mid-event: the reader must keep the partial tail.
        data = pack_event(EV_KEY, BTN_SOUTH, 1) + SYN
        os.write(writer, data[:7])
        self.process_until(lambda: False, timeout=0.1)
        os.write(writer, data[7:])
        self.process_until(lambda: self.actions)
        self.assertEqual(self.actions, [("accept", str(node))])

        os.unlink(node)
        for path in sorted(self.sys_root.joinpath("event7").rglob("*"), reverse=True):
            path.unlink() if path.is_file() else path.rmdir()
        self.sys_root.joinpath("event7").rmdir()
        self.monitor.rescan()
        self.assertEqual(self.monitor.devices, {})

    def test_held_direction_repeats_through_the_timer(self):
        node = self.add_pad("event8")
        self.monitor.start()
        writer = os.open(node, os.O_WRONLY | os.O_NONBLOCK)
        self.writers.append(writer)
        os.write(writer, pack_event(EV_ABS, ABS_HAT0Y, 1) + SYN)
        self.process_until(lambda: len(self.actions) >= 2, timeout=3.0)
        self.assertGreaterEqual(len(self.actions), 2)
        self.assertTrue(all(name == "down" for name, _ in self.actions))
        os.write(writer, pack_event(EV_ABS, ABS_HAT0Y, 0) + SYN)
        self.process_until(lambda: not self.monitor.repeat_timer.isActive())
        self.assertFalse(self.monitor.repeat_timer.isActive())

    def test_device_folder_recreated_is_watched_again(self):
        self.monitor.start()
        watched = str(self.dev_root)
        self.assertEqual(self.monitor.watcher.directories(), [watched])
        self.dev_root.rmdir()
        self.process_until(lambda: not self.monitor.watcher.directories())
        self.assertEqual(self.monitor.watcher.directories(), [])
        # Without the folder there is nothing to watch: poll until it returns.
        self.assertTrue(self.monitor.fallback_timer.isActive())
        self.dev_root.mkdir()
        self.monitor.fallback_timer.timeout.emit()
        self.assertEqual(self.monitor.watcher.directories(), [watched])
        self.assertFalse(self.monitor.fallback_timer.isActive())
        # Hotplug is noticed through the watch again.
        node = self.add_pad("event6")
        self.process_until(lambda: node in self.monitor.devices)
        self.assertIn(node, self.monitor.devices)

    @unittest.skipIf(os.geteuid() == 0, "root can open any device")
    def test_unreadable_devices_are_skipped_silently(self):
        node = self.add_pad("event9")
        os.chmod(node, 0)
        self.monitor.start()
        self.assertEqual(self.monitor.devices, {})
        self.assertIn(node, self.monitor.unreadable)
        # The uaccess ACL arrives later; a hotplug rescan picks it up.
        os.chmod(node, 0o600)
        self.monitor.rescan()
        self.assertIn(node, self.monitor.devices)


if __name__ == "__main__":
    unittest.main()
