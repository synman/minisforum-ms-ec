"""thermal tests: fake sysfs thermal trees only; no real sysfs writes, no systemd."""
import json
import os
import random
import shutil
import tempfile
import unittest
from unittest import mock

from userspace.boardctl.core import Core
from userspace.boardctl.plugin import OwnerActive, Refused
from userspace.boardctl.plugins import thermal as thermal_mod
from userspace.boardctl.plugins.thermal import ThermalPlugin
from userspace.boardctl.seed_parts import in_parts

NAME = "thermal"
MODULE = "userspace.boardctl.plugins.thermal"
REAL_PUT = thermal_mod._put
PLUGINS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
SYS = "sys/class/thermal"
SAVED = "var/lib/boardctl/thermal-saved.json"
INT32 = (-2147483648, 2147483647)
# cooling devices by kernel number: (type, max_state, bound zone dirs by link). Kernel number 10 pins the numeric order.
CDEVS = {0: ("Fan", 1), 1: ("Processor", 3), 2: ("Processor", 3), 3: ("Fan", 1), 4: ("intel_powerclamp", 100),
         5: ("iwlwifi", 19), 10: ("Processor", 3)}
# zones by kernel number: (type, mode, trip temps, trips mode, cooling devices bound)
ZONES = {0: ("acpitz", "enabled", [90000], 0o444, [1]),
         1: ("INT3400 Thermal", "disabled", [0], 0o444, [2]),
         2: ("TCPU", "enabled", [95000], 0o444, [3]),
         3: ("TCPU_PCI", "enabled", [95000], 0o444, []),
         4: ("iwlwifi_1", "enabled", [100000], 0o444, [5]),
         5: ("x86_pkg_temp", "enabled", [-274000, -274000], 0o644, [])}


def put(path, text, mode=None):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(f"{text}\n")
    if mode is not None:
        os.chmod(path, mode)


def read_int(path):
    with open(path) as f:
        return int(f.read())


def make_zone(root, n, kind, mode, temps, trip_mode, bound):
    d = os.path.join(root, SYS, f"thermal_zone{n}")
    put(os.path.join(d, "type"), kind)
    put(os.path.join(d, "mode"), mode)
    for k, temp in enumerate(temps):
        put(os.path.join(d, f"trip_point_{k}_temp"), temp, trip_mode)
        put(os.path.join(d, f"trip_point_{k}_type"), "passive", 0o444)
    for j, c in enumerate(bound):
        os.symlink(os.path.join("..", f"cooling_device{c}"), os.path.join(d, f"cdev{j}"))


def make_tree(root):
    for n, (kind, top) in CDEVS.items():
        d = os.path.join(root, SYS, f"cooling_device{n}")
        put(os.path.join(d, "type"), kind)
        put(os.path.join(d, "max_state"), top)
        put(os.path.join(d, "cur_state"), 0)
    for n, spec in ZONES.items():
        make_zone(root, n, *spec)
    return root


def cdev_file(root, n):
    return os.path.join(root, SYS, f"cooling_device{n}", "cur_state")


def trip_file(root, zone, k):
    return os.path.join(root, SYS, f"thermal_zone{zone}", f"trip_point_{k}_temp")


def saved(root):
    with open(os.path.join(root, SAVED)) as f:
        return json.load(f)


def fake(root):
    return ThermalPlugin(root=root)


def private_plugins(parent):
    dest = os.path.join(parent, "plugins")
    shutil.copytree(os.path.join(PLUGINS_DIR, "thermal"), os.path.join(dest, "thermal"),
                    ignore=shutil.ignore_patterns("test_*.py", "__pycache__"))
    return dest


def write_config(tmp, manage, targets=None):
    doc = {"plugins_dir": private_plugins(tmp), "plugins": {NAME: {"enabled": True}},
           "journal": os.path.join(tmp, "journal.jsonl"), "socket": os.path.join(tmp, "boardctl.sock"),
           "manage": manage, "targets": targets or {}}
    path = os.path.join(tmp, "config.json")
    with open(path, "w") as f:
        json.dump(doc, f)
    return path


def journal_events(tmp):
    with open(os.path.join(tmp, "journal.jsonl")) as f:
        return [json.loads(line) for line in f if line.strip()]


