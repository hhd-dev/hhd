from hhd.controller import Button
from hhd.controller.physical.evdev import B
from hhd.controller.physical.hidraw import BM
from hhd.plugins import gen_gyro_state

# 0x1E19 is listed by InputPlumber, the tested device uses 0x1EE9
ZOTAC_VIDS = [0x1EE9, 0x1E19]
ZOTAC_PID = 0x1590

CONFS = {
    # Board name: G0A1W
    "ZOTAC GAMING ZONE": {
        "name": "Zotac Gaming Zone (1st gen)",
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
    # Paddles, see PADDLE_CMDS
    B("KEY_F21"): "extra_l1",  # M2
    B("KEY_F22"): "extra_r1",  # M1
}

# Maps M1 to F22 and M2 to F21 until the controller re-enumerates: report id,
# header, command 0xA1 (set mapping), source, target key, padding, CRC16
PADDLE_CMDS = (
    bytes.fromhex("00e100003ca101 000000000000 71" + "00" * 49 + "a7e5"),
    bytes.fromhex("00e100003ca102 000000000000 70" + "00" * 49 + "45d7"),
)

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
