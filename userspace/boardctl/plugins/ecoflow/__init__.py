"""boardctl ecoflow plugin: one EcoFlow power station's charge, discharge and output settings, over EcoFlow's app route.
The station is the one whose serial the config names in plugins.ecoflow.serial: a DELTA 3 1500, or a DELTA 3 Classic,
which has no car_input_current_ma and no solar_charge_priority. With no serial the plugin reads and claims nothing.

The plugin speaks EcoFlow's app API itself, the route the EcoFlow app and ecoflow-mcp use, so it no longer hops through
the NAS: appapi.py signs in with the app account (the board-center vault entry "ecoflow-app", read in-process), reads
the device's quotas over MQTT, and sends each set in ecoflow-mcp's command format with a readback. mqtt.py is the TLS
MQTT client it uses. The source is ecoflow-mcp (Go, src/ecoflow-mcp); each ported rule cites its file and line in
appapi.py. The official open API refuses this model (code 1006). A failed send is never written back: a set is queued and
the device's own confirmation is its readback, with no stored value to compare.

Actuators: max_charge_soc, min_discharge_soc and backup_reserve_soc, which keep min_discharge_soc + 5 <= backup_reserve_soc
<= max_charge_soc; ac_charge_watts; the 0/1 switches ac_output, xboost, car_charger, dc_output and quiet_mode; and
car_input_current_ma.

Derived reading: soc_over_cap, soc_percent minus max_charge_soc, None unless both read. A charge limit lowered below the
charge stops charging but does not drain on wall bypass (live, 2026-12-17), so a policy curve on this reading driving
grid_bypass_disabled drains the pack down to whatever limit the config holds.

STATE MODEL (amended on e6f7639). Every send follows from this model and nothing else. Per aid:
- FREE: no saved entry, not claimed.
- CLAIMED: claimed; a saved entry holds the first prior.
- DUE: released, not yet restored; the saved entry still holds the prior.
Events:
- claim(aid): FREE or DUE becomes CLAIMED. The first prior is kept (an existing entry is never overwritten). Claiming a
  DUE aid cancels its restore.
- write(aid, v): CLAIMED only. Plans with _plan (a claimed partner may move down, an unclaimed one never) and queues the
  plan's sends. Returns at once.
- release(aid): CLAIMED becomes DUE. Returns at once with [aid] while its own key is still unrestored. A prior outside
  its range: the entry is removed, nothing is sent, the aid is FREE, and it is returned.
- The restore pass (_restore): the only place a restore is planned. For each DUE aid in sorted order it plans from the
  saved prior and the current view, as one plan. Partner rule: a restore may move a partner only when that partner is
  DUE; a CLAIMED or FREE partner never moves, and the restoring key yields to it as _plan does. Unthreaded, the pass
  repeats while it still changes the DUE set. Threaded, the retry thread runs it again with backoff (5 s doubling to 300
  s) while any aid is DUE.
- Done: an aid becomes FREE only when no send for it is pending and its own key reads its saved prior, or the pair rule
  bounds that prior by a FREE partner and its own key reads that bound (next bullet). A restore bounded by a CLAIMED
  partner reads the bound, so it stays DUE, and is restored when that partner is released and becomes DUE too.
- Ruling, confirmed by the operator's vote 1796006765545: a restore bounded by a FREE partner finishes at the bound. Nobody will release a FREE partner, so
  waiting would retry forever and keep the entry; the FREE partner's value is the operator's own setting and it wins. The
  aid becomes FREE and its entry goes, and release() reports it restored (an empty list), so the core journals it. A
  restore that finishes on a retry thread pass is reported by restored(): an aid a release returned as not yet restored
  is listed there once it becomes FREE, and the core journals it once per tick.
- Plans are chains. A plan is computed on top of the pending sends of its keys, so it is valid only while they hold. When
  a pending send is replaced by a newer plan's send for its key, or fails, every pair-key send queued after that send and
  not yet run is void, since each was planned on its value (a send of a key outside the pair stands): the planner cuts and plans again, and a failure cuts at once. A
  void send is never sent. The aid stays DUE, or the write is reported at its key's next
  write, and the next pass plans it again from the current view. Why: a later send was planned on the replaced or failed
  value, so sending it could break the pair rule (BACKUP at 78 over a MAX that never moved to 78).
- Send step: a send whose aid was claimed since it was queued is void, as is a send of a write whose aid is no longer
  CLAIMED, a pair move whose moved key is no longer CLAIMED (for a write's move) or DUE (for a restore's move), and every
  send cut by a replacement or a failure. A void send sends nothing. A send that lands updates the cached
  view even when it is void, because the device holds that value now.
- Failures: a write's failure is recorded against its key and reported by that key's next write; a restore's failure
  records nothing. _forget drops the failures recorded for the aid it forgets.
- Restart: an entry in the saved file that no claim holds is DUE. The restore pass restores it once the threads start
  (or on the first pass of an unthreaded plugin). Ruling, confirmed by the operator's vote 1796006765545: a restart restores what the previous run left,
  rather than holding it until someone claims it.
- The core re-asserts every claimed key's last target through write() (core _drive_all, each refresh_s), so a write lost
  to a cut send comes back on the core's next re-assert. This plugin does not replan writes itself.
- stop() reads nothing. It plans from the view it has and waits on the queue, up to RELEASE_WAIT_S. The retry thread does
  the reads: a read shares the AppApi lock with the sets, so a read inside stop() could wait behind a set's reply.

State discipline: every read-modify-write of the saved file, the claims, the DUE set and the queues happens under the
plugin's one lock. The send loop and the retry loop survive any exception: catch, keep the aid DUE, and continue. A loop
thread found dead is restarted by the next call.

Saved priors persist across boots, unlike the other plugins: a DELTA 3 keeps its settings through a reboot, so an entry
is never dropped on a boot. The file is named by the serial: one station's priors are never restored onto another.
"""
import json
import logging
import os
import queue
import re
import threading
import time

