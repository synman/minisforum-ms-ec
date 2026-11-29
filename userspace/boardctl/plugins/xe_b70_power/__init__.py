"""boardctl xe_b70_power plugin: the Arc B70 GT clock window and power cap through the patched xe driver's sysfs and hwmon files.

Actuators: gt_min_mhz and gt_max_mhz (bounds rpn_freq to rp0_freq, read live; min never above max) and power_cap_w
(50 W to power1_crit, read live). Floor is the hardware minimum. No service owns these, so claim never refuses.
Claim saves the prior values in memory and in var/lib/boardctl/xe-b70-power-saved.json (StateDirectory, so a restart
keeps the first prior); release writes them back. A pair partner is moved only when it is claimed; an unclaimed partner
is never moved, and the written key yields to it.
The fan (pwm*) belongs to the xe_b70 plugin and is never opened here.
"""
import glob
import json
import os

from userspace.boardctl.plugin import Actuator, Plugin

PCI_NAME = "0000:89:00.0"
UNITS = {"gt_min_mhz": "MHz", "gt_max_mhz": "MHz", "power_cap_w": "W"}
GT_FILE = {"gt_min_mhz": "min_freq", "gt_max_mhz": "max_freq"}
PARTNER = {"gt_min_mhz": "gt_max_mhz", "gt_max_mhz": "gt_min_mhz"}
GT_STEP_MHZ = 50
POWER_STEP_W = 1
POWER_FLOOR_W = 50
SAVED = os.path.join("var", "lib", "boardctl", "xe-b70-power-saved.json")


def _read(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return None


def _num(path):
    try:
        return int(_read(path))
    except (TypeError, ValueError):
        return None


def _write_file(path, value):
    with open(path, "w") as f:
        f.write(str(value))


def _device(root):
    """Real path of the card whose device is 0000:89:00.0, or None."""
    for link in sorted(glob.glob(os.path.join(root, "sys", "class", "drm", "card*", "device"))):
        dev = os.path.realpath(link)
        if os.path.basename(dev) == PCI_NAME:
            return dev
    return None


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

class XeB70PowerPlugin(Plugin):
    name = "xe-b70-power"
    default_enabled = False

    def __init__(self, root="/"):
        self.root = root
        self._saved = {}
        self._claimed = set()  # the keys this plugin holds: only these partners may be moved

    def _gt(self):
        dev = _device(self.root)
        return None if dev is None else os.path.join(dev, "tile0", "gt0", "freq0")

    def _hwmon(self):
        dev = _device(self.root)
        if dev is None:
            return None
        for d in sorted(glob.glob(os.path.join(dev, "hwmon", "hwmon*"))):
            if _read(os.path.join(d, "name")) == "xe":
                return d
        return None

    def _file(self, aid):
        """The sysfs file an actuator reads and writes, or None when the B70 is absent."""
        if aid == "power_cap_w":
            hw = self._hwmon()
            return None if hw is None else os.path.join(hw, "power1_cap")
        gt = self._gt()
        return None if gt is None else os.path.join(gt, GT_FILE[aid])

    def _bounds(self, aid):
        if aid == "power_cap_w":
            hw = self._hwmon()
            crit = None if hw is None else _num(os.path.join(hw, "power1_crit"))
            return None if crit is None else (POWER_FLOOR_W, crit // 1000000)
        gt = self._gt()
        if gt is None:
            return None
        lo, hi = _num(os.path.join(gt, "rpn_freq")), _num(os.path.join(gt, "rp0_freq"))
        return None if lo is None or hi is None else (lo, hi)

    def _value(self, aid):
        path = self._file(aid)
        raw = None if path is None else _num(path)
        if raw is None:
            return None
        return raw // 1000000 if aid == "power_cap_w" else raw

    def actuators(self):
        out = []
        for aid, unit in UNITS.items():
            bounds = self._bounds(aid)
            if bounds is not None:
                out.append(Actuator(aid, unit, bounds[0], bounds[1], "handback", untargeted="hold",
                                    below="gt_max_mhz" if aid == "gt_min_mhz" else ""))
        return out

    def read(self):
        out = {aid: self._value(aid) for aid in UNITS}
        gt = self._gt()
        out["gt_act_mhz"] = None if gt is None else _num(os.path.join(gt, "act_freq"))
        out["gt_cur_mhz"] = None if gt is None else _num(os.path.join(gt, "cur_freq"))
        return out

    def floor(self, aid, readings):
        if readings.get(f"{self.name}/{aid}") is None:
            return None
        bounds = self._bounds(aid)
        return None if bounds is None else bounds[0]

    def claim(self, aid):
        saved = self._load()  # a value left by an earlier run is the true prior owner's value: keep it
        if aid not in saved:
            prior = self._value(aid)
            if prior is None:
                raise RuntimeError(f"cannot read the current value of {aid}")
            saved[aid] = prior
        self._saved = saved
        self._store(saved)
        self._claimed.add(aid)

    def write(self, aid, value):
        self._ordered(aid, value)

    def _ordered(self, aid, value):
        """Write aid. When value would cross the partner's current value, first move the partner to value,
        so a pair lowered or raised in either order never faults."""
        partner = PARTNER.get(aid)
        now = None if partner is None else self._value(partner)
        if now is not None and ((aid == "gt_min_mhz" and value > now) or (aid == "gt_max_mhz" and value < now)):
            if partner in self._claimed:
                self._put(partner, value)
            else:
                value = now  # an unclaimed partner is never moved: the written key yields to it
        self._put(aid, value)

    def _put(self, aid, value):
        path = self._file(aid)
        if path is None:
            raise RuntimeError("no xe device at 0000:89:00.0")
        _write_file(path, value * 1000000 if aid == "power_cap_w" else value)
        got = self._value(aid)
        step = POWER_STEP_W if aid == "power_cap_w" else GT_STEP_MHZ
        if got is None or abs(got - value) > step:
            raise RuntimeError(f"{aid} read back {got} after writing {value}")

    def release(self, aid):
        if aid not in self._saved:
            raise RuntimeError(f"no saved value for {aid}")
        self._ordered(aid, self._saved[aid])
        self._claimed.discard(aid)
        del self._saved[aid]
        self._store(self._saved)

    def _path(self):
        return os.path.join(self.root, SAVED)

    def _load(self):
        try:
            with open(self._path()) as f:
                doc = json.load(f)
        except FileNotFoundError:
            return {}
        saved, stale = _checked(self.root, doc)
        if stale:
            self._store(saved)
        return saved

    def _store(self, saved):
        path = self._path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(_stamped(self.root, saved), f, sort_keys=True)
        os.replace(tmp, path)


PLUGIN = XeB70PowerPlugin()
