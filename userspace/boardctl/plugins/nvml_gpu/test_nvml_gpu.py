"""nvml_gpu tests: a fake NVML only; no libnvidia-ml and no systemd."""
import ctypes
import inspect
import json
import os
import random
import shutil
import sys
import tempfile
import unittest
from unittest import mock

from userspace.boardctl.core import Core
from userspace.boardctl.plugin import OwnerActive, Refused
from userspace.boardctl.plugins import nvml_gpu
from userspace.boardctl.plugins.nvml_gpu import NvmlError, NvmlGpuPlugin
from userspace.boardctl.seed_parts import in_parts

PLUGINS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
BLACKWELL = "GPU-3e3d4d5f-96df-5440-d10d-92e8d160445c"
ADA = "GPU-f7d122fd-87e6-685d-cc1a-0bea2b70b169"
PREFIX = "nvml-gpu/"
KEYS = ["power_limit_w", "locked_gfx_max_mhz", "gfx_offset_mhz", "mem_offset_mhz"]
MANAGED = [PREFIX + p + k for p in ("blackwell_", "ada_") for k in KEYS]
# The power limits are the packet budget's (a partial budget group manages none), so the Core run covers the rest.
CORE_KEYS = [key for key in MANAGED if not key.endswith("power_limit_w")]
# Bounds the fake NVML states; the fuzz checks every journaled write against these.
BOUNDS = {"blackwell_power_limit_w": (60, 100), "ada_power_limit_w": (30, 70),
          "blackwell_locked_gfx_max_mhz": (210, 3000), "ada_locked_gfx_max_mhz": (210, 3000),
          "blackwell_gfx_offset_mhz": (-300, 200), "ada_gfx_offset_mhz": (-300, 200),
          "blackwell_mem_offset_mhz": (-500, 1000), "ada_mem_offset_mhz": (-500, 1000)}
OFFSET = {"GpcClk": "gpc", "MemClk": "mem_off"}
TYPE_OF = {"GpcClk": 0, "MemClk": 2}
OFFSET_AIDS = ["blackwell_gfx_offset_mhz", "blackwell_mem_offset_mhz", "ada_gfx_offset_mhz", "ada_mem_offset_mhz"]
PSTATES = (0, 2)
BUS_IDS = {BLACKWELL: "00000000:01:00.0", ADA: "00000000:02:00.0"}  # NVML's busId form
SYSFS_NAMES = {BLACKWELL: "0000:01:00.0", ADA: "0000:02:00.0"}  # the same address as its sysfs directory name


def card(power, bounds):
    return {"power": power, "bounds": bounds, "draw": 180000, "gfx": 1500, "mem": 6001,
            "mem_clocks": [405, 6001], "gfx_clocks": [210, 1500, 3000], "locked": None,
            "gpc": 0, "gpc_bounds": (-300, 200), "mem_off": 0, "mem_off_bounds": (-500, 1000)}


def fake_cards():
    return {BLACKWELL: card(100, (60, 100)), ADA: card(70, (30, 70))}


class FakeNvml:
    """Stands in for the NVML wrapper: per-card state, a log of calls, a skewed power readback,
    and missing offset-bounds functions."""

    def __init__(self, cards, skew=0, missing=(), offset_skew=0):
        self.cards, self.skew, self.missing, self.calls = cards, skew, set(missing), []
        self.offset_skew = offset_skew  # the live card reads an offset back a little off what was set
        self.state = {}  # (uuid, type, pstate) -> offset, seeded from the card on first use; pstate "vf" is the deprecated pair
        self.unsupported = set()  # (uuid, type, pstate) states that answer NVML_ERROR_NOT_SUPPORTED
        self.faults = []  # queued (name, uuid, type, pstate, exc, skew, site); each is consumed by the next call at its site
        self.taken = {}  # call site -> faults fired there

    def power_limit_bounds_w(self, uuid):
        return self.cards[uuid]["bounds"]

    def power_limit_w(self, uuid):
        return self.cards[uuid]["power"]

    def set_power_limit_w(self, uuid, watts):
        self.calls.append(("power", uuid, watts))
        self.cards[uuid]["power"] = watts + self.skew

    def power_draw_w(self, uuid):
        return self.cards[uuid]["draw"] / 1000

    def vram_mib(self, uuid):
        return self.cards[uuid].get("vram", (22156, 24467))

    def device_uuids(self):
        return list(self.cards)  # NVML's enumeration: a card removed from the chassis is no longer listed

    def bus_id(self, uuid):
        if uuid not in self.cards:  # NVML cannot name the PCI address of a card it does not list
            raise RuntimeError("nvmlDeviceGetPciInfo_v3 rc=12")
        return BUS_IDS[uuid]

    def clock_mhz(self, uuid, kind):
        return self.cards[uuid]["gfx" if kind == 0 else "mem"]

    def supported_clocks(self, uuid, fn, *args):
        c = self.cards[uuid]
        return c["mem_clocks"] if fn == "nvmlDeviceGetSupportedMemoryClocks" else c["gfx_clocks"]

    def set_locked_clocks(self, uuid, lo, hi):
        self.calls.append(("lock", uuid, lo, hi))
        self.cards[uuid]["locked"] = (lo, hi)

    def reset_locked_clocks(self, uuid):
        self.calls.append(("reset", uuid))
        self.cards[uuid]["locked"] = None

    def _value(self, uuid, type_, pstate):
        key = (uuid, type_, pstate)
        if key not in self.state:
            self.state[key] = self.cards[uuid]["gpc" if type_ == 0 else "mem_off"]
        return self.state[key]

    def _gate(self, name, uuid, type_, pstate):
        """NOT_SUPPORTED for an unsupported state; else the queued fault for this call, as (exc, skew). A fault queued for a
        call site fires only there."""
        if (uuid, type_, pstate) in self.unsupported:
            raise NvmlError(name, 3)
        site = call_site()
        for i, fault in enumerate(self.faults):
            if fault[:4] == (name, uuid, type_, pstate) and fault[6] in (None, site):
                del self.faults[i]
                if fault[6] is not None:
                    self.taken[site] = self.taken.get(site, 0) + 1
                return fault[4], fault[5]
        return None, None

    def inject(self, name, uuid, type_, pstate, exc=None, skew=None, site=None):
        self.faults.append((name, uuid, type_, pstate, exc, skew, site))

    def has_clock_offsets(self):
        return "ClockOffsets" not in self.missing

    def clock_offset(self, uuid, type_, pstate):
        exc, skew = self._gate("clock_offset", uuid, type_, pstate)
        if exc is not None:
            raise exc
        lo, hi = self.cards[uuid]["gpc_bounds" if type_ == 0 else "mem_off_bounds"]
        return self._value(uuid, type_, pstate) + (skew or 0), lo, hi

    def set_clock_offset(self, uuid, type_, pstate, mhz):
        self.calls.append(("set_clock_offset", uuid, type_, pstate, mhz))
        exc, skew = self._gate("set_clock_offset", uuid, type_, pstate)
        if exc is not None:
            raise exc
        self.state[(uuid, type_, pstate)] = mhz + self.offset_skew + (skew or 0)

    def vf_offset(self, uuid, domain):
        exc, skew = self._gate("vf_offset", uuid, TYPE_OF[domain], "vf")
        if exc is not None:
            raise exc
        return self._value(uuid, TYPE_OF[domain], "vf") + (skew or 0)

    def vf_offset_bounds(self, uuid, domain):
        if domain in self.missing:
            raise AttributeError(f"nvmlDeviceGet{domain}MinMaxVfOffset")
        return self.cards[uuid][OFFSET[domain] + "_bounds"]

    def set_vf_offset(self, uuid, domain, mhz):
        self.calls.append(("offset", uuid, domain, mhz))
        exc, _ = self._gate("set_vf_offset", uuid, TYPE_OF[domain], "vf")
        if exc is not None:
            raise exc
        self.state[(uuid, TYPE_OF[domain], "vf")] = mhz + self.offset_skew


class RaisingNvml(FakeNvml):
    """NVML cannot enumerate, as when every NVIDIA card is out of the chassis and the driver does not load."""
    def device_uuids(self):
        raise RuntimeError("nvmlDeviceGetCount_v2 rc=999")


class BusIds(FakeNvml):
    """NVML that lists the given cards at the given busIds."""
    def __init__(self, cards, bus_ids):
        super().__init__(cards)
        self.bus_ids = bus_ids

    def bus_id(self, uuid):
        return self.bus_ids[uuid]


def private_plugins(parent, name):
    """A plugins_dir holding a copy of only the named plugin directory, never the real one."""
    dest = os.path.join(parent, "plugins")
    shutil.copytree(os.path.join(PLUGINS_DIR, name), os.path.join(dest, name),
                    ignore=shutil.ignore_patterns("test_*.py", "__pycache__"))
    return dest


def write_config(tmp, manage, targets=None):
    doc = {"plugins_dir": private_plugins(tmp, "nvml_gpu"), "journal": os.path.join(tmp, "journal.jsonl"),
           "manage": manage, "targets": targets or {}}
    path = os.path.join(tmp, "config.json")
    with open(path, "w") as f:
        json.dump(doc, f)
    return path


