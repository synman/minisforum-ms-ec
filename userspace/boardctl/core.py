"""boardctl core: actuator claims, the tick, trips, requests, journal and shutdown.

Run: python3 -m userspace.boardctl.core --config /etc/boardctl/config.json
"""
import argparse
import json
import os
import signal
import sys
import threading
import time

from . import config
from . import plugin as plugin_mod

_FAIL = object()   # a plugin call raised; that plugin is now faulted
_UNSET = object()  # config not read yet


def _is_num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _is_int(v):
    return isinstance(v, int) and not isinstance(v, bool)


class Refused(Exception):
    """A request the core declines. The message is plain words for the caller."""


def _split(key):
    name, _, aid = str(key).partition("/")
    return name, aid


class Core:
    def __init__(self, config_path=config.DEFAULT_PATH):
        self.lock = threading.RLock()
        self.config_path = config_path
        self.cfg = config.defaults()
        self.sig = _UNSET
        self.config_error = None
        self.plugins, self.skipped, self.acts = {}, {}, {}
        self._discovered = None
        self.state, self.errors = {}, {}
        self.claims, self.written, self.floors, self.overrides = {}, {}, {}, {}
        self.holds = {}  # hold-mode actuators: the reading taken at claim time, the request until a target or override
        self.readings = {}
        self.tripped, self.clear_ticks, self.stop = False, 0, False
        self.clock = time.monotonic  # injectable for tests
        self.journal_error = None
        self._reload()

    # ----- journal and plugin plumbing -------------------------------------

    def _journal(self, event, **fields):
        """Append one line. A failure is kept as journal_error and printed; it never interrupts the caller."""
        line = {"ts": round(time.time(), 3), "event": event, **fields}
        try:
            path = self.cfg["journal"]
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
            with open(path, "a") as handle:
                handle.write(json.dumps(line, sort_keys=True) + "\n")
            self.journal_error = None
        except Exception as exc:
            self.journal_error = f"{type(exc).__name__}: {exc}"
            print(f"boardctl: journal write failed: {self.journal_error}", file=sys.stderr)

    def _refuse(self, msg, source, **where):
        self._journal("refused", reason=msg, source=source, **where)
        return Refused(f"refused: {msg}")

    def _fault(self, name, exc):
        self.errors[name] = f"{type(exc).__name__}: {exc}"
        if self.state.get(name) != "faulted":
            self.state[name] = "faulted"
            self._journal("plugin", name=name, new="faulted", reason=self.errors[name], source="core")

    def _run(self, name, fn):
        """Run one plugin call; any exception faults that plugin and returns _FAIL."""
        try:
            return fn()
        except Exception as exc:
            self._fault(name, exc)
            return _FAIL

    # ----- config -----------------------------------------------------------

    def _reload(self):
        try:
            st = os.stat(self.config_path)
            sig = (st.st_mtime_ns, st.st_size, st.st_ino)
        except OSError:
            sig = None
        if sig == self.sig:
            return
        startup = self.sig is _UNSET
        self.sig = sig
        try:
            new = config.defaults() if startup and sig is None else config.load(self.config_path)
        except config.ConfigError as exc:
            self.config_error = str(exc)
            self._journal("config", reason=f"kept previous config: {exc}", source="reload")
            return
        self._apply(new)

    def _apply(self, new):
        self.cfg = new
        self.config_error = None
        if new["plugins_dir"] != self._discovered:
            for key in sorted(self.claims):
                self._release(key, "plugins_dir changed")
            self._discovered = new["plugins_dir"]
            self.plugins, self.skipped = plugin_mod.discover(self._discovered)
            self.acts, self.state, self.errors = {}, {}, {}
        for name in self.plugins:  # each applied config change decides every switch again
            self.errors.pop(name, None)
            self.state[name] = "off"
            if not self._load_acts(name):
                continue
            on = self._run(name, lambda: self.plugins[name].enabled(new))
            if on is _FAIL:
                continue
            self.state[name] = "running" if on else "off"
        self._journal("config", reason="applied", source="reload")

    def _load_acts(self, name):
        """(Re)read a plugin's actuator table. A failure faults the plugin and keeps any older table."""
        acts = self._run(name, lambda: {a.id: a for a in self.plugins[name].actuators()})
        if acts is _FAIL:
            return False
        self.acts[name] = acts
        return True

    # ----- tick -------------------------------------------------------------

    def tick(self):
        with self.lock:
            self._reload()
            readings = self._read_all()
            self.readings = readings
            self._update_trip(readings)
            self.floors = {}
            self._read_floors(readings)
            for key in sorted(self.cfg["manage"]):
                self._plan_key(key, readings)
            self._release_unrunnable()
            for key in sorted(self.claims):
                self._drive(key, readings)
            self._release_unrunnable()

    def _read_all(self):
        readings = {}
        for name in self.plugins:
            if self.state.get(name) != "running":
                continue
            values = self._run(name, lambda: self.plugins[name].read())
            if values is _FAIL:
                continue
            if not isinstance(values, dict) or not all(v is None or _is_num(v) for v in values.values()):
                self._fault(name, TypeError("read() must return a dict of numbers or None"))
                continue
            readings.update({f"{name}/{k}": v for k, v in values.items()})
        return readings

    def _update_trip(self, readings):
        hyst = self.cfg["trip_hysteresis"]
        hot, below = False, True
        for key, limit in self.cfg["trips"].items():
            if self.state.get(key.split("/", 1)[0]) == "off":
                continue  # a switched-off plugin's readings are deliberately left out
            value = readings.get(key)
            if value is None:  # a missing trip reading fails closed
                hot, below = True, False
                continue
            if value >= limit:
                hot = True
            if value >= limit - hyst:
                below = False
        was = self.tripped
        if hot:
            self.tripped, self.clear_ticks = True, 0
        elif self.tripped:
            self.clear_ticks = self.clear_ticks + 1 if below else 0
            if self.clear_ticks >= self.cfg["trip_clear_ticks"]:
                self.tripped, self.clear_ticks = False, 0
        if self.tripped != was:
            self._journal("trip", new=self.tripped, reason="trip readings", source="core")

    def _unsafe(self, key, readings):
        return self.tripped or any(readings.get(r) is None for r in self.cfg["inputs"].get(key, []))

    @staticmethod
    def _floor_ok(act, floor):
        return floor is not None and floor <= act.max

    def _read_floors(self, readings):
        """Ask every running plugin for the floor of every actuator, managed or not."""
        for name in sorted(self.acts):
            for aid, act in self.acts[name].items():
                if self.state.get(name) != "running":
                    break  # a call above faulted this plugin
                self._read_floor(name, aid, act, readings)

    def _read_floor(self, name, aid, act, readings):
        floor = self._run(name, lambda: self.plugins[name].floor(aid, readings))
        if floor is _FAIL:
            return
        if floor is not None and not _is_int(floor):
            self._fault(name, TypeError("floor() must return an int or None"))
            return
        if self._floor_ok(act, floor):
            self.floors[f"{name}/{aid}"] = floor

    def _plan_key(self, key, readings):
        name, aid = _split(key)
        act = self.acts.get(name, {}).get(aid)
        floor = self.floors.get(key)
        if self.state.get(name) != "running" or act is None or floor is None or key in self.claims:
            return
        if act.safe == "handback" and self._unsafe(key, readings):
            return  # do not take over a key that must hand back this tick
        held = None
        if act.untargeted == "hold":  # always kept, so a target removed later falls back to it, never to the floor
            held = readings.get(key)
            if held is None:
                return  # nothing to hold at: do not take the key
        if self._run(name, lambda: self.plugins[name].claim(aid)) is _FAIL:
            return
        self.claims[key] = name
        if held is not None:
            self.holds[key] = held
        self._journal("claim", key=key, reason="floor proven", source="core")

    def _drive(self, key, readings):
        name, aid = _split(key)
        act = self.acts.get(name, {}).get(aid)
        if self.state.get(name) != "running" or act is None:
            return  # released by _release_unrunnable
        floor = self.floors.get(key)
        if floor is None:
            return self._release(key, "no floor proven")
        if self._unsafe(key, readings):
            if act.safe == "handback":
                return self._release(key, "safe handback")
            target, source = act.max, "safe fallback"
        else:
            request, source = self._request(key, floor)
            target = min(max(max(floor, request), act.min), act.max)
        last = self.written.get(key)
        if last is None or last[0] != target or self.clock() - last[1] >= self.cfg["refresh_s"]:
            self._write(key, target, source)

    def _request(self, key, floor):
        """The requested value and its source: an override, else a target, else a hold, else the floor."""
        if key in self.overrides:
            return self.overrides[key]
        if key in self.cfg["targets"]:
            return self.cfg["targets"][key], "tick"
        if key in self.holds:
            return self.holds[key], "hold"
        return floor, "tick"

    def _release_unrunnable(self):
        managed = set(self.cfg["manage"])
        for key in sorted(self.claims):
            if self.state.get(self.claims[key]) != "running":
                self._release(key, "plugin not running")
            elif key not in managed:
                self._release(key, "key not managed")

    def _write(self, key, value, source):
        name, aid = _split(key)
        old = self.written.get(key, (None, 0))[0]
        ok = self._run(name, lambda: self.plugins[name].write(aid, value)) is not _FAIL
        self._journal("write", key=key, old=old, new=value, source=source,
                      reason="ok" if ok else f"failed: {self.errors[name]}")
        if ok:
            self.written[key] = (value, self.clock())

    def _release(self, key, reason):
        name, aid = _split(key)
        old = self.written.get(key, (None, 0))[0]
        self.claims.pop(key, None)
        self.holds.pop(key, None)
        if self._run(name, lambda: self.plugins[name].release(aid)) is not _FAIL:
            self.written.pop(key, None)
            return self._journal("release", key=key, old=old, reason=reason, source="core")
        self._journal("release", key=key, old=old, source="core",
                      reason=f"{reason}; release failed: {self.errors[name]}")
        act = self.acts.get(name, {}).get(aid)
        if act is not None:
            self._write(key, act.max, "release failed")
        self.written.pop(key, None)

    # ----- requests ---------------------------------------------------------

    def set(self, key, value, source):
        with self.lock:
            name, aid = _split(key)
            act = self.acts.get(name, {}).get(aid)
            if key not in self.claims:
                raise self._refuse(f"{key} is not claimed by boardctl", source, key=key)
            if self.state.get(name) != "running":
                raise self._refuse(f"plugin {name} is not running", source, key=key)
            if not (isinstance(value, int) and not isinstance(value, bool)) or not act.min <= value <= act.max:
                raise self._refuse(f"{value} is outside {act.min}-{act.max} for {key}", source, key=key)
            floor = self.floors.get(key)
            if floor is None:
                raise self._refuse(f"no factory floor is known for {key}", source, key=key)
            if value < floor:
                raise self._refuse(f"{value} is below the factory floor {floor} for {key}", source, key=key)
            self.overrides[key] = (value, source)
            self._journal("set", key=key, new=value, reason="accepted", source=source)

    def clear(self, key, source):
        with self.lock:
            if self.overrides.pop(key, None) is not None:
                self._journal("clear", key=key, reason="override dropped", source=source)

    def plugin_enable(self, name, on, source):
        with self.lock:
            if not isinstance(on, bool):
                raise self._refuse("enabled must be true or false", source, name=name)
            if name not in self.plugins:
                raise self._refuse(f"no plugin named {name} is loaded", source, name=name)
            self.state[name] = "off"
            self.errors.pop(name, None)
            self._journal("plugin", name=name, new=on, reason="runtime switch", source=source)
            if on and self._load_acts(name):  # turning on re-reads the table; failure leaves it faulted
                self.state[name] = "running"
            if self.state[name] != "running":  # off or faulted: give the keys back now, not next tick
                for key in sorted(k for k, owner in self.claims.items() if owner == name):
                    self._release(key, "plugin off" if not on else "plugin faulted")

    def status(self):
        with self.lock:
            plugins = {n: {"state": "skipped", "error": e} for n, e in self.skipped.items()}
            plugins.update({n: {"state": s, "error": self.errors.get(n)} for n, s in self.state.items()})
            return {"plugins": plugins, "tripped": self.tripped, "claims": dict(self.claims),
                    "config_error": self.config_error, "journal_error": self.journal_error}

    def listing(self):
        with self.lock:
            actuators = {}
            for name, table in self.acts.items():
                for aid, act in table.items():
                    key = f"{name}/{aid}"
                    actuators[key] = {"unit": act.unit, "min": act.min, "max": act.max, "safe": act.safe,
                                      "value": self.readings.get(key), "floor": self.floors.get(key),
                                      "owner": self.claims.get(key)}
            return {"readings": dict(self.readings), "actuators": actuators}

    def get(self, key):
        with self.lock:
            return {"key": key, "value": self.readings.get(key), "floor": self.floors.get(key),
                    "owner": self.claims.get(key)}

    def shutdown(self):
        with self.lock:
            for key in sorted(self.claims):
                self._release(key, "shutdown")


def main(argv=None):
    from . import api  # imported here: api imports core for Refused

    parser = argparse.ArgumentParser(prog="boardctl")
    parser.add_argument("--config", default=config.DEFAULT_PATH)
    args = parser.parse_args(argv)
    core = Core(args.config)
    server = api.serve(core)

    def stop(_signum, _frame):
        core.stop = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        while not core.stop:
            core.tick()
            time.sleep(core.cfg["tick_s"])
    finally:
        api.close(server)
        core.shutdown()


if __name__ == "__main__":
    # Run the package module, not this __main__ copy: api.py catches the package's Refused.
    from userspace.boardctl.core import main as package_main
    package_main()