from userspace.boardctl.plugin import Actuator, OwnerActive, Plugin, Refused

from userspace.boardctl.plugins.ecoflow.appapi import AppApi, AppApiError, device_readings, vault_credentials

log = logging.getLogger("boardctl.ecoflow")

SERIAL = re.compile(r"[A-Z0-9]{8,32}")  # config.schema.json holds the same pattern
READ_TIMEOUT_S = 10   # the refresh thread: one latestQuotas reply wait per refresh
WRITE_TIMEOUT_S = 15  # a live release measured 4.6 s; a timeout is retried as OwnerActive
POLL_S = 15           # the cloud is slow and rate-limited: one refresh at most this often
STALE_S = 120         # a last good result older than this reads None
RELEASE_RETRY_START_S = 5   # a restore pass runs 5 s after a release, doubling while an aid stays DUE...
RELEASE_RETRY_MAX_S = 300   # ...to at most 300 s, and its entry stays saved until every send lands
SAVED = os.path.join("var", "lib", "boardctl", "ecoflow-saved-{serial}.json")  # StateDirectory: a restart keeps the
# first prior. One file per station, so another station is never given this one's values.
SPEC = {  # setting: (min, max, unit). Ranges checked against ecoflow-mcp's DELTA 3 table (delta3settings.go); each
    # row inherits its Lo/Hi from the RIVER 2 row it copies (riversettings.go) and the numbers here match both.
    "max_charge_soc": (50, 100, "%"),            # riversettings.go:82 (Lo 50, Hi 100), via delta3settings.go:74 upsConfig
    "min_discharge_soc": (0, 30, "%"),           # riversettings.go:89 (Lo 0, Hi 30), via delta3settings.go:74 dsgCfg
    "backup_reserve_soc": (5, 100, "%"),         # riversettings.go:101 (Lo 5, Hi 100), via delta3settings.go:74 watthConfig
    "ac_charge_watts": (200, 1500, "W"),         # delta3settings.go:152 (Lo 200, Hi 1500, steps of 100)
    "ac_output": (0, 1, ""),                     # riversettings.go:115 enabled 0/1 (switch), via delta3settings.go:74 acOutCfg
    "xboost": (0, 1, ""),                        # riversettings.go:125 enabled 0/1 (switch), via delta3settings.go:74 acOutCfg
    "car_charger": (0, 1, ""),                   # riversettings.go:143 enabled 0/1 (switch), via delta3settings.go:74 mpptCar
    "dc_output": (0, 1, ""),                     # riversettings.go:145 enabled 0/1 (switch), via delta3settings.go:74 dcOutCfg
    "quiet_mode": (0, 1, ""),                    # riversettings.go:147 enabled 0/1 (switch), via delta3settings.go:74 quietCfg
    "car_input_current_ma": (4000, 8000, "mA"),  # riversettings.go:151 (Lo 4000, Hi 8000); list gen1settings.go:35 {4000, 6000, 8000}
    "grid_bypass_disabled": (0, 1, ""),          # delta3settings.go:98-100
    "ac_always_on": (0, 1, ""),                  # delta3settings.go:102-104
    "solar_charge_priority": (0, 1, ""),         # delta3settings.go:105-106
    "backup_reserve_enabled": (0, 0, ""),        # delta3settings.go:107-115: off only; on is backup_reserve_soc
    "screen_timeout_seconds": (0, 1800, "s"),    # delta3settings.go:116-122, values in ALLOWED
    "ac_timeout_minutes": (0, 1440, "min"),      # delta3settings.go:123-124, values in ALLOWED
    "car_timeout_minutes": (0, 1440, "min"),     # delta3settings.go:125-126, values in ALLOWED
    "unit_timeout_minutes": (0, 1440, "min"),    # delta3settings.go:127-128, values in ALLOWED
}
CAR_CHOICES = (4000, 6000, 8000)
# allowed values: the screen list from ecoflow-mcp (dp3settings.go:63 screenTimeoutValues). The three timeout lists are
# the device's own option lists: the DELTA 3 1500 definition custom_components/ecoflow_cloud/devices/internal/delta3_1500.py
# at HA ecoflow_cloud tag v1.7.2, lines 326-327 (unit), 334-335 (AC) and 342-343 (car, DC_TIMEOUT_OPTIONS), which use the
# full lists in devices/const.py at the same tag: each 0, 30, 60, 120, 240, 360, 720, 1440. A value outside a list is
# refused here (_coerce) because the device rejects it. ecoflow-mcp's delta3settings.go:82-85 offers only 0, 720 and
# 1440 for the car and unit timeouts, a narrower operator choice; the wider list here is kept as the device's own.
ALLOWED = {"screen_timeout_seconds": (0, 10, 30, 60, 300, 1800),
           "ac_timeout_minutes": (0, 30, 60, 120, 240, 360, 720, 1440),
           "car_timeout_minutes": (0, 30, 60, 120, 240, 360, 720, 1440),
           "unit_timeout_minutes": (0, 30, 60, 120, 240, 360, 720, 1440)}
