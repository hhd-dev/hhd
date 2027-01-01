import unittest
from contextlib import ExitStack
from threading import Event
from unittest.mock import Mock, patch

import evdev

from hhd.controller import Multiplexer
from hhd.controller.physical.evdev import B
from hhd.controller.physical.hidraw import GenericGamepadHidraw
from hhd.device.gpd.win import (
    GPD_CONFS,
    GpdWinControllersPlugin,
    GpdWinControlsPlugin,
    base,
)
from hhd.device.gpd.win.base import BackbuttonsEvdev, DIRECT_BUTTONS
from hhd.device.gpd.win.const import GPD_WIN_5_BTN_MAPPINGS
from hhd.plugins import Config


class RecordingEmitter:
    def __init__(self):
        self.events = []
        self.qam_calls = []

    def __call__(self, event):
        self.events.append(event)

    def simple_qam(self):
        return False

    def set_capabilities(self, unique, capabilities):
        pass

    def inject_recv(self):
        return []

    def intercept(self, unique, events):
        return False

    def send_qam(self, expanded=False):
        self.qam_calls.append(expanded)
        return False


class GpdWinDiscoveryTest(unittest.TestCase):
    def test_waits_for_physical_pad_without_opening_cached_controller(self):
        cached = {"/dev/input/event17": {"vendor": 0x045E, "product": 0x02E3}}
        pad = {"/dev/input/event6": {"vendor": 0x045E, "product": 0x028E}}
        conf = Config({"controller_mode": {"mode": "xbox_elite"}})
        stop = Mock()
        stop.is_set.side_effect = [False, False, True]
        with (
            patch(
                "hhd.controller.physical.evdev.list_evs",
                side_effect=[cached, cached | pad],
            ),
            patch.object(evdev, "list_devices", return_value=list(cached)),
            patch.object(evdev, "InputDevice") as open_device,
            patch.object(base.time, "sleep") as sleep,
            patch.object(base, "controller_loop") as loop,
            patch.object(base, "unhide_all"),
        ):
            base.plugin_run(conf, Mock(), None, stop, Event(), GPD_CONFS["G1618-05"])

        open_device.assert_not_called()
        sleep.assert_called_once_with(base.ERROR_DELAY)
        loop.assert_called_once()


