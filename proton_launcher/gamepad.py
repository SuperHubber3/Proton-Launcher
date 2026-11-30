# SPDX-License-Identifier: GPL-3.0-only
"""Gamepad navigation from Linux evdev devices without extra dependencies.

The reader uses evdev (``/dev/input/event*``) rather than the legacy joystick
API (``/dev/input/js*``): ``joydev`` is often not loaded, and its button
numbers are only the order in which a driver registered its keys, so the same
index means different buttons on Xbox and PlayStation pads. evdev reports
semantic codes (``BTN_SOUTH``, ``ABS_HAT0X``) plus each axis's range. systemd's
``70-uaccess.rules`` grants the logged-in seat user access to joystick event
nodes, so the ``input`` group is not needed; devices that cannot be opened are
skipped silently.
"""

from __future__ import annotations

import errno
import fcntl
import os
import re
import struct
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

from PySide6.QtCore import QFileSystemWatcher, QObject, QSocketNotifier, QTimer, Signal

# struct input_event: struct timeval (two longs), __u16 type, __u16 code,
# __s32 value. 24 bytes on 64-bit hosts.
EVENT_FORMAT = "@llHHi"
EVENT_SIZE = struct.calcsize(EVENT_FORMAT)
LONG_BITS = struct.calcsize("@L") * 8

EV_SYN = 0x00
EV_KEY = 0x01
EV_ABS = 0x03
SYN_REPORT = 0
SYN_DROPPED = 3

BTN_SOUTH = 0x130
BTN_EAST = 0x131
BTN_NORTH = 0x133
BTN_WEST = 0x134
# Shoulder buttons (LB/RB, L1/R1).
BTN_TL = 0x136
BTN_TR = 0x137
BTN_SELECT = 0x13A
BTN_START = 0x13B
BTN_DPAD_UP = 0x220
BTN_DPAD_DOWN = 0x221
BTN_DPAD_LEFT = 0x222
BTN_DPAD_RIGHT = 0x223

ABS_X = 0x00
ABS_Y = 0x01
ABS_HAT0X = 0x10
ABS_HAT0Y = 0x11

DEFAULT_DEADZONE = 0.5
# Below this the stick lets go of a direction it already holds, so a stick
# resting near the threshold does not flicker between pressed and released.
DEFAULT_RELEASE = 0.35
DEFAULT_REPEAT_DELAY = 0.4
DEFAULT_REPEAT_INTERVAL = 0.12


class NavAction(StrEnum):
    UP = "up"
    DOWN = "down"
    LEFT = "left"
    RIGHT = "right"
    ACCEPT = "accept"
    BACK = "back"
    PROFILE = "profile"
    MENU = "menu"
    PREVIOUS_TAB = "previous-tab"
    NEXT_TAB = "next-tab"


DIRECTIONS = (NavAction.UP, NavAction.DOWN, NavAction.LEFT, NavAction.RIGHT)

# xpad reports the Xbox Y (top) button as BTN_WEST while hid-playstation
# reports Triangle (top) as BTN_NORTH, so both upper face buttons open the
# profile picker rather than guessing per driver.
BUTTON_ACTIONS = {
    BTN_SOUTH: NavAction.ACCEPT,
    BTN_EAST: NavAction.BACK,
    BTN_NORTH: NavAction.PROFILE,
    BTN_WEST: NavAction.PROFILE,
    BTN_START: NavAction.MENU,
    BTN_TL: NavAction.PREVIOUS_TAB,
    BTN_TR: NavAction.NEXT_TAB,
}
DPAD_BUTTONS = {
    BTN_DPAD_UP: NavAction.UP,
    BTN_DPAD_DOWN: NavAction.DOWN,
    BTN_DPAD_LEFT: NavAction.LEFT,
    BTN_DPAD_RIGHT: NavAction.RIGHT,
}


@dataclass(frozen=True, slots=True)
class InputEvent:
    type: int
    code: int
    value: int


def parse_events(data: bytes) -> tuple[list[InputEvent], bytes]:
    """Split raw ``struct input_event`` bytes; returns events and leftover bytes."""
    whole = len(data) - len(data) % EVENT_SIZE
    events = [
        InputEvent(event_type, code, value)
        for _sec, _usec, event_type, code, value in struct.iter_unpack(
            EVENT_FORMAT, data[:whole]
        )
    ]
    return events, data[whole:]