# stop() runs restore passes for this long at most. Shutdown budget against TimeoutStopSec=20: cpu-freq release 3.72 s
# (124 keys x 3 sleeps x 0.01 s) + xe-b70 restore 5 s and its 1 s reap (RESTORE_TIMEOUT_S, REAP_S) + this 9 s + 0.05 s
# pacing = 18.77 s, plus unbounded sysfs and NVML I/O. A live release measured 4.6 s, so one send fits with room.
RELEASE_WAIT_S = 9
MAX_CHARGE, MIN_DISCHARGE, BACKUP = "max_charge_soc", "min_discharge_soc", "backup_reserve_soc"
PAIR = (MIN_DISCHARGE, BACKUP, MAX_CHARGE)  # the order downs are written in; ups go in reverse
BELOW = {MIN_DISCHARGE: BACKUP, BACKUP: MAX_CHARGE}


def _num(value):
    """A number as a reading: bool becomes 0/1; anything else non-numeric is None."""
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (int, float)):
        return value
    return None


def _over_cap(soc, cap):
    """soc_over_cap: points of charge above the charge limit, so one curve follows the limit wherever it is set.
    None unless both readings are numbers; a lost reading is no reading, never a guess."""
    if soc is None or cap is None:
        return None
    return soc - cap


def _fresh(dev):
    """Online, with device data no older than STALE_S. An offline or stale device reads None for every value."""
    age = _num(dev.get("data_age_seconds"))
    return _num(dev.get("online")) == 1 and age is not None and age <= STALE_S


def _coerce(aid, value):
    """The value the device will be asked for: nearest allowed step, then bounds."""
    if aid == "ac_charge_watts":
        value = (value + 50) // 100 * 100  # nearest 100 W, halves up
    elif aid == "car_input_current_ma":
        value = min(CAR_CHOICES, key=lambda c: (abs(c - value), c))  # nearest allowed, ties to the lower
    if aid in ALLOWED and value not in ALLOWED[aid]:
        raise OwnerActive(f"{aid} {value} is not an allowed value {ALLOWED[aid]}")
    lo, hi, _ = SPEC[aid]
    if not lo <= value <= hi:
        raise OwnerActive(f"{aid} {value} is outside {lo}-{hi}")
    return value


def retry_backoff(delay, due):
    """The next wait between restore passes: 5 s, doubling while an aid stays DUE, capped at 300 s; back to 5 s once
    none is due."""
    if not due:
        return RELEASE_RETRY_START_S
    return min(max(delay * 2, RELEASE_RETRY_START_S), RELEASE_RETRY_MAX_S)


