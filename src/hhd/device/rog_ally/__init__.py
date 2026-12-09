from threading import Event as TEvent, Thread
from typing import Any, Sequence

from hhd.plugins import (
    Config,
    Context,
    Emitter,
    Event,
    HHDPlugin,
    load_relative_yaml,
    get_outputs_config,
    get_limits_config,
    fix_limits,
)
from hhd.plugins.settings import HHDSettings
from hhd.plugins.utils import read_dmi


class RogAllyControllersPlugin(HHDPlugin):
    name = "rog_ally_controllers"
    priority = 18
    log = "ally"

    def __init__(
        self, ally_x: bool = False, xbox: bool = False, x20: bool = False
    ) -> None:
        self.t = None
        self.should_exit = None
        self.updated = TEvent()
        self.woke_up = None
        self.started = False
        self.t = None
        self.ally_x = ally_x
        self.xbox = xbox
        self.x20 = x20

    def open(
        self,
        emit: Emitter,
        context: Context,
    ):
        self.emit = emit
        self.context = context
        self.prev = None

    def settings(self) -> HHDSettings:
        from .base import LIMIT_DEFAULTS

        base = {"controllers": {"rog_ally": load_relative_yaml("controllers.yml")}}
        base["controllers"]["rog_ally"]["children"]["controller_mode"].update(
            get_outputs_config(
                can_disable=False, extra_buttons="dual", noob_default=not self.xbox
            )
        )
        base["controllers"]["rog_ally"]["children"]["limits"] = get_limits_config(
            LIMIT_DEFAULTS(self.ally_x)
        )
        
        if not self.xbox:
            del base["controllers"]["rog_ally"]["children"]["swap_xbox"]
        if not self.x20:
            del base["controllers"]["rog_ally"]["children"]["xbox_led"]

        return base

    def update(self, conf: Config):
        from .base import LIMIT_DEFAULTS

        fix_limits(conf, "controllers.rog_ally.limits", LIMIT_DEFAULTS(self.ally_x))

        new_conf = conf["controllers.rog_ally"]
        if new_conf == self.prev:
            return
        if self.prev is None:
            self.prev = new_conf
        else:
            self.prev.update(new_conf.conf)

        self.updated.set()
        self.start(self.prev)

    def start(self, conf):
        from .base import plugin_run

        if self.started:
            return
        self.started = True

        self.close()
        self.should_exit = TEvent()
        self.woke_up = TEvent()
        self.t = Thread(
            target=plugin_run,
            args=(
                conf,
                self.emit,
                self.context,
                self.should_exit,
                self.updated,
                self.ally_x,
                self.xbox,
                self.woke_up,
                self.x20,
            ),
        )
        self.t.start()

    def close(self):
        if not self.should_exit or not self.t:
            return
        self.should_exit.set()
        self.t.join()
        self.should_exit = None
        self.t = None

    def notify(self, events: Sequence[Event]):
        for ev in events:
            if ev["type"] == "special" and ev.get("event", None) == "wakeup":
                if self.woke_up:
                    self.woke_up.set()


def autodetect(existing: Sequence[HHDPlugin]) -> Sequence[HHDPlugin]:
    if len(existing):
        return existing

    # Match just product number, should be enough for now
    # Different variants of the ally can have an additional _RC71L or not
    dmi = read_dmi("product_name")

    # First gen ally
    # ROG Ally RC71L_Action or something else
    if "ROG Ally RC71L" in dmi:
        return [RogAllyControllersPlugin()]

    # Ally X
    # ROG Ally X RC72LA_RC72LA_000123206
    if "ROG Ally X RC72LA" in dmi:
        return [RogAllyControllersPlugin(ally_x=True)]

    # Xbox Ally
    # ROG Xbox Ally RC73YA_RC73YA
    # Xbox Ally X
    # ROG Xbox Ally X RC73XA_RC73XA
    if (
        "ROG Xbox Ally X RC73X" in dmi
        or "ROG Xbox Ally RC73Y" in dmi
    ):
        return [RogAllyControllersPlugin(ally_x=True, xbox=True)]

    # Ally X20
    # ROG XBOX Ally X RC74XA RC74XA
    if "ROG XBOX Ally X RC74X" in dmi:
        return [RogAllyControllersPlugin(ally_x=True, xbox=True, x20=True)]

    return []
