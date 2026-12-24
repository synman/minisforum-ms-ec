"""boardctl hwmon-ro plugin: read-only sensors from sys/class/hwmon and sys/class/thermal.

No actuators and no writes. Only hwmon attributes matching INPUT are read, plus each
device's `name` file, each thermal zone's `type` and `temp` files, and the `device` link
(which is resolved with stat and realpath, never opened).
"""
import logging
import os
import re

from userspace.boardctl.plugin import Plugin

log = logging.getLogger("boardctl.hwmon_ro")

HWMON = "sys/class/hwmon"
THERMAL = "sys/class/thermal"
INPUT = re.compile(r"^(temp|fan|in|curr|power|energy|freq)\d+_input$")
DIVISOR = {"temp": 1000, "in": 1000, "curr": 1000, "power": 1000000,
           "energy": 1000000, "freq": 1000000, "fan": 1}


def _text(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError as err:
        log.debug("file not read path=%s error=%s", path, type(err).__name__)
        return None


def _num(path):
    try:
        return int(_text(path))
    except (TypeError, ValueError) as err:
        log.debug("file holds no number path=%s error=%s", path, type(err).__name__)
        return None


def _entries(path):
    try:
        return sorted(os.listdir(path))
    except OSError as err:
        log.debug("folder not listed path=%s error=%s", path, type(err).__name__)
        return []


def _device(hwmon):
    link = os.path.join(hwmon, "device")
    if not os.path.exists(link):
        return "virtual"
    return os.path.basename(os.path.realpath(link))


def _scale(prefix, value):
    if value is None:
        return None
    div = DIVISOR[prefix]
    return value if div == 1 else value / div


class HwmonRoPlugin(Plugin):
    name = "hwmon-ro"
    default_enabled = True

    def __init__(self, root="/"):
        self.root = root

    def read(self):
        out = {}
        base = os.path.join(self.root, HWMON)
        for dev_dir in _entries(base):
            hwmon = os.path.join(base, dev_dir)
            name = _text(os.path.join(hwmon, "name")) or "unnamed"
            dev = _device(hwmon)
            for attr in _entries(hwmon):
                m = INPUT.match(attr)
                if m:
                    value = _num(os.path.join(hwmon, attr))
                    out[f"{name}.{dev}.{attr.removesuffix('_input')}"] = _scale(m.group(1), value)
        thermal = os.path.join(self.root, THERMAL)
        for zone in _entries(thermal):
            if not zone.startswith("thermal_zone"):
                continue
            path = os.path.join(thermal, zone)
            kind = _text(os.path.join(path, "type")) or "unknown"
            out[f"thermal.{kind}.{zone}"] = _scale("temp", _num(os.path.join(path, "temp")))
        return out


PLUGIN = HwmonRoPlugin()
