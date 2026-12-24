"""boardctl watchdog plugin: watchdog timeout, time left and active state from sysfs.

Read-only. It reads sys/class/watchdog/watchdog<N>/{identity,timeout,timeleft,state} and never opens
anything under /dev, so it cannot arm a watchdog. watchdog.<id>.timeleft_s is absent, not None, when
the timeleft file does not exist. Keys that are None by design: none on a normal read; an unreadable
file gives None. Keys are named from the identity file and fall back to the directory name.
Such keys must never be used as a trips or inputs key.
"""
import logging
import os
import re

from userspace.boardctl.plugin import Plugin

log = logging.getLogger("boardctl.watchdog")

WATCHDOG = "sys/class/watchdog"
NAME = re.compile(r"^watchdog\d+$")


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


class WatchdogPlugin(Plugin):
    name = "watchdog"
    default_enabled = True

    def __init__(self, root="/"):
        self.root = root

    def read(self):
        out = {}
        base = os.path.join(self.root, WATCHDOG)
        try:
            devices = sorted(os.listdir(base))
        except OSError as err:
            log.debug("no watchdog folder error=%s", type(err).__name__)
            return out
        for dev in devices:
            if not NAME.match(dev):
                continue
            path = os.path.join(base, dev)
            ident = (_text(os.path.join(path, "identity")) or dev).replace(" ", "_")
            out[f"watchdog.{ident}.timeout_s"] = _int(os.path.join(path, "timeout"))
            if os.path.exists(os.path.join(path, "timeleft")):
                out[f"watchdog.{ident}.timeleft_s"] = _int(os.path.join(path, "timeleft"))
            state = _text(os.path.join(path, "state"))
            out[f"watchdog.{ident}.active"] = None if state is None else int(state == "active")
        return out


PLUGIN = WatchdogPlugin()
