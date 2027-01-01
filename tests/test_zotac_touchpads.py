import unittest
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch

from hhd.controller.physical.evdev import B as EC
from hhd.device.zotac import ZotacControllerPlugin, base, touchpads
from hhd.device.zotac.const import CONFS, INIT_CMDS, ZOTAC_BTN_MAPPINGS
from hhd.device.zotac.touchpads import (
    ACTIONS,
    CLICK_KEY,
    TOUCH_SCALE,
    ZONE_BTN_MAPPINGS,
    ZONES,
    MouseEvdev,
    TouchpadHidraw,
    Touchpads,
)
from hhd.plugins import Config
from hhd.plugins.settings import get_default_state, merge_settings

CLICK = bytes([2, 0, 0, CLICK_KEY, 0, 0, 0, 0, 0])
RELEASE = bytes([2, 0, 0, 0, 0, 0, 0, 0, 0])
LIFT = bytes([4, 0, 0, 0, 0])


def move(x, y=0, wheel=0, buttons=0):
    return bytes(v & 0xFF for v in (4, buttons, x, y, wheel))


def get_conf(**kwargs):
    """Returns the default configuration of the plugin with some changes."""
    plugin = ZotacControllerPlugin("", CONFS["ZOTAC GAMING ZONE"])
    conf = get_default_state(merge_settings([plugin.settings()]))
    for k, v in kwargs.items():
        conf[f"touchpads.zotac.{k}"] = v
    return conf


def get_touchpads(emulated=False, **kwargs):
    out = Touchpads(get_conf(**kwargs)["touchpads.zotac"])
    out.emulated = emulated
    return out