def pack_event(event_type: int, code: int, value: int) -> bytes:
    """Encode one event the way the kernel does; used to build test input."""
    return struct.pack(EVENT_FORMAT, 0, 0, event_type, code, value)


@dataclass(frozen=True, slots=True)
class AxisInfo:
    minimum: int = -32768
    maximum: int = 32767
    flat: int = 0

    def normalize(self, value: int) -> float:
        """Map a raw reading to -1.0..1.0 with the driver's flat zone at 0."""
        half = (self.maximum - self.minimum) / 2
        if half <= 0:
            return 0.0
        offset = value - (self.minimum + self.maximum) / 2
        if abs(offset) <= self.flat:
            return 0.0
        return max(-1.0, min(1.0, offset / half))


def stick_direction(
    x: float,
    y: float,
    previous: NavAction | None = None,
    *,
    deadzone: float = DEFAULT_DEADZONE,
    release: float = DEFAULT_RELEASE,
) -> NavAction | None:
    """The direction a stick points; evdev's Y axis grows downwards."""
    magnitude = max(abs(x), abs(y))
    threshold = release if previous is not None else deadzone
    if magnitude < threshold:
        return None
    if abs(y) >= abs(x):
        return NavAction.DOWN if y > 0 else NavAction.UP
    return NavAction.RIGHT if x > 0 else NavAction.LEFT


def _pick_direction(
    candidates: list[NavAction], previous: NavAction | None
) -> NavAction | None:
    # A diagonal on the D-pad keeps the direction already held, so brushing a
    # second arrow while scrolling does not change course.
    if not candidates:
        return None
    if previous in candidates:
        return previous
    vertical = [item for item in candidates if item in (NavAction.UP, NavAction.DOWN)]
    return vertical[0] if vertical else candidates[0]


class DirectionRepeater:
    """Turn a held direction into a press, then repeats after a delay."""

    def __init__(
        self,
        delay: float = DEFAULT_REPEAT_DELAY,
        interval: float = DEFAULT_REPEAT_INTERVAL,
    ):
        self.delay = delay
        self.interval = interval
        self.direction: NavAction | None = None
        self.next_at = 0.0

    def set(self, direction: NavAction | None, now: float) -> list[NavAction]:
        if direction == self.direction:
            return []
        self.direction = direction
        if direction is None:
            return []
        self.next_at = now + self.delay
        return [direction]

    def poll(self, now: float) -> list[NavAction]:
        if self.direction is None or now < self.next_at:
            return []
        # One repeat per poll: after a stall the list moves on by one, not by
        # every interval that was missed.
        self.next_at = now + self.interval
        return [self.direction]


@dataclass(slots=True)
class GamepadState:
    """Navigation state of one device, fed with its decoded events."""

    axes: dict[int, AxisInfo] = field(default_factory=dict)
    deadzone: float = DEFAULT_DEADZONE
    repeater: DirectionRepeater = field(default_factory=DirectionRepeater)
    stick: dict[int, float] = field(default_factory=lambda: {ABS_X: 0.0, ABS_Y: 0.0})
    hat: dict[int, int] = field(default_factory=lambda: {ABS_HAT0X: 0, ABS_HAT0Y: 0})
    dpad: set[NavAction] = field(default_factory=set)
    dropping: bool = False

    def feed(self, event: InputEvent, now: float) -> list[NavAction]:
        if event.type == EV_SYN:
            if event.code == SYN_DROPPED:
                # The kernel buffer overflowed; forget what is held rather than
                # scroll forever on a release that was lost.
                self.dropping = True
                self.reset()
                return []
            if event.code == SYN_REPORT:
                if self.dropping:
                    self.dropping = False
                    return []
                return self.repeater.set(self.direction(), now)
            return []
        if self.dropping:
            return []
        if event.type == EV_KEY:
            if event.code in DPAD_BUTTONS:
                direction = DPAD_BUTTONS[event.code]
                if event.value:
                    self.dpad.add(direction)
                else:
                    self.dpad.discard(direction)
                return []
            # 1 is a press; 2 is the kernel's autorepeat, which the repeater
            # replaces for directions and would double-launch for buttons.
            if event.value == 1 and event.code in BUTTON_ACTIONS:
                return [BUTTON_ACTIONS[event.code]]
            return []
        if event.type == EV_ABS:
            if event.code in self.hat:
                self.hat[event.code] = (event.value > 0) - (event.value < 0)
            elif event.code in self.stick:
                info = self.axes.get(event.code) or AxisInfo()
                self.stick[event.code] = info.normalize(event.value)
        return []

    def direction(self) -> NavAction | None:
        held = self.repeater.direction
        digital: list[NavAction] = list(self.dpad)
        if self.hat[ABS_HAT0Y]:
            digital.append(NavAction.DOWN if self.hat[ABS_HAT0Y] > 0 else NavAction.UP)
        if self.hat[ABS_HAT0X]:
            digital.append(
                NavAction.RIGHT if self.hat[ABS_HAT0X] > 0 else NavAction.LEFT
            )
        if digital:
            return _pick_direction(digital, held)
        return stick_direction(
            self.stick[ABS_X], self.stick[ABS_Y], held, deadzone=self.deadzone
        )

    def poll(self, now: float) -> list[NavAction]:
        return self.repeater.poll(now)

    def reset(self) -> None:
        self.stick = {ABS_X: 0.0, ABS_Y: 0.0}
        self.hat = {ABS_HAT0X: 0, ABS_HAT0Y: 0}
        self.dpad.clear()
        self.repeater.set(None, 0.0)


