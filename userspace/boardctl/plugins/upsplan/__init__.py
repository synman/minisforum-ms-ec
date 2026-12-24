"""boardctl upsplan plugin: says when the UPS battery should be full, for a storm or a monthly calibration charge.

Read-only, no actuator. Its one job is the reading want_full (0 or 1), which a policy curve turns into a charge limit,
for example "ecoflow/max_charge_soc": {"input": "upsplan/want_full", "points": [[0, 60], [1, 100]]}. The idle and full
limits live in that curve, so the config holds every number. The plugin names no other plugin and reads none.

Settings, config["plugins"]["upsplan"] (schema in config.schema.json beside this file):
- point: "lat,lon" of the home. Not set: no storm check, storm reads 0 and feed_age_s reads None.
- events: NWS alert event names that count as a storm, matched case-insensitively.
- exit_hold_h: hours storm stays 1 after the last poll that listed a matching alert.
- poll_s: seconds between polls of api.weather.gov.
- calibrate_every_days: days between calibration charges; 0 turns calibration off.
- calibrate_hours: hours each calibration charge lasts.
- calibrate_start_hour: local hour (0-23) a due calibration may start; None lets it start at once.

STATE MODEL. want_full = storm or calibrating.
Storm, from last_seen (wall time of the last poll that listed a matching alert, saved across restarts):
| point set | poll result        | storm                                   |
|-----------|--------------------|-----------------------------------------|
| no        | any                | 0                                       |
| yes       | match              | 1; last_seen = now                      |
| yes       | no match or failed | 1 while now - last_seen < exit_hold_h   |
|           |                    | h, else 0                               |
A failed poll never sets last_seen, so a dead feed ends a storm after the hold and never starts one.
Calibration, from last_start (wall time the last calibration started, saved across restarts):
| last_start | now - last_start              | local hour            | calibrating                          |
|------------|-------------------------------|-----------------------|--------------------------------------|
| none       | any                           | any                   | 0; last_start = now - calibrate_hours|
|            |                               |                       | h (a window that just ended: no      |
|            |                               |                       | charge at install, the first is one  |
|            |                               |                       | period later)                        |
| set        | < calibrate_hours h           | any                   | 1                                    |
| set        | >= calibrate_every_days d     | start hour, or None   | 1; last_start = now                  |
| set        | otherwise                     | any                   | 0                                    |
calibrate_every_days 0 reads calibrating 0 and starts nothing. A window always ends after calibrate_hours, whatever
the battery reads, so the reading can never stick at 1.
"""
import json
import logging
import math
import os
import re
import threading
import time
import urllib.request

from userspace.boardctl.plugin import Plugin

log = logging.getLogger("boardctl.upsplan")

SAVED = os.path.join("var", "lib", "boardctl", "upsplan.json")  # StateDirectory: a restart keeps both clocks
URL = "https://api.weather.gov/alerts/active?point={point}"
USER_AGENT = "boardctl-upsplan (home UPS battery planner)"  # NWS asks every client to send a User-Agent
TIMEOUT_S = 10.0
MAX_BODY = 4 << 20
POINT = re.compile(r"^\s*(-?\d{1,2}(?:\.\d+)?)\s*,\s*(-?\d{1,3}(?:\.\d+)?)\s*$")
DEFAULTS = {
    "point": None,
    "events": ["Tornado Warning", "Tornado Watch", "Severe Thunderstorm Warning", "Severe Thunderstorm Watch",
               "Winter Storm Warning", "Ice Storm Warning", "Blizzard Warning", "High Wind Warning",
               "Hurricane Warning", "Hurricane Watch", "Tropical Storm Warning", "Tropical Storm Watch"],
    "exit_hold_h": 12,
    "poll_s": 300,
    "calibrate_every_days": 30,
    "calibrate_hours": 6,
    "calibrate_start_hour": 2,
}


# Helpers are copied from the other plugins, not shared: each plugin must turn off alone.
class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def http_get(url):
    """GET url with the NWS headers; no redirect and no proxy from the environment; the body is capped."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/geo+json"})
    log.debug("weather call")  # the url holds the location, so it is never logged
    with opener.open(req, timeout=TIMEOUT_S) as resp:
        return resp.read(MAX_BODY + 1)[:MAX_BODY].decode("utf-8")


def _point(value):
    """'lat,lon' normalised to NWS's form, or None for anything else."""
    if not isinstance(value, str):
        return None
    m = POINT.match(value)
    if not m:
        return None
    lat, lon = float(m.group(1)), float(m.group(2))
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return None
    return f"{lat:.4f},{lon:.4f}"


def _num(value, lo, hi, default):
    ok = isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and lo <= value <= hi
    return value if ok else default


def settings_from(entry):
    """The plugin's settings from its config entry; a missing or bad field takes its default."""
    entry = entry if isinstance(entry, dict) else {}
    events = entry.get("events", DEFAULTS["events"])
    if not (isinstance(events, list) and all(isinstance(e, str) for e in events)):
        events = DEFAULTS["events"]
    hour = entry.get("calibrate_start_hour", DEFAULTS["calibrate_start_hour"])
    if hour is not None:
        hour = _num(hour, 0, 23, DEFAULTS["calibrate_start_hour"])
        hour = int(hour) if hour == int(hour) else DEFAULTS["calibrate_start_hour"]
    return {
        "point": _point(entry.get("point")),
        "events": {e.strip().lower() for e in events},
        "exit_hold_h": _num(entry.get("exit_hold_h", DEFAULTS["exit_hold_h"]), 0, 168, DEFAULTS["exit_hold_h"]),
        "poll_s": _num(entry.get("poll_s", DEFAULTS["poll_s"]), 60, 3600, DEFAULTS["poll_s"]),
        "calibrate_every_days": _num(entry.get("calibrate_every_days", DEFAULTS["calibrate_every_days"]), 0, 365,
                                     DEFAULTS["calibrate_every_days"]),
        "calibrate_hours": _num(entry.get("calibrate_hours", DEFAULTS["calibrate_hours"]), 0.5, 48,
                                DEFAULTS["calibrate_hours"]),
        "calibrate_start_hour": hour,
    }


