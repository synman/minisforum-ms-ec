"""boardctl xe_b70 plugin: the Arc B70 fan (PWM) through the patched xe driver's hwmon files.

Readings vram_used_mib and vram_total_mib come from the xe debugfs tile0/vram_mm of the DRM minor whose name file names
this card's PCI address (root only; both None while no such minor or no size and usage lines can be read).
Actuator: fan (pwm1, 0-255, full on fallback). claim switches pwm1 to manual mode; release runs
the operator's kept-table restore script, which hands the card back to that owner's state.
"""
import glob
import logging
import math
import os
import signal
import subprocess
import time
from fractions import Fraction

from userspace.boardctl.plugin import Actuator, Plugin

log = logging.getLogger("boardctl.xe_b70")

BUS = "0000:89:00.0"
PCI = os.path.join("sys", "bus", "pci", "devices", BUS)
DEBUG_DRI = os.path.join("sys", "kernel", "debug", "dri")
RESTORE = "/data/b70-tune/fanapply.sh"
REAP_S = 1  # how long a killed restore group is waited for before the release fails anyway
RESTORE_TIMEOUT_S = 5  # fanapply.sh is ten sysfs writes and a log line; past this it is hung, and a release must finish inside
# the 20 s TimeoutStopSec of the shutdown. An expired run raises TimeoutExpired, which the core faults as any failed release.
# The script runs in its own process group, and an expired run kills that whole group: a bare kill would leave the
# commands bash started (a hung write inside fanapply.sh) running after the release has failed.
# Factory table captured 2026-11-29 (temp C : pwm). Interpolation is linear and rounded up, so
# it sits at or above the firmware's own step-held curve.
FACTORY = ((35, 38), (50, 51), (64, 77), (69, 128), (74, 204), (78, 255), (84, 255), (90, 255), (94, 255), (95, 255))
# The tach counter updates in bursts and misses pulses: at a held duty, one-second reads swing from 0 to the true speed
# (2026-12-12 23:03 EST, pwm 255: 0, 56, 216, 1419, 4964, 4964, 5019, 1903, 55; fan1_max 4980). The peak over the last
# FAN_PEAK_S seconds matches the fan; an average undercounts. One read per poll: the patched xe caches fan1_input for
# 1 s, so a burst of reads would repeat one value, and on stock xe each read steals the pulses from every other reader.
# The daemon polls this plugin about every 6 s on the Ultra (2026-12-12), and about half of one-second reads come back
# 0 or near it, so the window spans about five polls: a 5 s window held one read and still showed 0.
FAN_PEAK_S = 30.0


def _interp(table, temp):
    if temp <= table[0][0]:
        return table[0][1]
    if temp >= table[-1][0]:
        return table[-1][1]
    t = Fraction(temp)
    for (x0, y0), (x1, y1) in zip(table, table[1:]):
        if x0 <= t <= x1:
            return math.ceil(y0 + (y1 - y0) * (t - x0) / (x1 - x0))


