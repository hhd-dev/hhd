import logging
import select
import time
from pathlib import Path
from threading import Event as TEvent
from typing import Iterator, Sequence

from hhd.controller import DEBUG_MODE, Button, Event, Multiplexer, can_read
from hhd.controller.base import RgbLedEvent
from hhd.controller.lib.hide import unhide_all
from hhd.controller.physical.evdev import B as EC
from hhd.controller.physical.evdev import GenericGamepadEvdev, enumerate_evs
from hhd.controller.physical.hidraw import GenericGamepadHidraw
from hhd.controller.physical.imu import CombinedImu, HrtimerTrigger
from hhd.controller.virtual.uinput import UInputDevice
from hhd.plugins import Config, Context, Emitter, get_gyro_state, get_outputs

from .const import (
    BACKLIGHT_DIR,
    CMD_INTERFACE,
    DIAL_ACTIONS,
    DIAL_GAP,
    DIAL_HOLD,
    DIAL_INTERFACE,
    DIAL_LEFT,
    DIAL_REPORT,
    DIAL_RIGHT,
    INIT_CMDS,
    RGB_DELAY,
    RGB_EFFECT_DELAY,
    RGB_EFFECTS,
    RGB_MODES,
    RGB_OFF,
    RGB_SPEEDS,
    ZOTAC_BTN_MAPPINGS,
    ZOTAC_PID,
    ZOTAC_VIDS,
    gen_cmd,
)
from .touchpads import ZONE_BTN_MAPPINGS, Touchpads

FIND_DELAY = 0.1
ERROR_DELAY = 0.3
LONGER_ERROR_DELAY = 3
LONGER_ERROR_MARGIN = 1.3

REPORT_DELAY_MAX = 1 / 25
REPORT_FREQ_MAX = 400

KBD_VID = 0x0001
KBD_PID = 0x0001

logger = logging.getLogger(__name__)


