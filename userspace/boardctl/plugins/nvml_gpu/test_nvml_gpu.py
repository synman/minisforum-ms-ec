"""nvml_gpu tests: a fake NVML only; no libnvidia-ml and no systemd."""
import json
import os
import random
import shutil
import tempfile
import unittest
from unittest import mock

from userspace.boardctl.core import Core
from userspace.boardctl.plugin import OwnerActive, Refused
from userspace.boardctl.plugins.nvml_gpu import NvmlGpuPlugin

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

    def power_limit_bounds_w(self, uuid):
        return self.cards[uuid]["bounds"]

    def power_limit_w(self, uuid):
        return self.cards[uuid]["power"]

    def set_power_limit_w(self, uuid, watts):
        self.calls.append(("power", uuid, watts))
        self.cards[uuid]["power"] = watts + self.skew

    def power_draw_w(self, uuid):
        return self.cards[uuid]["draw"] / 1000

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

    def vf_offset(self, uuid, domain):
        return self.cards[uuid][OFFSET[domain]]

    def vf_offset_bounds(self, uuid, domain):
        if domain in self.missing:
            raise AttributeError(f"nvmlDeviceGet{domain}MinMaxVfOffset")
        return self.cards[uuid][OFFSET[domain] + "_bounds"]

    def set_vf_offset(self, uuid, domain, mhz):
        self.calls.append(("offset", uuid, domain, mhz))
        self.cards[uuid][OFFSET[domain]] = mhz + self.offset_skew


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
        gone = self.plugin(FakeNvml(fake_cards(), missing=("GpcClk",)))
        self.assertIsNone(gone.floor("ada_gfx_offset_mhz", {"nvml-gpu/ada_gfx_offset_mhz": 0}))

    def test_offset_not_listed_when_bounds_function_missing(self):
        keys = {a.id for a in self.plugin(FakeNvml(fake_cards(), missing=("GpcClk",))).actuators()}
        self.assertNotIn("blackwell_gfx_offset_mhz", keys)
        self.assertIn("blackwell_mem_offset_mhz", keys)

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


if __name__ == "__main__":
    unittest.main()
