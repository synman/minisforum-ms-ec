"""boardctl nic plugin: physical NIC link state and byte counters from sysfs.

Read-only. Only interfaces with a device link are read, so lo, bridges, veth and docker are skipped.
It opens speed, carrier, operstate and statistics/{rx,tx}_bytes under each interface and writes nothing.
Keys that are None by design: speed_mbps while the link is down (the kernel reports -1 or an error),
and any key whose file is unreadable. Such keys must never be used as a trips or inputs key.
"""
import logging
import os

from userspace.boardctl.plugin import Plugin

log = logging.getLogger("boardctl.nic")

NET = "sys/class/net"


# Helpers are copied from hwmon_ro and the other plugins, not shared: each plugin must turn off alone.
def _text(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except (OSError, ValueError) as err:
        log.debug("file not read path=%s error=%s", path, type(err).__name__)
        return None


def _int(path):
    try:
        return int(_text(path))
    except (TypeError, ValueError) as err:
        log.debug("file holds no number path=%s error=%s", path, type(err).__name__)
        return None


class NicPlugin(Plugin):
    name = "nic"
    default_enabled = True

    def __init__(self, root="/"):
        self.root = root

    def read(self):
        out = {}
        base = os.path.join(self.root, NET)
        try:
            ifaces = sorted(os.listdir(base))
        except OSError as err:
            log.debug("no network folder error=%s", type(err).__name__)
            return out
        for ifc in ifaces:
            path = os.path.join(base, ifc)
            if not os.path.exists(os.path.join(path, "device")):
                continue
            speed = _int(os.path.join(path, "speed"))
            carrier = _int(os.path.join(path, "carrier"))
            state = _text(os.path.join(path, "operstate"))
            out[f"nic.{ifc}.speed_mbps"] = speed if speed is not None and speed >= 0 else None
            out[f"nic.{ifc}.carrier"] = carrier if carrier in (0, 1) else None
            out[f"nic.{ifc}.up"] = None if state is None else int(state == "up")
            out[f"nic.{ifc}.rx_bytes"] = _int(os.path.join(path, "statistics", "rx_bytes"))
            out[f"nic.{ifc}.tx_bytes"] = _int(os.path.join(path, "statistics", "tx_bytes"))
        return out


PLUGIN = NicPlugin()