def step_brightness(up: bool):
    """Steps the backlight by 5%, as Game Mode ignores the brightness keys."""
    try:
        # Prefer the panel (amdgpu_blX) over the ACPI backlight
        dev = max(Path(BACKLIGHT_DIR).iterdir())
        full = int((dev / "max_brightness").read_text())
        val = int((dev / "brightness").read_text())
        val += full // 20 if up else -(full // 20)
        # Do not turn the display off
        (dev / "brightness").write_text(str(min(full, max(full // 100, 1, val))))
    except Exception as e:
        logger.error(f"Could not set brightness:\n{e}")


def rgb_cmds(ev: RgbLedEvent, last: int | None) -> list[tuple[bytes, float]]:
    """Commands to apply the event after the last effect, with their delays."""
    effect = RGB_EFFECTS[ev["mode"]]
    effects = [effect] if effect != last else []
    # The band stays dark if the first effect is the one that was active
    # already, so turn it off once
    if last is None and effect != RGB_OFF:
        effects.insert(0, RGB_OFF)

    cmds = [(gen_cmd(f"ad02 {e:02x}"), RGB_EFFECT_DELAY) for e in effects]
    if effect != RGB_OFF:
        # Color of both LED sets (10 LEDs each), speed, and brightness
        color = bytes([ev["red"], ev["green"], ev["blue"]]).hex() * 10
        cmds += [
            (gen_cmd(f"ad00 00 0000 {color}"), RGB_DELAY),
            (gen_cmd(f"ad00 01 0000 {color}"), RGB_DELAY),
            (gen_cmd(f"ad01 {RGB_SPEEDS[ev['speedd']]:02x}"), RGB_DELAY),
            (gen_cmd(f"ad03 {int(ev['brightness'] * 100):02x}"), RGB_DELAY),
        ]
    return cmds


class CommandHidraw(GenericGamepadHidraw):
    """Sets the gamepad mode, maps the buttons, and controls the RGB."""

    def __init__(self, init_cmds: Sequence[bytes] = INIT_CMDS, **kwargs) -> None:
        super().__init__(**kwargs)
        self.init_cmds = init_cmds

    def open(self) -> Sequence[int]:
        self.rgb: RgbLedEvent | None = None
        self.rgb_effect: int | None = None
        self.rgb_queue: list[tuple[bytes, float]] = []
        # The effect may have been changed right before a restart
        self.rgb_next = time.perf_counter() + RGB_EFFECT_DELAY

        fds = super().open()
        if self.dev:
            for cmd in self.init_cmds:
                self.dev.write(cmd)
                # Replies echo the command, wait for it before the next one
                if self.dev.read(timeout=200)[4:5] != cmd[5:6]:
                    logger.warning(f"No reply to the command {cmd[5]:02x}.")
        return fds

    def consume(self, events: Sequence[Event]):
        for ev in events:
            if ev["type"] == "led" and ev["mode"] in RGB_EFFECTS:
                self.rgb = ev

        # Called at least every REPORT_DELAY_MAX, so wait without blocking
        curr = time.perf_counter()
        if not self.dev or curr < self.rgb_next:
            return

        if self.rgb and not self.rgb_queue:
            self.rgb_queue = rgb_cmds(self.rgb, self.rgb_effect)
            self.rgb_effect = RGB_EFFECTS[self.rgb["mode"]]
            self.rgb = None

        if self.rgb_queue:
            cmd, delay = self.rgb_queue.pop(0)
            self.rgb_next = curr + delay
            try:
                self.dev.write(cmd)
            except Exception as e:
                logger.error(f"Error while setting RGB:\n{e}")
                # Start over with the next change
                self.rgb_queue, self.rgb_effect = [], None


class DialHidraw(GenericGamepadHidraw):
    def produce(self, fds: Sequence[int]) -> Sequence[Event]:
        evs = super().produce(fds)
        # Skip the touchpad and keyboard reports of this interface. Stop after a
        # dial report, as presses and releases need to be sent separately.
        while not evs and can_read(self.fd):
            evs = super().produce(fds)

        for ev in evs:
            if ev["code"] in DIAL_ACTIONS["brightness"] and ev["value"]:
                step_brightness(ev["code"] == "brightness_up")
        return evs


class DialPaddles:
    """Holds the paddle presses of the dials long enough for Steam to see them."""

    def __init__(self) -> None:
        self.queue: list[Button] = []
        self.held: Button | None = None
        self.next = 0.0

    def timeout(self, curr: float) -> float:
        if not self.held and not self.queue:
            return REPORT_DELAY_MAX
        return min(REPORT_DELAY_MAX, max(0, self.next - curr))

    def process(self, evs: Sequence[Event], curr: float) -> list[Event]:
        out: list[Event] = []
        for ev in evs:
            if ev["type"] != "button" or ev["code"] not in DIAL_ACTIONS["steam_input"]:
                out.append(ev)
            elif ev["value"]:
                # Drop what is left of the previous direction
                if self.queue and self.queue[0] != ev["code"]:
                    self.queue.clear()
                self.queue.append(ev["code"])

        if curr >= self.next:
            if self.held:
                out.append({"type": "button", "code": self.held, "value": False})
                self.held = None
                self.next = curr + DIAL_GAP
            elif self.queue:
                self.held = self.queue.pop(0)
                out.append({"type": "button", "code": self.held, "value": True})
                self.next = curr + DIAL_HOLD
        return out


def get_devices(conf: Config) -> Iterator[GenericGamepadEvdev | GenericGamepadHidraw]:
    # Zotac/More/Home buttons, paddles, and click zones of the touchpads
    yield GenericGamepadEvdev(
        vid=ZOTAC_VIDS,
        pid=[ZOTAC_PID],
        capabilities={EC("EV_KEY"): [EC("KEY_F17")]},
        btn_map=ZOTAC_BTN_MAPPINGS | ZONE_BTN_MAPPINGS,
        required=True,
        grab=True,
    )
    # The firmware declares the right dial as a display switch key. Grab it so
    # the desktop does not open its display menu.
    yield GenericGamepadEvdev(
        vid=ZOTAC_VIDS,
        pid=[ZOTAC_PID],
        capabilities={EC("EV_KEY"): [EC("KEY_SWITCHVIDEOMODE")]},
        required=False,
        grab=True,
    )
    for dial, bits in (("dial_left", DIAL_LEFT), ("dial_right", DIAL_RIGHT)):
        action = conf[dial].to(str)
        if action in DIAL_ACTIONS:
            yield DialHidraw(
                vid=ZOTAC_VIDS,
                pid=[ZOTAC_PID],
                interface=DIAL_INTERFACE,
                required=False,
                report_id_offset=0,
                btn_map={DIAL_REPORT: dict(zip(DIAL_ACTIONS[action], bits))},
            )


def plugin_run(
    conf: Config,
    emit: Emitter,
    context: Context,
    should_exit: TEvent,
    updated: TEvent,
    dconf: dict,
):
    first = True
    first_disabled = True
    init = time.perf_counter()
    repeated_fail = False
    while not should_exit.is_set():
        if conf["controller_mode.mode"].to(str) == "disabled":
            time.sleep(ERROR_DELAY)
            if first_disabled:
                UInputDevice.close_volume_cached()
                unhide_all()
            first_disabled = False
            continue
        else:
            first_disabled = True

        try:
            found_device = any(
                v.get("vendor") in ZOTAC_VIDS
                for v in enumerate_evs(pid=ZOTAC_PID).values()
            )
        except Exception:
            logger.warning("Failed finding device, skipping check.")
            time.sleep(LONGER_ERROR_DELAY)
            found_device = True

        if not found_device:
            if first:
                logger.info("Controller not found. Waiting...")
            time.sleep(FIND_DELAY)
            first = False
            continue

        try:
            logger.info("Launching emulated controller.")
            updated.clear()
            init = time.perf_counter()
            controller_loop(conf.copy(), should_exit, updated, dconf, emit)
            repeated_fail = False
        except Exception as e:
            failed_fast = init + LONGER_ERROR_MARGIN > time.perf_counter()
            sleep_time = (
                LONGER_ERROR_DELAY if repeated_fail and failed_fast else ERROR_DELAY
            )
            repeated_fail = failed_fast
            logger.error(f"Received the following error:\n{type(e)}: {e}")
            logger.error(
                f"Assuming controllers disconnected, restarting after {sleep_time}s."
            )
            first = True
            if DEBUG_MODE:
                raise e
            time.sleep(sleep_time)

    UInputDevice.close_volume_cached()
    unhide_all()


def controller_loop(
    conf: Config, should_exit: TEvent, updated: TEvent, dconf: dict, emit: Emitter
):
    # Steam only shows the lower paddles if the controller has four
    dials = (conf["dial_left"].to(str), conf["dial_right"].to(str))
    touchpads = Touchpads(conf["touchpads"])
    uses_quad = "steam_input" in dials or touchpads.uses_lower_paddles
    d_producers, d_outs, d_params = get_outputs(
        conf["controller_mode"],
        None,
        conf["imu"].to(bool),
        emit=emit,
        rgb_modes=RGB_MODES,
        touchpad_enable=None if touchpads.mode == "mouse" else touchpads.mode,
        extra_buttons="quad" if uses_quad else dconf["extra_buttons"],
    )
    touchpads.emulated = touchpads.mode != "mouse" and d_params["uses_touch"]

    imu_hz = conf["imu_hz"].to(int)
    d_imu = CombinedImu(imu_hz, get_gyro_state(conf["imu_axis"], dconf["mapping"]))
    d_timer = HrtimerTrigger(imu_hz, [HrtimerTrigger.IMU_NAMES])
    report_delay_min = 1 / max(REPORT_FREQ_MAX, imu_hz)

    d_xinput = GenericGamepadEvdev(
        vid=ZOTAC_VIDS,
        pid=[ZOTAC_PID],
        capabilities={EC("EV_KEY"): [EC("BTN_A")]},
        required=True,
        hide=True,
    )
    # The last interface to show up after sleep, so retry until it is there
    d_cmd = CommandHidraw(
        init_cmds=INIT_CMDS + touchpads.get_cmds(),
        vid=ZOTAC_VIDS,
        pid=[ZOTAC_PID],
        interface=CMD_INTERFACE,
        required=True,
    )
    d_volume_btn = UInputDevice(
        name="Handheld Daemon Volume Keyboard",
        phys="phys-hhd-vbtn",
        capabilities={EC("EV_KEY"): [EC("KEY_VOLUMEUP"), EC("KEY_VOLUMEDOWN")]},
        btn_map={
            "key_volumeup": EC("KEY_VOLUMEUP"),
            "key_volumedown": EC("KEY_VOLUMEDOWN"),
        },
        pid=KBD_PID,
        vid=KBD_VID,
        output_timestamps=True,
    )

    multiplexer = Multiplexer(
        trigger="analog_to_discrete",
        dpad="analog_to_discrete",
        share_to_qam=True,
        select_reboots=conf.get("select_reboots", False),
        nintendo_mode=conf["nintendo_mode"].to(bool),
        emit=emit,
        params=d_params,
        startselect_chord=conf.get("main_chords", "disabled"),
        swap_guide="select_is_guide" if conf["swap_guide"].to(bool) else None,
    )

    dial_paddles = DialPaddles()
    devs = []
    fd_to_dev = {}

    def prepare(d):
        devs.append(d)
        for fd in d.open():
            fd_to_dev[fd] = d

    try:
        prepare(d_xinput)
        if d_params.get("uses_motion", True) and d_timer.open():
            prepare(d_imu)
        for d in (
            d_volume_btn,
            d_cmd,
            *get_devices(conf),
            *touchpads.get_devices(),
            *d_producers,
        ):
            prepare(d)

        logger.info("Emulated controller launched, have fun!")
        while not should_exit.is_set() and not updated.is_set():
            start = time.perf_counter()
            # Add timeout to call consumers a minimum amount of times per second
            r, _, _ = select.select(
                list(fd_to_dev), [], [], dial_paddles.timeout(start)
            )
            to_run = {id(fd_to_dev[fd]) for fd in r}
            evs, dial_evs = [], []
            for d in devs:
                if id(d) in to_run:
                    out = dial_evs if isinstance(d, DialHidraw) else evs
                    out.extend(d.produce(r))

            evs.extend(dial_paddles.process(dial_evs, time.perf_counter()))
            evs = multiplexer.process(evs)
            if evs:
                if DEBUG_MODE:
                    logger.info(evs)

                d_volume_btn.consume(evs)
                d_xinput.consume(evs)

            d_cmd.consume(evs)
            for d in d_outs:
                d.consume(evs)

            elapsed = time.perf_counter() - start
            if elapsed < report_delay_min:
                time.sleep(report_delay_min - elapsed)
    finally:
        try:
            d_timer.close()
        except Exception as e:
            logger.error(f"Error while closing the IMU timer:\n{e}")
        for d in reversed(devs):
            try:
                d.close(not updated.is_set())
            except Exception as e:
                logger.error(f"Error while closing device '{d}' with exception:\n{e}")
                if DEBUG_MODE:
                    raise e
