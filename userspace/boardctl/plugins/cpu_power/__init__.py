"""boardctl cpu-power plugin: the package power limits PL1 and PL2 through Intel RAPL sysfs.

Actuators: pl1_w and pl2_w, watts 15-125, handed back to firmware on fallback. ultra-powerguard.service
owns both limits, so a claim is refused while it runs: there is never a second writer.
"""
import json
import os
import subprocess

from userspace.boardctl.plugin import Actuator, OwnerActive, Plugin

RAPL = "sys/class/powercap/intel-rapl:0"
OWNER = "ultra-powerguard.service"
SAVED = "var/lib/boardctl/cpu-power-saved.json"  # StateDirectory: a restart keeps the first prior
# Fixed bounds: constraint_0_max_power_uw reads 55 W, below the live PL1 of 90 W, so it is no usable bound.
MIN_W, MAX_W = 15, 125
LIMIT = {"pl1_w": "constraint_0_power_limit_uw", "pl2_w": "constraint_1_power_limit_uw"}
WINDOW = {"pl1_window_s": "constraint_0_time_window_us", "pl2_window_s": "constraint_1_time_window_us"}
ACTUATORS = [Actuator("pl1_w", "W", MIN_W, MAX_W, "handback", untargeted="hold", below="pl2_w"),
             Actuator("pl2_w", "W", MIN_W, MAX_W, "handback", untargeted="hold")]


def _service_active(unit):
    return subprocess.run(["systemctl", "is-active", "--quiet", unit]).returncode == 0


def _num(path):
    try:
        with open(path) as f:
            return int(f.read().strip())
    except (OSError, ValueError):
        return None


def _put(path, text):
    with open(path, "w") as f:
        f.write(text)


BOOT_ID = os.path.join("proc", "sys", "kernel", "random", "boot_id")
BOOT_KEY = "_boot_id"  # a saved file records the boot it was written in; a prior from another boot names a gone state


def _boot_id(root):
    try:
        with open(os.path.join(root, BOOT_ID)) as f:
            return f.read().strip()
    except OSError:
        return None


def _stamped(root, saved):
    boot = _boot_id(root)
    return saved if boot is None else {**saved, BOOT_KEY: boot}


def _checked(root, doc):
    boot = _boot_id(root)
    if boot is not None and doc.get(BOOT_KEY) != boot:
        return {}, True
    return {k: v for k, v in doc.items() if k != BOOT_KEY}, False

class CpuPowerPlugin(Plugin):
    name = "cpu-power"

    def __init__(self, root="/", service_active=_service_active):
        self.root = root
        self._service_active = service_active
        self._prior = {}  # memory copy of the saved prior values, watts by actuator id
        self._claimed = set()  # the keys this plugin holds: only these partners may be moved

    def _path(self, rel):
        return os.path.join(self.root, rel)

    def _limit_path(self, aid):
        return self._path(os.path.join(RAPL, LIMIT[aid]))

    def _watts(self, aid):
        uw = _num(self._limit_path(aid))
        return None if uw is None else uw // 1_000_000

    def read(self):
        out = {aid: self._watts(aid) for aid in LIMIT}
        for key, rel in WINDOW.items():
            us = _num(self._path(os.path.join(RAPL, rel)))
            out[key] = None if us is None else us / 1_000_000
        return out

    def actuators(self):
        return list(ACTUATORS)

    def floor(self, aid, readings):
        return None if readings.get(f"{self.name}/{aid}") is None else MIN_W

    def _load(self):
        try:
            with open(self._path(SAVED)) as f:
                doc = json.load(f)
        except FileNotFoundError:
            return {}
        saved, stale = _checked(self.root, doc)
        if stale:
            self._store(saved)
        return saved

    def _store(self, saved):
        path = self._path(SAVED)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(_stamped(self.root, saved), f)
        os.replace(tmp, path)

    def prior(self, aid):
        return self._load().get(aid)  # the first prior saved; a claim keeps it across restarts

    def claim(self, aid):
        if self._service_active(OWNER):
            raise OwnerActive(f"{OWNER} is active; it owns the CPU power limits, so boardctl cannot claim {aid}")
        saved = self._load()  # an entry left by an earlier run is the true prior owner's value: keep it
        if aid not in saved:
            current = self._watts(aid)
            if current is None:
                raise RuntimeError(f"cannot read {aid}; refusing to claim it")
            saved[aid] = current
            self._store(saved)
        self._prior = saved
        self._claimed.add(aid)

    def write(self, aid, value):
        if not MIN_W <= value <= MAX_W:
            raise RuntimeError(f"{value} W is outside {MIN_W}-{MAX_W} for {aid}")
        self._ordered(aid, value)

    def _set(self, aid, value):
        _put(self._limit_path(aid), str(value * 1_000_000))
        back = self._watts(aid)
        if back is None or abs(back - value) > 1:
            raise RuntimeError(f"{aid} reads back {back} W after writing {value} W")

    def _ordered(self, aid, value):
        """Write aid. When value would cross the partner's current watts, first move the partner to value,
        so PL1 and PL2 lowered or raised in either order never fault."""
        pl1, pl2 = self._watts("pl1_w"), self._watts("pl2_w")
        if pl1 is None or pl2 is None:
            raise RuntimeError("cannot read PL1 and PL2; refusing to write")
        if aid == "pl1_w" and value > pl2:
            if "pl2_w" in self._claimed:
                self._set("pl2_w", value)
            else:
                value = pl2  # an unclaimed partner is never moved: the written key yields to it
        if aid == "pl2_w" and value < pl1:
            if "pl1_w" in self._claimed:
                self._set("pl1_w", value)
            else:
                value = pl1
        self._set(aid, value)

    def release(self, aid):
        if aid not in self._prior:
            raise RuntimeError(f"no saved prior value for {aid}")
        self._ordered(aid, self._prior[aid])
        self._claimed.discard(aid)
        saved = self._load()
        saved.pop(aid, None)
        self._store(saved)
        self._prior = saved


PLUGIN = CpuPowerPlugin()
