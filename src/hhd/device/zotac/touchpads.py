import struct
from typing import Iterator, Literal, Sequence

from hhd.controller import Button, Event, can_read
from hhd.controller.physical.evdev import B as EC
from hhd.controller.physical.evdev import GenericGamepadEvdev
from hhd.controller.physical.hidraw import GenericGamepadHidraw
from hhd.controller.virtual.uinput import (
    HHD_PID_MOUSE,
    MOUSE_CAPABILITIES,
    UInputDevice,
)
from hhd.plugins import Config

from .const import ZOTAC_PID, ZOTAC_VIDS, gen_cmd

# Keyboard report: modifiers, unused, 6 keys. Mouse report: buttons, x, y, and
# wheel (left touchpad), sent when its contents change. x and y become 0 when the
# finger is lifted. The dials use this interface as well.
TOUCH_INTERFACE = 1
KEY_REPORT = 0x02
MOUSE_REPORT = 0x04

# Half of the Dualsense touchpad is 960 wide, so each step moves by one. Swiping
# across the touchpad adds up to 300-400, which fits when starting in the center.
TOUCH_SCALE = 1 / 960

# Keys for actions which are not part of the gamepad. F17/F18 are the Zotac/More
# buttons and F21/F22 the paddles, see ZOTAC_BTN_MAPPINGS.
CLICK_KEY = 0x6B  # F16
ZONE_BTN_MAPPINGS: dict[int, Button] = {
    EC("KEY_F14"): "extra_l2",
    EC("KEY_F15"): "extra_r2",
}


def target(gamepad: str = "0000", key: int = 0, mouse: int = 0) -> bytes:
    """Gamepad buttons (4 bytes), modifiers, unused, 6 keys, mouse buttons."""
    return (
        bytes.fromhex(gamepad).ljust(6, b"\0")
        + bytes([key]).ljust(6, b"\0")
        + bytes([mouse])
    )


ACTIONS = {
    "disabled": target(),
    "mouse_left": target(mouse=1),
    "mouse_right": target(mouse=2),
    "mouse_middle": target(mouse=4),
    "touchpad": target(key=CLICK_KEY),
    "a": target("0010"),
    "b": target("0020"),
    "x": target("0040"),
    "y": target("0080"),
    "dpad_up": target("0100"),
    "dpad_down": target("0200"),
    "dpad_left": target("0400"),
    "dpad_right": target("0800"),
    "lb": target("0001"),
    "rb": target("0002"),
    "ls": target("4000"),
    "rs": target("8000"),
    "l4": target(key=0x70),
    "r4": target(key=0x71),
    "l5": target(key=0x69),
    "r5": target(key=0x6A),
    "steam": target(key=0x6C),
    "qam": target(key=0x6D),
}

# Mapping source and factory mapping of the click zones
ZONES = {
    "left_up": (0x03, "disabled"),
    "left_down": (0x04, "disabled"),
    "left_left": (0x05, "disabled"),
    "left_right": (0x06, "disabled"),
    "right_up": (0x07, "disabled"),
    "right_down": (0x08, "disabled"),
    "right_left": (0x09, "mouse_left"),
    "right_right": (0x0A, "mouse_right"),
}


