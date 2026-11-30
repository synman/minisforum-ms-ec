"""boardctl ecoflow plugin: the DELTA 3 1500 power station's charge, discharge and output settings, over EcoFlow's app route.

The plugin speaks EcoFlow's app API itself, the route the EcoFlow app and ecoflow-mcp use, so it no longer hops through
the NAS: appapi.py signs in with the app account (the board-center vault entry "ecoflow-app", read in-process), reads
the device's quotas over MQTT, and sends each set in ecoflow-mcp's command format with a readback. mqtt.py is the TLS
MQTT client it uses. The source is ecoflow-mcp (Go, src/ecoflow-mcp); each ported rule cites its file and line in
appapi.py. The official open API refuses this model (code 1006).

Actuators: max_charge_soc, min_discharge_soc and backup_reserve_soc, which keep min_discharge_soc + 5 <= backup_reserve_soc
<= max_charge_soc; ac_charge_watts; the 0/1 switches ac_output, xboost, car_charger, dc_output and quiet_mode; and
car_input_current_ma. The AC output switch is floored on: ac_output never sends 0, because its AC sockets power the
MS-02 Ultra.

Threading: a daemon thread refreshes the device every POLL_S seconds with a READ_TIMEOUT_S reply wait, and a second
daemon thread sends the set calls. read() only returns the last good result and makes no call; it goes None after
STALE_S. write and release plan their set calls, queue them for the send thread and return at once; each set has a
WRITE_TIMEOUT_S reply wait. A failed or timed-out set leaves its key unconfirmed: the next write of that key raises
OwnerActive naming the failure and queues the set again. An unreachable or offline device is OwnerActive, never a fault.

Saved priors persist across boots, unlike the other plugins: the DELTA 3 keeps its settings through a reboot, so an
entry is never dropped on a boot.
"""
import json
import os
import queue
import threading
import time

from userspace.boardctl.plugin import Actuator, OwnerActive, Plugin

from userspace.boardctl.plugins.ecoflow.appapi import AppApi, AppApiError, device_readings, vault_credentials

SN = "D361ZAH59GCE1104"
READ_TIMEOUT_S = 10   # the refresh thread: one latestQuotas reply wait per refresh
WRITE_TIMEOUT_S = 15  # a live release measured 4.6 s; a timeout is retried as OwnerActive
POLL_S = 15           # the cloud is slow and rate-limited: one refresh at most this often
STALE_S = 120         # a last good result older than this reads None
RELEASE_RETRY_START_S = 5   # a failed release send is queued again after 5 s, doubling while it stays due...
RELEASE_RETRY_MAX_S = 300   # ...to at most 300 s, and its entry stays saved until every send lands
SAVED = os.path.join("var", "lib", "boardctl", "ecoflow-saved.json")  # StateDirectory: a restart keeps the first prior
SPEC = {  # setting: (min, max, unit)
    "max_charge_soc": (50, 100, "%"),
    "min_discharge_soc": (0, 30, "%"),
    "backup_reserve_soc": (5, 100, "%"),
    "ac_charge_watts": (200, 1500, "W"),
    "ac_output": (1, 1, ""),
    "xboost": (0, 1, ""),
    "car_charger": (0, 1, ""),
    "dc_output": (0, 1, ""),
    "quiet_mode": (0, 1, ""),
    "car_input_current_ma": (4000, 8000, "mA"),
    "grid_bypass_disabled": (0, 0, ""),          # delta3settings.go:98-100: 1 drains the battery, so the range is 0..0
    "ac_always_on": (1, 1, ""),                  # delta3settings.go:102-104: 0 would cut the AC sockets, so 1..1
    "solar_charge_priority": (0, 1, ""),         # delta3settings.go:105-106
    "backup_reserve_enabled": (0, 0, ""),        # delta3settings.go:107-115: off only; on is backup_reserve_soc
    "screen_timeout_seconds": (0, 1800, "s"),    # delta3settings.go:116-122, values in ALLOWED
    "ac_timeout_minutes": (0, 0, "min"),         # delta3settings.go:123-124: only never, see POWER_SAFE
    "car_timeout_minutes": (0, 1440, "min"),     # delta3settings.go:125-126, values in ALLOWED
    "unit_timeout_minutes": (0, 0, "min"),       # delta3settings.go:127-128: only never, see POWER_SAFE
}
CAR_CHOICES = (4000, 6000, 8000)
# allowed values from ecoflow-mcp: screen (dp3settings.go:63 screenTimeoutValues), car (dp3settings.go:70 acTimeoutValues
# minus the values below 720, delta3settings.go:82 d3CarTimeoutValues)
ALLOWED = {"screen_timeout_seconds": (0, 10, 30, 60, 300, 1800), "car_timeout_minutes": (0, 720, 1440)}
# the AC sockets power the Ultra: these are floored on (the value is raised to the floor, never lowered below it)
FLOOR = {"ac_output": 1, "ac_always_on": 1}
# a timeout that is not never switches the AC sockets (or the whole unit) off: only 0 is allowed
# the second guard for the power-cut values: the actuator's own range (SPEC) makes the core clamp to these, and this
# refuses any other value that reaches the plugin (OwnerActive, never a fault). Two mechanisms hold it on purpose.
POWER_SAFE = {"grid_bypass_disabled": 0, "ac_timeout_minutes": 0, "unit_timeout_minutes": 0,
              "ac_always_on": 1, "ac_output": 1}
