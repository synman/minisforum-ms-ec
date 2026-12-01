"""Model of src/ms_ec.c fan control against a fake EC, plus tests of ms_ec_ctl.py on a fake sysfs tree:
python3 -m unittest userspace/test_ms_ec_logic.py"""
import contextlib
import errno
import io
import json
import os
import random
import sys
import tempfile
import unittest

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ms_ec_ctl as ctl  # noqa: E402

EPERM, EIO, EBUSY, ENODEV, EINVAL, ETIMEDOUT = 1, 5, 16, 19, 22, 110
FULL, FIXED = 200, 2
MODE_SUBS = (0x20, 0x30, 0x40, 0x50)
DUTY_SUBS = (0x21, 0x31, 0x41, 0x51)
ALL_SUBS = MODE_SUBS + DUTY_SUBS
WARN = "pwm%d: fan did not follow the fixed duty; back to firmware"
to_ec = lambda p: min(FULL, max(0, (p * FULL + 127) // 255))
to_hw = lambda e: min(255, max(0, (e * 255 + 100) // 200))


class FakeEC:
    """One mode byte and one fixed duty byte per channel. The live duty follows the fixed byte in mode 2, else
    auto_duty, on the next sleep; a stuck channel never changes. A write to a sub in fail times out, stores nothing."""
    def __init__(self, modes=(0, 0, 0, 0), fixed=(60, 70, 80, 90), auto_duty=(41, 22, 38, 40), stuck=(), fail=()):
        self.modes, self.fixed, self.auto_duty = list(modes), list(fixed), list(auto_duty)
        self.stuck, self.fail = set(stuck), set(fail)
        self.live = [self.fixed[c] if m == FIXED else self.auto_duty[c] for c, m in enumerate(self.modes)]
        self.log, self.now = [], 0  # now: fake clock, ms
    def write(self, sub, v):
        self.log.append((sub, v))
        if sub in self.fail:
            return -ETIMEDOUT
        if sub in MODE_SUBS:
            self.modes[MODE_SUBS.index(sub)] = v
        else:
            self.fixed[DUTY_SUBS.index(sub)] = v
        return 0
    def sleep(self, ms):
        self.now += ms
        for c in range(4):
            if c not in self.stuck:
                self.live[c] = self.fixed[c] if self.modes[c] == FIXED else self.auto_duty[c]


class Driver:
    def __init__(self, ec, allow_write=True, watchdog_s=30, verify_ms=3000, release_mode=(0, 0, 0, 0)):
        self.ec, self.allow_write, self.watchdog_s, self.verify_ms = ec, allow_write, watchdog_s, verify_ms
        self.release_mode, self.fw_mode = list(release_mode), list(ec.modes)
        self.manual, self.last_write = [False] * 4, [0] * 4
        self.armed = self.down = self.gone = False
        self.pending, self.warns, self.errs, self.nr_writes = [False] * 4, [], [], 0
        self.retry_at = [0] * 4
    def rel_mode(self, ch):  # the mode a release writes: 1 for release_mode 1, else 0; never a duty
        return 1 if self.release_mode[ch] == 1 else 0
    def put(self, sub, value, top, restore=False):  # the only EC write path
        if not restore and not self.allow_write:
            return -EPERM
        if value > top:
            return -EINVAL
        self.nr_writes += not restore
        return self.ec.write(sub, value)
    def verify(self, ch, v):
        limit, t = min(10000, max(500, self.verify_ms)), 0
        while True:
            if self.ec.live[ch] == v:
                return 0
            if t >= limit:
                return -EIO
            self.ec.sleep(100)
            t += 100
    def release(self, ch):
        if not self.manual[ch]:
            return 0
        m = self.rel_mode(ch)
        ret = self.put(MODE_SUBS[ch], m, FIXED, restore=True)
        if ret:
            if not self.pending[ch]:  # one warning per entry into pending
                self.warns.append(f"pwm{ch + 1}: restoring the firmware value failed ({ret}), retrying every 10 s")
            self.pending[ch], self.armed, self.retry_at[ch] = True, True, self.ec.now + 10000
            return ret
        if self.pending[ch]:
            self.warns.append(f"pwm{ch + 1}: the firmware value is restored")
        self.manual[ch] = self.pending[ch] = False
        self.fw_mode[ch] = m
        return 0
    def drive(self, ch, v):
        ret = self.put(DUTY_SUBS[ch], v, FULL) or self.verify(ch, v)
        if ret:
            self.release(ch)
            self.warns.append(WARN % (ch + 1))
        else:
            self.last_write[ch] = self.ec.now
        return ret
    def go_manual(self, ch):
        self.pending[ch] = False
        if self.ec.live[ch] > FULL:
            return -EIO
        self.manual[ch] = True
        ret = self.put(DUTY_SUBS[ch], FULL, FULL) or self.put(MODE_SUBS[ch], FIXED, FIXED) or self.verify(ch, FULL)
        if ret:
            self.release(ch)
            self.warns.append(WARN % (ch + 1))
        else:
            self.last_write[ch] = self.ec.now
        self.armed = self.armed or not ret
        return ret
    def write(self, attr, ch, val):
        if self.gone:
            return -ENODEV
        if not self.allow_write:
            return -EPERM
        if self.down:
            return -ENODEV
        if attr == "enable":
            if val not in (1, 2):
                return -EINVAL
            if val == 1 and self.pending[ch]:
                return -EBUSY
            if (val == 1) == self.manual[ch]:
                return 0
            return self.go_manual(ch) if val == 1 else self.release(ch)
        if not self.manual[ch] or self.pending[ch]:
            return -EBUSY
        if not 0 <= val <= 255:
            return -EINVAL
        return self.drive(ch, to_ec(val))
    def read(self, attr, ch):
        if attr == "enable":
            return 1 if self.manual[ch] else 2
        return to_hw(self.ec.live[ch])
    def tick(self):  # the watchdog work, every second while armed
        wd = min(300, max(5, self.watchdog_s)) * 1000
        if self.armed:
            [self.release(c) for c in range(4) if self.manual[c] and (self.ec.now >= self.retry_at[c] if self.pending[c] else self.ec.now > self.last_write[c] + wd)]
        self.armed = self.armed and any(self.manual)
    def set_allow_write(self, on):  # the param setter: off first returns every channel to the firmware
        if not on:
            [self.release(c) for c in range(4)]
        self.allow_write = on
    def restore_all(self, down, gone=False):  # remove (gone), shutdown (down) and suspend
        self.down, self.gone = self.down or down, self.gone or gone
        for c in range(4):
            for t in range(3):
                if not self.manual[c] or not self.release(c):
                    break
                if t < 2:
                    self.ec.sleep(100)
                else:
                    self.manual[c] = self.pending[c] = False
                    self.fw_mode[c] = None  # given up: the EC keeps whatever mode it holds
                    self.errs.append(f"pwm{c + 1}: left at its manual value, the firmware restore failed")
        self.armed = False


def mk(ec=None, **kw):
    ec = ec or FakeEC()
    return ec, Driver(ec, **kw)


class Logic(unittest.TestCase):
    def test_scaling(self):
        self.assertEqual([to_ec(p) for p in (0, 102, 180, 255, 999)] + [to_hw(e) for e in (0, 60, 100, 200, 250)],
                         [0, 80, 141, 200, 200, 0, 77, 128, 255, 255])
    def test_start_state_and_eperm(self):
        ec, d = mk(allow_write=False)
        self.assertEqual([d.read("enable", c) for c in range(4)] + [d.read("pwm", 1)], [2] * 4 + [28])
        self.assertEqual([d.write("enable", 1, 1), d.write("pwm", 1, 150), d.write("enable", 1, 7)], [-EPERM] * 3)
        self.assertEqual(ec.log, [])
    def test_errors_and_noops(self):
        ec, d = mk()
        self.assertEqual([d.write("enable", 1, v) for v in (0, 3)], [-EINVAL] * 2)
        self.assertEqual([d.write("pwm", 1, 150), d.write("pwm", 1, 999), d.write("enable", 1, 2)], [-EBUSY, -EBUSY, 0])
        self.assertEqual([d.write("enable", 1, 1), d.write("enable", 1, 1)], [0, 0])
        self.assertEqual((ec.log, d.write("pwm", 1, 256), d.write("pwm", 1, -1)), ([(0x31, 200), (0x30, 2)], -EINVAL, -EINVAL))
    def test_fan_manual_no_floor_in_the_module(self):
        ec, d = mk()
        self.assertEqual(d.write("enable", 1, 1), 0)
        self.assertEqual((d.read("enable", 1), d.read("pwm", 1)), (1, 255))
        for val, want in ((180, 141), (0, 0), (255, 200), (1, 1)):
            self.assertEqual((d.write("pwm", 1, val), ec.log[-1]), (0, (0x31, want)))
    def test_takeover_from_auto_writes_duty_then_mode_on_every_channel(self):
        for ch in range(4):
            ec, d = mk()
            self.assertEqual((d.write("enable", ch, 1), ec.log), (0, [(DUTY_SUBS[ch], FULL), (MODE_SUBS[ch], FIXED)]))
            self.assertEqual(ec.live[ch], FULL)
    def test_drive_writes_only_the_fixed_sub(self):
        ec, d = mk()
        d.write("enable", 2, 1)
        n = len(ec.log)
        self.assertEqual((d.write("pwm", 2, 150), ec.log[n:]), (0, [(0x41, to_ec(150))]))
    def test_release_writes_only_the_mode_by_default(self):
        ec, d = mk()
        d.write("enable", 1, 1)
        n = len(ec.log)
        self.assertEqual((d.write("enable", 1, 2), ec.log[n:]), (0, [(0x30, 0)]))
        ec.sleep(100)
        self.assertEqual(ec.live[1], 22)
    def test_release_mode_2_reads_as_0_and_writes_only_the_mode(self):
        ec, d = mk(release_mode=(0, 2, 0, 0))
        d.write("enable", 1, 1)
        n = len(ec.log)
        self.assertEqual((d.write("enable", 1, 2), ec.log[n:]), (0, [(0x30, 0)]))
    def test_release_mode_1_writes_mode_1_only(self):
        ec, d = mk(release_mode=(0, 1, 0, 0))
        d.write("enable", 1, 1)
        n = len(ec.log)
        self.assertEqual((d.write("enable", 1, 2), ec.log[n:]), (0, [(0x30, 1)]))
    def test_release_mode_out_of_range_reads_as_0(self):
        ec, d = mk(release_mode=(0, -1, 5, 3))
        d.write("enable", 1, 1)
        n = len(ec.log)
        self.assertEqual((d.write("enable", 1, 2), d.pending[1], ec.log[n:]), (0, False, [(0x30, 0)]))
        d.write("enable", 2, 1)
        n = len(ec.log)
        self.assertEqual((d.write("enable", 2, 2), d.pending[2], ec.log[n:]), (0, False, [(0x40, 0)]))
    def test_stuck_fan_takeover_releases_and_returns_eio(self):
        ec, d = mk(FakeEC(stuck=[2]))
        self.assertEqual((d.write("enable", 2, 1), d.manual[2], d.armed, d.warns, ec.modes[2]), (-EIO, False, False, [WARN % 3], 0))
    def test_failed_mode_write_on_takeover_releases(self):
        ec, d = mk()
        real = ec.write
        def once(sub, v):
            if (sub, v) == (0x40, 2):
                ec.log.append((sub, v))
                return -ETIMEDOUT
            return real(sub, v)
        ec.write = once
        self.assertEqual((d.write("enable", 2, 1), d.manual[2], d.pending[2], d.warns, ec.log[-2:]),
                         (-ETIMEDOUT, False, False, [WARN % 3], [(0x40, 2), (0x40, 0)]))
    def test_no_cpu_curve_sub_is_ever_written(self):
        ec, d = mk(release_mode=(2, 1, 2, 0))
        for ch in range(4):
            d.write("enable", ch, 1)
            d.write("pwm", ch, 150)
            d.write("enable", ch, 2)
        self.assertTrue(ec.log)
        self.assertTrue({s for s, _ in ec.log} <= set(ALL_SUBS))
        self.assertFalse({0x23, 0x25, 0x27, 0x29} & {s for s, _ in ec.log})
    def test_verify_failures_restore(self):
        ec, d = mk(FakeEC(stuck=[2]))
        self.assertEqual(d.write("enable", 2, 1), -EIO)
        self.assertEqual((d.manual[2], ec.modes[2], d.warns, d.armed), (False, 0, [WARN % 3], False))
        ec, d = mk()
        d.write("enable", 1, 1)
        ec.stuck.add(1)
        self.assertEqual(d.write("pwm", 1, 150), -EIO)
        self.assertEqual((d.manual[1], ec.modes[1], ec.fixed[1], d.warns), (False, 0, to_ec(150), [WARN % 2]))
        ec.stuck.clear()
        d.write("enable", 1, 1)
        ec.fail.add(0x30)
        self.assertEqual((d.write("enable", 1, 2), d.read("enable", 1)), (-ETIMEDOUT, 1))
        self.assertEqual(d.warns[-1], f"pwm2: restoring the firmware value failed ({-ETIMEDOUT}), retrying every 10 s")
        ec, d = mk(FakeEC(auto_duty=(41, 255, 38, 40)))
        self.assertEqual((d.write("enable", 1, 1), ec.log), (-EIO, []))
    def test_failed_restore_retry_writes_mode_only(self):
        ec, d = mk()
        self.assertEqual((d.write("enable", 1, 1), d.write("pwm", 1, 100)), (0, 0))
        ec.fail.add(0x30)
        self.assertEqual((d.write("enable", 1, 2), d.manual[1], d.pending[1], d.read("enable", 1)), (-ETIMEDOUT, True, True, 1))
        ec.fail.clear()
        self.assertEqual(d.write("enable", 1, 1), -EBUSY)
        self.assertEqual((d.write("enable", 1, 2), ec.log[-1], d.manual[1]), (0, (0x30, 0), False))
    def test_watchdog_retries_failed_restore(self):
        ec, d = mk()
        d.write("enable", 1, 1)
        ec.fail.add(0x30)
        d.write("enable", 1, 2)
        ec.now += 10000
        d.tick()
        self.assertEqual((d.manual[1], d.pending[1], d.armed), (True, True, True))
        ec.fail.clear()
        ec.now += 10000
        d.tick()
        self.assertEqual((d.manual[1], d.pending[1], ec.log[-1], d.armed), (False, False, (0x30, 0), False))
    def test_pending_retry_waits_ten_seconds(self):
        ec, d = mk()
        d.write("enable", 1, 1)
        ec.fail.add(0x30)
        d.write("enable", 1, 2)
        n = len(ec.log)
        d.tick()
        ec.now += 9999
        d.tick()
        self.assertEqual(ec.log[n:], [])
        ec.now += 1
        d.tick()
        self.assertEqual(ec.log[n:], [(0x30, 0)])
        self.assertEqual(d.write("enable", 1, 2), -ETIMEDOUT)  # enable=2 retries at once
        self.assertEqual(len(ec.log) - n, 2)
    def test_pending_warns_once_and_logs_the_restore(self):
        ec, d = mk()
        d.write("enable", 1, 1)
        ec.fail.add(0x30)
        d.write("enable", 1, 2)
        for _ in range(3):
            ec.now += 10000
            d.tick()
        self.assertEqual(d.warns, [f"pwm2: restoring the firmware value failed ({-ETIMEDOUT}), retrying every 10 s"])
        ec.fail.clear()
        ec.now += 10000
        d.tick()
        self.assertEqual(d.warns[1:], ["pwm2: the firmware value is restored"])
    def test_pending_refuses_drive_and_takeover(self):
        ec, d = mk()
        d.write("enable", 1, 1)
        ec.fail.add(0x30)
        d.write("enable", 1, 2)
        n = len(ec.log)
        self.assertEqual((d.write("pwm", 1, 150), d.write("enable", 1, 1), ec.log[n:], d.read("enable", 1)), (-EBUSY, -EBUSY, [], 1))
    def test_restore_all_gives_up_after_three(self):
        ec, d = mk()
        d.write("enable", 1, 1)
        d.write("enable", 2, 1)
        ec.fail.add(0x30)
        n = len(ec.log)
        d.restore_all(True, True)
        self.assertEqual(d.manual, [False] * 4)
        self.assertEqual([w for w in ec.log[n:] if w[0] == 0x30], [(0x30, 0)] * 3)
        self.assertEqual((d.errs, ec.modes[2]), (["pwm2: left at its manual value, the firmware restore failed"], 0))
    def test_verify_ms_is_runtime_and_clamped(self):
        for param, waited in ((1, 500), (700, 700), (3000, 3000), (10**6, 10000)):
            ec, d = mk(FakeEC(stuck=[1]), verify_ms=param)
            self.assertEqual((d.write("enable", 1, 1), ec.now), (-EIO, waited))
    def test_watchdog(self):
        ec, d = mk(watchdog_s=30)
        d.write("enable", 1, 1)
        d.write("enable", 2, 1)
        ec.now += 20000
        d.write("pwm", 2, 150)
        ec.now += 9000
        d.tick()
        self.assertEqual(d.manual[1:3], [True, True])  # about 29 s old: not yet over the limit
        ec.now += 1500
        d.tick()
        self.assertEqual((d.manual[1:3], d.armed, ec.modes[1]), ([False, True], True, 0))
        ec.now += 31000
        d.tick()
        self.assertEqual((d.manual, d.armed, ec.modes[2]), ([False] * 4, False, 0))
    def test_allow_write_off_restores_first(self):
        ec, d = mk()
        for ch in (0, 1, 3):
            d.write("enable", ch, 1)
        n = len(ec.log)
        d.set_allow_write(False)
        self.assertEqual((d.manual, d.allow_write), ([False] * 4, False))
        self.assertEqual(ec.log[n:], [(0x20, 0), (0x30, 0), (0x50, 0)])  # restore bypasses allow_write
        self.assertEqual((d.write("enable", 1, 1), d.write("pwm", 1, 5)), (-EPERM, -EPERM))
        d.set_allow_write(True)
        self.assertEqual(d.write("enable", 1, 1), 0)
    def test_put_gate_and_restore_flag(self):  # held redundantly with the gate in write(): pinned on its own here
        ec, d = mk(allow_write=False)
        self.assertEqual((d.put(0x31, 100, FULL), ec.log), (-EPERM, []))
        d.manual[1] = True
        self.assertEqual((d.release(1), ec.log, d.manual[1]), (0, [(0x30, 0)], False))
    def test_restore_paths(self):
        for name in ("remove", "shutdown", "suspend"):
            ec, d = mk()
            for ch in range(4):
                d.write("enable", ch, 1)
            {"remove": lambda: d.restore_all(True, True), "shutdown": lambda: d.restore_all(True), "suspend": lambda: d.restore_all(False)}[name]()
            self.assertEqual((d.manual, d.armed, ec.modes[3]), ([False] * 4, False, 0), name)
            self.assertEqual(d.write("enable", 1, 1), 0 if name == "suspend" else -ENODEV, name)
    def test_fuzz(self):
        seeds = range(500)
        bad = [s for s in seeds if fuzz_seed(s)]
        print(f"\nfuzz: seeds run {len(seeds)}, failing {len(bad)} {bad[:5]}")
        self.assertEqual(bad, [])


def fuzz_seed(seed):
    """200 random operations; a failure description, or None when the invariants held throughout."""
    rng = random.Random(seed)
    ec, d = mk(FakeEC(stuck=[c for c in range(4) if rng.random() < 0.2]), allow_write=rng.random() < 0.8,
               watchdog_s=rng.choice([1, 5, 30, 400]), verify_ms=rng.choice([1, 700, 3000, 99999]),
               release_mode=[rng.choice([0, 1, 2, 7]) for _ in range(4)])
    for _ in range(200):
        n0, was, lw0, allow0, nr0 = len(ec.log), d.manual[:], d.last_write[:], d.allow_write, d.nr_writes
        ec.now += rng.choice([0, 0, 500, 2000, 10000, 40000, 400000])
        op = rng.choice(["enable"] * 4 + ["pwm"] * 5 + ["tick"] * 3 + ["suspend"] * 2 + ["allow"] * 2 + ["fault"] * 2 + ["end"] * (rng.random() < 0.02))
        ch, on = rng.randrange(4), rng.random() < 0.5
        val = None
        if op in ("enable", "pwm"):
            val = rng.choice([1, 1, 2, 2, 0, 3, -1] if op == "enable" else [0, 1, 101, 102, 150, 255, 256, -5])
            d.write(op, ch, val)
        elif op == "tick":
            d.tick()
        elif op == "suspend":
            d.restore_all(False)
        elif op == "allow":
            d.set_allow_write(on)
        elif op == "fault":
            ec.fail ^= {rng.choice(ALL_SUBS)}
        else:
            d.restore_all(True, on)
        for sub, v in ec.log[n0:]:  # I1, I2: only the eight subs; mode values 0-2, duty values 0-200
            if sub not in ALL_SUBS or v < 0 or v > (FIXED if sub in MODE_SUBS else FULL):
                return f"op {op}: write {sub:#x}={v}"
        if not allow0 and d.nr_writes != nr0:  # I5: nothing but a restore is written while allow_write is 0
            return f"op {op}: write while allow_write was 0"
        releasing = op in ("suspend", "tick", "end") or (op == "enable" and val == 2) or (op == "allow" and not on)
        if releasing and any(sub in DUTY_SUBS for sub, _ in ec.log[n0:]):  # I6: a release writes the mode sub only
            return f"op {op}: a release wrote a fixed duty sub"
        for c in range(4):
            if d.pending[c] and not d.manual[c]:
                return f"op {op}: pwm{c + 1} pending but not MANUAL"
            if d.manual[c] and not d.pending[c] and ec.modes[c] != FIXED:  # I3
                return f"op {op}: pwm{c + 1} MANUAL, not pending, EC mode {ec.modes[c]}"
            if not d.manual[c] and d.fw_mode[c] is not None and ec.modes[c] != d.fw_mode[c]:  # I4
                return f"op {op}: pwm{c + 1} FIRMWARE with EC mode {ec.modes[c]}, expected {d.fw_mode[c]}"
        if op in ("suspend", "end") and any(d.manual):
            return f"op {op}: a channel is still MANUAL"
        if op == "allow" and not d.allow_write and any(m and not q for m, q in zip(d.manual, d.pending)):  # only a failed restore stays
            return "allow_write off left a channel MANUAL"
        wd = min(300, max(5, d.watchdog_s)) * 1000
        if op == "tick" and any(d.manual[c] and not d.pending[c] and was[c] and ec.now > lw0[c] + wd for c in range(4)):
            return "a stale MANUAL channel survived the watchdog tick"
        if any(d.manual) and not d.armed:
            return f"op {op}: MANUAL with no watchdog armed"


class Tree:
    """A fake hwmon + module-parameter tree in a temp dir, with the ms_ec_ctl paths pointed at it."""
    def __init__(self, tmp, allow="Y", enable=2, pwm=(120, 130, 140, 150)):
        self.root = tmp
        self.d = os.path.join(tmp, "hwmon", "hwmon3")
        os.makedirs(os.path.join(tmp, "hwmon", "hwmon0"))
        os.makedirs(os.path.join(tmp, "params"))
        os.makedirs(self.d)
        self.put(os.path.join(tmp, "hwmon", "hwmon0", "name"), "coretemp")
        self.put(os.path.join(self.d, "name"), "ms_ec")
        for i in range(1, 5):
            self.put(os.path.join(self.d, f"pwm{i}"), str(pwm[i - 1]))
            self.put(os.path.join(self.d, f"pwm{i}_enable"), str(enable))
        for i, v in ((1, 1500), (2, 900), (3, 950)):
            self.put(os.path.join(self.d, f"fan{i}_input"), str(v))
        for i, v in ((1, 45000), (2, 40000), (3, 39000)):
            self.put(os.path.join(self.d, f"temp{i}_input"), str(v))
        for n, v in (("allow_write", allow), ("watchdog_s", "30"), ("verify_ms", "3000")):
            self.put(os.path.join(tmp, "params", n), v)
        self.conf, self.takeover = os.path.join(tmp, "etc", "fanctl.json"), os.path.join(tmp, "run", "takeover.json")
    @staticmethod
    def put(path, text):
        with open(path, "w") as f:
            f.write(text)
    def get(self, name):
        return self.get_path(os.path.join(self.d, name))
    def snapshot(self):
        paths = [os.path.join(r, f) for r, _, fs in os.walk(self.root) for f in fs]
        return {p: self.get_path(p) for p in paths}
    @staticmethod
    def get_path(path):
        with open(path) as f:
            return f.read()
    def ctl(self, cls=ctl.Ctl):
        return cls(os.path.join(self.root, "hwmon"), os.path.join(self.root, "params"), self.conf, self.takeover)
    def write_conf(self, floor):
        os.makedirs(os.path.dirname(self.conf), exist_ok=True)
        self.put(self.conf, json.dumps({"floor": floor}))


def raising(no):
    def boom(self, path, text):
        raise OSError(no, os.strerror(no))
    return boom


class CtlTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.t = Tree(tmp.name)
        self.c = self.t.ctl()
    def refused(self, fn, *args, text=""):
        with self.assertRaises(ctl.CtlError) as cm:
            fn(*args)
        self.assertIn(text, str(cm.exception))
    def test_channel_and_value_validation(self):
        self.assertEqual([self.c.channel(a) for a in ("1", "4", "cpu", "SYS1", "sys2", "pcie")], [1, 4, 1, 2, 3, 4])
        for bad in ("0", "5", "fan", "", "1.5"):
            self.refused(self.c.channel, bad, text="unknown channel")
        for bad in ("-1", "256", "1.5", "abc", "", "0x10", "1e2"):
            self.refused(self.c.set, "cpu", bad, text="VALUE")
        self.assertEqual(self.t.get("pwm1_enable"), "2")
    def test_get_is_read_only_and_complete(self):
        before = self.t.snapshot()
        data = self.c.get()
        self.assertEqual(before, self.t.snapshot())
        self.assertEqual([(c["name"], c["enable"], c["pwm"], c["rpm"]) for c in data["channels"]],
                         [("cpu", "firmware", 120, 1500), ("sys1", "firmware", 130, 900), ("sys2", "firmware", 140, 950),
                          ("pcie", "firmware", 150, None)])
        self.assertEqual((data["temps_c"]["cpu"], data["params"]), (45.0, {"allow_write": 1, "watchdog_s": 30, "verify_ms": 3000}))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(ctl.main(["get", "--json"], self.c), 0)
        self.assertEqual(json.loads(out.getvalue()), data)
    def test_set_refused_when_allow_write_is_off(self):
        self.t.put(os.path.join(self.t.root, "params", "allow_write"), "N")
        before = self.t.snapshot()
        self.refused(self.c.set, "sys1", "200", text="allow_write is 0")
        self.assertEqual(before, self.t.snapshot())
    def test_floor_from_file_is_shown_as_stock_and_never_enforced(self):
        self.t.write_conf({"sys1": 100})
        r = self.c.set("sys1", "99")  # below the stock 100: written as asked, the stock is shown
        self.assertEqual((self.t.get("pwm2_enable"), self.t.get("pwm2"), r["pwm"], r["stock"]), ("1", "99", 99, 100))
        self.t.write_conf({"sys1": 150})
        self.assertEqual(self.c.set("sys1", "120")["stock"], 150)
        self.t.write_conf({"sys1": 90})
        self.assertEqual(self.c.set("sys1", "120")["pwm"], 120)
    def test_stock_from_takeover_reading_is_shown_and_never_enforced(self):
        r = self.c.set("sys1", "129")  # below the stock 130: written as asked
        self.assertEqual((r["pwm"], r["stock"]), (129, 130))
        self.assertEqual(json.loads(self.t.get_path(self.t.takeover)), {"sys1": 130})
        self.assertEqual(self.c.set("sys1", "131")["stock"], 130)  # reused while manual, not re-read
        self.assertEqual(self.c.set("sys1", "125")["pwm"], 125)
        os.remove(self.t.takeover)
        r = self.c.set("sys1", "200")  # no stock reading is left: still written, with no stock to show
        self.assertEqual((r["pwm"], r["stock"]), (200, None))
    def test_file_floor_beats_takeover_and_bad_file_is_refused(self):
        self.t.write_conf({"cpu": 50})
        self.assertEqual(self.c.set("cpu", "60")["stock"], 50)
        self.t.put(self.t.conf, "{not json")
        self.refused(self.c.set, "sys2", "250", text="cannot read")
        self.t.write_conf({"sys2": "high"})
        self.refused(self.c.set, "sys2", "250", text="floor for sys2")
    def test_set_prints_the_watchdog_hold(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(ctl.main(["set", "sys1", "200"], self.c), 0)
        self.assertIn("the value holds for 30 s unless written again", out.getvalue())
    def test_auto_hands_back_and_forgets_stock(self):
        self.c.set("sys1", "200")
        self.c.set("pcie", "200")
        writes = []
        c = self.t.ctl(type("Spy", (ctl.Ctl,), {"_put_raw": lambda s, p, x: (writes.append((os.path.basename(p), x)), ctl.Ctl._put_raw(s, p, x))[1]}))
        self.assertEqual(c.auto("all"), list(ctl.NAMES))
        self.assertEqual(writes, [("pwm2_enable", "2"), ("pwm4_enable", "2")])  # firmware channels get no write
        self.assertEqual(json.loads(self.t.get_path(self.t.takeover)), {})
        self.assertEqual(self.c.get()["channels"][1]["enable"], "firmware")
    def test_errno_mapping(self):
        def failing(no):
            def boom(s, p, x):
                raise OSError(no, os.strerror(no))
            return self.t.ctl(type("Boom", (ctl.Ctl,), {"_put_raw": boom}))
        want = {errno.EPERM: "allow_write is 0", errno.EBUSY: "firmware control", errno.EIO: "back to the firmware",
                errno.EACCES: "run as root", errno.ENODEV: "shutting down"}
        for no, text in want.items():
            self.refused(failing(no).set, "sys1", "200", text=text)
        self.c.set("cpu", "200")
        self.refused(failing(errno.EBUSY).auto, "cpu", text="still owed")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(ctl.main(["set", "9", "5"], self.c), 1)
        self.assertIn("unknown channel", err.getvalue())
    def test_set_on_a_pending_channel_says_a_restore_is_owed(self):
        self.t.put(os.path.join(self.t.d, "pwm2_enable"), "1")
        self.t.write_conf({"sys1": 100})
        self.refused(self.t.ctl(type("Busy", (ctl.Ctl,), {"_put_raw": raising(errno.EBUSY)})).set, "sys1", "200", text="a firmware restore is owed")
    def test_auto_on_a_pending_channel_says_the_restore_is_still_owed(self):
        self.t.put(os.path.join(self.t.d, "pwm2_enable"), "1")
        self.refused(self.t.ctl(type("Fail", (ctl.Ctl,), {"_put_raw": raising(errno.ETIMEDOUT)})).auto, "sys1", text="restore failed and is still owed")
    def test_auto_with_allow_write_off_says_it_did_not_retry(self):
        self.t.put(os.path.join(self.t.d, "pwm2_enable"), "1")
        self.refused(self.t.ctl(type("Off", (ctl.Ctl,), {"_put_raw": raising(errno.EPERM)})).auto, "sys1", text="this did not retry the restore")
    def test_param_subcommand_range_checks(self):
        for name, bad in (("allow_write", "2"), ("watchdog_s", "4"), ("watchdog_s", "301"), ("verify_ms", "499"),
                          ("verify_ms", "10001"), ("verify_ms", "x"), ("min_pwm", "100"), ("failsafe_c", "85")):
            before = self.t.snapshot()
            self.refused(self.c.set_param, name, bad, text="")
            self.assertEqual(before, self.t.snapshot())
        self.assertEqual([self.c.set_param("watchdog_s", "5"), self.c.set_param("verify_ms", "10000"), self.c.set_param("allow_write", "0")], [5, 10000, 0])
        self.assertEqual([self.c.param(n) for n in ctl.PARAMS], [0, 5, 10000])
