"""boardctl lanes plugin: read-only health and load of the local LLM lanes (llama.cpp servers).

Read-only, no actuator. config["plugins"]["lanes"]["lanes"] maps a lane name to a spec: an int port (127.0.0.1, no
key) or {"host": "localhost" or an IPv4 address in 127.0.0.0/8 or 172.16.0.0/12, "port": 1..65535, "auth_file": optional
absolute path}. Any other host, such as a LAN or public address, gives no lanes. A lane with an auth file is polled only
while its host is loopback, or the most specific /proc/net/route route containing the host has no gateway and its
interface is a Docker bridge (docker0 or br-<12 hex>); else it reads up 0 and the key is not sent, so a tunnel or NIC
route in 172.16.0.0/12 never carries it. Policy rules (ip rule) are not
read, so that claim covers the main routing table only. An auth file's first line is sent as a bearer key on each GET,
re-read every poll.
A daemon thread polls each lane's /slots and /metrics; read() returns the last poll and never does network itself.
A failed lane, or a missing or empty auth file, reads up 0 with every other value None, and so does a /slots that
is not a JSON list or a metric that is not a number; a value older than 3 periods reads None; a malformed config
gives no lanes.
"""
import ipaddress
import json
import logging
import math
import os
import re
import socket
import struct
import threading
import time
import urllib.request

from userspace.boardctl.plugin import Plugin

log = logging.getLogger("boardctl.lanes")

PERIOD = 5.0
STALE = 3 * PERIOD
TIMEOUT = 1.0
MAX_BODY = 1 << 20
MAX_KEY = 4096
ROUTES = "/proc/net/route"  # the kernel's IPv4 routing table: a keyed lane must sit on a Docker bridge route
DOWN = {"up": 0, "slots_total": None, "slots_busy": None, "tokens_per_s": None, "requests_processing": None}
SPEC_KEYS = {"host", "port", "auth_file"}


# Helpers are copied from the other plugins, not shared: each plugin must turn off alone.
class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A 30x raises instead of being followed, so the bearer key never travels to a second host."""

    def redirect_request(self, *args):
        return None


# ProxyHandler({}) stops build_opener adding an env-reading proxy handler, so the bearer key never goes to a proxy.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)


def http_get(url, headers=None):
    req = urllib.request.Request(url, headers=dict(headers or {}))
    log.debug("lane call")
    with _OPENER.open(req, timeout=TIMEOUT) as resp:
        return resp.read(MAX_BODY).decode("utf-8", "replace")


def _metric(text, name):
    m = re.search(r"^" + re.escape(name) + r"(?:\{[^}]*\})?[ \t]+(\S+)", text, re.M)
    if m is None:
        return None
    value = float(m.group(1))
    return value if math.isfinite(value) else None  # NaN and inf are not JSON; the status must stay serializable


def _read_key(path):
    try:
        with open(path, "rb") as f:
            raw = f.read(MAX_KEY)
    except OSError as err:
        log.debug("key file not read error=%s", type(err).__name__)
        return None
    return raw.decode("utf-8", "replace").split("\n", 1)[0].strip() or None


_LAN_NET = ipaddress.ip_network("172.16.0.0/12")  # the Docker private range the live lanes sit in
_BRIDGE = re.compile(r"docker0|br-[0-9a-f]{12}")  # Docker's default bridge and its user-defined network bridges


def _on_link(host):
    """True when host is loopback, or the most specific route in ROUTES containing host has no gateway and its
    interface is a Docker bridge (docker0 or br-<12 hex>), never a tunnel or a NIC. The default route is compared too;
    ties go to the lowest metric. Only the main table is read, not policy rules (ip rule). An unreadable table is
    False: fail closed."""
    if host == "localhost":
        return True
    addr = ipaddress.IPv4Address(host)
    if addr.is_loopback:
        return True
    try:
        with open(ROUTES) as f:
            rows = f.read().splitlines()[1:]
    except OSError as err:
        log.debug("route table not read error=%s", type(err).__name__)
        return False
    best = None
    for row in rows:
        cols = row.split()
        if len(cols) < 8:
            continue
        try:
            dest = socket.inet_ntoa(struct.pack("<I", int(cols[1], 16)))
            mask = socket.inet_ntoa(struct.pack("<I", int(cols[7], 16)))
            net = ipaddress.IPv4Network(f"{dest}/{mask}", strict=False)
            metric = int(cols[6])
        except (ValueError, struct.error) as err:
            log.debug("route line not parsed error=%s", type(err).__name__)
            continue
        if addr not in net:
            continue
        rank = (net.prefixlen, -metric)
        if best is None or rank > best[0]:
            best = (rank, cols[2], cols[0])
    return best is not None and best[1] == "00000000" and _BRIDGE.fullmatch(best[2]) is not None


def _is_host(host):
    if host == "localhost":
        return True
    try:
        addr = ipaddress.IPv4Address(host)
    except ValueError:
        log.debug("host is not an IPv4 address")
        return False
    return addr.is_loopback or addr in _LAN_NET


def _spec_from(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return ("127.0.0.1", value, None) if 1 <= value <= 65535 else None
    if not isinstance(value, dict) or not set(value) <= SPEC_KEYS or not {"host", "port"} <= set(value):
        return None
    host, port, auth_file = value["host"], value["port"], value.get("auth_file")
    if not isinstance(host, str) or not _is_host(host):
        return None
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        return None
    if auth_file is not None and (not isinstance(auth_file, str) or not os.path.isabs(auth_file)):
        return None
    return (host, port, auth_file)


def _lanes_from(value):
    """The lane map from a config value: a dict of name to lane spec. Anything malformed gives no lanes."""
    if not isinstance(value, dict):
        return {}
    lanes = {}
    for name, spec in value.items():
        if not isinstance(name, str) or not name:
            return {}
        parsed = _spec_from(spec)
        if parsed is None:
            return {}
        lanes[name] = parsed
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

    def _lane_values(self, spec):
        host, port, auth_file = spec
        headers = {}
        if auth_file is not None:
            if not _on_link(host):
                return dict(DOWN)  # the key is never sent through a router, even inside 172.16.0.0/12
            key = _read_key(auth_file)
            if key is None:
                return dict(DOWN)
            headers["Authorization"] = f"Bearer {key}"
        base = f"http://{host}:{port}"
        slots = json.loads(self._getter(base + "/slots", headers))
        metrics = self._getter(base + "/metrics", headers)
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
        for name, spec in lanes.items():
            try:
                values[name] = self._lane_values(spec)
            except Exception as err:
                log.debug("lane poll failed lane=%s error=%s", name, type(err).__name__)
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