class TouchpadHidraw(GenericGamepadHidraw):
    """Reads touchpad clicks and turns the motion of the right one into a position.

    The firmware does not report where the finger is, so start in the center."""

    def __init__(self, motion: bool, **kwargs) -> None:
        super().__init__(**kwargs)
        self.motion = motion

    def open(self) -> Sequence[int]:
        self.clicked = self.moving = self.touched = False
        self.x = self.y = 0.5
        return super().open()

    def produce(self, fds: Sequence[int]) -> Sequence[Event]:
        evs: list[Event] = []
        if not self.dev or self.fd not in fds:
            return evs
        while can_read(self.fd):
            rep = self.dev.read(self.report_size)
            if not rep:
                break
            if rep[0] == KEY_REPORT:
                evs.extend(self.update(CLICK_KEY in rep[3:9]))
            elif rep[0] == MOUSE_REPORT:
                dx, dy, wheel = struct.unpack_from("bbb", rep, 2)
                # Scrolling on the left touchpad does not lift the right finger
                if dx or dy or not wheel:
                    self.moving = bool(dx or dy)
                    evs.extend(self.update(self.clicked, dx, dy))
        return evs

    def update(self, clicked: bool, dx: int = 0, dy: int = 0) -> list[Event]:
        evs: list[Event] = []
        if self.motion:
            touched = clicked or self.moving
            if touched and not self.touched:
                self.x = self.y = 0.5
            x, y = self.x + dx * TOUCH_SCALE, self.y + dy * TOUCH_SCALE
            self.x, self.y = min(1, max(0, x)), min(1, max(0, y))
            # Lift the finger at the edge, so the next motion continues in the center
            if (x, y) != (self.x, self.y) and not clicked:
                touched = False
            if touched:
                evs.append({"type": "axis", "code": "touchpad_x", "value": self.x})
                evs.append({"type": "axis", "code": "touchpad_y", "value": self.y})
            if touched != self.touched:
                self.touched = touched
                evs.append(
                    {"type": "button", "code": "touchpad_touch", "value": touched}
                )
        if clicked != self.clicked:
            self.clicked = clicked
            evs.append({"type": "button", "code": "touchpad_left", "value": clicked})
        return evs


class MouseEvdev(GenericGamepadEvdev):
    """Takes the motion from the mouse, but keeps its buttons and scrolling."""

    def open(self) -> Sequence[int]:
        self.mouse = UInputDevice(
            name="Handheld Daemon Mouse",
            phys="phys-hhd-mouse",
            capabilities=MOUSE_CAPABILITIES,
            pid=HHD_PID_MOUSE,
            ignore_cmds=True,
        )
        fds = super().open()
        if fds:
            self.mouse.open()
        return fds

    def produce(self, fds: Sequence[int]) -> Sequence[Event]:
        if not self.dev or self.fd not in fds:
            return []
        evs = [
            ev
            for ev in self.dev.read()
            if ev.type == EC("EV_KEY")
            or (ev.type == EC("EV_REL") and ev.code not in (EC("REL_X"), EC("REL_Y")))
        ]
        if evs and self.mouse.dev:
            for ev in evs:
                self.mouse.dev.write(ev.type, ev.code, ev.value)
            self.mouse.dev.syn()
        return []

    def close(self, exit: bool) -> bool:
        self.mouse.close(exit)
        return super().close(exit)


class Touchpads:
    """Settings of the touchpads, for one run of the controller."""

    def __init__(self, conf: Config) -> None:
        self.mode = conf["mode"].to(Literal["mouse", "gamemode", "always"])
        self.actions = {zone: conf[zone].to(str) for zone in ZONES}
        # Set this after checking if the emulated controller has a touchpad
        self.emulated = False

    @property
    def uses_lower_paddles(self) -> bool:
        return not {"l5", "r5"}.isdisjoint(self.actions.values())

    def get_cmds(self) -> tuple[bytes, ...]:
        """Maps the click zones. This is not saved to the controller."""
        cmds = []
        for zone, (src, factory) in ZONES.items():
            action = self.actions[zone]
            if action == "default":
                emulated = self.emulated and zone.startswith("right")
                action = "touchpad" if emulated else factory
            cmds.append(gen_cmd(f"a1{src:02x}{ACTIONS[action].hex()}"))
        return tuple(cmds)

    def get_devices(self) -> Iterator[GenericGamepadEvdev | GenericGamepadHidraw]:
        if self.emulated or "touchpad" in self.actions.values():
            yield TouchpadHidraw(
                motion=self.emulated,
                vid=ZOTAC_VIDS,
                pid=[ZOTAC_PID],
                interface=TOUCH_INTERFACE,
                required=False,
            )
        if self.emulated:
            yield MouseEvdev(
                vid=ZOTAC_VIDS,
                pid=[ZOTAC_PID],
                capabilities={EC("EV_REL"): [EC("REL_X")]},
                required=False,
                grab=True,
            )