class GpdWinButtonTest(unittest.TestCase):
    def test_win5_maps_f13_separately_from_keyboard_button(self):
        self.assertEqual(DIRECT_BUTTONS[B("KEY_F13")], "share")
        self.assertNotIn(B("KEY_F13"), GPD_WIN_5_BTN_MAPPINGS)
        self.assertEqual(GPD_WIN_5_BTN_MAPPINGS[B("KEY_O")], "keyboard")
        self.assertEqual(GPD_WIN_5_BTN_MAPPINGS[B("KEY_DELETE")], "keyboard")

    def test_win5_f13_is_not_debounced(self):
        class Device:
            def read(self):
                return [
                    evdev.InputEvent(0, 0, B("EV_KEY"), B("KEY_F13"), 1),
                    evdev.InputEvent(0, 0, B("EV_KEY"), B("KEY_F13"), 0),
                ]

        device = BackbuttonsEvdev(
            vid=[],
            pid=[],
        )
        device.dev = Device()
        device.fd = 1

        with patch("hhd.device.gpd.win.base.can_read", side_effect=[True, False]):
            events = device.produce([1])

        self.assertEqual(
            events,
            [
                {"type": "button", "code": "share", "value": True},
                {"type": "button", "code": "share", "value": False},
            ],
        )

    def test_win5_hides_only_controller_l4r4_setting(self):
        dconf = GPD_CONFS["G1618-05"]

        controller_children = GpdWinControllersPlugin(
            "G1618-05", dconf
        ).settings()["controllers"]["gpd_win"]["children"]
        wincontrols_children = GpdWinControlsPlugin(
            "G1618-05", dconf
        ).settings()["wincontrols"]["wincontrols"]["children"]

        self.assertNotIn("l4r4", controller_children)
        self.assertIn("l4r4", wincontrols_children)

    def test_other_gpd_devices_keep_controller_l4r4_setting(self):
        children = GpdWinControllersPlugin(
            "G1618-04", GPD_CONFS["G1618-04"]
        ).settings()["controllers"]["gpd_win"]["children"]

        self.assertIn("l4r4", children)
        self.assertEqual(children["l4r4"]["default"], "menu")
        self.assertNotIn("reverse_home_mode", children)

    def test_win_max_3_settings(self):
        dconf = GPD_CONFS["G1638-01"]
        children = GpdWinControllersPlugin(
            "G1638-01", dconf
        ).settings()["controllers"]["gpd_win"]["children"]

        self.assertNotIn("l4r4", children)
        self.assertTrue(children["reverse_home_mode"]["default"])
        self.assertNotIn("wincontrols", dconf)
        self.assertNotIn(
            "paddles_as", children["controller_mode"]["modes"]["uinput"]["children"]
        )

    def test_win_max_3_mode_and_home_mapping(self):
        for reverse, home, mode in (
            (None, "share", "mode"),
            (True, "share", "mode"),
            (False, "mode", "share"),
        ):
            with self.subTest(reverse=reverse), ExitStack() as stack:
                conf = Config(
                    {
                        "controller_mode": {"mode": "uinput"},
                        "imu": False,
                        "imu_hz": 400,
                        "imu_axis": {"mode": "default"},
                        "touchpad": {"mode": "emulation", "emulation": {}},
                        "nintendo_mode": False,
                    }
                )
                if reverse is not None:
                    conf["reverse_home_mode"] = reverse
                    conf["l4r4"] = "disabled"
                stop = Event()
                stop.set()
                inputs = stack.enter_context(patch.object(base, "GenericGamepadEvdev"))
                vendor = stack.enter_context(patch.object(base, "GenericGamepadHidraw"))
                backbuttons = stack.enter_context(
                    patch.object(base, "BackbuttonsEvdev")
                )
                for constructor in (inputs, vendor):
                    constructor.return_value.open.return_value = []
                backbuttons.return_value.open.return_value = []
                stack.enter_context(patch.object(base, "HrtimerTrigger"))
                stack.enter_context(patch.object(base, "UInputDevice"))
                stack.enter_context(
                    patch.object(
                        base,
                        "get_outputs",
                        return_value=([], [], {"uses_motion": False, "uses_touch": False}),
                    )
                )
                mux = stack.enter_context(patch.object(base, "Multiplexer"))

                base.controller_loop(conf, stop, Event(), GPD_CONFS["G1638-01"], Mock())

                self.assertEqual(
                    inputs.call_args_list[0].kwargs["btn_map"][B("BTN_MODE")], home
                )
                self.assertTrue(mux.call_args.kwargs["share_to_qam"])
                backbuttons.return_value.open.assert_called_once()
                vendor.return_value.open.assert_called_once()

                device = GenericGamepadHidraw(**vendor.call_args.kwargs)
                device.fd = 1
                device.dev = Mock()
                device.prev_btn = {}
                header = bytes.fromhex("01b4010000000215")
                device.dev.read.side_effect = [
                    (header + b"\x60").ljust(64, b"\x00"),
                    (header + b"\x00").ljust(32, b"\x00"),
                ]
                self.assertEqual(
                    device.produce([1]),
                    [{"type": "button", "code": mode, "value": True}],
                )
                self.assertEqual(
                    device.produce([1]),
                    [{"type": "button", "code": mode, "value": False}],
                )

    def test_win5_bypasses_l4r4_fixes(self):
        dconf = GPD_CONFS["G1618-05"]

        self.assertFalse(dconf["manage_l4r4"])
        self.assertTrue(dconf["dedicated_hhd_button"])

    def test_win5_f13_uses_hhd_and_keyboard_opens_steam_qam(self):
        now = [100.0]

        with patch(
            "hhd.controller.base.time.perf_counter", side_effect=lambda: now[0]
        ):
            hhd_emit = RecordingEmitter()
            hhd_mux = Multiplexer(
                share_to_qam=True,
                keyboard_is="qam",
                qam_hhd=True,
                emit=hhd_emit,
            )
            hhd_mux.process([{"type": "button", "code": "share", "value": True}])
            now[0] += 0.01
            hhd_mux.process(
                [{"type": "button", "code": "share", "value": False}]
            )
            now[0] += 0.21
            hhd_mux.process([])

            keyboard_emit = RecordingEmitter()
            keyboard_mux = Multiplexer(
                share_to_qam=True,
                keyboard_is="steam_qam",
                qam_hhd=True,
                emit=keyboard_emit,
            )
            keyboard_mux.process(
                [{"type": "button", "code": "keyboard", "value": True}]
            )
            now[0] += 0.01
            keyboard_mux.process(
                [{"type": "button", "code": "keyboard", "value": False}]
            )

        self.assertIn(
            {"type": "special", "event": "qam_double"}, hhd_emit.events
        )
        self.assertEqual(keyboard_emit.qam_calls, [False])
        self.assertEqual(keyboard_emit.events, [])


if __name__ == "__main__":
    unittest.main()