def capability_bits(text: str) -> int:
    """Parse a sysfs capability bitmap: hex longs, most significant first."""
    value = 0
    for word in text.split():
        value = (value << LONG_BITS) | int(word, 16)
    return value


def is_gamepad(key_capabilities: str) -> bool:
    try:
        bits = capability_bits(key_capabilities)
    except ValueError:
        return False
    return bool(bits >> BTN_SOUTH & 1)


def _event_number(path: Path) -> int:
    match = re.search(r"(\d+)$", path.name)
    return int(match.group(1)) if match else -1


def find_gamepads(
    sys_root: Path = Path("/sys/class/input"), dev_root: Path = Path("/dev/input")
) -> list[Path]:
    """Event nodes whose device reports gamepad face buttons."""
    found = []
    try:
        entries = sorted(sys_root.glob("event*"), key=_event_number)
    except OSError:
        return []
    for entry in entries:
        try:
            keys = (entry / "device" / "capabilities" / "key").read_text()
        except OSError:
            continue
        if is_gamepad(keys):
            found.append(dev_root / entry.name)
    return found


def _eviocgabs(code: int) -> int:
    # _IOR('E', 0x40 + code, struct input_absinfo), which is six __s32.
    return (2 << 30) | (24 << 16) | (ord("E") << 8) | (0x40 + code)


def read_axis_info(fd: int, code: int) -> AxisInfo | None:
    try:
        buffer = bytearray(24)
        fcntl.ioctl(fd, _eviocgabs(code), buffer, True)
    except OSError:
        return None
    _value, minimum, maximum, _fuzz, flat, _resolution = struct.unpack("6i", buffer)
    return AxisInfo(minimum, maximum, flat)


@dataclass(slots=True)
class _Device:
    path: Path
    fd: int
    state: GamepadState
    notifier: QSocketNotifier
    pending: bytes = b""


