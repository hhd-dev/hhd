import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from hhd.device.zotac import base
from hhd.device.zotac.const import DIAL_ACTIONS, DIAL_REPORT, DIAL_RIGHT, PADDLE_CMDS


def zotac_crc(data: bytes) -> int:
    crc = 0
    for b in data:
        h1 = (crc ^ b) & 0xFF
        h2 = h1 & 0x0F
        h3 = (h2 << 4) ^ h1
        h4 = h3 >> 4
        crc = ((((((h3 << 1) ^ h4) << 4) ^ h2) << 3) ^ h4 ^ (crc >> 8)) & 0xFFFF
    return crc


class ZotacTest(unittest.TestCase):
    def test_paddle_commands(self):
        # Captured reply (firmware 1.3.9.1) with M1 mapped to F22: command 0xA2
        reply = bytes.fromhex("a201" + "00" * 6 + "71" + "00" * 49 + "b02a")
        self.assertEqual(zotac_crc(reply[:-2]), 0xB02A)
        self.assertEqual(PADDLE_CMDS[0][6:63], reply[1:-2])
        for cmd in PADDLE_CMDS:
            self.assertEqual(len(cmd), 65)
            self.assertEqual(zotac_crc(cmd[5:63]).to_bytes(2, "big"), cmd[63:])

    def test_paddles_are_mapped_on_open(self):
        for replies, warnings in ((True, 0), (False, 2)):
            paddles = base.PaddleHidraw()
            with (
                patch.object(paddles, "dev") as dev,
                patch.object(base.GenericGamepadHidraw, "open", return_value=[42]),
                patch.object(base.logger, "warning") as warning,
            ):
                dev.read.side_effect = lambda timeout: (
                    dev.write.call_args.args[0][1:] if replies else b""
                )
                self.assertEqual(paddles.open(), [42])
                self.assertEqual(
                    [c.args[0] for c in dev.write.call_args_list], list(PADDLE_CMDS)
                )
            self.assertEqual(warning.call_count, warnings)

    def test_dial_detents_are_button_presses(self):
        touchpad = [bytes([4, i]) + bytes(62) for i in range(3)]
        reports = []
        for bit in (1, 0, 1, 0, 2, 0):
            reports += [*touchpad, bytes([DIAL_REPORT, 0, 0, bit]) + bytes(60)]
        dial = base.DialHidraw(
            report_id_offset=0,
            btn_map={DIAL_REPORT: dict(zip(DIAL_ACTIONS["volume"], DIAL_RIGHT))},
        )
        dial.fd, dial.prev_btn = 42, {}
        with (
            patch.object(dial, "dev") as dev,
            patch.object(base, "can_read", lambda fd: bool(reports)),
        ):
            dev.read.side_effect = lambda size: reports.pop(0)
            # Each iteration skips the touchpad and returns one dial report
            pressed = [
                [ev["code"] for ev in dial.produce([42]) if ev["value"]]
                for _ in range(6)
            ]
        self.assertEqual(
            pressed,
            [["key_volumeup"], [], ["key_volumeup"], [], ["key_volumedown"], []],
        )
        self.assertFalse(reports)

    def test_dial_paddles_are_held(self):
        right, left = DIAL_ACTIONS["steam_input"]

        def run(presses, end=600):
            paddles, out = base.DialPaddles(), []
            for ms in range(end):
                evs = []
                if ms in presses:
                    evs = [{"type": "button", "code": presses[ms], "value": True}]
                elif ms - 8 in presses:
                    evs = [{"type": "button", "code": presses[ms - 8], "value": False}]
                for ev in paddles.process(evs, 100 + ms / 1000):
                    out.append((ev["code"], ev["value"], ms))
            self.assertEqual(paddles.timeout(200), base.REPORT_DELAY_MAX)
            return out

        # Each detent is held and released, also when turning fast
        out = run({i * 20: right for i in range(5)})
        self.assertEqual([o[:2] for o in out], [(right, True), (right, False)] * 5)
        for (_, _, press), (_, _, release) in zip(out[::2], out[1::2]):
            self.assertAlmostEqual(release - press, 40, delta=1)
        for (_, _, release), (_, _, press) in zip(out[1::2], out[2::2]):
            self.assertAlmostEqual(press - release, 20, delta=1)

        # Changing direction drops the detents that are still queued
        out = run({0: right, 10: right, 20: right, 30: left})
        self.assertEqual(
            [o[:2] for o in out],
            [(right, True), (right, False), (left, True), (left, False)],
        )

        # Other events pass through
        ev = {"type": "button", "code": "extra_r1", "value": True}
        self.assertEqual(base.DialPaddles().process([ev], 1), [ev])

    def test_brightness_is_clamped(self):
        with tempfile.TemporaryDirectory() as root:
            for name in ("acpi_video0", "amdgpu_bl1"):
                (Path(root) / name).mkdir()
                (Path(root) / name / "max_brightness").write_text("255\n")
                (Path(root) / name / "brightness").write_text("60\n")
            panel = Path(root) / "amdgpu_bl1" / "brightness"
            with patch.object(base, "BACKLIGHT_DIR", root):
                for up, expected in ((True, 72), (False, 60), (False, 48)):
                    base.step_brightness(up)
                    self.assertEqual(int(panel.read_text()), expected)
                for up, expected in ((False, 2), (True, 255)):
                    for _ in range(30):
                        base.step_brightness(up)
                    self.assertEqual(int(panel.read_text()), expected)


if __name__ == "__main__":
    unittest.main()