CDEV_KEYS = ("cdev_fan_0_state", "cdev_processor_0_state", "cdev_processor_1_state", "cdev_fan_1_state",
             "cdev_intel_powerclamp_0_state", "cdev_iwlwifi_0_state", "cdev_processor_2_state")


class ThermalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="thermal")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.root = make_tree(self.tmp)

    def acts(self):
        return {a.id: a for a in fake(self.root).actuators()}

    def test_cdev_keys_use_type_slug_and_numeric_rank_by_kernel_number(self):
        acts = self.acts()
        self.assertEqual([k for k in acts if k.startswith("cdev_")], sorted(CDEV_KEYS))
        self.assertEqual(acts["cdev_processor_2_state"].unit, "state")
        put(os.path.join(self.root, SYS, "cooling_device10", "max_state"), 7)
        self.assertEqual(self.acts()["cdev_processor_2_state"].max, 7)  # kernel number 10 ranks after 2, not before

    def test_cdev_bounds_are_read_live_from_max_state(self):
        acts = self.acts()
        self.assertEqual((acts["cdev_fan_0_state"].min, acts["cdev_fan_0_state"].max), (0, 1))
        self.assertEqual((acts["cdev_intel_powerclamp_0_state"].min, acts["cdev_intel_powerclamp_0_state"].max), (0, 100))
        self.assertEqual(acts["cdev_iwlwifi_0_state"].max, 19)
        put(os.path.join(self.root, SYS, "cooling_device1", "max_state"), 5)
        self.assertEqual(self.acts()["cdev_processor_0_state"].max, 5)

    def test_cdev_listed_only_when_its_files_exist(self):
        os.remove(cdev_file(self.root, 1))
        self.assertNotIn("cdev_processor_0_state", self.acts())
        self.assertIn("cdev_processor_1_state", self.acts())  # the rank is the device's, not its position in the list
        os.remove(os.path.join(self.root, SYS, "cooling_device2", "max_state"))
        self.assertNotIn("cdev_processor_1_state", self.acts())

    def test_an_unreadable_cdev_type_lists_no_cdev_because_no_rank_is_stable(self):
        os.remove(os.path.join(self.root, SYS, "cooling_device0", "type"))
        self.assertEqual([k for k in self.acts() if k.startswith("cdev_")], [])
        self.assertIn("x86_pkg_temp_trip0_mc", self.acts())
        with self.assertRaises(KeyError):
            fake(self.root).claim("cdev_fan_0_state")  # would be the other fan, were the typeless one skipped

    def test_an_unreadable_zone_type_lists_no_trip_because_no_key_is_stable(self):
        make_zone(self.root, 6, "x86_pkg_temp", "enabled", [1000], 0o644, [])
        os.remove(os.path.join(self.root, SYS, "thermal_zone6", "type"))  # could be a twin of zone 5
        self.assertEqual([k for k in self.acts() if "_trip" in k], [])
        self.assertIn("cdev_fan_0_state", self.acts())

    def unlistable(self, *paths):
        """os.listdir as the plugin sees it, failing with EACCES for the given directories only."""
        real = os.listdir

        def listdir(path):
            if os.fspath(path) in paths:
                raise PermissionError(13, "Permission denied")
            return real(path)
        return mock.patch(f"{MODULE}.os.listdir", side_effect=listdir)

    def zone(self, n):
        return os.path.join(self.root, SYS, f"thermal_zone{n}")

    def test_claim_is_refused_when_a_binding_zone_mode_is_unreadable(self):
        os.remove(os.path.join(self.zone(1), "mode"))  # thermal_zone1 binds Processor 1
        with self.assertRaisesRegex(OwnerActive, r"thermal_zone1 \(INT3400 Thermal\).*mode cannot be read"):
            fake(self.root).claim("cdev_processor_1_state")
        self.assertFalse(os.path.exists(os.path.join(self.root, SAVED)))
        put(os.path.join(self.zone(1), "mode"), "disabled")
        fake(self.root).claim("cdev_processor_1_state")

    def test_the_mode_of_a_zone_that_does_not_bind_the_device_is_irrelevant(self):
        os.remove(os.path.join(self.zone(3), "mode"))  # thermal_zone3 binds nothing
        fake(self.root).claim("cdev_intel_powerclamp_0_state")

    def test_claim_is_refused_when_a_binding_zone_mode_is_neither_enabled_nor_disabled(self):
        put(os.path.join(self.zone(1), "mode"), "sideways")
        with self.assertRaisesRegex(OwnerActive, "reads sideways"):
            fake(self.root).claim("cdev_processor_1_state")

    def test_claim_is_refused_when_a_zone_directory_cannot_be_listed(self):
        with self.unlistable(self.zone(1)):
            with self.assertRaisesRegex(OwnerActive, r"thermal_zone1 \(INT3400 Thermal\): cannot list its directory"):
                fake(self.root).claim("cdev_fan_0_state")  # not even a device that zone binds
        self.assertFalse(os.path.exists(os.path.join(self.root, SAVED)))

    def test_claim_is_refused_when_a_cdev_entry_cannot_be_read_as_a_link(self):
        put(os.path.join(self.zone(3), "cdev0"), "not a link")  # a regular file where the kernel makes a symlink
        with self.assertRaisesRegex(OwnerActive, r"thermal_zone3 \(TCPU_PCI\): cdev0 cannot be read as a link"):
            fake(self.root).claim("cdev_fan_0_state")
        self.assertFalse(os.path.exists(os.path.join(self.root, SAVED)))

    def test_claim_is_refused_when_the_thermal_class_directory_cannot_be_listed(self):
        with self.unlistable(os.path.join(self.root, SYS)):
            with self.assertRaisesRegex(OwnerActive, "cannot list sys/class/thermal"):
                fake(self.root)._check_owner("cooling_device4")

    def test_trips_are_listed_only_when_the_owner_may_write_them(self):
        ids = {k for k in self.acts() if "_trip" in k}
        self.assertEqual(ids, {"x86_pkg_temp_trip0_mc", "x86_pkg_temp_trip1_mc"})
        os.chmod(trip_file(self.root, 0, 0), 0o644)  # acpitz trip 0 becomes writable
        self.assertIn("acpitz_trip0_mc", self.acts())
        os.chmod(trip_file(self.root, 5, 1), 0o444)
        self.assertNotIn("x86_pkg_temp_trip1_mc", self.acts())
        os.remove(trip_file(self.root, 5, 0))
        self.assertNotIn("x86_pkg_temp_trip0_mc", self.acts())

    def test_trip_bound_is_the_signed_32_bit_field_width(self):
        act = self.acts()["x86_pkg_temp_trip0_mc"]
        self.assertEqual((act.min, act.max, act.unit), (INT32[0], INT32[1], "mC"))
        self.assertEqual((act.safe, act.untargeted), ("handback", "hold"))

    def test_zone_type_slugs_and_repeated_types(self):
        make_zone(self.root, 6, "x86_pkg_temp", "enabled", [1000], 0o644, [])
        make_zone(self.root, 7, "INT3400 Thermal!", "disabled", [1000], 0o644, [])
        ids = {k for k in self.acts() if "_trip" in k}
        self.assertEqual(ids, {"x86_pkg_temp_0_trip0_mc", "x86_pkg_temp_0_trip1_mc", "x86_pkg_temp_1_trip0_mc",
                               "int3400_thermal_1_trip0_mc"})  # zone 1 is the other INT3400

    def test_readings(self):
        put(cdev_file(self.root, 2), 2)
        os.remove(trip_file(self.root, 5, 1))
        put(trip_file(self.root, 5, 1), "garbage", 0o644)
        out = fake(self.root).read()
        self.assertEqual(set(out), set(CDEV_KEYS) | {"x86_pkg_temp_trip0_mc", "x86_pkg_temp_trip1_mc"})
        self.assertEqual(out["cdev_processor_1_state"], 2)
        self.assertEqual(out["x86_pkg_temp_trip0_mc"], -274000)
        self.assertIsNone(out["x86_pkg_temp_trip1_mc"])

    def test_claim_saves_prior_and_release_restores_it(self):
        for aid, path, start, new in (("cdev_processor_1_state", cdev_file(self.root, 2), 1, 3),
                                      ("x86_pkg_temp_trip0_mc", trip_file(self.root, 5, 0), -274000, 85000)):
            with self.subTest(aid=aid):
                put(path, start)
                p = fake(self.root)
                p.claim(aid)
                self.assertEqual(saved(self.root)[aid], start)
                self.assertEqual(read_int(path), start)  # claim takes nothing itself
                p.write(aid, new)
                self.assertEqual(read_int(path), new)
                p.release(aid)
                self.assertEqual(read_int(path), start)
                self.assertNotIn(aid, saved(self.root))

    def test_claim_keeps_the_original_prior_across_a_restart(self):
        path = cdev_file(self.root, 4)
        put(path, 20)
        fake(self.root).claim("cdev_intel_powerclamp_0_state")
        fake(self.root).write("cdev_intel_powerclamp_0_state", 60)
        restarted = fake(self.root)
        restarted.claim("cdev_intel_powerclamp_0_state")  # keeps 20 from the first claim, not 60
        restarted.release("cdev_intel_powerclamp_0_state")
        self.assertEqual(read_int(path), 20)

    def test_claim_of_an_unreadable_or_unlisted_key_raises(self):
        with self.assertRaises(KeyError):
            fake(self.root).claim("cdev_fan_9_state")
        put(trip_file(self.root, 5, 0), "garbage", 0o644)
        with self.assertRaisesRegex(RuntimeError, "cannot read"):
            fake(self.root).claim("x86_pkg_temp_trip0_mc")

    def test_release_without_a_saved_value_raises(self):
        with self.assertRaisesRegex(RuntimeError, "no saved prior value"):
            fake(self.root).release("cdev_fan_0_state")

    def test_a_bad_readback_puts_the_prior_back_on_a_raise_and_never_raises_a_lowering(self):
        aid, path = "cdev_processor_1_state", cdev_file(self.root, 2)

        def stores(shown):  # a write of 2 or 1 is stored as `shown`
            return lambda p, text: REAL_PUT(p, shown if text in ("2", "1") else text)
        with mock.patch(f"{MODULE}._put", stores("3")):  # 0 -> 2 stored as 3: a third value
            with self.assertRaisesRegex(Refused, "reads back 3"):
                fake(self.root).write(aid, 2)
        self.assertEqual(read_int(path), 0)  # the prior is back
        for shown in ("0", "x"):  # 3 -> 1 stored as 0, or unreadable
            put(path, 3)
            with mock.patch(f"{MODULE}._put", stores(shown)), self.assertRaises(Refused):
                fake(self.root).write(aid, 1)
            self.assertEqual(open(path).read().strip(), shown)  # the 3 is never written back

    def test_write_readback_mismatch_raises(self):
        for aid, path in (("cdev_processor_1_state", cdev_file(self.root, 2)),
                          ("x86_pkg_temp_trip1_mc", trip_file(self.root, 5, 1))):
            with self.subTest(aid=aid):
                with mock.patch(f"{MODULE}._put", lambda p, text: None):  # the write is silently dropped
                    with self.assertRaisesRegex(RuntimeError, "reads back"):
                        fake(self.root).write(aid, 1)
                fake(self.root).write(aid, 1)
                self.assertEqual(read_int(path), 1)

    def test_write_equal_to_the_current_value_makes_no_device_write(self):
        writes = []
        put(cdev_file(self.root, 2), 2)
        with mock.patch(f"{MODULE}._put", side_effect=lambda p, t: (writes.append((p, t)), REAL_PUT(p, t))):
            p = fake(self.root)
            p.write("cdev_processor_1_state", 2)  # current value
            p.write("x86_pkg_temp_trip0_mc", -274000)  # current value
            self.assertEqual(writes, [])
            p.write("cdev_processor_1_state", 3)
            p.write("cdev_processor_1_state", 3)
            self.assertEqual(len(writes), 1)

    def test_out_of_range_write_raises_and_writes_nothing(self):
        writes = []
        with mock.patch(f"{MODULE}._put", side_effect=lambda p, t: writes.append((p, t))):
            p = fake(self.root)
            for aid, value in (("cdev_processor_1_state", 4), ("cdev_processor_1_state", -1),
                               ("cdev_fan_0_state", 2), ("x86_pkg_temp_trip0_mc", INT32[1] + 1),
                               ("x86_pkg_temp_trip0_mc", INT32[0] - 1)):
                # A str label: pytest-xdist cannot ship a subtest param outside int32 between processes.
                with self.subTest(aid=aid, value=str(value)):
                    with self.assertRaisesRegex(RuntimeError, "is outside"):
                        p.write(aid, value)
        self.assertEqual(writes, [])

    def test_write_follows_a_changed_live_bound(self):
        p = fake(self.root)
        with self.assertRaisesRegex(RuntimeError, "outside 0-3"):
            p.write("cdev_processor_1_state", 5)
        put(os.path.join(self.root, SYS, "cooling_device2", "max_state"), 6)
        p.write("cdev_processor_1_state", 5)
        self.assertEqual(read_int(cdev_file(self.root, 2)), 5)

    def test_trip_takes_the_full_signed_32_bit_range(self):
        p = fake(self.root)
        for value in (INT32[0], INT32[1], 0, -274000):
            p.write("x86_pkg_temp_trip0_mc", value)
            self.assertEqual(read_int(trip_file(self.root, 5, 0)), value)

    def test_a_cdev_bound_to_an_enabled_zone_is_refused_naming_the_zone(self):
        for aid in ("cdev_processor_0_state", "cdev_fan_1_state", "cdev_iwlwifi_0_state"):
            with self.subTest(aid=aid):
                with self.assertRaises(OwnerActive) as ctx:
                    fake(self.root).claim(aid)
                self.assertIn("thermal_zone", str(ctx.exception))
        with self.assertRaisesRegex(OwnerActive, "thermal_zone0 \\(acpitz\\)"):
            fake(self.root).claim("cdev_processor_0_state")
        self.assertFalse(os.path.exists(os.path.join(self.root, SAVED)))  # a refused claim saves nothing

    def test_an_unbound_cdev_or_one_bound_only_to_disabled_zones_is_claimable(self):
        p = fake(self.root)
        p.claim("cdev_intel_powerclamp_0_state")  # bound to nothing
        p.claim("cdev_processor_1_state")  # bound only to thermal_zone1, which is disabled
        p.claim("cdev_fan_0_state")
        put(os.path.join(self.root, SYS, "thermal_zone1", "mode"), "enabled")
        with self.assertRaisesRegex(OwnerActive, "thermal_zone1"):
            fake(self.root).claim("cdev_processor_1_state")

    def test_trip_points_have_no_owner(self):
        fake(self.root).claim("x86_pkg_temp_trip0_mc")  # its zone's mode is enabled

    def test_a_saved_prior_from_another_boot_is_dropped(self):
        proc = os.path.join(self.root, "proc", "sys", "kernel", "random")
        put(os.path.join(proc, "boot_id"), "boot-now")
        put(os.path.join(self.root, SAVED), json.dumps({"_boot_id": "boot-before", "cdev_fan_0_state": 1}))
        fake(self.root).claim("cdev_fan_0_state")
        self.assertEqual(saved(self.root)["cdev_fan_0_state"], 0)  # the device value, not a gone boot's prior

    def test_core_lists_and_claims_nothing(self):
        core = Core(write_config(self.tmp, manage=[]))
        core.plugins[NAME] = fake(self.root)  # the real plugin reads /; the test reads its own tree
        self.assertTrue(core._load_acts(NAME))
        core.tick()
        status, listing = core.status(), core.listing()["actuators"]
        self.assertEqual(status["plugins"][NAME]["state"], "running")
        self.assertEqual(status["claims"], {})
        self.assertIn("thermal/cdev_fan_0_state", listing)
        self.assertIn("thermal/x86_pkg_temp_trip0_mc", listing)
        self.assertEqual(read_int(cdev_file(self.root, 2)), 0)
        self.assertEqual(read_int(trip_file(self.root, 5, 0)), -274000)
        self.assertFalse(os.path.exists(os.path.join(self.root, SAVED)))

    @in_parts(100, 8)
    def test_core_fuzz_every_device_write_lies_within_the_live_bounds_and_never_repeats(self, seeds):
        keys = [f"thermal/{k}" for k in CDEV_KEYS] + ["thermal/x86_pkg_temp_trip0_mc", "thermal/x86_pkg_temp_trip1_mc"]
        writes, device = 0, []

        def spy(path, text):
            with open(path) as f:
                device.append((path, f.read().strip(), text))
            REAL_PUT(path, text)
        with mock.patch(f"{MODULE}._put", side_effect=spy):
            for seed in seeds:
                rng = random.Random(seed)
                with self.subTest(seed=seed), tempfile.TemporaryDirectory(prefix="thermal-fuzz") as tmp:
                    make_tree(tmp)
                    live = {}
                    for n, (_, top) in CDEVS.items():
                        live[cdev_file(tmp, n)] = (0, top)
                    for k in (0, 1):
                        live[trip_file(tmp, 5, k)] = INT32
                    targets = {key: rng.randint(-3 * 10 ** 9, 3 * 10 ** 9) if "trip" in key else rng.randint(-5, 120)
                               for key in keys}  # in and out of range
                    core = Core(write_config(tmp, keys, targets))
                    core.plugins[NAME] = fake(tmp)
                    now = [100.0]
                    core.clock = lambda: now[0]
                    core.plugin_enable(NAME, True, "test")
                    del device[:]
                    for _ in range(4):
                        now[0] += 6.0  # past refresh_s, so every tick asks again for each unchanged value
                        core.tick()
                    for path, before, text in device:
                        writes += 1
                        low, high = live[path]
                        self.assertTrue(low <= int(text) <= high, (path, text))
                        self.assertNotEqual(int(before), int(text), (path, text))  # an unchanged value is never written
                    claims = core.status()["claims"]
                    self.assertNotIn("thermal/cdev_processor_0_state", claims)  # bound to an enabled zone
                    core.shutdown()
        self.assertGreaterEqual(writes, len(seeds))  # a write a seed on average, so no part is vacuous
        print(f"fuzz thermal: {len(seeds)} seeds, {writes} device writes, 0 failing seeds")


