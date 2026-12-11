"""boardctl xe_b70 plugin: the Arc B70 fan (PWM) through the patched xe driver's hwmon files.

Actuator: fan (pwm1, 0-255, full on fallback). claim switches pwm1 to manual mode; release runs
the operator's kept-table restore script, which hands the card back to that owner's state.
"""
import glob
import math
import os
import signal
import subprocess
import time
from fractions import Fraction

from userspace.boardctl.plugin import Actuator, Plugin

PCI = os.path.join("sys", "bus", "pci", "devices", "0000:89:00.0")
RESTORE = "/data/b70-tune/fanapply.sh"
REAP_S = 1  # how long a killed restore group is waited for before the release fails anyway
RESTORE_TIMEOUT_S = 5  # fanapply.sh is ten sysfs writes and a log line; past this it is hung, and a release must finish inside
# the 20 s TimeoutStopSec of the shutdown. An expired run raises TimeoutExpired, which the core faults as any failed release.
# The script runs in its own process group, and an expired run kills that whole group: a bare kill would leave the
# commands bash started (a hung write inside fanapply.sh) running after the release has failed.
# Factory table captured 2026-11-29 (temp C : pwm). Interpolation is linear and rounded up, so
# it sits at or above the firmware's own step-held curve.
FACTORY = ((35, 38), (50, 51), (64, 77), (69, 128), (74, 204), (78, 255), (84, 255), (90, 255), (94, 255), (95, 255))
# The tach drops out at low duty (measured at pwm 51: 0, 682, 0, 953, 938, 1072, 78 rpm, one read per 0.25 s), so fan_rpm takes several samples.
FAN_SAMPLES = 4
FAN_SAMPLE_GAP_S = 0.05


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
    except OSError:
        return None


def _num(path):
    try:
        return int(_read(path))
    except (TypeError, ValueError):
        return None


def _fan_reads(dev):
    """The numeric fan1_input reads of FAN_SAMPLES samples, FAN_SAMPLE_GAP_S apart (unreadable samples are dropped)."""
    reads = []
    for i in range(FAN_SAMPLES):
        if i:
            time.sleep(FAN_SAMPLE_GAP_S)
        v = _num(os.path.join(dev, "fan1_input"))
        if v is not None:
            reads.append(v)
    return reads


def _run_in_group(argv, timeout):
    """Runs argv in its own process group. On expiry the whole group is SIGKILLed and reaped, then TimeoutExpired is raised."""
    proc = subprocess.Popen(argv, start_new_session=True)
    try:
        return proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass  # the group already ended between the expiry and the kill
        try:  # bash runs the sysfs writes itself (echo is a builtin): one stuck in the kernel takes SIGKILL only when the write
            proc.wait(timeout=REAP_S)  # returns, so the reap is bounded too and the release fails on time either way
        except subprocess.TimeoutExpired:
            pass
        raise


def _hwmon(root):
    """The hwmon whose name reads exactly 'xe' (not xe_oc)."""
    for d in sorted(glob.glob(os.path.join(root, PCI, "hwmon", "hwmon*"))):
        if _read(os.path.join(d, "name")) == "xe":
            return d
    return None


class XeB70Plugin(Plugin):
    name = "xe-b70"
    default_enabled = True

    def __init__(self, root="/", run=None):
        self.root = root
        self._run = run or (lambda argv: _run_in_group(argv, RESTORE_TIMEOUT_S))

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
        dev = _hwmon(self.root)
        if dev is None:
            return {k: None for k in ("temp_pkg", "temp_vram", "fan_rpm", "fan_rpm_zero_reads", "fan_rpm_max", "pwm1_enable",
                                      "pwm1", "fan")}

        def milli(name):
            v = _num(os.path.join(dev, name))
            return None if v is None else v / 1000

        pwm = _num(os.path.join(dev, "pwm1"))
        reads = _fan_reads(dev)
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