RELEASE_WAIT_S = 15  # release waits this long for its queue to drain; the core's shutdown allows 20 s after SIGTERM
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


def _fresh(dev):
    """Online, with device data no older than STALE_S. An offline or stale device reads None for every value."""
    age = _num(dev.get("data_age_seconds"))
    return _num(dev.get("online")) == 1 and age is not None and age <= STALE_S


def _coerce(aid, value):
    """The value the device will be asked for: nearest allowed step, AC output held at 1 or more, then bounds."""
    if aid == "ac_charge_watts":
        value = (value + 50) // 100 * 100  # nearest 100 W, halves up
    elif aid == "car_input_current_ma":
        value = min(CAR_CHOICES, key=lambda c: (abs(c - value), c))  # nearest allowed, ties to the lower
    elif aid in FLOOR:
        value = max(value, FLOOR[aid])  # never below the floor: the AC sockets power the Ultra
    if aid in POWER_SAFE and value != POWER_SAFE[aid]:
        raise OwnerActive(f"{aid} {value} would cut the MS-02 Ultra's power, which the AC sockets feed; only {POWER_SAFE[aid]} is allowed")
    if aid in ALLOWED and value not in ALLOWED[aid]:
        raise OwnerActive(f"{aid} {value} is not an allowed value {ALLOWED[aid]}")
    lo, hi, _ = SPEC[aid]
    if not lo <= value <= hi:
        raise OwnerActive(f"{aid} {value} is outside {lo}-{hi}")
    return value


def retry_backoff(delay, due):
    """The next wait between release retries: 5 s, doubling while sends stay due, capped at 300 s; back to 5 s once none
    is due."""
    if not due:
        return RELEASE_RETRY_START_S
    return min(max(delay * 2, RELEASE_RETRY_START_S), RELEASE_RETRY_MAX_S)


def _within(aid, value):
    """True when the plugin would send value for aid as it is, with no clamp: inside the actuator range, the
    power-safe value where one is set, and in the allowed set where one is. This is the second of the two guards;
    the first is the actuator range the core clamps to."""
    if value is None:
        return False
    lo, hi, _ = SPEC[aid]
    if aid in POWER_SAFE and value != POWER_SAFE[aid]:
        return False
    if aid in ALLOWED and value not in ALLOWED[aid]:
        return False
    return lo <= value <= hi


class _Send:
    """The token of one queued send. origin is (aid, generation) for a release's send, None for a write's."""

    __slots__ = ("origin",)

    def __init__(self, origin=None):
        self.origin = origin