def journal_writes(tmp):
    with open(os.path.join(tmp, "journal.jsonl")) as f:
        entries = [json.loads(line) for line in f]
    return [e for e in entries if e["event"] == "write" and e["reason"] == "ok"]


class NvmlGpuTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="nvmlgpu")
        self.addCleanup(shutil.rmtree, self.root, True)
        for logged in (nvml_gpu._SINGLE_STATE_LOGGED, nvml_gpu._NO_OVERLAP_LOGGED, nvml_gpu._NO_STATE_LOGGED):
            logged.clear()

    def plugin(self, fake, active=()):
        return NvmlGpuPlugin(nvml=fake, service_active=lambda unit: unit in active, root=self.root)

    def saved(self):
        with open(os.path.join(self.root, "var", "lib", "boardctl", "nvml-gpu-saved.json")) as f:
            return json.load(f)

    def test_bounds_come_from_nvml_not_constants(self):
        fake = FakeNvml({BLACKWELL: card(90, (55, 95)), ADA: card(40, (25, 65))})
        acts = {a.id: (a.min, a.max) for a in self.plugin(fake).actuators()}
        self.assertEqual(acts["blackwell_power_limit_w"], (55, 95))
        self.assertEqual(acts["ada_power_limit_w"], (25, 65))
        self.assertEqual(acts["blackwell_locked_gfx_max_mhz"], (210, 3000))
        self.assertEqual(acts["ada_gfx_offset_mhz"], (-300, 200))
        self.assertEqual(acts["blackwell_mem_offset_mhz"], (-500, 1000))

    def test_floor_is_hardware_minimum_and_none_when_unreadable(self):
        plugin = self.plugin(FakeNvml(fake_cards()))
        self.assertEqual(plugin.floor("ada_power_limit_w", {"nvml-gpu/ada_power_limit_w": 70}), 30)
        self.assertIsNone(plugin.floor("ada_power_limit_w", {"nvml-gpu/ada_power_limit_w": None}))
        self.assertIsNone(plugin.floor("ada_power_limit_w", {}))
        gone = self.plugin(FakeNvml(fake_cards(), missing=("ClockOffsets", "GpcClk")))
        self.assertIsNone(gone.floor("ada_gfx_offset_mhz", {"nvml-gpu/ada_gfx_offset_mhz": 0}))

    def test_offset_not_listed_when_bounds_function_missing(self):
        def keys(missing):
            return {a.id for a in self.plugin(FakeNvml(fake_cards(), missing=missing)).actuators()}
        self.assertIn("blackwell_gfx_offset_mhz", keys(("GpcClk",)))  # the versioned bounds state it
        self.assertIn("blackwell_gfx_offset_mhz", keys(("ClockOffsets",)))  # the fallback pair states it
        self.assertNotIn("blackwell_gfx_offset_mhz", keys(("ClockOffsets", "GpcClk")))
        self.assertIn("blackwell_mem_offset_mhz", keys(("GpcClk",)))

    def test_claim_saves_prior_and_release_restores(self):
        fake = FakeNvml(fake_cards())
        plugin = self.plugin(fake)
        plugin.claim("blackwell_power_limit_w")
        self.assertEqual(self.saved(), {"blackwell_power_limit_w": 100})
        plugin.write("blackwell_power_limit_w", 75)
        self.assertEqual(fake.cards[BLACKWELL]["power"], 75)
        plugin.release("blackwell_power_limit_w")
        self.assertEqual(fake.cards[BLACKWELL]["power"], 100)
        self.assertEqual(self.saved(), {})

    def test_write_readback_mismatch_raises(self):
        plugin = self.plugin(FakeNvml(fake_cards(), skew=-2))
        with self.assertRaisesRegex(RuntimeError, "read back 73"):
            plugin.write("blackwell_power_limit_w", 75)

    def test_readback_mismatch_is_refused_not_a_fault(self):
        plugin = self.plugin(FakeNvml(fake_cards(), skew=-2))
        with self.assertRaises(Refused) as ctx:
            plugin.write("blackwell_power_limit_w", 75)
        self.assertIs(type(ctx.exception), Refused)

    def test_a_bad_power_readback_puts_the_prior_back_on_a_raise_and_never_raises_a_lowering(self):
        class Wrong(FakeNvml):  # a write of 90 W lands at 95 W, a write of 60 W at 55 W
            def set_power_limit_w(self, uuid, watts):
                super().set_power_limit_w(uuid, watts)
                self.cards[uuid]["power"] = {90: 95, 60: 55}.get(watts, watts)
        cards = fake_cards()
        cards[BLACKWELL]["power"] = 70
        fake = Wrong(cards)
        with self.assertRaisesRegex(RuntimeError, "read back 95"):
            self.plugin(fake).write("blackwell_power_limit_w", 90)
        self.assertEqual(cards[BLACKWELL]["power"], 70)  # the prior is back
        cards[BLACKWELL]["power"] = 80
        with self.assertRaisesRegex(RuntimeError, "read back 55"):
            self.plugin(fake).write("blackwell_power_limit_w", 60)
        self.assertEqual(cards[BLACKWELL]["power"], 55)  # the 80 is never written back

    def test_locked_clock_min_is_lowest_supported_and_release_resets(self):
        fake = FakeNvml(fake_cards())
        plugin = self.plugin(fake)
        plugin.claim("ada_locked_gfx_max_mhz")
        plugin.write("ada_locked_gfx_max_mhz", 1500)
        self.assertEqual(fake.calls[-1], ("lock", ADA, 210, 1500))
        plugin.release("ada_locked_gfx_max_mhz")
        self.assertEqual(fake.calls[-1], ("reset", ADA))

    def test_offset_readback_tolerance_is_10_mhz(self):
        self.plugin(FakeNvml(fake_cards(), offset_skew=-8)).write("blackwell_mem_offset_mhz", 500)  # reads 492: ok
        self.plugin(FakeNvml(fake_cards(), offset_skew=-10)).write("blackwell_mem_offset_mhz", 500)  # reads 490: exactly the step, ok
        with self.assertRaisesRegex(RuntimeError, "read back 489"):
            self.plugin(FakeNvml(fake_cards(), offset_skew=-11)).write("blackwell_mem_offset_mhz", 500)

    def test_claim_keeps_prior_across_a_restart(self):
        fake = FakeNvml(fake_cards())
        self.plugin(fake).claim("blackwell_power_limit_w")  # prior 100
        self.plugin(fake).write("blackwell_power_limit_w", 75)
        restarted = self.plugin(fake)
        restarted.claim("blackwell_power_limit_w")  # must keep 100, not save 75
        restarted.release("blackwell_power_limit_w")
        self.assertEqual(fake.cards[BLACKWELL]["power"], 100)

    def test_locked_reading_is_last_write_else_unlocked_max(self):
        plugin = self.plugin(FakeNvml(fake_cards()))  # the card's graphics clock is 1500; the max is 3000
        self.assertEqual(plugin.read()["ada_locked_gfx_max_mhz"], 3000)
        plugin.claim("ada_locked_gfx_max_mhz")
        plugin.write("ada_locked_gfx_max_mhz", 1500)
        self.assertEqual(plugin.read()["ada_locked_gfx_max_mhz"], 1500)
        plugin.release("ada_locked_gfx_max_mhz")
        self.assertEqual(plugin.read()["ada_locked_gfx_max_mhz"], 3000)

    def test_untargeted_locked_clock_holds_the_unlocked_max(self):
        fake = FakeNvml(fake_cards())
        core = Core(write_config(self.root, ["nvml-gpu/ada_locked_gfx_max_mhz"]))
        core.plugins["nvml-gpu"] = self.plugin(fake)
        core.plugin_enable("nvml-gpu", True, "test")
        core.tick()
        self.assertEqual(fake.calls, [("reset", ADA)])  # holding the unlocked max never sets a lock

    def test_under_core_a_bad_readback_waits_and_never_faults_the_plugin(self):
        fake = FakeNvml(fake_cards(), offset_skew=60)  # every offset reads back 60 MHz off: a third value
        key = PREFIX + "ada_gfx_offset_mhz"
        core = Core(write_config(self.root, [key], {key: 100}))
        core.plugins["nvml-gpu"] = self.plugin(fake)
        core.plugin_enable("nvml-gpu", True, "test")
        core.tick()
        status = core.status()
        self.assertEqual(status["plugins"]["nvml-gpu"]["state"], "running")  # Refused: retried, never a fault
        self.assertIn(key, status["waits"])

    def test_claim_refused_while_powerguard_active(self):
        plugin = self.plugin(FakeNvml(fake_cards()), active=("ultra-powerguard.service",))
        with self.assertRaisesRegex(RuntimeError, "ultra-powerguard.service"):
            plugin.claim("ada_power_limit_w")
        plugin.claim("ada_gfx_offset_mhz")  # no owning service

    def test_vram_reads_used_and_total_mib_per_card(self):
        values = self.plugin(FakeNvml(fake_cards())).read()
        for prefix in ("blackwell_", "ada_"):
            self.assertEqual(values[prefix + "vram_used_mib"], 22156)
            self.assertEqual(values[prefix + "vram_total_mib"], 24467)

    def test_vram_reads_none_when_nvml_cannot_answer(self):
        class NoMemory(FakeNvml):
            def vram_mib(self, uuid):
                raise RuntimeError("nvmlDeviceGetMemoryInfo rc=3")
        values = self.plugin(NoMemory(fake_cards())).read()
        self.assertIsNone(values["ada_vram_used_mib"])
        self.assertIsNone(values["ada_vram_total_mib"])

    def test_missing_library_reads_none_without_raising(self):
        with mock.patch("ctypes.CDLL", side_effect=OSError("libnvidia-ml.so.1: cannot open")):
            plugin = NvmlGpuPlugin(root=self.root)
            values = plugin.read()
            acts = plugin.actuators()
        self.assertTrue(values and all(v is None for v in values.values()))
        self.assertEqual(acts, [])

    def test_nvml_error_on_enumeration_means_no_card_is_absent(self):
        class Broken(FakeNvml):
            def device_uuids(self):
                raise RuntimeError("nvmlDeviceGetCount_v2 rc=999")
        self.assertEqual(self.plugin(Broken(fake_cards())).absent(), [])

    def sysfs_device(self, name, vendor="0x10de", cls="0x030000"):
        """A sysfs device directory with its vendor and class files; a None value leaves that file out."""
        path = os.path.join(self.root, "sys", "bus", "pci", "devices", name)
        os.makedirs(path, exist_ok=True)
        for fname, value in (("vendor", vendor), ("class", cls)):
            if value is not None:
                with open(os.path.join(path, fname), "w") as f:
                    f.write(value + "\n")

    def sysfs_card(self, uuid):
        self.sysfs_device(SYSFS_NAMES[uuid])

    def sysfs_base(self):
        os.makedirs(os.path.join(self.root, "sys", "bus", "pci", "devices"), exist_ok=True)

    def test_a_card_whose_pci_directory_is_gone_names_its_keys_absent(self):
        cards = fake_cards()
        plugin = self.plugin(FakeNvml(cards))
        self.sysfs_card(BLACKWELL)
        self.sysfs_card(ADA)
        plugin.actuators()  # NVML lists both cards: their PCI addresses are learned
        self.assertEqual(plugin.absent(), [])
        shutil.rmtree(os.path.join(self.root, "sys", "bus", "pci", "devices", SYSFS_NAMES[ADA]))
        del cards[ADA]
        self.assertEqual(sorted(plugin.absent()), sorted("ada_" + k for k in KEYS))

    def test_a_card_nvml_does_not_list_but_whose_pci_directory_exists_is_not_absent(self):
        cards = fake_cards()
        plugin = self.plugin(FakeNvml(cards))
        self.sysfs_card(BLACKWELL)
        self.sysfs_card(ADA)
        plugin.actuators()
        del cards[ADA]  # bound to another driver or failed: NVML no longer enumerates it, the chassis still holds it
        self.assertEqual(plugin.absent(), [])

    def test_a_card_with_no_known_pci_address_is_not_absent(self):
        cards = fake_cards()
        del cards[ADA]  # NVML never listed it, so its address was never learned
        plugin = self.plugin(FakeNvml(cards))
        self.sysfs_card(BLACKWELL)
        plugin.actuators()
        self.assertEqual(plugin.absent(), [])  # no stable address: reported present, and the group waits for it

    def bus_ids_file(self):
        return os.path.join(self.root, "var", "lib", "boardctl", "nvml-gpu-bus-ids.json")

    def test_a_new_plugin_over_a_saved_address_file_names_a_card_absent_with_nvml_never_answering(self):
        self.plugin(FakeNvml(fake_cards())).actuators()  # a run that saw both cards writes the file
        self.sysfs_card(BLACKWELL)  # the Ada card's PCI directory is missing: it is out of the chassis at this boot
        class Dead(FakeNvml):
            def bus_id(self, uuid):
                raise AssertionError("NVML must not be asked")
            def device_uuids(self):
                raise AssertionError("NVML must not be asked")
        restarted = self.plugin(Dead({}))  # no actuators() call: NVML never answers
        self.assertEqual(sorted(restarted.absent()), sorted("ada_" + k for k in KEYS))

    def test_a_malformed_saved_address_file_names_nothing_absent_and_raises_nothing(self):
        os.makedirs(os.path.dirname(self.bus_ids_file()))
        for text in ("{not json", "[1, 2]", '{"x": 5}', ""):
            with open(self.bus_ids_file(), "w") as f:
                f.write(text)
            self.assertEqual(self.plugin(FakeNvml(fake_cards())).absent(), [])

    def test_a_new_address_is_written_and_a_listed_card_is_asked_for_each_time(self):
        class Counting(FakeNvml):
            asked = 0
            def bus_id(self, uuid):
                Counting.asked += 1
                return super().bus_id(uuid)
        cards = fake_cards()
        del cards[ADA]
        plugin = self.plugin(Counting(cards))
        plugin.actuators()
        plugin.actuators()
        self.assertEqual(Counting.asked, 4)  # Blackwell is listed and asked each time; Ada is not listed and asked each time too
        with open(self.bus_ids_file()) as f:
            self.assertEqual(json.load(f), {BLACKWELL: SYSFS_NAMES[BLACKWELL]})
        cards[ADA] = card(70, (30, 70))  # the card is seen later: its address is new
        plugin.actuators()
        with open(self.bus_ids_file()) as f:
            self.assertEqual(json.load(f), SYSFS_NAMES)

    def moved_ada(self):
        """The Ada card sat at 0000:02:00.0 on an earlier run and is now listed by NVML at 0000:05:00.0."""
        self.plugin(FakeNvml(fake_cards())).actuators()
        self.sysfs_card(BLACKWELL)
        self.sysfs_device("0000:05:00.0")
        return {**BUS_IDS, ADA: "00000000:05:00.0"}

    def test_a_card_nvml_lists_is_never_absent_whatever_the_saved_address_says(self):
        self.moved_ada()  # the saved file still says 0000:02:00.0, whose directory is gone
        class NoAddress(FakeNvml):
            def bus_id(self, uuid):
                raise RuntimeError("nvmlDeviceGetPciInfo_v3 rc=3")  # it lists the card but cannot say where it sits
        self.assertEqual(self.plugin(NoAddress(fake_cards())).absent(), [])

    def test_an_address_that_moved_is_replaced_and_the_file_rewritten_when_nvml_lists_the_card(self):
        ids = self.moved_ada()
        class Moved(FakeNvml):
            def bus_id(self, uuid):
                return ids[uuid]
        plugin = self.plugin(Moved(fake_cards()))
        plugin.actuators()
        with open(self.bus_ids_file()) as f:
            self.assertEqual(json.load(f)[ADA], "0000:05:00.0")
        shutil.rmtree(os.path.join(self.root, "sys", "bus", "pci", "devices", "0000:05:00.0"))
        gone = fake_cards()
        del gone[ADA]
        self.assertEqual(sorted(self.plugin(FakeNvml(gone)).absent()), sorted("ada_" + k for k in KEYS))  # judged by the new address

    def test_a_card_nvml_fails_to_enumerate_is_absent_when_its_directory_is_missing(self):
        # was: test_a_card_nvml_fails_to_enumerate_is_never_absent, expected [] (R1). Now R6: NVML raised, Ada's saved
        # directory is missing, and Blackwell's directory is accounted, so no NVIDIA device is unaccounted.
        self.plugin(FakeNvml(fake_cards())).actuators()
        self.sysfs_card(BLACKWELL)
        self.assertEqual(sorted(self.plugin(RaisingNvml(fake_cards())).absent()), sorted("ada_" + k for k in KEYS))

    def test_an_enumeration_that_raises_reports_nothing_absent_even_with_a_missing_saved_directory(self):
        # was: expected [] (R1). Still [], now for the R5 reason: Blackwell moved to 0000:05:00.0, an address no card
        # has saved, so Ada's missing directory is not reported while that device is unaccounted.
        self.plugin(FakeNvml(fake_cards())).actuators()  # learns both addresses
        self.sysfs_device("0000:05:00.0")  # Blackwell now sits here; its saved directory 0000:01:00.0 is missing
        self.assertEqual(self.plugin(RaisingNvml(fake_cards())).absent(), [])

    def test_all_cards_out_and_nvml_raising_reports_both_absent(self):
        self.plugin(FakeNvml(fake_cards())).actuators()  # learns both addresses
        self.sysfs_base()  # no NVIDIA device is present at all
        self.assertEqual(sorted(self.plugin(RaisingNvml({})).absent()),
                         sorted(p + k for p in ("ada_", "blackwell_") for k in KEYS))

    def test_nvml_raising_with_a_card_at_an_unsaved_address_reports_nothing_absent(self):
        self.plugin(FakeNvml(fake_cards())).actuators()  # learns both addresses
        self.sysfs_card(BLACKWELL)  # Ada's directory is missing
        self.sysfs_device("0000:05:00.0")  # an NVIDIA display device at an address no card has saved
        self.assertEqual(self.plugin(RaisingNvml({})).absent(), [])

    def test_nvml_answering_without_a_card_and_an_unaccounted_nvidia_device_reports_nothing_absent(self):
        self.plugin(FakeNvml(fake_cards())).actuators()  # learns both addresses
        self.sysfs_card(BLACKWELL)  # Ada's directory is missing
        self.sysfs_device("0000:05:00.0")  # an unaccounted NVIDIA display device
        cards = fake_cards()
        del cards[ADA]  # NVML answers and does not list Ada
        self.assertEqual(self.plugin(FakeNvml(cards)).absent(), [])

    def test_a_non_nvidia_or_non_display_device_at_an_unsaved_address_does_not_block_absence(self):
        self.plugin(FakeNvml(fake_cards())).actuators()  # learns both addresses
        self.sysfs_card(BLACKWELL)  # Ada's directory is missing
        self.sysfs_device("0000:03:00.0", vendor="0x8086")  # an Intel display device
        self.sysfs_device("0000:04:00.0", cls="0x068000")  # an NVIDIA bridge, not a display device
        self.assertEqual(sorted(self.plugin(RaisingNvml({})).absent()), sorted("ada_" + k for k in KEYS))

    def test_an_unreadable_vendor_file_reports_nothing_absent(self):
        self.plugin(FakeNvml(fake_cards())).actuators()  # learns both addresses
        self.sysfs_card(BLACKWELL)  # Ada's directory is missing
        self.sysfs_device("0000:05:00.0", vendor=None)  # a device whose vendor file cannot be read
        self.assertEqual(self.plugin(RaisingNvml({})).absent(), [])

    def test_an_empty_enumeration_is_an_answer_and_a_card_with_a_missing_directory_is_absent(self):
        self.plugin(FakeNvml(fake_cards())).actuators()  # learns both addresses
        self.sysfs_card(BLACKWELL)  # Ada's directory is missing
        self.assertEqual(sorted(self.plugin(FakeNvml({})).absent()), sorted("ada_" + k for k in KEYS))

    def test_an_enumeration_without_one_card_judges_only_that_card_by_its_saved_address(self):
        self.plugin(FakeNvml(fake_cards())).actuators()  # learns both addresses
        self.sysfs_base()  # the devices directory is empty: no device is unaccounted
        cards = fake_cards()
        del cards[ADA]  # NVML answers and lists only Blackwell, which is never absent even with its directory missing
        self.assertEqual(sorted(self.plugin(FakeNvml(cards)).absent()), sorted("ada_" + k for k in KEYS))

    def test_a_bus_id_that_does_not_parse_is_no_address_and_a_malformed_saved_address_is_ignored(self):
        class Garbled(FakeNvml):
            def bus_id(self, uuid):
                return "not-a-bus-id"
        plugin = self.plugin(Garbled(fake_cards()))
        plugin.actuators()  # raises nothing
        self.assertEqual(plugin.absent(), [])
        os.makedirs(os.path.dirname(self.bus_ids_file()), exist_ok=True)
        with open(self.bus_ids_file(), "w") as f:
            json.dump({BLACKWELL: "../../etc", ADA: "0000:02:00.8"}, f)
        gone = fake_cards()
        gone.clear()
        self.assertEqual(self.plugin(FakeNvml(gone)).absent(), [])  # neither entry is an address: nothing is judged absent

    def test_a_missing_devices_directory_reports_nothing_absent(self):
        self.plugin(FakeNvml(fake_cards())).actuators()  # saved addresses for both cards; no sysfs devices directory at all
        self.assertEqual(self.plugin(RaisingNvml({})).absent(), [])

    def test_a_listed_card_that_takes_another_cards_saved_address_removes_it_from_that_card(self):
        self.plugin(FakeNvml(fake_cards())).actuators()  # Blackwell saved at 01, Ada at 02
        taker = BusIds({BLACKWELL: fake_cards()[BLACKWELL]}, {BLACKWELL: BUS_IDS[ADA]})
        self.plugin(taker).actuators()  # Blackwell is listed at Ada's old address
        with open(self.bus_ids_file()) as f:
            doc = json.load(f)
        self.assertEqual(doc[BLACKWELL], SYSFS_NAMES[ADA])
        self.assertNotIn(ADA, doc)

    def test_a_gone_card_whose_old_address_now_holds_a_listed_card_is_absent(self):
        self.plugin(FakeNvml(fake_cards())).actuators()  # Blackwell saved at 01, Ada at 02
        self.sysfs_device(SYSFS_NAMES[ADA])  # Ada's slot now holds an NVIDIA display device: Blackwell's
        taker = BusIds({BLACKWELL: fake_cards()[BLACKWELL]}, {BLACKWELL: BUS_IDS[ADA]})
        self.assertEqual(sorted(self.plugin(taker).absent()), sorted("ada_" + k for k in KEYS))

    def test_a_gone_card_whose_old_address_now_holds_a_non_nvidia_device_is_absent(self):
        self.plugin(FakeNvml(fake_cards())).actuators()  # Blackwell saved at 01, Ada at 02
        self.sysfs_card(BLACKWELL)  # Blackwell is present at its saved address
        self.sysfs_device(SYSFS_NAMES[ADA], vendor="0x8086")  # Ada's slot now holds an Intel display device
        cards = fake_cards()
        del cards[ADA]  # NVML answers and does not list Ada
        self.assertEqual(sorted(self.plugin(FakeNvml(cards)).absent()), sorted("ada_" + k for k in KEYS))

    def test_a_saved_address_with_an_unreadable_vendor_file_is_not_absent(self):
        self.plugin(FakeNvml(fake_cards())).actuators()  # Blackwell saved at 01, Ada at 02
        self.sysfs_card(BLACKWELL)
        self.sysfs_device(SYSFS_NAMES[ADA], vendor=None)  # Ada's slot: its vendor file cannot be read
        plugin = self.plugin(RaisingNvml({}))
        self.assertTrue(plugin._names_a_card(SYSFS_NAMES[ADA]))  # S2 holds the slot as present
        self.assertEqual(plugin.absent(), [])  # and the R5 scan blocks every absence as well

    def test_a_vacated_card_listed_again_is_no_longer_vacated(self):
        self.plugin(FakeNvml(fake_cards())).actuators()  # Blackwell at 01, Ada at 02
        self.plugin(BusIds({BLACKWELL: fake_cards()[BLACKWELL]}, {BLACKWELL: BUS_IDS[ADA]})).actuators()  # Blackwell takes 02: Ada vacated
        self.plugin(BusIds({BLACKWELL: fake_cards()[BLACKWELL]}, {BLACKWELL: BUS_IDS[BLACKWELL]})).actuators()  # Blackwell back at 01
        self.plugin(BusIds({ADA: fake_cards()[ADA]}, {ADA: BUS_IDS[ADA]})).actuators()  # Ada listed again at her own address 02
        self.sysfs_card(BLACKWELL)
        self.sysfs_card(ADA)
        self.assertEqual(self.plugin(RaisingNvml({})).absent(), [])  # both directories present, nothing unaccounted
        with open(self.bus_ids_file()) as f:
            doc = json.load(f)
        self.assertNotIn(ADA, doc.get("_vacated", {}))

    def test_a_vacated_card_stays_absent_across_a_restart(self):
        os.makedirs(os.path.dirname(self.bus_ids_file()))
        with open(self.bus_ids_file(), "w") as f:
            json.dump({BLACKWELL: SYSFS_NAMES[ADA], "_vacated": {ADA: SYSFS_NAMES[ADA]}}, f)  # Blackwell took Ada's address
        self.sysfs_device(SYSFS_NAMES[ADA])  # one NVIDIA display device there: Blackwell's
        restarted = self.plugin(RaisingNvml({}))  # a new plugin instance; NVML raises
        self.assertEqual(sorted(restarted.absent()), sorted("ada_" + k for k in KEYS))

    def test_nvml_enumerating_every_card_names_none_absent(self):
        self.assertEqual(self.plugin(FakeNvml(fake_cards())).absent(), [])

    def test_core_run_lists_floors_and_claims_nothing(self):
        fake = FakeNvml(fake_cards())
        core = Core(write_config(self.root, []))
        core.plugins["nvml-gpu"] = self.plugin(fake)
        core.plugin_enable("nvml-gpu", True, "test")
        core.tick()
        listed = core.listing()["actuators"]
        self.assertEqual(listed["nvml-gpu/ada_power_limit_w"]["floor"], 30)
        self.assertEqual(listed["nvml-gpu/blackwell_locked_gfx_max_mhz"]["floor"], 210)
        self.assertEqual(core.status()["claims"], {})
        self.assertEqual(fake.calls, [])

    def test_owner_active_raises_owner_active_and_claims_nothing(self):
        fake = FakeNvml({BLACKWELL: card(90, (55, 95)), ADA: card(40, (25, 65))})
        with self.assertRaises(OwnerActive):
            self.plugin(fake, active=("ultra-powerguard.service",)).claim("blackwell_power_limit_w")
        self.assertFalse(os.path.exists(os.path.join(self.root, "var", "lib", "boardctl", "nvml-gpu-saved.json")))

    def test_prior_is_the_first_saved_prior_across_a_restart(self):
        fake = FakeNvml({BLACKWELL: card(90, (55, 95)), ADA: card(40, (25, 65))})
        self.assertIsNone(self.plugin(fake).prior("blackwell_power_limit_w"))
        self.plugin(fake).claim("blackwell_power_limit_w")  # saves 90
        self.assertEqual(self.plugin(fake).prior("blackwell_power_limit_w"), 90)
        self.assertIsNone(self.plugin(fake).prior("ada_power_limit_w"))

    def test_core_writes_stay_inside_nvml_bounds(self):
        writes = 0
        for seed in range(100):
            rng = random.Random(seed)
            tmp = os.path.join(self.root, f"seed{seed}")
            fake = FakeNvml(fake_cards())
            targets = {key: rng.randint(-2000, 5000) for key in CORE_KEYS}
            core = Core(write_config(tmp, CORE_KEYS, targets))
            core.plugins["nvml-gpu"] = NvmlGpuPlugin(nvml=fake, service_active=lambda unit: False, root=tmp)
            core.plugin_enable("nvml-gpu", True, "fuzz")
            for _ in range(6):
                core.tick()
            self.assertEqual(len(core.claims), len(CORE_KEYS))
            core.shutdown()
            self.assertEqual(fake.cards[BLACKWELL]["power"], 100)  # unmanaged here: the power limit is never written
            for entry in journal_writes(tmp):
                lo, hi = BOUNDS[entry["key"].split("/", 1)[1]]
                self.assertTrue(lo <= entry["new"] <= hi, entry)
                writes += 1
        self.assertGreater(writes, 0)

    def write_boot(self, boot, doc):
        proc = os.path.join(self.root, "proc", "sys", "kernel", "random")
        os.makedirs(proc, exist_ok=True)
        with open(os.path.join(proc, "boot_id"), "w") as f:
            f.write(boot)
        path = os.path.join(self.root, "var", "lib", "boardctl", "nvml-gpu-saved.json")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            json.dump(doc, f)

    def test_a_saved_prior_from_another_boot_is_dropped(self):
        self.write_boot("boot-now", {"_boot_id": "boot-before", "blackwell_power_limit_w": 70})
        plugin = self.plugin(FakeNvml(fake_cards()))
        plugin.claim("blackwell_power_limit_w")
        self.assertEqual(self.saved()["blackwell_power_limit_w"], 100)  # the hardware value, not the stale prior of a gone boot
        self.assertEqual(self.saved()["_boot_id"], "boot-now")

    def test_a_saved_prior_from_the_same_boot_is_kept(self):
        self.write_boot("boot-now", {"_boot_id": "boot-now", "blackwell_power_limit_w": 70})
        plugin = self.plugin(FakeNvml(fake_cards()))
        plugin.claim("blackwell_power_limit_w")
        self.assertEqual(self.saved()["blackwell_power_limit_w"], 70)

    def test_set_writes_and_reads_back_p0_and_p2(self):
        fake = FakeNvml(fake_cards())
        self.plugin(fake).write("blackwell_gfx_offset_mhz", 120)
        self.assertEqual((fake.state[(BLACKWELL, 0, 0)], fake.state[(BLACKWELL, 0, 2)]), (120, 120))
        self.assertEqual([c for c in fake.calls if c[0] == "set_clock_offset"],
                         [("set_clock_offset", BLACKWELL, 0, 0, 120), ("set_clock_offset", BLACKWELL, 0, 2, 120)])

    def test_a_state_answering_not_supported_is_skipped(self):
        fake = FakeNvml(fake_cards())
        fake.unsupported.add((BLACKWELL, 0, 2))
        self.plugin(fake).write("blackwell_gfx_offset_mhz", 120)
        self.assertEqual((fake._value(BLACKWELL, 0, 0), fake._value(BLACKWELL, 0, 2)), (120, 0))

    def test_p0_unsupported_reads_p2_and_writes_p2_alone(self):
        fake = FakeNvml(fake_cards())
        fake.unsupported.add((BLACKWELL, 0, 0))
        fake.state[(BLACKWELL, 0, 2)] = 33
        plugin = self.plugin(fake)
        reads = plugin.read()
        self.assertEqual((reads["blackwell_gfx_offset_mhz"], reads["blackwell_offset_states_covered"]), (33, 1))
        plugin.write("blackwell_gfx_offset_mhz", 120)
        self.assertEqual(fake.state[(BLACKWELL, 0, 2)], 120)
        self.assertFalse(any(c[0] == "set_clock_offset" and c[3] == 0 for c in fake.calls))

    def test_all_states_not_supported_refuses_and_sends_nothing(self):
        fake = FakeNvml(fake_cards())
        fake.unsupported |= {(BLACKWELL, 0, 0), (BLACKWELL, 0, 2)}
        with self.assertRaisesRegex(Refused, "blackwell_gfx_offset_mhz no supported state"):
            self.plugin(fake).write("blackwell_gfx_offset_mhz", 120)
        self.assertEqual(fake.calls, [])

    def test_a_readback_failure_stops_the_loop_and_puts_back_the_state_sent(self):
        fake = FakeNvml(fake_cards(), offset_skew=50)  # every set lands 50 MHz high: P0's readback is off
        with self.assertRaisesRegex(Refused, "blackwell_gfx_offset_mhz state 0 read back 170 after writing 120"):
            self.plugin(fake).write("blackwell_gfx_offset_mhz", 120)
        self.assertEqual(fake.state[(BLACKWELL, 0, 2)], 0)  # P2 is never sent
        self.assertEqual([c[3] for c in fake.calls if c[0] == "set_clock_offset"], [0, 0])  # the send, then the put-back
        self.assertEqual(fake.state[(BLACKWELL, 0, 0)], 50)  # the put-back of 0, landed 50 high

    def test_readings_follow_the_first_state_and_differ_is_an_int(self):
        fake = FakeNvml(fake_cards())
        fake.state[(BLACKWELL, 0, 2)] = 30
        reads = self.plugin(fake).read()
        self.assertEqual(reads["blackwell_gfx_offset_mhz"], 0)
        self.assertEqual(reads["blackwell_offset_states_covered"], 2)
        self.assertIs(type(reads["blackwell_offset_states_differ"]), int)
        self.assertEqual(reads["blackwell_offset_states_differ"], 1)
        self.assertEqual(reads["ada_offset_states_differ"], 0)

    def test_a_card_with_no_gfx_state_covers_zero_and_lists_no_gfx_key(self):
        fake = FakeNvml(fake_cards())
        fake.unsupported |= {(BLACKWELL, 0, 0), (BLACKWELL, 0, 2)}
        plugin = self.plugin(fake)
        self.assertEqual(plugin.read()["blackwell_offset_states_covered"], 0)
        keys = {a.id for a in plugin.actuators()}
        self.assertNotIn("blackwell_gfx_offset_mhz", keys)
        self.assertIn("blackwell_mem_offset_mhz", keys)

    def test_a_card_absent_from_nvml_reads_all_four_offset_readings_as_none(self):
        reads = self.plugin(FakeNvml({ADA: fake_cards()[ADA]})).read()
        for key in ("gfx_offset_mhz", "mem_offset_mhz", "offset_states_covered", "offset_states_differ"):
            self.assertIsNone(reads["blackwell_" + key])

    def test_bounds_that_do_not_overlap_list_nothing_and_log_once(self):
        class Apart(FakeNvml):
            def clock_offset(self, uuid, type_, pstate):
                cur, lo, hi = super().clock_offset(uuid, type_, pstate)
                return (cur, 500, 600) if (type_, pstate) == (0, 2) else (cur, lo, hi)
        plugin = self.plugin(Apart(fake_cards()))
        with self.assertLogs("boardctl.nvml_gpu", level="WARNING") as logs:
            plugin.actuators()
            plugin.actuators()
        self.assertNotIn("blackwell_gfx_offset_mhz", {a.id for a in plugin.actuators()})
        self.assertEqual(sum("blackwell_gfx_offset_mhz" in line for line in logs.output), 1)

    def test_without_the_versioned_api_the_pair_is_one_state_logged_once_per_card(self):
        fake = FakeNvml(fake_cards(), missing=("ClockOffsets",))
        plugin = self.plugin(fake)
        with self.assertLogs("boardctl.nvml_gpu", level="WARNING") as logs:
            reads = plugin.read()
            acts = {a.id: (a.min, a.max) for a in plugin.actuators()}
            plugin.read()
        self.assertEqual(reads["blackwell_offset_states_covered"], 1)
        self.assertEqual(reads["blackwell_offset_states_differ"], 0)
        self.assertEqual(acts["blackwell_gfx_offset_mhz"], (-300, 200))
        plugin.write("blackwell_gfx_offset_mhz", 120)
        self.assertEqual(fake.state[(BLACKWELL, 0, "vf")], 120)
        self.assertEqual(len(logs.output), 2)  # one line for each card
        self.assertTrue(any("nvml-gpu: blackwell has no versioned clock offset API" in line for line in logs.output))

    def test_claim_saves_each_state_and_release_restores_each(self):
        fake = FakeNvml(fake_cards())
        fake.state[(BLACKWELL, 0, 0)], fake.state[(BLACKWELL, 0, 2)] = 11, 22
        plugin = self.plugin(fake)
        plugin.claim("blackwell_gfx_offset_mhz")
        self.assertEqual(self.saved(), {"blackwell_gfx_offset_mhz": {"0": 11, "2": 22}})
        plugin.write("blackwell_gfx_offset_mhz", 120)
        plugin.release("blackwell_gfx_offset_mhz")
        self.assertEqual((fake.state[(BLACKWELL, 0, 0)], fake.state[(BLACKWELL, 0, 2)]), (11, 22))
        self.assertEqual(self.saved(), {})

    def test_claim_after_a_restart_keeps_the_saved_offset_priors(self):
        fake = FakeNvml(fake_cards())
        fake.state[(BLACKWELL, 0, 0)], fake.state[(BLACKWELL, 0, 2)] = 11, 22
        self.plugin(fake).claim("blackwell_gfx_offset_mhz")
        self.plugin(fake).write("blackwell_gfx_offset_mhz", 120)
        restarted = self.plugin(fake)
        restarted.claim("blackwell_gfx_offset_mhz")  # must keep 11 and 22, not save 120
        restarted.release("blackwell_gfx_offset_mhz")
        self.assertEqual((fake.state[(BLACKWELL, 0, 0)], fake.state[(BLACKWELL, 0, 2)]), (11, 22))

    def test_each_saved_shape_restores_through_each_api(self):
        aid = "blackwell_gfx_offset_mhz"
        cases = [
            ("single number, versioned", (), 42, {(0, 0): 42, (0, 2): 42}),
            ("vf entry, versioned", (), {"vf": 42}, {(0, 0): 42, (0, 2): 42}),
            ("0 and 2 entries, fallback", ("ClockOffsets",), {"0": 7, "2": 9}, {(0, "vf"): 7}),
            ("single number, fallback", ("ClockOffsets",), 42, {(0, "vf"): 42}),
            ("vf entry, fallback", ("ClockOffsets",), {"vf": 42}, {(0, "vf"): 42}),
            ("0 and 2 entries, versioned", (), {"0": 3, "2": 9}, {(0, 0): 3, (0, 2): 9}),
        ]
        for name, missing, shape, expected in cases:
            with self.subTest(name):
                fake = FakeNvml(fake_cards(), missing=missing)
                self.write_boot("boot-now", {"_boot_id": "boot-now", aid: shape})
                plugin = self.plugin(fake)
                plugin.claim(aid)
                plugin.release(aid)
                for (type_, pstate), value in expected.items():
                    self.assertEqual(fake.state[(BLACKWELL, type_, pstate)], value)

    def test_release_without_a_claim_prior_sends_nothing(self):
        fake = FakeNvml(fake_cards())
        with self.assertRaisesRegex(RuntimeError, "no saved value"):
            self.plugin(fake).release("blackwell_gfx_offset_mhz")
        self.assertEqual(fake.calls, [])

    def test_release_with_no_supported_state_drops_the_priors_and_logs_once(self):
        fake = FakeNvml(fake_cards())
        plugin = self.plugin(fake)
        plugin.claim("blackwell_gfx_offset_mhz")
        fake.unsupported |= {(BLACKWELL, 0, 0), (BLACKWELL, 0, 2)}
        with self.assertLogs("boardctl.nvml_gpu", level="WARNING") as logs:
            plugin.release("blackwell_gfx_offset_mhz")
        self.assertEqual(self.saved(), {})
        self.assertEqual(len(logs.output), 1)

    def test_nvml_error_is_a_runtime_error_carrying_its_rc(self):
        err = NvmlError("nvmlDeviceGetClockOffsets", 3)
        self.assertIsInstance(err, RuntimeError)
        self.assertEqual(err.rc, 3)

    def check_write(self, fake, root, aid, uuid, type_, targets, call, stats, release=False):
        """Runs one write or release and checks I1 to I4 on it: I1 and I2 on a Refused, I3 on a success, I4 on a release."""
        pre = {s: fake._value(uuid, type_, s) for s in PSTATES}
        before = saved_at(root).get(aid)
        try:
            call()
            raised = None
        except Refused as exc:
            raised = str(exc)
        now = {s: fake._value(uuid, type_, s) for s in PSTATES}
        if raised is None:
            stats["ok"] += 1
            for s in PSTATES:  # I3
                self.assertLessEqual(abs(now[s] - targets[s]), nvml_gpu.OFFSET_STEP_MHZ, (aid, s, now, targets))
            if release:  # I4
                self.assertNotIn(aid, saved_at(root))
            return
        stats["refused"] += 1
        for s in PSTATES:  # I1: above both its pre-write value and its target only when a re-read or put-back raised
            if now[s] > max(pre[s], targets[s]):
                self.assertTrue(f"state {s} re-read failed" in raised or f"state {s} putting" in raised, (raised, now, pre))
                stats["i1"] += 1
            if pre[s] <= targets[s] and now[s] != pre[s]:  # I2: a raise is put back, unless the put-back raised
                self.assertIn(f"state {s} putting", raised, (raised, now, pre))
                stats["i2"] += 1
        if release:  # I4: a refused release keeps every claim prior for the key
            self.assertEqual(saved_at(root).get(aid), before)

    @in_parts(500, 8)
    def test_offset_invariants_hold_over_500_seeds(self, seeds):
        """I1 to I4 over 500 seeds of 200 random steps: sets, sets to the held reading, claims, releases and queued faults."""
        stats = {"ok": 0, "refused": 0, "i1": 0, "i2": 0}
        for seed in seeds:
            rng = random.Random(seed)
            root = os.path.join(self.root, f"seed{seed}")
            fake = FakeNvml(fake_cards())
            plugin = NvmlGpuPlugin(nvml=fake, service_active=lambda unit: False, root=root)
            for _ in range(200):
                aid = rng.choice(OFFSET_AIDS)
                uuid = BLACKWELL if aid.startswith("blackwell_") else ADA
                type_ = 0 if "gfx" in aid else 2
                if rng.random() < 0.3:
                    inject_fault(fake, rng, uuid, type_)
                roll = rng.random()
                if roll < 0.55:
                    value = rng.randint(-300, 200) if roll < 0.45 else plugin.read()[aid]
                    if value is not None:
                        self.check_write(fake, root, aid, uuid, type_, {s: value for s in PSTATES},
                                         lambda: plugin.write(aid, value), stats)
                elif roll < 0.75:
                    before = saved_at(root).get(aid)
                    try:
                        plugin.claim(aid)
                    except RuntimeError:
                        self.assertEqual(saved_at(root).get(aid), before)
                else:
                    prior = saved_at(root).get(aid)
                    calls = len(fake.calls)
                    if prior is None:
                        with self.assertRaises(RuntimeError):
                            plugin.release(aid)
                        self.assertEqual(len(fake.calls), calls)
                    else:
                        targets = {int(k): v for k, v in prior.items()}
                        self.check_write(fake, root, aid, uuid, type_, targets, lambda: plugin.release(aid), stats, release=True)
            for site, n in fake.taken.items():
                stats[site] = stats.get(site, 0) + n
        for site in ("pre", "readback", "reread", "listing", "send", "putback"):
            self.assertGreater(stats.get(site, 0), 0, site)  # every call site took faults
        self.assertGreater(stats["i1"], 0)  # the I1 exception branch ran
        self.assertGreater(stats["i2"], 0)  # the I2 "putting" check ran
        self.assertGreater(stats["ok"], 0)
        self.assertGreater(stats["refused"], 0)
        print("fuzz counters:", {k: stats[k] for k in sorted(stats)})

    def test_has_clock_offsets_needs_both_symbols(self):
        class Lib:  # the Get symbol only: the Set symbol is missing
            nvmlDeviceGetClockOffsets = staticmethod(lambda *a: 0)
        api = nvml_gpu._CtypesNvml()
        with mock.patch.object(api, "_library", return_value=Lib()):
            self.assertFalse(api.has_clock_offsets())

    def test_differ_is_0_at_the_step_and_1_past_it(self):
        for gap, want in ((10, 0), (11, 1)):
            fake = FakeNvml(fake_cards())
            fake.state[(BLACKWELL, 0, 2)] = gap
            self.assertEqual(self.plugin(fake).read()["blackwell_offset_states_differ"], want)

    def test_put_back_runs_in_reverse_order_when_p2_reads_back_wrong(self):
        fake = FakeNvml(fake_cards())
        fake.inject("set_clock_offset", BLACKWELL, 0, 2, skew=40)  # P2's send lands 40 high
        with self.assertRaises(Refused):
            self.plugin(fake).write("blackwell_gfx_offset_mhz", 120)
        self.assertEqual([c[3] for c in fake.calls if c[0] == "set_clock_offset"], [0, 2, 2, 0])  # sends, then P2 before P0

    def test_a_raising_re_read_still_puts_the_prior_back(self):
        class ReRead(FakeNvml):  # the readback after P0's send passes, the re-read after it raises
            sets, after = 0, None

            def set_clock_offset(self, uuid, type_, pstate, mhz):
                self.sets += 1
                if self.sets == 1:
                    self.after = 1
                super().set_clock_offset(uuid, type_, pstate, mhz + (40 if self.sets == 1 else 0))

            def clock_offset(self, uuid, type_, pstate):
                if self.after == 0:
                    self.after = None
                    raise NvmlError("nvmlDeviceGetClockOffsets", 999)
                if self.after is not None:
                    self.after -= 1
                return super().clock_offset(uuid, type_, pstate)
        fake = ReRead(fake_cards())
        with self.assertRaisesRegex(Refused, "state 0 re-read failed"):
            self.plugin(fake).write("blackwell_gfx_offset_mhz", 120)
        self.assertEqual(fake._value(BLACKWELL, 0, 0), 0)  # the prior is back

    def test_a_lowering_that_reads_back_low_is_not_put_back(self):
        fake = FakeNvml(fake_cards())
        fake.state[(BLACKWELL, 0, 0)] = 100
        fake.inject("set_clock_offset", BLACKWELL, 0, 0, skew=-40)  # the send of 0 lands at -40
        with self.assertRaises(Refused):
            self.plugin(fake).write("blackwell_gfx_offset_mhz", 0)
        self.assertEqual(fake._value(BLACKWELL, 0, 0), -40)  # the lowering stays where it read back
        self.assertEqual([c[3] for c in fake.calls if c[0] == "set_clock_offset"], [0])

    def test_a_state_answering_rc3_on_its_pre_write_get_is_skipped(self):
        fake = PreWriteRc3(fake_cards(), {0})
        self.plugin(fake).write("blackwell_gfx_offset_mhz", 120)
        self.assertEqual([c[3] for c in fake.calls if c[0] == "set_clock_offset"], [2])
        self.assertEqual(fake._value(BLACKWELL, 0, 2), 120)

    def test_every_state_rc3_on_its_pre_write_get_raises_no_supported_state(self):
        fake = PreWriteRc3(fake_cards(), {0, 2})
        with self.assertRaisesRegex(Refused, "blackwell_gfx_offset_mhz no supported state"):
            self.plugin(fake).write("blackwell_gfx_offset_mhz", 120)
        self.assertEqual(fake.calls, [])

    def test_prior_takes_the_0_entry_before_the_2_entry(self):
        self.write_boot("boot-now", {"_boot_id": "boot-now", "blackwell_gfx_offset_mhz": {"0": 5, "2": 7}})
        self.assertEqual(self.plugin(FakeNvml(fake_cards())).prior("blackwell_gfx_offset_mhz"), 5)

    def test_clock_offset_struct_and_version_are_pinned(self):
        self.assertEqual([f[0] for f in nvml_gpu._ClockOffset._fields_],
                         ["version", "type", "pstate", "clockOffsetMHz", "minClockOffsetMHz", "maxClockOffsetMHz"])
        self.assertEqual(ctypes.sizeof(nvml_gpu._ClockOffset), 24)
        self.assertEqual(nvml_gpu.CLOCK_OFFSET_VERSION, 24 | (1 << 24))

    def test_rc3_on_a_readback_after_a_send_is_a_failure(self):
        fake = FakeNvml(fake_cards())
        fake.inject("clock_offset", BLACKWELL, 0, 0, exc=NvmlError("nvmlDeviceGetClockOffsets", 3), site="readback")
        with self.assertRaisesRegex(Refused, r"blackwell_gfx_offset_mhz state 0 NvmlError$"):
            self.plugin(fake).write("blackwell_gfx_offset_mhz", 120)
        self.assertEqual([c for c in fake.calls if c[0] == "set_clock_offset"],
                         [("set_clock_offset", BLACKWELL, 0, 0, 120), ("set_clock_offset", BLACKWELL, 0, 0, 0)])  # the send, then the put-back
        self.assertEqual(fake._value(BLACKWELL, 0, 0), 0)

    def test_a_put_back_that_raises_is_named_in_the_refusal(self):
        fake = FakeNvml(fake_cards())
        fake.inject("set_clock_offset", BLACKWELL, 0, 0, skew=40, site="send")  # P0 lands 40 high
        fake.inject("set_clock_offset", BLACKWELL, 0, 0, exc=NvmlError("nvmlDeviceSetClockOffsets", 999), site="putback")
        with self.assertRaisesRegex(Refused, r"state 0 read back 160 after writing 120; state 0 putting 0 back failed: NvmlError$"):
            self.plugin(fake).write("blackwell_gfx_offset_mhz", 120)

    def test_a_pre_write_get_that_raises_is_a_failure_not_a_skip(self):
        fake = FakeNvml(fake_cards())
        fake.inject("clock_offset", BLACKWELL, 0, 0, exc=NvmlError("nvmlDeviceGetClockOffsets", 999), site="pre")
        with self.assertRaisesRegex(Refused, r"blackwell_gfx_offset_mhz state 0 NvmlError$"):
            self.plugin(fake).write("blackwell_gfx_offset_mhz", 120)
        self.assertEqual(fake.calls, [])  # nothing sent

    def test_a_listing_fault_is_refused_by_state_and_type_never_by_text(self):
        fake = FakeNvml(fake_cards())
        fake.inject("clock_offset", BLACKWELL, 0, 2, exc=RuntimeError("secret-text"), site="listing")
        with self.assertRaises(Refused) as ctx:
            self.plugin(fake).write("blackwell_gfx_offset_mhz", 120)
        self.assertEqual(str(ctx.exception), "blackwell_gfx_offset_mhz state 2 RuntimeError")
        self.assertEqual(fake.calls, [])

    def test_offset_bounds_come_from_each_card_read_live(self):
        cards = fake_cards()
        cards[ADA]["gpc_bounds"] = (-250, 150)
        acts = {a.id: (a.min, a.max) for a in self.plugin(FakeNvml(cards)).actuators()}
        self.assertEqual(acts["ada_gfx_offset_mhz"], (-250, 150))
        self.assertEqual(acts["blackwell_gfx_offset_mhz"], (-300, 200))

    def test_covered_is_computed_on_each_read(self):
        fake = FakeNvml(fake_cards())
        plugin = self.plugin(fake)
        self.assertEqual(plugin.read()["blackwell_offset_states_covered"], 2)
        fake.unsupported.add((BLACKWELL, 0, 0))
        self.assertEqual(plugin.read()["blackwell_offset_states_covered"], 1)

    def test_a_send_that_lands_and_raises_is_put_back(self):
        class LandsThenRaises(FakeNvml):
            def set_clock_offset(self, uuid, type_, pstate, mhz):
                if (pstate, mhz) == (0, 120):  # P0's send lands, then raises
                    self.calls.append(("set_clock_offset", uuid, type_, pstate, mhz))
                    self.state[(uuid, type_, pstate)] = mhz
                    raise NvmlError("nvmlDeviceSetClockOffsets", 999)
                super().set_clock_offset(uuid, type_, pstate, mhz)
        fake = LandsThenRaises(fake_cards())
        with self.assertRaisesRegex(Refused, "blackwell_gfx_offset_mhz state 0 NvmlError$"):
            self.plugin(fake).write("blackwell_gfx_offset_mhz", 120)
        self.assertEqual([c[3:] for c in fake.calls if c[0] == "set_clock_offset"], [(0, 120), (0, 0)])  # the landed send, then its put-back
        self.assertEqual(fake._value(BLACKWELL, 0, 0), 0)
        self.assertEqual(fake._value(BLACKWELL, 0, 2), 0)  # P2 is never sent

    def test_claim_writes_the_shape_of_the_api_in_use(self):
        aid = "blackwell_gfx_offset_mhz"
        cases = [
            ("single number, versioned", (), 42, {"0": 42, "2": 42}),
            ("vf entry, versioned", (), {"vf": 42}, {"0": 42, "2": 42}),
            ("0 and 2 entries, versioned", (), {"0": 3, "2": 9}, {"0": 3, "2": 9}),
            ("single number, fallback", ("ClockOffsets",), 42, {"vf": 42}),
            ("vf entry, fallback", ("ClockOffsets",), {"vf": 42}, {"vf": 42}),
            ("0 and 2 entries, fallback", ("ClockOffsets",), {"0": 7, "2": 9}, {"vf": 7}),
        ]
        for name, missing, shape, expected in cases:
            with self.subTest(name):
                self.write_boot("boot-now", {"_boot_id": "boot-now", aid: shape})
                self.plugin(FakeNvml(fake_cards(), missing=missing)).claim(aid)
                self.assertEqual(saved_at(self.root)[aid], expected)

    def test_claim_with_no_supported_state_raises_and_saves_nothing(self):
        fake = FakeNvml(fake_cards())
        fake.unsupported |= {(BLACKWELL, 0, 0), (BLACKWELL, 0, 2)}
        with self.assertRaisesRegex(RuntimeError, "has no supported state"):
            self.plugin(fake).claim("blackwell_gfx_offset_mhz")
        self.assertNotIn("blackwell_gfx_offset_mhz", saved_at(self.root))

    def test_a_claim_whose_read_fails_saves_nothing_for_the_key(self):
        fake = FakeNvml(fake_cards())
        fake.inject("clock_offset", BLACKWELL, 0, 2, exc=NvmlError("nvmlDeviceGetClockOffsets", 999), site="listing")
        with self.assertRaisesRegex(RuntimeError, "cannot read the current value"):
            self.plugin(fake).claim("blackwell_gfx_offset_mhz")
        self.assertNotIn("blackwell_gfx_offset_mhz", saved_at(self.root))

    def test_release_with_every_pre_write_get_rc3_drops_the_priors_and_logs_once(self):
        aid = "blackwell_gfx_offset_mhz"
        fake = FakeNvml(fake_cards())
        plugin = self.plugin(fake)
        with self.assertLogs("boardctl.nvml_gpu", level="WARNING") as logs:
            for _ in range(2):  # the listing answers; every pre-write get answers rc 3
                plugin.claim(aid)
                for state in PSTATES:
                    fake.inject("clock_offset", BLACKWELL, 0, state, exc=NvmlError("nvmlDeviceGetClockOffsets", 3), site="pre")
                plugin.release(aid)  # returns without raising
                self.assertEqual(saved_at(self.root), {})
        self.assertEqual(fake.calls, [])
        self.assertEqual(logs.output, [f"WARNING:boardctl.nvml_gpu:nvml-gpu: {aid} has no supported state; claim priors dropped"])

    def test_a_refused_release_keeps_every_claim_prior(self):
        aid = "blackwell_gfx_offset_mhz"
        fake = FakeNvml(fake_cards())
        fake.state[(BLACKWELL, 0, 0)], fake.state[(BLACKWELL, 0, 2)] = 11, 22
        plugin = self.plugin(fake)
        plugin.claim(aid)
        fake.inject("set_clock_offset", BLACKWELL, 0, 2, exc=NvmlError("nvmlDeviceSetClockOffsets", 999), site="send")
        with self.assertRaisesRegex(Refused, "state 2 NvmlError"):
            plugin.release(aid)
        self.assertEqual(saved_at(self.root), {aid: {"0": 11, "2": 22}})

    def test_ctypes_clock_offset_calls_raise_nvml_error_with_the_rc(self):
        class Lib:
            nvmlDeviceGetClockOffsets = staticmethod(lambda *args: 3)
        api = nvml_gpu._CtypesNvml()
        with mock.patch.object(api, "_library", return_value=Lib()), \
                mock.patch.object(api, "_handle", return_value=ctypes.c_void_p()):
            with self.assertRaises(NvmlError) as ctx:
                api.clock_offset("GPU-x", 0, 0)
        self.assertEqual(ctx.exception.rc, 3)

    def test_fallback_whose_pair_answers_not_supported_covers_zero_and_lists_no_gfx_key(self):
        fake = FakeNvml(fake_cards(), missing=("ClockOffsets",))
        fake.unsupported.add((BLACKWELL, 0, "vf"))
        plugin = self.plugin(fake)
        self.assertEqual(plugin.read()["blackwell_offset_states_covered"], 0)
        keys = {a.id for a in plugin.actuators()}
        self.assertNotIn("blackwell_gfx_offset_mhz", keys)
        self.assertIn("blackwell_mem_offset_mhz", keys)

    def test_prior_reads_the_saved_file_without_any_nvml_call(self):
        self.write_boot("boot-now", {"_boot_id": "boot-now", "blackwell_gfx_offset_mhz": {"0": 5, "2": 7}})
        with mock.patch("ctypes.CDLL", side_effect=OSError("prior must not call NVML")):
            self.assertEqual(NvmlGpuPlugin(root=self.root).prior("blackwell_gfx_offset_mhz"), 5)

    def test_a_raising_re_read_of_a_lowering_is_not_put_back(self):
        fake = FakeNvml(fake_cards())
        fake.state[(BLACKWELL, 0, 0)] = 100  # P0 lowers from 100 to 0 and lands
        fake.inject("set_clock_offset", BLACKWELL, 0, 2, skew=40, site="send")  # P2 lands 40 high: the failure
        fake.inject("clock_offset", BLACKWELL, 0, 0, exc=NvmlError("nvmlDeviceGetClockOffsets", 999), site="reread")
        with self.assertRaisesRegex(Refused, r"state 2 read back 40 after writing 0; state 0 re-read failed$"):
            self.plugin(fake).write("blackwell_gfx_offset_mhz", 0)
        self.assertEqual(fake._value(BLACKWELL, 0, 0), 0)  # the lowering is not raised back to 100