class GamepadMonitor(QObject):
    """Read every connected gamepad and emit navigation actions.

    ``action`` carries the action name and the device path, so callers can
    drop the same press reported by a physical pad and a virtual copy of it.
    """

    action = Signal(str, str)
    devices_changed = Signal(int)

    RESCAN_DELAYS_MS = (300, 2000)
    REPEAT_TICK_MS = 30

    def __init__(
        self,
        parent: QObject | None = None,
        *,
        dev_root: Path = Path("/dev/input"),
        sys_root: Path = Path("/sys/class/input"),
        clock: Callable[[], float] = time.monotonic,
    ):
        super().__init__(parent)
        self.dev_root = dev_root
        self.sys_root = sys_root
        self.clock = clock
        self.devices: dict[Path, _Device] = {}
        self.unreadable: set[Path] = set()
        self.running = False
        self.watcher = QFileSystemWatcher(self)
        self.watcher.directoryChanged.connect(self._schedule_rescan)
        self.fallback_timer = QTimer(self)
        self.fallback_timer.setInterval(5000)
        self.fallback_timer.timeout.connect(self._poll)
        self.rescan_timers = []
        for delay in self.RESCAN_DELAYS_MS:
            timer = QTimer(self)
            timer.setSingleShot(True)
            timer.setInterval(delay)
            timer.timeout.connect(self.rescan)
            self.rescan_timers.append(timer)
        self.repeat_timer = QTimer(self)
        self.repeat_timer.setInterval(self.REPEAT_TICK_MS)
        self.repeat_timer.timeout.connect(self._repeat)

    def start(self) -> None:
        if self.running:
            return
        self.running = True
        self._watch()
        self.rescan()

    def _watch(self) -> None:
        """Watch the device folder, or poll while that is not possible.

        udev creates the node first and applies the uaccess ACL a moment
        later, so hotplug rescans twice. Without inotify, or while the folder
        is missing (the watcher drops a folder that is removed), poll instead
        and try to watch again on every poll.
        """
        folder = str(self.dev_root)
        if folder in self.watcher.directories() or self.watcher.addPath(folder):
            self.fallback_timer.stop()
        elif not self.fallback_timer.isActive():
            self.fallback_timer.start()

    def stop(self) -> None:
        self.running = False
        if self.watcher.directories():
            self.watcher.removePaths(self.watcher.directories())
        self.fallback_timer.stop()
        self.repeat_timer.stop()
        for timer in self.rescan_timers:
            timer.stop()
        for path in list(self.devices):
            self._close(path)
        self.unreadable.clear()

    def _schedule_rescan(self, *_args) -> None:
        if not self.running:
            return
        # The folder itself may have been removed, which ends its watch.
        self._watch()
        for timer in self.rescan_timers:
            timer.start()

    def _poll(self) -> None:
        self._watch()
        self.rescan()

    def rescan(self) -> None:
        if not self.running:
            return
        wanted = find_gamepads(self.sys_root, self.dev_root)
        before = len(self.devices)
        for path in list(self.devices):
            if path not in wanted:
                self._close(path)
        self.unreadable &= set(wanted)
        for path in wanted:
            if path not in self.devices:
                self._open(path)
        if len(self.devices) != before:
            self.devices_changed.emit(len(self.devices))

    def _open(self, path: Path) -> None:
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
        except OSError:
            # Usually EACCES: no uaccess ACL and not in the input group.
            self.unreadable.add(path)
            return
        self.unreadable.discard(path)
        axes = {
            code: info
            for code in (ABS_X, ABS_Y)
            if (info := read_axis_info(fd, code)) is not None
        }
        notifier = QSocketNotifier(fd, QSocketNotifier.Read, self)
        notifier.activated.connect(lambda *_args, path=path: self._read(path))
        self.devices[path] = _Device(path, fd, GamepadState(axes), notifier)

    def _close(self, path: Path) -> None:
        device = self.devices.pop(path, None)
        if device is None:
            return
        device.notifier.setEnabled(False)
        device.notifier.deleteLater()
        try:
            os.close(device.fd)
        except OSError:
            pass

    def _read(self, path: Path) -> None:
        device = self.devices.get(path)
        if device is None:
            return
        data = device.pending
        while True:
            try:
                chunk = os.read(device.fd, EVENT_SIZE * 64)
            except BlockingIOError:
                break
            except OSError as error:
                if error.errno == errno.EINTR:
                    continue
                # ENODEV: unplugged. The rescan after the node vanishes would
                # close it too, but the notifier would spin until then.
                self._close(path)
                self.devices_changed.emit(len(self.devices))
                return
            if not chunk:
                break
            data += chunk
        self.feed(path, data)

    def feed(self, path: Path, data: bytes) -> list[NavAction]:
        """Decode ``data`` for the device at ``path`` and emit its actions."""
        device = self.devices.get(path)
        if device is None:
            return []
        events, device.pending = parse_events(data)
        now = self.clock()
        actions = [
            action for event in events for action in device.state.feed(event, now)
        ]
        for action in actions:
            self.action.emit(action.value, str(path))
        self._update_repeat_timer()
        return actions

    def _update_repeat_timer(self) -> None:
        held = any(
            device.state.repeater.direction is not None
            for device in self.devices.values()
        )
        if held and not self.repeat_timer.isActive():
            self.repeat_timer.start()
        elif not held:
            self.repeat_timer.stop()

    def _repeat(self) -> None:
        now = self.clock()
        for path, device in list(self.devices.items()):
            for action in device.state.poll(now):
                self.action.emit(action.value, str(path))
        self._update_repeat_timer()
