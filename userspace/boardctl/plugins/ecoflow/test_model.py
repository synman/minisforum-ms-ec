"""The EcoFlow release state model (__init__.py docstring, amended on e6f7639), fuzzed.

A seeded random driver runs claim, write, release, cloud down and up, one send step, one restore pass, refresh, clock
ticks, a single failed send, a restart on the same saved file, and a macro event that queues a pair move and releases
its writer before the move is sent. The plugin runs unthreaded with its send queue held, so the seed alone chooses every
interleaving. The fake cloud is the device: it checks invariant 1 where each send is applied (every send carries its
origin, a write of its key, a restore of its aid, or a pair move for its aid, and the fake records the model state of the
keys it touches: CLAIMED, DUE or FREE), and it checks the pair rule after every applied set. At quiescence (cloud up,
queue drained, the restore passes run, then the core's re-assert of each claimed target, then drained) invariants 2 to 5
are checked exactly.
"""
import random
import shutil
import tempfile
import unittest

from userspace.boardctl.plugins.ecoflow import BACKUP, MAX_CHARGE, MIN_DISCHARGE, PAIR, SPEC, EcoFlowPlugin
from userspace.boardctl.plugins.ecoflow import _coerce, _within
from userspace.boardctl.plugin import OwnerActive
from userspace.boardctl.plugins.ecoflow.appapi import READINGS, AppApiError
from userspace.boardctl.seed_parts import in_parts

SEEDS, STEPS = 500, 200
START = {MAX_CHARGE: 90, MIN_DISCHARGE: 10, BACKUP: 40, "ac_charge_watts": 1000, "car_input_current_ma": 6000,
         "screen_timeout_seconds": 60, "car_timeout_minutes": 720}


class FakeCloud:
    """The device and the cloud in one: a dict of setting values, and a cloud that can go down, come back, or fail one
    send. The checks run in here, where a send is applied, so the send loop's error handling cannot hide them."""

    def __init__(self, device):
        self.device = device
        self.up = True
        self.fail_next = False
        self.applied = 0  # the sends the device has applied
        self.current = None  # the queued send being run: its token carries the origin the device is told about
        self.on_send = lambda setting, value, token: None  # before the device applies a set
        self.after_set = lambda setting, value: None  # after the device applies a set

    def has_login(self):
        return True

    def read_quotas(self, sn, timeout):
        if not self.up:
            raise AppApiError("cloud down")
        return True, {key: self.device.get(name, 0) for name, key in READINGS}

    def set_setting(self, sn, setting, value, timeout):
        if not self.up:
            raise AppApiError("cloud down")
        self.on_send(setting, value, self.current)
        if self.fail_next:
            self.fail_next = False
            raise AppApiError("one send fails")  # not applied
        self.device[setting] = value
        self.applied += 1
        self.after_set(setting, value)
        return {"confirmed": True}


def pair_expected(device, key, target):
    """The value the pair rule leaves key at, nearest its target, given the other two readings on the device."""
    mn, bk, mx = device[MIN_DISCHARGE], device[BACKUP], device[MAX_CHARGE]
    if key == MAX_CHARGE:
        return max(target, bk)
    if key == BACKUP:
        return min(max(target, mn + 5), mx)
    return min(target, bk - 5)


def pair_blocker(device, key, prior):
    """The partner whose value bounds key's prior under the pair rule, or None when the prior is reachable."""
    mn, bk, mx = device[MIN_DISCHARGE], device[BACKUP], device[MAX_CHARGE]
    if key == BACKUP:
        if prior > mx:
            return MAX_CHARGE
        if prior < mn + 5:
            return MIN_DISCHARGE
    if key == MAX_CHARGE and prior < bk:
        return BACKUP
    if key == MIN_DISCHARGE and prior > bk - 5:
        return BACKUP
    return None


