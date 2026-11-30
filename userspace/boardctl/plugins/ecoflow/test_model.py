"""The EcoFlow release state model (__init__.py docstring), fuzzed.

A seeded random driver runs claim, write, release, cloud down and up, one send step, one restore pass, refresh and clock
ticks over a fake device and a fake cloud. The plugin runs unthreaded with its send queue held, so the seed alone chooses
every interleaving. Invariant 1 is checked where each send is applied at the device: every send carries its origin (a
write of its key, a restore of its aid, or a pair move for its aid), and the fake records the model state of the keys
involved at that moment (CLAIMED, DUE or FREE). Invariants 2 to 6 are checked at quiescence (cloud up, queue drained,
restore passes run until nothing more lands, at most four).
"""
import random
import shutil
import tempfile
import unittest

from userspace.boardctl.plugins.ecoflow import BACKUP, MAX_CHARGE, MIN_DISCHARGE, PAIR, SPEC, EcoFlowPlugin
from userspace.boardctl.plugins.ecoflow import _coerce, _within
from userspace.boardctl.plugin import OwnerActive
from userspace.boardctl.plugins.ecoflow.appapi import READINGS, AppApiError

SEEDS, STEPS = 500, 200
START = {MAX_CHARGE: 90, MIN_DISCHARGE: 10, BACKUP: 40, "ac_charge_watts": 1000, "car_input_current_ma": 6000,
         "screen_timeout_seconds": 60, "car_timeout_minutes": 720}
FORBIDDEN = {"ac_output": 0, "ac_always_on": 0, "grid_bypass_disabled": 1}  # invariant 6, exact values
NONZERO_TIMEOUT = ("ac_timeout_minutes", "unit_timeout_minutes")  # invariant 6: any nonzero value


class FakeCloud:
    """The device and the cloud in one: a dict of setting values, and a cloud that can go down and come back."""

    def __init__(self, device):
        self.device = device
        self.up = True
        self.on_send = lambda setting, value: None  # the checker sees each send as the device applies it

    def has_login(self):
        return True

    def read_quotas(self, sn, timeout):
        if not self.up:
            raise AppApiError("cloud down")
        return True, {key: self.device.get(name, 0) for name, key in READINGS}

    def set_setting(self, sn, setting, value, timeout):
        if not self.up:
            raise AppApiError("cloud down")
        self.on_send(setting, value)
        self.device[setting] = value
        return {"confirmed": True}


