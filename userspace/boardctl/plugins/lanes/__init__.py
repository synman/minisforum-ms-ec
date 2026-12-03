"""boardctl lanes plugin: read-only health and load of the local LLM lanes (llama.cpp servers).

Read-only, no actuator. Lanes come from config["plugins"]["lanes"]["lanes"], a dict of lane name to a host port.
A daemon thread polls each lane's /slots and /metrics on 127.0.0.1; read() returns the last poll and never does
network itself. A lane whose poll fails reads up 0 with every other value None. Any value older than 3 periods
reads None.
"""
import json
import math
import re
import threading
import time
import urllib.request

from userspace.boardctl.plugin import Plugin

PERIOD = 5.0
STALE = 3 * PERIOD
TIMEOUT = 1.0
MAX_BODY = 1 << 20
DOWN = {"up": 0, "slots_total": None, "slots_busy": None, "tokens_per_s": None, "requests_processing": None}


# Helpers are copied from the other plugins, not shared: each plugin must turn off alone.
def http_get(url):
    with urllib.request.urlopen(url, timeout=TIMEOUT) as resp:
        return resp.read(MAX_BODY).decode("utf-8", "replace")


def _metric(text, name):
    m = re.search(r"^" + re.escape(name) + r"(?:\{[^}]*\})?[ \t]+(\S+)", text, re.M)
    if m is None:
        return None
    value = float(m.group(1))
    return value if math.isfinite(value) else None  # NaN and inf are not JSON; the status must stay serializable


def _lanes_from(value):
    """The lane map from a config value: a dict of name to port (1..65535). Anything malformed gives no lanes."""
    if not isinstance(value, dict):
        return {}
    lanes = {}
    for name, port in value.items():
        if not isinstance(name, str) or not name:
            return {}
        if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
            return {}
        lanes[name] = port
    return lanes


class LanesPlugin(Plugin):
    name = "lanes"
    default_enabled = False

    def __init__(self, lanes=None, clock=time.monotonic, getter=http_get, threaded=True):
        self.clock = clock
        self._getter = getter
        self._threaded = threaded
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        self._lanes = _lanes_from(lanes)
        self._values = {}
        self._stamp = None

    def set_lanes(self, value):
        with self._lock:
            self._lanes = _lanes_from(value)

    def enabled(self, config):
        plugin_cfg = config.get("plugins", {}) if isinstance(config, dict) else {}
        entry = plugin_cfg.get("lanes") if isinstance(plugin_cfg, dict) else None
        if isinstance(entry, dict):
            self.set_lanes(entry.get("lanes"))
        return super().enabled(config)

    def _lane_values(self, port):
        base = f"http://127.0.0.1:{port}"
        slots = json.loads(self._getter(base + "/slots"))
        metrics = self._getter(base + "/metrics")
        if not isinstance(slots, list):
            raise ValueError("/slots is not a list")
        return {
            "up": 1,
            "slots_total": len(slots),
            "slots_busy": sum(1 for s in slots if isinstance(s, dict) and s.get("is_processing") is True),
            "tokens_per_s": _metric(metrics, "llamacpp:predicted_tokens_seconds"),
            "requests_processing": _metric(metrics, "llamacpp:requests_processing"),
        }

    def poll_once(self, now):
        with self._lock:
            lanes = dict(self._lanes)
        values = {}
        for name, port in lanes.items():
            try:
                values[name] = self._lane_values(port)
            except Exception:
                values[name] = dict(DOWN)
        with self._lock:
            self._values = values
            self._stamp = now

    def _run(self):
        while True:
            self.poll_once(self.clock())
            if self._stop.wait(PERIOD):
                return

    def _ensure_thread(self):
        with self._lock:
            if self._threaded and self._thread is None and not self._stop.is_set():
                self._thread = threading.Thread(target=self._run, name="lanes-poll", daemon=True)
                self._thread.start()

    def read(self):
        self._ensure_thread()
        now = self.clock()
        with self._lock:
            values, stamp = self._values, self._stamp
            lanes = dict(self._lanes)
        fresh = stamp is not None and now - stamp <= STALE
        out = {}
        for name in lanes:
            lane = values.get(name) if fresh else None
            for key in DOWN:
                out[f"lanes.{name}.{key}"] = None if lane is None else lane[key]
        return out

    def stop(self):
        self._stop.set()
        thread = self._thread
        if thread is not None:
            thread.join(2.0)


PLUGIN = LanesPlugin()