def spy_puts(case):
    writes = []
    patch = mock.patch(f"{MODULE}._put", side_effect=lambda p, t: (writes.append((p, t)), REAL_PUT(p, t)))
    patch.start()
    case.addCleanup(patch.stop)
    return writes


def refuse(path, text):
    raise OSError(22, "EINVAL")


class WriteTimeOwnershipTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="thermal-own")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.root = make_tree(self.tmp)

    def mode(self, n, text):
        put(os.path.join(self.root, SYS, f"thermal_zone{n}", "mode"), text)

    def test_a_write_is_refused_when_the_zone_turned_enabled_after_the_claim(self):
        p = fake(self.root)
        p.claim("cdev_processor_1_state")  # bound to thermal_zone1, disabled
        writes = spy_puts(self)
        self.mode(1, "enabled")
        with self.assertRaises(OwnerActive) as ctx:
            p.write("cdev_processor_1_state", 2)
        self.assertIs(type(ctx.exception), OwnerActive)
        self.assertIn("thermal_zone1 (INT3400 Thermal)", str(ctx.exception))
        self.assertEqual((writes, read_int(cdev_file(self.root, 2))), ([], 0))
        self.mode(1, "disabled")
        p.write("cdev_processor_1_state", 2)
        self.assertEqual(read_int(cdev_file(self.root, 2)), 2)

    def test_a_write_is_refused_when_the_binding_zone_mode_or_link_cannot_be_read(self):
        p = fake(self.root)
        p.claim("cdev_processor_1_state")
        writes = spy_puts(self)
        os.remove(os.path.join(self.root, SYS, "thermal_zone1", "mode"))
        with self.assertRaisesRegex(OwnerActive, "mode cannot be read"):
            p.write("cdev_processor_1_state", 2)
        self.mode(1, "disabled")
        put(os.path.join(self.root, SYS, "thermal_zone3", "cdev0"), "not a link")  # a binding that cannot be read
        with self.assertRaisesRegex(OwnerActive, r"thermal_zone3 \(TCPU_PCI\): cdev0 cannot be read as a link"):
            p.write("cdev_processor_1_state", 2)
        self.assertEqual((writes, read_int(cdev_file(self.root, 2))), ([], 0))

    def test_a_release_is_refused_while_a_zone_owns_the_device_and_lands_when_it_stops(self):
        p = fake(self.root)
        p.claim("cdev_processor_1_state")
        p.write("cdev_processor_1_state", 2)
        self.mode(1, "enabled")
        writes = spy_puts(self)
        with self.assertRaises(OwnerActive) as ctx:
            p.release("cdev_processor_1_state")
        self.assertIs(type(ctx.exception), OwnerActive)
        self.assertIn("thermal_zone1", str(ctx.exception))
        self.assertEqual((writes, read_int(cdev_file(self.root, 2))), ([], 2))
        self.assertEqual(saved(self.root)["cdev_processor_1_state"], 0)  # the prior is kept for the retry
        self.mode(1, "disabled")
        p.release("cdev_processor_1_state")
        self.assertEqual(read_int(cdev_file(self.root, 2)), 0)
        self.assertNotIn("cdev_processor_1_state", saved(self.root))

    def test_a_trip_point_has_no_owner_at_write_or_release(self):
        p = fake(self.root)
        p.claim("x86_pkg_temp_trip0_mc")  # its zone's mode is enabled
        p.write("x86_pkg_temp_trip0_mc", 85000)
        p.release("x86_pkg_temp_trip0_mc")
        self.assertEqual(read_int(trip_file(self.root, 5, 0)), -274000)

    def test_core_retries_a_write_a_zone_took_over_and_never_faults_the_plugin(self):
        key = "thermal/cdev_processor_1_state"
        core = Core(write_config(self.tmp, [key], {key: 2}))
        core.plugins[NAME] = fake(self.root)
        now = [100.0]
        core.clock = lambda: now[0]
        core.plugin_enable(NAME, True, "test")
        core.tick()
        self.assertEqual(read_int(cdev_file(self.root, 2)), 2)
        self.mode(1, "enabled")
        core.set(key, 3, "test")
        now[0] += 6.0
        core.tick()
        self.assertEqual(core.status()["plugins"][NAME]["state"], "running")
        self.assertEqual(read_int(cdev_file(self.root, 2)), 2)
        self.mode(1, "disabled")
        now[0] += 6.0
        core.tick()
        self.assertEqual(read_int(cdev_file(self.root, 2)), 3)
        core.shutdown()
        self.assertEqual(read_int(cdev_file(self.root, 2)), 0)


class DeviceRefusalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="thermal-ref")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.root = make_tree(self.tmp)

    def test_an_oserror_from_a_write_is_refused(self):
        for aid, path in (("cdev_processor_1_state", cdev_file(self.root, 2)),
                          ("x86_pkg_temp_trip1_mc", trip_file(self.root, 5, 1))):
            with self.subTest(aid=aid), mock.patch(f"{MODULE}._put", refuse):
                with self.assertRaises(Refused) as ctx:
                    fake(self.root).write(aid, 1)
                self.assertIs(type(ctx.exception), Refused)
                self.assertNotEqual(read_int(path), 1)

    def test_a_readback_that_differs_is_refused(self):
        for aid in ("cdev_processor_1_state", "x86_pkg_temp_trip1_mc"):
            with self.subTest(aid=aid):
                with mock.patch(f"{MODULE}._put", lambda p, text: None):
                    with self.assertRaises(Refused):
                        fake(self.root).write(aid, 1)
                with mock.patch(f"{MODULE}._put", lambda p, text: REAL_PUT(p, "1" if aid.startswith("x") else "2")):
                    if aid.startswith("x"):
                        fake(self.root).write(aid, 1)  # a driver that stores what it is given is not refused
                    else:
                        with self.assertRaises(Refused):
                            fake(self.root).write(aid, 3)

    def test_an_oserror_from_a_release_is_refused_and_the_prior_is_kept(self):
        p = fake(self.root)
        p.claim("x86_pkg_temp_trip0_mc")
        p.write("x86_pkg_temp_trip0_mc", 85000)
        with mock.patch(f"{MODULE}._put", refuse):
            with self.assertRaises(Refused):
                p.release("x86_pkg_temp_trip0_mc")
        self.assertEqual(saved(self.root)["x86_pkg_temp_trip0_mc"], -274000)

    def test_a_prior_of_minus_274000_is_written_back_as_is(self):
        p = fake(self.root)
        p.claim("x86_pkg_temp_trip0_mc")  # the driver reads -274000 for a disabled threshold
        self.assertEqual(saved(self.root)["x86_pkg_temp_trip0_mc"], -274000)
        writes = spy_puts(self)
        p.write("x86_pkg_temp_trip0_mc", 85000)
        p.release("x86_pkg_temp_trip0_mc")
        self.assertEqual(writes, [(trip_file(self.root, 5, 0), "85000"), (trip_file(self.root, 5, 0), "-274000")])
        self.assertEqual(read_int(trip_file(self.root, 5, 0)), -274000)

if __name__ == "__main__":
    unittest.main()