def run_seed(seed):
    """One seeded run: returns (restores, voids, violations, events)."""
    rng = random.Random(seed)
    root = tempfile.mkdtemp(prefix="ecoflow-fuzz")
    try:
        device = {aid: SPEC[aid][0] for aid in SPEC}
        device.update(START)
        for name, _ in READINGS:
            device.setdefault(name, 0)
        device["ac_output"] = 1
        device["ac_always_on"] = 1
        cloud = FakeCloud(device)
        now = [0.0]

        def new_plugin():
            fresh = EcoFlowPlugin(root=root, cloud=cloud, clock=lambda: now[0], threaded=False,
                                  serial="D361TEST00000001")
            fresh._kick = lambda: None  # the fuzz drives the send loop and the pass by hand
            run = fresh._run

            def traced(item):  # the origin of the send, as the fake cloud is told it
                cloud.current = item[1] if item[0] == "set" else None
                return run(item)

            fresh._run = traced
            return fresh

        plugin = new_plugin()
        targets = {aid: set() for aid in SPEC}  # every value a write was asked for, per key
        last_target = {}  # aid -> the target of its last queued write since its claim
        last_request = {}  # aid -> the value of that write as the core passed it: the core re-asserts this
        expect = {}  # aid -> the prior a release restores
        violations, events, restores, voids = [], [], 0, 0

        def state(key):
            return "CLAIMED" if key in plugin._claimed else "DUE" if key in plugin._due else "FREE"

        def on_send(setting, value, token):
            """Invariant 1 where the send is applied: the origin of the send and the state of the keys it touches."""
            kind = token.origin[0]
            if kind == "write":  # a write of its own key: only while CLAIMED, and only a value a write asked for
                if state(setting) != "CLAIMED":
                    violations.append(f"write {setting}={value} while {state(setting)}")
                elif setting in PAIR:  # the pair rule may clamp the key's own write, so only its range is checked
                    if not SPEC[setting][0] <= value <= SPEC[setting][1]:
                        violations.append(f"write {setting}={value} outside its range")
                elif value not in targets[setting]:
                    violations.append(f"unasked write {setting}={value}")
            elif kind == "restore":  # a restore of its own key: only while DUE, to its prior or a bound the pair rule sets
                aid = token.origin[1]
                saved = plugin._load().get(aid)
                if state(aid) != "DUE":
                    violations.append(f"restore {aid}={value} while {state(aid)}")
                elif saved is None:
                    violations.append(f"restore {aid}={value} with no saved prior")
                elif aid in PAIR:
                    if not SPEC[aid][0] <= value <= SPEC[aid][1]:
                        violations.append(f"restore {aid}={value} outside its range")
                elif value != _coerce(aid, saved):
                    violations.append(f"restore {aid}={value} is not its prior {saved}")
            else:  # a pair move for aid: a restore moves only DUE keys, a write moves only CLAIMED keys
                aid, mover = token.origin[1], token.origin[2]
                need = "CLAIMED" if mover == "write" else "DUE"
                if state(aid) != need or state(setting) != need:
                    violations.append(f"pair move {setting}={value} for {aid} ({mover}): "
                                      f"{setting} {state(setting)}, {aid} {state(aid)}")

        def after_set(setting, value):
            """The pair rule after every applied set, not only at quiescence."""
            if not device[MIN_DISCHARGE] + 5 <= device[BACKUP] <= device[MAX_CHARGE]:
                violations.append(f"pair rule broken after {setting}={value}: "
                                  f"{device[MIN_DISCHARGE]}, {device[BACKUP]}, {device[MAX_CHARGE]}")

        cloud.on_send = on_send
        cloud.after_set = after_set
        owed = set()  # aids a release returned as not yet restored, or a restart found DUE: restored() owes each one report

        def collect():
            """The core's tick: each aid restored() returns was owed a report, is returned once, and reads FREE now."""
            for aid in plugin.restored():
                if aid not in owed:
                    violations.append(f"restored() returned {aid} with no report owed")
                elif state(aid) != "FREE":
                    violations.append(f"restored() returned {aid} while {state(aid)}")
                owed.discard(aid)

        aids = sorted(SPEC)
        script = []  # a macro event's steps run on the next steps, in order, with no send between them
        for _ in range(STEPS):
            due_before = set(plugin._due)
            saved_before = plugin._load()
            now[0] += 130 if rng.random() < 0.03 else rng.choice((0, 5))
            if script:
                event = script.pop(0)
            else:
                roll = rng.random()
                if roll < 0.04:  # a write that moves a partner, and then the writer or the moved partner is released before the move is sent
                    writer, partner = rng.sample(sorted(PAIR), 2)
                    released = writer if rng.random() < 0.5 else partner
                    low = {MAX_CHARGE: 52, BACKUP: rng.randint(5, 40), MIN_DISCHARGE: rng.randint(20, 30)}[writer]
                    script.extend([("claim", partner), ("claim", writer), ("write", writer, low),
                                   ("release", released)])
                    event = ("pairwrite", writer, partner)
                elif roll < 0.08:  # a two-send pair plan: MAX down drags BACKUP down, then MAX. Before the second is applied,
                    # the first is replaced by a newer send for its key, or fails
                    low = rng.randint(50, 100)
                    tail = rng.choice((("write", BACKUP, rng.randint(5, 100)), ("fail_one",)))
                    script.extend([("claim", BACKUP), ("claim", MAX_CHARGE), ("write", MAX_CHARGE, low), tail,
                                   ("send",), ("send",)])
                    event = ("chain", tail[0])
                elif roll < 0.12:  # a bound on BACKUP's prior: by a CLAIMED MAX (MAX kept), or by a FREE MAX (MAX restored first)
                    pick = rng.random()
                    if pick < 0.33:  # MAX lowered to 50 (BACKUP follows, claimed) and kept: BACKUP's bound is a CLAIMED MAX
                        script.extend([("claim", BACKUP), ("claim", MAX_CHARGE), ("write", MAX_CHARGE, 50),
                                       ("release", BACKUP)])
                    elif pick < 0.66:
                        script.extend([("claim", MAX_CHARGE), ("release", MAX_CHARGE), ("claim", BACKUP), ("release", BACKUP)])
                    else:  # BACKUP stuck DUE while the cloud is down; the operator lowers the FREE MAX below its prior
                        script.extend([("down",), ("claim", BACKUP), ("release", BACKUP), ("operator",), ("up",),
                                       ("refresh",), ("pass",)])
                    event = ("bind",)
                elif roll < 0.19:
                    event = ("claim", rng.choice(aids))
                elif roll < 0.37:
                    event = ("write", rng.choice(aids), rng.randint(-5, 120))
                elif roll < 0.50:
                    event = ("release", rng.choice(aids))
                elif roll < 0.53:
                    event = ("down",)
                elif roll < 0.58:
                    event = ("up",)
                elif roll < 0.60:
                    event = ("fail_one",)
                elif roll < 0.61:
                    event = ("restart",)
                elif roll < 0.84:
                    event = ("send",)
                elif roll < 0.92:
                    event = ("pass",)
                else:
                    event = ("refresh",)
            events.append(event)
            kind = event[0]
            if kind == "claim":
                aid = event[1]
                was_claimed, was_due = aid in plugin._claimed, aid in plugin._due
                try:
                    plugin.claim(aid)
                except (OwnerActive, RuntimeError):
                    pass
                else:
                    owed.discard(aid)  # a claim drops the aid from the record: its restore is no longer owed a report
                    if not was_claimed:
                        last_target.pop(aid, None)
                        last_request.pop(aid, None)
                        expect.pop(aid, None)
                        voids += was_due  # a claim that cancels a DUE restore
            elif kind == "write":
                aid, value = event[1], event[2]
                try:
                    coerced = _coerce(aid, value)
                except OwnerActive:
                    coerced = None
                queued = False  # a write counts only once it is queued: a refusal before the queue asks for nothing
                try:
                    plugin.write(aid, value)
                    queued = True
                except OwnerActive as exc:
                    queued = "is queued" in str(exc)  # the failure report comes after the queueing
                except RuntimeError:
                    pass
                if queued and coerced is not None:
                    targets[aid].add(coerced)
                    last_target[aid] = coerced
                    last_request[aid] = value
            elif kind == "release":
                aid = event[1]
                prior = plugin._load().get(aid)
                try:
                    released = plugin.release(aid)
                except RuntimeError:
                    pass
                else:
                    if aid in released and aid in plugin._due:  # reported not yet restored: its finish is owed
                        owed.add(aid)
                    if aid not in plugin._claimed and prior is not None and _within(aid, prior):
                        expect[aid] = prior
            elif kind == "down":
                cloud.up = False
            elif kind == "up":
                cloud.up = True
            elif kind == "operator":  # the app changes a FREE partner: MAX at or above BACKUP's reading, below BACKUP's prior
                prior = plugin._load().get(BACKUP)
                if BACKUP in plugin._due and MAX_CHARGE not in plugin._claimed | plugin._due and prior is not None \
                        and device[BACKUP] < prior:
                    device[MAX_CHARGE] = rng.randint(device[BACKUP], prior - 1)
                    expect.pop(MAX_CHARGE, None)  # the operator's value wins: MAX is no longer held to its prior
            elif kind == "fail_one":
                cloud.fail_next = True  # the next send that reaches the device fails, and is not applied
            elif kind == "restart":  # a new plugin on the same saved file: its unclaimed entries are DUE
                plugin = new_plugin()
                plugin.read()  # the daemon's first read starts the threads, which loads the saved file: its entries are DUE
                owed |= set(plugin._due)  # no release reported a restart's DUE entries, so the core owes them a report
                last_target.clear()
                last_request.clear()
                for aid, prior in plugin._load().items():
                    if _within(aid, prior):
                        expect[aid] = prior
            elif kind == "send":
                plugin.send_step()
            elif kind == "pass":
                plugin.retry_releases()
            elif kind == "refresh":
                plugin.refresh()
            for aid in sorted(due_before - plugin._due):
                prior = saved_before.get(aid)
                if aid in plugin._claimed or not _within(aid, prior):
                    continue  # a claim took it back, or its prior is out of range and nothing was restored
                restores += 1  # a DUE aid whose entry went
                # invariant 4 at the moment it finishes: it reads its prior, or a FREE partner bounds the prior and it reads that bound
                limiter = pair_blocker(device, aid, prior) if aid in PAIR else None
                if device[aid] != prior and (limiter is None or state(limiter) != "FREE"
                                             or device[aid] != pair_expected(device, aid, prior)):
                    violations.append(f"finished {aid} at {device[aid]}, prior {prior}, bounded by {limiter} "
                                      f"which is {state(limiter) if limiter else None} at that moment")
            collect()
        # quiescence: cloud up, queue drained, the restore passes run, then the core's re-assert, then drained
        cloud.up = True
        cloud.fail_next = False
        plugin.refresh()
        for _ in range(4):
            while plugin.send_step():
                pass
            if not plugin._due:
                break
            plugin.retry_releases()
        while plugin.send_step():
            pass
        # the core re-asserts every claimed key's last target through write() (core _drive_all, each refresh_s): the same
        # call, once for every CLAIMED aid, then the queue drains before the check
        for _ in range(4):  # the core's ticks: each re-asserts every claimed key's last target, until nothing is sent
            before = cloud.applied
            for aid in sorted(last_request):
                if aid in plugin._claimed:
                    try:
                        plugin.write(aid, last_request[aid])
                    except OwnerActive as exc:
                        events.append(("journal", aid, str(exc)))  # the core journals a refusal; the value is queued
                    except RuntimeError as exc:  # a fault: it fails the seed with its text
                        violations.append(f"re-assert of {aid}={last_request[aid]} raised: {exc}")
            while plugin.send_step():
                pass
            if cloud.applied == before:
                break
        collect()
        events.append(("quiescence",))
        saved = plugin._load()
        # invariant 2: a CLAIMED key reads its last write target, or the value the pair rule leaves it at
        for aid in sorted(plugin._claimed):
            if aid in last_target:
                want = pair_expected(device, aid, last_target[aid]) if aid in PAIR else last_target[aid]
                if device[aid] != want:
                    violations.append(f"claimed {aid} reads {device[aid]}, its last write {last_target[aid]} wants {want}")
        # invariant 3: a saved entry exists exactly for the CLAIMED and DUE aids
        if set(saved) != plugin._claimed | plugin._due:
            violations.append(f"entries {sorted(saved)} != claimed+due {sorted(plugin._claimed | plugin._due)}")
        # invariant 4 (the ruling): a restore finishes FREE, and its entry goes, when its own key reads its saved prior, or
        # when a FREE partner bounds the prior and the own key reads that bound. A restore bounded by a CLAIMED partner
        # stays DUE, reading the bound, until that partner is released and both are restored.
        for aid in sorted(plugin._due):
            prior = saved.get(aid)
            limiter = pair_blocker(device, aid, prior) if prior is not None else None
            if limiter is None:
                violations.append(f"DUE {aid} at {device[aid]} though its prior {prior} is reachable")
            elif state(limiter) != "CLAIMED":
                violations.append(f"DUE {aid} bounded by {limiter}, which is {state(limiter)}")
            elif device[aid] != pair_expected(device, aid, prior):
                violations.append(f"DUE {aid} reads {device[aid]}, not the bound of its prior {prior}")
        for aid, prior in expect.items():
            if aid in plugin._claimed or aid in plugin._due or device[aid] == prior:
                continue
            limiter = pair_blocker(device, aid, prior)
            if limiter is None or state(limiter) != "FREE" or device[aid] != pair_expected(device, aid, prior):
                violations.append(f"restored {aid} reads {device[aid]}, prior {prior}, bounded by {limiter}")
        # invariant 5: the pair rule holds on the device
        if not device[MIN_DISCHARGE] + 5 <= device[BACKUP] <= device[MAX_CHARGE]:
            violations.append(f"pair rule broken: {device[MIN_DISCHARGE]}, {device[BACKUP]}, {device[MAX_CHARGE]}")
        return restores, voids, violations, events
    finally:
        shutil.rmtree(root, True)


class ModelFuzz(unittest.TestCase):
    @in_parts(SEEDS, 5)
    def test_fuzz_release_500_seeds_by_200_steps_with_0_failing_seeds(self, seeds):
        totals = [0, 0]
        failing = []
        for seed in seeds:
            restores, voids, violations, events = run_seed(seed)
            totals[0] += restores
            totals[1] += voids
            if violations:
                failing.append(seed)
                print(f"FAILING SEED {seed}: {violations[:5]}")
                print(f"EVENTS {seed}: {events}")
        print(f"fuzz_release: {len(seeds)} seeds, {STEPS} steps, {totals[0]} restores, {totals[1]} voids, "
              f"{len(failing)} failing seeds")
        self.assertEqual(failing, [])


if __name__ == "__main__":
    unittest.main()
