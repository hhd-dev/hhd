from typing import Sequence

from hhd.controller import Button, RgbMode
from hhd.controller.base import RgbSettings
from hhd.controller.physical.evdev import B
from hhd.controller.physical.hidraw import BM
from hhd.plugins import gen_gyro_state

# 0x1E19 is listed by InputPlumber, the tested device uses 0x1EE9
ZOTAC_VIDS = [0x1EE9, 0x1E19]
ZOTAC_PID = 0x1590

CONFS = {
    # Board names: G0A1W, G1A1W
    "ZOTAC GAMING ZONE": {
        "name": "Zotac Gaming Zone",
        "extra_buttons": "dual",
        # Verified in Steam (pitch, yaw, roll)
        "mapping": gen_gyro_state("z", True, "x", True, "y", True),
    },
}

BACKLIGHT_DIR = "/sys/class/backlight"

# USB interfaces: 0 xpad, 1 keyboard and dials, 3 vendor commands
DIAL_INTERFACE = 1
CMD_INTERFACE = 3

# The firmware sends F17/F18 with Ctrl+Meta, only the main key is matched
ZOTAC_BTN_MAPPINGS: dict[int, Button] = {
    B("KEY_F17"): "mode",  # Zotac button
    B("KEY_F18"): "share",  # More button (QAM)
    # Home button: short press sends Meta+D, long press Ctrl+Alt+KP Delete
    B("KEY_D"): "keyboard",
    B("KEY_KPDOT"): "share",
    # Paddles, see INIT_CMDS
    B("KEY_F21"): "extra_l1",  # M2
    B("KEY_F22"): "extra_r1",  # M1
}


def gen_cmd(cmd: str) -> bytes:
    """Pads the command and adds the report id, header, and CRC-16/KERMIT.

    Commands are not saved and apply until the controller re-enumerates."""
    data = bytes.fromhex(cmd).ljust(58, b"\0")
    crc = 0
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = (crc >> 1) ^ (0x8408 if crc & 1 else 0)
    return bytes.fromhex("00e100003c") + data + crc.to_bytes(2, "big")


INIT_CMDS = (
    # Set profile (0xB1): gamepad instead of desktop, each has its own mapping
    gen_cmd("b1 00"),
    # Set mapping (0xA1), source, target key: M1 to F22 and M2 to F21
    gen_cmd("a101 000000000000 71"),
    gen_cmd("a102 000000000000 70"),
)

RGB_MODES: dict[RgbMode, Sequence[RgbSettings]] = {
    "disabled": [],
    "solid": ["color"],
    "pulse": ["color", "speedd"],
    "rainbow": ["brightness", "speedd"],
    "spiral": ["brightness", "speedd"],
}
RGB_OFF = 0xF0
RGB_EFFECTS = {
    "disabled": RGB_OFF,
    "solid": 0x04,
    "pulse": 0x01,
    "rainbow": 0x03,
    "spiral": 0x00,
}
RGB_SPEEDS = {"low": 0, "medium": 1, "high": 2}

# The firmware drops commands that are sent right after changing the effect
RGB_EFFECT_DELAY = 0.5
# Pause between the other RGB commands
RGB_DELAY = 0.02

# Dials: each detent sends report 0x03 with a bit in byte 3, then a null report
DIAL_REPORT = 0x03
DIAL_LEFT = (BM((3 << 3) + 4), BM((3 << 3) + 3))
DIAL_RIGHT = (BM((3 << 3) + 7), BM((3 << 3) + 6))

# The firmware presses a detent for 8ms, which Steam can miss
DIAL_HOLD = 0.04
DIAL_GAP = 0.02

# Buttons for clockwise and counterclockwise
DIAL_ACTIONS: dict[str, tuple[Button, Button]] = {
    "volume": ("key_volumeup", "key_volumedown"),
    # M1/M2 use the upper paddles, the lower ones are free
    "steam_input": ("extra_r2", "extra_l2"),
    # Handled by step_brightness()
    "brightness": ("brightness_up", "brightness_down"),  # type: ignore
}