def pair_expected(device, key, target):
    """The value the pair rule leaves key at, nearest its target, given the other two readings on the device."""
    mn, bk, mx = device[MIN_DISCHARGE], device[BACKUP], device[MAX_CHARGE]
    if key == MAX_CHARGE:
        return max(target, bk)
    if key == BACKUP:
        return min(max(target, mn + 5), mx)
    return min(target, bk - 5)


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
        plugin = EcoFlowPlugin(root=root, cloud=cloud, clock=lambda: now[0], threaded=False)
        plugin._kick = lambda: None  # the fuzz drives the send loop and the pass by hand
        targets = {aid: set() for aid in SPEC}  # every value a write was asked for, per key
        last_target = {}  # aid -> the target of its last queued write since its claim
        last_request = {}  # aid -> the value of that write as the core passed it: the core re-asserts this
        expect = {}  # aid -> the prior a release restores, while it is FREE
        violations, events, restores, voids = [], [], 0, 0

        def state(key):
            return "CLAIMED" if key in plugin._claimed else "DUE" if key in plugin._due else "FREE"

        def on_send(setting, value):
            """Invariant 1 at the device: the origin of the send and the state of the keys it touches, as applied."""
            token = plugin._sending
            kind = token.origin[0]
            if kind == "write":  # a write of its own key: only while CLAIMED, and only a value a write asked for
                if state(setting) != "CLAIMED":
                    violations.append(f"write {setting}={value} while {state(setting)}")
                elif setting in PAIR:  # the pair rule may clamp the key's own write, so only its range is checked
                    if not SPEC[setting][0] <= value <= SPEC[setting][1]:
                        violations.append(f"write {setting}={value} outside its range")
                elif value not in targets[setting]:
                    violations.append(f"unasked write {setting}={value}")
            elif kind == "restore":  # a restore of its own key: only while DUE, and only its own prior
                aid = token.origin[1]
                saved = plugin._load().get(aid)
                if state(aid) != "DUE":
                    violations.append(f"restore {aid}={value} while {state(aid)}")
                elif saved is None or value != _coerce(aid, saved):
                    violations.append(f"restore {aid}={value} is not its prior {saved}")
            else:  # a pair move for aid: a restore moves only DUE keys, a write moves only CLAIMED keys
                aid, mover = token.origin[1], token.origin[2]
                need = "CLAIMED" if mover == "write" else "DUE"
                if state(aid) != need or state(setting) != need:
                    violations.append(f"pair move {setting}={value} for {aid} ({mover}): "
                                      f"{setting} {state(setting)}, {aid} {state(aid)}")
            for name, bad in FORBIDDEN.items():
                if setting == name and value == bad:
                    violations.append(f"forbidden send {setting}={value}")
            if setting in NONZERO_TIMEOUT and value != 0:
                violations.append(f"forbidden send {setting}={value}")

        cloud.on_send = on_send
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
                if roll < 0.04:  # a write that moves a partner, and its writer released before that move is sent
                    writer, partner = rng.sample(sorted(PAIR), 2)
                    script.extend([("claim", partner), ("claim", writer), ("write", writer, rng.randint(50, 100)),
                                   ("release", writer)])
                    event = ("pairwrite", writer, partner)
                elif roll < 0.20:
                    event = ("claim", rng.choice(aids))
                elif roll < 0.40:
                    event = ("write", rng.choice(aids), rng.randint(-5, 120))
                elif roll < 0.55:
                    event = ("release", rng.choice(aids))
                elif roll < 0.60:
                    event = ("down",)
                elif roll < 0.67:
                    event = ("up",)
                elif roll < 0.90:
                    event = ("send",)
                elif roll < 0.95:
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
                    plugin.release(aid)
                except RuntimeError:
                    pass
                else:
                    if aid not in plugin._claimed and prior is not None and _within(aid, prior):
                        expect[aid] = prior
            elif kind == "down":
                cloud.up = False
            elif kind == "up":
                cloud.up = True
            elif kind == "send":
                plugin.send_step()
            elif kind == "pass":
                plugin.retry_releases()
            elif kind == "refresh":
                plugin.refresh()
            for aid in sorted(due_before - plugin._due):
                if aid not in plugin._claimed and _within(aid, saved_before.get(aid)):
                    restores += 1  # a DUE aid whose prior was restored and whose entry went
        # quiescence: cloud up, queue drained, restore passes until nothing more lands (at most four)
        cloud.up = True
        plugin.refresh()
        for _ in range(4):
            while plugin.send_step():
                pass
            if not plugin._due:
                break
            plugin.retry_releases()
        while plugin.send_step():
            pass
        # the core re-asserts every claimed key's last target through write() (core._drive_all, each refresh_s): the same
        # call, once for every CLAIMED aid, then the queue drains before the check
        for aid in sorted(last_request):
            if aid in plugin._claimed:
                try:
                    plugin.write(aid, last_request[aid])
                except (OwnerActive, RuntimeError):
                    pass  # a reported failure is queued again with the value; a refused write waits for the next request
        while plugin.send_step():
            pass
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
        # invariant 4: restores land. A DUE aid is left only when a CLAIMED partner blocks it, and each restored FREE aid
        # reads its prior (a pair key may read the value the pair rule leaves it at, given the device)
        if plugin._due and not (plugin._claimed & set(PAIR)):
            violations.append(f"DUE after quiescence with no claimed partner: {sorted(plugin._due)}")
        for aid, prior in expect.items():
            if aid in plugin._claimed or aid in plugin._due:
                continue
            ok = device[aid] == prior or (aid in PAIR and device[aid] == pair_expected(device, aid, prior))
            if not ok:
                violations.append(f"restored {aid} reads {device[aid]}, prior {prior}")
        # invariant 5: the pair rule holds on the device
        if not device[MIN_DISCHARGE] + 5 <= device[BACKUP] <= device[MAX_CHARGE]:
            violations.append(f"pair rule broken: {device[MIN_DISCHARGE]}, {device[BACKUP]}, {device[MAX_CHARGE]}")
        # invariant 6: never sent (checked at each send above) and never left at a forbidden value
        for name, bad in FORBIDDEN.items():
            if device.get(name) == bad:
                violations.append(f"device holds forbidden {name}={bad}")
        for name in NONZERO_TIMEOUT:
            if device.get(name, 0) != 0:
                violations.append(f"device holds forbidden {name}={device[name]}")
        return restores, voids, violations, events
    finally:
        shutil.rmtree(root, True)


class ModelFuzz(unittest.TestCase):
    def test_fuzz_release_500_seeds_by_200_steps_with_0_failing_seeds(self):
        totals = [0, 0]
        failing = []
        for seed in range(SEEDS):
            restores, voids, violations, events = run_seed(seed)
            totals[0] += restores
            totals[1] += voids
            if violations:
                failing.append(seed)
                print(f"FAILING SEED {seed}: {violations[:5]}")
                print(f"EVENTS {seed}: {events}")
        print(f"fuzz_release: {SEEDS} seeds, {STEPS} steps, {totals[0]} restores, {totals[1]} voids, "
              f"{len(failing)} failing seeds")
        self.assertEqual(failing, [])


if __name__ == "__main__":
    unittest.main()