class PreWriteRc3(FakeNvml):
    """Answers NOT_SUPPORTED on the pre-write get of each listed state; a state's first get is its listing probe."""

    def __init__(self, cards, states):
        super().__init__(cards)
        self.rc3, self.gets = set(states), {}

    def clock_offset(self, uuid, type_, pstate):
        self.gets[pstate] = self.gets.get(pstate, 0) + 1
        if self.gets[pstate] == 2 and pstate in self.rc3:
            raise NvmlError("nvmlDeviceGetClockOffsets", 3)
        return super().clock_offset(uuid, type_, pstate)


def saved_at(root):
    path = os.path.join(root, "var", "lib", "boardctl", "nvml-gpu-saved.json")
    if not os.path.exists(path):
        return {}
    with open(path) as f:
        return json.load(f)


def _send_sites():
    """The call site of each get and put in NvmlGpuPlugin._send_states, by line number, read from that function's source."""
    lines, start = inspect.getsourcelines(nvml_gpu.NvmlGpuPlugin._send_states)
    sites, reads = {}, []
    for number, text in enumerate(lines, start):
        code = text.strip()
        if code == "pre = self._read_state(uuid, type_, state)":
            sites[number] = "pre"
        elif code == "got = self._read_state(uuid, type_, state)":
            reads.append(number)  # the first is the readback, the second the re-read
        elif code == "self._put_state(uuid, type_, state, target)":
            sites[number] = "send"
        elif code == "self._put_state(uuid, type_, state, pre)":
            sites[number] = "putback"
    assert len(reads) == 2
    sites[reads[0]], sites[reads[1]] = "readback", "reread"
    return sites