class EcoFlowPlugin(Plugin):
    name = "ecoflow"
    default_enabled = False

    def __init__(self, root="/", credentials=vault_credentials, cloud=None, clock=time.monotonic, threaded=True):
        self.root = root
        self.clock = clock
        self.cloud = cloud if cloud is not None else AppApi(credentials)  # one login: reads and sets share its token
        self._threaded = threaded
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread = None
        self._dev = None      # the last good device record, every setting's live value merged in
        self._fetched = None  # clock time of the last good refresh
        self._saved = {}
        self._claimed = set()  # the keys this plugin holds: only these partners may be moved
        self._sends = queue.Queue()  # ("set", key, target, token) or ("done", aid, keys), in order
        self._latest = {}  # key -> the token of its newest queued set; an older one is dropped unsent
        self._intent = {}  # key -> the target queued or sent but not yet confirmed
        self._failed = {}  # key -> (target, failure, origin) of a set that did not land; origin is (aid, generation) for a release
        self._drains = []  # the done events of queued releases: stop() waits for them, once, under one deadline
        self._release_due = set()  # aids whose release's sends failed: planned again from current state until they land
        self._retry = None      # the thread that queues those again, with backoff
        self._release_gen = {}  # aid -> generation: a claim starts a new one, voiding the older release's sends

    def actuators(self):
        return [Actuator(aid, unit, lo, hi, "handback", untargeted="hold", below=BELOW.get(aid, ""))
                for aid, (lo, hi, unit) in SPEC.items()]

    def _ensure_thread(self):
        if not self._threaded:
            return
        with self._lock:
            if self._thread is None:
                self._thread = threading.Thread(target=self._loop, name="ecoflow-refresh", daemon=True)
                self._thread.start()
                self._sender = threading.Thread(target=self._send_loop, name="ecoflow-send", daemon=True)
                self._sender.start()

    def _loop(self):
        while True:
            self.refresh()
            if self._stop.wait(POLL_S):
                return

    def stop(self):
        """Ends the threads and waits for the queued releases to drain, under one deadline of RELEASE_WAIT_S shared by
        every queued release, so this plugin never takes more than that from the core's 20 s shutdown. Returns the
        keys whose sends are still unconfirmed."""
        self._stop.set()
        self._sends.put(None)  # the sender runs the queued sends in order, then exits
        end = time.monotonic() + RELEASE_WAIT_S
        with self._lock:
            drains, self._drains = list(self._drains), []
        for drained in drains:
            drained.wait(max(0.0, end - time.monotonic()))
        with self._lock:
            return sorted(set(self._intent) | set(self._failed))

    def refresh(self):
        """One latestQuotas read over MQTT. A failure keeps the last good result, which goes stale."""
        try:
            online, quotas = self.cloud.read_quotas(SN, READ_TIMEOUT_S)
        except (AppApiError, OwnerActive):  # OwnerActive: the vault store is not ours to change (vault_credentials)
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

    def read(self):
        self._ensure_thread()  # started by the first read, so a plugin that is off never polls the server
        dev, age = self._cached()
        out = {"online": 0, "age_s": None if age is None else round(age, 1)}
        if dev is None:
            out.update({aid: None for aid in SPEC})
            return out
        fresh = _fresh(dev)
        out["online"] = 1 if _num(dev.get("online")) == 1 else 0
        for key, value in dev.items():
            if key != "online":
                out[key] = _num(value) if fresh else None
        for aid in SPEC:  # the real value, even outside its range: status shows what the device holds
            out[aid] = _num(dev.get(aid)) if fresh else None
        return out

    def floor(self, aid, readings):
        if readings.get(f"{self.name}/{aid}") is None:
            return None
        # ac_output: the AC sockets power the Ultra, so boardctl never switches them off (1, not the setting's 0)
        return FLOOR.get(aid, SPEC[aid][0])

    def claim(self, aid):
        if not self.cloud.has_login():
            raise OwnerActive("no EcoFlow app login in the board-center vault")
        dev, _ = self._cached()
        if dev is None or not _fresh(dev):
            raise OwnerActive(f"ecoflow device {SN} is offline or its data is stale")
        saved = self._load()  # a value left by an earlier run is the true prior owner's value: keep it
        if aid not in saved:
            prior = _num(dev.get(aid))
            if prior is None:
                raise RuntimeError(f"cannot read the current value of {aid}")
            saved[aid] = prior
        self._saved = saved
        self._store(saved)
        self._claimed.add(aid)
        self._void_release(aid)

    def _void_release(self, aid):
        """A claim starts a new generation for aid. Its due release leaves the retry set, its queued or in-flight sends
        are voided when they reach the send loop, and its own failures are forgotten. The saved prior stays: the first
        one is kept."""
        with self._lock:
            self._release_gen[aid] = self._release_gen.get(aid, 0) + 1
            self._release_due.discard(aid)
            for key, failed in list(self._failed.items()):
                if failed[2] is not None and failed[2][0] == aid:
                    del self._failed[key]

    def _forget(self, aid):
        """Removes aid's saved entry and its claim: a release whose value landed, or one whose prior can never be restored."""
        saved = self._load()
        saved.pop(aid, None)
        self._store(saved)
        with self._lock:
            self._saved = saved
            self._claimed.discard(aid)
            self._release_due.discard(aid)

    def _voided(self, token):
        """A release's send is void once its aid has been claimed again: the generation moved past the send's."""
        return token.origin is not None and self._release_gen.get(token.origin[0], 0) != token.origin[1]

    def _track(self, drained):
        """Appends a drain event under the lock, first dropping the events already set: they wait for nothing."""
        self._drains = [e for e in self._drains if not e.is_set()]
        self._drains.append(drained)

    def prior(self, aid):
        return self._saved.get(aid)

    def _fresh_cache(self):
        dev, _ = self._cached()
        if dev is None or not _fresh(dev):
            raise OwnerActive(f"ecoflow device {SN} is offline or its data is stale")
        return dev

    def _view(self, dev, key):
        """The value a key will hold: its newest queued or sent target, else the last confirmed reading."""
        with self._lock:
            if key in self._intent:
                return self._intent[key]
        return _num(dev.get(key))

    def write(self, aid, value):
        """Plan the writes and queue them for the send thread; returns at once."""
        dev = self._fresh_cache()
        self._queue(self._plan(aid, _coerce(aid, value), False, dev), dev)

    def release(self, aid):
        """Queue the prior's writes; the entry and the claim go only once every write is confirmed. Waits up to
        RELEASE_WAIT_S for the queue to drain (threaded), then returns the keys whose sends are still unconfirmed."""
        saved = self._load()
        if aid not in saved:
            raise RuntimeError(f"no saved value for {aid}")
        if not _within(aid, saved[aid]):
            self._forget(aid)  # the prior can never be restored: its entry and claim go now, and nothing is sent
            return [aid]  # reported as unrestored
        dev = self._fresh_cache()
        plan = self._plan(aid, _coerce(aid, saved[aid]), True, dev)
        keys = [k for k, _ in plan]
        with self._lock:  # the fresh plan supersedes an earlier failure of its keys: it is sent, and the failure is reported
            surfaced = [(k, self._failed.pop(k)) for k in keys if k in self._failed]
        if surfaced:
            self._queue(plan, dev, origin=(aid, self._release_gen.get(aid, 0)))  # no done item: the entry waits for the next release
            key, (target, text, _) = surfaced[0]
            raise OwnerActive(f"ecoflow set {key} = {target} failed ({text}); queued again")
        drained = threading.Event()
        with self._lock:
            self._track(drained)
            gen = self._release_gen.get(aid, 0)
        self._queue(plan, dev, done=(aid, plan, drained, gen), origin=(aid, gen))  # queued: returns at once; stop() waits for the drain
        with self._lock:
            return [k for k in keys if k in self._intent or k in self._failed]

    def _queue(self, plan, dev, done=None, origin=None):
        """Queue the writes that differ from the view. A write whose key's earlier write failed queues its own plan only:
        the earlier failure is popped here and reported once, by an OwnerActive raised after the queueing, so the core
        journals it. A failed release is never replayed: the retry plans it again from the current view."""
        with self._lock:
            failed = [(k, *self._failed.pop(k)) for k, _ in plan
                      if origin is None and k in self._failed and self._failed[k][2] is None]
        sent = {}  # key -> the token of the set queued for it; a key already at its target is not sent
        for key, target in plan:
            if self._view(dev, key) != target:
                sent[key] = self._enqueue(key, target, origin)
        if done is not None:
            self._sends.put(("done", done[0], done[1], done[2], done[3], sent))
        self._kick()
        if failed:
            key, target, text, _ = failed[0]
            raise OwnerActive(f"ecoflow set {key} = {target} failed ({text}); the newer value of {key} is queued")

    def _ensure_retry(self):
        if not self._threaded:
            return
        if self._retry is None:  # the lock is re-entrant: the caller may hold it
            self._retry = threading.Thread(target=self._retry_loop, name="ecoflow-release-retry", daemon=True)
            self._retry.start()

    def _retry_loop(self):
        delay = RELEASE_RETRY_START_S
        while not self._stop.wait(delay):
            delay = retry_backoff(delay, self.retry_releases() > 0)

    def retry_releases(self):
        """Plans again every release whose sends failed, from the saved prior and the current view, so nothing stored at
        release time is replayed: a partner claimed or written since is read at its current value. Each entry stays saved
        until its sends land. Returns how many releases were queued again. The retry thread calls this, and a test may
        call it directly."""
        with self._lock:
            if not self._release_due:
                return 0
        try:
            dev = self._fresh_cache()
        except OwnerActive:  # the cache is stale: one read, as the refresh thread makes; still stale means out of reach
            self.refresh()
            try:
                dev = self._fresh_cache()
            except OwnerActive:
                return 0  # the due set stays for the next pass
        saved = self._load()
        queued, stale = [], []
        with self._lock:  # swap and plan in one critical section: a claim either precedes it (not due) or follows it (voided)
            due, self._release_due = self._release_due, set()
            for aid in sorted(due):
                if aid not in saved:
                    continue
                if not _within(aid, saved[aid]):
                    stale.append(aid)  # its prior can never be restored: the entry goes now, nothing is sent
                    continue
                try:
                    plan = self._plan(aid, _coerce(aid, saved[aid]), True, dev)
                except RuntimeError:
                    self._release_due.add(aid)  # no current reading to plan from yet: planned again next pass
                    continue
                for key, _ in plan:
                    self._failed.pop(key, None)
                queued.append((aid, plan, self._release_gen.get(aid, 0)))
        for aid in stale:
            self._forget(aid)
        count = 0
        for aid, plan, gen in queued:
            drained = threading.Event()
            with self._lock:
                self._track(drained)
            self._queue(plan, dev, done=(aid, plan, drained, gen), origin=(aid, gen))  # a release never raises here
            count += 1
        return count

    def _kick(self):
        if self._threaded:
            self._ensure_thread()
        else:
            self._drain()

    def _enqueue(self, key, target, origin=None):
        token = _Send(origin)
        with self._lock:
            self._latest[key] = token
            self._intent[key] = target
        self._sends.put(("set", key, target, token))
        return token

    def _send_loop(self):
        while True:
            item = self._sends.get()
            if item is None:
                return
            self._run(item)

    def _drain(self):
        """Send everything queued, in order, on the calling thread: the mode without threads, which the tests use."""
        while True:
            try:
                item = self._sends.get_nowait()
            except queue.Empty:
                return
            if item is None:
                return
            self._run(item)

    def _run(self, item):
        if item[0] == "done":
            aid, plan, drained, gen, sent = item[1], item[2], item[3], item[4], item[5]
            if self._release_gen.get(aid, 0) == gen:  # a voided release (a claim since) finishes nothing
                self._finish(aid, plan, sent)
            drained.set()
            return
        _, key, target, token = item
        if self._voided(token):
            with self._lock:  # a claim since the release voids its send: the intent it set is withdrawn
                if self._latest.get(key) is token:
                    self._intent.pop(key, None)
            return
        with self._lock:
            if self._latest.get(key) is not token:
                return  # a later write of this key replaced it before it was sent
        try:
            result = self.cloud.set_setting(SN, key, target, WRITE_TIMEOUT_S)
            if result.get("confirmed") is not True:
                raise AppApiError("the device did not confirm the value")
        except (AppApiError, OwnerActive) as exc:
            with self._lock:
                if self._latest.get(key) is token:
                    self._intent.pop(key, None)
                    if not self._voided(token):  # a claim during the send: its failure is not the release's to keep
                        self._failed[key] = (target, str(exc), token.origin)
            return
        with self._lock:
            if self._latest.get(key) is token:
                self._intent.pop(key, None)
                self._failed.pop(key, None)  # a confirmed send supersedes an earlier failure of its key
                if self._dev is not None and not self._voided(token):
                    self._dev[key] = target

    def _finish(self, aid, plan, sent):
        """Every write of a release is confirmed: remove its entry and its claim. A failed write leaves both, and the
        retry thread plans it again until it lands. A write superseded by a newer request for its key never lands here:
        the newer request stands, the entry stays, and the retry does not plan over it."""
        keys = [k for k, _ in plan]
        with self._lock:
            if any(k in self._failed for k in keys):
                self._release_due.add(aid)
                self._ensure_retry()
                return
            self._release_due.discard(aid)
            if aid in sent and self._latest.get(aid) is not sent[aid]:  # a newer request for the aid's own key stands
                return
        self._forget(aid)

    def _plan(self, aid, value, releasing, dev):
        """The (setting, value) writes for one request, in an order that keeps the pair consistent: downs first in
        PAIR order, then ups in reverse. A write never raises a partner; a release may move a claimed partner either way.
        An unclaimed partner is never moved, and the requested key yields to it."""
        if aid not in PAIR:
            return [(aid, value)]
        cur = {k: self._view(dev, k) for k in PAIR}
        if any(v is None for v in cur.values()):
            raise RuntimeError("no current reading of the discharge, reserve and charge limits")
        new = dict(cur)
        new[aid] = value

        def movable(key, up):
            return key != aid and key in self._claimed and (releasing or not up)

        for _ in range(3):
            if new[MIN_DISCHARGE] + 5 > new[BACKUP]:
                if movable(BACKUP, up=True):
                    new[BACKUP] = new[MIN_DISCHARGE] + 5
                elif movable(MIN_DISCHARGE, up=False) or aid == MIN_DISCHARGE:
                    new[MIN_DISCHARGE] = new[BACKUP] - 5
                else:
                    new[BACKUP] = new[MIN_DISCHARGE] + 5
            if new[BACKUP] > new[MAX_CHARGE]:
                if movable(MAX_CHARGE, up=True):
                    new[MAX_CHARGE] = new[BACKUP]
                elif movable(BACKUP, up=False) or aid == BACKUP:
                    new[BACKUP] = new[MAX_CHARGE]
                else:
                    new[MAX_CHARGE] = new[BACKUP]
        if not new[MIN_DISCHARGE] + 5 <= new[BACKUP] <= new[MAX_CHARGE]:
            raise RuntimeError("no order of writes keeps min discharge + 5 <= backup reserve <= max charge")
        keys = [k for k in PAIR if k == aid or new[k] != cur[k]]
        downs = [k for k in PAIR if k in keys and new[k] < cur[k]]
        ups = [k for k in reversed(PAIR) if k in keys and new[k] >= cur[k]]
        return [(k, new[k]) for k in downs + ups]

    def _path(self):
        return os.path.join(self.root, SAVED)

    def _load(self):
        try:
            with open(self._path()) as f:
                return json.load(f)
        except FileNotFoundError:
            return {}

    def _store(self, saved):
        path = self._path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(saved, f, sort_keys=True)
        os.replace(tmp, path)


PLUGIN = EcoFlowPlugin()