def _read(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError as err:
        log.debug("file not read path=%s error=%s", path, type(err).__name__)
        return None


def _num(path):
    try:
        return int(_read(path))
    except (TypeError, ValueError) as err:
        log.debug("file holds no number path=%s error=%s", path, type(err).__name__)
        return None


def _run_in_group(argv, timeout):
    """Runs argv in its own process group. On expiry the whole group is SIGKILLed and reaped, then TimeoutExpired is raised."""
    log.info("command run program=%s", os.path.basename(argv[0]))
    proc = subprocess.Popen(argv, start_new_session=True)
    try:
        return proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            # the group already ended between the expiry and the kill
            log.debug("command group already ended")
        try:  # bash runs the sysfs writes itself (echo is a builtin): one stuck in the kernel takes SIGKILL only when the write
            proc.wait(timeout=REAP_S)  # returns, so the reap is bounded too and the release fails on time either way
        except subprocess.TimeoutExpired:
            log.debug("command not reaped in time")
        raise


def _vram_mib(root):
    """{vram_used_mib, vram_total_mib} from the size and usage lines of this card's xe vram_mm, else both None."""
    for name in sorted(glob.glob(os.path.join(root, DEBUG_DRI, "*", "name"))):
        if f"unique={BUS}" not in (_read(name) or "").split():
            continue
        found = {}
        for line in (_read(os.path.join(os.path.dirname(name), "tile0", "vram_mm")) or "").splitlines():
            key, _, value = line.strip().partition(":")
            if key in ("size", "usage") and key not in found and value.strip().isdigit():
                found[key] = int(value)
        size, usage = found.get("size"), found.get("usage")
        if size and usage is not None and usage <= size:
            return {"vram_used_mib": usage >> 20, "vram_total_mib": size >> 20}
    return {"vram_used_mib": None, "vram_total_mib": None}


def _hwmon(root):
    """The hwmon whose name reads exactly 'xe' (not xe_oc)."""
    for d in sorted(glob.glob(os.path.join(root, PCI, "hwmon", "hwmon*"))):
        if _read(os.path.join(d, "name")) == "xe":
            return d
    return None


class XeB70Plugin(Plugin):
    name = "xe-b70"
    default_enabled = True

    def __init__(self, root="/", run=None, clock=None):
        self.root = root
        self._run = run or (lambda argv: _run_in_group(argv, RESTORE_TIMEOUT_S))
        self._clock = clock or time.monotonic
        self._fan = []  # (clock seconds, rpm) of the numeric fan1_input reads in the last FAN_PEAK_S seconds

    def _fan_window(self, dev):
        """One fan1_input read, then the numeric reads of the last FAN_PEAK_S seconds (an unreadable read adds nothing)."""
        now = self._clock()
        v = _num(os.path.join(dev, "fan1_input"))
        if v is not None:
            self._fan.append((now, v))
        self._fan = [(t, r) for t, r in self._fan if now - t <= FAN_PEAK_S]
        return [r for _, r in self._fan]

    def _attr(self, name):
        dev = _hwmon(self.root)
        if dev is None:
            raise RuntimeError("no xe hwmon device for 0000:89:00.0")
        return os.path.join(dev, name)

    def actuators(self):
        # 0-255: the 8-bit register width of the hwmon pwmN ABI (Linux Documentation/ABI/testing/sysfs-class-hwmon:
        # "pwmY ... Pulse width modulation fan control. Integer value in the range 0 to 255"). The device's width, not a tuning choice.
        return [Actuator("fan", "pwm", 0, 255, "full")]

    def read(self):
        return dict(self._read_hwmon(), **_vram_mib(self.root))

    def _read_hwmon(self):
        dev = _hwmon(self.root)
        if dev is None:
            self._fan = []
            return {k: None for k in ("temp_pkg", "temp_vram", "fan_rpm", "fan_rpm_zero_reads", "fan_rpm_max", "pwm1_enable",
                                      "pwm1", "fan")}

        def milli(name):
            v = _num(os.path.join(dev, name))
            return None if v is None else v / 1000

        pwm = _num(os.path.join(dev, "pwm1"))
        reads = self._fan_window(dev)
        # "fan" is the actuator's own reading, so status and list show its value.
        return {"temp_pkg": milli("temp2_input"), "temp_vram": milli("temp3_input"),
                "fan_rpm": max(reads) if reads else None,
                "fan_rpm_zero_reads": reads.count(0) if reads else None,
                "fan_rpm_max": _num(os.path.join(dev, "fan1_max")),
                "pwm1_enable": _num(os.path.join(dev, "pwm1_enable")),
                "pwm1": pwm, "fan": pwm}

    def floor(self, aid, readings):
        temps = [readings.get(f"{self.name}/{k}") for k in ("temp_pkg", "temp_vram")]
        temps = [t for t in temps if t is not None]
        return _interp(FACTORY, max(temps)) if temps else None

    def claim(self, aid):
        with open(self._attr("pwm1_enable"), "w") as f:
            f.write("1")

    def write(self, aid, value):
        # The driver truncates pwm1 to whole percent, so send the smallest w that still truncates to
        # ceil(value * 100 / 255) percent or more: the fan never runs below the requested value.
        pct = -(-value * 100 // 255)
        w = min(255, -(-pct * 255 // 100))
        with open(self._attr("pwm1"), "w") as f:
            f.write(str(w))

    def release(self, aid):
        rc = self._run(["/bin/bash", RESTORE])
        if rc != 0:
            raise RuntimeError(f"{RESTORE} exited {rc}")


PLUGIN = XeB70Plugin()