SEND_SITES = _send_sites()


def call_site():
    """The call site of the plugin call that reached the fake: listing, or the _send_states line that made it, else None."""
    frame = sys._getframe(2)
    while frame is not None:
        if frame.f_code.co_name == "_supported_states":
            return "listing"
        if frame.f_code.co_name == "_send_states":
            return SEND_SITES.get(frame.f_lineno)
        frame = frame.f_back
    return None


def inject_fault(fake, rng, uuid, type_):
    """Queues one fault for a random call site: a get that raises at pre, readback, reread or listing; a send that lands high
    or raises; a put-back that raises. Set faults land on the send or put-back only, so a put-back never lands off silently."""
    pstate = rng.choice(PSTATES)
    roll = rng.random()
    if roll < 0.5:
        name, site = "clock_offset", rng.choice(("pre", "readback", "reread", "listing"))
        kw = {"exc": NvmlError("nvmlDeviceGetClockOffsets", 999)}
    elif roll < 0.7:
        name, site, kw = "set_clock_offset", "send", {"skew": rng.choice((-25, 25, 40))}
    elif roll < 0.85:
        name, site, kw = "set_clock_offset", "send", {"exc": NvmlError("nvmlDeviceSetClockOffsets", 999)}
    else:
        name, site = "set_clock_offset", "putback"
        kw = {"exc": NvmlError("nvmlDeviceSetClockOffsets", 999)}
    if any(f[:4] == (name, uuid, type_, pstate) and f[6] == site for f in fake.faults):
        return  # one pending fault per key and site
    fake.inject(name, uuid, type_, pstate, site=site, **kw)


class ServiceTimeoutTests(unittest.TestCase):
    def test_service_active_passes_the_timeout(self):
        with mock.patch.object(nvml_gpu.subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=0)
            self.assertTrue(nvml_gpu._service_active("unit.service"))
        self.assertEqual(run.call_args.kwargs["timeout"], nvml_gpu.SERVICE_TIMEOUT_S)

    def test_service_active_reads_a_timeout_as_active(self):
        with mock.patch.object(nvml_gpu.subprocess, "run", side_effect=nvml_gpu.subprocess.TimeoutExpired("systemctl", 5)):
            self.assertTrue(nvml_gpu._service_active("unit.service"))


if __name__ == "__main__":
    unittest.main()
