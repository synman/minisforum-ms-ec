"""Plugin contract: the base class every plugin subclasses, and discovery.

A plugin is a directory <plugins_dir>/<name>/ whose __init__.py defines a
module-level object PLUGIN. The core never names a plugin.
"""
import importlib.util
import logging
import os
from dataclasses import dataclass

log = logging.getLogger("boardctl.plugin")


@dataclass(frozen=True)
class Actuator:
    id: str
    unit: str
    min: int
    max: int
    safe: str  # "full": write max on fallback; "handback": release to firmware
    untargeted: str = "floor"  # no target set: "floor" drives to the floor; "hold" keeps the reading taken at claim; "firmware" is never claimed without a target or override, and a claimed key that loses its target is released to the firmware
    below: str = ""  # id of the partner actuator in this plugin that bounds this key from above; the low side yields


class OwnerActive(RuntimeError):
    """A claim refused because the service that owns the key is active. Not a fault: the core retries the claim."""


class Refused(OwnerActive):
    """The device refused or changed a write or a release for a reason of its own state (busy, nothing staged, a value
    it clamped). Not a fault: like OwnerActive, the core journals it once per change and retries next tick, and the
    plugin's other keys keep running."""


def outside_interval(prior, value, back):
    """Whether a readback calls for putting the prior back: it is unreadable (None) or lies outside the closed interval
    between the prior and the value written. A readback inside it is a clamp toward the request and is left in place."""
    return back is None or not min(prior, value) <= back <= max(prior, value)


def prior_goes_back(prior, value, back, clamps):
    """Whether, after a write that read back wrongly, the prior is written back. Never when the prior is unknown. A
    lowering (the prior above the request) never raises any key, so it goes back only when the readback is known and
    above the prior. A raise goes back when the readback is unreadable or, on a device that clamps (clamps=True), outside
    the interval between prior and value; on one that does not clamp (clamps=False, RAPL masks) on any bad readback."""
    if prior is None:
        return False
    if prior > value:
        return back is not None and back > prior
    return not clamps or outside_interval(prior, value, back)


def near(read, prior, tol):
    """A check for rolled_back: True when read() is within tol of prior. An unreadable value, or no prior, is not near."""
    return lambda: (lambda now: now is not None and prior is not None and abs(now - prior) <= tol)(read())


def rolled_back(write, undo, unmoved):
    """Run write(); when it raises, run undo() (None: nothing to undo) and re-raise the original. undo runs only while
    unmoved() says the key still reads its prior: a key that moved (clamped part way, or landing late) keeps its pushed
    partner, so the pair never crosses. A failing or skipped undo adds a note to the original, never replaces it. Used
    to put a pushed partner back when the key's own write fails. A key whose write lands after the check's read can still
    meet an undone partner: the check sees only what has landed by then."""
    try:
        write()
    except Exception as exc:
        if undo is not None:
            try:
                if unmoved():
                    undo()
                else:
                    exc.add_note("the partner push stays: the key no longer reads its prior")
            except Exception as back:
                log.debug("partner push not undone error=%s", type(back).__name__)
                exc.add_note(f"the partner push could not be undone: {back}")
        raise


class Plugin:
    """Override what the plugin owns. Every method may raise; the core then faults the plugin, except absent(), whose
    exception only reports nothing absent."""

    name = "unnamed"
    default_enabled = False

    def actuators(self):
        return []

    def read(self):
        return {}

    def floor(self, actuator_id, readings):
        return None

    def claim(self, actuator_id):
        pass

    def write(self, actuator_id, value):
        pass

    def release(self, actuator_id):
        pass

    def restored(self):
        """Keys whose release returned them as not yet restored and that have since finished restoring; each key is
        returned once."""
        return []

    def stop(self):
        """Called once at daemon shutdown, after every key is released; a plugin with queued work may wait for it here,
        within its own bound. It returns the keys whose sends are still unconfirmed, as a list, tuple or set (None or
        empty when there are none). The core journals a non-empty return as "stopped with sends unconfirmed", journals
        any other truthy value as "stop returned ..., not a list", and on an exception journals "stop failed" and
        faults the plugin."""
        pass

    def prior(self, actuator_id):
        """The prior a release restores when the plugin keeps one across restarts; None when it keeps none."""
        return None

    def absent(self):
        """The actuator ids whose device is positively not present now. Only a positive proof of removal counts: a read
        that fails is not absent. The core calls it once a tick and only for the packet budget's keys: an absent key
        counts as 0 W in every sum and its claim is dropped without a release. An exception here reports nothing absent
        and is journaled; it does not fault the plugin. The base plugin reports none."""
        return []

    def enabled(self, config):
        entry = config.get("plugins", {}).get(self.name)
        if not isinstance(entry, dict) or "enabled" not in entry:
            return self.default_enabled
        value = entry["enabled"]
        return value if isinstance(value, bool) else True


def discover(plugins_dir):
    """Import every <plugins_dir>/<dir>/__init__.py. Return (plugins by name, skipped by dir)."""
    found, skipped = {}, {}
    if not os.path.isdir(plugins_dir):
        return found, skipped
    for entry in sorted(os.listdir(plugins_dir)):
        init = os.path.join(plugins_dir, entry, "__init__.py")
        if not os.path.isfile(init):
            continue
        try:
            spec = importlib.util.spec_from_file_location(
                f"boardctl_plugin_{entry}", init,
                submodule_search_locations=[os.path.dirname(init)])
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            plugin = module.PLUGIN
            if plugin.name in found:
                raise ValueError(f"duplicate plugin name {plugin.name}")
            found[plugin.name] = plugin
        except Exception as exc:  # a broken plugin is skipped, never fatal
            log.warning("plugin skipped at load name=%s error=%s", entry, type(exc).__name__)
            skipped[entry] = f"{type(exc).__name__}: {exc}"
    return found, skipped
