import tempfile
import unittest
from pathlib import Path
from threading import Event
from unittest.mock import patch

from hhd.device.zotac import base
from hhd.device.zotac.const import (
    CONFS,
    DIAL_ACTIONS,
    DIAL_REPORT,
    DIAL_RIGHT,
    INIT_CMDS,
    RGB_EFFECTS,
    RGB_MODES,
    gen_cmd,
)
from hhd.device.zotac.touchpads import ZONES
from hhd.plugins import Config


def led(mode, color=(0, 0, 0), brightness=1.0, speedd="high"):
    red, green, blue = color
    return {
        "type": "led",
        "code": "main",
        "mode": mode,
        "red": red,
        "green": green,
        "blue": blue,
        "brightness": brightness,
        "speedd": speedd,
    }


class ZotacTest(unittest.TestCase):
    def test_paddle_commands(self):
        # Captured reply (firmware 1.3.9.1) with M1 mapped to F22: command 0xA2
        reply = bytes.fromhex("a201" + "00" * 6 + "71" + "00" * 49 + "b02a")
        self.assertEqual(gen_cmd("a201 000000000000 71")[5:], reply)
        self.assertEqual(INIT_CMDS[1][6:63], reply[1:-2])
        for cmd, crc in zip(INIT_CMDS[1:], ("a7e5", "45d7")):
            self.assertEqual(len(cmd), 65)
            self.assertEqual(cmd[63:].hex(), crc)

    def test_gamepad_mode_and_paddles_are_set_on_open(self):
        for replies, warnings in ((True, 0), (False, 3)):
            paddles = base.CommandHidraw()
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
                    [c.args[0] for c in dev.write.call_args_list], list(INIT_CMDS)
                )
            self.assertEqual(warning.call_count, warnings)

    def run_rgb(self, events, ms=3000, fail=False):
        """Runs the loop and returns the time and data of the commands."""
        out = []
        cmd = base.CommandHidraw()
        with (
            patch.object(base.GenericGamepadHidraw, "open", return_value=[]),
            patch.object(base.time, "perf_counter") as clock,
        ):
            clock.return_value = 100
            cmd.open()
            with patch.object(cmd, "dev") as dev:

                def write(data):
                    out.append((t, data[5:]))
                    if fail:
                        raise OSError()

                dev.write.side_effect = write
                for t in range(0, ms, 10):
                    clock.return_value = 100 + t / 1000
                    cmd.consume(events.get(t, []))
        return out

    def test_rgb_effect_then_settings(self):
        self.assertEqual(set(RGB_MODES), set(RGB_EFFECTS))
        out = self.run_rgb({0: [led("pulse", (1, 2, 3), 0.5, "medium")]})
        cmds = (
            "ad02 f0",
            "ad02 01",
            "ad00 00 0000" + "010203" * 10,
            "ad00 01 0000" + "010203" * 10,
            "ad01 01",
            "ad03 32",
        )
        self.assertEqual([d for _, d in out], [gen_cmd(c)[5:] for c in cmds])
        # Waits after opening and after each effect, then between the settings
        for (t, _), expected in zip(out, (500, 1000, 1500, 1520, 1540, 1560)):
            self.assertAlmostEqual(t, expected, delta=30)

    def test_rgb_only_changes_effect_if_needed(self):
        out = self.run_rgb(
            {
                0: [led("solid", (255, 0, 0))],
                2000: [led("solid", (0, 255, 0))],
                2500: [led("disabled")],
            },
            ms=4000,
        )
        effects = [(t, d[2]) for t, d in out if d[1] == 2]
        self.assertEqual(effects, [(500, 0xF0), (1000, 0x04), (2500, 0xF0)])
        # The color applies without a delay, nothing is sent after turning off
        self.assertEqual([t for t, d in out if d[1:3] == b"\0\0"], [1500, 2000])
        self.assertEqual(out[-1][0], 2500)

    def test_rgb_survives_constant_updates(self):
        out = self.run_rgb(
            {t: [led("solid", (t // 10, 0, 0))] for t in range(0, 2501, 10)}
        )
        self.assertEqual([d[2] for _, d in out if d[1] == 2], [0xF0, 0x04])
        colors = [(t, d[5]) for t, d in out if d[1] == 0 and not d[2]]
        self.assertEqual(colors[0][0], 1500)
        # Each update is sent completely, and the last one is always applied
        kinds = [d[1:3].hex() for _, d in out[2:]]
        self.assertEqual(kinds, ["0000", "0001", "0102", "0364"] * len(colors))
        self.assertGreater(len(colors), 5)
        self.assertEqual(colors[-1][1], 250)

    def test_rgb_errors_do_not_stop_the_controller(self):
        with patch.object(base.logger, "error") as error:
            out = self.run_rgb({0: [led("solid")]}, fail=True)
        self.assertEqual((len(out), error.call_count), (1, 1))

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

    def test_waits_for_the_command_interface(self):
        # After sleep, the gamepad can show up before the command interface
        conf = Config({"controller_mode": {}, "imu": True, "imu_hz": 100})
        conf["dial_left"] = conf["dial_right"] = "disabled"
        conf["touchpads"] = {"mode": "mouse", **dict.fromkeys(ZONES, "default")}
        conf["imu_axis"], conf["nintendo_mode"], conf["swap_guide"] = {}, False, False
        should_exit = Event()
        should_exit.set()
        params = {"uses_motion": False, "uses_touch": False}
        with (
            patch.object(base, "get_outputs", return_value=([], [], params)),
            patch.object(base, "get_gyro_state"),
            patch.object(base, "GenericGamepadEvdev"),
            patch.object(base, "UInputDevice"),
            patch.object(base, "HrtimerTrigger"),
            patch("hhd.controller.physical.hidraw.enumerate_unique", return_value=[]),
            self.assertRaises(RuntimeError),
        ):
            base.controller_loop(
                conf, should_exit, Event(), CONFS["ZOTAC GAMING ZONE"], None
            )

    def test_lower_paddles_need_four_paddles(self):
        for left, right, zone, expected in (
            ("brightness", "volume", "l4", "dual"),
            ("brightness", "steam_input", "default", "quad"),
            ("steam_input", "disabled", "default", "quad"),
            ("brightness", "volume", "r5", "quad"),
        ):
            conf = Config({"controller_mode": {}, "imu": True})
            conf["dial_left"], conf["dial_right"] = left, right
            conf["touchpads"] = {"mode": "mouse", **dict.fromkeys(ZONES, zone)}
            with patch.object(base, "get_outputs", side_effect=OSError) as outputs:
                with self.assertRaises(OSError):
                    base.controller_loop(
                        conf, None, None, CONFS["ZOTAC GAMING ZONE"], None
                    )
            self.assertEqual(outputs.call_args.kwargs["extra_buttons"], expected)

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