class ZotacTouchpadsTest(unittest.TestCase):
    def get_actions(self, pads):
        """Returns the action that is written to each zone."""
        cmds = pads.get_cmds()
        self.assertEqual([c[5:7] for c in cmds], [bytes([0xA1, i]) for i in range(3, 11)])
        names = {v: k for k, v in ACTIONS.items()}
        return [names[c[7:20]] for c in cmds]

    def test_settings_match_the_code(self):
        plugin = ZotacControllerPlugin("", CONFS["ZOTAC GAMING ZONE"])
        children = plugin.settings()["touchpads"]["zotac"]["children"]
        self.assertEqual(list(children), ["mode", *ZONES])
        for zone in ZONES:
            self.assertEqual(list(children[zone]["options"]), ["default", *ACTIONS])
        self.assertEqual(len({c["title"] for c in children.values()}), 9)

    def test_actions(self):
        # Captured replies of 0xA2 (firmware 1.3.9.1): the left and right edge of
        # the right touchpad, and M1 mapped to F22
        for action, reply in (
            ("mouse_left", "00000000000000000000000001"),
            ("mouse_right", "00000000000000000000000002"),
            ("r4", "00000000000071000000000000"),
        ):
            self.assertEqual(ACTIONS[action].hex(), reply)
        self.assertEqual({len(a) for a in ACTIONS.values()}, {13})
        self.assertEqual(len(set(ACTIONS.values())), len(ACTIONS))
        self.assertFalse(ZONE_BTN_MAPPINGS.keys() & ZOTAC_BTN_MAPPINGS.keys())

    def test_default_actions_depend_on_the_mode(self):
        factory = ["disabled"] * 6 + ["mouse_left", "mouse_right"]
        self.assertEqual(self.get_actions(get_touchpads()), factory)
        self.assertEqual(
            self.get_actions(get_touchpads(emulated=True)),
            ["disabled"] * 4 + ["touchpad"] * 4,
        )
        # Other actions are always used as is
        kwargs = {"left_left": "mouse_left", "right_up": "disabled", "right_left": "a"}
        self.assertEqual(
            self.get_actions(get_touchpads(emulated=True, **kwargs)),
            [
                *("disabled", "disabled", "mouse_left", "disabled"),
                *("disabled", "touchpad", "a", "touchpad"),
            ],
        )

    def test_devices(self):
        for kwargs, expected in (
            ({}, []),
            ({"left_up": "touchpad"}, [TouchpadHidraw]),
            ({"emulated": True}, [TouchpadHidraw, MouseEvdev]),
        ):
            devs = list(get_touchpads(**kwargs).get_devices())
            self.assertEqual([type(d) for d in devs], expected)

    def test_emulation_needs_a_touchpad(self):
        for mode, uses_touch, enable, emulated in (
            ("mouse", True, None, False),
            ("gamemode", True, "gamemode", True),
            ("gamemode", False, "gamemode", False),
            ("always", True, "always", True),
        ):
            conf = get_conf(mode=mode)["controllers.zotac"]
            conf["touchpads"] = get_conf(mode=mode)["touchpads.zotac"].conf
            params = {"uses_touch": uses_touch}
            with (
                patch.object(base, "get_outputs", return_value=([], [], params)) as out,
                patch.object(base, "CommandHidraw", side_effect=OSError) as cmd,
            ):
                with self.assertRaises(OSError):
                    base.controller_loop(
                        conf, Event(), Event(), CONFS["ZOTAC GAMING ZONE"], None
                    )
            self.assertEqual(out.call_args.kwargs["touchpad_enable"], enable)
            self.assertEqual(
                cmd.call_args.kwargs["init_cmds"],
                INIT_CMDS + get_touchpads(emulated=emulated).get_cmds(),
            )

    def test_changes_restart_the_controller(self):
        plugin = ZotacControllerPlugin("", CONFS["ZOTAC GAMING ZONE"])
        plugin.open(None, None)
        with patch.object(plugin, "start") as start:
            for conf, restarts in (
                (get_conf(), 1),
                (get_conf(), 1),
                (get_conf(left_up="a"), 2),
                (get_conf(left_up="a", mode="always"), 3),
            ):
                plugin.update(conf)
                self.assertEqual(start.call_count, restarts)
            conf = start.call_args.args[0]
        self.assertEqual(conf["touchpads.left_up"].to(str), "a")
        self.assertEqual(conf["touchpads.mode"].to(str), "always")

    def run_touchpad(self, reports, motion=True):
        """Returns the events of each report."""
        touch, queue = TouchpadHidraw(motion=motion), []
        with patch.object(touchpads.GenericGamepadHidraw, "open", return_value=[42]):
            touch.open()
        touch.fd, out = 42, []
        with (
            patch.object(touch, "dev") as dev,
            patch.object(touchpads, "can_read", lambda fd: bool(queue)),
        ):
            dev.read.side_effect = lambda size: queue.pop(0)
            for rep in reports:
                queue.append(rep)
                out.append({ev["code"]: ev["value"] for ev in touch.produce([42])})
        return out

    def test_motion_is_a_position(self):
        # From a captured swipe (firmware 1.3.9.1), the empty report ends it
        swipe = [move(-2, -1), move(-4, -2), move(-5, -3), LIFT]
        first, *_, last, lift = self.run_touchpad(swipe)
        self.assertIs(first["touchpad_touch"], True)
        self.assertAlmostEqual(first["touchpad_x"], 0.5 - 2 * TOUCH_SCALE)
        self.assertAlmostEqual(last["touchpad_x"], 0.5 - 11 * TOUCH_SCALE)
        self.assertAlmostEqual(last["touchpad_y"], 0.5 - 6 * TOUCH_SCALE)
        self.assertNotIn("touchpad_touch", last)
        self.assertEqual(lift, {"touchpad_touch": False})

        # The next touch starts in the center again
        out = self.run_touchpad([*swipe, move(100)])
        self.assertAlmostEqual(out[-1]["touchpad_x"], 0.5 + 100 * TOUCH_SCALE)

    def test_motion_continues_in_the_center_at_the_edge(self):
        out = self.run_touchpad([move(100), move(99)] * 3 + [move(6)])
        self.assertEqual(out[4], {"touchpad_touch": False})
        self.assertIs(out[5]["touchpad_touch"], True)
        self.assertAlmostEqual(out[-1]["touchpad_x"], 0.5 + (99 + 6) * TOUCH_SCALE)

        # Do not release a click, stay at the edge instead
        out = self.run_touchpad([CLICK, *[move(100), move(99)] * 3])
        self.assertEqual(out[-1], {"touchpad_x": 1, "touchpad_y": 0.5})

    def test_click(self):
        center = {"touchpad_x": 0.5, "touchpad_y": 0.5}
        press, release = self.run_touchpad([CLICK, RELEASE])
        self.assertEqual(
            press, {**center, "touchpad_touch": True, "touchpad_left": True}
        )
        self.assertEqual(release, {"touchpad_touch": False, "touchpad_left": False})

        # The finger stays down if it still moves, also with other keys pressed
        other = bytes([2, 0, 0, 0x70, CLICK_KEY, 0, 0, 0, 0])
        out = self.run_touchpad([move(1), CLICK, other, LIFT, RELEASE])
        self.assertEqual(
            [o.get("touchpad_left") for o in out], [None, True, None, None, False]
        )
        self.assertEqual(
            [o.get("touchpad_touch") for o in out], [True, None, None, None, False]
        )

        # Without emulation, there are only clicks
        out = self.run_touchpad([move(1), CLICK, move(1), RELEASE], motion=False)
        self.assertEqual(out, [{}, {"touchpad_left": True}, {}, {"touchpad_left": False}])

    def test_left_touchpad_does_not_touch_the_right_one(self):
        out = self.run_touchpad([move(0, wheel=1), move(0, wheel=-1), LIFT])
        self.assertEqual(out, [{}, {}, {}])
        out = self.run_touchpad([move(1), move(0, wheel=1), LIFT])
        self.assertEqual(out[1:], [{}, {"touchpad_touch": False}])

    def test_mouse_keeps_buttons_and_scrolling(self):
        def ev(kind, code, value):
            return SimpleNamespace(type=EC(kind), code=EC(code), value=value)

        mouse = MouseEvdev([], [])
        mouse.fd = 42
        with patch.object(mouse, "dev") as dev, patch.object(touchpads, "UInputDevice"):
            mouse.mouse = touchpads.UInputDevice()
            out = mouse.mouse.dev
            keep = [
                ev("EV_KEY", "BTN_LEFT", 1),
                ev("EV_REL", "REL_WHEEL", -1),
                ev("EV_REL", "REL_WHEEL_HI_RES", -120),
            ]
            motion = [ev("EV_REL", "REL_X", 3), ev("EV_REL", "REL_Y", 3)]
            for evs, sent, syns in ((motion, [], 0), (motion + keep, keep, 1)):
                dev.read.return_value = evs
                self.assertEqual(mouse.produce([42]), [])
                self.assertEqual(
                    [c.args for c in out.write.call_args_list],
                    [(e.type, e.code, e.value) for e in sent],
                )
                self.assertEqual(out.syn.call_count, syns)


if __name__ == "__main__":
    unittest.main()
