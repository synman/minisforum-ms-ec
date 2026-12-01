"""Tests for the boardctl ec plugin: floor math against fanhold's tables, XRAM discipline, the actuator calls,
the core under an empty manage list, the core invariant fuzz, and ms_ec_ctl's live floor."""
import builtins
import contextlib
import errno
import io
import json
import math
import os
import random
import shutil
import sys
import tempfile
import time
import unittest
from fractions import Fraction
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, "..", "..", "..", ".."))
USERSPACE = os.path.join(REPO, "userspace")
PLUGINS = os.path.dirname(HERE)
for path in (REPO, USERSPACE):
    if path not in sys.path:
        sys.path.insert(0, path)

import ms_ec_ctl as ctl  # noqa: E402
from userspace.boardctl import core as core_mod  # noqa: E402
from userspace.boardctl.plugins import ec as ecmod  # noqa: E402
from userspace.boardctl.plugins.ec import EcPlugin  # noqa: E402

real_open = builtins.open
real_replace = os.replace
ADDRS = [0x032A, 0x032E, 0x0428, 0x0429, 0x042A, 0x042B, 0x0443]
PCIE = list(range(0x0590, 0x0598)) + list(range(0x05B0, 0x05C0))
ALL = ADDRS + PCIE
WINDOWS = {0x0320, 0x0420, 0x0440, 0x0590, 0x05B0}
# EC 0.19 tables, copied from fanhold.py for the expected values (the reference below shares no code with the plugin)
REF_CPU_HI = [(25, 0, 0), (44, 22, 32), (50, 42, 40), (68, 48, 60), (72, 63, 76), (81, 69, 90), (89, 78, 104), (93, 86, 112), (100, 92, 200)]
REF_CPU_LO = [(25, 0, 0), (44, 22, 30), (50, 42, 30), (68, 48, 34), (72, 63, 40), (81, 69, 48), (89, 78, 52), (93, 86, 55), (100, 93, 200)]
REF_SYS2_HI = [(25, 0, 0), (44, 22, 30), (50, 42, 34), (68, 48, 40), (72, 63, 50), (81, 69, 62), (86, 78, 76), (93, 83, 96), (100, 92, 200)]
REF_SYS2_LO = [(25, 0, 0), (46, 22, 30), (56, 42, 34), (62, 53, 40), (72, 59, 48), (81, 69, 52), (86, 78, 56), (93, 83, 60), (100, 92, 200)]
REF_SYS1 = [(25, 0, 0), (51, 20, 22), (55, 48, 34), (91, 52, 50), (100, 90, 66), (255, 90, 200)]


def private_plugins(parent, *names):
    """A plugins_dir holding copies of only the named plugin directories, never the real one."""
    dest = os.path.join(parent, "plugins")
    for name in names:
        shutil.copytree(os.path.join(PLUGINS, name), os.path.join(dest, name),
                        ignore=shutil.ignore_patterns("test_*.py", "__pycache__"))
    return dest


def dump_text(mem):
    """Render addresses as debugfs xram rows: 'XXXX:' then 16 hex bytes per 16-byte row."""
    lines = []
    for row in sorted({a & ~0xF for a in mem}):
        cells = [mem.get(row + i, 0) for i in range(16)]
        lines.append(f"{row:04X}:" + "".join(f" {c:02X}" for c in cells) + "\n")
    return "".join(lines)


def ref_edge(table, t):
    duty = None
    for _, down, d in table:
        if down <= t:
            duty = d
    return duty


def ref_hw(ec):
    p = math.ceil(Fraction(ec * 255, 200))
    while p < 255 and (p * 200 + 127) // 255 < ec:
        p += 1
    return min(p, 255)


def ref_floors(x):
    """Expected floors for inputs x (EC address -> byte, plus 'b1'/'b2' board temps in C)."""
    hi = (x[0x032E] ^ 0xB0) != 0
    board = max(x["b1"], x["b2"])
    cpu = ref_edge(REF_CPU_HI if hi else REF_CPU_LO, max(x[0x032A], x[0x0428]))
    sys1 = ref_edge(REF_SYS1, max(x[0x0429], board))
    sys2 = ref_edge(REF_SYS2_HI if hi else REF_SYS2_LO, max(x[0x032A], x[0x042A]))
    pcie = [(x[0x05B0 + i], x[0x058F + i] if i else 0, x[0x05B7 + i] if i else 0) for i in range(9)]
    pd = ref_edge(pcie, max(x[0x032A], x[0x042B]))
    if x[0x0443] > 0:
        pd = 0x28
    ec = {"pwm1": max(cpu, 0x1A) if cpu else 0, "pwm2": max(sys1, 0x16) if sys1 else 0,
          "pwm3": max(sys2, 0x1A) if sys2 else 0, "pwm4": max(pd, 0x28) if pd else 0}
    return {k: ref_hw(v) for k, v in ec.items()}