def _within(aid, value):
    """True when the plugin would send value for aid as it is, with no clamp: inside the actuator range and in the
    allowed set where one is."""
    if value is None:
        return False
    lo, hi, _ = SPEC[aid]
    if aid in ALLOWED and value not in ALLOWED[aid]:
        return False
    return lo <= value <= hi


def _limiter(aid, prior, dev):
    """The partner whose reading bounds aid's prior under the pair rule, or None when the prior is reachable."""
    mn, bk, mx = (_num(dev.get(k)) for k in PAIR)
    if None in (mn, bk, mx):
        return None
    if aid == BACKUP:
        if prior > mx:
            return MAX_CHARGE
        if prior < mn + 5:
            return MIN_DISCHARGE
    elif aid == MAX_CHARGE and prior < bk:
        return BACKUP
    elif aid == MIN_DISCHARGE and prior > bk - 5:
        return BACKUP
    return None


def _bound(aid, prior, dev):
    """The value the pair rule leaves aid at for its prior, given the readings in dev."""
    mn, bk, mx = (_num(dev.get(k)) for k in PAIR)
    if aid == BACKUP:
        return min(max(prior, mn + 5), mx)
    if aid == MAX_CHARGE:
        return max(prior, bk)
    return min(prior, bk - 5)


def _is_write(origin):
    """True for a send a write queued: a write of its own key, or a pair move a write queued for its aid."""
    return origin[0] == "write" or (origin[0] == "pair" and origin[2] == "write")


class _Send:
    """One queued set. aid and gen name the claim generation it was queued under: a claim since voids it. origin is
    ("write", key), ("restore", aid) or ("pair", aid, "write" | "restore"). seq orders it among the queued sends; a set
    voided by a cut (see _cut_pending) is never sent. landed is set once the device confirmed the set."""

    __slots__ = ("aid", "gen", "key", "target", "origin", "seq", "landed")

    def __init__(self, aid, gen, key, target, origin, seq):
        self.aid, self.gen, self.key, self.target, self.origin, self.seq = aid, gen, key, target, origin, seq
        self.landed = False


