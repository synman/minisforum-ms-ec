"""boardctl storage plugin: NVMe SMART health from `nvme smart-log`, refreshed off the read path.

Read-only. The only command run is `nvme smart-log /dev/<nvmeN> -o json`, at most once per
controller per interval, on a plugin thread. The only files opened are each controller's model and
serial; the serial is read to build a key and is never exposed.
Keys that are None by design: every nvme.* SMART key before the first refresh completes, and every
SMART key of a controller whose last refresh failed (rc != 0, timeout, bad JSON, no nvme binary), and
every SMART key of a controller whose last good data is older than 2 x interval_s (a hung nvme child).
temp_sensor1_c and temp_sensor2_c are None when the drive does not report that sensor. Such keys
must never be used as a trips or inputs key.
"""
import json
import logging
import os
import re
import subprocess
import threading
import time

from userspace.boardctl.plugin import Plugin

log = logging.getLogger("boardctl.storage")

NVME = "sys/class/nvme"
CONTROLLER = re.compile(r"^nvme\d+$")
RAW = ("critical_warning", "media_errors", "percent_used", "warning_temp_time", "critical_comp_time",
       "thm_temp1_trans_count", "thm_temp2_trans_count", "thm_temp1_total_time", "thm_temp2_total_time")
FIELDS = ("temp_c", "temp_sensor1_c", "temp_sensor2_c") + RAW
INTERVAL_S = 60
TICK_S = 1.0


# Helpers are copied from hwmon_ro and the other plugins, not shared: each plugin must turn off alone.
def _text(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except (OSError, ValueError) as err:
        log.debug("file not read path=%s error=%s", path, type(err).__name__)
        return None


def _entries(path):
    try:
        return sorted(os.listdir(path))
    except OSError as err:
        log.debug("folder not listed path=%s error=%s", path, type(err).__name__)
        return []


def _default_run(argv):
    try:
        log.debug("command run program=%s", argv[0])
        done = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              text=True, timeout=5, check=False)
    except (OSError, subprocess.SubprocessError) as err:
        log.debug("nvme command failed error=%s", type(err).__name__)
        return None, ""
    return done.returncode, done.stdout


def _int_only(value):
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _parse(text):
    try:
        doc = json.loads(text)
    except (TypeError, ValueError) as err:
        log.debug("smart log is not JSON error=%s", type(err).__name__)
        return None
    if not isinstance(doc, dict):
        return None

    def kelvin(name):
        value = _int_only(doc.get(name))
        return None if value is None else value - 273

    out = {"temp_c": kelvin("temperature"), "temp_sensor1_c": kelvin("temperature_sensor_1"),
           "temp_sensor2_c": kelvin("temperature_sensor_2")}
    for field in RAW:
        out[field] = _int_only(doc.get(field))
    return out


class StoragePlugin(Plugin):
    name = "storage"
    default_enabled = True

    def __init__(self, root="/", run=_default_run, clock=time.monotonic, interval_s=INTERVAL_S):
        self.root = root
        self.run = run
        self.clock = clock
        self.interval_s = interval_s
        self.lock = threading.Lock()
        self.smart = {}  # controller -> parsed fields, or None when its last refresh failed
        self.last = {}   # controller -> clock time of its last refresh attempt
        self.thread = None

    def _controllers(self):
        return [c for c in _entries(os.path.join(self.root, NVME)) if CONTROLLER.match(c)]

    def _ident(self, ctrl):
        base = os.path.join(self.root, NVME, ctrl)
        model = _text(os.path.join(base, "model")) or ctrl
        serial = _text(os.path.join(base, "serial")) or ""
        return f"{model.replace(' ', '_')}_{serial[-4:] or 'none'}"

    def _refresh_one(self, ctrl):
        try:
            rc, out = self.run(["nvme", "smart-log", f"/dev/{ctrl}", "-o", "json"])
        except Exception as err:
            log.debug("smart log not read controller=%s error=%s", ctrl, type(err).__name__)
            rc, out = None, ""
        fields = _parse(out) if rc == 0 else None
        stamp = self.clock()
        with self.lock:
            self.smart[ctrl] = (fields, stamp)

    def _refresh_due(self):
        now = self.clock()
        for ctrl in self._controllers():
            last = self.last.get(ctrl)
            if last is not None and now - last < self.interval_s:
                continue
            self.last[ctrl] = now
            self._refresh_one(ctrl)

    def _loop(self):
        while True:
            try:
                self._refresh_due()
            except Exception as err:
                log.debug("refresh failed, no SMART values shown error=%s", type(err).__name__)
                with self.lock:
                    self.smart = {}  # a broken refresh reads as None, never as the last good value
            time.sleep(TICK_S)

    def _ensure_thread(self):
        with self.lock:
            if self.thread is None:
                self.thread = threading.Thread(target=self._loop, name="storage-smart", daemon=True)
                self.thread.start()

    def read(self):
        self._ensure_thread()
        with self.lock:
            smart = dict(self.smart)
        now = self.clock()
        out = {}
        for ctrl in self._controllers():
            ident = self._ident(ctrl)
            fields, stamp = smart.get(ctrl) or (None, None)
            if stamp is None or now - stamp > 2 * self.interval_s:
                fields = None  # stale: a hung nvme child must not keep showing its last good values
            fields = fields or {}
            for field in FIELDS:
                out[f"nvme.{ident}.{field}"] = fields.get(field)
        return out


PLUGIN = StoragePlugin()