def inputs(t, sel, f43, rng):
    x = {0x032A: t, 0x032E: sel, 0x0428: t - 5, 0x0429: t + 1, 0x042A: t - 2, 0x042B: t + 2, 0x0443: f43 * 3}
    x.update({a: rng.randrange(0, 256) for a in PCIE})
    x["b1"], x["b2"] = t - 1, t + 3
    return x


def prefixed(readings):
    return {f"ec/{k}": v for k, v in readings.items()}


class Tree:
    """A fake root: an ms_ec hwmon, its parameters, the debugfs xram dump and the DMI file."""

    def __init__(self, root):
        self.root = root
        self.put("sys/class/hwmon/hwmon7/name", "ms_ec\n")
        self.put("sys/module/ms_ec/parameters/allow_write", "Y\n")
        self.put("sys/module/ms_ec/parameters/xram_base", "0x1900")
        self.put("sys/class/dmi/id/ec_firmware_release", "0.19\n")
        for i in range(1, 5):
            self.put(f"sys/class/hwmon/hwmon7/pwm{i}", "100\n")
            self.put(f"sys/class/hwmon/hwmon7/pwm{i}_enable", "2\n")
        for n in (1, 2, 3):
            self.put(f"sys/class/hwmon/hwmon7/fan{n}_input", "1200\n")
        self.temps(45, 40, 41)
        self.xram({a: 0 for a in ALL})

    def put(self, rel, text):
        path = os.path.join(self.root, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(text)

    def get(self, rel):
        with open(os.path.join(self.root, rel)) as f:
            return f.read().strip()

    def temps(self, cpu, b1, b2):
        for n, c in ((1, cpu), (2, b1), (3, b2)):
            self.put(f"sys/class/hwmon/hwmon7/temp{n}_input", f"{c * 1000}\n")

    def xram(self, mem):
        self.put("sys/kernel/debug/ms_ec/xram", dump_text(mem))

    def plugin(self, clock=time.monotonic):
        return EcPlugin(root=self.root, clock=clock)


class Recorder:
    """Wraps a write-mode file so the text written is logged."""

    def __init__(self, f, path, log):
        self.f, self.path, self.log = f, path, log

    def write(self, text):
        self.log.append((self.path, text))
        return self.f.write(text)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.f.close()
        return False


class SpyLock:
    def __init__(self):
        self.held = self.entries = 0

    def __enter__(self):
        self.held += 1
        self.entries += 1
        return self

    def __exit__(self, *exc):
        self.held -= 1
        return False


class FakeClock:
    """A monotonic clock the test advances by hand."""
    now = 1000.0

    def __call__(self):
        return self.now


class FailWrite(Recorder):
    """A Recorder whose write of one text raises EIO, as a failed xram window select would."""

    def __init__(self, f, path, log, bad):
        super().__init__(f, path, log)
        self.bad = bad

    def write(self, text):
        if text == self.bad:
            raise OSError(errno.EIO, "xram window select failed")
        return super().write(text)


def base_writer(log, bad=None):
    """An open() wrapper logging every xram_base write to log; writing the text bad raises EIO."""
    def wrapped(path, mode="r", *a, **kw):
        f = real_open(path, mode, *a, **kw)
        if "w" not in mode or not str(path).endswith("xram_base"):
            return f
        return FailWrite(f, str(path), log, bad)
    return wrapped


class EcTests(unittest.TestCase):
    def tree(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        return Tree(d)

    def config(self, manage):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        path = os.path.join(d, "config.json")
        with open(path, "w") as f:
            json.dump({"plugins_dir": private_plugins(d, "ec"), "manage": manage,
                       "journal": os.path.join(d, "journal.jsonl")}, f)
        return path

    def test_floor_matches_fanhold_tables(self):
        t = self.tree()
        clock = FakeClock()
        p = t.plugin(clock)
        rng = random.Random(7)
        for temp in range(20, 101):
            for sel in (0x00, 0xB0):
                for f43 in (0, 1):
                    with self.subTest(t=temp, sel=sel, f43=f43):
                        clock.now += ecmod.TABLE_TTL_S + 1  # fresh PCIE bytes every case, so each case re-reads the tables
                        x = inputs(temp, sel, f43, rng)
                        t.xram({a: x[a] for a in ALL})
                        t.temps(temp, x["b1"], x["b2"])
                        readings = prefixed(p.read())
                        for aid, want in ref_floors(x).items():
                            self.assertEqual(p.floor(aid, readings), want, aid)

    def test_floor_none_unless_ec_0_19(self):
        t = self.tree()
        p = t.plugin()
        readings = prefixed(p.read())
        self.assertIsInstance(p.floor("pwm1", readings), int)
        for text in ("0.20\n", "1.19\n", "0.190\n"):
            t.put("sys/class/dmi/id/ec_firmware_release", text)
            self.assertIsNone(p.floor("pwm1", readings), text)
        os.remove(os.path.join(t.root, "sys/class/dmi/id/ec_firmware_release"))
        self.assertIsNone(p.floor("pwm1", readings))

    def test_floor_none_on_missing_input(self):
        t = self.tree()
        p = t.plugin()
        for name in [f"ec_{a:04x}" for a in ADDRS] + ["temp_board", "temp_board2"]:
            readings = prefixed(p.read())
            readings[f"ec/{name}"] = None
            with self.subTest(name=name):
                self.assertIsNone(p.floor("pwm1", readings))
                self.assertIsNone(p.floor("pwm4", readings))

    def test_floor_none_retracts_published_floors(self):
        t = self.tree()
        p = t.plugin()
        readings = prefixed(p.read())
        self.assertIsInstance(p.floor("pwm1", readings), int)
        live = json.loads(t.get("run/ms-ec/floor.json"))
        self.assertTrue({"pwm1", "pwm2", "pwm3", "pwm4"} <= set(live))
        t.put("sys/class/dmi/id/ec_firmware_release", "0.20\n")
        self.assertIsNone(p.floor("pwm1", readings))
        after = json.loads(t.get("run/ms-ec/floor.json"))
        self.assertEqual([k for k in after if k.startswith("pwm")], [])
        t.put("sys/class/dmi/id/ec_firmware_release", "0.19\n")
        self.assertIsInstance(p.floor("pwm1", readings), int)
        readings["ec/ec_032a"] = None
        self.assertIsNone(p.floor("pwm2", readings))
        after = json.loads(t.get("run/ms-ec/floor.json"))
        self.assertEqual([k for k in after if k.startswith("pwm")], [])

    def test_floor_published_atomically(self):
        t = self.tree()
        p = t.plugin()
        readings = prefixed(p.read())
        seen = []

        def spy(src, dst):
            with real_open(src) as f:
                seen.append((src, dst, json.load(f)))  # the temp file must already be complete JSON
            real_replace(src, dst)

        with mock.patch.object(os, "replace", side_effect=spy):
            value = p.floor("pwm2", readings)
        self.assertEqual(len(seen), 1)
        src, dst, body = seen[0]
        self.assertNotEqual(src, dst)
        self.assertEqual(dst, os.path.join(t.root, "run/ms-ec/floor.json"))
        self.assertEqual(body["pwm2"], value)
        self.assertTrue({"pwm1", "pwm2", "pwm3", "pwm4", "ts"} <= set(body))
        self.assertAlmostEqual(body["ts"], time.time(), delta=5)
        self.assertEqual(json.loads(t.get("run/ms-ec/floor.json")), body)
        self.assertFalse(os.path.exists(dst + ".tmp"))

    def test_xram_base_restored_on_error(self):
        t = self.tree()
        p = t.plugin()
        t.put("sys/module/ms_ec/parameters/xram_base", "0x0000")
        os.remove(os.path.join(t.root, "sys/kernel/debug/ms_ec/xram"))
        r = p.read()
        self.assertIsNone(r["ec_032a"])
        self.assertIsNone(r["ec_05b0"])
        self.assertEqual(r["pwm1"], 100)
        self.assertEqual(t.get("sys/module/ms_ec/parameters/xram_base"), "0x1900")

    def test_xram_reads_hold_one_lock(self):
        t = self.tree()
        p = t.plugin()
        spy = SpyLock()
        unheld = []

        def wrapped(path, mode="r", *a, **kw):
            if "w" in mode and str(path).endswith("xram_base") and spy.held == 0:
                unheld.append(str(path))
            return real_open(path, mode, *a, **kw)

        with mock.patch.object(ecmod, "_XRAM_LOCK", spy), mock.patch.object(builtins, "open", wrapped):
            p.read()
        self.assertEqual(spy.entries, 1)
        self.assertEqual(spy.held, 0)
        self.assertEqual(unheld, [])

    def test_table_windows_read_at_most_every_60s(self):
        t = self.tree()
        clock = FakeClock()
        p = t.plugin(clock)
        writes, seen = [], []
        with mock.patch.object(builtins, "open", base_writer(writes)):
            for offset in (0, 30, 59, 60, 90, 120):
                clock.now = 1000.0 + offset
                del writes[:]
                p.read()
                seen.append(sorted({int(text, 16) for _, text in writes if text != "0x1900"}))
        every, inputs_only = sorted(WINDOWS), sorted(ecmod.INPUT_WINDOWS)
        self.assertEqual(seen, [every, inputs_only, inputs_only, every, inputs_only, every])

    def test_input_windows_read_every_call(self):
        t = self.tree()
        clock = FakeClock()
        p = t.plugin(clock)
        writes = []
        with mock.patch.object(builtins, "open", base_writer(writes)):
            p.read()  # the first read also fills the table cache
            for offset in (1, 2):  # inside the same table interval
                clock.now = 1000.0 + offset
                t.xram({**{a: 0 for a in ALL}, 0x032A: 10 + offset})
                del writes[:]
                r = p.read()
                self.assertEqual(r["ec_032a"], 10 + offset)
                self.assertEqual(sorted({int(text, 16) for _, text in writes if text != "0x1900"}),
                                 sorted(ecmod.INPUT_WINDOWS))

    def test_failed_table_reread_drops_cache(self):
        t = self.tree()
        clock = FakeClock()
        p = t.plugin(clock)
        t.xram({**{a: 0 for a in ALL}, 0x0590: 0x5A})
        p.read()
        self.assertEqual(p._tables[0x0590][0], 0x5A)

        clock.now = 1061.0  # the 60 s interval has lapsed: this read re-reads the tables, and that re-read fails
        with mock.patch.object(builtins, "open", base_writer([], hex(0x0590))):
            r = p.read()
        self.assertEqual(p._tables, {})  # the stale bytes are dropped, not kept
        self.assertIsNotNone(r["ec_032a"])  # the input windows still read
        clock.now = 1062.0
        p.read()
        self.assertEqual(p._tables, {})  # no retry inside 60 s of the failed attempt
        clock.now = 1122.0
        p.read()
        self.assertEqual(p._tables[0x0590][0], 0x5A)

    def test_floor_publishes_once_per_tick(self):
        t = self.tree()
        p = t.plugin()
        published = []

        def spy(src, dst):
            published.append(dst)
            real_replace(src, dst)

        floor_file = os.path.join(t.root, ecmod.FLOOR_FILE)
        readings = prefixed(p.read())
        with mock.patch.object(os, "replace", side_effect=spy):
            values = [p.floor(aid, readings) for aid in ("pwm1", "pwm2", "pwm3", "pwm4")]
            self.assertEqual(published, [floor_file])
            live = json.loads(t.get(ecmod.FLOOR_FILE))
            self.assertEqual(values, [live[k] for k in ("pwm1", "pwm2", "pwm3", "pwm4")])
            p.floor("pwm1", prefixed(p.read()))  # the next tick's readings dict publishes again
        self.assertEqual(published, [floor_file, floor_file])

    def test_reads_only_named_windows(self):
        t = self.tree()
        p = t.plugin()
        opened, writes = [], []

        def wrapped(path, mode="r", *a, **kw):
            opened.append(str(path))
            f = real_open(path, mode, *a, **kw)
            return Recorder(f, str(path), writes) if "w" in mode else f

        with mock.patch.object(builtins, "open", wrapped):
            p.read()
        debug = {path for path in opened if "sys/kernel/debug" in path}
        self.assertEqual(debug, {os.path.join(t.root, "sys/kernel/debug/ms_ec/xram")})
        bases = {int(text, 16) for path, text in writes if path.endswith("xram_base") and text != "0x1900"}
        self.assertEqual(bases, WINDOWS)

    def test_claim_refused_when_allow_write_off(self):
        t = self.tree()
        from userspace.boardctl.plugin import OwnerActive
        t.put("sys/module/ms_ec/parameters/allow_write", "N\n")
        with self.assertRaisesRegex(OwnerActive, "allow_write"):
            t.plugin().claim("pwm1")
        self.assertEqual(t.get("sys/class/hwmon/hwmon7/pwm1_enable"), "2")

    def test_ebusy_propagates(self):
        t = self.tree()
        p = t.plugin()

        def wrapped(path, mode="r", *a, **kw):
            if "w" in mode and str(path).endswith("pwm1"):
                raise OSError(errno.EBUSY, "Device or resource busy")
            return real_open(path, mode, *a, **kw)

        with mock.patch.object(builtins, "open", wrapped):
            with self.assertRaises(OSError) as caught:
                p.write("pwm1", 120)
        self.assertEqual(caught.exception.errno, errno.EBUSY)

    def test_release_writes_firmware(self):
        t = self.tree()
        t.put("sys/class/hwmon/hwmon7/pwm2_enable", "1\n")
        t.plugin().release("pwm2")
        self.assertEqual(t.get("sys/class/hwmon/hwmon7/pwm2_enable"), "2")

    def test_runs_under_core_with_empty_manage(self):
        t = self.tree()
        c = core_mod.Core(self.config(manage=[]))
        c.plugins["ec"].root = t.root
        c.tick()
        self.assertEqual(c.state["ec"], "running")
        self.assertEqual(c.claims, {})
        # Floors are computed and published for every actuator, managed or not; nothing is claimed.
        self.assertEqual(sorted(c.floors), ["ec/pwm1", "ec/pwm2", "ec/pwm3", "ec/pwm4"])
        with open(os.path.join(t.root, "run/ms-ec/floor.json")) as f:
            published = json.load(f)
        self.assertEqual({k: published[k] for k in ("pwm1", "pwm2", "pwm3", "pwm4")},
                         {k.split("/")[1]: v for k, v in c.floors.items()})
        self.assertEqual(c.readings["ec/pwm1"], 100)
        self.assertIsNotNone(c.readings["ec/ec_032a"])
        self.assertIsNotNone(c.readings["ec/temp_cpu"])

    def test_core_never_writes_below_ec_floor(self):
        t = self.tree()
        c = core_mod.Core(self.config(manage=["ec/pwm1", "ec/pwm2", "ec/pwm3"]))
        plug = c.plugins["ec"]
        plug.root = t.root
        real_write, log = plug.write, []

        def rec(aid, value):
            log.append((f"ec/{aid}", value))
            return real_write(aid, value)

        plug.write = rec
        writes = 0
        for seed in range(200):
            rng = random.Random(seed)
            for _ in range(3):
                t.temps(rng.randrange(20, 101), rng.randrange(20, 101), rng.randrange(20, 101))
                mem = {a: rng.randrange(0, 111) for a in ALL}
                mem[0x032E] = rng.choice([0x00, 0xB0, rng.randrange(256)])
                mem[0x0443] = rng.randrange(2)
                t.xram(mem)
                del log[:]
                c.tick()
                for key in ("ec/pwm1", "ec/pwm2", "ec/pwm3"):
                    self.assertIsNotNone(c.floors.get(key), f"seed {seed}: no floor for {key}")
                # the fans have no target, so the firmware owns them: nothing is claimed or written, floors are still read
                self.assertEqual(log, [], f"seed {seed}: a firmware-owned fan with no target was written")
                self.assertEqual(c.claims, {}, f"seed {seed}: a firmware-owned fan with no target was claimed")
                writes += len(log)
        self.assertEqual(writes, 0)

    def test_core_target_writes_equal_the_target_in_force(self):
        """Random targets are set and cleared on pwm1 to pwm3: each written value is the target in force, a key with no
        target is never written, and a cleared key is released."""
        t = self.tree()
        keys = ["ec/pwm1", "ec/pwm2", "ec/pwm3"]
        c = core_mod.Core(self.config(manage=keys))
        plug = c.plugins["ec"]
        plug.root = t.root
        real_write, log = plug.write, []

        def rec(aid, value):
            log.append((f"ec/{aid}", value))
            return real_write(aid, value)

        plug.write = rec
        rng = random.Random(7)
        writes = 0
        for step in range(300):
            roll = rng.random()
            key = rng.choice(keys)
            if roll < 0.4:
                act = c.acts["ec"][key.split("/")[1]]
                c.set(key, rng.randint(act.min, act.max), "fuzz")
            elif roll < 0.6:
                c.clear(key, "fuzz")
            t.temps(rng.randrange(20, 101), rng.randrange(20, 101), rng.randrange(20, 101))
            mem = {a: rng.randrange(0, 111) for a in ALL}
            mem[0x032E] = rng.choice([0x00, 0xB0, rng.randrange(256)])
            mem[0x0443] = rng.randrange(2)
            t.xram(mem)
            del log[:]
            c.tick()
            target = {k: c.overrides[k][0] if k in c.overrides else c.cfg["targets"].get(k) for k in keys}
            for k, value in log:
                self.assertEqual(value, target[k], f"step {step}: {k} written {value} with target in force {target[k]}")
                writes += 1
            for k in keys:
                if target[k] is None:
                    self.assertNotIn(k, c.claims, f"step {step}: {k} has no target and is still claimed")
                    self.assertNotIn(k, [name for name, _ in log], f"step {step}: {k} has no target and was written")
        self.assertGreater(writes, 0, "no write happened, so the fuzz is vacuous")

    def test_core_tests_use_private_plugins_dir(self):
        seen = []
        real_init = core_mod.Core.__init__

        def spy(obj, config_path, *args, **kwargs):
            with open(config_path) as f:
                seen.append(os.path.realpath(json.load(f).get("plugins_dir", PLUGINS)))
            return real_init(obj, config_path, *args, **kwargs)

        with mock.patch.object(core_mod.Core, "__init__", spy):
            for name in unittest.TestLoader().getTestCaseNames(EcTests):
                if name != "test_core_tests_use_private_plugins_dir":
                    EcTests(name).run(unittest.TestResult())
        self.assertTrue(seen, "no Core was built, so the guard is vacuous")
        self.assertNotIn(os.path.realpath(PLUGINS), seen)


class FirmwareOwnedFanTests(unittest.TestCase):
    def test_the_ec_plugin_offers_a_fresh_read_to_get(self):
        self.assertIs(ec_mod.EcPlugin.fresh_read, True) if False else self.assertTrue(getattr(__import__("userspace.boardctl.plugins.ec", fromlist=["EcPlugin"]).EcPlugin, "fresh_read", False))

    def test_all_four_fan_actuators_are_firmware_owned_when_untargeted(self):
        acts = EcPlugin().actuators()
        self.assertEqual([(a.id, a.untargeted) for a in acts],
                         [("pwm1", "firmware"), ("pwm2", "firmware"), ("pwm3", "firmware"), ("pwm4", "firmware")])


class LiveFloorTests(unittest.TestCase):
    def ctl_for(self, live_body):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        os.makedirs(os.path.join(d, "hw", "hwmon0"))
        with open(os.path.join(d, "hw", "hwmon0", "name"), "w") as f:
            f.write("ms_ec\n")
        for i in range(1, 5):
            for name, text in ((f"pwm{i}", "100"), (f"pwm{i}_enable", "2")):
                with open(os.path.join(d, "hw", "hwmon0", name), "w") as f:
                    f.write(text)
        os.makedirs(os.path.join(d, "params"))
        with open(os.path.join(d, "params", "allow_write"), "w") as f:
            f.write("1\n")
        live = os.path.join(d, "floor.json")
        if live_body is not None:
            with open(live, "w") as f:
                json.dump(live_body, f)
        return ctl.Ctl(hwmon_root=os.path.join(d, "hw"), params=os.path.join(d, "params"),
                       conf=os.path.join(d, "none.json"), takeover=os.path.join(d, "takeover.json"),
                       live_floor=live)

    def test_ctl_shows_live_floor_as_stock_and_writes_below_it(self):
        c = self.ctl_for({"pwm2": 150, "ts": time.time()})
        result = c.set("sys1", 120)  # below the live stock 150: written as asked, the stock is shown
        self.assertEqual((result["stock"], result["pwm"]), (150, 120))

    def test_ctl_ignores_stale_live_floor(self):
        c = self.ctl_for({"pwm2": 150, "ts": time.time() - 60})
        self.assertEqual(c.set("sys1", 120)["stock"], 100)

    def test_ctl_warns_on_unreadable_live_floor(self):
        c = self.ctl_for(None)
        with open(c.live_path, "w") as f:
            f.write("{not json")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            result = c.set("sys1", 120)
        self.assertEqual(result["stock"], 100)
        lines = err.getvalue().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertIn("ignoring unreadable", lines[0])


if __name__ == "__main__":
    unittest.main()