class EcoFlowPlugin(Plugin):
    name = "ecoflow"
    default_enabled = False

    def __init__(self, root="/", credentials=vault_credentials, cloud=None, clock=time.monotonic, threaded=True,
                 serial=None):
        self.root = root
        self._serial = serial  # the station, taken once from the config (enabled)
        self.clock = clock
        self.cloud = cloud if cloud is not None else AppApi(credentials)  # one login: reads and sets share its token
        self._threaded = threaded
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread = None   # the refresh thread
        self._sender = None   # the send thread
        self._retry = None    # the restore passes, while any aid is DUE
        self._dev = None      # the last good device record, every setting's live value merged in
        self._fetched = None  # clock time of the last good refresh
        self._saved = {}
        self._claimed = set()  # the aids this plugin holds: only these partners may be moved by a write
        self._due = set()      # the aids released and not yet restored
        self._gen = {}         # aid -> claim generation: a claim since a send was queued voids it
        self._sends = queue.Queue()  # ("set", token) or ("done", aid), in order
        self._pending = 0      # queued items not yet run
        self._latest = {}      # key -> its newest queued send, until it is run
        self._intent = {}      # key -> the target queued or sent but not yet confirmed
        self._failed = {}      # key -> (target, text, aid) of a write's set that did not land
        self._booted = False   # the saved file has been read: an entry no claim holds is DUE (a restart)
        self._seq = 0          # the count of queued sends
        self._inflight = None  # the token the cloud is applying now: a cut never drops its intent
        self._restored_at_bound = 0  # restores finished at a FREE partner's bound since start (a status reading)
        self._unrestored = set()  # aids a release returned as not yet restored, or a restart found DUE: owed a restored() report
        self._restored = []  # owed aids whose restore finished, in order, until restored() returns them

    def actuators(self):
        return [Actuator(aid, unit, lo, hi, "handback", untargeted="hold", below=BELOW.get(aid, ""))
                for aid, (lo, hi, unit) in SPEC.items()]

    def enabled(self, config):
        """The core asks this first, with the config: the station's serial is taken here, once. A change of it takes
        effect at the next start of boardctl, so a running claim never moves to another station."""
        entry = config.get("plugins", {}).get(self.name)
        serial = entry.get("serial") if isinstance(entry, dict) else None
        if self._serial is None and isinstance(serial, str) and SERIAL.fullmatch(serial):
            self._serial = serial
        return super().enabled(config)

    def _ensure_threads(self):
        self._boot()
        with self._lock:
            if self._due:
                self._ensure_retry()  # a restart's DUE entries are restored once the threads start
        if not self._threaded or self._stop.is_set():
            return
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._loop, name="ecoflow-refresh", daemon=True)
                self._thread.start()
            if self._sender is None or not self._sender.is_alive():
                self._sender = threading.Thread(target=self._send_loop, name="ecoflow-send", daemon=True)
                self._sender.start()

    def _ensure_retry(self):
        """Starts the restore passes' thread while an aid is DUE. Called with the lock held."""
        if self._threaded and (self._retry is None or not self._retry.is_alive()):
            self._retry = threading.Thread(target=self._retry_loop, name="ecoflow-restore", daemon=True)
            self._retry.start()

    def _boot(self):
        """Once per plugin: an entry in the saved file that no claim holds is DUE, so a restart restores it."""
        with self._lock:
            if not self._booted and self._serial is not None:
                self._booted = True
                restart = set(self._load()) - self._claimed
                self._due |= restart
                self._unrestored |= restart  # no release reported these, so the core never saw them restored

    def _loop(self):
        while True:
            try:
                self.refresh()
            except Exception as err:  # a refresh that raises keeps the thread: the next poll reads again
                log.debug("refresh failed, tried again at the next poll error=%s", type(err).__name__)
            if self._stop.wait(POLL_S):
                return

    def _retry_loop(self):
        delay = RELEASE_RETRY_START_S
        while not self._stop.wait(delay):
            try:
                self.retry_releases()
            except Exception as err:
                # the aid stays DUE and the next pass plans it again
                log.debug("release retry failed, tried again at the next pass error=%s", type(err).__name__)
            with self._lock:
                if not self._due:
                    self._retry = None  # cleared under the lock, so a release that follows restarts the thread
                    return
            delay = retry_backoff(delay, True)

    def _send_loop(self):
        while not self._stop.is_set() or not self._sends.empty():
            if not self.send_step():
                self._stop.wait(0.05)

    def stop(self):
        """Runs restore passes until no aid is DUE or RELEASE_WAIT_S passes, then ends the threads. It reads nothing: a
        read shares the AppApi lock with the sets, so the retry thread does the reads. Returns the aids still DUE, so this
        plugin never takes more than RELEASE_WAIT_S from the core's 20 s shutdown."""
        end = time.monotonic() + RELEASE_WAIT_S
        while time.monotonic() < end:
            with self._lock:
                if not self._due:
                    break
            self._restore()  # plans from the view it has; no read
            while time.monotonic() < end:
                with self._lock:
                    if self._pending == 0:
                        break
                time.sleep(0.02)
            time.sleep(0.05)  # a failing pass is paced, not spun
        self._stop.set()
        with self._lock:
            return sorted(self._due)

    def refresh(self):
        """One status read over MQTT. A failure keeps the last good result, which goes stale."""
        if self._serial is None:
            log.debug("no station serial in the config, nothing to read")
            return False
        try:
            online, quotas = self.cloud.read_quotas(self._serial, READ_TIMEOUT_S)
        except (AppApiError, OwnerActive) as err:  # OwnerActive: the vault store is not ours to change (vault_credentials)
            log.debug("readings not refreshed error=%s", type(err).__name__)
            return False
        dev = device_readings(online, quotas)
        with self._lock:
            self._dev = dev
            self._fetched = self.clock()
        return True

    def _cached(self):
        """The last good device record and its age, or (None, age) when it is older than STALE_S."""
        with self._lock:
            dev, fetched = self._dev, self._fetched
        if dev is None:
            return None, None
        age = self.clock() - fetched
        return (dev, age) if age <= STALE_S else (None, age)

    def _fresh_cache(self):
        if self._serial is None:
            raise OwnerActive("no EcoFlow station serial in plugins.ecoflow.serial")
        dev, _ = self._cached()
        if dev is None or not _fresh(dev):
            raise OwnerActive(f"ecoflow device {self._serial} is offline or its data is stale")
        return dev

    def read(self):
        self._ensure_threads()  # started by the first read, so a plugin that is off never polls the server
        dev, age = self._cached()
        out = {"online": 0, "age_s": None if age is None else round(age, 1), "restored_at_bound": self._restored_at_bound}
        if dev is None:
            out.update({aid: None for aid in SPEC})
            out["soc_over_cap"] = None
            return out
        fresh = _fresh(dev)
        out["online"] = 1 if _num(dev.get("online")) == 1 else 0
        for key, value in dev.items():
            if key != "online":
                out[key] = _num(value) if fresh else None
        for aid in SPEC:  # the real value, even outside its range: status shows what the device holds
            out[aid] = _num(dev.get(aid)) if fresh else None
        out["soc_over_cap"] = _over_cap(out.get("soc_percent"), out[MAX_CHARGE])
        return out

    def floor(self, aid, readings):
        if readings.get(f"{self.name}/{aid}") is None:
            return None
        return SPEC[aid][0]

    def prior(self, aid):
        return self._saved.get(aid)

    def claim(self, aid):
        self._boot()
        if not self.cloud.has_login():
            raise OwnerActive("no EcoFlow app login in the board-center vault")
        dev = self._fresh_cache()
        with self._lock:
            saved = self._load()  # a value left by an earlier run is the true prior owner's value: keep it
            if aid not in saved:
                prior = _num(dev.get(aid))
                if prior is None:
                    raise RuntimeError(f"cannot read the current value of {aid}")
                saved[aid] = prior
                self._store(saved)
            self._saved = saved
            if aid not in self._claimed:  # a new claim voids the sends queued under the previous one
                self._gen[aid] = self._gen.get(aid, 0) + 1
            self._claimed.add(aid)
            self._due.discard(aid)  # a claim during a queued restore cancels it
            self._unrestored.discard(aid)  # ...and its restore is no longer owed a report

    def _forget(self, aid):
        """Removes aid's saved entry, its claim and its DUE mark. Called with the lock held."""
        saved = self._load()
        saved.pop(aid, None)
        self._store(saved)
        self._saved = saved
        self._claimed.discard(aid)
        self._due.discard(aid)
        self._failed = {k: v for k, v in self._failed.items() if v[2] != aid}

    def write(self, aid, value):
        """Plan the writes and queue them for the send thread; returns at once."""
        dev = self._fresh_cache()
        with self._lock:
            if aid not in self._claimed:
                raise OwnerActive(f"{aid} is not claimed by boardctl; the write is refused")
            plan = self._plan(aid, _coerce(aid, value), self._claimed, False, dev)
            failed = [(k, self._failed.pop(k)) for k, _ in plan if k in self._failed]
            cut = self._replaced(dev, plan)
            if cut is not None:
                self._cut_from(cut + 1)  # the sends planned on the replaced value are void; the plan is made again
                plan = self._plan(aid, _coerce(aid, value), self._claimed, False, dev)
            todo = [(key, target) for key, target in plan if self._view(dev, key) != target]
            for key, target in todo:
                self._enqueue(aid, key, target, ("write", key) if key == aid else ("pair", aid, "write"))
        self._kick()
        if failed:
            key, (target, text, _) = failed[0]
            raise OwnerActive(f"ecoflow set {key} = {target} failed ({text}); the newer value of {key} is queued")

    def release(self, aid):
        """CLAIMED becomes DUE and the restore pass queues its sends; returns at once with the keys not yet restored."""
        with self._lock:
            saved = self._load()
            if aid not in saved:
                raise RuntimeError(f"no saved value for {aid}")
            if not _within(aid, saved[aid]):
                self._forget(aid)  # the prior can never be restored: its entry and claim go now, and nothing is sent
                return [aid]
            self._claimed.discard(aid)
            self._due.add(aid)
            self._ensure_retry()
        self._restore()  # plans now from the current view; a stale view waits for the retry
        with self._lock:
            if aid not in self._due:
                return []  # only this aid's keys still unrestored
            self._unrestored.add(aid)  # the core is told it is not yet restored, so its finish is owed a restored() report
            return [aid]

    def restored(self):
        """The aids a release returned as not yet restored that have since finished restoring, in order; each is returned
        once, and the list is emptied under the lock."""
        with self._lock:
            out, self._restored = self._restored, []
        return out

    def retry_releases(self):
        """One restore pass, refreshing the device first when its view is stale (one read, as the refresh thread makes).
        Returns how many DUE aids it planned. The retry thread calls this, and so does stop() and a test."""
        self._boot()
        with self._lock:
            if not self._due:
                return 0
        dev, _ = self._cached()
        if dev is None or not _fresh(dev):
            self.refresh()
        return self._restore()

    def _restore(self):
        """The restore pass, the only place a restore is planned. For each DUE aid in sorted order it plans from the saved
        prior and the current view, as one plan, and queues it with a done marker. Unthreaded, the pass repeats while it
        still changes the DUE set, so a plan voided by a later one is planned again in the same call. Threaded, the retry
        thread runs the next pass. Returns how many aids it planned."""
        self._boot()
        planned = 0
        while True:
            try:
                dev = self._fresh_cache()
            except OwnerActive:
                log.debug("no current view, restores wait")
                return planned  # no current view: the DUE aids wait for the next pass
            with self._lock:
                before = set(self._due)
                saved = self._load()
                for aid in sorted(self._due):
                    if not _within(aid, saved.get(aid)):
                        self._forget(aid)  # a prior out of range: the entry goes, nothing is sent
                        continue
                    try:
                        plan = self._plan(aid, _coerce(aid, saved[aid]), self._due, True, dev)
                    except (RuntimeError, OwnerActive) as err:
                        log.debug("no restore plan yet actuator=%s error=%s", aid, type(err).__name__)
                        continue  # no reading to plan from yet: the next pass plans it
                    cut = self._replaced(dev, plan)
                    if cut is not None:
                        self._cut_from(cut + 1)
                        plan = self._plan(aid, _coerce(aid, saved[aid]), self._due, True, dev)
                    todo = [(k, v) for k, v in plan if self._view(dev, k) != v]
                    for k, v in todo:
                        self._enqueue(aid, k, v, ("restore", aid) if k == aid else ("pair", aid, "restore"))
                    self._put(("done", aid))
                    planned += 1
            self._kick()
            with self._lock:
                if self._threaded or not self._due or self._due == before:
                    return planned

    def _done(self, aid):
        """A restore's done marker: the aid is FREE when no send for it is pending and its own key reads its saved prior,
        or when a FREE partner bounds the prior and the own key reads that bound (the ruling in the docstring)."""
        with self._lock:
            if aid not in self._due or aid in self._latest:
                return
            dev = self._dev or {}
            reads, prior = _num(dev.get(aid)), self._load().get(aid)
            limiter = _limiter(aid, prior, dev) if aid in PAIR and prior is not None else None
            at_bound = limiter is not None and self._state(limiter) == "FREE" and reads == _bound(aid, prior, dev)
            if reads == prior or at_bound:
                if reads != prior:
                    self._restored_at_bound += 1  # finished at a FREE partner's bound: counted, whichever pass finished it
                self._forget(aid)
                if aid in self._unrestored:  # the release reported it not yet restored: its finish is reported once
                    self._restored.append(aid)  # not discarded here: only claim() ends an owed report, before any new release

    def _state(self, key):
        return "CLAIMED" if key in self._claimed else "DUE" if key in self._due else "FREE"

    def _view(self, dev, key):
        """The value a key will hold: its newest queued or sent target, else the last confirmed reading."""
        with self._lock:
            if key in self._intent:
                return self._intent[key]
        return _num(dev.get(key))

    def _enqueue(self, aid, key, target, origin):
        with self._lock:
            self._seq += 1
            token = _Send(aid, self._gen.get(aid, 0), key, target, origin, self._seq)
            self._latest[key] = token
            self._intent[key] = target
            self._put(("set", token))
        return token

    def _cut_from(self, seq):
        """Voids every pending send of a pair key queued at or after seq, and drops its intent: each was planned on a pair
        value that has just changed. A send of a key outside the pair was not planned on it and stands, as does a send in
        flight. Called with the lock held."""
        for key in list(self._latest):
            if key in PAIR and self._latest[key].seq >= seq and self._latest[key] is not self._inflight:
                del self._latest[key]
                self._intent.pop(key, None)

    def _replaced(self, dev, plan):
        """The oldest pending send that a plan would replace with a new value, or None."""
        seqs = [self._latest[k].seq for k, t in plan if k in self._latest and self._view(dev, k) != t]
        return min(seqs) if seqs else None

    def _put(self, item):
        with self._lock:
            self._pending += 1
        self._sends.put(item)

    def _kick(self):
        if self._threaded:
            self._ensure_threads()
        else:
            self._drain()

    def _drain(self):
        """Send everything queued, in order, on the calling thread: the mode without threads, which the tests use."""
        while self.send_step():
            pass

    def send_step(self):
        """Runs one queued item; False when none is queued. The send thread calls this in a loop, and a test or the fuzz
        calls it by hand. A failure keeps the aid DUE and the loop goes on."""
        try:
            item = self._sends.get_nowait()
        except queue.Empty:
            log.debug("send queue is empty")
            return False
        try:
            self._run(item)
        except Exception as err:
            # the aid stays DUE; the next pass plans it again
            log.debug("send failed, planned again at the next pass error=%s", type(err).__name__)
        finally:
            with self._lock:
                self._pending -= 1
        return True

    def _run(self, item):
        if item[0] == "done":
            self._done(item[1])
            return
        token = item[1]
        with self._lock:
            if self._latest.get(token.key) is not token:
                return  # a later send of this key replaced it before it was sent
            voided = self._gen.get(token.aid, 0) != token.gen  # a claim since it was queued voids it
            moved = token.origin[0] != "pair" or token.key in (self._claimed if token.origin[2] == "write" else self._due)
            if voided or not moved or (_is_write(token.origin) and token.aid not in self._claimed):
                del self._latest[token.key]
                self._intent.pop(token.key, None)
                self._cut_from(token.seq + 1)  # a void send was a premise of every send queued after it
                return
        self._inflight = token
        try:
            result = self.cloud.set_setting(self._serial, token.key, token.target, WRITE_TIMEOUT_S)
            if result.get("confirmed") is not True:
                raise AppApiError("the device did not confirm the value")
        except Exception as exc:
            log.debug("setting not sent or not confirmed error=%s", type(exc).__name__)
            with self._lock:
                self._inflight = None
                self._cut_from(token.seq + 1)  # a failed send voids every send planned on top of it
                if self._latest.get(token.key) is token:
                    del self._latest[token.key]
                    self._intent.pop(token.key, None)
                    if token.origin[0] == "write" and self._gen.get(token.aid, 0) == token.gen:
                        self._failed[token.key] = (token.target, str(exc), token.aid)
            return
        with self._lock:
            self._inflight = None
            token.landed = True
            if self._latest.get(token.key) is token:
                del self._latest[token.key]
                self._intent.pop(token.key, None)
                self._failed.pop(token.key, None)  # a confirmed send supersedes an earlier failure of its key
            if self._dev is not None:  # the device holds the value now, whether or not the send was void
                self._dev[token.key] = token.target

    def _plan(self, aid, value, movers, releasing, dev):
        """The (setting, value) writes for one request, in an order that keeps the pair consistent: downs first in
        PAIR order, then ups in reverse. A write never raises a partner. A partner moves only when it is in movers: the
        claimed partners for a write, the DUE partners for a restore. An unmoved partner is never changed, and the
        requested key yields to it."""
        if aid not in PAIR:
            return [(aid, value)]
        cur = {k: self._view(dev, k) for k in PAIR}
        if any(v is None for v in cur.values()):
            raise RuntimeError("no current reading of the discharge, reserve and charge limits")
        new = dict(cur)
        new[aid] = value

        def movable(key, up):
            return key != aid and key in movers and (releasing or not up)

        for _ in range(3):
            if new[MIN_DISCHARGE] + 5 > new[BACKUP]:
                if movable(BACKUP, up=True):
                    new[BACKUP] = new[MIN_DISCHARGE] + 5
                elif movable(MIN_DISCHARGE, up=False) or aid == MIN_DISCHARGE:
                    new[MIN_DISCHARGE] = new[BACKUP] - 5
                elif aid == BACKUP:
                    new[BACKUP] = new[MIN_DISCHARGE] + 5  # the requested reserve yields to the discharge limit
                else:
                    raise Refused("the device breaks the pair rule and no partner may move: the request waits")
            if new[BACKUP] > new[MAX_CHARGE]:
                if movable(MAX_CHARGE, up=True):
                    new[MAX_CHARGE] = new[BACKUP]
                elif movable(BACKUP, up=False) or aid == BACKUP:
                    new[BACKUP] = new[MAX_CHARGE]
                elif aid == MAX_CHARGE:
                    new[MAX_CHARGE] = new[BACKUP]  # the requested charge limit yields to the reserve
                else:
                    raise Refused("the device breaks the pair rule and no partner may move: the request waits")
        if not new[MIN_DISCHARGE] + 5 <= new[BACKUP] <= new[MAX_CHARGE]:
            # no order of moves fits the current values and claims: state-blocked, a later read or claim can clear it
            raise Refused("no order of writes keeps min discharge + 5 <= backup reserve <= max charge")
        keys = [k for k in PAIR if k == aid or new[k] != cur[k]]
        downs = [k for k in PAIR if k in keys and new[k] < cur[k]]
        ups = [k for k in reversed(PAIR) if k in keys and new[k] >= cur[k]]
        return [(k, new[k]) for k in downs + ups]

    def _path(self):
        return os.path.join(self.root, SAVED.format(serial=self._serial))

    def _load(self):
        try:
            with open(self._path()) as f:
                return json.load(f)
        except FileNotFoundError:
            log.debug("no saved priors")
            return {}

    def _store(self, saved):
        path = self._path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(saved, f, sort_keys=True)
        os.replace(tmp, path)


PLUGIN = EcoFlowPlugin()