def matches(body, events):
    """True when the NWS reply lists an active alert whose event is in events. Raises on a reply that is not the
    GeoJSON shape, so a broken reply counts as a failed poll, never as an all-clear."""
    doc = json.loads(body)
    features = doc.get("features") if isinstance(doc, dict) else None
    if not isinstance(features, list):
        raise ValueError("reply has no features list")
    for feature in features:
        props = feature.get("properties") if isinstance(feature, dict) else None
        event = props.get("event") if isinstance(props, dict) else None
        if isinstance(event, str) and event.strip().lower() in events:
            return True
    return False


class UpsPlanPlugin(Plugin):
    name = "upsplan"
    default_enabled = False

    def __init__(self, root="/", wall=time.time, clock=time.monotonic, getter=http_get, local_hour=None,
                 threaded=True):
        self.root = root
        self.wall = wall
        self.clock = clock
        self._getter = getter
        self._local_hour = local_hour or (lambda t: time.localtime(t).tm_hour)
        self._threaded = threaded
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        self._settings = settings_from(None)
        self._state = None  # {"last_seen": float | None, "last_start": float | None}, loaded on first use
        self._polled = None  # monotonic time of the last successful poll

    # ----- config --------------------------------------------------------

    def enabled(self, config):
        plugin_cfg = config.get("plugins", {}) if isinstance(config, dict) else {}
        entry = plugin_cfg.get(self.name) if isinstance(plugin_cfg, dict) else None
        with self._lock:
            self._settings = settings_from(entry)
        return super().enabled(config)

    # ----- saved clocks --------------------------------------------------

    def _path(self):
        return os.path.join(self.root, SAVED)

    def _load(self):
        if self._state is not None:
            return self._state
        state = {"last_seen": None, "last_start": None}
        try:
            with open(self._path(), encoding="utf-8") as handle:
                data = json.load(handle)
            for key in state:
                value = data.get(key) if isinstance(data, dict) else None
                if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
                    state[key] = float(value)
        except (OSError, ValueError) as err:
            # no file or a bad one: both clocks start unknown, which never starts a charge
            log.debug("no saved clocks, both start unknown error=%s", type(err).__name__)
        self._state = state
        return state

    def _save(self):
        path = self._path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(self._state, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)

    # ----- the two clocks ------------------------------------------------

    def _storm(self, now, settings, state):
        if settings["point"] is None or state["last_seen"] is None:
            return 0
        return 1 if now - state["last_seen"] < settings["exit_hold_h"] * 3600 else 0

    def _calibrating(self, now, settings, state):
        every = settings["calibrate_every_days"]
        if every == 0:
            return 0
        if state["last_start"] is None:
            # Seed the clock as a window that has just ended, so the first
            # calibration comes one interval after install, never at install.
            state["last_start"] = now - settings["calibrate_hours"] * 3600
            self._save()
            return 0
        since = now - state["last_start"]
        if since < settings["calibrate_hours"] * 3600:
            return 1
        hour = settings["calibrate_start_hour"]
        if since >= every * 86400 and (hour is None or self._local_hour(now) == hour):
            state["last_start"] = now
            self._save()
            return 1
        return 0

    # ----- the poll ------------------------------------------------------

    def poll_once(self):
        """One NWS poll. A match saves last_seen; a miss or a failure changes nothing."""
        with self._lock:
            settings = dict(self._settings)
        if settings["point"] is None:
            return
        try:
            hit = matches(self._getter(URL.format(point=settings["point"])), settings["events"])
        except Exception as err:
            log.debug("weather poll failed error=%s", type(err).__name__)
            return  # a failed poll never moves a clock; feed_age_s shows it
        with self._lock:
            self._polled = self.clock()
            if hit:
                self._load()["last_seen"] = self.wall()
                self._save()

    def _run(self):
        while True:
            self.poll_once()
            with self._lock:
                wait = self._settings["poll_s"]
            if self._stop.wait(wait):
                return

    def _ensure_thread(self):
        with self._lock:
            if self._threaded and self._thread is None and not self._stop.is_set():
                self._thread = threading.Thread(target=self._run, name="upsplan-poll", daemon=True)
                self._thread.start()

    # ----- plugin --------------------------------------------------------

    def read(self):
        self._ensure_thread()
        now = self.wall()
        with self._lock:
            settings = dict(self._settings)
            state = self._load()
            storm = self._storm(now, settings, state)
            calibrating = self._calibrating(now, settings, state)
            polled = self._polled
            last_start = state["last_start"]
        every = settings["calibrate_every_days"]
        next_h = None
        if every and last_start is not None:
            next_h = round(max(0.0, (last_start + every * 86400 - now) / 3600), 1)
        return {
            "want_full": 1 if storm or calibrating else 0,
            "storm": storm,
            "calibrating": calibrating,
            "feed_age_s": None if settings["point"] is None or polled is None else round(self.clock() - polled, 1),
            "next_calibration_h": next_h,
        }

    def stop(self):
        self._stop.set()
        thread = self._thread
        if thread is not None:
            thread.join(2.0)


PLUGIN = UpsPlanPlugin()
