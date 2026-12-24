"""boardctl tests: plugin contract, config, claims, trips, API, journal and the invariant fuzz."""
import contextlib
import copy
import dataclasses
import grp
import hashlib
import io
import json
import os
import random
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from . import api as api_mod
from . import budget as budget_mod
from . import config as config_mod
from . import core as core_mod
from . import plugin as plugin_mod
from .core import Core, Refused
from .plugins.cpu_power import CpuPowerPlugin
from .plugins.cpu_power.test_cpu_power import limit, make_tree
from .plugins.nvml_gpu import NvmlGpuPlugin
from .plugins.nvml_gpu.test_nvml_gpu import ADA, BLACKWELL, FakeNvml, card
from .seed_parts import in_parts

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


def setUpModule():
    """A Core on root "/" never reads or writes the machine's own last good config file."""
    for name in ("_save_last_good", "_read_last_good"):
        def guarded(self, *args, _real=getattr(Core, name)):
            return None if self.root == "/" else _real(self, *args)
        patcher = mock.patch.object(Core, name, guarded)
        patcher.start()
        unittest.addModuleCleanup(patcher.stop)
    # No Core in this module journals outside a temp dir: such a write is refused here (never reaching a real path such as
    # /var/lib/boardctl) and recorded, and the module fails at its end naming each path.
    tmp_root = os.path.realpath(tempfile.gettempdir())
    stray = []
    real_journal = Core._journal

    def guarded_journal(self, event, **fields):
        path = os.path.realpath(os.path.abspath(self.cfg["journal"]))
        if os.path.commonpath([path, tmp_root]) != tmp_root:
            stray.append(path)
            return None
        return real_journal(self, event, **fields)

    def assert_no_stray_journal():
        if stray:
            raise AssertionError(f"a Core journaled outside a temp dir: {sorted(set(stray))}")

    patcher = mock.patch.object(Core, "_journal", guarded_journal)
    patcher.start()
    unittest.addModuleCleanup(assert_no_stray_journal)
    unittest.addModuleCleanup(patcher.stop)


def daemon_env():
    """The daemon's environment without NVAULT_CONFIG: a test daemon reads its own config file, never the vault."""
    return {k: v for k, v in os.environ.items() if k != "NVAULT_CONFIG"}
HEADER = "from userspace.boardctl.plugin import Actuator, Plugin\n"
FAN = {"name": "fan", "acts": [["pwm1", "rpm", 0, 255, "full"], ["pwm2", "rpm", 0, 255, "handback"]],
       "sensors": ["temp_a", "temp_b", "temp_c"], "floor_sensor": "temp_a", "const": None}
GPU = {"name": "gpu", "acts": [["clk", "MHz", 0, 100, "full"]], "sensors": ["load"],
       "floor_sensor": None, "const": 10}
KEYS = ["fan/pwm1", "fan/pwm2", "gpu/clk", "gpu/nope"]
METHODS = ["actuators", "read", "floor", "claim", "write", "release", "read_bad", "floor_bad"]
CORE_FILES = ("plugin.py", "config.py", "core.py", "api.py")
BODY = '''
class Fake(Plugin):
    default_enabled = True
    fresh_read = True  # a stateless read: get may take a fresh one

    def __init__(self):
        self.name = SPEC["name"]
        self.acts = {a[0]: Actuator(*a) for a in SPEC["acts"]}
        self.sensors = {s: 40 for s in SPEC["sensors"]}
        self.hw = {k: a.min for k, a in self.acts.items()}
        self.faults = set()
        self.none = set()
        self.owned = set()
        self.floor_now = {}
        self.attempts = {}
        self.violations = []
        self.log = []
        self.floor_value = None  # test hook: a wrong-typed or odd floor to return

    def _hit(self, method):
        self.attempts[method] = self.attempts.get(method, 0) + 1
        if method in self.faults:
            raise RuntimeError("injected " + method + " fault")

    def actuators(self):
        self._hit("actuators")
        return list(self.acts.values())

    def read(self):
        self._hit("read")
        values = dict(self.sensors)
        values.update(self.hw)
        if "read_bad" in self.faults:  # fuzz menu: a string where a number belongs
            values[SPEC["sensors"][0]] = "hot"
        return {k: (None if k in self.none else v) for k, v in values.items()}

    def floor(self, aid, readings):
        self._hit("floor")
        if SPEC["floor_sensor"] is None:
            value = SPEC["const"]
        else:
            raw = readings.get(self.name + "/" + SPEC["floor_sensor"])
            value = None if raw is None else int(raw)
        if self.floor_value is not None:
            value = self.floor_value
        if "floor_bad" in self.faults:  # fuzz menu: a string floor
            value = "52"
        self.floor_now[aid] = value
        return value

    def claim(self, aid):
        self._hit("claim")
        self.log.append(("claim", aid))
        self.owned.add(aid)  # idempotent: a failed release leaves the plugin still owning the key

    def write(self, aid, value):
        self._hit("write")
        if aid not in self.owned:
            self.violations.append("write unowned " + aid)
        self.hw[aid] = value  # the floor is shown, never enforced: any value the core asks for is written

    def release(self, aid):
        self._hit("release")
        self.owned.discard(aid)


PLUGIN = Fake()
'''
_CLOCK = [time.time_ns()]


def put(path, text):
    """Write a file and move its mtime forward, so every rewrite reads as a change."""
    with open(path, "w") as handle:
        handle.write(text)
    _CLOCK[0] += 2_000_000_000
    os.utime(path, ns=(_CLOCK[0], _CLOCK[0]))


def install(plugins_dir, spec):
    folder = os.path.join(plugins_dir, spec["name"])
    os.makedirs(folder, exist_ok=True)
    put(os.path.join(folder, "__init__.py"), HEADER + "SPEC = " + repr(spec) + "\n" + BODY)


def _try_ask(path, req):
    """One request over a daemon socket; None while the daemon is not accepting yet."""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.connect(path)
            conn.sendall((json.dumps(req) + "\n").encode())
            with conn.makefile() as reply:
                return json.loads(reply.readline())
    except (FileNotFoundError, ConnectionRefusedError):
        return None


HOLD = {"name": "hold", "acts": [["hld", "W", 15, 125, "handback", "hold"]], "sensors": ["load"],
        "floor_sensor": None, "const": 15}


def json_lines(path):
    with open(path) as f:
        return [json.loads(line) for line in f if line.strip()]


def hold_core(tmp, hw, targets=None, floor=None):
    """A Core managing one hold-mode actuator whose hardware reads hw at the claim."""
    pdir = os.path.join(tmp, "plugins")
    install(pdir, HOLD)
    path = os.path.join(tmp, "config.json")
    put(path, json.dumps({"plugins_dir": pdir, "journal": os.path.join(tmp, "journal.jsonl"),
                          "socket": os.path.join(tmp, "b.sock"), "tick_s": 0.05, "refresh_s": 5.0,
                          "manage": ["hold/hld"], "targets": targets or {}}))
    core = Core(path)
    core.plugins["hold"].hw["hld"] = hw
    if floor is not None:
        core.plugins["hold"].floor_value = floor
    core.tick()
    return core


class Rig:
    """A temp plugins dir with the fan and gpu fakes, a config file and a Core."""

    def __init__(self, tmp, store=None, **over):
        self.pdir = os.path.join(tmp, "plugins")
        install(self.pdir, FAN)
        install(self.pdir, GPU)
        self.path = os.path.join(tmp, "config.json")
        self.doc = {"plugins_dir": self.pdir, "journal": os.path.join(tmp, "journal.jsonl"),
                    "socket": os.path.join(tmp, "b.sock"), "tick_s": 0.05, "refresh_s": 5.0}
        self.doc.update(over)
        put(self.path, json.dumps(self.doc))
        if store is not None:
            store.doc = copy.deepcopy(self.doc)  # the vault entry starts as the file's config
        self.core = Core(self.path, store=store)

    def write(self, **changes):
        self.doc.update(changes)
        put(self.path, json.dumps(self.doc))

    def fan(self):
        return self.core.plugins["fan"]

    def gpu(self):
        return self.core.plugins["gpu"]

    def events(self, event=None):
        if not os.path.exists(self.doc["journal"]):
            return []
        with open(self.doc["journal"]) as handle:
            rows = [json.loads(line) for line in handle]
        return [r for r in rows if event is None or r["event"] == event]


def _value_problem(core, key, plug):
    """I8, read after a tick: a claimed key holds its request clamped to its range. Budget-group keys and pair low sides
    are left out, since the budget split and the pair rule set their values, not the request. A key whose input is
    missing is left out too: it is in a safe fallback (max or released), not at its request."""
    name, aid = key.split("/", 1)
    act = core.acts[name][aid]
    if key in core_mod.GROUP or act.below or any(core.readings.get(r) is None for r in core.cfg["inputs"].get(key, [])):
        return []
    if key in core.overrides:
        request = core.overrides[key][0]
    elif key in core.cfg["targets"]:
        request = core.cfg["targets"][key]
    elif key in core.holds:
        request = core.holds[key]
    else:
        request = plug.floor_now.get(aid)  # the floor the plugin itself returned this tick, not the core's copy
    if request is None:
        return [f"I8 claimed {key} has no request"]
    want = min(max(request, act.min), act.max)
    return [] if plug.hw[aid] == want else [f"I8 {key} holds {plug.hw[aid]}, want {want}"]


def _invariant_problems(core, ticked=False):
    """I1-I4, I7 and, after a tick only, I8 as they can be read from core state and the fake plugins."""
    out = []
    for name, plug in core.plugins.items():
        out += [f"{name}: {v}" for v in plug.violations]
        plug.violations.clear()
    manage = set(core.cfg["manage"])
    for key, owner in core.claims.items():
        name, aid = key.split("/", 1)
        plug = core.plugins[owner]
        if key not in manage:
            out.append(f"I2 unmanaged claim {key}")
        if aid not in plug.owned:
            out.append(f"I2 claim not owned by plugin {key}")
        if core.state.get(owner) != "running":
            out.append(f"I3 claim held by non-running plugin {key}")
        asked = key in core.overrides or key in core.cfg["targets"] or key in core.holds or key in core_mod.GROUP
        if plug.floor_now.get(aid) is None and not asked:  # a request that falls back to the floor needs one
            out.append(f"I7 claim without a floor or a request {key}")
        if core.tripped and plug.hw[aid] != plug.acts[aid].max:
            out.append(f"I4 tripped but not at max {key}")
        if ticked and not core.tripped:
            out += _value_problem(core, key, plug)
    return out


def _core_leaks(pkg_dir, names):
    """Core files that import a plugins package or name a plugin directory."""
    found = []
    for fname in CORE_FILES:
        with open(os.path.join(pkg_dir, fname)) as handle:
            text = handle.read()
        if re.search(r"^\s*(from|import)\s+\S*plugins\b", text, re.M):
            found.append(f"{fname}: imports a plugins package")
        for name in names:
            if re.search(r"\b%s\b" % re.escape(name), text):
                found.append(f"{fname}: names plugin {name}")
    return found


def _journal_delta(path, pos, counts):
    if not os.path.exists(path):
        return pos
    with open(path) as handle:
        handle.seek(pos)
        lines = handle.readlines()
        for line in lines:
            event = json.loads(line)["event"]
            if event in counts:
                counts[event] += 1
        return handle.tell()


class BoardctlTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="bc")  # short path: AF_UNIX sockets have a length cap
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_empty_manage_claims_nothing(self):
        rig = Rig(self.tmp)
        for _ in range(3):
            rig.core.tick()
        self.assertEqual(rig.core.claims, {})
        self.assertEqual(rig.fan().owned, set())
        self.assertEqual(rig.events("claim"), [])

    def test_set_below_floor_accepted(self):
        rig = Rig(self.tmp, manage=["fan/pwm2"])
        rig.fan().sensors["temp_a"] = 52
        rig.core.tick()
        rig.core.set("fan/pwm2", 40, "test")  # below the stock floor 52: shown, not refused
        rig.core.tick()
        self.assertEqual(rig.fan().hw["pwm2"], 40)
        self.assertEqual(rig.core.floors["fan/pwm2"], 52)
        rig.core.set("fan/pwm2", 60, "test")
        rig.core.tick()
        self.assertEqual(rig.fan().hw["pwm2"], 60)
        self.assertEqual(rig.fan().violations, [])

    def test_config_target_below_floor_is_written_as_is(self):
        rig = Rig(self.tmp, manage=["fan/pwm2"], targets={"fan/pwm2": 30})
        rig.fan().sensors["temp_a"] = 52
        rig.core.tick()
        self.assertEqual(rig.fan().hw["pwm2"], 30)
        self.assertEqual(rig.fan().violations, [])

    def test_target_key_with_no_floor_known_is_claimed_and_written(self):
        rig = Rig(self.tmp, manage=["fan/pwm2"], targets={"fan/pwm2": 60})
        rig.fan().none.add("temp_a")  # the floor reads None
        rig.core.tick()
        self.assertIn("fan/pwm2", rig.core.claims)
        self.assertEqual(rig.fan().hw["pwm2"], 60)
        self.assertNotIn("fan/pwm2", rig.core.floors)

    def test_untargeted_key_with_no_floor_known_is_not_claimed(self):
        rig = Rig(self.tmp, manage=["fan/pwm2"])
        rig.fan().none.add("temp_a")
        rig.core.tick()
        self.assertNotIn("fan/pwm2", rig.core.claims)
        self.assertEqual(rig.fan().attempts.get("claim", 0), 0)
        self.assertEqual(rig.fan().attempts.get("write", 0), 0)

    def test_floor_shown_by_listing_and_get_after_a_set_below_it(self):
        rig = Rig(self.tmp, manage=["fan/pwm2"])
        rig.fan().sensors["temp_a"] = 52
        rig.core.tick()
        rig.core.set("fan/pwm2", 40, "test")
        self.assertEqual(rig.core.get("fan/pwm2")["floor"], 52)
        self.assertEqual(rig.core.listing()["actuators"]["fan/pwm2"]["floor"], 52)

    def test_floor_none_releases(self):
        rig = Rig(self.tmp, manage=["fan/pwm1"])
        rig.core.tick()
        self.assertIn("fan/pwm1", rig.core.claims)
        rig.fan().none.add("temp_a")
        rig.core.tick()
        self.assertNotIn("fan/pwm1", rig.core.claims)
        self.assertEqual(rig.fan().owned, set())
        self.assertEqual(rig.fan().violations, [])
        self.assertTrue(any(e["key"] == "fan/pwm1" for e in rig.events("release")))

    def test_trip_goes_safe_and_clears_with_hysteresis(self):
        rig = Rig(self.tmp, manage=["fan/pwm1"], trips={"fan/temp_b": 80},
                  trip_hysteresis=5, trip_clear_ticks=3)
        fan, core = rig.fan(), rig.core
        core.tick()
        self.assertEqual(fan.hw["pwm1"], 40)
        fan.sensors["temp_b"] = 85
        core.tick()
        self.assertTrue(core.tripped)
        self.assertEqual(fan.hw["pwm1"], 255)
        self.assertEqual(core.floors["fan/pwm1"], 40)  # the floor is low; only the trip forces max
        fan.sensors["temp_b"] = 78  # below the trip, not below trip minus hysteresis
        for _ in range(5):
            core.tick()
        self.assertTrue(core.tripped)
        fan.sensors["temp_b"] = 74
        core.tick()
        core.tick()
        self.assertTrue(core.tripped)
        core.tick()
        self.assertFalse(core.tripped)
        core.tick()
        self.assertEqual(fan.hw["pwm1"], 40)

    def test_trip_releases_handback_at_low_floor(self):
        rig = Rig(self.tmp, manage=["fan/pwm2"], trips={"fan/temp_b": 80})
        rig.core.tick()
        self.assertIn("fan/pwm2", rig.core.claims)
        rig.fan().sensors["temp_b"] = 85  # the trip sensor does not feed pwm2's floor (40)
        rig.core.tick()
        self.assertTrue(rig.core.tripped)
        self.assertEqual(rig.core.floors["fan/pwm2"], 40)
        self.assertNotIn("fan/pwm2", rig.core.claims)  # handback: released, not written
        self.assertEqual(rig.fan().owned, set())

    def test_missing_trip_reading_trips(self):
        rig = Rig(self.tmp, manage=["fan/pwm1"], trips={"fan/temp_b": 80})
        rig.fan().none.add("temp_b")
        rig.core.tick()
        self.assertTrue(rig.core.tripped)
        self.assertEqual(rig.fan().hw["pwm1"], 255)

    def test_input_failure_goes_safe(self):
        rig = Rig(self.tmp, manage=["fan/pwm1", "fan/pwm2"],
                  inputs={"fan/pwm1": ["fan/temp_c"], "fan/pwm2": ["fan/temp_c"]})
        rig.core.tick()
        self.assertEqual(set(rig.core.claims), {"fan/pwm1", "fan/pwm2"})
        rig.fan().none.add("temp_c")
        rig.core.tick()
        self.assertEqual(rig.fan().hw["pwm1"], 255)  # safe "full" writes max
        self.assertEqual(rig.core.floors["fan/pwm1"], 40)  # the input, not a trip, forced this
        self.assertFalse(rig.core.tripped)
        self.assertNotIn("fan/pwm2", rig.core.claims)  # safe "handback" releases
        self.assertEqual(rig.fan().owned, {"pwm1"})

    def test_plugin_fault_releases_and_isolates(self):
        rig = Rig(self.tmp, manage=["fan/pwm1", "gpu/clk"], targets={"gpu/clk": 50})
        rig.core.tick()
        self.assertEqual(rig.gpu().hw["clk"], 50)
        rig.fan().faults.add("read")
        reads_before = rig.gpu().attempts.get("read", 0)
        rig.write(targets={"gpu/clk": 60})
        rig.core.tick()
        self.assertEqual(rig.core.state["fan"], "faulted")
        self.assertEqual(rig.fan().owned, set())
        self.assertNotIn("fan/pwm1", rig.core.claims)
        self.assertEqual(rig.gpu().attempts["read"], reads_before + 1)
        self.assertEqual(rig.gpu().hw["clk"], 60)  # the other plugin keeps writing
        self.assertTrue(rig.events("plugin"))

    def test_release_failure_writes_max(self):
        rig = Rig(self.tmp, manage=["fan/pwm1"])
        rig.core.tick()
        rig.fan().faults.add("release")
        rig.core.plugin_enable("fan", False, "test")
        self.assertEqual(rig.fan().hw["pwm1"], 255)
        self.assertTrue(any("release failed" in e["reason"] for e in rig.events("release")))
        self.assertNotIn("fan/pwm1", rig.core.claims)

    def test_release_failure_of_a_handback_key_writes_nothing(self):
        rig = Rig(self.tmp, manage=["fan/pwm2"])
        rig.core.tick()
        self.assertIn("fan/pwm2", rig.core.claims)
        before, writes = rig.fan().hw["pwm2"], rig.fan().attempts["write"]
        rig.fan().faults.add("release")
        rig.core.plugin_enable("fan", False, "test")
        self.assertEqual(rig.fan().attempts["write"], writes)  # max is the worst value of a handback key: no write
        self.assertEqual(rig.fan().hw["pwm2"], before)
        self.assertNotIn("fan/pwm2", rig.core.claims)
        failed = [e for e in rig.events("release") if e.get("key") == "fan/pwm2" and "release failed" in e["reason"]]
        self.assertEqual(len(failed), 1)  # journaled once, with the error
        self.assertIn("injected release fault", failed[0]["reason"])

    def test_release_failure_of_a_full_key_writes_max_beside_a_handback_key(self):
        rig = Rig(self.tmp, manage=["fan/pwm1", "fan/pwm2"])
        rig.core.tick()
        rig.fan().faults.add("release")
        rig.core.plugin_enable("fan", False, "test")
        self.assertEqual(rig.fan().hw["pwm1"], 255)
        self.assertNotEqual(rig.fan().hw["pwm2"], 255)
        self.assertEqual(rig.core.claims, {})

    def test_invalid_config_keeps_old(self):
        rig = Rig(self.tmp, manage=["fan/pwm1"])
        rig.core.tick()
        before = rig.core.cfg
        put(rig.path, '{"tick_s": "fast", ')
        rig.core.tick()
        self.assertIs(rig.core.cfg, before)
        self.assertIsNotNone(rig.core.status()["config_error"])
        self.assertIn("fan/pwm1", rig.core.claims)
        self.assertTrue([e for e in rig.events("config") if "kept previous" in e["reason"]])

    def test_config_change_applies_next_tick(self):
        rig = Rig(self.tmp)
        rig.core.tick()
        self.assertEqual(rig.core.claims, {})
        rig.write(manage=["fan/pwm1"])
        rig.core.tick()
        self.assertIn("fan/pwm1", rig.core.claims)

    def test_plugin_switch_malformed_reads_on(self):
        rig = Rig(self.tmp, plugins={"fan": {"enabled": "yes"}, "gpu": {"enabled": False}})
        rig.core.tick()
        self.assertEqual(rig.core.state["fan"], "running")  # malformed reads as ON
        self.assertEqual(rig.core.state["gpu"], "off")
        rig.write(plugins={})
        rig.core.tick()
        self.assertEqual(rig.core.state["gpu"], "running")  # absent falls to default_enabled

    def test_skipped_plugin_import_error(self):
        broken = os.path.join(self.tmp, "plugins", "broken")
        os.makedirs(broken)
        put(os.path.join(broken, "__init__.py"), "raise RuntimeError('boom')\n")
        rig = Rig(self.tmp)
        self.assertIn("boom", rig.core.skipped["broken"])
        self.assertEqual(rig.core.status()["plugins"]["broken"]["state"], "skipped")
        self.assertIn("fan", rig.core.plugins)

    def test_sigterm_releases_all(self):
        rig = Rig(self.tmp, manage=["fan/pwm1"])
        proc = subprocess.Popen([sys.executable, "-m", "userspace.boardctl.core", "--config", rig.path],
                                cwd=REPO, env=daemon_env(), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        try:
            deadline = time.time() + 20
            while not rig.events("claim") and time.time() < deadline and proc.poll() is None:
                time.sleep(0.05)
            self.assertTrue(rig.events("claim"), "daemon never claimed fan/pwm1")
            proc.send_signal(signal.SIGTERM)
            proc.wait(timeout=20)
        finally:
            if proc.poll() is None:
                proc.kill()
        err = proc.stderr.read().decode()
        proc.stderr.close()
        self.assertEqual(proc.returncode, 0, err)
        self.assertTrue(any(e["key"] == "fan/pwm1" and e["reason"] == "shutdown"
                            for e in rig.events("release")))

    def test_api_roundtrip_and_auth(self):
        rig = Rig(self.tmp, manage=["fan/pwm2"])
        rig.core.tick()
        allow = {"ok": False}
        server = api_mod.serve(rig.core, may_write=lambda uid, gid: allow["ok"])
        self.addCleanup(api_mod.close, server)

        def ask(req):
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
                conn.connect(rig.core.cfg["socket"])
                conn.sendall((json.dumps(req) + "\n").encode())
                with conn.makefile() as reply:
                    return json.loads(reply.readline())

        self.assertTrue(ask({"op": "status"})["ok"])
        self.assertEqual(ask({"op": "list"})["actuators"]["fan/pwm2"]["owner"], "fan")
        self.assertEqual(ask({"op": "get", "key": "fan/pwm2"})["floor"], 40)
        denied = ask({"op": "set", "key": "fan/pwm2", "value": 60})
        self.assertFalse(denied["ok"])
        self.assertIn("may not write", denied["error"])
        allow["ok"] = True
        low = ask({"op": "set", "key": "fan/pwm2", "value": 10})  # below the stock floor 40: accepted, shown
        self.assertTrue(low["ok"], low)
        self.assertTrue(ask({"op": "set", "key": "fan/pwm2", "value": 60})["ok"])
        self.assertTrue(ask({"op": "plugin", "name": "gpu", "enabled": False})["ok"])
        self.assertEqual(rig.core.state["gpu"], "off")
        self.assertFalse(ask({"op": "bogus"})["ok"])

    def test_zero_diff_new_plugin(self):
        files = [os.path.join(os.path.dirname(core_mod.__file__), name)
                 for name in ("core.py", "api.py", "config.py", "plugin.py", "__init__.py")]

        def digest():
            out = []
            for path in files:
                with open(path, "rb") as handle:
                    out.append(hashlib.sha256(handle.read()).hexdigest())
            return out

        before = digest()
        rig = Rig(self.tmp)
        install(rig.pdir, {"name": "third", "acts": [["x", "pct", 0, 100, "full"]],
                           "sensors": ["y"], "floor_sensor": None, "const": 5})
        fresh = Core(rig.path)
        self.assertIn("third", fresh.plugins)
        self.assertEqual(digest(), before)

    def test_enable_reruns_actuators_and_tick_survives(self):
        rig = Rig(self.tmp, manage=["gpu/clk"])
        rig.gpu().faults.add("actuators")
        rig.write(targets={"gpu/clk": 50})  # the reload re-reads actuators(), which raises
        rig.core.tick()
        self.assertEqual(rig.core.state["gpu"], "faulted")
        rig.core.plugin_enable("gpu", True, "test")  # enabling re-reads them again: still faulted
        rig.core.tick()
        self.assertEqual(rig.core.state["gpu"], "faulted")
        self.assertNotIn("gpu/clk", rig.core.claims)
        rig.gpu().faults.discard("actuators")
        rig.core.plugin_enable("gpu", True, "test")
        rig.core.tick()
        self.assertIn("gpu/clk", rig.core.claims)

    def test_config_reload_clears_runtime_switch(self):
        rig = Rig(self.tmp, manage=["gpu/clk"])
        rig.core.tick()
        rig.core.plugin_enable("gpu", False, "test")
        rig.core.tick()
        self.assertEqual(rig.core.state["gpu"], "off")  # a runtime switch holds until the config changes
        rig.write(plugins={"gpu": {"enabled": True}})
        rig.core.tick()
        self.assertEqual(rig.core.state["gpu"], "running")
        self.assertIn("gpu/clk", rig.core.claims)

    def test_claimed_key_dropped_from_manage_is_released(self):
        rig = Rig(self.tmp, manage=["fan/pwm1"])
        rig.core.tick()
        self.assertIn("fan/pwm1", rig.core.claims)
        rig.write(manage=[])
        rig.core.tick()
        self.assertNotIn("fan/pwm1", rig.core.claims)
        self.assertEqual(rig.fan().owned, set())
        self.assertTrue(any(e["key"] == "fan/pwm1" and e["reason"] == "key not managed"
                            for e in rig.events("release")))

    def test_floor_above_max_releases_and_never_writes(self):
        rig = Rig(self.tmp, manage=["fan/pwm1"])
        rig.fan().sensors["temp_a"] = 300  # floor 300 is above pwm1's max of 255
        rig.core.tick()
        rig.core.tick()
        self.assertNotIn("fan/pwm1", rig.core.claims)
        self.assertEqual(rig.fan().hw["pwm1"], 0)
        self.assertEqual(rig.fan().attempts.get("write", 0), 0)

    def test_hold_untargeted_takes_the_reading_at_claim(self):
        core = hold_core(self.tmp, hw=60)
        self.assertEqual(core.holds, {"hold/hld": 60})
        self.assertEqual(core.plugins["hold"].hw["hld"], 60)

    def test_hold_never_takes_a_reading_below_the_range(self):
        core = hold_core(self.tmp, hw=10)  # below min 15: a setting boardctl may not hold at, so nothing is written
        core.tick()
        self.assertNotIn("hold/hld", core.claims)
        self.assertEqual(core.plugins["hold"].hw["hld"], 10)

    def test_removing_the_target_of_an_out_of_range_key_releases_it_unclamped(self):
        core = hold_core(self.tmp, hw=200, targets={"hold/hld": 90})
        self.assertEqual(core.plugins["hold"].hw["hld"], 90)
        path = os.path.join(self.tmp, "config.json")
        cfg = json.loads(open(path).read())
        cfg["targets"] = {}
        put(path, json.dumps(cfg, indent=1))
        core.tick()
        self.assertNotIn("hold/hld", core.claims)
        self.assertNotEqual(core.plugins["hold"].hw["hld"], 125)  # never the clamped hold
        self.assertNotEqual(core.plugins["hold"].hw["hld"], 15)   # never the floor

    def test_hold_never_takes_a_reading_above_the_range(self):
        core = hold_core(self.tmp, hw=200)  # above max 125: the operator's own setting, written by nobody
        core.tick()
        self.assertNotIn("hold/hld", core.claims)
        self.assertEqual(core.plugins["hold"].hw["hld"], 200)

    def test_a_target_takes_a_key_whose_reading_is_above_the_range(self):
        core = hold_core(self.tmp, hw=200, targets={"hold/hld": 90})
        self.assertIn("hold/hld", core.claims)
        self.assertEqual(core.plugins["hold"].hw["hld"], 90)

    def test_an_untaken_hold_key_is_journaled_once_and_shown_in_status(self):
        core = hold_core(self.tmp, hw=200)
        core.tick()
        core.tick()
        self.assertIn("outside 15..125", core.status()["untaken"]["hold/hld"])
        skips = [e for e in json_lines(os.path.join(self.tmp, "journal.jsonl")) if e.get("event") == "skip" and e.get("key") == "hold/hld"]
        self.assertEqual(len(skips), 1)

    def test_shutdown_calls_every_plugin_stop_after_releasing(self):
        core = hold_core(self.tmp, hw=60)
        order = []
        plugin = core.plugins["hold"]
        real_release = plugin.release
        plugin.release = lambda aid: (order.append("release"), real_release(aid))[1]
        plugin.stop = lambda: order.append("stop")
        core.shutdown()
        self.assertEqual(order, ["release", "stop"])

    def test_an_in_range_hold_below_the_floor_is_held_as_is(self):
        core = hold_core(self.tmp, hw=30, floor=40)  # 30 is inside 15..125 and below the floor 40: held, not raised
        self.assertEqual(core.holds, {"hold/hld": 30})
        self.assertEqual(core.plugins["hold"].hw["hld"], 30)

    def test_an_untaken_key_leaves_status_when_it_is_no_longer_managed(self):
        core = hold_core(self.tmp, hw=200)
        self.assertIn("hold/hld", core.status()["untaken"])
        path = os.path.join(self.tmp, "config.json")
        cfg = json.loads(open(path).read())
        cfg["manage"] = []
        put(path, json.dumps(cfg, indent=1))
        core.tick()
        self.assertNotIn("hold/hld", core.status()["untaken"])

    def test_an_untaken_key_leaves_status_once_it_is_taken(self):
        core = hold_core(self.tmp, hw=200)
        self.assertIn("hold/hld", core.status()["untaken"])
        core.plugins["hold"].hw["hld"] = 60  # back in range: it is taken, and the stale reason goes
        core.tick()
        self.assertNotIn("hold/hld", core.status()["untaken"])

    def test_an_untaken_key_leaves_status_when_its_plugin_stops_running(self):
        core = hold_core(self.tmp, hw=200)
        self.assertIn("hold/hld", core.status()["untaken"])
        core.plugins["hold"].read = lambda: (_ for _ in ()).throw(RuntimeError("read fails"))  # the plugin faults
        core.tick()
        self.assertNotEqual(core.state["hold"], "running")
        self.assertEqual(core.status()["untaken"], {})

    def test_a_stop_that_returns_no_list_is_journaled_and_later_plugins_still_stop(self):
        core = hold_core(self.tmp, hw=60)
        core.plugins["hold"].stop = lambda: 5
        core.shutdown()
        lines = [e for e in json_lines(os.path.join(self.tmp, "journal.jsonl")) if e.get("event") == "stop"]
        self.assertTrue(any("returned int, not a list" in e["reason"] for e in lines))

    def test_a_release_that_reports_unrestored_keys_is_journaled(self):
        core = hold_core(self.tmp, hw=60)
        core.plugins["hold"].release = lambda aid: [aid]
        core.shutdown()
        lines = [e for e in json_lines(os.path.join(self.tmp, "journal.jsonl")) if e.get("event") == "release"]
        self.assertTrue(any("not yet restored: ['hld']" in e.get("reason", "") for e in lines))

    def test_shutdown_journals_sends_a_plugin_left_unconfirmed(self):
        core = hold_core(self.tmp, hw=60)
        core.plugins["hold"].stop = lambda: ["hld"]
        core.shutdown()
        lines = [e for e in json_lines(os.path.join(self.tmp, "journal.jsonl")) if e.get("event") == "stop"]
        self.assertTrue(any("unconfirmed: ['hld']" in e["reason"] for e in lines))

    def test_a_restored_key_is_journaled_once_as_a_release_with_the_plugin_as_source(self):
        core = hold_core(self.tmp, hw=60)
        answers = [["x"]]
        core.plugins["hold"].restored = lambda: answers.pop(0) if answers else []
        core.tick()
        core.tick()
        rows = [e for e in json_lines(os.path.join(self.tmp, "journal.jsonl")) if e.get("reason") == "restored after release"]
        self.assertEqual([(e["event"], e["key"], e["source"]) for e in rows], [("release", "hold/x", "hold")])

    def test_a_restored_call_that_raises_faults_the_plugin(self):
        core = hold_core(self.tmp, hw=60)

        def boom():
            raise RuntimeError("restored broke")
        core.plugins["hold"].restored = boom
        core.tick()
        self.assertEqual(core.state["hold"], "faulted")

    def test_a_restored_result_that_is_not_a_list_faults_the_plugin(self):
        core = hold_core(self.tmp, hw=60)
        core.plugins["hold"].restored = lambda: "x"
        core.tick()
        self.assertEqual(core.state["hold"], "faulted")
        self.assertIn("restored() must return a list of strings", core.errors["hold"])

    def test_a_faulted_or_off_plugin_is_not_asked_for_restored(self):
        core = hold_core(self.tmp, hw=60)
        calls = []
        core.plugins["hold"].restored = lambda: calls.append(1) or ["x"]
        core.state["hold"] = "faulted"
        core.tick()
        self.assertEqual((calls, core.state["hold"]), ([], "faulted"))
        core.state["hold"] = "off"
        core.tick()
        self.assertEqual((calls, core.state["hold"]), ([], "off"))

    def test_hold_yields_to_a_target(self):
        core = hold_core(self.tmp, hw=60, targets={"hold/hld": 90})
        self.assertEqual(core.holds, {"hold/hld": 60})
        self.assertEqual(core.plugins["hold"].hw["hld"], 90)

    def test_hold_returns_to_the_claim_reading_when_a_target_is_removed(self):
        core = hold_core(self.tmp, hw=60, targets={"hold/hld": 90})
        path = os.path.join(self.tmp, "config.json")
        cfg = json.loads(open(path).read())
        cfg["targets"] = {}
        put(path, json.dumps(cfg, indent=1))  # a different size, so the reload sees the change
        core.tick()
        self.assertEqual(core.plugins["hold"].hw["hld"], 60)  # the claim reading, not the floor 15

    def test_untargeted_fan_still_follows_the_floor(self):
        rig = Rig(self.tmp, manage=["fan/pwm1"])
        rig.core.tick()  # hardware reads 0; the fan's floor is 40 from temp_a
        self.assertEqual(rig.fan().hw["pwm1"], 40)
        self.assertEqual(rig.core.holds, {})

    def test_refresh_rewrites_only_after_refresh_s(self):
        rig = Rig(self.tmp, manage=["fan/pwm1"], refresh_s=5.0)
        now = [0.0]
        rig.core.clock = lambda: now[0]
        rig.core.tick()  # first write at t=0
        now[0] = 4.0
        rig.core.tick()  # same target, refresh not yet due
        self.assertEqual(rig.fan().attempts["write"], 1)
        now[0] = 5.0
        rig.core.tick()  # refresh due: rewritten
        self.assertEqual(rig.fan().attempts["write"], 2)

    def test_unsafe_handback_not_claimed_this_tick(self):
        rig = Rig(self.tmp, manage=["fan/pwm2"], inputs={"fan/pwm2": ["fan/temp_c"]})
        rig.fan().none.add("temp_c")
        rig.core.tick()
        self.assertNotIn("fan/pwm2", rig.core.claims)
        self.assertNotIn(("claim", "pwm2"), rig.fan().log)

    def test_reclaim_after_release_writes_immediately(self):
        rig = Rig(self.tmp, manage=["fan/pwm1"])
        rig.core.clock = lambda: 0.0
        rig.core.tick()  # writes 40
        rig.core.plugin_enable("fan", False, "test")
        rig.core.plugin_enable("fan", True, "test")
        rig.core.tick()  # same target as before, same clock: must still write
        self.assertEqual(rig.fan().attempts["write"], 2)

    def test_reclaim_after_failed_release_writes_immediately(self):
        rig = Rig(self.tmp, manage=["fan/pwm1"], targets={"fan/pwm1": 255})
        rig.core.clock = lambda: 0.0
        rig.core.tick()  # writes 255
        rig.fan().faults.add("release")
        rig.core.plugin_enable("fan", False, "test")  # release fails; max is written
        rig.fan().faults.discard("release")
        rig.core.plugin_enable("fan", True, "test")
        before = rig.fan().attempts["write"]
        rig.core.tick()  # target 255 equals the last written value: must still write
        self.assertEqual(rig.fan().attempts["write"], before + 1)

    def test_non_number_reading_faults_plugin(self):
        for i, value in enumerate(["hot", True, [1]]):
            with self.subTest(value=value):
                sub = os.path.join(self.tmp, f"r{i}")
                os.makedirs(sub)
                rig = Rig(sub, manage=["fan/pwm1"], trips={"fan/temp_b": 80})
                rig.core.tick()
                rig.fan().sensors["temp_b"] = value  # the trip key itself
                rig.core.tick()
                self.assertEqual(rig.core.state["fan"], "faulted")
                self.assertNotIn("fan/pwm1", rig.core.claims)

    def test_non_int_floor_faults_plugin(self):
        for i, value in enumerate(["52", 52.5, True]):
            with self.subTest(value=value):
                sub = os.path.join(self.tmp, f"f{i}")
                os.makedirs(sub)
                rig = Rig(sub, manage=["fan/pwm1"])
                rig.fan().floor_value = value
                rig.core.tick()
                self.assertEqual(rig.core.state["fan"], "faulted")
                self.assertNotIn("fan/pwm1", rig.core.claims)

    def test_float_reading_is_accepted(self):
        rig = Rig(self.tmp, manage=["fan/pwm1"], trips={"fan/temp_b": 80})
        rig.fan().sensors["temp_b"] = 40.5
        rig.core.tick()
        self.assertEqual(rig.core.state["fan"], "running")
        self.assertIn("fan/pwm1", rig.core.claims)

    def test_switched_off_plugin_trip_key_is_ignored(self):
        rig = Rig(self.tmp, plugins={"gpu": {"enabled": False}}, trips={"gpu/load": 10})
        rig.core.tick()
        self.assertEqual(rig.core.state["gpu"], "off")
        self.assertFalse(rig.core.tripped)

    def test_faulted_skipped_and_unknown_trip_keys_still_trip(self):
        for i, key in enumerate(["fan/temp_b", "broken/x", "ghost/x"]):
            with self.subTest(key=key):
                sub = os.path.join(self.tmp, f"t{i}")
                os.makedirs(os.path.join(sub, "plugins", "broken"))
                put(os.path.join(sub, "plugins", "broken", "__init__.py"), "raise RuntimeError('boom')\n")
                rig = Rig(sub, trips={key: 80})
                rig.fan().faults.add("read")  # the fan is faulted; its trip key must still count
                rig.core.tick()
                self.assertTrue(rig.core.tripped)

    def test_release_and_write_failure_drops_key_and_isolates(self):
        rig = Rig(self.tmp, manage=["fan/pwm1", "gpu/clk"], targets={"gpu/clk": 50})
        rig.core.tick()
        rig.fan().faults.update({"release", "write"})  # EC driver: release raises, then every write raises
        gpu_reads = rig.gpu().attempts["read"]
        rig.core.plugin_enable("fan", False, "test")
        self.assertNotIn("fan/pwm1", rig.core.claims)
        self.assertEqual(rig.core.state["fan"], "faulted")
        failed = [e["event"] for e in rig.events() if e.get("key") == "fan/pwm1" and "failed" in e["reason"]]
        self.assertEqual(sorted(failed), ["release", "write"])
        rig.core.tick()
        rig.core.tick()
        self.assertEqual(rig.core.state["fan"], "faulted")  # no automatic re-arm
        self.assertNotIn("fan/pwm1", rig.core.claims)
        self.assertEqual(rig.gpu().attempts["read"], gpu_reads + 2)  # the other plugin keeps ticking
        self.assertEqual(rig.gpu().hw["clk"], 50)

    def test_journal_failure_still_releases_every_key(self):
        rig = Rig(self.tmp, manage=["fan/pwm1", "fan/pwm2"])
        rig.core.tick()
        self.assertEqual(len(rig.core.claims), 2)
        put(os.path.join(self.tmp, "blocker"), "a file, not a directory")
        rig.write(journal=os.path.join(self.tmp, "blocker", "journal.jsonl"))
        with contextlib.redirect_stderr(io.StringIO()) as err:
            rig.core.tick()  # the reload cannot journal; the tick still runs
            rig.core.shutdown()
        self.assertEqual(rig.core.claims, {})
        self.assertEqual(rig.fan().owned, set())
        self.assertIsNotNone(rig.core.status()["journal_error"])
        self.assertIn("journal write failed", err.getvalue())

    def test_socket_mode_and_group(self):
        rig = Rig(self.tmp, write_group=grp.getgrgid(os.getgid()).gr_name)
        server = api_mod.serve(rig.core)
        self.addCleanup(api_mod.close, server)
        st = os.stat(rig.core.cfg["socket"])
        self.assertEqual(stat.S_IMODE(st.st_mode), 0o660)
        self.assertEqual(st.st_gid, os.getgid())

    def test_core_names_no_plugin(self):
        rig = Rig(self.tmp)
        names = sorted(os.listdir(rig.pdir))
        self.assertEqual(_core_leaks(os.path.dirname(core_mod.__file__), names), [])

    def test_floors_listed_for_unmanaged_actuators(self):
        rig = Rig(self.tmp)  # manage is empty
        rig.core.tick()
        self.assertEqual(rig.core.get("fan/pwm1")["floor"], 40)
        listed = rig.core.listing()["actuators"]["fan/pwm2"]
        self.assertEqual((listed["floor"], listed["owner"]), (40, None))

    def test_floor_called_each_tick_for_unmanaged_actuator_without_claim_or_write(self):
        rig = Rig(self.tmp)
        rig.core.tick()
        rig.core.tick()
        self.assertEqual(rig.fan().attempts["floor"], 4)  # two actuators, two ticks
        self.assertEqual(rig.fan().attempts.get("claim", 0), 0)
        self.assertEqual(rig.fan().attempts.get("write", 0), 0)
        self.assertEqual(rig.core.claims, {})

    def test_unmanaged_floor_exception_or_bad_type_faults_plugin(self):
        for i, case in enumerate(["exception", "string"]):
            with self.subTest(case=case):
                sub = os.path.join(self.tmp, f"u{i}")
                os.makedirs(sub)
                rig = Rig(sub)  # unmanaged: the floor is still read and still judged
                if case == "exception":
                    rig.fan().faults.add("floor")
                else:
                    rig.fan().floor_value = "52"
                rig.core.tick()
                self.assertEqual(rig.core.state["fan"], "faulted")

    def test_daemon_module_refuses_with_shared_class(self):
        sub = os.path.join(self.tmp, "d")
        os.makedirs(sub)
        rig = Rig(sub, write_group=grp.getgrgid(os.getgid()).gr_name)
        proc = subprocess.Popen([sys.executable, "-m", "userspace.boardctl.core", "--config", rig.path],
                                cwd=REPO, env=daemon_env(), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        try:
            answer, deadline = None, time.time() + 20
            while answer is None and time.time() < deadline and proc.poll() is None:
                answer = _try_ask(rig.doc["socket"], {"op": "set", "key": "fan/pwm2", "value": 60})
                if answer is None:
                    time.sleep(0.05)
            self.assertIsNotNone(answer, "daemon never answered on its socket")
            self.assertFalse(answer["ok"])
            self.assertRegex(answer["error"], r"^refused: .*is not claimed by boardctl$")
            proc.send_signal(signal.SIGTERM)
            proc.wait(timeout=20)
        finally:
            if proc.poll() is None:
                proc.kill()
        err = proc.stderr.read().decode()
        proc.stderr.close()
        self.assertEqual(proc.returncode, 0, err)
        self.assertNotIn("internal error", err)
        self.assertNotIn("journal write failed", err)
        with open(rig.doc["journal"]) as handle:
            rows = [json.loads(line) for line in handle]  # every line must parse
        self.assertTrue(any(r["event"] == "refused" for r in rows))

    def _fuzz_one(self, tmp, rng):
        install(os.path.join(tmp, "plugins"), FW)  # a firmware-owned key rides along with the fan and gpu keys
        fuzz_keys = KEYS + ["fw/pwm1"]
        rig = Rig(tmp)
        core = rig.core
        pos, counts, bad_cfg, problems, pending = 0, {"write": 0, "release": 0}, None, [], set()
        journal = rig.doc["journal"]
        for step in range(200):
            roll = rng.random()
            reads_before = {n: p.attempts.get("read", 0) for n, p in core.plugins.items()}
            ticked = roll < 0.35
            if ticked:
                core.tick()
            elif roll < 0.45:
                key, persist = rng.choice(fuzz_keys), rng.random() < 0.5
                before = open(rig.path).read()
                try:
                    core.set(key, rng.randint(-5, 300), "fuzz", persist=persist)
                except Refused:
                    pass
                else:
                    if not persist and key in core_mod.GROUP:
                        problems.append(f"step {step} T2 budget key {key} took a transient set")
                if not persist and open(rig.path).read() != before:
                    problems.append(f"step {step} T1 transient set changed the entry")
            elif roll < 0.5:
                key, persist = rng.choice(fuzz_keys), rng.random() < 0.5
                before = open(rig.path).read()
                try:
                    core.clear(key, "fuzz", persist=persist)
                except Refused:
                    if persist or key not in core_mod.GROUP:
                        problems.append(f"step {step} clear of {key} refused with persist={persist}")
                else:
                    if not persist and key in core_mod.GROUP:
                        problems.append(f"step {step} T2 budget key {key} took a transient clear")
                if not persist and open(rig.path).read() != before:
                    problems.append(f"step {step} T1 transient clear changed the entry")
            elif roll < 0.56:
                try:
                    core.plugin_enable(rng.choice(["fan", "gpu", "ghost"]), rng.random() < 0.5, "fuzz")
                except Refused:
                    pass
            elif roll < 0.66:
                manage = ([k for k in core.cfg["manage"] if rng.random() < 0.5] if rng.random() < 0.5
                          else rng.sample(fuzz_keys, rng.randint(0, 3)))
                pending |= set(core.claims) - set(manage)  # keys this rewrite drops while claimed
                rig.write(manage=manage,
                          targets={k: rng.randint(0, 255) for k in fuzz_keys if rng.random() < 0.5},
                          inputs={"fan/pwm2": ["fan/temp_c"]} if rng.random() < 0.5 else {},
                          trips={"fan/temp_b": rng.randint(60, 120)} if rng.random() < 0.5 else {})
                bad_cfg = None
            elif roll < 0.68:
                put(rig.path, "{not json")
                bad_cfg = core.cfg
            elif roll < 0.8:
                plug = core.plugins[rng.choice(["fan", "gpu"])]
                method = rng.choice(METHODS)
                (plug.faults.discard if method in plug.faults else plug.faults.add)(method)
            elif roll < 0.9:
                plug = core.plugins[rng.choice(["fan", "gpu"])]
                sensor = rng.choice(list(plug.sensors))
                (plug.none.discard if sensor in plug.none else plug.none.add)(sensor)
            else:
                plug = core.plugins[rng.choice(["fan", "gpu"])]
                plug.sensors[rng.choice(list(plug.sensors))] = rng.randint(0, 120)

            if ticked:
                stale = {k for k in pending if k in core.claims and k not in core.cfg["manage"]}
                if stale:
                    problems.append(f"step {step} I9 claim outlived removal from manage {sorted(stale)}")
                pending.clear()
                for name, plug in core.plugins.items():
                    if core.state.get(name) == "running" and plug.attempts.get("read", 0) - reads_before[name] != 1:
                        problems.append(f"step {step} I8 {name} not read exactly once")
                for key in sorted(core.claims):  # I10: the firmware keeps a key that has no target or override, unless a trip
                    fname, faid = key.split("/", 1)  # or missing input takes it to max (the safe fallback)
                    act = core.acts[fname][faid]
                    if act.untargeted == "firmware" and key not in core.overrides and key not in core.cfg["targets"] \
                            and not (act.safe == "full" and core._unsafe(key, core.readings)):
                        problems.append(f"step {step} I10 firmware key {key} claimed with no target or override")
            if bad_cfg is not None and core.cfg is not bad_cfg:
                problems.append(f"step {step} I5 invalid config changed behaviour")
            problems += [f"step {step} {p}" for p in _invariant_problems(core, ticked)]
            pos = _journal_delta(journal, pos, counts)
            writes = sum(p.attempts.get("write", 0) for p in core.plugins.values())
            releases = sum(p.attempts.get("release", 0) for p in core.plugins.values())
            if counts["write"] + core.quiet_writes != writes or counts["release"] != releases:
                problems.append(f"step {step} I6 journal {counts} + quiet {core.quiet_writes} vs attempts write={writes} "
                                f"release={releases}")
            if problems:
                break
        return problems, step + 1

    @in_parts(300, 6)
    def test_fuzz_invariants(self, seed_range):
        seeds, steps, failing = 0, 0, []
        for seed in seed_range:
            tmp = tempfile.mkdtemp(prefix="bf")
            try:
                problems, ran = self._fuzz_one(tmp, random.Random(seed))
            finally:
                shutil.rmtree(tmp, True)
            seeds += 1
            steps += ran
            if problems:
                failing.append((seed, problems[:3]))
        print(f"\nfuzz_invariants: {seeds} seeds, {steps} steps, {len(failing)} failing seeds")
        self.assertEqual(failing, [], f"first failure: {failing[:1]}")


BUDGET_BODY = '''
from userspace.boardctl.plugin import OwnerActive, Refused


class BudgetFake(Plugin):
    """Records every hardware call through watch(); cpu-power moves the partner first, as the real plugin does."""
    default_enabled = True
    fresh_read = True  # a stateless read: get may take a fresh one

    def __init__(self):
        self.name = SPEC["name"]
        self.acts = {a[0]: Actuator(*a) for a in SPEC["acts"]}
        self.hw = dict(SPEC["hw"])
        self.faults = set()
        self.refuse = set()  # test hook: "write" or "release" raises Refused (a readback mismatch), not a fault
        self.refused = 0  # refused calls so far
        self.refused_down = 0  # refused writes whose target is below the key's reading (a refused decrease)
        self.owned, self.saved, self.attempts = set(), {}, {}
        self.hot = False  # test hook: a trip reading on the package
        self.owner_active = False  # test hook: the owning service is up, so claim raises OwnerActive
        self.no_temp = False  # test hook: the temperature input is missing
        self.stats = {"write": 0, "release": 0, "push": 0}
        self.watch = lambda: None
        self.gone = set()  # test hook: actuator ids whose device is positively absent (a card out of the chassis)
        self.absent_fault = False  # test hook: absent() raises

    def _hit(self, method, aid=None, value=None):
        self.attempts[method] = self.attempts.get(method, 0) + 1
        if method in self.faults:
            raise RuntimeError("injected " + method + " fault")
        if method in self.refuse:
            self.refused += 1
            if method == "write" and value < self.hw[aid]:
                self.refused_down += 1
            raise Refused("injected " + method + " refusal")

    def actuators(self):
        return list(self.acts.values())

    def absent(self):
        if self.absent_fault:
            raise RuntimeError("absent probe broken")
        return sorted(self.gone)

    def read(self):
        self._hit("read")
        out = {k: v for k, v in self.hw.items() if k not in self.gone}  # a card out of the chassis reads nothing
        out["temp"] = 95 if self.hot else 40
        if self.no_temp:
            del out["temp"]
        return out

    def floor(self, aid, readings):
        return self.acts[aid].min

    def claim(self, aid):
        self._hit("claim")
        if self.owner_active:
            raise OwnerActive("owner active for budget test")
        self.saved.setdefault(aid, self.hw[aid])
        self.owned.add(aid)

    def prior(self, aid):
        return self.saved.get(aid)

    def _ordered(self, aid, value):
        if self.name == "cpu-power":
            pl1, pl2 = self.hw["pl1_w"], self.hw["pl2_w"]
            if aid == "pl1_w" and value > pl2:
                self.hw["pl2_w"] = value
                self.stats["push"] += 1
            if aid == "pl2_w" and value < pl1:
                self.hw["pl1_w"] = value
                self.stats["push"] += 1
        self.hw[aid] = value

    def write(self, aid, value):
        self._hit("write", aid, value)
        try:
            if aid not in self.owned or not self.acts[aid].min <= value <= self.acts[aid].max:
                raise RuntimeError("refused " + aid + " " + str(value))
            self._ordered(aid, value)
            self.stats["write"] += 1
        finally:
            self.watch()

    def release(self, aid):
        self._hit("release")
        try:
            self._ordered(aid, self.saved.pop(aid))
            self.owned.discard(aid)
            self.stats["release"] += 1
        finally:
            self.watch()


PLUGIN = BudgetFake()
'''
NVML_SPEC = {"name": "nvml-gpu",
             "acts": [["blackwell_power_limit_w", "W", 60, 200, "handback", "hold"],
                      ["ada_power_limit_w", "W", 60, 200, "handback", "hold"]],
             "hw": {"blackwell_power_limit_w": 80, "ada_power_limit_w": 80}}
CPU_SPEC = {"name": "cpu-power",
            "acts": [["pl1_w", "W", 15, 125, "handback", "hold", "pl2_w"], ["pl2_w", "W", 15, 125, "handback", "hold"]],
            "hw": {"pl1_w": 90, "pl2_w": 110}}
MANAGE = list(budget_mod.KEYS)
B, A, P1, P2 = MANAGE


def install_budget(plugins_dir, spec):
    folder = os.path.join(plugins_dir, spec["name"])
    os.makedirs(folder, exist_ok=True)
    put(os.path.join(folder, "__init__.py"), HEADER + "SPEC = " + repr(spec) + "\n" + BUDGET_BODY)


def put_conf(root, name, watts):
    """A budget conf under root/etc. watts None writes a file the reader must refuse."""
    path = os.path.join(root, "etc", name)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    put(path, "junk\n" if watts is None else f"POWER_LIMIT_W={watts}\n")


def set_card_min(rig, key, watts):
    """Rewrite one actuator's card minimum on the fake plugin; the rig's core re-reads the table on its next tick."""
    name, aid = key.split("/", 1)
    plug = rig.core.plugins[name]
    act = plug.acts[aid]
    plug.acts[aid] = dataclasses.replace(act, min=min(watts, act.max))


def advance_vault_check(core):
    """Make the store entry due its full check by advancing the core's clock past vault_check_s, not by resetting the
    last-check time. Returns the clock's time list, so a caller can advance it again."""
    now = [core.clock()]
    core.clock = lambda: now[0]
    now[0] += core.cfg["vault_check_s"]
    return now


class BudgetRig:
    """A Core over the nvml-gpu and cpu-power budget fakes, both budget confs under tmp, and a violation log.
    Each fake calls check() after every write and release, so the packet invariant is read after each call."""

    def __init__(self, tmp, nvml=None, cpu=None, b=80, a=80, store=None, **over):
        self.tmp = tmp
        self.store = store
        self.grace = False  # set while an external write is being put back: the per-call check waits for that tick
        pdir = os.path.join(tmp, "plugins")
        install_budget(pdir, nvml or NVML_SPEC)
        install_budget(pdir, cpu or CPU_SPEC)
        put_conf(tmp, "rtx-power.conf", b)
        put_conf(tmp, "rtx-power-ada.conf", a)
        self.path = os.path.join(tmp, "config.json")
        self.doc = {"plugins_dir": pdir, "journal": os.path.join(tmp, "journal.jsonl"),
                    "socket": os.path.join(tmp, "b.sock"), "tick_s": 0.05, "refresh_s": 5.0,
                    "manage": list(MANAGE), "trips": {"cpu-power/temp": 90}}
        self.doc.update(over)
        put(self.path, json.dumps(self.doc))
        if store is not None:
            store.doc = copy.deepcopy(self.doc)  # the vault entry starts as the file's config
        self.core = Core(self.path, root=tmp, store=store)
        self.violations = []
        self.calls, self._total, self._prev = 0, None, {}  # hardware calls checked; the total and watts after the last one
        for plug in self.core.plugins.values():
            plug.watch = self.check
        self.stats = {name: plug.stats for name, plug in self.core.plugins.items()}

    def restart(self):
        """A new Core over the same config: the hardware, the persisted saved priors and the counters carry over."""
        carried = {name: (dict(p.hw), dict(p.saved)) for name, p in self.core.plugins.items()}
        self.core = Core(self.path, root=self.tmp, store=self.store)
        for name, plug in self.core.plugins.items():
            plug.hw, plug.saved = carried[name]
            plug.stats = self.stats[name]
            plug.watch = self.check

    def stats_total(self):
        return {k: sum(s[k] for s in self.stats.values()) for k in ("write", "release", "push")}

    def watts(self):
        """The watts the four keys draw: a key its plugin reports absent draws 0 W; any other key draws its hardware value."""
        nv, cpu = self.core.plugins["nvml-gpu"].hw, self.core.plugins["cpu-power"].hw
        out = {B: nv["blackwell_power_limit_w"], A: nv["ada_power_limit_w"], P1: cpu["pl1_w"], P2: cpu["pl2_w"]}
        return {k: 0 if k.split("/", 1)[1] in self.core.plugins[k.split("/", 1)[0]].gone else v for k, v in out.items()}

    def external(self, key, watts):
        """A value changed behind boardctl's back: the hardware is set directly, no plugin call."""
        name, aid = key.split("/", 1)
        self.core.plugins[name].hw[aid] = watts
        self._total, self._prev = None, {}  # the hardware moved with no call: the next call is not judged against the old

    def check(self):
        """R5, after every hardware call, in every state including infeasible: the watts keep budget_ok at the budget in
        force, or the call did not raise B + A + PL2 (a lowering toward the budget is allowed while over it). The grace
        tick after an external write or a limits change is exempt; every call still moves the total the next is judged on."""
        watts = self.watts()
        total = watts[B] + watts[A] + watts[P2]
        raised = self._total is not None and total > self._total
        # narrowed, with the reason: while no split fits (infeasible), a key raised to its card minimum is forced by the card
        # (R3) and no call can keep it under the budget. Elsewhere every raise over the budget is the guard's failure.
        forced = self.core.budget.infeasible and any(
            self._prev.get(k) is not None and watts[k] > self._prev[k] and watts[k] == self._card_min(k) for k in watts)
        self._total, self._prev = total, dict(watts)
        self.calls += 1
        if not self.grace and raised and not forced and not budget_mod.budget_ok(watts, self.core.cfg["budget_w"]):
            self.violations.append(watts)

    def _card_min(self, key):
        act = self.core._act(key)
        return 0 if act is None else act.min

    def write(self, **changes):
        self.doc.update(changes)
        put(self.path, json.dumps(self.doc))

    def events(self, event=None):
        with open(self.doc["journal"]) as handle:
            rows = [json.loads(line) for line in handle]
        return [r for r in rows if event is None or r["event"] == event]

    def notes(self, text):
        return [r for r in self.events("config") if text in r["reason"]]


FW = {"name": "fw", "acts": [["pwm1", "rpm", 0, 255, "full", "firmware"]], "sensors": ["temp_a"],
      "floor_sensor": "temp_a", "const": None}  # an EC-style fan: with no target the firmware keeps it


class StatusFieldTests(unittest.TestCase):
    """status() carries tick_s, budget_w, and the deployed commit read once at daemon start."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="bc")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def status_with_commit_file(self, text):
        path = os.path.join(self.tmp, "COMMIT")
        if os.path.exists(path):
            os.remove(path)
        if text is not None:
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(text)
        with mock.patch.object(core_mod, "COMMIT_PATH", path):
            rig = BudgetRig(self.tmp)
        return rig, rig.core.status()

    def test_tick_and_budget_match_the_config_and_commit_is_the_file_hex(self):
        rig, out = self.status_with_commit_file("9f3c2ab0d1e2f3a4b5c6d7e8f9a0b1c2d3e4f5a6\n")
        self.assertEqual(out["tick_s"], rig.core.cfg["tick_s"])
        self.assertEqual(out["budget_w"], rig.core.cfg["budget_w"])
        self.assertEqual(out["commit"], "9f3c2ab0d1e2f3a4b5c6d7e8f9a0b1c2d3e4f5a6")

    def test_commit_is_null_when_the_file_is_missing_empty_or_not_hex(self):
        for text in (None, "", "zz-not-hex\n", "9F3C2AB\n"):
            with self.subTest(text=text):
                _, out = self.status_with_commit_file(text)
                self.assertIsNone(out["commit"])


class FirmwareKeyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fwk")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        install(os.path.join(self.tmp, "plugins"), FW)

    def rig(self, **over):
        return Rig(self.tmp, **over)

    def test_firmware_key_untaken_and_journaled_once(self):
        rig = self.rig(manage=["fw/pwm1"])
        rig.core.tick()
        rig.core.tick()
        self.assertNotIn("fw/pwm1", rig.core.claims)
        self.assertEqual(rig.core.plugins["fw"].attempts.get("claim", 0), 0)
        self.assertIn("no target: firmware owns it", rig.core.status()["untaken"]["fw/pwm1"])
        skips = [e for e in rig.events("skip") if e.get("key") == "fw/pwm1"]
        self.assertEqual(len(skips), 1)

    def test_firmware_key_with_a_target_is_claimed_and_written_with_no_floor(self):
        rig = self.rig(manage=["fw/pwm1"], targets={"fw/pwm1": 60})
        rig.core.plugins["fw"].none.add("temp_a")  # the floor reads None: a target still claims it
        rig.core.tick()
        self.assertIn("fw/pwm1", rig.core.claims)
        self.assertEqual(rig.core.plugins["fw"].hw["pwm1"], 60)

    def test_firmware_clear_releases_the_key_next_tick_through_the_plugin(self):
        rig = self.rig(manage=["fw/pwm1"])
        rig.core.set("fw/pwm1", 60, "test")  # an override: a clear drops it (a file-mode config target is not cleared)
        rig.core.tick()
        rig.core.clear("fw/pwm1", "test")
        rig.core.tick()
        self.assertNotIn("fw/pwm1", rig.core.claims)
        self.assertGreaterEqual(rig.core.plugins["fw"].attempts.get("release", 0), 1)
        self.assertTrue([e for e in rig.events("release") if e.get("key") == "fw/pwm1"
                         and e.get("reason") == "no target: firmware"])

    def test_floor_still_listed_for_a_firmware_key(self):
        rig = self.rig(manage=["fw/pwm1"])
        rig.core.plugins["fw"].sensors["temp_a"] = 52
        rig.core.tick()
        self.assertEqual(rig.core.get("fw/pwm1")["floor"], 52)
        self.assertEqual(rig.core.listing()["actuators"]["fw/pwm1"]["floor"], 52)
        self.assertNotIn("fw/pwm1", rig.core.claims)

    def test_set_before_the_claim_stores_and_the_next_tick_writes_the_value(self):
        rig = self.rig(manage=["fw/pwm1"])
        rig.core.set("fw/pwm1", 90, "test")
        self.assertNotIn("fw/pwm1", rig.core.claims)
        rig.core.tick()
        self.assertIn("fw/pwm1", rig.core.claims)
        self.assertEqual(rig.core.plugins["fw"].hw["pwm1"], 90)

    def test_unmanaged_set_is_still_refused(self):
        rig = self.rig(manage=["fw/pwm1"])
        with self.assertRaisesRegex(Refused, "fan/pwm1 is not claimed by boardctl"):
            rig.core.set("fan/pwm1", 40, "test")

    def test_unknown_actuator_is_refused_without_an_attribute_error(self):
        rig = self.rig(manage=["fw/pwm1", "fw/nope"])
        with self.assertRaisesRegex(Refused, "no actuator fw/nope"):
            rig.core.set("fw/nope", 5, "test")

    def test_get_after_a_release_returns_the_hardware_value_fresh(self):
        rig = self.rig(manage=["fw/pwm1"])
        rig.core.set("fw/pwm1", 60, "test")
        rig.core.tick()
        rig.core.clear("fw/pwm1", "test")
        rig.core.tick()
        rig.core.plugins["fw"].hw["pwm1"] = 33  # the firmware moved the fan after the release
        got = rig.core.get("fw/pwm1")
        self.assertEqual((got["value"], got["fresh"]), (33, True))

    def test_get_with_a_raising_read_returns_the_tick_value_and_keeps_the_plugin(self):
        rig = self.rig(manage=["fw/pwm1"], targets={"fw/pwm1": 60})
        rig.core.tick()
        rig.core.tick()  # the second tick reads the value the first one wrote
        rig.core.plugins["fw"].faults.add("read")
        got = rig.core.get("fw/pwm1")
        self.assertEqual((got["value"], got["fresh"]), (60, False))
        self.assertEqual(rig.core.state["fw"], "running")


    def test_f5_a_clear_during_a_trip_keeps_the_firmware_key_claimed_at_max(self):
        rig = self.rig(manage=["fw/pwm1"], trips={"fw/temp_a": 80})
        plug = rig.core.plugins["fw"]
        rig.core.set("fw/pwm1", 60, "test")
        rig.core.tick()
        plug.sensors["temp_a"] = 85
        rig.core.tick()
        rig.core.clear("fw/pwm1", "test")
        self.assertIn("fw/pwm1", rig.core.claims)
        rig.core.tick()
        self.assertIn("fw/pwm1", rig.core.claims)
        self.assertEqual(plug.hw["pwm1"], 255)

    def test_a_trip_claims_an_unowned_full_firmware_key_and_writes_max(self):
        rig = self.rig(manage=["fw/pwm1"], trips={"fw/temp_a": 80})
        plug = rig.core.plugins["fw"]
        rig.core.tick()
        self.assertNotIn("fw/pwm1", rig.core.claims)
        plug.sensors["temp_a"] = 85
        rig.core.tick()
        self.assertIn("fw/pwm1", rig.core.claims)
        self.assertEqual(plug.hw["pwm1"], 255)
        self.assertTrue([e for e in rig.events("write") if e.get("key") == "fw/pwm1" and e.get("source") == "safe fallback"])

    def test_a_trip_that_clears_releases_an_unowned_firmware_key_on_that_tick(self):
        rig = self.rig(manage=["fw/pwm1"], trips={"fw/temp_a": 80}, trip_clear_ticks=1)
        plug = rig.core.plugins["fw"]
        plug.sensors["temp_a"] = 85
        rig.core.tick()
        self.assertIn("fw/pwm1", rig.core.claims)
        plug.sensors["temp_a"] = 20
        rig.core.tick()
        self.assertNotIn("fw/pwm1", rig.core.claims)
        self.assertTrue([e for e in rig.events("release") if e.get("key") == "fw/pwm1"
                         and e.get("reason") == "no target: firmware"])

    def test_a_trip_that_clears_returns_a_targeted_firmware_key_to_its_target(self):
        rig = self.rig(manage=["fw/pwm1"], trips={"fw/temp_a": 80}, trip_clear_ticks=1, targets={"fw/pwm1": 60})
        plug = rig.core.plugins["fw"]
        rig.core.tick()
        plug.sensors["temp_a"] = 85
        rig.core.tick()
        self.assertEqual(plug.hw["pwm1"], 255)
        plug.sensors["temp_a"] = 20
        rig.core.tick()
        self.assertIn("fw/pwm1", rig.core.claims)
        self.assertEqual(plug.hw["pwm1"], 60)

    def test_a_trip_never_claims_a_handback_firmware_key(self):
        install(os.path.join(self.tmp, "plugins"), dict(FW, name="fwh", acts=[["pwm1", "rpm", 0, 255, "handback", "firmware"]]))
        rig = self.rig(manage=["fwh/pwm1"], trips={"fwh/temp_a": 80})
        rig.core.plugins["fwh"].sensors["temp_a"] = 85
        rig.core.tick()
        rig.core.tick()
        self.assertNotIn("fwh/pwm1", rig.core.claims)
        self.assertEqual(rig.core.plugins["fwh"].attempts.get("claim", 0), 0)

    def test_a_trip_claim_that_waits_is_journaled_once_and_retried_each_tick(self):
        rig = self.rig(manage=["fw/pwm1"], trips={"fw/temp_a": 80})
        plug = rig.core.plugins["fw"]
        calls = []

        def claim(aid):
            calls.append(aid)
            raise plugin_mod.OwnerActive("held by its owner")
        plug.claim = claim
        plug.sensors["temp_a"] = 85
        for _ in range(3):
            rig.core.tick()
        self.assertEqual(len(calls), 3)
        self.assertNotIn("fw/pwm1", rig.core.claims)
        self.assertEqual(len([e for e in rig.events("config") if "held by its owner" in e.get("reason", "")]), 1)

    def test_get_on_a_plugin_without_fresh_read_returns_the_tick_reading_and_reads_nothing(self):
        rig = self.rig(manage=["fw/pwm1"], targets={"fw/pwm1": 60})
        rig.core.tick()
        plug = rig.core.plugins["fw"]
        plug.fresh_read = False  # an instance attribute shadows the class default
        reads, tick_value = plug.attempts.get("read", 0), rig.core.readings.get("fw/pwm1")
        plug.hw["pwm1"] = 33
        got = rig.core.get("fw/pwm1")
        self.assertEqual((got["value"], got["fresh"]), (tick_value, False))
        self.assertEqual(plug.attempts.get("read", 0), reads)


class VaultStatGateTests(unittest.TestCase):
    """The vault data file's stat gates the decrypt: an unchanged stat costs no signature call until vault_check_s."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="vg")  # short path: AF_UNIX sockets have a length cap
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.store = FileStore(os.path.join(self.tmp, "vault.json"))
        self.rig = BudgetRig(self.tmp, store=self.store)
        self.now = [time.monotonic()]
        self.rig.core.clock = lambda: self.now[0]

    def test_unchanged_stat_makes_no_decrypt_until_vault_check_s(self):
        base = self.store.signs
        for _ in range(10):
            self.now[0] += 1.0
            self.rig.core.tick()
        self.assertEqual(self.store.signs, base)
        self.now[0] += 60.0
        self.rig.core.tick()
        self.assertEqual(self.store.signs, base + 1)

    def test_stat_change_costs_one_decrypt_and_a_reload(self):
        base_s, base_r = self.store.signs, self.store.reads
        self.store.edit(dict(self.rig.core.doc, pl2_max_w=100))
        self.rig.core.tick()
        self.assertEqual((self.store.signs - base_s, self.store.reads - base_r), (1, 1))
        self.assertEqual(self.rig.core.cfg["pl2_max_w"], 100)

    def test_own_config_put_does_not_trigger_a_reread(self):
        self.rig.core.config_put(dict(self.rig.core.doc, pl2_max_w=100), self.store.signature(), "test")
        base_s, base_r = self.store.signs, self.store.reads
        self.rig.core.tick()
        self.assertEqual((self.store.signs - base_s, self.store.reads - base_r), (0, 0))
        self.assertEqual(self.rig.core.cfg["pl2_max_w"], 100)

    def test_same_size_same_mtime_rewrite_is_caught_by_the_full_check(self):
        doc = self.rig.core.doc
        self.store.edit(dict(doc, pl2_max_w=110))
        self.rig.core.tick()
        st = os.stat(self.store.path)
        self.store.edit(dict(doc, pl2_max_w=100), stamp=st.st_mtime_ns)  # same size, same mtime, new content
        self.rig.core.tick()
        self.assertEqual(self.rig.core.cfg["pl2_max_w"], 110)  # the stat tuple is unchanged: not read yet
        self.now[0] += 60.0
        self.rig.core.tick()
        self.assertEqual(self.rig.core.cfg["pl2_max_w"], 100)

    def test_store_that_names_no_data_file_is_checked_once_per_vault_check_s(self):
        tmp = tempfile.mkdtemp(prefix="vn")
        self.addCleanup(shutil.rmtree, tmp, True)
        store = FileStore(os.path.join(tmp, "entry.json"), named=False)
        rig = BudgetRig(tmp, store=store)
        now = [1000.0]
        rig.core.clock, rig.core._vault_checked = (lambda: now[0]), None  # the first tick after start checks once
        base = store.signs
        for _ in range(3):
            rig.core.tick()
        self.assertEqual(store.signs - base, 1)
        now[0] += rig.core.cfg["vault_check_s"]
        rig.core.tick()
        self.assertEqual(store.signs - base, 2)


def drop_act(rig, key):
    """Take a key's actuator off its fake plugin and report it absent, as a card out of the chassis: the core reads the
    table and absent() on its next tick. Returns the actuator, for add_act."""
    name, aid = key.split("/", 1)
    rig.core.plugins[name].gone.add(aid)
    return rig.core.plugins[name].acts.pop(aid)


def unlist_act(rig, key):
    """Take a key's actuator off its fake plugin without reporting it absent: the card is still there, unreadable.
    Returns the actuator, for add_act."""
    name, aid = key.split("/", 1)
    return rig.core.plugins[name].acts.pop(aid)


def add_act(rig, key, act):
    name, aid = key.split("/", 1)
    rig.core.plugins[name].gone.discard(aid)
    rig.core.plugins[name].acts[aid] = act


class AbsentBudgetKeyTests(unittest.TestCase):
    """A budget key whose plugin runs and lists no actuator for it is absent: it counts 0 W, is never claimed, written or
    released, and the group plans over the keys present."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="absent")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_both_cards_absent_claims_and_writes_only_the_cpu_keys_at_their_limits(self):
        rig = BudgetRig(self.tmp, cpu=dict(CPU_SPEC, hw={"pl1_w": 60, "pl2_w": 100}))
        drop_act(rig, B)
        drop_act(rig, A)
        rig.core.tick()
        self.assertEqual(set(rig.core.claims), {P1, P2})
        self.assertEqual(rig.watts(), {B: 0, A: 0, P1: 90, P2: 110})  # PL2 min(pl2_max_w, budget_w); PL1 min(pl1_w, PL2)
        nv = rig.core.plugins["nvml-gpu"]
        self.assertEqual((nv.owned, nv.attempts.get("claim"), nv.attempts.get("write"), nv.attempts.get("release")),
                         (set(), None, None, None))
        self.assertEqual(rig.violations, [])

    def test_one_card_absent_claims_three_and_counts_it_zero(self):
        rig = BudgetRig(self.tmp, budget_w=180)
        drop_act(rig, A)
        rig.core.tick()
        self.assertEqual(set(rig.core.claims), {B, P1, P2})
        self.assertEqual(rig.core.split[A], 0)
        self.assertNotIn("ada_power_limit_w", rig.core.plugins["nvml-gpu"].owned)
        self.assertEqual(rig.watts()[P2], 100)  # 180 W less the Blackwell card's 80 W; the absent Ada card is not counted
        self.assertEqual(rig.violations, [])

    def test_a_returning_card_joins_the_claim_on_the_next_tick(self):
        rig = BudgetRig(self.tmp)
        act = drop_act(rig, A)
        rig.core.tick()
        self.assertEqual(set(rig.core.claims), {B, P1, P2})
        add_act(rig, A, act)
        rig.core.tick()
        self.assertEqual(set(rig.core.claims), set(MANAGE))
        self.assertIn("ada_power_limit_w", rig.core.plugins["nvml-gpu"].owned)
        self.assertEqual(rig.violations, [])

    def test_a_leaving_card_is_dropped_without_a_release_and_journaled_once(self):
        rig = BudgetRig(self.tmp)
        rig.core.tick()
        self.assertEqual(set(rig.core.claims), set(MANAGE))
        drop_act(rig, A)
        rig.core.tick()
        rig.core.tick()
        self.assertEqual(set(rig.core.claims), {B, P1, P2})
        self.assertEqual(rig.core.plugins["nvml-gpu"].attempts.get("release"), None)  # no plugin release for the card
        self.assertEqual([r["key"] for r in rig.events("release") if r["key"] == A], [A])
        self.assertEqual(rig.violations, [])

    def test_both_cpu_keys_absent_does_nothing_and_status_says_why(self):
        rig = BudgetRig(self.tmp)
        drop_act(rig, P1)
        drop_act(rig, P2)
        rig.core.tick()
        self.assertEqual(rig.core.claims, {})
        budget = rig.core.status()["budget"]
        self.assertEqual(budget["state"], "inactive")
        self.assertIn("both cpu-power keys are absent", budget["reason"])

    def test_status_lists_the_absent_key_and_reads_active(self):
        rig = BudgetRig(self.tmp)
        drop_act(rig, A)
        rig.core.tick()
        budget = rig.core.status()["budget"]
        self.assertEqual(budget["state"], "active")
        self.assertTrue(budget["reason"].endswith(f"absent: {A}"), budget["reason"])

    def test_another_plugins_owner_note_is_never_the_budget_reason(self):
        rig = BudgetRig(self.tmp)
        rig.core.tick()
        rig.core.claims.clear()  # not claimed, with no claim refusal or split note to name the reason
        rig.core._note("owner ec/pwm2", "ec allow_write is off: set the allow_write parameter to Y to let boardctl claim it")
        budget = rig.core.status()["budget"]
        self.assertEqual(budget["reason"], "budget group not claimed yet")
        rig.core._note(f"owner {A}", "owner active for budget test")  # a budget key's own note is the reason
        self.assertEqual(rig.core.status()["budget"]["reason"], "owner active for budget test")

    def test_an_unlisted_key_not_reported_absent_makes_the_group_wait_and_status_names_it(self):
        rig = BudgetRig(self.tmp)
        unlist_act(rig, A)
        rig.core.tick()
        self.assertEqual(rig.core.claims, {})  # nothing is claimed while a key is unreadable
        self.assertEqual(rig.core.status()["budget"]["reason"], f"waiting: {A} has no actuator and is not reported absent")
        self.assertEqual(rig.watts()[A], 80)  # the card the plugin cannot read draws its hardware value, never 0 W
        self.assertEqual(rig.violations, [])

    def test_an_unlisted_key_on_a_claimed_group_holds_the_split_and_raises_nothing(self):
        rig = BudgetRig(self.tmp)
        rig.core.tick()
        self.assertEqual(set(rig.core.claims), set(MANAGE))
        split = dict(rig.core.split)
        unlist_act(rig, A)
        rig.core.tick()
        rig.core.tick()
        self.assertEqual(rig.core.split, split)
        self.assertEqual(rig.core.status()["budget"]["reason"], f"waiting: {A} has no actuator and is not reported absent")
        self.assertEqual(rig.watts()[A], 80)
        self.assertEqual(rig.violations, [])

    def test_an_absent_probe_that_raises_reports_nothing_absent_and_journals_once(self):
        rig = BudgetRig(self.tmp)
        rig.core.tick()
        rig.core.plugins["nvml-gpu"].absent_fault = True
        unlist_act(rig, A)
        rig.core.tick()
        rig.core.tick()
        self.assertEqual(rig.core._absent(), set())
        self.assertEqual(len(rig.notes("absent() failed")), 1)
        self.assertEqual(rig.core.status()["budget"]["reason"], f"waiting: {A} has no actuator and is not reported absent")
        self.assertEqual(rig.watts()[A], 80)

    def test_a_frozen_key_that_goes_absent_unfreezes_the_guard_and_the_present_keys_are_claimed_again(self):
        rig = BudgetRig(self.tmp)
        rig.core.tick()
        rig.core._frozen.add(B)
        drop_act(rig, B)
        rig.core.tick()
        self.assertEqual(rig.core._frozen, set())
        self.assertNotEqual(rig.core.status()["budget"]["state"], "frozen")
        self.assertEqual(set(rig.core.claims), {A, P1, P2})
        self.assertEqual(rig.violations, [])

    def test_a_held_key_that_goes_absent_drops_its_hold_and_the_guard_is_not_stuck(self):
        rig = BudgetRig(self.tmp)
        rig.core.tick()
        rig.core._held[B] = ("test", "release held: test")
        drop_act(rig, B)
        rig.core.tick()
        self.assertEqual(rig.core._held, {})
        self.assertNotEqual(rig.core.status()["budget"]["state"], "release held")
        self.assertEqual(set(rig.core.claims), {A, P1, P2})

    def test_both_cpu_keys_going_absent_hands_the_claimed_card_keys_back(self):
        rig = BudgetRig(self.tmp)
        rig.core.tick()
        drop_act(rig, P1)
        drop_act(rig, P2)
        rig.core.tick()
        self.assertEqual(rig.core.claims, {})
        self.assertEqual(rig.core.plugins["nvml-gpu"].owned, set())

    def test_a_held_group_counts_an_absent_card_as_zero_watts_when_it_lowers(self):
        rig = BudgetRig(self.tmp, cpu=dict(CPU_SPEC, hw={"pl1_w": 80, "pl2_w": 110}), b=70, a=70, budget_w=180)
        drop_act(rig, A)
        rig.core.tick()  # B, PL1 and PL2 claimed; the absent card is not read at all
        rig.core._held[B] = ("test", "release held: test")
        rig.external(B, 100)  # B reads 100 W: 100 + 0 + 110 breaks 180 W, so PL2 is lowered
        rig.core._lower_held()
        self.assertLess(rig.watts()[P2], 110)  # the absent card counts 0 W in the sum that decides the lowering
        self.assertEqual(rig.violations, [])

    def test_a_release_judges_an_absent_card_as_zero_watts(self):
        nvml = dict(NVML_SPEC, hw={"blackwell_power_limit_w": 70, "ada_power_limit_w": 80})  # Blackwell's prior fits the budget
        rig = BudgetRig(self.tmp, nvml=nvml, cpu=dict(CPU_SPEC, hw={"pl1_w": 80, "pl2_w": 110}), b=70, a=70, budget_w=180)
        drop_act(rig, A)
        rig.core.tick()
        rig.external(P2, 91)  # PL2 reads 91 W; its release returns it to the prior 110 W
        rig.core._since_read = {}  # as at a tick's start: the write of 110 W is judged by the reading, not kept by the view
        rig.core._release(P2, "test")
        self.assertNotIn(P2, rig.core.claims)  # 70 + 0 + 110 fits 180 W: PL2's release completes
        self.assertEqual(rig.violations, [])


class BudgetFindingTests(unittest.TestCase):
    """Rework round 5 on the hardware: the lowered split at a card minimum, the release judgement, the claim after a
    held release and restart, the claim-refusal reason, and the vault's own-write stat."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="bf")  # short path: AF_UNIX sockets have a length cap
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_card_minimum_rise_on_a_lower_budget_keeps_the_hardware_in_budget(self):
        nvml = dict(NVML_SPEC, hw={"blackwell_power_limit_w": 70, "ada_power_limit_w": 70})
        rig = BudgetRig(self.tmp, nvml=nvml, b=70, a=70, refresh_s=0.0)
        rig.core.tick()
        self.assertEqual(rig.watts(), {B: 70, A: 70, P1: 90, P2: 110})
        set_card_min(rig, B, 80)
        rig.write(budget_w=235)
        rig.grace = True  # the tick's first writes pass through a sum over budget; the tick's end is what counts
        rig.core.tick()
        rig.grace = False
        self.assertEqual(rig.watts(), {B: 80, A: 65, P1: 90, P2: 90})  # the split in force, clamped to B's minimum
        self.assertTrue(budget_mod.budget_ok(rig.watts(), 235))
        self.assertEqual(rig.core.status()["budget"]["state"], "enforcing")

    def test_release_judges_each_key_from_its_reading_and_a_released_keys_prior(self):
        nvml = dict(NVML_SPEC, hw={"blackwell_power_limit_w": 65, "ada_power_limit_w": 95})
        cpu = dict(CPU_SPEC, hw={"pl1_w": 90, "pl2_w": 90})
        rig = BudgetRig(self.tmp, nvml=nvml, cpu=cpu, b=65, a=95, budget_w=250, refresh_s=0.0)
        rig.core.plugins["nvml-gpu"].saved = {"blackwell_power_limit_w": 70, "ada_power_limit_w": 99}
        rig.core.plugins["cpu-power"].saved = {"pl1_w": 90, "pl2_w": 90}
        rig.core.tick()
        self.assertEqual(rig.watts(), {B: 65, A: 95, P1: 90, P2: 90})
        rig.external(B, 120)  # behind boardctl's back: B reads 120 W while boardctl wrote 65 W
        rig.grace = True
        rig.write(manage=[A, B])  # the group is edited down to two keys: the whole group releases
        rig.core.tick()
        rig.grace = False
        self.assertEqual(rig.watts()[B], 70)  # a decrease from the reading 120 W to its prior: released first
        # A's raise to 99 W is judged against B's prior: 70 + 99 + 90 > 250, so A stays claimed; and the held group is
        # lowered to the budget in force, since B, A and PL2 now sum to 255 W: A gives the 5 W
        self.assertEqual(rig.watts()[A], 90)
        self.assertTrue(budget_mod.budget_ok(rig.watts(), 250))
        self.assertIn(A, rig.core.claims)

    def test_a_held_release_then_restart_claims_the_group_under_a_lowered_budget(self):
        nvml = dict(NVML_SPEC, hw={"blackwell_power_limit_w": 70, "ada_power_limit_w": 70})
        rig = BudgetRig(self.tmp, nvml=nvml, b=70, a=70, refresh_s=0.0)
        rig.core.tick()
        self.assertEqual(rig.core.plugins["cpu-power"].saved, {"pl1_w": 90, "pl2_w": 110})  # the PL2 prior is 110 W
        rig.write(budget_w=220)
        rig.grace = True  # the lowering passes through a sum over budget; the tick's end is what counts
        rig.core.tick()
        rig.grace = False
        self.assertEqual(rig.watts(), {B: 65, A: 65, P1: 90, P2: 90})
        rig.core.shutdown()  # PL2, A and B raise to priors the budget cannot take: they are left claimed
        self.assertEqual(sorted(rig.core.claims), sorted([A, B, P2]))
        rig.restart()  # the saved priors sum to 250 W, over the 220 W budget
        rig.core.tick()
        self.assertEqual(sorted(rig.core.claims), sorted(MANAGE))
        self.assertEqual(rig.watts(), {B: 65, A: 65, P1: 90, P2: 90})
        self.assertEqual(rig.core.status()["budget"]["state"], "enforcing")

    def test_held_release_puts_back_a_claimed_key_read_above_its_write(self):
        """Seed 257's shape: a release is held with A still claimed at its written 95 W (prior 125 W). A then reads 20 W
        over that write behind boardctl's back. The next tick puts A back to 95 W, so the hardware keeps the budget."""
        nvml = dict(NVML_SPEC, hw={"blackwell_power_limit_w": 65, "ada_power_limit_w": 95})
        cpu = dict(CPU_SPEC, hw={"pl1_w": 90, "pl2_w": 90})
        rig = BudgetRig(self.tmp, nvml=nvml, cpu=cpu, b=65, a=95, budget_w=250, refresh_s=0.0)
        rig.core.plugins["nvml-gpu"].saved = {"blackwell_power_limit_w": 65, "ada_power_limit_w": 125}
        rig.core.plugins["cpu-power"].saved = {"pl1_w": 90, "pl2_w": 90}
        rig.core.tick()
        self.assertEqual(rig.watts(), {B: 65, A: 95, P1: 90, P2: 90})
        rig.external(B, 120)  # B reads 120 W behind boardctl's back: its release is a decrease to its 65 W prior
        rig.grace = True
        rig.write(manage=[A, B])  # the group is edited down to two keys: the whole group releases
        rig.core.tick()
        rig.grace = False
        self.assertEqual(rig.watts()[B], 65)
        self.assertIn(A, rig.core._held)  # A's raise to its 125 W prior would break the 250 W budget
        rig.external(A, 115)  # held, claimed, and 20 W over its written 95 W
        rig.grace = True
        rig.core.tick()
        rig.grace = False
        self.assertEqual(rig.watts()[A], 95)
        self.assertTrue(budget_mod.budget_ok(rig.watts(), 250))
        self.assertEqual(rig.violations, [])

    def test_a_lowered_budget_lowers_a_group_whose_release_is_held(self):
        """Seed 49's shape: a release is held (A would break the budget at its prior), then budget_w drops. The held group
        still takes the lowered split's decreases, and no key rises."""
        nvml = dict(NVML_SPEC, hw={"blackwell_power_limit_w": 65, "ada_power_limit_w": 95})
        cpu = dict(CPU_SPEC, hw={"pl1_w": 90, "pl2_w": 90})
        rig = BudgetRig(self.tmp, nvml=nvml, cpu=cpu, b=65, a=95, budget_w=250, refresh_s=0.0)
        rig.core.plugins["nvml-gpu"].saved = {"blackwell_power_limit_w": 100, "ada_power_limit_w": 125}
        rig.core.plugins["cpu-power"].saved = {"pl1_w": 90, "pl2_w": 90}
        rig.core.tick()
        self.assertEqual(rig.watts(), {B: 65, A: 95, P1: 90, P2: 90})
        for key in (A, B):  # a release withheld both raises, to the 125 W and 100 W priors
            rig.core._held[key] = ("release held", "held")
        before = rig.watts()
        rig.write(budget_w=220)
        rig.core.tick()
        after = rig.watts()
        self.assertTrue(A in rig.core._held and B in rig.core._held)  # still held: the increase stays withheld
        self.assertTrue(budget_mod.budget_ok(after, 220), after)
        self.assertTrue(all(after[k] <= before[k] for k in after), (before, after))  # decreases only
        self.assertLess(after[B] + after[A] + after[P2], before[B] + before[A] + before[P2])
        self.assertEqual(rig.violations, [])

    def test_a_later_release_pass_judges_a_key_released_earlier_at_its_prior(self):
        # shutdown: pass 1 releases P2 from its written 90 W up to its prior 110 W, and holds A (70 + 110 + 60 > 230).
        # Pass 2, a later _release call for A in the same shutdown, must still see P2 at 110 W, not its stale 90 W.
        nvml = dict(NVML_SPEC, hw={"blackwell_power_limit_w": 60, "ada_power_limit_w": 60})
        cpu = dict(CPU_SPEC, hw={"pl1_w": 90, "pl2_w": 90})
        rig = BudgetRig(self.tmp, nvml=nvml, cpu=cpu, b=60, a=60, budget_w=230, pl2_max_w=90, refresh_s=0.0)
        rig.core.plugins["nvml-gpu"].saved = {"blackwell_power_limit_w": 70, "ada_power_limit_w": 70}
        rig.core.plugins["cpu-power"].saved = {"pl1_w": 90, "pl2_w": 110}
        rig.core.tick()
        self.assertEqual(rig.watts(), {B: 60, A: 60, P1: 90, P2: 90})
        rig.core.shutdown()
        self.assertEqual(rig.watts(), {B: 60, A: 60, P1: 90, P2: 110})  # A stays at 60 W: 60 + 70 + 110 > 230
        self.assertEqual(rig.violations, [])
        self.assertEqual(sorted(rig.core.claims), sorted([A, B]))

    def test_a_claim_over_the_budget_is_made_and_driven_down(self):
        nvml = dict(NVML_SPEC, hw={"blackwell_power_limit_w": 90, "ada_power_limit_w": 90})
        rig = BudgetRig(self.tmp, nvml=nvml, b=70, a=70, refresh_s=0.0)  # readings 90 + 90 + 110 break 285 W
        rig.core.tick()
        self.assertEqual(sorted(rig.core.claims), sorted(MANAGE))  # R1: no budget check gates the claim
        self.assertEqual(rig.watts(), {B: 70, A: 70, P1: 90, P2: 110})
        self.assertEqual(rig.violations, [])

    def _pl2_held_rig(self, budget_w, claims, prior):
        """PL2 held at its written 33 W while it reads 61 W, with PL1 free (unclaimed) at 61 W, B at 70 W and A at 60 W."""
        nvml = dict(NVML_SPEC, hw={"blackwell_power_limit_w": 70, "ada_power_limit_w": 60})
        cpu = dict(CPU_SPEC, hw={"pl1_w": 61, "pl2_w": 61})
        rig = BudgetRig(self.tmp, nvml=nvml, cpu=cpu, b=70, a=60, budget_w=budget_w, refresh_s=0.0)
        now = rig.core.clock()
        rig.core.claims, rig.core.group_prior = claims, prior
        for key, watts in prior.items():  # the plugin's own saved prior is what its release restores
            rig.core.plugins[key.split("/", 1)[0]].saved[key.split("/", 1)[1]] = watts
        rig.core.written = {P2: (33, now), A: (60, now)}
        rig.core._since_read = {P2: 33}  # the write of 33 W is what was asked; the hardware holds the 61 W it reads
        rig.core._held = {P2: ("release held", "held")}
        return rig

    def test_held_pl2_under_a_free_pl1_is_not_put_back_or_journaled(self):
        rig = self._pl2_held_rig(285, {P2: "cpu-power"}, {P2: 110})
        for _ in range(3):
            rig.core._drive_all({B: 70, A: 60, P1: 61, P2: 61})
        self.assertEqual(rig.watts()[P2], 61)
        self.assertEqual([e for e in rig.events("write") if e["key"] == P2], [])

    def test_a_raise_judged_later_in_the_tick_sees_held_pl2_at_its_reading(self):
        rig = self._pl2_held_rig(235, {A: "nvml-gpu", P2: "cpu-power"}, {A: 120, P2: 110})
        rig.check()  # the baseline total the release's first hardware call is judged against
        rig.core._release(A, "test")  # P2 (110 W prior) is withheld first; A's 120 W is judged with P2 at 61 W, not 33 W
        self.assertIn(A, rig.core._held)
        self.assertEqual(rig.violations, [])

    def test_after_a_pl1_release_raises_pl2_a_later_raise_sees_the_raised_pl2(self):
        rig = self._pl2_held_rig(255, {P1: "cpu-power", P2: "cpu-power", A: "nvml-gpu"}, {P1: 100, P2: 130, A: 120})
        rig.check()
        rig.core._release(P1, "test")  # PL1's 100 W prior raises PL2 to 100 W; PL2 (130 W) and A (120 W) are then withheld
        self.assertIn(P2, rig.core._held)
        self.assertIn(A, rig.core._held)
        self.assertEqual(rig.violations, [])

    def test_own_write_whose_stat_cannot_be_read_is_no_stat_and_the_next_tick_checks_once(self):
        store = FileStore(os.path.join(self.tmp, "vault.json"))
        rig = BudgetRig(self.tmp, store=store)
        with mock.patch.object(core_mod, "_stat_sig", side_effect=OSError(2, "vanished")):
            rig.core.config_put(dict(rig.core.doc, pl2_max_w=100), store.signature(), "test")
        self.assertIsNone(rig.core._vault_stat)  # no stat recorded: the entry is not trusted as unchanged
        base = store.signs
        rig.core.tick()
        self.assertEqual(store.signs - base, 1)
        self.assertEqual(rig.core.cfg["pl2_max_w"], 100)


class VaultDataFileErrorTests(unittest.TestCase):
    """A vault data file that cannot be stat'ed keeps the last good config, journals once and sets config_error."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ve")  # short path: AF_UNIX sockets have a length cap
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.store = FileStore(os.path.join(self.tmp, "vault.json"))
        self.rig = BudgetRig(self.tmp, store=self.store)
        self.now = [time.monotonic()]
        self.rig.core.clock = lambda: self.now[0]

    def test_missing_data_file_keeps_the_config_journals_once_and_clears_when_back(self):
        rig = self.rig
        rig.core.tick()
        cfg = dict(rig.core.cfg)
        os.remove(self.store.path)
        for _ in range(3):
            self.now[0] += 1.0
            rig.core.tick()
        self.assertEqual(rig.core.cfg, cfg)
        self.assertIn("cannot stat the vault data file", rig.core.config_error)
        self.assertEqual(len([r for r in rig.events("config") if "cannot stat" in r["reason"]]), 1)
        self.store._flush()  # the file is back
        rig.core.tick()
        self.assertIsNone(rig.core.config_error)


class BudgetGroupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="bg")  # short path: AF_UNIX sockets have a length cap
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_partial_group_manages_none_and_journals_once(self):
        """Held redundantly by two mechanisms: _plan_group claims only a whole group, and _managed drops a
        partial group's keys. Removing either alone stays green; removing both turns this red."""
        rig = BudgetRig(self.tmp, manage=[B])
        rig.core.tick()
        rig.core.tick()
        self.assertEqual(rig.core.claims, {})
        self.assertEqual(rig.core.plugins["nvml-gpu"].attempts.get("claim", 0), 0)
        self.assertEqual(len(rig.notes("budget needs all four keys")), 1)

    def test_group_claims_all_four_together(self):
        rig = BudgetRig(self.tmp)
        rig.core.tick()
        self.assertEqual(set(rig.core.claims), set(MANAGE))
        self.assertEqual(rig.violations, [])

    def test_claim_over_budget_readings_is_driven_down_with_decreases_only(self):
        # readings 100, 100, 90, 110 at a budget_w of 240: claimed, driven to a split that fits, every write a decrease
        hot = dict(NVML_SPEC, hw={"blackwell_power_limit_w": 100, "ada_power_limit_w": 100})
        rig = BudgetRig(self.tmp, nvml=hot, budget_w=240, b=70, a=70)
        pre = rig.watts()
        rig.core.tick()
        self.assertEqual(sorted(rig.core.claims), sorted(MANAGE))
        self.assertEqual(rig.watts(), {B: 70, A: 70, P1: 90, P2: 100})
        self.assertTrue(all(rig.watts()[k] <= pre[k] for k in MANAGE))
        self.assertEqual(rig.violations, [])

    def test_claim_failure_releases_the_others(self):
        rig = BudgetRig(self.tmp)
        rig.core.plugins["cpu-power"].faults.add("claim")
        rig.core.tick()
        self.assertEqual(rig.core.claims, {})
        self.assertEqual(rig.core.plugins["nvml-gpu"].owned, set())
        self.assertEqual(len(rig.notes("cpu-power/pl1_w is not claimable this tick")), 1)

    def test_targets_for_budget_keys_are_ignored(self):
        rig = BudgetRig(self.tmp, targets={B: 150})
        rig.core.tick()
        self.assertEqual(rig.watts()[B], 80)
        self.assertEqual(len(rig.notes("budget targets ignored")), 1)

    def test_override_refused_over_budget_and_accepted_within(self):
        rig = BudgetRig(self.tmp)
        rig.core.tick()
        with self.assertRaisesRegex(Refused, "packet power budget"):
            rig.core.set(B, 120, "test")
        rig.core.set(B, 95, "test")
        rig.core.tick()
        self.assertEqual(rig.watts()[B], 95)
        self.assertEqual(rig.violations, [])

    def test_decrease_written_before_increase(self):
        rig = BudgetRig(self.tmp)
        rig.core.tick()
        n = len(rig.events("write"))
        put_conf(self.tmp, "rtx-power.conf", 100)
        put_conf(self.tmp, "rtx-power-ada.conf", 60)
        rig.core.tick()
        self.assertEqual([e["key"] for e in rig.events("write")[n:]], [A, B])
        self.assertEqual(rig.violations, [])

    def test_failed_decrease_skips_budget_increases(self):
        rig = BudgetRig(self.tmp)
        rig.core.tick()
        rig.core.plugins["cpu-power"].faults.add("write")
        put_conf(self.tmp, "rtx-power.conf", 90)
        put_conf(self.tmp, "rtx-power-ada.conf", 95)
        before = rig.core.plugins["nvml-gpu"].attempts.get("write", 0)
        rig.core.tick()
        self.assertEqual(rig.core.plugins["nvml-gpu"].attempts.get("write", 0), before)
        self.assertEqual(len([e for e in rig.events("skip") if e["key"] in (A, B)]), 2)
        self.assertEqual(rig.violations, [])

    def test_fault_releases_the_whole_group(self):
        rig = BudgetRig(self.tmp)
        rig.core.tick()
        rig.core.plugins["cpu-power"].faults.add("read")
        rig.core.tick()
        self.assertEqual(rig.core.claims, {})
        self.assertEqual(rig.core.plugins["nvml-gpu"].owned, set())
        self.assertEqual(rig.core.plugins["cpu-power"].owned, set())
        self.assertEqual(rig.violations, [])

    def test_global_trip_keeps_the_group_and_never_raises_it(self):
        rig = BudgetRig(self.tmp)
        rig.core.tick()
        rig.core.plugins["cpu-power"].hot = True
        rig.core.tick()
        self.assertEqual(set(rig.core.claims), set(MANAGE))
        self.assertEqual(rig.core.status()["budget"]["state"], "enforcing")
        put_conf(self.tmp, "rtx-power.conf", 90)  # a raise while tripped is held at the reading
        rig.core.tick()
        self.assertEqual(rig.watts()[B], 80)
        self.assertEqual(rig.violations, [])

    def test_missing_input_of_a_budget_key_hands_the_group_back(self):
        rig = BudgetRig(self.tmp, inputs={B: ["cpu-power/temp"]})
        rig.core.tick()
        rig.core.plugins["cpu-power"].no_temp = True
        rig.core.tick()
        self.assertEqual(rig.core.claims, {})
        self.assertEqual(rig.core.status()["budget"]["state"], "handed back")
        self.assertEqual(rig.violations, [])

    def test_card_minimum_above_the_request_is_claimed_and_driven_at_the_minimum(self):
        acts = [["blackwell_power_limit_w", "W", 150, 200, "handback", "hold"],
                ["ada_power_limit_w", "W", 60, 200, "handback", "hold"]]
        rig = BudgetRig(self.tmp, nvml=dict(NVML_SPEC, acts=acts))
        rig.core.tick()
        self.assertEqual(sorted(rig.core.claims), sorted(MANAGE))  # R1, and R3: B is held at its card minimum
        self.assertEqual(rig.core.split, {B: 150, A: 60, P1: 90, P2: 90})
        # 150 + 60 + the PL2 floor 90 = 300 W is over 285 W: no split reaches the budget, so the guard reads infeasible
        self.assertEqual(rig.core.status()["budget"]["state"], "infeasible")
        self.assertEqual(rig.watts(), {B: 150, A: 60, P1: 90, P2: 90})
        self.assertEqual(len(rig.notes("breaks the 285 W budget")), 1)

    def test_external_write_is_put_back_within_one_tick_lowering_first(self):
        rig = BudgetRig(self.tmp, refresh_s=1000.0)  # no refresh can be what puts it back
        rig.core.tick()
        rig.external(B, 100)  # B raised 20 W behind boardctl's back: a decrease to put back
        rig.external(P2, 90)  # P2 lowered: an increase to put back, sorted after B
        n = len(rig.events("write"))
        rig.core.tick()
        self.assertEqual([e["key"] for e in rig.events("write")[n:]], [B, P2])
        self.assertEqual(rig.watts(), {B: 80, A: 80, P1: 90, P2: 110})
        self.assertEqual(rig.violations, [])

    def test_release_order_decreases_first(self):
        rig = BudgetRig(self.tmp)
        rig.core.tick()
        put_conf(self.tmp, "rtx-power.conf", 90)
        put_conf(self.tmp, "rtx-power-ada.conf", 95)
        rig.core.tick()
        n = len(rig.events("release"))
        rig.core.shutdown()
        self.assertEqual([e["key"] for e in rig.events("release")[n:]], [A, B, P1, P2])
        self.assertEqual(rig.violations, [])

    def test_refused_split_keeps_last_good(self):
        rig = BudgetRig(self.tmp)
        rig.core.tick()
        put_conf(self.tmp, "rtx-power.conf", 90)
        put_conf(self.tmp, "rtx-power-ada.conf", 90)
        rig.core.tick()
        self.assertEqual(rig.watts(), {B: 90, A: 90, P1: 90, P2: 105})
        put_conf(self.tmp, "rtx-power.conf", 100)
        put_conf(self.tmp, "rtx-power-ada.conf", 100)
        rig.core.tick()
        self.assertEqual(rig.watts(), {B: 90, A: 90, P1: 90, P2: 105})
        self.assertEqual(len(rig.notes("leave PL2 85 W")), 1)
        put_conf(self.tmp, "rtx-power-ada.conf", None)
        rig.core.tick()
        self.assertEqual(rig.watts(), {B: 90, A: 90, P1: 90, P2: 105})
        self.assertEqual(rig.violations, [])

    def test_budget_w_from_the_entry_claims_then_passes_after_a_live_edit(self):
        store = FakeStore()
        rig = BudgetRig(self.tmp, store=store, budget_w=200)
        rig.core.tick()
        self.assertEqual(sorted(rig.core.claims), sorted(MANAGE))  # R1: a start under a low budget_w is claimed
        self.assertEqual(rig.core.status()["budget"]["state"], "infeasible")
        self.assertEqual(rig.watts(), {B: 60, A: 60, P1: 90, P2: 90})  # PL2 holds its 90 W floor under the 200 W budget
        store.edit(dict(store.doc, budget_w=285))
        advance_vault_check(rig.core)  # the entry is due its full check by the clock, not by a reset
        rig.core.tick()
        self.assertEqual(sorted(rig.core.claims), sorted(MANAGE))
        self.assertEqual(rig.core.status()["budget"]["state"], "enforcing")
        self.assertEqual(rig.watts(), {B: 80, A: 80, P1: 90, P2: 110})
        self.assertEqual(rig.violations, [])

    def test_r5_per_call_check_runs_in_the_infeasible_state(self):  # R5, finding 3(a)
        rig = BudgetRig(self.tmp)
        rig.core.tick()
        rig.core.cfg["budget_w"] = 200  # 80 + 80 + 110 = 270 W is over this budget
        rig.core.budget.infeasible = True
        rig._total, rig._prev = 0, {}  # the call under test raised the total from 0
        rig.check()
        self.assertEqual(len(rig.violations), 1)

    def test_get_returns_the_hardware_read_and_listing_keeps_the_tick_reading(self):  # R4
        rig = BudgetRig(self.tmp, b=70, a=70)  # the readings are 80, 80: the tick writes 70 W to each Blackwell and Ada key
        rig.core.tick()
        self.assertEqual(rig.watts()[B], 70)  # the fake hardware now holds the written 70 W
        got = rig.core.get(B)  # get is a fresh read: the hardware's value now, which equals the last write, and is still fresh
        self.assertEqual((got["value"], got["fresh"]), (70, True))
        self.assertEqual(rig.core.listing()["readings"][B], 80)  # listing shows the tick's reading of 80 W, not a fresh read

    def test_a_release_is_withheld_when_the_view_lacks_a_key(self):  # finding 4, the len(watts) clause
        rig = BudgetRig(self.tmp)
        rig.core.tick()
        core = rig.core
        core.readings[P1] = None  # P1 has no reading and no written value: absent from the judgement view
        core.written.pop(P1, None)
        core._since_read.pop(P1, None)
        core.claims.pop(P1)  # the other keys are judged, P1 is not released here
        rig.external(B, 70)  # B is raised 70 -> 80 W: 80 + 80 + 110 = 270 W fits, so only the missing P1 withholds it
        core._since_read.pop(B, None)
        core.group_prior[B] = 80
        core._release(B, "test")
        self.assertIn(B, core._held)
        self.assertIn(B, core.claims)
        self.assertEqual(rig.violations, [])

    def test_a_release_is_withheld_when_the_raising_key_has_no_reading_or_written_value(self):  # finding 4, the view.get clause
        rig = BudgetRig(self.tmp)
        rig.core.tick()
        core = rig.core
        core.readings[B] = None  # B is absent from the view, so its raise cannot be judged
        core.written.pop(B, None)
        core._since_read.pop(B, None)
        core.group_prior[B] = 100  # 100 + 80 + 110 = 290 W would break the budget if B were judged at its prior
        core._release(B, "test")
        self.assertIn(B, core._held)
        self.assertIn(B, core.claims)

    def test_the_view_judges_a_key_with_no_reading_at_its_written_value(self):  # finding 4, the written-value fallback
        rig = BudgetRig(self.tmp)
        rig.core.tick()
        core = rig.core
        core.readings[A] = None  # no reading: A is judged at its written 70 W
        core._since_read.pop(A, None)  # the claim tick's own write of A is not what this case judges
        core.written[A] = (70, 0.0)
        core.claims.pop(A)
        core.claims.pop(P1)
        core.group_prior[B] = 100  # 100 + 70 (written A) + 110 = 280 W fits: B is released; a missing A would withhold it
        core._release(B, "test")
        self.assertNotIn(B, core._held)
        self.assertNotIn(B, core.claims)

    def test_restart_under_a_lowered_budget_w_claims_the_group_at_the_floor(self):
        # claim at 285, lower to 150, restart, one tick: all four claimed, the hardware at the floor, never above its readings
        rig = BudgetRig(self.tmp)
        rig.core.tick()
        rig.write(budget_min_w=100)  # the floor is lowered so that 150 W is a budget the config accepts
        self.lower_budget_w(rig, 150)
        floor = rig.watts()
        rig.restart()
        rig.core.tick()
        self.assertEqual(sorted(rig.core.claims), sorted(MANAGE))
        self.assertEqual(rig.watts(), floor)
        self.assertEqual(rig.violations, [])

    def lower_budget_w(self, rig, budget_w):
        """A live budget_w change and its one grace tick: the decreases pass through states over the new budget, so the
        per-call checks wait for the tick's end, which the caller then checks."""
        rig.grace = True
        rig.write(budget_w=budget_w)
        rig.core.tick()
        rig.grace = False

    def test_lowering_budget_w_keeps_the_group_claimed_with_only_decreases(self):
        rig = BudgetRig(self.tmp, b=70, a=70)
        rig.core.tick()
        self.assertEqual(set(rig.core.claims), set(MANAGE))
        mark = len(rig.events("write"))
        self.lower_budget_w(rig, 220)  # the split in force lowers to 65, 65, PL2 90, PL1 90
        self.assertEqual(set(rig.core.claims), set(MANAGE))
        writes = rig.events("write")[mark:]
        self.assertTrue(writes)
        self.assertTrue(all(w["new"] < w["old"] for w in writes))
        self.assertEqual(rig.watts(), {B: 65, A: 65, P1: 90, P2: 90})
        self.assertTrue(budget_mod.budget_ok(rig.watts(), 220))
        rig.write(budget_w=285)
        rig.core.tick()
        self.assertEqual(rig.watts(), {B: 70, A: 70, P1: 90, P2: 110})
        self.assertEqual(rig.violations, [])

    def test_budget_w_under_the_floor_is_refused_live_and_the_guard_keeps_enforcing(self):
        rig = BudgetRig(self.tmp, b=70, a=70)
        rig.core.tick()
        before = rig.core.cfg
        rig.write(budget_w=170)  # under budget_min_w 180: the edit is refused, the last good config stays
        rig.core.tick()
        rig.core.tick()
        self.assertIs(rig.core.cfg, before)
        self.assertEqual(len(rig.notes("budget_min_w")), 1)  # journaled once, not on every tick
        self.assertEqual(rig.core.status()["budget"]["state"], "enforcing")
        self.assertEqual(set(rig.core.claims), set(MANAGE))
        self.assertEqual(rig.watts(), {B: 70, A: 70, P1: 90, P2: 110})
        self.lower_budget_w(rig, 240)  # a budget the floor allows is still enforced: the CPU gives 10 W, the GPUs nothing
        self.assertEqual(rig.watts(), {B: 70, A: 70, P1: 90, P2: 100})
        self.assertEqual(rig.violations, [])

    def test_budget_w_under_the_card_minimums_and_pl2_floor_is_infeasible_and_never_released(self):
        rig = BudgetRig(self.tmp, b=70, a=70)  # card minimums 60 + 60 and PL2 floor 90 need 210 W
        rig.core.tick()
        mark = len(rig.events("write"))
        rig.write(budget_min_w=100)  # the floor is lowered so that 150 W is a budget the config accepts
        self.lower_budget_w(rig, 150)
        self.assertEqual(rig.core._budget_status()["state"], "infeasible")
        self.assertEqual(set(rig.core.claims), set(MANAGE))  # nothing released
        self.assertEqual(rig.watts(), {B: 60, A: 60, P1: 90, P2: 90})  # PL2 holds its 90 W floor, a 30 W overrun, no key raised
        self.assertTrue(all(w["new"] < w["old"] for w in rig.events("write")[mark:]))

    def test_infeasible_floor_never_raises_a_pl2_the_hardware_holds_under_the_floor(self):
        rig = BudgetRig(self.tmp, b=70, a=70)  # claimed at 70, 70, PL1 90, PL2 110
        rig.core.tick()
        rig.external(P2, 80)  # the hardware reads PL2 80 W, under the 90 W floor
        mark = len(rig.events("write"))
        rig.write(budget_min_w=100)
        self.lower_budget_w(rig, 150)  # 60 + 60 + the 90 W floor is over 150 W: infeasible
        rig.core.tick()  # the tick after
        self.assertEqual(rig.core._budget_status()["state"], "infeasible")
        self.assertEqual(rig.watts()[P2], 80)  # the floor is a lower bound for lowering: PL2 is not raised to it
        self.assertTrue(all(w["new"] < w["old"] for w in rig.events("write")[mark:]))

    def release_setup(self):
        """Confs 70 and 99, claimed at 285 with priors B 70, A 99, PL1 60, PL2 77; the split in force is 70, 99, 90, 110."""
        nvml = dict(NVML_SPEC, hw={"blackwell_power_limit_w": 70, "ada_power_limit_w": 99})
        cpu = dict(CPU_SPEC, hw={"pl1_w": 60, "pl2_w": 77})
        rig = BudgetRig(self.tmp, nvml=nvml, cpu=cpu, b=70, a=99)
        rig.core.tick()
        self.assertEqual(set(rig.core.claims), set(MANAGE))
        self.lower_budget_w(rig, 220)  # the split in force lowers to B 60, A 70, PL2 90
        self.assertEqual((rig.watts()[B], rig.watts()[A], rig.watts()[P2]), (60, 70, 90))
        return rig

    def test_release_holds_an_increase_the_lowered_budget_cannot_take(self):
        rig = self.release_setup()
        rig.core.plugin_enable("cpu-power", False, "test")  # PL1 and PL2 return to their priors first
        ada, blackwell = A, B
        # B rises to 70 (70 + 70 + 77 = 217 W, within 220 W) and is released; A's rise to 99 is withheld
        self.assertEqual(set(rig.core.claims), {ada})
        self.assertEqual((rig.watts()[blackwell], rig.watts()[ada], rig.watts()[P1], rig.watts()[P2]), (70, 70, 60, 77))
        held = [r for r in rig.events("release") if r["key"] == ada and "release held" in r["reason"]]
        self.assertEqual(len(held), 1)
        self.assertIn("prior 99 W", held[0]["reason"])
        self.assertIn("220 W budget", held[0]["reason"])
        self.assertEqual(rig.core._budget_status()["state"], "release held")
        rig.write(budget_w=285)  # 70 + 99 + 77 = 246 W fits: the next tick releases A
        rig.core.tick()
        self.assertEqual(rig.core.claims, {})
        self.assertEqual(rig.watts()[ada], 99)

    def test_shutdown_leaves_a_withheld_increase_claimed_and_journals_it(self):
        rig = self.release_setup()
        rig.core.shutdown()
        self.assertEqual(set(rig.core.claims), {A})  # not released: the plugin keeps its saved prior
        self.assertEqual(rig.watts()[A], 70)
        held = [r for r in rig.events("release") if r["key"] == A and "release held" in r["reason"]]
        self.assertEqual(len(held), 1)

    def test_pl1_override_above_pl1_w_accepted_by_set_stands_after_the_next_tick(self):
        rig = BudgetRig(self.tmp, b=70, a=70)
        rig.core.tick()
        rig.core.set(P1, 100, "test")  # above pl1_w 90: the budget rule does not bound PL1 by pl1_w
        rig.core.tick()
        self.assertEqual(rig.core.overrides[P1][0], 100)
        self.assertEqual(rig.watts()[P1], 100)
        self.assertEqual(rig.violations, [])

    def test_override_is_dropped_at_a_lowered_budget_w_of_260(self):  # the _set_split site
        rig = BudgetRig(self.tmp, b=70, a=70)
        rig.core.tick()
        rig.core.set(B, 100, "test")  # 100 + 70 + 110 = 280 W fits 285 W
        self.lower_budget_w(rig, 260)
        self.assertNotIn(B, rig.core.overrides)
        self.assertEqual(len([r for r in rig.events("clear") if r["key"] == B]), 1)
        self.assertEqual(rig.watts()[B], 70)

    def test_claim_at_a_budget_w_of_240_is_made_and_driven_down(self):  # the _plan_group site, R1
        rig = BudgetRig(self.tmp, b=70, a=70, budget_w=240)
        pre = rig.watts()
        rig.core.tick()
        self.assertEqual(sorted(rig.core.claims), sorted(MANAGE))
        self.assertEqual(rig.watts(), {B: 70, A: 70, P1: 90, P2: 100})
        self.assertTrue(all(rig.watts()[k] <= pre[k] for k in MANAGE))
        self.assertEqual(rig.violations, [])

    def test_set_is_refused_at_a_lowered_budget_w_of_260(self):  # the _budget_check site, called by set()
        rig = BudgetRig(self.tmp, b=70, a=70)
        rig.core.tick()
        self.lower_budget_w(rig, 260)
        with self.assertRaises(Refused):
            rig.core.set(B, 100, "test")  # 100 + 70 + 110 = 280 W breaks 260 W

    def test_a_completed_held_release_clears_its_hold_so_the_group_claims_and_drives_again(self):
        rig = self.release_setup()  # split in force: B 60, A 70, PL2 90 at 220 W
        rig.write(manage=list(MANAGE[:2]))  # a partial manage releases the group: the Ada rise is held again
        rig.core.tick()
        self.assertEqual(set(rig.core.claims), {A})
        self.assertEqual(rig.core._budget_status()["state"], "release held")  # a held release reads held, not inactive
        rig.write(budget_w=285, manage=list(MANAGE))  # 70 + 99 + 77 = 246 W fits: the hold completes
        rig.core.tick()
        self.assertEqual(rig.core.claims, {})
        rig.core.tick()  # the group claims from the readings and drives to the split in force
        self.assertEqual(rig.core.status()["budget"]["state"], "enforcing")
        self.assertEqual(set(rig.core.claims), set(MANAGE))
        self.assertEqual(rig.watts(), {B: 70, A: 99, P1: 90, P2: 110})

    def test_an_unchanged_key_releases_without_a_budget_check_over_an_infeasible_floor(self):
        nvml = dict(NVML_SPEC, hw={"blackwell_power_limit_w": 60, "ada_power_limit_w": 60})
        rig = BudgetRig(self.tmp, nvml=nvml, b=60, a=60)  # claimed with priors 60, 60, 90, 110
        rig.core.tick()
        self.assertEqual(set(rig.core.claims), set(MANAGE))
        rig.grace = True
        rig.write(budget_w=130, budget_min_w=100)  # the floor is 60 + 60 + PL2 90 = 210 W: over 130 W; B and A stay at their priors
        rig.core.tick()
        rig.grace = False
        self.assertEqual(rig.core._budget_status()["state"], "infeasible")
        self.assertFalse(budget_mod.budget_ok(rig.watts(), 130))  # the state in force is over the budget
        self.assertEqual((rig.watts()[B], rig.watts()[A]), (60, 60))
        rig.core.plugin_enable("cpu-power", False, "test")
        # B, A and PL1 are unchanged (PL1 is held at its prior 90 W by the floor split): released without a check. PL2 sits
        # at its 90 W floor and must rise to its prior 110 W, which 210 W cannot hold
        self.assertEqual(set(rig.core.claims), {P2})

    def test_pl2_min_w_of_100_shapes_the_split_refusal(self):
        rig = BudgetRig(self.tmp, b=100, a=100, pl2_min_w=100)
        rig.core.tick()
        self.assertEqual(len(rig.notes("leave PL2 85 W under 100 W")), 1)

    def test_pl2_max_from_the_config_shapes_the_split(self):
        rig = BudgetRig(self.tmp, pl2_max_w=100)
        rig.core.tick()
        self.assertEqual(rig.watts()[P2], 100)

    def test_split_w_in_the_config_overrides_the_confs(self):
        rig = BudgetRig(self.tmp, split_w={budget_mod.B_KEY: 70, budget_mod.A_KEY: 75})
        rig.core.tick()
        self.assertEqual((rig.watts()[B], rig.watts()[A]), (70, 75))

    def test_fallback_before_any_good_split(self):
        rig = BudgetRig(self.tmp, b=None, a=None)
        rig.core.tick()
        self.assertEqual(rig.core.split, dict(zip(MANAGE, budget_mod.FALLBACK)))
        self.assertEqual(rig.watts(), dict(zip(MANAGE, budget_mod.FALLBACK)))
        self.assertEqual(rig.violations, [])

    def test_failed_budget_release_freezes_then_retries_clean(self):
        rig = BudgetRig(self.tmp)
        rig.core.tick()
        cpu = rig.core.plugins["cpu-power"]
        cpu.faults.add("release")
        rig.core.shutdown()
        self.assertEqual(rig.core._frozen, {P1})
        self.assertEqual(rig.core.status()["budget"]["state"], "frozen")
        self.assertEqual(set(rig.core.claims), set(MANAGE))  # the failed key goes first, so nothing else moved
        self.assertEqual(rig.violations, [])
        rig.write(manage=list(MANAGE[:2]))  # a partial manage still reads frozen while the release keeps failing
        rig.core.tick()
        self.assertEqual(rig.core._frozen, {P1})
        self.assertEqual(rig.core.status()["budget"]["state"], "frozen")
        rig.write(manage=list(MANAGE))  # back to all four keys for the retry below
        rig.core.tick()
        cpu.faults.discard("release")
        rig.core.tick()
        self.assertEqual(rig.core.claims, {})
        self.assertEqual(rig.core._frozen, set())
        self.assertEqual(rig.violations, [])

    def test_plugin_switch_off_releases_the_whole_group(self):
        rig = BudgetRig(self.tmp)
        rig.core.tick()
        rig.core.plugin_enable("cpu-power", False, "test")
        self.assertEqual(rig.core.claims, {})
        self.assertEqual(rig.core.plugins["nvml-gpu"].owned, set())
        self.assertEqual(rig.violations, [])

    def test_owner_active_claims_none_then_claims_without_a_fault(self):
        rig = BudgetRig(self.tmp)
        cpu = rig.core.plugins["cpu-power"]
        cpu.owner_active = True
        rig.core.tick()
        rig.core.tick()
        self.assertEqual(rig.core.claims, {})
        self.assertEqual(rig.core.status()["plugins"]["cpu-power"]["state"], "running")
        self.assertEqual(len(rig.notes("owner active for budget test")), 1)
        cpu.owner_active = False
        rig.core.tick()
        self.assertEqual(set(rig.core.claims), set(MANAGE))
        self.assertEqual(rig.core.status()["budget"]["state"], "enforcing")
        self.assertEqual(rig.violations, [])

    def test_budget_group_claims_with_no_floor_known(self):
        """Budget keys never fall back to a floor (their request is the split), so a budget key whose plugin
        returns no floor still lets the group claim."""
        rig = BudgetRig(self.tmp)
        rig.core.plugins["cpu-power"].floor = lambda aid, readings: None
        rig.core.tick()
        self.assertEqual(set(rig.core.claims), set(MANAGE))
        self.assertEqual(rig.violations, [])

    def test_status_budget_reports_each_state(self):
        rig = BudgetRig(self.tmp, inputs={B: ["cpu-power/temp"]})
        rig.core.tick()
        budget = rig.core.status()["budget"]
        self.assertEqual((budget["state"], budget["split"]), ("enforcing", dict(zip(MANAGE, (80, 80, 90, 110)))))
        rig.write(manage=[B])
        rig.core.tick()
        self.assertEqual(rig.core.status()["budget"]["state"], "inactive")
        rig.write(manage=list(MANAGE))
        rig.core.tick()
        self.assertEqual(rig.core.status()["budget"]["state"], "enforcing")
        rig.core.plugins["cpu-power"].no_temp = True  # the budget key's own input is missing
        rig.core.tick()
        self.assertEqual(rig.core.status()["budget"]["state"], "handed back")

    def test_override_that_no_longer_fits_is_dropped(self):
        rig = BudgetRig(self.tmp)
        rig.core.tick()
        rig.core.set(B, 60, "test")
        rig.core.set(A, 115, "test")
        rig.core.clear(B, "test")
        rig.core.tick()
        self.assertEqual(rig.core.overrides, {})
        self.assertEqual(rig.violations, [])


PAIR = {"name": "pair", "acts": [["lo", "MHz", 800, 3000, "handback", "hold", "hi"],
                                  ["hi", "MHz", 800, 3000, "handback", "hold"]],
        "sensors": [], "floor_sensor": None, "const": 800}


class PairHoldTests(unittest.TestCase):
    def test_low_side_yields_below_its_floor_to_keep_the_pair(self):
        """The low side yields to its partner's target even below its own floor: the floor is shown, never enforced,
        so the pair rule wins and the low side never ends above the high side."""
        tmp = tempfile.mkdtemp(prefix="pairfloor")  # short path: AF_UNIX sockets have a length cap
        self.addCleanup(shutil.rmtree, tmp, True)
        pdir = os.path.join(tmp, "plugins")
        install(pdir, dict(PAIR, const=2600))  # both floors 2600
        path = os.path.join(tmp, "config.json")
        put(path, json.dumps({"plugins_dir": pdir, "journal": os.path.join(tmp, "journal.jsonl"),
                              "socket": os.path.join(tmp, "b.sock"), "tick_s": 0.05, "refresh_s": 5.0,
                              "manage": ["pair/lo", "pair/hi"]}))
        core = Core(path)
        plug = core.plugins["pair"]
        plug.hw.update(lo=2800, hi=2800)
        core.tick()
        core.set("pair/hi", 2000, "test")
        core.tick()
        self.assertEqual(plug.hw, {"lo": 2000, "hi": 2000})

    def test_held_low_yields_to_overridden_high_and_returns(self):
        tmp = tempfile.mkdtemp(prefix="pairhold")  # short path: AF_UNIX sockets have a length cap
        self.addCleanup(shutil.rmtree, tmp, True)
        pdir = os.path.join(tmp, "plugins")
        install(pdir, PAIR)
        path = os.path.join(tmp, "config.json")
        journal = os.path.join(tmp, "journal.jsonl")
        put(path, json.dumps({"plugins_dir": pdir, "journal": journal, "socket": os.path.join(tmp, "b.sock"),
                              "tick_s": 0.05, "refresh_s": 5.0, "manage": ["pair/lo", "pair/hi"]}))
        core = Core(path)
        plug = core.plugins["pair"]
        plug.hw.update(lo=2800, hi=2800)
        now = [100.0]
        core.clock = lambda: now[0]
        core.tick()
        self.assertEqual(set(core.claims), {"pair/lo", "pair/hi"})
        core.set("pair/hi", 2400, "test")
        before = len(_writes(journal))
        now[0] += 6.0  # past refresh_s
        core.tick()
        self.assertEqual(plug.hw["lo"], 2400)  # the low side yields in the same tick, from the high side's planned target
        for _ in range(2):
            now[0] += 6.0
            core.tick()
        self.assertEqual(plug.hw, {"lo": 2400, "hi": 2400})
        settled = {}
        for e in _writes(journal)[before:]:
            settled.setdefault(e["key"], set()).add(e["new"])
        self.assertEqual(settled, {"pair/lo": {2400}, "pair/hi": {2400}})  # no oscillating writes
        core.clear("pair/hi", "test")
        for _ in range(2):
            now[0] += 6.0
            core.tick()
        self.assertEqual(plug.hw, {"lo": 2800, "hi": 2800})
        self.assertEqual(plug.violations, [])


def _writes(path):
    with open(path) as handle:
        return [json.loads(line) for line in handle if json.loads(line)["event"] == "write"]


PLUGIN_ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "plugins")
OWNER_UNIT = "ultra-powerguard.service"


def real_rig(tmp, b, a, active, fake):
    """A Core over copies of the real cpu_power and nvml_gpu plugins: the RAPL tree under tmp and the given FakeNvml.
    active["on"] is the owning service's state for the power limits."""
    pdir = os.path.join(tmp, "plugins")
    for name in ("cpu_power", "nvml_gpu"):
        shutil.copytree(os.path.join(PLUGIN_ROOT, name), os.path.join(pdir, name), dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns("test_*.py", "__pycache__"))
    put_conf(tmp, "rtx-power.conf", b)
    put_conf(tmp, "rtx-power-ada.conf", a)
    for address in ("0000:01:00.0", "0000:02:00.0"):  # the cards' PCI directories: a card present in sysfs is not absent
        os.makedirs(os.path.join(tmp, "sys", "bus", "pci", "devices", address), exist_ok=True)
    path = os.path.join(tmp, "config.json")
    put(path, json.dumps({"plugins_dir": pdir, "journal": os.path.join(tmp, "journal.jsonl"),
                          "socket": os.path.join(tmp, "b.sock"), "tick_s": 0.05, "refresh_s": 0.0,
                          "manage": list(MANAGE), "trips": {}}))
    core = Core(path, root=tmp)
    svc = lambda unit: active["on"] and unit == OWNER_UNIT
    core.plugins["cpu-power"] = CpuPowerPlugin(root=tmp, service_active=svc)
    core.plugins["nvml-gpu"] = NvmlGpuPlugin(nvml=fake, service_active=svc, root=tmp)
    core.plugin_enable("cpu-power", True, "test")
    core.plugin_enable("nvml-gpu", True, "test")
    return core


def watts_of(fake, tmp):
    return {B: fake.cards[BLACKWELL]["power"], A: fake.cards[ADA]["power"],
            P1: limit(tmp, "pl1_w"), P2: limit(tmp, "pl2_w")}


def watched(core, fake, tmp):
    """The four watts, now and after every real write and release, in call order."""
    states = [watts_of(fake, tmp)]
    for name in ("cpu-power", "nvml-gpu"):
        plug = core.plugins[name]
        for method in ("write", "release"):
            setattr(plug, method, _recording(getattr(plug, method), lambda: states.append(watts_of(fake, tmp))))
    return states


def _recording(real, after):
    def call(*args):
        try:
            return real(*args)
        finally:
            after()
    return call


def moves(states):
    """Each change between consecutive states, as (key, +1 raise or -1 lower), in call order."""
    out = []
    for prev, cur in zip(states, states[1:]):
        for key in MANAGE:
            if cur[key] != prev[key]:
                out.append((key, 1 if cur[key] > prev[key] else -1))
    return out


class RealBudgetTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="realbud")  # short path: AF_UNIX sockets have a length cap
        self.addCleanup(shutil.rmtree, self.tmp, True)
        make_tree(self.tmp, pl1=90, pl2=105)
        self.fake = FakeNvml({BLACKWELL: card(90, (60, 200)), ADA: card(90, (30, 200))})
        self.active = {"on": False}

    def rig(self):
        core = real_rig(self.tmp, 90, 90, self.active, self.fake)
        return core, watched(core, self.fake, self.tmp)

    def test_claim_split_lowers_before_it_raises_and_releases_to_priors(self):
        core, states = self.rig()
        core.tick()
        self.assertEqual(set(core.claims), set(MANAGE))
        self.assertEqual(states[-1], {B: 90, A: 90, P1: 90, P2: 105})
        start = len(states)
        put_conf(self.tmp, "rtx-power.conf", 80)  # lowers B and raises P2 (min(110, 285 - 80 - 90))
        core.tick()
        self.assertEqual(moves(states[start - 1:]), [(B, -1), (P2, 1)])
        self.assertEqual(states[-1], {B: 80, A: 90, P1: 90, P2: 110})
        start = len(states)
        core.shutdown()
        self.assertEqual(moves(states[start - 1:]), [(P2, -1), (B, 1)])  # decreases first on release too
        self.assertEqual(states[-1], {B: 90, A: 90, P1: 90, P2: 105})
        self.assertEqual([s for s in states if not budget_mod.budget_ok(s, 285)], [])

    def test_a_held_group_with_a_free_pl1_asks_the_rest_of_a_when_pl2_cannot_give_it(self):
        core, _ = self.rig()
        core.tick()
        self.assertEqual(set(core.claims), set(MANAGE))
        for key in (B, P1):  # A and PL2 stay held; B and PL1 are free
            core.claims.pop(key)
        core.plugins["cpu-power"]._claimed.discard("pl1_w")
        make_tree(self.tmp, pl1=100, pl2=110)  # PL1 free at 100 W, PL2 at 110 W
        core.group_prior = {k: 120 for k in MANAGE}  # the releases are increases the budget in force withholds
        core._held[A] = ("test", "release held: test")
        core.cfg = dict(core.cfg, budget_w=260, pl2_min_w=80)  # B 90 + A 90 + PL2 110 = 290 W: 30 W over
        core.tick()
        watts = watts_of(self.fake, self.tmp)
        # PL2 cannot go under PL1's 100 W (the real plugin yields it), so A gives the rest: 90 + 70 + 100 = 260 W
        self.assertEqual((watts[A], watts[P2]), (70, 100))
        self.assertTrue(budget_mod.budget_ok(watts, 260))

    def test_restart_releases_to_the_saved_prior_not_the_claim_reading(self):
        os.makedirs(os.path.join(self.tmp, "var", "lib", "boardctl"), exist_ok=True)
        put(os.path.join(self.tmp, "var", "lib", "boardctl", "cpu-power-saved.json"), json.dumps({"pl1_w": 80}))
        core, states = self.rig()
        core.tick()
        self.assertEqual(set(core.claims), set(MANAGE))
        core.shutdown()
        self.assertEqual(states[-1][P1], 80)
        self.assertEqual([s for s in states if not budget_mod.budget_ok(s, 285)], [])

    def test_owner_active_holds_the_group_then_claims(self):
        self.active["on"] = True
        core, _ = self.rig()
        core.tick()
        core.tick()
        self.assertEqual(core.claims, {})
        self.assertEqual(core.status()["budget"]["state"], "inactive")
        self.assertEqual({core.status()["plugins"][n]["state"] for n in ("cpu-power", "nvml-gpu")}, {"running"})
        with open(os.path.join(self.tmp, "journal.jsonl")) as handle:
            rows = [json.loads(line) for line in handle]
        self.assertEqual(len([r for r in rows if OWNER_UNIT + " is active" in r.get("reason", "")]), 1)
        self.active["on"] = False
        core.tick()
        self.assertEqual(set(core.claims), set(MANAGE))
        self.assertEqual(core.status()["budget"]["state"], "enforcing")


    def test_a_saved_prior_that_breaks_the_budget_does_not_hold_the_claim(self):
        os.makedirs(os.path.join(self.tmp, "var", "lib", "boardctl"), exist_ok=True)
        put(os.path.join(self.tmp, "var", "lib", "boardctl", "cpu-power-saved.json"), json.dumps({"pl2_w": 60}))
        core, states = self.rig()  # a P2 prior of 60 W leaves PL1 (90 W) above it: a release withholds such a raise
        core.tick()
        core.tick()
        self.assertEqual(sorted(core.claims), sorted(MANAGE))
        self.assertEqual(core.status()["budget"]["state"], "enforcing")
        self.assertEqual(states[-1], {B: 90, A: 90, P1: 90, P2: 105})
        self.assertEqual([s for s in states if not budget_mod.budget_ok(s, 285)], [])


LATE_SPEC = {"name": "late"}
LATE_BODY = '''
from userspace.boardctl.plugin import OwnerActive


class Late(Plugin):
    """Its table is empty for the first two reads; its claim can wait on a precondition; its temp feeds trips."""
    default_enabled = True

    def __init__(self):
        self.name = SPEC["name"]
        self.calls = 0
        self.attempts = {"read": 0}
        self.wait = False
        self.wwait = False  # write and release meet an unreachable remote
        self.writes = []
        self.temp = 40

    def actuators(self):
        self.calls += 1
        if self.calls <= 2:
            return []
        return [Actuator("x", "pct", 0, 100, "full")]

    def read(self):
        self.attempts["read"] += 1
        return {"temp": self.temp}

    def floor(self, aid, readings):
        return 10 if readings.get(self.name + "/temp") is not None else None

    def claim(self, aid):
        if self.wait:
            raise OwnerActive("ms_ec allow_write is off: a precondition that can come true later")

    def write(self, aid, value):
        if self.wwait:
            raise OwnerActive("remote not reachable now")
        self.writes.append(value)

    def release(self, aid):
        if self.wwait:
            raise OwnerActive("remote not reachable now")


PLUGIN = Late()
'''


class BootReadinessTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="boot")  # short path: AF_UNIX sockets have a length cap
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.pdir = os.path.join(self.tmp, "plugins")
        folder = os.path.join(self.pdir, "late")
        os.makedirs(folder)
        put(os.path.join(folder, "__init__.py"), HEADER + "SPEC = " + repr(LATE_SPEC) + "\n" + LATE_BODY)
        self.path = os.path.join(self.tmp, "config.json")
        put(self.path, json.dumps({"plugins_dir": self.pdir, "journal": os.path.join(self.tmp, "journal.jsonl"),
                                   "socket": os.path.join(self.tmp, "b.sock"), "tick_s": 0.05, "refresh_s": 5.0,
                                   "manage": ["late/x"], "trips": {"late/temp": 90}}))
        self.core = Core(self.path)
        self.plug = self.core.plugins["late"]
        self.now = [0.0]
        self.core.clock = lambda: self.now[0]

    def test_a_waiting_claim_is_still_read_each_tick_and_feeds_trips_and_floors(self):
        self.plug.wait = True
        self.core.tick()
        self.now[0] = 31.0
        self.core.tick()  # the table was empty and is re-read 30 s on, and the keys appear
        self.assertEqual(self.core.floors, {"late/x": 10})
        self.assertEqual(self.core.claims, {})  # the claim waits on its precondition
        self.assertEqual(self.core.status()["plugins"]["late"]["state"], "running")
        self.now[0] = 62.0
        self.plug.temp = 95
        self.core.tick()
        self.assertTrue(self.core.tripped)  # the waiting plugin's temp still feeds the trip
        self.assertEqual(self.plug.attempts["read"], 3)  # read on every tick

    def test_an_empty_table_is_reread_at_most_every_30_seconds_and_the_change_journaled_once(self):
        self.core.tick()  # t=0: the table is still empty and is re-read
        self.now[0] = 10.0
        self.core.tick()  # within 30 s: no re-read
        self.assertEqual(self.plug.calls, 2)
        self.now[0] = 31.0
        self.core.tick()  # the keys appear: picked up and claimed
        self.assertEqual(set(self.core.claims), {"late/x"})
        self.now[0] = 40.0
        self.core.tick()
        self.assertEqual(self.plug.calls, 3)
        with open(os.path.join(self.tmp, "journal.jsonl")) as handle:
            rows = [json.loads(line) for line in handle]
        self.assertEqual(len([r for r in rows if "actuator table changed" in r.get("reason", "")]), 1)

    def test_an_unreachable_remote_on_write_or_release_waits_without_a_fault(self):
        self.core.tick()  # t=0: the table is still empty
        self.now[0] = 31.0
        self.core.tick()  # the keys appear and the key is claimed and written at the floor
        self.assertEqual(set(self.core.claims), {"late/x"})
        self.plug.wwait = True
        self.core.set("late/x", 50, "test")
        self.now[0] = 32.0
        self.core.tick()
        self.assertEqual(self.core.status()["plugins"]["late"]["state"], "running")  # no fault
        self.plug.wwait = False
        self.now[0] = 36.0
        self.core.tick()
        self.assertEqual(self.plug.writes[-1], 10)  # still within the 5 s backoff after the wait at 32 s: not written again
        self.now[0] = 37.0
        self.core.tick()
        self.assertEqual(self.plug.writes[-1], 50)  # retried once the backoff passed and the remote answers
        self.plug.wwait = True
        cfg = json.loads(open(self.path).read())
        cfg["manage"] = []
        put(self.path, json.dumps(cfg, indent=1))
        self.now[0] = 38.0
        self.core.tick()
        self.assertEqual(set(self.core.claims), {"late/x"})  # the release waits; the claim stays
        self.assertEqual(self.core.status()["plugins"]["late"]["state"], "running")
        self.plug.wwait = False
        self.now[0] = 39.0
        self.core.tick()
        self.assertEqual(set(self.core.claims), {"late/x"})  # the release waits 5 s after the refusal at 38 s
        self.now[0] = 43.0
        self.core.tick()
        self.assertEqual(self.core.claims, {})

    def test_a_table_with_no_managed_key_missing_is_never_reread(self):
        cfg = json.loads(open(self.path).read())
        cfg["manage"] = []
        put(self.path, json.dumps(cfg, indent=1))
        calls = self.plug.calls
        for t in (0.0, 31.0, 62.0, 93.0):
            self.now[0] = t
            self.core.tick()
        self.assertEqual(self.plug.calls - calls, 1)  # only the config apply re-reads it; an empty table alone does not

    def test_tick_s_above_five_seconds_is_refused_naming_the_cap(self):
        path = os.path.join(self.tmp, "cap.json")
        put(path, json.dumps({"tick_s": 6}))
        with self.assertRaisesRegex(config_mod.ConfigError, "5 s cap"):
            config_mod.load(path)
        put(path, json.dumps({"tick_s": 5}))
        self.assertEqual(config_mod.load(path)["tick_s"], 5)

    def test_service_unit_waits_for_the_nvidia_and_module_units(self):
        unit = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "packaging", "boardctl.service")
        with open(unit) as handle:
            lines = handle.read().splitlines()
        for want in ("After=nvidia-persistenced.service systemd-modules-load.service",
                     "Wants=nvidia-persistenced.service", "Restart=on-failure", "RestartSec=5"):
            self.assertIn(want, lines)


FLAKY_SPEC = {"name": "flaky"}
FLAKY_BODY = '''
class Flaky(Plugin):
    """Its reads raise while fail_reads is positive; otherwise it reads a temp and has one key."""
    default_enabled = True

    def __init__(self):
        self.name = SPEC["name"]
        self.calls = 0
        self.fail_reads = 0
        self.temp = 40

    def actuators(self):
        return [Actuator("x", "pct", 0, 100, "full")]

    def read(self):
        self.calls += 1
        if self.fail_reads > 0:
            self.fail_reads -= 1
            raise RuntimeError("transient read failure")
        return {"temp": self.temp}

    def floor(self, aid, readings):
        return 10 if readings.get(self.name + "/temp") is not None else None

    def claim(self, aid):
        pass

    def write(self, aid, value):
        pass

    def release(self, aid):
        pass


PLUGIN = Flaky()
'''


class FaultRetryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="retry")  # short path: AF_UNIX sockets have a length cap
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.pdir = os.path.join(self.tmp, "plugins")
        folder = os.path.join(self.pdir, "flaky")
        os.makedirs(folder)
        put(os.path.join(folder, "__init__.py"), HEADER + "SPEC = " + repr(FLAKY_SPEC) + "\n" + FLAKY_BODY)
        self.journal = os.path.join(self.tmp, "journal.jsonl")
        self.doc = {"plugins_dir": self.pdir, "journal": self.journal, "socket": os.path.join(self.tmp, "b.sock"),
                    "tick_s": 0.05, "refresh_s": 5.0, "manage": ["flaky/x"]}
        self.path = os.path.join(self.tmp, "config.json")
        put(self.path, json.dumps(self.doc))
        self.core = Core(self.path)
        self.plug = self.core.plugins["flaky"]
        self.now = [0.0]
        self.core.clock = lambda: self.now[0]

    def status(self):
        return self.core.status()["plugins"]["flaky"]

    def test_transient_read_fault_heals_after_five_seconds(self):
        self.plug.fail_reads = 1
        self.core.tick()
        self.assertEqual((self.status()["state"], self.status()["retry_in_s"]), ("faulted", 5.0))
        self.now[0] = 4.9
        self.core.tick()
        self.assertEqual(self.status()["state"], "faulted")
        self.now[0] = 5.0
        self.core.tick()
        self.assertEqual(self.status()["state"], "running")
        self.assertEqual(set(self.core.claims), {"flaky/x"})
        with open(self.journal) as handle:
            rows = [json.loads(line) for line in handle]
        self.assertEqual(len([r for r in rows if r.get("reason") == "retry after fault"]), 1)

    def test_more_failed_calls_while_faulted_add_no_backoff(self):
        self.plug.fail_reads = 1
        self.core.tick()  # faulted at t=0, retry due at 5 s
        for _ in range(4):  # a frozen release or any other call failing again during the same outage
            self.core._fault("flaky", RuntimeError("still down"))
        self.assertEqual(self.status()["retry_in_s"], 5.0)
        self.now[0] = 5.0
        self.core.tick()
        self.assertEqual(self.status()["state"], "running")

    def test_three_faults_in_a_row_back_off_five_ten_and_twenty_seconds(self):
        self.plug.fail_reads = 3
        retry_in = []
        self.core.tick()  # fault 1 at t=0
        retry_in.append(self.status()["retry_in_s"])
        self.now[0] = 5.0
        self.core.tick()  # the retry at 5 s faults again
        retry_in.append(self.status()["retry_in_s"])
        self.now[0] = 15.0
        self.core.tick()  # the retry at 15 s faults a third time
        retry_in.append(self.status()["retry_in_s"])
        self.assertEqual(retry_in, [5.0, 10.0, 20.0])
        self.now[0] = 35.0
        self.core.tick()  # the reads have healed
        self.assertEqual(self.status()["state"], "running")

    def test_clean_tick_resets_the_backoff(self):
        self.plug.fail_reads = 1
        self.core.tick()  # fault at 0, retry at 5
        self.now[0] = 5.0
        self.core.tick()  # heals, and that tick is clean
        self.plug.fail_reads = 1
        self.now[0] = 6.0
        self.core.tick()  # a fresh fault backs off 5 s again, not 10
        self.assertEqual(self.status()["retry_in_s"], 5.0)

    def test_backoff_doubles_and_is_capped_at_300_seconds(self):
        self.assertEqual([Core._backoff(s) for s in (1, 2, 3, 4)], [5.0, 10.0, 20.0, 40.0])
        self.assertEqual(Core._backoff(10), 300.0)

    def test_switched_off_plugin_is_never_retried(self):
        self.plug.fail_reads = 1
        self.core.tick()
        self.core.plugin_enable("flaky", False, "test")
        calls = self.plug.calls
        self.now[0] = 100.0
        self.core.tick()
        self.assertEqual(self.status()["state"], "off")
        self.assertEqual(self.plug.calls, calls)
        self.doc["plugins"] = {"flaky": {"enabled": False}}  # and by config, from a fresh fault
        put(self.path, json.dumps(self.doc))
        self.core.plugin_enable("flaky", True, "test")
        self.plug.fail_reads = 1
        self.core.tick()
        put(self.path, json.dumps(self.doc))
        self.now[0] = 200.0
        self.core.tick()
        self.assertEqual(self.status()["state"], "off")
        self.assertEqual(self.status()["retry_in_s"], None)

    def test_budget_group_is_claimed_again_after_its_plugin_heals(self):
        btmp = tempfile.mkdtemp(prefix="budretry")  # its own plugins dir: this one holds the flaky plugin
        self.addCleanup(shutil.rmtree, btmp, True)
        rig = BudgetRig(btmp)
        now = [100.0]
        rig.core.clock = lambda: now[0]
        rig.core.tick()
        self.assertEqual(set(rig.core.claims), set(MANAGE))
        nvml = rig.core.plugins["nvml-gpu"]
        nvml.faults.add("read")
        rig.core.tick()
        self.assertEqual(rig.core.claims, {})
        self.assertEqual(rig.core.status()["plugins"]["nvml-gpu"]["state"], "faulted")
        nvml.faults.discard("read")
        now[0] = 105.0
        rig.core.tick()
        self.assertEqual(set(rig.core.claims), set(MANAGE))
        self.assertEqual(rig.core.status()["budget"]["state"], "enforcing")
        self.assertEqual(rig.violations, [])


class FakeStore:
    """The vault entry in memory: the methods of config.VaultStore the core uses (not read_text), a version for the signature, and every write."""

    def __init__(self):
        self.doc = None
        self.version = 1
        self.writes = []

    def data_path(self):
        return None  # no data file: the core checks the entry in full every tick

    def signature(self):
        return None if self.doc is None else ("fake", self.version)

    def read(self):
        return None if self.doc is None else copy.deepcopy(self.doc)

    def write(self, doc):
        secret = config_mod.secret_names(doc)
        if secret:
            raise config_mod.ConfigError("key(s) named like a secret: " + ", ".join(secret))
        self.writes.append(copy.deepcopy(doc))
        self.doc = copy.deepcopy(doc)
        self.version += 1

    def edit(self, doc):
        """An operator edit made in the vault, behind the daemon's back."""
        self.doc = copy.deepcopy(doc)
        self.version += 1


class FileStore(FakeStore):
    """A FakeStore whose entry is also a file: the stat gate watches that file, each write rewrites it, and the calls
    to signature and read are counted. named=False: the store names no data file."""

    def __init__(self, path, named=True):
        super().__init__()
        self.path, self.named = path, named
        self.signs = self.reads = 0
        self._flush()

    def _flush(self, stamp=None):
        with open(self.path, "w") as handle:
            handle.write(json.dumps(self.doc, sort_keys=True))
        if stamp is not None:
            os.utime(self.path, ns=(stamp, stamp))

    def data_path(self):
        return self.path if self.named else None

    def signature(self):
        self.signs += 1
        return super().signature()

    def read(self):
        self.reads += 1
        return super().read()

    def write(self, doc):
        super().write(doc)
        self._flush()

    def edit(self, doc, stamp=None):
        super().edit(doc)
        self._flush(stamp)


def journal_rows(path, event):
    if not os.path.exists(path):
        return []
    with open(path) as handle:
        rows = [json.loads(line) for line in handle]
    return [r for r in rows if r["event"] == event]


class VaultConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="boardctl-vault-")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_a_path_is_file_backed_and_no_path_is_the_vault_entry(self):
        rig = Rig(self.tmp)
        self.assertIsNone(rig.core.store)  # a path given: the file is the config, as before
        seeded = FakeStore()  # never the defaults: those name the live journal, socket and plugins under /var and /run
        seeded.doc = {"plugins_dir": os.path.join(self.tmp, "noplugins"), "journal": os.path.join(self.tmp, "j.jsonl"),
                      "socket": os.path.join(self.tmp, "v.sock")}
        with mock.patch.object(config_mod, "VaultStore", lambda *a, **k: seeded), \
                mock.patch.object(config_mod, "DEFAULT_PATH", os.path.join(self.tmp, "absent.json")):
            self.assertIs(Core().store, seeded)

    def test_config_put_checks_the_signature_and_the_document(self):
        store = FakeStore()
        rig = Rig(self.tmp, store=store)
        seen = store.signature()
        store.edit(dict(store.doc, tick_s=0.3))  # the entry moves on after the client read it
        with self.assertRaisesRegex(Refused, "changed since it was read"):
            rig.core.config_put(dict(store.doc), list(seen), "test")  # JSON gives a list
        with self.assertRaisesRegex(Refused, "tick_s"):
            rig.core.config_put(dict(store.doc, tick_s=9), list(store.signature()), "test")
        self.assertEqual(rig.core.cfg["tick_s"], 0.05)  # neither refused write changed the config
        rig.core.config_put(dict(store.doc, tick_s=0.4), list(store.signature()), "test")
        self.assertEqual((store.doc["tick_s"], rig.core.cfg["tick_s"]), (0.4, 0.4))

    def test_config_put_without_a_vault_entry_is_refused(self):
        rig = Rig(self.tmp)
        with self.assertRaisesRegex(Refused, "not the vault entry"):
            rig.core.config_put({"tick_s": 0.2}, None, "test")

    def test_an_unreadable_vault_keeps_the_last_good_config(self):
        store = FakeStore()
        rig = Rig(self.tmp, store=store)

        def unreadable():
            raise config_mod.ConfigError("cannot read the boardctl-config vault entry: OSError")
        store.signature = unreadable
        advance_vault_check(rig.core)  # no data file: due its full check once vault_check_s has passed on the clock
        rig.core._reload()
        self.assertIn("cannot read", rig.core.config_error)
        self.assertEqual(rig.core.cfg["tick_s"], 0.05)

    def test_reload_on_vault_change(self):
        store = FakeStore()
        rig = Rig(self.tmp, store=store)
        store.edit(dict(store.doc, tick_s=0.2))
        advance_vault_check(rig.core)  # no data file: due its full check once vault_check_s has passed on the clock
        rig.core._reload()
        self.assertEqual(rig.core.cfg["tick_s"], 0.2)
        self.assertIsNone(rig.core.config_error)

    def test_invalid_entry_is_kept_out(self):
        store = FakeStore()
        rig = Rig(self.tmp, store=store)
        store.edit(dict(store.doc, tick_s=9))
        advance_vault_check(rig.core)  # no data file: due its full check once vault_check_s has passed on the clock
        rig.core._reload()
        self.assertIn("tick_s", rig.core.config_error)
        self.assertEqual(rig.core.cfg["tick_s"], 0.05)  # the last good config stays
        reasons = [r["reason"] for r in journal_rows(rig.doc["journal"], "config")]
        self.assertTrue(any("kept previous config" in reason for reason in reasons))

    def test_one_time_import_renames_the_file(self):
        pdir = os.path.join(self.tmp, "plugins")
        os.makedirs(pdir)
        path = os.path.join(self.tmp, "config.json")
        doc = {"tick_s": 0.3, "plugins_dir": pdir, "journal": os.path.join(self.tmp, "journal.jsonl"),
               "socket": os.path.join(self.tmp, "b.sock")}
        with open(path, "w") as handle:
            json.dump(doc, handle)
        store = FakeStore()
        core = Core(path, root=self.tmp, store=store)
        self.assertEqual(store.writes, [doc])
        self.assertFalse(os.path.exists(path))
        renamed = [n for n in os.listdir(self.tmp) if n.startswith("config.json.imported-")]
        self.assertEqual(len(renamed), 1)
        self.assertEqual(core.cfg["tick_s"], 0.3)
        self.assertTrue(any("imported" in r["reason"] for r in journal_rows(doc["journal"], "config")))
        Core(path, root=self.tmp, store=store)  # a second start imports nothing
        self.assertEqual(len(store.writes), 1)

    def test_set_and_clear_persist_across_a_new_core(self):
        store = FakeStore()
        rig = Rig(self.tmp, store=store, manage=["fan/pwm2"])
        rig.core.tick()
        rig.core.set("fan/pwm2", 60, "test")
        self.assertEqual(store.doc["targets"], {"fan/pwm2": 60})
        self.assertEqual(Core(rig.path, store=store).cfg["targets"], {"fan/pwm2": 60})
        rig.core.clear("fan/pwm2", "test")
        self.assertNotIn("fan/pwm2", store.doc["targets"])
        self.assertEqual(Core(rig.path, store=store).cfg["targets"], {})

    def test_budget_override_lives_in_overrides_and_holds_across_restart(self):
        store = FakeStore()
        rig = BudgetRig(self.tmp, store=store)
        rig.core.tick()
        rig.core.set(B, 95, "test")
        self.assertEqual(store.doc["overrides"], {B: 95})
        self.assertNotIn(B, store.doc.get("targets", {}))
        rig.restart()
        self.assertEqual(rig.core.overrides[B][0], 95)
        rig.core.clear(B, "test")
        self.assertEqual(store.doc["overrides"], {})
        self.assertEqual(rig.violations, [])


class JournalRotationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="boardctl-rotate-")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_the_journal_rotates_at_the_cap_and_keeps_one_older_file(self):
        rig = Rig(self.tmp, journal_max_bytes=200)
        journal = rig.doc["journal"]
        for n in range(20):
            rig.core._journal("probe", n=n, pad="x" * 40)
        self.assertIsNone(rig.core.journal_error)
        self.assertGreaterEqual(os.path.getsize(journal + ".1"), 200)
        self.assertTrue(os.path.exists(journal))
        self.assertEqual(sorted(name for name in os.listdir(self.tmp) if name.startswith("journal")),
                         ["journal.jsonl", "journal.jsonl.1"])

    def test_a_failed_rotation_is_journaled_and_the_append_still_happens(self):
        rig = Rig(self.tmp)
        journal = rig.doc["journal"]
        os.mkdir(journal + ".1")  # the rotation would replace a file with a directory: os.replace refuses
        rig.core.cfg["journal_max_bytes"] = 50  # the journal written at boot is already past this cap
        rig.core._journal("probe", n=2, pad="x" * 60)
        self.assertIn("rotation failed", rig.core.journal_error)
        with open(journal) as handle:
            self.assertEqual(json.loads(handle.readlines()[-1])["n"], 2)  # the append was still tried
        os.rmdir(journal + ".1")
        rig.core._journal("probe", n=3)  # the next rotation works, and the error clears
        self.assertIsNone(rig.core.journal_error)

    def test_a_set_after_the_store_entry_changed_keeps_the_edit_and_the_new_target(self):
        store = FakeStore()
        rig = Rig(self.tmp, store=store, manage=["fan/pwm2"])
        rig.core.tick()
        store.edit(dict(store.doc, refresh_s=9.0))  # an operator edit made in the vault behind the daemon's back
        rig.core.set("fan/pwm2", 60, "test")
        self.assertEqual(store.writes[-1]["refresh_s"], 9.0)
        self.assertEqual(store.writes[-1]["targets"], {"fan/pwm2": 60})

    def test_a_clear_after_the_store_entry_changed_keeps_the_edit(self):
        store = FakeStore()
        rig = Rig(self.tmp, store=store, manage=["fan/pwm2"])
        rig.core.tick()
        rig.core.set("fan/pwm2", 60, "test")
        store.edit(dict(store.doc, refresh_s=9.0))
        rig.core.clear("fan/pwm2", "test")
        self.assertEqual(store.writes[-1]["refresh_s"], 9.0)
        self.assertNotIn("fan/pwm2", store.writes[-1]["targets"])

    def test_a_changed_entry_that_fails_its_check_keeps_the_set_in_memory_and_writes_nothing(self):
        store = FakeStore()
        rig = Rig(self.tmp, store=store, manage=["fan/pwm2"])
        rig.core.tick()
        writes = len(store.writes)
        store.edit(dict(store.doc, tick_s=-1))
        reason = rig.core.set("fan/pwm2", 60, "test")  # the set's own check finds Check-fail: the state table says not saved
        self.assertIn("not saved", reason)
        self.assertEqual(len(store.writes), writes)
        self.assertEqual(store.doc["tick_s"], -1)  # the operator's edit is intact
        self.assertEqual(rig.core.unsaved, {"fan/pwm2"})

    def test_a_matching_signature_writes_as_before(self):
        store = FakeStore()
        rig = Rig(self.tmp, store=store, manage=["fan/pwm2"])
        rig.core.tick()
        writes = len(store.writes)
        rig.core.set("fan/pwm2", 60, "test")
        self.assertEqual(len(store.writes), writes + 1)
        self.assertEqual(store.writes[-1]["targets"], {"fan/pwm2": 60})


class PacketBudgetCardMinTests(unittest.TestCase):
    def test_pl1_card_minimum_105_through_the_core_keeps_the_budget(self):
        tmp = tempfile.mkdtemp(prefix="bk")
        self.addCleanup(shutil.rmtree, tmp, True)
        nvml = dict(NVML_SPEC, hw={"blackwell_power_limit_w": 70, "ada_power_limit_w": 70})
        cpu = dict(CPU_SPEC, hw={"pl1_w": 90, "pl2_w": 110})
        rig = BudgetRig(tmp, nvml=nvml, cpu=cpu, b=None, a=None, refresh_s=0.0)
        rig.core.tick()  # the group is claimed at 70, 70, PL1 90, PL2 110
        set_card_min(rig, P1, 105)  # PL1's card minimum rises to 105 W: the card forces PL1 up, PL2 follows
        rig.write(budget_w=235)
        rig.core.tick()
        self.assertEqual(rig.core.status()["budget"]["state"], "enforcing")
        self.assertEqual(rig.watts(), {B: 65, A: 65, P1: 105, P2: 105})  # B and A give up the rest
        self.assertEqual(rig.violations, [])

    def test_pl1_release_raises_pl2_first_so_the_increase_is_judged_with_it(self):
        tmp = tempfile.mkdtemp(prefix="bq")
        self.addCleanup(shutil.rmtree, tmp, True)
        nvml = dict(NVML_SPEC, hw={"blackwell_power_limit_w": 70, "ada_power_limit_w": 70})
        cpu = dict(CPU_SPEC, hw={"pl1_w": 100, "pl2_w": 100})
        rig = BudgetRig(tmp, nvml=nvml, cpu=cpu, b=None, a=None, refresh_s=0.0)
        rig.core.tick()  # the priors taken at claim: PL1 100 W, PL2 100 W
        rig.external(P2, 90)  # the hardware moved under both priors, with no call
        rig.external(P1, 90)
        rig.write(manage=[])  # releases the group: PL1's prior 100 W is above PL2's reading, so PL2 is judged raised first
        rig.core.tick()
        self.assertEqual(rig.core.claims, {})
        self.assertEqual(rig.watts()[P1], 100)
        self.assertEqual(rig.violations, [])  # the PL2 raise was judged with PL1's release, never 198 W mid-pass
        events = [e for e in json_lines(rig.core.cfg["journal"]) if e.get("event") == "release"]
        self.assertFalse([e for e in events if "held" in e.get("reason", "")])  # judged with PL2 raised: nothing withheld
        self.assertEqual([e["key"] for e in events if e["key"] in (P1, P2)], [P1, P2])  # PL1 goes first, PL2 follows


class BootFallbackTests(unittest.TestCase):
    """A bad or unreadable config at boot: the last good config on disk, else the budget defaults."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="boardctl-boot-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.good = os.path.join(self.tmp, core_mod.LAST_GOOD)
        self.journal = os.path.join(self.tmp, "journal.jsonl")

    def boot(self, store=None, text="{not json"):
        """A Core at boot over the fake budget plugins with the config file (or the vault) unreadable."""
        pdir = os.path.join(self.tmp, "plugins")
        install_budget(pdir, NVML_SPEC)
        install_budget(pdir, CPU_SPEC)
        put_conf(self.tmp, "rtx-power.conf", 80)
        put_conf(self.tmp, "rtx-power-ada.conf", 80)
        self.path = os.path.join(self.tmp, "config.json")
        if text is not None:  # None: no config file at all
            put(self.path, text)
        over = {"plugins_dir": pdir, "journal": os.path.join(self.tmp, "journal.jsonl"),
                "socket": os.path.join(self.tmp, "b.sock"), "refresh_s": 5.0}
        with mock.patch.dict(config_mod.DEFAULTS, over):
            core = Core(self.path, root=self.tmp, store=store)
        return core

    def assert_group_claimed(self, core):
        core.tick()
        self.assertEqual(sorted(core.claims), sorted(core_mod.GROUP))

    def boot_rows(self):
        return [r for r in journal_rows(self.journal, "config") if r.get("source") == "boot"]

    def test_bad_file_config_boots_from_the_last_good_config(self):
        rig = BudgetRig(self.tmp, tick_s=0.05)  # a good config applied: written as the last good one
        put(rig.path, json.dumps({"tick_s": -1}))
        rig.restart()
        core = rig.core
        self.assertEqual(core.cfg["trips"], {"cpu-power/temp": 90})  # the saved config, not the budget defaults
        self.assertEqual(core.cfg["manage"], list(MANAGE))
        self.assertIsNotNone(core.config_error)
        self.assert_group_claimed(core)
        self.assertEqual(len(self.boot_rows()), 1)
        self.assertIn("last good config", self.boot_rows()[0]["reason"])

    def test_a_file_read_that_fails_once_is_retried_on_the_next_tick(self):
        rig = BudgetRig(self.tmp, tick_s=0.05)
        put(rig.path, json.dumps(dict(rig.doc, tick_s=0.3)))  # a good edit: the stat moves
        real, calls = config_mod.load, []

        def flaky(path):
            calls.append(path)
            if len(calls) == 1:  # a read that failed: load raises it from the OSError, as it does for a real read
                raise config_mod.ConfigError("cannot read config.json: EIO") from OSError(5, "EIO")
            return real(path)
        with mock.patch.object(config_mod, "load", flaky):
            rig.core.tick()
            self.assertIsNotNone(rig.core.config_error)
            rig.core.tick()  # the same stat: read again, and it loads
        self.assertEqual(rig.core.cfg["tick_s"], 0.3)
        self.assertIsNone(rig.core.config_error)

    def test_bad_file_config_without_a_last_good_file_boots_from_the_budget_defaults(self):
        core = self.boot()
        self.assertFalse(os.path.exists(self.good))
        self.assertEqual(core.cfg["manage"], list(core_mod.GROUP))
        self.assertEqual(core.cfg["plugins"], {"nvml-gpu": {"enabled": True}, "cpu-power": {"enabled": True}})
        self.assertIsNotNone(core.config_error)
        self.assert_group_claimed(core)
        self.assertEqual(len(self.boot_rows()), 1)
        self.assertIn("budget defaults", self.boot_rows()[0]["reason"])
        core.tick()
        self.assertEqual(len(self.boot_rows()), 1)  # journaled once
        self.assertFalse(os.path.exists(self.good))  # the fallback is never saved as a good config

    def test_unreadable_vault_at_boot_starts_from_the_budget_defaults(self):
        class Broken(FakeStore):
            def signature(self):
                raise config_mod.ConfigError("vault unreadable")
        core = self.boot(store=Broken())
        self.assertEqual(core.cfg["manage"], list(core_mod.GROUP))
        self.assertEqual(core.config_error, "vault unreadable")
        self.assert_group_claimed(core)
        self.assertEqual(core.config_error, "vault unreadable")  # still reported after the retry tick
        self.assertEqual(len(self.boot_rows()), 1)

    def test_absent_file_config_at_boot_starts_from_the_budget_defaults(self):
        core = self.boot(text=None)
        self.assertEqual(core.cfg["manage"], list(core_mod.GROUP))
        self.assertIsNone(core.config_error)
        self.assert_group_claimed(core)
        self.assertEqual(len(self.boot_rows()), 1)
        self.assertIn("budget defaults", self.boot_rows()[0]["reason"])
        self.assertFalse(os.path.exists(self.good))

    def test_absent_vault_entry_at_boot_starts_from_the_budget_defaults(self):
        store = FakeStore()  # no entry: signature and read both say absent
        core = self.boot(store=store, text=None)
        self.assertEqual(core.cfg["manage"], list(core_mod.GROUP))
        self.assert_group_claimed(core)
        self.assertEqual(len(self.boot_rows()), 1)
        self.assertIn("budget defaults", self.boot_rows()[0]["reason"])
        # A good entry later replaces the fallback. It names the test's plugins: without that the real ones load.
        store.edit({"tick_s": 0.2, "journal": self.journal, "plugins_dir": os.path.join(self.tmp, "plugins")})
        core.clock = lambda later=time.monotonic() + 1000: later  # past vault_check_s: the entry is read in full
        core.tick()
        self.assertEqual(core.cfg["manage"], [])
        self.assertEqual(len(self.boot_rows()), 1)

    def test_a_persisted_set_or_clear_after_a_fallback_boot_writes_the_fallback_config_plus_that_change(self):
        for label, entry in (("absent entry", None),):  # a bad entry is never written over: see the refusal test below
            with self.subTest(label):
                store = FakeStore()
                if entry is not None:
                    store.edit(entry)
                core = self.boot(store=store, text=None)
                self.assert_group_claimed(core)
                core.set(B, 70, "test")
                written = config_mod.check(store.writes[-1])  # what the next start reloads
                self.assertEqual(written["manage"], list(core_mod.GROUP))
                self.assertEqual(written["plugins"], core.cfg["plugins"])
                self.assertEqual(written["overrides"], {B: 70})
                core.tick()
                self.assertEqual(sorted(core.claims), sorted(core_mod.GROUP))  # the guard stays on in memory too
                core.clear(B, "test")
                cleared = config_mod.check(store.writes[-1])
                self.assertEqual(cleared["manage"], list(core_mod.GROUP))
                self.assertEqual(cleared["overrides"], {})

    def test_a_set_or_clear_after_a_bad_entry_boot_is_in_memory_only_and_the_entry_is_untouched(self):
        store = FileStore(os.path.join(self.tmp, "vault.json"))
        store.edit({"tick_s": -1})
        with open(store.path, "rb") as handle:
            before = handle.read()
        core = self.boot(store=store, text=None)
        self.assert_group_claimed(core)
        reason = core.set(B, 70, "test")
        self.assertIn("not saved: the boardctl-config vault entry last read as invalid (now: bad value for tick_s)", reason)
        self.assertIn("in memory only until a good entry loads", reason)
        self.assertEqual(core.overrides[B], (70, "test"))  # acts in memory as an accepted set does
        self.assertIsNotNone(core.clear(B, "test"))
        self.assertNotIn(B, core.overrides)
        with open(store.path, "rb") as handle:
            self.assertEqual(handle.read(), before)  # byte for byte
        self.assertEqual(store.writes, [])
        self.assertEqual(core.journal_error, None)
        rows = journal_rows(self.journal, "set") + journal_rows(self.journal, "clear")
        self.assertTrue(any(r.get("reason", "").startswith("not saved: ") for r in rows))
        store.edit({"plugins_dir": os.path.join(self.tmp, "plugins"), "journal": self.journal,
                    "socket": os.path.join(self.tmp, "b.sock"), "manage": list(core_mod.GROUP),
                    "plugins": {"nvml-gpu": {"enabled": True}, "cpu-power": {"enabled": True}}})  # the operator fixes it
        core.clock = lambda later=time.monotonic() + 1000: later
        core.tick()
        core.tick()
        core.set(B, 70, "test")  # writes work again
        self.assertEqual(len(store.writes), 1)

    def test_an_unreadable_vault_for_one_tick_is_not_a_bad_entry(self):
        class Flaky(FakeStore):
            fail = False

            def signature(self):
                if self.fail:
                    self.fail = False
                    raise config_mod.ConfigError("vault locked")
                return super().signature()
        store = Flaky()
        store.edit({"plugins_dir": os.path.join(self.tmp, "plugins"), "journal": self.journal,
                    "socket": os.path.join(self.tmp, "b.sock"), "manage": list(core_mod.GROUP),
                    "plugins": {"nvml-gpu": {"enabled": True}, "cpu-power": {"enabled": True}}})
        core = self.boot(store=store, text=None)
        self.assert_group_claimed(core)
        core.clock = lambda later=time.monotonic() + 1000: later
        store.fail = True
        core.tick()  # one signature call raises
        self.assertEqual(core.config_error, "vault locked")
        core.clock = lambda later=time.monotonic() + 2000: later
        core.tick()  # the next returns the same digest as before
        core.set(B, 70, "test")  # the entry was never bad: the write is stored
        self.assertEqual(len(store.writes), 1)

    def test_an_invalid_entry_stays_not_saved_after_a_tick_with_an_unchanged_signature(self):
        store = FakeStore()
        store.edit({"tick_s": -1})
        core = self.boot(store=store, text=None)
        core.clock = lambda later=time.monotonic() + 1000: later
        core.tick()
        core.tick()
        self.assertIn("not saved", core.set(B, 70, "test"))
        self.assertEqual(store.writes, [])

    def good_entry(self):
        return {"plugins_dir": os.path.join(self.tmp, "plugins"), "journal": self.journal,
                "socket": os.path.join(self.tmp, "b.sock"), "manage": list(core_mod.GROUP),
                "plugins": {"nvml-gpu": {"enabled": True}, "cpu-power": {"enabled": True}}}

    def test_a_store_never_read_in_this_run_refuses_a_persisted_write(self):
        class Down(FakeStore):
            down = True

            def signature(self):
                if self.down:
                    raise config_mod.ConfigError("vault unreadable")
                return super().signature()
        store = Down()
        core = self.boot(store=store, text=None)
        self.assert_group_claimed(core)
        with self.assertRaisesRegex(Refused, "not been read"):
            core.set(B, 70, "test")
        self.assertEqual(store.writes, [])
        store.edit(self.good_entry())
        store.down = False
        core.clock = lambda later=time.monotonic() + 1000: later
        core.tick()
        core.tick()
        core.set(B, 70, "test")  # after one good read the ordinary rules apply
        self.assertEqual(len(store.writes), 1)

    def test_a_good_entry_written_through_the_daemon_ends_the_never_read_refusal(self):
        class Down(FakeStore):
            down = True

            def signature(self):
                if self.down:
                    raise config_mod.ConfigError("vault unreadable")
                return super().signature()
        store = Down()
        core = self.boot(store=store, text=None)
        self.assert_group_claimed(core)
        with self.assertRaisesRegex(Refused, "not been read"):
            core.set(B, 70, "test")
        store.down = False  # the vault is back; the operator writes a good entry through the daemon
        core.config_put(self.good_entry(), store.signature(), "test")
        core.tick()
        core.set(B, 70, "test")
        self.assertEqual(len(store.writes), 2)

    def test_a_read_that_fails_once_after_a_good_signature_is_retried(self):
        class Flaky(FakeStore):
            fail = 1

            def read(self):
                if self.fail:
                    self.fail -= 1
                    raise config_mod.ConfigError("vault lock wait expired")
                return super().read()
        store = Flaky()
        store.edit(self.good_entry())
        core = self.boot(store=store, text=None)  # the read fails once at boot; the signature is unchanged after
        self.assert_group_claimed(core)
        core.clock = lambda later=time.monotonic() + 1000: later
        core.tick()
        self.assertIsNone(core.config_error)  # the same entry, read again, loads
        core.set(B, 70, "test")  # and no invalid-entry refusal is left behind
        self.assertEqual(len(store.writes), 1)

    def test_an_entry_that_is_not_json_is_refused_as_invalid_not_as_unread(self):
        class NotJson(FakeStore):
            def read(self):
                raise config_mod.ConfigError("the entry is not JSON") from ValueError("not JSON")  # as VaultStore.read raises it
        store = NotJson()
        store.edit({})  # the entry exists, so the signature reads it
        core = self.boot(store=store, text=None)
        self.assert_group_claimed(core)
        reason = core.set(B, 70, "test")
        self.assertIn("last read as invalid (now: the entry is not JSON)", reason)
        self.assertNotIn("not been read", reason)
        self.assertEqual(store.writes, [])

    def test_a_fix_written_through_the_daemon_ends_the_not_saved_state(self):
        store = FakeStore()
        store.edit({"tick_s": -1})
        core = self.boot(store=store, text=None)
        self.assert_group_claimed(core)
        self.assertIn("not saved", core.set(B, 70, "test"))
        self.assertEqual(store.writes, [])
        core.config_put(self.good_entry(), store.signature(), "test")  # the operator's fix, as the daemon takes it
        core.tick()
        core.set(B, 70, "test")
        self.assertEqual(len(store.writes), 2)

    def test_a_fallback_boot_adopts_the_last_good_configs_overrides(self):
        pdir = os.path.join(self.tmp, "plugins")
        good = {"plugins_dir": pdir, "journal": self.journal, "socket": os.path.join(self.tmp, "b.sock"),
                "manage": list(core_mod.GROUP), "plugins": {"nvml-gpu": {"enabled": True}, "cpu-power": {"enabled": True}},
                "overrides": {B: 70}}
        os.makedirs(os.path.dirname(self.good))
        put(self.good, json.dumps(config_mod.check(good)))
        store = FakeStore()
        store.edit({"tick_s": -1})  # a bad entry at boot: the last good config is what is in force
        core = self.boot(store=store, text=None)
        self.assertIn("last good config", self.boot_rows()[0]["reason"])
        self.assertEqual(core.overrides[B], (70, "vault"))  # in force at once, as a good load adopts it
        core.tick()
        self.assertEqual(core.plugins["nvml-gpu"].hw["blackwell_power_limit_w"], 70)

    def test_a_vault_entry_that_goes_absent_mid_run_keeps_the_config_in_force(self):
        store = FakeStore()
        store.edit({"manage": list(core_mod.GROUP), "trips": {"cpu-power/temp": 90}})
        core = self.boot(store=store, text=None)
        self.assertEqual(core.cfg["trips"], {"cpu-power/temp": 90})
        store.doc = None  # the entry is deleted while the daemon runs
        core.clock = lambda later=time.monotonic() + 1000: later  # past vault_check_s: the entry is read in full
        core.tick()
        self.assertEqual(core.cfg["manage"], list(core_mod.GROUP))  # the budget guard stays on
        self.assertEqual(core.cfg["trips"], {"cpu-power/temp": 90})
        self.assertIn("absent", core.config_error)
        self.assert_group_claimed(core)

    def test_absent_config_at_boot_prefers_a_valid_last_good_file(self):
        rig = BudgetRig(self.tmp)
        os.remove(rig.path)
        rig.restart()
        self.assertEqual(rig.core.cfg["trips"], {"cpu-power/temp": 90})
        self.assertIn("last good config", self.boot_rows()[0]["reason"])
        self.assert_group_claimed(rig.core)

    def test_corrupt_last_good_file_falls_to_the_budget_defaults(self):
        os.makedirs(os.path.dirname(self.good))
        for text in ("{not json", json.dumps({"tick_s": -1}), "[]"):
            with self.subTest(text=text):
                put(self.good, text)
                core = self.boot()
                self.assertEqual(core.cfg["manage"], list(core_mod.GROUP))
                self.assertEqual(core.cfg["trips"], {})
                self.assert_group_claimed(core)

    def test_a_good_config_is_written_as_the_last_good_one_and_a_bad_one_is_not(self):
        rig = BudgetRig(self.tmp)
        self.assertEqual(os.stat(self.good).st_mode & 0o777, 0o600)
        with open(self.good) as handle:
            saved = handle.read()
        self.assertEqual(json.loads(saved), rig.core.cfg)
        stamp = os.stat(self.good).st_mtime_ns
        rig.write()  # the same config again: read as a change, written only when it differs
        rig.core.tick()
        self.assertEqual(os.stat(self.good).st_mtime_ns, stamp)
        rig.write(tick_s=-1)
        rig.core.tick()
        self.assertIsNotNone(rig.core.config_error)
        with open(self.good) as handle:
            self.assertEqual(handle.read(), saved)
        rig.write(tick_s=0.07)
        rig.core.tick()
        with open(self.good) as handle:
            self.assertEqual(json.load(handle)["tick_s"], 0.07)
        self.assertEqual(os.listdir(os.path.dirname(self.good)), ["last-good-config.json"])

    def test_a_bad_entry_edited_back_to_the_loaded_text_clears_its_failure(self):
        store = FakeStore()
        store.edit(self.good_entry())
        core = self.boot(store=store, text=None)
        self.assert_group_claimed(core)
        loaded, cfg = store.signature(), copy.deepcopy(core.cfg)
        store.edit({"tick_s": -1})
        advance_vault_check(core)
        core.tick()
        self.assertIsNotNone(core.config_error)
        self.assertIn(core._failure, ("check", "read"))  # the bad text is in force as a failed one
        store.doc, store.version = self.good_entry(), loaded[1]  # back to the same text: the same signature
        advance_vault_check(core)
        core.tick()
        self.assertIsNone(core.config_error)  # the failure of the other text is over
        self.assertIsNone(core._failure)
        self.assertEqual(core.cfg, cfg)  # nothing re-applied
        self.assertEqual(store.writes, [])
        core.set(B, 70, "test")  # and a set is saved again
        self.assertEqual(len(store.writes), 1)

    def test_a_bad_file_moved_back_to_the_loaded_stat_clears_its_failure(self):
        rig = BudgetRig(self.tmp, tick_s=0.05)
        with open(rig.path) as handle:
            good_text = handle.read()
        loaded = core_mod._stat_sig(rig.path)
        self.assertEqual(rig.core.sig, loaded)  # the config in force was loaded at this stat
        with open(rig.path, "w") as handle:
            handle.write(json.dumps({"tick_s": -1}))
        rig.core.tick()
        self.assertIsNotNone(rig.core.config_error)
        with open(rig.path, "w") as handle:  # the same bytes back, the same inode, the same mtime: the same stat
            handle.write(good_text)
        os.utime(rig.path, ns=(loaded[0], loaded[0]))
        self.assertEqual(core_mod._stat_sig(rig.path), loaded)
        cfg = copy.deepcopy(rig.core.cfg)
        rig.core.tick()
        self.assertIsNone(rig.core.config_error)  # the failure of the other file is over
        self.assertEqual(rig.core.cfg, cfg)  # nothing re-applied

    def test_a_vault_entry_that_stays_bad_is_not_reread_and_is_journaled_once(self):
        store = FakeStore()
        store.edit(self.good_entry())
        core = self.boot(store=store, text=None)
        self.assert_group_claimed(core)
        journal, before_rows = core.cfg["journal"], None
        cfg = copy.deepcopy(core.cfg)
        reads, real_read = [], store.read
        store.read = lambda: (reads.append(1), real_read())[1]
        before_rows = len(journal_rows(journal, "config"))
        store.edit({"tick_s": -1})
        for step in range(10):
            advance_vault_check(core)
            core.tick()
            if step == 0:  # the bad entry is in force as before: a set is in memory only, a plugin switch too
                self.assertIn("not saved", core.set(B, 70, "test"))
                core.plugin_enable("cpu-power", False, "test", persist=False)
        self.assertEqual(len(reads), 1)  # read once; the same text is not read again on the due checks
        self.assertEqual(len(journal_rows(journal, "config")) - before_rows, 1)
        self.assertEqual(core.cfg["overrides"], {B: 70})  # rule 4: the set is the config in force, and nothing else moves
        self.assertEqual({k: v for k, v in core.cfg.items() if k != "overrides"}, {k: v for k, v in cfg.items() if k != "overrides"})
        self.assertEqual(core.overrides[B], (70, "test"))
        self.assertEqual(core.state["cpu-power"], "off")
        self.assertEqual(store.writes, [])

    def test_vault_bad_texts_with_the_same_reason_are_journaled_once(self):
        store = FakeStore()
        store.edit(self.good_entry())
        core = self.boot(store=store, text=None)
        self.assert_group_claimed(core)
        journal = core.cfg["journal"]
        before_rows = len(journal_rows(journal, "config"))
        store.edit({"tick_s": "x"})
        advance_vault_check(core)
        core.tick()
        store.edit({"tick_s": "y"})  # another bad text, the same reason: the reason did not change
        advance_vault_check(core)
        core.tick()
        self.assertEqual(len(journal_rows(journal, "config")) - before_rows, 1)
        self.assertIn("bad value for tick_s", core.config_error)

    def test_a_file_that_stays_bad_is_not_reloaded_and_is_journaled_once(self):
        rig = BudgetRig(self.tmp, tick_s=0.05)
        journal, cfg = rig.core.cfg["journal"], copy.deepcopy(rig.core.cfg)
        before_rows = len(journal_rows(journal, "config"))
        rig.core.plugin_enable("cpu-power", False, "test")  # an in-memory switch made before the ticks
        put(rig.path, json.dumps({"tick_s": -1}))
        real, loads = config_mod.load, []

        def counting(path):
            loads.append(path)
            return real(path)
        with mock.patch.object(config_mod, "load", counting):
            for _ in range(10):
                rig.core.tick()
        self.assertEqual(len(loads), 1)  # read once, not on every tick
        self.assertEqual(len(journal_rows(journal, "config")) - before_rows, 1)
        self.assertEqual(rig.core.cfg, cfg)
        self.assertEqual(rig.core.state["cpu-power"], "off")

    def test_file_bad_texts_with_the_same_reason_are_journaled_once(self):
        rig = BudgetRig(self.tmp, tick_s=0.05)
        journal = rig.core.cfg["journal"]
        before_rows = len(journal_rows(journal, "config"))
        put(rig.path, json.dumps({"tick_s": "x"}))
        rig.core.tick()
        put(rig.path, json.dumps({"tick_s": "y"}))  # another bad text, the same reason
        rig.core.tick()
        self.assertEqual(len(journal_rows(journal, "config")) - before_rows, 1)
        self.assertIn("bad value for tick_s", rig.core.config_error)


class StoreOverrideTests(unittest.TestCase):
    """A good entry load makes the in-memory overrides exactly the entry's, for every key: a non-budget set or clear made
    while the entry was bad does not outlive the load, and the key is driven to the entry's target."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="boardctl-override-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.pdir = os.path.join(self.tmp, "plugins")
        install(self.pdir, HOLD)
        self.journal = os.path.join(self.tmp, "journal.jsonl")
        self.store = FakeStore()
        self.store.edit(self.entry(30))
        self.core = Core(os.path.join(self.tmp, "config.json"), root=self.tmp, store=self.store)
        self.settle()

    def entry(self, target):
        return {"plugins_dir": self.pdir, "journal": self.journal, "socket": os.path.join(self.tmp, "b.sock"),
                "tick_s": 0.05, "manage": ["hold/hld"], "targets": {"hold/hld": target},
                "plugins": {"hold": {"enabled": True}}}

    def tick(self):
        advance_vault_check(self.core)  # past vault_check_s: the entry is read in full on this tick
        self.core.tick()

    def settle(self, ticks=5):
        for _ in range(ticks):
            self.tick()

    def hw(self):
        return self.core.plugins["hold"].hw["hld"]

    def test_a_non_budget_set_made_while_bad_is_dropped_by_a_good_load(self):
        self.assertEqual(self.hw(), 30)
        self.store.edit({"tick_s": -1})
        self.tick()
        self.assertIn("not saved", self.core.set("hold/hld", 60, "test"))
        self.settle()
        self.assertEqual(self.hw(), 60)  # in memory while the entry is bad
        self.store.edit(self.entry(40))  # a good entry with a different target for the same key
        self.settle()
        self.assertNotIn("hold/hld", self.core.overrides)  # the in-memory set does not outlive the load
        self.assertEqual(self.hw(), 40)  # and the key is driven to the entry's target
        self.assertEqual(self.store.writes, [])

    def test_a_non_budget_clear_made_while_bad_is_followed_by_the_entry_target(self):
        self.assertIsNone(self.core.set("hold/hld", 60, "test"))  # saved while good: the entry holds 60
        self.settle()
        self.assertEqual(self.hw(), 60)
        self.store.edit({"tick_s": -1})
        self.tick()
        self.assertIn("not saved", self.core.clear("hold/hld", "test"))
        self.settle()
        self.assertNotIn("hold/hld", self.core.overrides)
        self.store.edit(self.entry(40))
        self.settle()
        self.assertNotIn("hold/hld", self.core.overrides)
        self.assertEqual(self.hw(), 40)


class PluginPersistTests(unittest.TestCase):
    """A plugin switch is stored in plugins.<name>.enabled the way a set is stored in targets; persist false is memory only.
    Store mode on the hold plugin; the state table of the build brief, one test per row."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="boardctl-plugin-persist-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.pdir = os.path.join(self.tmp, "plugins")
        install(self.pdir, HOLD)
        self.journal = os.path.join(self.tmp, "journal.jsonl")
        self.path = os.path.join(self.tmp, "config.json")
        self.store = FakeStore()
        self.store.edit(self.entry(None))
        self.core = Core(self.path, root=self.tmp, store=self.store)
        self.settle()

    def entry(self, plugins):
        return {"plugins_dir": self.pdir, "journal": self.journal, "socket": os.path.join(self.tmp, "b.sock"),
                "tick_s": 0.05, "manage": ["hold/hld"], "targets": {},
                "plugins": {"hold": {"enabled": True}} if plugins is None else plugins}

    def tick(self):
        advance_vault_check(self.core)
        self.core.tick()

    def settle(self, ticks=5):
        for _ in range(ticks):
            self.tick()

    def plugin_rows(self):
        return [r for r in json_lines(self.journal) if r["event"] == "plugin" and r.get("source") == "vault"]

    def test_file_mode_switches_in_memory_and_writes_nothing(self):
        rig = Rig(self.tmp)
        rig.core.tick()
        before = open(rig.path).read()
        self.assertIsNone(rig.core.plugin_enable("gpu", False, "test"))
        self.assertEqual(rig.core.state["gpu"], "off")
        self.assertEqual(open(rig.path).read(), before)

    def test_store_not_yet_read_refuses_and_changes_nothing(self):
        self.core._store_read = False  # white-box: the vault has not been read in this run, the state the refusal guards
        before_state, writes = self.core.state["hold"], len(self.store.writes)
        with self.assertRaisesRegex(Refused, "not been read"):
            self.core.plugin_enable("hold", False, "test")
        self.assertEqual(self.core.state["hold"], before_state)
        self.assertEqual(len(self.store.writes), writes)

    def test_switch_is_stored_keeps_the_entry_fields_and_survives_a_reload(self):
        self.store.edit(self.entry({"hold": {"enabled": True, "paths": {"x": "y"}}, "other": {"enabled": True, "lanes": [1]}}))
        self.settle()
        other, writes = copy.deepcopy(self.store.doc["plugins"]["other"]), len(self.store.writes)
        self.assertIsNone(self.core.plugin_enable("hold", False, "test"))
        self.assertEqual(self.core.state["hold"], "off")
        self.assertEqual(len(self.store.writes), writes + 1)
        self.assertEqual(self.store.doc["plugins"]["hold"], {"enabled": False, "paths": {"x": "y"}})
        self.assertEqual(self.store.doc["plugins"]["other"], other)
        self.assertEqual(self.core.unsaved, set())
        self.assertEqual([(r["name"], r["new"]) for r in self.plugin_rows()], [("hold", False)])
        self.store.edit(dict(self.store.doc, tick_s=0.06))  # a config change decides every switch again from the entry
        self.settle()
        self.assertEqual(self.core.state["hold"], "off")
        self.assertIsNone(self.core.plugin_enable("hold", True, "test"))
        self.assertEqual(self.store.doc["plugins"]["hold"]["enabled"], True)
        self.assertEqual(self.core.state["hold"], "running")

    def test_unreadable_signature_switches_in_memory_and_is_not_saved(self):
        writes = len(self.store.writes)
        with mock.patch.object(self.store, "signature", side_effect=config_mod.ConfigError("vault locked")):
            reason = self.core.plugin_enable("hold", False, "test")
        self.assertIn(f"not saved: the {config_mod.VAULT_ENTRY} vault entry last read as unreadable", reason)
        self.assertIn("in memory only until a good entry loads", reason)
        self.assertEqual(self.core.state["hold"], "off")
        self.assertEqual(self.core.unsaved, {"plugins.hold"})
        self.assertEqual(len(self.store.writes), writes)
        self.assertEqual(self.store.doc["plugins"]["hold"], {"enabled": True})

    def test_invalid_entry_switches_in_memory_and_is_not_saved(self):
        self.store.edit({"tick_s": -1})  # the entry no longer checks: a check-fail state
        self.settle()
        writes = len(self.store.writes)
        reason = self.core.plugin_enable("hold", False, "test")
        self.assertIn("last read as invalid", reason)
        self.assertEqual(self.core.state["hold"], "off")
        self.assertEqual(self.core.unsaved, {"plugins.hold"})
        self.assertEqual(len(self.store.writes), writes)

    def test_refused_store_write_switches_nothing(self):
        before_state = self.core.state["hold"]
        with mock.patch.object(self.store, "write", side_effect=config_mod.ConfigError("disk full")):
            with self.assertRaisesRegex(Refused, "not stored"):
                self.core.plugin_enable("hold", False, "test")
        self.assertEqual(self.core.state["hold"], before_state)
        self.assertEqual(self.store.doc["plugins"]["hold"], {"enabled": True})
        self.assertEqual(self.plugin_rows(), [])

    def test_persist_false_switches_in_memory_only_and_a_reload_reverts_it(self):
        writes, doc = len(self.store.writes), copy.deepcopy(self.store.doc)
        self.assertIsNone(self.core.plugin_enable("hold", False, "test", persist=False))
        self.assertEqual(self.core.state["hold"], "off")
        self.assertEqual(len(self.store.writes), writes)
        self.assertEqual(self.store.doc, doc)
        self.store.edit(dict(self.store.doc, tick_s=0.06))  # today's behavior: the entry decides the switch again
        self.settle()
        self.assertEqual(self.core.state["hold"], "running")

    def test_api_plugin_persist_options(self):
        server = api_mod.serve(self.core, may_write=lambda uid, gid: True)
        self.addCleanup(api_mod.close, server)

        def ask(req):
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
                conn.connect(self.core.cfg["socket"])
                conn.sendall((json.dumps(req) + "\n").encode())
                with conn.makefile() as reply:
                    return json.loads(reply.readline())

        writes = len(self.store.writes)
        self.assertTrue(ask({"op": "plugin", "name": "hold", "enabled": False, "persist": False})["ok"])
        self.assertEqual(self.core.state["hold"], "off")
        self.assertEqual(len(self.store.writes), writes)
        bad = ask({"op": "plugin", "name": "hold", "enabled": True, "persist": "no"})
        self.assertFalse(bad["ok"])
        self.assertIn("persist must be true or false", bad["error"])
        self.assertTrue(ask({"op": "plugin", "name": "hold", "enabled": True})["ok"])
        self.assertEqual(self.store.doc["plugins"]["hold"], {"enabled": True})
        self.assertEqual(self.core.state["hold"], "running")
        refused = ask({"op": "config_put", "doc": {}, "expect": [], "persist": False})
        self.assertFalse(refused["ok"])
        self.assertIn("persist is only for set, clear and plugin", refused["error"])


class TransientTests(unittest.TestCase):
    """Rules T1 to T9: a set or clear with persist false is in memory only. Store mode, on the hold actuator hold/hld."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="boardctl-transient-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.pdir = os.path.join(self.tmp, "plugins")
        install(self.pdir, HOLD)
        self.journal = os.path.join(self.tmp, "journal.jsonl")
        self.store = FakeStore()
        self.store.edit(self.entry(None))  # no stored target: a transient set is refused over one (F4)
        self.core = Core(os.path.join(self.tmp, "config.json"), root=self.tmp, store=self.store)
        self.settle()

    def entry(self, target, manage=("hold/hld",)):
        return {"plugins_dir": self.pdir, "journal": self.journal, "socket": os.path.join(self.tmp, "b.sock"),
                "tick_s": 0.05, "manage": list(manage), "targets": {} if target is None else {"hold/hld": target},
                "plugins": {"hold": {"enabled": True}}}

    def tick(self):
        advance_vault_check(self.core)  # past vault_check_s: the entry is read in full on this tick
        self.core.tick()

    def settle(self, ticks=5):
        for _ in range(ticks):
            self.tick()

    def hw(self):
        return self.core.plugins["hold"].hw["hld"]

    def test_t1_transient_set_leaves_the_vault_entry_byte_equal_and_the_actuator_takes_it(self):
        self.assertEqual(self.hw(), 15)  # no stored target: the hold actuator sits at its own reading
        before, writes = copy.deepcopy(self.store.doc), len(self.store.writes)
        self.assertIsNone(self.core.set("hold/hld", 60, "test", persist=False))
        self.assertEqual(self.store.doc, before)
        self.assertEqual(len(self.store.writes), writes)
        self.assertIn("hold/hld", self.core.transient)
        self.settle()
        self.assertEqual(self.hw(), 60)
        self.assertEqual(self.store.doc, before)
        self.assertEqual(len(self.store.writes), writes)

    def test_a_repeated_transient_set_and_an_unchanged_rewrite_are_not_journaled(self):
        def events(kind):
            return [e for e in json_lines(self.journal) if e.get("event") == kind and e.get("key") == "hold/hld"]
        self.core.set("hold/hld", 60, "test", persist=False)
        self.settle()
        sets, writes = len(events("set")), len(events("write"))
        self.assertEqual(sets, 1)
        self.assertGreaterEqual(writes, 1)
        self.assertEqual(self.hw(), 60)
        for _ in range(5):  # the policy re-sends its value every tick
            self.core.set("hold/hld", 60, "test", persist=False)
            self.tick()
        self.assertEqual(len(events("set")), sets)
        self.assertEqual(len(events("write")), writes)
        self.core.set("hold/hld", 70, "test", persist=False)  # a new value is journaled, and so is its write
        self.settle()
        self.assertEqual(len(events("set")), sets + 1)
        self.assertEqual(events("write")[-1]["new"], 70)
        self.assertEqual(self.hw(), 70)

    def test_t2_a_budget_key_is_refused_for_a_transient_set_and_a_transient_clear(self):
        key = core_mod.GROUP[0]
        with self.assertRaisesRegex(Refused, "budget key"):
            self.core.set(key, 50, "test", persist=False)
        with self.assertRaisesRegex(Refused, "budget key"):
            self.core.clear(key, "test", persist=False)
        self.assertEqual(self.core.transient, set())

    def test_t3_a_later_persisted_set_replaces_a_transient_set(self):
        self.core.set("hold/hld", 60, "test", persist=False)
        self.assertIsNone(self.core.set("hold/hld", 50, "test"))
        self.assertNotIn("hold/hld", self.core.transient)
        self.settle()
        self.assertEqual(self.hw(), 50)
        self.assertEqual(self.store.doc["targets"]["hold/hld"], 50)

    def test_t3_a_transient_set_over_a_stored_target_is_refused_and_the_target_stands(self):
        self.store.edit(self.entry(30))
        self.settle()
        stored = copy.deepcopy(self.store.doc)
        with self.assertRaisesRegex(Refused, "stored target"):
            self.core.set("hold/hld", 60, "test", persist=False)
        self.assertNotIn("hold/hld", self.core.overrides)
        self.settle()
        self.assertEqual(self.hw(), 30)
        self.assertEqual(self.store.doc, stored)

    def test_f4_a_transient_set_never_replaces_a_persisted_set_and_the_value_stands(self):
        self.assertIsNone(self.core.set("hold/hld", 50, "test"))
        with self.assertRaisesRegex(Refused, "persisted set"):
            self.core.set("hold/hld", 60, "test", persist=False)
        self.assertEqual(self.core.overrides["hold/hld"], (50, "test"))
        self.assertNotIn("hold/hld", self.core.transient)
        self.settle()
        self.assertEqual(self.hw(), 50)

    def test_t4_a_transient_clear_drops_a_transient_set_and_leaves_the_entry(self):
        self.core.set("hold/hld", 60, "test", persist=False)
        before = copy.deepcopy(self.store.doc)
        self.assertIsNone(self.core.clear("hold/hld", "test", persist=False))
        self.assertNotIn("hold/hld", self.core.overrides)
        self.assertNotIn("hold/hld", self.core.transient)
        self.settle()
        self.assertEqual(self.hw(), 15)
        self.assertEqual(self.store.doc, before)

    def test_t4_a_transient_clear_on_a_key_with_no_transient_set_changes_nothing(self):
        self.assertIsNone(self.core.set("hold/hld", 50, "test"))
        before = copy.deepcopy(self.store.doc)
        self.assertIsNone(self.core.clear("hold/hld", "test", persist=False))
        self.assertEqual(self.core.overrides["hold/hld"], (50, "test"))
        self.assertEqual(self.store.doc, before)

    def test_t4_a_persisted_clear_also_drops_a_transient_set(self):
        self.core.set("hold/hld", 60, "test", persist=False)
        self.assertIsNone(self.core.clear("hold/hld", "test"))
        self.assertNotIn("hold/hld", self.core.overrides)
        self.assertNotIn("hold/hld", self.core.transient)

    def test_t5_a_good_load_keeps_a_transient_set_while_its_key_is_managed(self):
        self.core.set("hold/hld", 60, "test", persist=False)
        self.store.edit(self.entry(40))
        self.settle()
        self.assertIn("hold/hld", self.core.transient)
        self.assertEqual(self.hw(), 60)

    def test_t5_a_load_that_drops_the_key_from_manage_drops_the_transient_set_once(self):
        self.core.set("hold/hld", 60, "test", persist=False)
        self.store.edit(self.entry(40, manage=()))
        self.settle()
        self.assertNotIn("hold/hld", self.core.transient)
        self.assertNotIn("hold/hld", self.core.overrides)
        drops = [r for r in journal_rows(self.journal, "clear") if r["key"] == "hold/hld"]
        self.assertEqual([(r["source"], r["reason"]) for r in drops], [("reload", "key left manage")])

    def test_t6_a_release_drops_the_transient_set_with_its_key(self):
        self.core.set("hold/hld", 60, "test", persist=False)
        self.assertIn("hold/hld", self.core.claims)
        self.core._release("hold/hld", "test", force=True)
        self.assertNotIn("hold/hld", self.core.claims)
        self.assertNotIn("hold/hld", self.core.overrides)
        self.assertNotIn("hold/hld", self.core.transient)

    def test_t6_a_plugin_switched_off_drops_its_transient_set(self):
        self.core.set("hold/hld", 60, "test", persist=False)
        self.core.plugin_enable("hold", False, "test")
        self.assertNotIn("hold/hld", self.core.overrides)
        self.assertNotIn("hold/hld", self.core.transient)

    def test_t7_a_fresh_core_on_the_same_store_starts_with_no_transient_set(self):
        self.core.set("hold/hld", 60, "test", persist=False)
        fresh = Core(os.path.join(self.tmp, "config.json"), root=self.tmp, store=self.store)
        self.assertEqual(fresh.transient, set())
        self.assertNotIn("hold/hld", fresh.overrides)

    def test_t8_a_reason_reaches_the_journal_and_no_reason_leaves_the_entry_unchanged(self):
        self.core.set("hold/hld", 60, "test", persist=False)
        self.core.set("hold/hld", 55, "test", persist=False, client_reason="curve step")
        sets = [r for r in journal_rows(self.journal, "set") if r["key"] == "hold/hld"]
        self.assertNotIn("client_reason", sets[0])
        self.assertEqual(sets[1]["client_reason"], "curve step")
        self.core.plugin_enable("hold", False, "test", client_reason="policy off")
        self.assertEqual(journal_rows(self.journal, "plugin")[-1]["client_reason"], "policy off")

    def test_t9_status_lists_transient_keys_with_value_and_source(self):
        self.assertNotIn("transient", self.core.status())
        self.core.set("hold/hld", 60, "uid 7", persist=False)
        self.assertEqual(self.core.status()["transient"], {"hold/hld": {"value": 60, "source": "uid 7"}})

    def test_api_round_trip_for_a_transient_set_a_transient_clear_and_a_bad_persist(self):
        server = api_mod.serve(self.core, may_write=lambda uid, gid: True)
        self.addCleanup(api_mod.close, server)

        def ask(req):
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
                conn.connect(self.core.cfg["socket"])
                conn.sendall((json.dumps(req) + "\n").encode())
                with conn.makefile() as reply:
                    return json.loads(reply.readline())

        before = copy.deepcopy(self.store.doc)
        self.assertTrue(ask({"op": "set", "key": "hold/hld", "value": 60, "persist": False, "reason": "curve"})["ok"])
        self.assertIn("hold/hld", self.core.transient)
        self.assertEqual(self.store.doc, before)
        self.assertTrue(ask({"op": "clear", "key": "hold/hld", "persist": False})["ok"])
        self.assertNotIn("hold/hld", self.core.transient)
        bad = ask({"op": "set", "key": "hold/hld", "value": 60, "persist": "no"})
        self.assertFalse(bad["ok"])
        self.assertIn("persist must be true or false", bad["error"])
        self.assertNotIn("hold/hld", self.core.transient)
        for req in ({"op": "plugin", "name": "hold", "enabled": True, "persist": "no"},
                    {"op": "config_put", "doc": {}, "expect": [], "reason": "x"}):
            with self.subTest(op=req["op"]):
                self.assertFalse(ask(req)["ok"])


TAKER_SPEC = {"name": "taker"}
TAKER_BODY = '''
from userspace.boardctl.plugin import Refused


class Taker(Plugin):
    """Takes every write, then refuses on the readback while refuse is set."""
    default_enabled = True

    def __init__(self):
        self.name = SPEC["name"]
        self.attempts = {"read": 0}
        self.refuse = True
        self.refuse_release = False
        self.release_error = False
        self.temp = 40
        self.writes = []
        self.releases = []

    def actuators(self):
        return [Actuator("x", "pct", 0, 100, "full"), Actuator("h", "pct", 0, 100, "handback")]

    def read(self):
        self.attempts["read"] += 1
        return {"temp": self.temp}

    def floor(self, aid, readings):
        return 10

    def claim(self, aid):
        pass

    def write(self, aid, value):
        self.writes.append(value)
        if self.refuse:
            raise Refused("readback differs from the value written")

    def release(self, aid):
        self.releases.append(aid)
        if self.release_error:
            raise RuntimeError("the device broke")
        if self.refuse_release:
            raise Refused("the device is busy")


PLUGIN = Taker()
'''


class RefusedBackoffTests(unittest.TestCase):
    """A write the device refuses is not written again every tick: 5 s, doubled per wait in a row, at most 300 s."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="refb")  # short path: AF_UNIX sockets have a length cap
        self.addCleanup(shutil.rmtree, self.tmp, True)
        pdir = os.path.join(self.tmp, "plugins")
        folder = os.path.join(pdir, "taker")
        os.makedirs(folder)
        put(os.path.join(folder, "__init__.py"), HEADER + "SPEC = " + repr(TAKER_SPEC) + "\n" + TAKER_BODY)
        self.journal = os.path.join(self.tmp, "journal.jsonl")
        self.path = os.path.join(self.tmp, "config.json")
        self.doc = {"plugins_dir": pdir, "journal": self.journal, "socket": os.path.join(self.tmp, "b.sock"),
                    "tick_s": 0.05, "refresh_s": 1.0, "manage": ["taker/x"]}
        put(self.path, json.dumps(self.doc))
        self.core = Core(self.path)
        self.plug = self.core.plugins["taker"]
        self.now = [0.0]
        self.core.clock = lambda: self.now[0]

    def manage(self, keys):
        self.doc["manage"] = keys
        put(self.path, json.dumps(self.doc))

    def run_ticks(self, until):
        """One tick a second up to and including time until; the times at which the device was written."""
        tried = []
        while self.now[0] <= until:
            before = len(self.plug.writes)
            self.core.tick()
            if len(self.plug.writes) > before:
                tried.append(self.now[0])
            self.now[0] += 1.0
        return tried

    def test_the_writes_follow_the_backoff_schedule_not_one_per_tick(self):
        tried = self.run_ticks(620)
        self.assertEqual(tried, [0, 5, 15, 35, 75, 155, 315, 615])  # 5 s doubled each wait, the 320 s wait capped at 300 s
        self.assertEqual(self.core.status()["plugins"]["taker"]["state"], "running")  # never a fault
        with open(self.journal) as handle:
            rows = [json.loads(line) for line in handle]
        self.assertEqual(len([r for r in rows if "readback differs" in r.get("reason", "")]), 1)  # journaled once

    def test_a_target_change_writes_at_once_and_restarts_the_backoff(self):
        self.assertEqual(self.run_ticks(5), [0, 5])  # the second wait runs to 15 s
        self.core.set("taker/x", 60, "test")
        self.assertEqual(self.run_ticks(11), [6, 11])  # written at once; its first wait is 5 s, not 10 s

    def test_a_write_that_lands_resets_the_backoff(self):
        self.assertEqual(self.run_ticks(5), [0, 5])
        self.plug.refuse = False
        self.assertEqual(self.run_ticks(15), [15])  # tried again when the second backoff passed, and it landed
        self.plug.refuse = True
        self.assertEqual(self.run_ticks(31), [16, 21, 31])  # a first wait of 5 s again, then 10 s

    def test_a_refused_release_waits_by_the_same_schedule(self):
        self.run_ticks(0)
        self.plug.refuse = False
        self.plug.refuse_release = True
        self.manage([])  # the key is no longer managed: its release is refused each time it is tried
        tried = []
        self.now[0] = 1.0
        while self.now[0] <= 40:
            before = len(self.plug.releases)
            self.core.tick()
            if len(self.plug.releases) > before:
                tried.append(self.now[0])
            self.now[0] += 1.0
        self.assertEqual(tried, [1, 6, 16, 36])
        self.assertEqual(set(self.core.claims), {"taker/x"})  # the claim stays while the release waits
        self.plug.refuse_release = False
        self.now[0] = 100.0
        self.core.tick()
        self.assertEqual(self.core.claims, {})

    def test_a_released_key_claimed_again_starts_clean(self):
        self.assertEqual(self.run_ticks(0), [0])  # refused: the next try is 5 s on
        self.plug.refuse = False
        self.manage([])
        self.core.tick()  # the release lands
        self.assertEqual(self.core.claims, {})
        self.plug.refuse = True
        self.manage(["taker/x"])
        self.now[0] = 2.0
        self.assertEqual(self.run_ticks(2), [2])  # claimed again with the same target: written at once, not at 5 s

    def test_a_plugin_switched_off_and_on_starts_clean(self):
        self.assertEqual(self.run_ticks(0), [0])
        self.plug.refuse_release = True  # the claim stays across the switch
        self.core.plugin_enable("taker", False, "test")
        self.core.plugin_enable("taker", True, "test")
        self.now[0] = 1.0
        self.assertEqual(self.run_ticks(1), [1])  # written at once, not after the 5 s wait

    def test_a_plugin_a_config_reload_turns_off_starts_clean(self):
        self.assertEqual(self.run_ticks(0), [0])
        self.plug.refuse_release = True  # the claim stays across the switch
        self.doc["plugins"] = {"taker": {"enabled": False}}
        put(self.path, json.dumps(self.doc))
        self.core.tick()  # applied: the plugin is off
        self.doc["plugins"] = {"taker": {"enabled": True}}
        put(self.path, json.dumps(self.doc))
        self.now[0] = 2.0
        self.assertEqual(self.run_ticks(2), [2])  # written at once, not after the 5 s wait

    def test_a_plugins_dir_change_starts_clean(self):
        self.assertEqual(self.run_ticks(0), [0])
        self.plug.refuse_release = True  # the claim stays across the change
        other = os.path.join(self.tmp, "plugins2")
        shutil.copytree(self.doc["plugins_dir"], other)
        self.doc["plugins_dir"] = other
        put(self.path, json.dumps(self.doc))
        self.now[0] = 1.0
        self.core.tick()
        self.assertEqual(len(self.core.plugins["taker"].writes), 1)  # the new plugin is written at once, not after the 5 s wait

    def refused_release_within_backoff(self):
        self.run_ticks(0)
        self.plug.refuse = False
        self.plug.refuse_release = True
        self.manage([])
        self.now[0] = 1.0
        self.core.tick()  # the release is refused: the next per-tick try is 5 s on
        self.assertEqual(len(self.plug.releases), 1)

    def test_shutdown_tries_a_release_inside_its_backoff(self):
        self.refused_release_within_backoff()
        self.now[0] = 2.0
        self.core.tick()
        self.assertEqual(len(self.plug.releases), 1)  # the per-tick retry waits
        self.core.shutdown()
        self.assertEqual(len(self.plug.releases), 2)

    def test_a_plugins_dir_change_tries_a_release_inside_its_backoff(self):
        self.refused_release_within_backoff()
        old = self.plug
        other = os.path.join(self.tmp, "plugins2")
        shutil.copytree(self.doc["plugins_dir"], other)
        self.doc["plugins_dir"] = other
        put(self.path, json.dumps(self.doc))
        self.now[0] = 2.0
        self.core.tick()
        self.assertEqual(len(old.releases), 2)

    def test_an_operator_set_ends_the_waits_and_status_shows_them(self):
        self.assertEqual(self.run_ticks(0), [0])
        self.assertEqual(self.core.status()["waits"], {"taker/x": 4.0})  # seconds to the next try, at 1 s
        self.core.set("taker/x", 10, "test")  # the same value as the target in force: it acts now
        self.assertEqual(self.core.status()["waits"], {})
        self.assertEqual(self.run_ticks(1), [1])

    def test_a_trips_safe_fallback_write_never_waits(self):
        self.doc["trips"] = {"taker/temp": 90}
        put(self.path, json.dumps(self.doc))
        self.core.tick()  # the config is applied
        self.core.set("taker/x", 100, "test")  # the target is the key's max, which a trip also asks
        self.now[0] = 1.0
        self.assertEqual(self.run_ticks(1), [1])  # refused: a wait to 6 s
        self.assertIn("taker/x", self.core.status()["waits"])
        self.plug.temp = 95
        self.now[0] = 2.0
        self.assertEqual(self.run_ticks(2), [2])  # tripped: the same value is written at once
        self.assertEqual(self.core.status()["waits"]["taker/x"], 3.0)  # the clock is now 3: the old wait to 6 s stands, never extended

    def test_a_failed_releases_full_speed_write_never_waits(self):
        self.core.tick()
        self.core.set("taker/x", 100, "test")
        self.now[0] = 1.0
        self.assertEqual(self.run_ticks(1), [1])  # refused: a wait to 6 s on 100
        self.plug.release_error = True
        self.manage([])
        before = len(self.plug.writes)
        self.now[0] = 2.0
        self.core.tick()  # the release fails: the key falls back to its max (100) at once, inside the wait
        self.assertEqual(len(self.plug.writes), before + 1)

    def test_a_safe_handback_release_inside_a_release_wait_is_tried_at_once(self):
        self.doc["trips"] = {"taker/temp": 90}
        self.doc["manage"] = ["taker/h"]
        put(self.path, json.dumps(self.doc))
        self.core.tick()
        self.plug.refuse_release = True
        self.manage([])  # not managed: an ordinary release, refused, waits 5 s
        self.now[0] = 1.0
        self.core.tick()
        self.assertEqual(len(self.plug.releases), 1)
        self.doc["trips"] = {"taker/temp": 90}
        self.manage(["taker/h"])
        self.plug.temp = 95
        self.now[0] = 2.0
        self.core.tick()  # tripped: the handback releases the key at once, inside the wait
        self.assertEqual(len(self.plug.releases), 2)
        self.assertEqual(self.core.status()["waits"]["taker/h release"], 4.0)  # refused again, it starts no longer wait

    def test_turning_a_plugin_off_releases_inside_a_release_wait_and_starts_no_wait(self):
        self.refused_release_within_backoff()
        self.core.plugin_enable("taker", False, "test")
        self.assertEqual(len(self.plug.releases), 2)  # tried at once
        self.assertEqual(self.core.status()["waits"], {})  # refused again, it holds no wait

    def test_an_operator_clear_ends_a_release_wait(self):
        self.refused_release_within_backoff()
        self.assertEqual(self.core.status()["waits"]["taker/x release"], 5.0)
        self.core.clear("taker/x", "test")
        self.assertNotIn("taker/x release", self.core.status()["waits"])

    def test_a_budget_key_is_never_delayed(self):
        rig = BudgetRig(os.path.join(self.tmp, "budget"))
        now = [0.0]
        rig.core.clock = lambda: now[0]
        rig.core.tick()
        calls = []

        def refusing(aid, value):
            calls.append(value)
            raise plugin_mod.Refused("busy")
        rig.core.plugins["nvml-gpu"].write = refusing
        rig.external(B, 100)  # drift: the put-back is written every tick
        for _ in range(5):
            now[0] += 1.0
            rig.core.tick()
        self.assertEqual(len(calls), 5)


class ReworkRoundFourTests(unittest.TestCase):
    """Round 4: an unlisted budget key is read like any key, a vault set is confirmed before it writes, and a write
    follows the claim it is made under."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="r4")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_a_budget_lowered_while_a_key_is_unlisted_is_applied_to_the_claimed_keys(self):
        rig = BudgetRig(self.tmp, budget_w=300)
        rig.core.tick()
        rig.core.tick()
        unlist_act(rig, A)  # the card's actuator is gone but it is not reported absent: unreadable
        rig.write(budget_w=260)  # the operator lowers the packet budget while A is unlisted
        for _ in range(3):
            rig.core.tick()
        watts = rig.watts()
        self.assertLessEqual(watts[B] + watts[A] + watts[P2], 260)
        self.assertEqual(rig.violations, [])

    def test_an_unlisted_key_on_a_claimed_group_reads_waiting_not_inactive(self):
        rig = BudgetRig(self.tmp)
        rig.core.tick()
        self.assertEqual(set(rig.core.claims), set(MANAGE))
        unlist_act(rig, A)
        rig.core.tick()
        budget = rig.core.status()["budget"]
        self.assertEqual(budget["state"], "waiting")
        self.assertEqual(budget["reason"], f"waiting: {A} has no actuator and is not reported absent")

    def test_a_set_when_the_entry_signature_cannot_be_read_is_not_saved_and_the_store_is_never_written(self):
        class Busy(FakeStore):
            busy = False

            def signature(self):
                if self.busy:
                    self.busy = False  # the lock wait ends after one try: a later write would have gone through
                    raise config_mod.ConfigError("the vault read did not finish in 0.5 s")
                return super().signature()
        store = Busy()
        rig = BudgetRig(self.tmp, store=store)
        core = rig.core
        core.tick()
        core.tick()
        budget, p2 = core.cfg["budget_w"], core.split[P2]
        store.edit(dict(store.doc, overrides={A: 100}))  # an operator edit lands; its writer still holds the lock
        edited = copy.deepcopy(store.doc)
        writes = len(store.writes)
        store.busy = True
        reason = core.set(B, budget - 100 - p2, "api")  # fits the edited entry's A=100
        self.assertIn("not saved", reason)
        self.assertEqual(len(store.writes), writes)  # the store's write is never called
        self.assertIn(B, core.unsaved)
        self.assertEqual(store.doc, edited)  # the operator's edit is intact
        advance_vault_check(core)
        core.tick()  # the next good signature loads the entry the operator left
        self.assertEqual(core.unsaved, set())
        self.assertEqual(core.doc["overrides"], {A: 100})  # the entry in force is the operator's, not the dropped set
        self.assertEqual(store.doc, edited)

    def test_a_recreated_entry_is_loaded_before_a_set_writes(self):
        store = FakeStore()
        rig = BudgetRig(self.tmp, store=store)
        core = rig.core
        core.tick()
        doc = copy.deepcopy(store.doc)
        store.doc, store.version = None, store.version + 1  # the entry is deleted: the core finds it absent
        advance_vault_check(core)
        core.tick()
        doc["overrides"], doc["budget_w"] = {A: 100}, 250  # the operator re-creates it, not yet read
        store.edit(doc)
        with contextlib.suppress(Refused):
            core.set(B, 70, "api")
        self.assertEqual(store.doc["budget_w"], 250)  # the recreated entry was loaded first: its edit is not overwritten
        self.assertEqual(store.doc["overrides"][A], 100)

    def test_a_key_released_by_a_hand_back_in_the_same_tick_is_not_written(self):
        rig = BudgetRig(self.tmp, inputs={P2: ["cpu-power/temp"]})
        rig.core.tick()
        nv, cpu = rig.core.plugins["nvml-gpu"], rig.core.plugins["cpu-power"]
        nv.refuse.add("release")
        cpu.no_temp = True  # a missing input hands the group back on this tick
        n = len(rig.events())
        rig.core.tick()
        rows = rig.events()[n:]
        released = {r["key"] for r in rows if r["event"] == "release"}
        self.assertTrue(released, "the hand-back must release keys on this tick")
        written_after = [r["key"] for r in rows if r["event"] == "write" and r["key"] in released]
        self.assertEqual(written_after, [])
        self.assertEqual(rig.violations, [])


class ReworkRoundFiveTests(unittest.TestCase):
    """Round 5: an unlisted budget key holds its reading and nothing in its group is raised; a set or clear that cannot
    confirm the entry is unchanged stays in memory; a write whose signature cannot be read stands."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="r5")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_a_raise_is_held_at_the_reading_while_a_key_is_unlisted_and_goes_through_when_it_is_listed_again(self):
        rig = BudgetRig(self.tmp, b=70, a=70)
        core = rig.core
        core.tick()
        core.tick()
        act = unlist_act(rig, B)  # the card is still there but its actuator is gone
        rig.write(budget_w=320, pl2_max_w=120)  # the split now asks PL2 for 120 W, a raise from its 110 W reading
        for _ in range(3):
            core.tick()
        self.assertGreater(core.split[P2], 110)
        self.assertEqual(rig.watts()[P2], 110)  # held at its reading while B has no actuator
        self.assertEqual(rig.violations, [])
        add_act(rig, B, act)
        core.tick()
        core.tick()
        self.assertEqual(rig.watts()[P2], 120)  # the raise goes through once no key is unlisted
        self.assertEqual(rig.violations, [])

    def test_an_unlisted_key_counts_at_its_reading_so_the_writable_keys_come_down_and_none_rises(self):
        rig = BudgetRig(self.tmp)  # B 80, A 80, PL1 90, PL2 110: 270 W of 285 W
        core = rig.core
        core.tick()
        core.tick()
        rig.external(B, 102)  # the card draws more than its split, and boardctl cannot write it
        rig.grace = True
        unlist_act(rig, B)
        before = rig.watts()
        for _ in range(3):
            core.tick()
            rig.grace = False
        after = rig.watts()
        self.assertEqual(after[B], 102)  # counted at its reading, never at its 80 W split share
        self.assertLessEqual(after[B] + after[A] + after[P2], 285)  # the writable keys came down to fit around it
        self.assertTrue(all(after[k] <= before[k] for k in (A, P1, P2)))  # and none rose
        self.assertEqual(rig.violations, [])

    def test_a_release_counts_an_unlisted_key_at_its_last_reading_not_at_what_was_last_written(self):
        rig = BudgetRig(self.tmp, inputs={P2: ["cpu-power/temp"]})
        core = rig.core
        core.tick()
        core.tick()
        nv, cpu = core.plugins["nvml-gpu"], core.plugins["cpu-power"]
        rig.external(B, 120)  # the card draws 120 W; it was written 80 W
        rig.grace = True
        unlist_act(rig, B)
        core.tick()
        rig.grace = False
        self.assertEqual(core._last_read[B], 120)
        read = nv.read
        nv.read = lambda: {k: v for k, v in read().items() if k != "blackwell_power_limit_w"}  # and now it reads nothing
        core.group_prior[B] = 150  # a prior B's own release cannot take back, so the release of A is judged around it
        cpu.no_temp = True  # a missing input hands the group back on this tick
        core.tick()
        self.assertEqual(rig.watts()[A], 75)  # not raised to its prior 80 W: 120 + 80 + 90 W breaks the 285 W budget
        self.assertEqual(rig.violations, [])
        self.assertIn(A, core._held)

    def test_a_recreated_entry_that_fails_its_check_is_not_written_over_and_the_set_stays_in_memory(self):
        store = FakeStore()
        rig = BudgetRig(self.tmp, store=store)
        core = rig.core
        core.tick()
        doc = copy.deepcopy(store.doc)
        store.doc, store.version = None, store.version + 1  # deleted: the core finds it absent
        advance_vault_check(core)
        core.tick()
        self.assertEqual(core._failure, "absent")
        store.edit(dict(doc, tick_s=-1))  # re-created by the operator with a text that fails its check, not yet read
        edited, writes = copy.deepcopy(store.doc), len(store.writes)
        reason = core.set(B, 70, "api")
        self.assertIn("not saved", reason)
        self.assertEqual(len(store.writes), writes)
        self.assertEqual(store.doc, edited)
        self.assertIn(B, core.unsaved)

    def test_a_write_that_stands_whose_signature_cannot_be_read_is_recorded_and_read_again(self):
        class Late(FakeStore):
            fail_after_write = False

            def write(self, doc):
                super().write(doc)
                self.fail_next = self.fail_after_write

            fail_next = False

            def signature(self):
                if self.fail_next:
                    self.fail_next = False
                    raise config_mod.ConfigError("the vault signature timed out after the write")
                return super().signature()
        store = Late()
        rig = BudgetRig(self.tmp, store=store)
        core = rig.core
        core.tick()
        store.fail_after_write = True
        self.assertIsNone(core.set(B, 70, "api"))  # no raw error escapes; the write stands
        self.assertEqual(store.doc["overrides"][B], 70)
        self.assertIn("timed out after the write", core.config_error)
        store.fail_after_write = False
        core.tick()  # the next due check reads the entry again
        self.assertIsNone(core.config_error)
        self.assertEqual(core.overrides[B][0], 70)


class ReworkRoundSevenTests(unittest.TestCase):
    """Round 7: a lowering follows the claim it is made under, a changed entry that cannot be read is never written over,
    an unlisted key that was never read counts at the most it could hold, and a moved card is not absent."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="r7")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_a_key_released_by_a_hand_back_earlier_in_the_tick_is_not_lowered(self):
        rig = BudgetRig(self.tmp, inputs={B: ["cpu-power/temp"]})  # B sorts last: A is planned before B hands the group back
        core = rig.core
        core.tick()
        core.tick()
        put_conf(self.tmp, "rtx-power-ada.conf", 70)  # the split lowers A below its reading
        core.plugins["cpu-power"].no_temp = True  # a missing input hands the group back on this tick
        n = len(rig.events())
        core.tick()
        rows = rig.events()[n:]
        released = {r["key"] for r in rows if r["event"] == "release"}
        self.assertIn(A, released)
        self.assertEqual([r for r in rows if r["event"] == "write" and r["key"] in released], [])
        self.assertEqual(core.state["nvml-gpu"], "running")  # a write to a released key would fault the plugin
        self.assertEqual(rig.violations, [])

    def test_a_set_is_not_saved_when_the_data_file_cannot_be_stat_during_the_forced_reload(self):
        store = FileStore(os.path.join(self.tmp, "vault.json"))
        rig = BudgetRig(self.tmp, store=store)
        core = rig.core
        core.tick()
        store.edit(dict(store.doc, refresh_s=9.0))  # the signature moves
        edited, writes = copy.deepcopy(store.doc), len(store.writes)
        os.remove(store.path)  # and the vault data file cannot be stat'd: the forced reload returns before reading
        reason = core.set(B, 70, "api")
        self.assertIn("not saved", reason)
        self.assertEqual(len(store.writes), writes)  # the store's write is never called
        self.assertEqual(store.doc, edited)  # the changed entry is intact
        self.assertIn(B, core.unsaved)

    def test_an_unlisted_key_never_read_counts_at_the_most_its_actuator_ever_allowed(self):
        nvml = dict(NVML_SPEC, acts=[["blackwell_power_limit_w", "W", 60, 250, "handback", "hold"],
                                     ["ada_power_limit_w", "W", 30, 200, "handback", "hold"]],
                    hw={"blackwell_power_limit_w": 120, "ada_power_limit_w": 70})
        rig = BudgetRig(self.tmp, nvml=nvml, b=120, a=70)
        core = rig.core
        core.tick()
        core.tick()
        drop_act(rig, B)  # the card leaves: its reading and actuator are dropped
        for _ in range(2):
            core.tick()
        plug = core.plugins["nvml-gpu"]
        plug.gone.discard("blackwell_power_limit_w")  # it returns at its boot default, unlisted and unread
        rig.external(B, 250)
        read = plug.read
        plug.read = lambda: {k: (None if k == "blackwell_power_limit_w" else v) for k, v in read().items()}
        for _ in range(3):
            core.tick()
        self.assertEqual(core.split[B], 250)  # not its 120 W config share
        self.assertLessEqual(rig.watts()[A], 70)
        self.assertEqual(rig.violations, [])

    def test_status_shows_the_waiting_text_and_the_split_refusal_together(self):
        rig = BudgetRig(self.tmp)
        core = rig.core
        core.tick()
        unlist_act(rig, A)
        put_conf(self.tmp, "rtx-power.conf", None)  # an unreadable conf: the split read is refused
        core.tick()
        reason = core.status()["budget"]["reason"]
        self.assertTrue(reason.startswith(f"waiting: {A} has no actuator and is not reported absent; "), reason)
        self.assertIn("rtx-power.conf", reason)


class MovedCardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="mv")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_a_card_that_moved_slot_but_nvml_still_lists_is_present_and_pl2_does_not_rise(self):
        make_tree(self.tmp, pl1=90, pl2=105)
        ids = {BLACKWELL: "00000000:01:00.0", ADA: "00000000:05:00.0"}  # the Ada card now sits at 0000:05:00.0

        class Moved(FakeNvml):
            def bus_id(self, uuid):
                return ids[uuid]
        fake = Moved({BLACKWELL: card(90, (60, 200)), ADA: card(90, (30, 200))})
        state = os.path.join(self.tmp, "var", "lib", "boardctl")
        os.makedirs(state)
        put(os.path.join(state, "nvml-gpu-bus-ids.json"), json.dumps({BLACKWELL: "0000:01:00.0", ADA: "0000:02:00.0"}))
        core = real_rig(self.tmp, 90, 90, {"on": False}, fake)
        shutil.rmtree(os.path.join(self.tmp, "sys", "bus", "pci", "devices", "0000:02:00.0"))  # the old slot is gone
        os.makedirs(os.path.join(self.tmp, "sys", "bus", "pci", "devices", "0000:05:00.0"))
        states = watched(core, fake, self.tmp)
        for _ in range(3):
            core.tick()
        self.assertEqual(core._absent(), set())
        self.assertEqual(set(core.claims), set(MANAGE))
        self.assertEqual([s for s in states if not budget_mod.budget_ok(s, 285)], [])
        self.assertLessEqual(max(s[P2] for s in states), 105)
        with open(os.path.join(state, "nvml-gpu-bus-ids.json")) as f:
            self.assertEqual(json.load(f)[ADA], "0000:05:00.0")


if __name__ == "__main__":
    unittest.main()



def kept_rows(path):
    """Journal rows that report a kept previous config (the failure rows of the state table)."""
    if not os.path.exists(path):
        return 0
    with open(path) as handle:
        return sum(1 for line in handle if "kept previous config" in line)


class _Ctx:
    """The attributes BootFallbackTests' helpers read, for a fuzz seed that is not a test case."""


class EntryStateTests(unittest.TestCase):
    """The entry-read state table (Core._reload): one test per transition, each through tick(), and the sequences it names."""

    setUp = BootFallbackTests.setUp
    boot = BootFallbackTests.boot
    good_entry = BootFallbackTests.good_entry
    assert_group_claimed = BootFallbackTests.assert_group_claimed

    def bad_entry(self):
        return dict(self.good_entry(), tick_s=-1)  # fails config.check: a Check-fail text

    def store_core(self):
        store = FakeStore()
        store.edit(self.good_entry())
        core = self.boot(store=store, text=None)
        self.assert_group_claimed(core)
        return store, core

    def test_t1_a_read_fail_is_retried_at_each_due_check(self):
        store, core = self.store_core()
        real_read, failures = store.read, [1]

        def flaky():
            if failures[0]:
                failures[0] -= 1
                raise config_mod.ConfigError("the vault read is still blocked on its lock") from OSError("lock")
            return real_read()

        store.read = flaky
        store.edit(dict(self.good_entry(), refresh_s=7.0))
        advance_vault_check(core)
        core.tick()
        self.assertEqual(core._failure, "read")
        self.assertIn("blocked on its lock", core.config_error)
        advance_vault_check(core)
        core.tick()  # the next due check reads the entry again
        self.assertIsNone(core._failure)
        self.assertEqual(core.cfg["refresh_s"], 7.0)

    def test_t1_a_check_fail_text_is_not_read_again_while_its_signature_holds(self):
        store, core = self.store_core()
        store.edit(self.bad_entry())
        reads, real_read = [], store.read
        store.read = lambda: (reads.append(1), real_read())[1]
        for _ in range(4):
            advance_vault_check(core)
            core.tick()
        self.assertEqual(core._failure, "check")
        self.assertEqual(len(reads), 1)

    def test_t2_a_return_to_the_loaded_text_is_a_good_load_and_drops_the_failure(self):
        store, core = self.store_core()
        loaded, cfg = store.signature(), copy.deepcopy(core.cfg)
        store.edit(self.bad_entry())
        advance_vault_check(core)
        core.tick()
        self.assertEqual(core._failure, "check")
        store.doc, store.version = self.good_entry(), loaded[1]
        advance_vault_check(core)
        core.tick()
        self.assertIsNone(core._failure)
        self.assertEqual(core.cfg, cfg)
        self.assertEqual(store.writes, [])

    def test_t3_a_good_load_makes_overrides_and_targets_the_entrys_and_empties_unsaved(self):
        store, core = self.store_core()
        store.edit(self.bad_entry())
        advance_vault_check(core)
        core.tick()
        core.set(B, 70, "test")  # not saved: in memory only
        self.assertEqual(core.unsaved, {B})
        store.edit(dict(self.good_entry(), overrides={A: 65}))
        advance_vault_check(core)
        core.tick()
        self.assertIsNone(core._failure)
        self.assertEqual(core.unsaved, set())
        self.assertNotIn(B, core.overrides)  # the entry's overrides, not the in-memory set
        self.assertEqual(core.overrides[A][0], 65)

    def test_t4_a_not_saved_change_is_the_config_in_force_through_tick_and_never_written(self):
        store, core = self.store_core()
        store.edit(self.bad_entry())
        advance_vault_check(core)
        core.tick()
        writes = len(store.writes)
        self.assertIn("not saved", core.set(B, 70, "test"))
        self.assertEqual(len(store.writes), writes)  # no store write while the entry is check-failed
        self.assertEqual(core.cfg["overrides"][B], 70)  # the change is the config in force
        core.tick()
        self.assertEqual(core.plugins["nvml-gpu"].hw["blackwell_power_limit_w"], 70)  # and it drives the hardware now
        self.assertIn("not saved", core.clear(B, "test"))
        self.assertNotIn(B, core.cfg["overrides"])
        self.assertEqual(len(store.writes), writes)

    def test_t5_status_reports_the_unsaved_keys_while_there_are_any(self):
        store, core = self.store_core()
        store.edit(self.bad_entry())
        advance_vault_check(core)
        core.tick()
        core.set(B, 70, "test")
        self.assertEqual(core.status()["unsaved"], [B])
        store.edit(self.good_entry())
        advance_vault_check(core)
        core.tick()
        self.assertNotIn("unsaved", core.status())

    def test_t6_our_own_write_ends_the_failure_and_empties_unsaved(self):
        store, core = self.store_core()
        store.edit(self.bad_entry())
        advance_vault_check(core)
        core.tick()
        core.set(B, 70, "test")
        self.assertEqual(core.unsaved, {B})
        store.doc, store.version = None, store.version + 1  # the entry is absent: a set writes the config in force plus the change
        advance_vault_check(core)
        core.tick()
        self.assertEqual(core._failure, "absent")
        self.assertIsNone(core.set(B, 90, "test"))
        self.assertEqual(len(store.writes), 1)
        self.assertIsNone(core._failure)
        self.assertEqual(core.unsaved, set())
        self.assertIsNone(core.config_error)

    def test_t7_kept_previous_config_is_journaled_once_per_distinct_error(self):
        store, core = self.store_core()
        before = kept_rows(self.journal)
        store.edit(self.bad_entry())
        for _ in range(3):
            advance_vault_check(core)
            core.tick()
        self.assertEqual(kept_rows(self.journal) - before, 1)
        store.edit(dict(self.good_entry(), budget_w=10))  # a different error: one more row
        advance_vault_check(core)
        core.tick()
        self.assertEqual(kept_rows(self.journal) - before, 2)
        store.edit(self.bad_entry())
        advance_vault_check(core)
        core.tick()
        self.assertEqual(kept_rows(self.journal) - before, 3)
        real_read = store.read

        def blocked():
            raise config_mod.ConfigError("the vault read is still blocked on its lock") from OSError("lock")

        store.edit(dict(self.good_entry(), refresh_s=6.0))  # a new text, so the entry is read: and the read fails
        store.read = blocked  # a read-fail retried at each due check: one row for its error, not one per retry
        for _ in range(3):
            advance_vault_check(core)
            core.tick()
        self.assertEqual(kept_rows(self.journal) - before, 4)
        store.read = real_read

    def test_a_signature_fail_keeps_a_check_or_read_fail_so_a_set_stays_in_memory(self):
        for start in ("check", "read"):
            with self.subTest(start=start):
                store, core = self.store_core()
                if start == "check":
                    store.edit(self.bad_entry())
                else:
                    store.edit(dict(self.good_entry(), refresh_s=7.0))
                    real_read = store.read

                    def blocked():
                        raise config_mod.ConfigError("the read failed between the calls") from OSError("lock")
                    store.read = blocked
                advance_vault_check(core)
                core.tick()
                self.assertEqual(core._failure, start)
                bad_error = core.config_error
                real_sig, flag = store.signature, [True]
                store.signature = lambda: (_ for _ in ()).throw(config_mod.ConfigError("lock wait")) if flag[0] else real_sig()
                advance_vault_check(core)
                core.tick()  # a lock wait at the start of the next check
                self.assertEqual(core._failure, start)
                writes = len(store.writes)
                reason = core.set(B, 70, "test")
                word = "unreadable" if start == "read" else "invalid"
                self.assertIn(f"last read as {word} (now: lock wait)", reason)  # the state the last read found, and the latest error
                self.assertEqual(len(store.writes), writes)  # never written over the entry
                flag[0] = False
                if start == "read":
                    store.read = real_read
                advance_vault_check(core)
                core.tick()  # the next good signature reads the text again
                if start == "check":
                    self.assertEqual((core._failure, core.config_error), ("check", bad_error))  # its own error is back
                else:
                    self.assertIsNone(core._failure)

    def test_a_clear_of_a_key_the_entry_does_not_hold_is_not_listed_unsaved(self):
        store, core = self.store_core()
        store.edit(self.bad_entry())
        advance_vault_check(core)
        core.tick()
        self.assertIsNone(core.clear(A, "test"))
        self.assertNotIn("unsaved", core.status())

    def test_sequence_loaded_absent_bad_absent_reports_absent_again(self):
        store, core = self.store_core()
        store.doc, store.version = None, store.version + 1
        advance_vault_check(core)
        core.tick()
        self.assertEqual(core._failure, "absent")
        self.assertIn("is absent", core.config_error)
        store.edit(self.bad_entry())
        advance_vault_check(core)
        core.tick()
        self.assertEqual(core._failure, "check")
        before = kept_rows(self.journal)
        store.doc, store.version = None, store.version + 1
        advance_vault_check(core)
        core.tick()
        self.assertEqual(core._failure, "absent")
        self.assertEqual(core.config_error, f"the {config_mod.VAULT_ENTRY} vault entry is absent")
        self.assertEqual(kept_rows(self.journal) - before, 1)  # absent again after the bad text: reported again

    def test_a_real_config_path_that_is_a_directory_is_a_read_fail_retried_each_tick(self):
        rig = BudgetRig(self.tmp, tick_s=0.05)
        os.remove(rig.path)
        os.mkdir(rig.path)
        with mock.patch.object(config_mod, "load", wraps=config_mod.load) as load:
            rig.core.tick()
            rig.core.tick()
        self.assertEqual(rig.core._failure, "read")
        self.assertEqual(load.call_count, 2)  # read again at each tick, not pinned
        os.rmdir(rig.path)
        put(rig.path, json.dumps(rig.doc))
        rig.core.tick()
        self.assertIsNone(rig.core._failure)

    def test_a_real_non_json_config_file_is_not_reread_while_its_stat_stays(self):
        rig = BudgetRig(self.tmp, tick_s=0.05)
        put(rig.path, "{not json")
        rig.core.tick()
        self.assertEqual(rig.core._failure, "check")
        with mock.patch.object(config_mod, "load", wraps=config_mod.load) as load:
            for _ in range(3):
                rig.core.tick()
        self.assertEqual(load.call_count, 0)  # the same stat: the text is not read again


    def faulty_signature(self, store):
        """Make the store's signature raise (Signature-fail) until the returned flag is cleared."""
        real, flag = store.signature, [True]

        def signature():
            if flag[0]:
                raise config_mod.ConfigError("the vault is unreadable (test)")
            return real()

        store.signature = signature
        return flag

    def test_a_runtime_plugin_switch_survives_a_signature_fail_and_recovery_to_the_same_text(self):
        store, core = self.store_core()
        core.plugin_enable("cpu-power", False, "test")
        self.assertEqual(core.state["cpu-power"], "off")
        flag = self.faulty_signature(store)
        advance_vault_check(core)
        core.tick()
        self.assertEqual(core._failure, "signature")
        flag[0] = False
        advance_vault_check(core)
        core.tick()  # the same text again: a load of the config in force
        self.assertIsNone(core._failure)
        self.assertEqual(core.state["cpu-power"], "off")  # the runtime switch is not re-decided

    def test_a_runtime_plugin_switch_survives_a_return_to_the_loaded_text_with_nothing_unsaved(self):
        store, core = self.store_core()
        loaded = store.signature()
        core.plugin_enable("cpu-power", False, "test", persist=False)
        store.edit(self.bad_entry())
        advance_vault_check(core)
        core.tick()
        self.assertEqual(core._failure, "check")
        store.doc, store.version = self.good_entry(), loaded[1]
        advance_vault_check(core)
        core.tick()
        self.assertIsNone(core._failure)
        self.assertEqual(core.state["cpu-power"], "off")

    def test_a_return_to_the_loaded_text_drops_an_unsaved_change(self):
        store, core = self.store_core()
        loaded = store.signature()
        store.edit(self.bad_entry())
        advance_vault_check(core)
        core.tick()
        core.set(B, 70, "test")
        self.assertEqual(core.unsaved, {B})
        store.doc, store.version = self.good_entry(), loaded[1]
        advance_vault_check(core)
        core.tick()
        self.assertIsNone(core._failure)
        self.assertEqual(core.unsaved, set())
        self.assertNotIn(B, core.cfg["overrides"])  # the change differed from the loaded config, so the load dropped it

    def test_an_entry_deleted_while_changes_are_unsaved_keeps_them_and_the_next_saved_write_carries_them(self):
        store, core = self.store_core()
        store.edit(self.bad_entry())
        advance_vault_check(core)
        core.tick()
        core.set(A, 65, "test")  # unsaved
        store.doc, store.version = None, store.version + 1  # the entry is deleted
        advance_vault_check(core)
        core.tick()
        self.assertEqual(core._failure, "absent")
        self.assertEqual(core.unsaved, {A})  # the change stays in force, and stays unsaved
        self.assertEqual(core.cfg["overrides"][A], 65)
        writes = len(store.writes)
        self.assertIsNone(core.set(B, 70, "test"))
        self.assertEqual(len(store.writes), writes + 1)
        self.assertEqual(store.writes[-1]["overrides"], {A: 65, B: 70})  # the next saved write carries both
        self.assertEqual(core.unsaved, set())

    def test_a_read_fail_is_retried_at_the_next_tick_not_at_the_next_interval(self):
        store, core = self.store_core()
        store.edit(dict(self.good_entry(), refresh_s=7.0))
        real_read, failures = store.read, [1]

        def flaky():
            if failures[0]:
                failures[0] -= 1
                raise config_mod.ConfigError("the vault read is still blocked on its lock") from OSError("lock")
            return real_read()

        store.read = flaky
        advance_vault_check(core)
        core.tick()
        self.assertEqual(core._failure, "read")
        core.tick()  # no clock advance: the failed read left its check unrecorded, so this tick is due and reads again
        self.assertIsNone(core._failure)
        self.assertEqual(core.cfg["refresh_s"], 7.0)

    def test_a_runtime_plugin_switch_survives_a_return_to_the_loaded_text_after_an_unsaved_set(self):
        # a set needs the budget group in force, so it comes before the switch (a switch off makes the group inactive)
        store, core = self.store_core()
        loaded = store.signature()
        store.edit(self.bad_entry())
        advance_vault_check(core)
        core.tick()
        self.assertEqual(core._failure, "check")
        core.set(B, 70, "test")  # not saved: in memory only
        self.assertEqual(core.unsaved, {B})
        core.plugin_enable("cpu-power", False, "test")  # a runtime switch made while the entry is bad
        store.doc, store.version = self.good_entry(), loaded[1]
        advance_vault_check(core)
        core.tick()
        self.assertIsNone(core._failure)
        self.assertNotIn(B, core.cfg["overrides"])  # the unsaved set is gone
        self.assertEqual(core.state["cpu-power"], "off")  # and the runtime switch stands

    def test_a_file_mode_set_in_a_check_fail_state_is_an_in_memory_override_with_no_reason(self):
        rig = BudgetRig(self.tmp, tick_s=0.05)
        put(rig.path, "{not json")
        rig.core.tick()
        self.assertEqual(rig.core._failure, "check")
        cfg = copy.deepcopy(rig.core.cfg)
        self.assertIsNone(rig.core.set(B, 70, "test"))  # file mode: no not-saved reason, as before the entry was stored
        self.assertEqual(rig.core.cfg, cfg)  # nothing staged into cfg
        self.assertEqual(rig.core.overrides[B], (70, "test"))


class EntryStoreFuzz(FakeStore):
    """A FakeStore whose next read or signature can fail. The fuzz arms a fault only for the tick that makes the check."""

    def __init__(self):
        super().__init__()
        self.read_faults = self.sig_faults = 0

    def signature(self):
        if self.sig_faults:
            self.sig_faults -= 1
            raise config_mod.ConfigError("the vault signature failed (fuzz)")
        return super().signature()

    def read(self):
        if self.read_faults:
            self.read_faults -= 1
            raise config_mod.ConfigError("the vault read failed (fuzz)") from OSError("fuzz")
        return super().read()


def _staged(doc, key, value):
    """The document path a set or clear takes (Core._staged), mirrored here for the I3 reference."""
    bucket = "overrides" if key in core_mod.GROUP else "targets"
    table = dict(doc.get(bucket, {}))
    if value is None:
        table.pop(key, None)
    else:
        table[key] = value
    return dict(doc, **{bucket: table})


EXTRA_KEY = "extra-fan/pwm"  # a managed non-budget actuator: its set and clear land in targets, not overrides
EXTRA_SPEC = {"name": "extra-fan", "acts": [["pwm", "pwm", 0, 255, "handback", "hold"]], "hw": {"pwm": 100}}



def _entry_fuzz_one(tmp, rng, steps):
    """One seed of fuzz_entry: edits to good, check-fail and back-to-loaded texts, deletes, one-shot read faults, signature
    faults, sets, clears and config_puts over a fake vault entry. After every step: I1 the store is written only by a saved
    set, clear or config_put, never by a set or clear in a check-fail or read-fail state, and never by a set or clear over a
    stored text that fails its check once a check has read it (judged before the op by the fake's version, which the back
    op reuses for the loaded text), and a write by a set or clear holds the good text the store held plus the change, so an
    unloaded edit is never lost (the vault data file's stat is not modelled: a unit test pins that branch); I2 after a good load the
    overrides are the entry's and unsaved is empty; I3 in a not-saved state the config in force is config.check of the last
    loaded text with every unsaved change applied in order; I4 config_error matches the state; I5 one kept-previous row per
    distinct consecutive error. Returns (problems, counts of not-saved changes, returns to good, read-fails)."""
    ctx = _Ctx()
    ctx.tmp, ctx.journal = tmp, os.path.join(tmp, "journal.jsonl")
    store = EntryStoreFuzz()
    base = BootFallbackTests.good_entry(ctx)
    good = dict(base, manage=list(core_mod.GROUP) + [EXTRA_KEY],
                plugins=dict(base["plugins"], **{EXTRA_SPEC["name"]: {"enabled": True}}))
    store.edit(good)
    install_budget(os.path.join(tmp, "plugins"), EXTRA_SPEC)  # this seed's own non-budget plugin; boot is shared, unchanged
    core = BootFallbackTests.boot(ctx, store=store, text=None)
    core.tick()
    loaded_version = store.version
    expected = copy.deepcopy(store.doc)  # I3: the last loaded text
    loaded = copy.deepcopy(store.doc)
    problems, counts = [], {"not_saved": 0, "returns": 0, "read_fails": 0, "signature_fails": 0, "absent": 0, "config_puts": 0,
                            "not_saved_extra": 0}
    keys = list(core_mod.GROUP) + [EXTRA_KEY]
    checked_version = store.version  # the store text the last check read (I1 judges writes over texts a check has read)
    for step in range(steps):
        state, err = core._failure, core.config_error
        writes, rows = len(store.writes), kept_rows(ctx.journal)
        pre_doc, pre_unsaved = copy.deepcopy(store.doc), bool(core.unsaved)  # I1: what the store held before the op
        text_bad, text_read = False, checked_version == store.version  # I1 keyed on the text in the store before the op: a set
        # or clear never writes over a bad text a check has read (read before the op: a write moves the fake's version)
        if store.doc is not None:
            try:
                config_mod.check(store.doc)
            except config_mod.ConfigError:
                text_bad = True
        roll, op, key, value, ok, blind = rng.random(), "tick", None, None, True, 0
        if roll < 0.30:
            op = "tick"
        elif roll < 0.40:
            store.edit(dict(good, refresh_s=rng.choice([5.0, 6.0, 7.0])))
            op = "edit good"
        elif roll < 0.48:
            store.edit(dict(good, tick_s=-1) if rng.random() < 0.5 else dict(good, budget_w=10))
            op = "edit bad"
        elif roll < 0.54:
            store.doc, store.version = copy.deepcopy(loaded), loaded_version
            op = "back"
        elif roll < 0.58:
            store.doc, store.version = None, store.version + 1
            op = "delete"
        elif roll < 0.62:
            store.read_faults = 1
            op = "read fail"
        elif roll < 0.66:
            store.sig_faults = rng.randint(1, 2)
            op = "sig fail"
        elif roll < 0.80:
            op, key = "set", rng.choice(keys)
            value = rng.randint(60, 100) if key in (B, A) else rng.randint(15, 110)
            blind = store.sig_faults = 1 if step % 4 == 1 else 0  # this set cannot read the entry's signature (by step: the seed's draws are unchanged)
            try:
                core.set(key, value, "fuzz")
            except Refused:
                ok = False
            store.sig_faults = 0
        elif roll < 0.88:
            op, key = "clear", rng.choice(keys)
            blind = store.sig_faults = 1 if step % 4 == 3 else 0
            try:
                core.clear(key, "fuzz")
            except Refused:  # a clear of an entry changed under the daemon and unreadable is refused, nothing written
                ok = False
            store.sig_faults = 0
        elif roll < 0.93:
            op = "put"
            try:
                core.config_put(dict(good, refresh_s=rng.choice([5.0, 6.0])), store.signature(), "fuzz")
            except (Refused, config_mod.ConfigError):
                ok = False
        if op in ("tick", "read fail", "sig fail"):
            advance_vault_check(core)  # every tick's check is due: the store's text is the one a check reads
            faults = (store.sig_faults, store.read_faults)
            core.tick()
            if (store.sig_faults, store.read_faults) == faults:  # no signature or read fault fired: this check read the text
                checked_version = store.version
            store.read_faults = store.sig_faults = 0
        state_after, err_after = core._failure, core.config_error
        if len(store.writes) - writes > 1 or (len(store.writes) > writes and op not in ("set", "clear", "put")):
            problems.append(f"step {step} I1 a write by {op}")
        if len(store.writes) > writes and op in ("set", "clear") and state in ("check", "read"):
            problems.append(f"step {step} I1 {op} wrote the entry while {state}")
        if len(store.writes) > writes and op in ("set", "clear") and blind:
            problems.append(f"step {step} I1 {op} wrote the entry whose signature it could not read")
        if (len(store.writes) > writes and op in ("set", "clear") and pre_doc is not None and not text_bad and not pre_unsaved
                and state != "absent" and store.doc != _staged(pre_doc, key, value)):  # the stored good text, plus the change, is what is written
            problems.append(f"step {step} I1 {op} wrote over a stored text the core had not loaded")
        if len(store.writes) > writes and op in ("set", "clear") and text_bad and text_read:
            problems.append(f"step {step} I1 {op} wrote over a bad text a check had read (state {state})")
        # a set or clear reads the entry before it stages (_take_changed_entry), so it is a check even when it writes nothing
        checked = op in ("tick", "read fail", "sig fail") or (op in ("set", "clear", "put") and len(store.writes) > writes) \
            or (op in ("set", "clear") and state_after is None and not text_bad)  # a refused set still loads a changed entry first
        # a load: a check that reached Good from a failure, or from a text other than the loaded one (I2 judges loads only)
        load = op in ("tick", "read fail", "sig fail") and state_after is None and (state is not None or store.version != loaded_version)
        if state_after is None and store.doc is not None and checked:  # the store text is a loaded one only after a check or write
            if not core.unsaved and {k: v[0] for k, v in core.overrides.items() if k in core_mod.GROUP} != \
                    {k: v for k, v in dict(store.doc.get("overrides", {})).items()
                     if k in core_mod.GROUP}:
                problems.append(f"step {step} I2 overrides are not the entry's after a good load")
            if core.unsaved:
                problems.append(f"step {step} I2 unsaved {sorted(core.unsaved)} after a good load")
            if load and any(k not in core_mod.GROUP for k in core.overrides):
                problems.append(f"step {step} I2 a non-budget override survives a good load: {sorted(core.overrides)}")
            if dict(core.cfg["targets"]) != dict(store.doc.get("targets", {})):
                problems.append(f"step {step} I2 the targets in force are not the entry's")
            expected = copy.deepcopy(store.doc)
            loaded = copy.deepcopy(store.doc)
            loaded_version = store.version
        elif state_after in ("check", "read", "signature") and op in ("set", "clear") and ok and len(store.writes) == writes:
            # a set that finds the entry bad (its own check), or cannot read its signature, is not saved: kept in memory
            expected = _staged(expected, key, value)
            counts["not_saved"] += 1
            if key == EXTRA_KEY:
                counts["not_saved_extra"] += 1
        if state_after in ("check", "read"):
            if config_mod.check(expected) != core.cfg:
                problems.append(f"step {step} I3 config in force is not the loaded text with the unsaved changes")
        if state_after is None:
            if err_after is not None:
                problems.append(f"step {step} I4 config_error {err_after!r} in the good state")
        elif state_after == "absent":
            if not err_after or "absent" not in err_after:
                problems.append(f"step {step} I4 absent without its error")
        elif err_after is None:
            problems.append(f"step {step} I4 {state_after} without an error")
        if state in (None, "check", "read", "signature", "absent") and state_after is None and state is not None:
            counts["returns"] += 1
        if op == "read fail" and state_after == "read":
            counts["read_fails"] += 1
        if state_after == "signature":
            counts["signature_fails"] += 1
        if state_after == "absent":
            counts["absent"] += 1
        if op == "put" and ok:
            counts["config_puts"] += 1
        if kept_rows(ctx.journal) - rows != (1 if err_after is not None and err_after != err else 0):
            problems.append(f"step {step} I5 kept-previous rows {kept_rows(ctx.journal) - rows} for {err!r} -> {err_after!r}")
    return problems, counts


class EntryFuzzTests(unittest.TestCase):
    @in_parts(300, 5)
    def test_fuzz_entry(self, seed_range):
        seeds, steps, failing = len(seed_range), 60, []
        totals = {"not_saved": 0, "returns": 0, "read_fails": 0, "signature_fails": 0, "absent": 0, "config_puts": 0,
                  "not_saved_extra": 0}
        for seed in seed_range:
            tmp = tempfile.mkdtemp(prefix="boardctl-entry-")
            try:
                problems, counts = _entry_fuzz_one(tmp, random.Random(seed), steps)
            finally:
                shutil.rmtree(tmp, True)
            for k in totals:
                totals[k] += counts[k]
            if problems:
                failing.append((seed, problems[:2]))
        print(f"fuzz_entry: {seeds} seeds, {steps} steps, {totals['not_saved']} not-saved, {totals['returns']} returns, "
              f"{totals['read_fails']} read-fails, {totals['signature_fails']} steps in signature-fail, {totals['absent']} steps absent, "
              f"{totals['config_puts']} config_puts, {totals['not_saved_extra']} not-saved on the non-budget key, "
              f"{len(failing)} failing seeds")
        self.assertEqual(failing, [], f"first failure: {failing[:1]}")


class ReworkRound3bTests(unittest.TestCase):
    """Set checks the entry in force, and a card's re-read bounds reach the split on the next tick."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="r3b")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_set_is_checked_against_the_entry_in_force_not_the_one_last_read(self):
        store = FakeStore()
        rig = BudgetRig(self.tmp, store=store)
        rig.core.tick()
        budget = rig.core.cfg["budget_w"]
        p2 = rig.core.split[P2]
        store.edit(dict(store.doc, overrides={A: 100}))  # an edit the core has not read yet
        value = budget - 100 - p2 + 1  # fits the split the core last read for A, not the entry in force
        writes = len(store.writes)
        with self.assertRaisesRegex(Refused, "packet power budget"):
            rig.core.set(B, value, "test")
        self.assertEqual(store.doc["overrides"], {A: 100})
        self.assertEqual(len(store.writes), writes)
        self.assertNotIn(B, rig.core.overrides)

    def test_a_card_bounds_change_reaches_the_next_split(self):
        rig = BudgetRig(self.tmp, b=70, a=70, refresh_s=0.0)
        rig.core.tick()
        self.assertEqual(rig.core.split[B], 70)
        set_card_min(rig, B, 90)  # the card's own minimum moves up between ticks
        rig.core.tick()
        self.assertEqual(rig.core.acts["nvml-gpu"]["blackwell_power_limit_w"].min, 90)
        self.assertEqual(rig.core.split[B], 90)
        self.assertEqual(len([e for e in rig.events("plugin") if "actuator table changed" in e.get("reason", "")]), 0)

    def test_a_set_after_the_entry_vanished_under_a_moved_signature_writes_the_change(self):
        class Vanished(FakeStore):
            gone = False

            def read(self):
                return None if self.gone else copy.deepcopy(self.doc)  # gone: read finds no entry, its signature still moved
        store = Vanished()
        rig = Rig(self.tmp, store=store, manage=["fan/pwm2"])
        rig.core.tick()
        store.gone, store.version = True, store.version + 1  # the entry vanishes after its signature moved
        rig.core.set("fan/pwm2", 60, "test")
        self.assertEqual(store.doc["targets"], {"fan/pwm2": 60})  # the config in force plus the change is written
        self.assertEqual(len(store.writes), 1)


class ClientsConfigTests(unittest.TestCase):
    """K1 to K3: the clients object in the config, and status() carrying clients and requests. Store mode, hold actuator hold/hld."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="boardctl-clients-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.pdir = os.path.join(self.tmp, "plugins")
        install(self.pdir, HOLD)
        self.journal = os.path.join(self.tmp, "journal.jsonl")
        self.store = FakeStore()
        self.store.edit(self.entry(30))
        self.core = Core(os.path.join(self.tmp, "config.json"), root=self.tmp, store=self.store)
        self.settle()

    def entry(self, target):
        return {"plugins_dir": self.pdir, "journal": self.journal, "socket": os.path.join(self.tmp, "b.sock"),
                "tick_s": 0.05, "manage": ["hold/hld"], "targets": {"hold/hld": target},
                "plugins": {"hold": {"enabled": True}}}

    def settle(self, ticks=5):
        for _ in range(ticks):
            advance_vault_check(self.core)
            self.core.tick()

    def put(self, **changes):
        self.core.config_put(dict(self.core.doc, **changes), self.store.signature(), "test")

    def requests(self):
        return self.core.status()["requests"]["hold/hld"]

    def test_k1_clients_defaults_to_an_empty_object(self):
        self.assertEqual(self.core.cfg["clients"], {})
        self.assertEqual(self.core.status()["clients"], {})

    def test_k1_the_check_takes_an_object_of_objects_up_to_65536_characters(self):
        def sized(n):
            return {"policy": {"big": "a" * (n - 21)}}  # the compact json of this is n characters long
        self.assertEqual(len(json.dumps(sized(65536), separators=(",", ":"))), 65536)
        self.assertEqual(config_mod.check({"clients": sized(65536)})["clients"], sized(65536))
        for bad in ([1], "x", {"policy": 3}, {1: {}}, sized(65537)):
            with self.subTest(bad=repr(bad)[:40]):
                with self.assertRaisesRegex(config_mod.ConfigError, "bad value for clients"):
                    config_mod.check({"clients": bad})

    def test_k1_a_good_clients_survives_a_config_put_and_a_refused_one_keeps_the_last_good(self):
        good = {"mystery": {"mode": "on"}}
        self.put(clients=good)
        self.assertEqual(self.core.cfg["clients"], good)
        self.put(tick_s=0.06)  # another config_put keeps the clients object
        self.assertEqual((self.store.doc["clients"], self.core.cfg["clients"]), (good, good))
        for bad in ([1], {"policy": 3}, {"policy": {"big": "a" * 65537}}):
            with self.subTest(bad=repr(bad)[:40]):
                with self.assertRaisesRegex(Refused, "bad value for clients"):
                    self.put(clients=bad)
                self.assertEqual((self.store.doc["clients"], self.core.cfg["clients"]), (good, good))

    def test_k2_status_echoes_the_clients_as_a_copy(self):
        self.put(clients={"mystery": {"mode": "on"}})
        echoed = self.core.status()["clients"]
        self.assertEqual(echoed, {"mystery": {"mode": "on"}})
        echoed["mystery"]["mode"] = "off"
        self.assertEqual(self.core.cfg["clients"], {"mystery": {"mode": "on"}})

    def test_k3_target_kind_when_only_the_entry_targets_the_key(self):
        self.assertEqual(self.core.status()["requests"], {"hold/hld": {"kind": "target", "value": 30}})

    def test_k3_override_kind_for_a_persisted_set_even_with_a_target(self):
        self.core.set("hold/hld", 50, "test")
        self.assertEqual(self.requests(), {"kind": "override", "value": 50})

    def test_k3_transient_kind_for_a_set_kept_in_memory_only(self):
        self.put(targets={})  # a transient set is refused over a stored target (F4)
        self.core.set("hold/hld", 50, "test", persist=False)
        self.assertEqual(self.requests(), {"kind": "transient", "value": 50})

    def test_k3_hold_kind_when_no_target_and_a_hold_is_taken(self):
        self.put(targets={})
        self.core.holds["hold/hld"] = 40
        self.assertEqual(self.requests(), {"kind": "hold", "value": 40})

    def test_k3_none_kind_when_nothing_asks_for_the_key(self):
        self.put(targets={})
        self.core.holds.pop("hold/hld", None)
        self.assertEqual(self.requests(), {"kind": "none", "value": None})

    def test_k3_budget_kind_for_each_group_key_with_no_override(self):
        btmp = tempfile.mkdtemp(prefix="boardctl-clients-budget-")
        self.addCleanup(shutil.rmtree, btmp, True)
        rig = BudgetRig(btmp, b=80, a=80, refresh_s=0.0)
        rig.core.tick()
        requests = rig.core.status()["requests"]
        for key in core_mod.GROUP:
            self.assertEqual(requests[key], {"kind": "budget", "value": rig.core.split[key]})


class JournalTailTests(unittest.TestCase):
    """The journal op: the newest entries, oldest first, from the current file and then path.1; a read that never writes."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.core = Rig(self.tmp).core
        self.path = self.core.cfg["journal"]

    def write(self, text, path=None):
        with open(path or self.path, "w") as handle:
            handle.write(text)

    def ask(self, n=None):
        req = {"op": "journal"} if n is None else {"op": "journal", "n": n}
        return api_mod.Api(self.core).reply(json.dumps(req), 4242, 4242)  # a peer that may not write

    def test_newest_entries_oldest_first(self):
        self.write('{"i": 1}\n{"i": 2}\n{"i": 3}\n')
        self.assertEqual(self.core.journal_tail(2), {"entries": [{"i": 2}, {"i": 3}], "skipped": 0})

    def test_malformed_and_non_object_lines_are_skipped_and_counted(self):
        self.write('{"i": 1}\nnot json\n[1, 2]\n{"i": 4}\n')
        self.assertEqual(self.core.journal_tail(10), {"entries": [{"i": 1}, {"i": 4}], "skipped": 2})

    def test_short_current_file_falls_back_to_rotated_file(self):
        self.write('{"i": "A"}\n{"i": "B"}\n', path=self.path + ".1")
        self.write('{"i": "C"}\n')
        self.assertEqual(self.core.journal_tail(2)["entries"], [{"i": "B"}, {"i": "C"}])
        self.assertEqual(self.core.journal_tail(10)["entries"], [{"i": "A"}, {"i": "B"}, {"i": "C"}])

    def test_no_journal_file_is_empty(self):
        os.remove(self.path)  # the boot already journaled its config line: remove it to read a journal that is absent
        self.assertEqual(self.core.journal_tail(5), {"entries": [], "skipped": 0})

    def test_peer_that_cannot_write_reads_one_entry(self):
        self.write('{"i": 1}\n{"i": 2}\n')
        reply = self.ask(1)
        self.assertEqual(reply, {"ok": True, "entries": [{"i": 2}], "skipped": 0})

    def test_n_outside_range_or_not_an_int_is_refused(self):
        self.write('{"i": 1}\n')
        for bad in (0, 501, "5", True):
            self.assertEqual(self.ask(bad), {"ok": False, "error": "refused: n must be an integer from 1 to 500"}, bad)

    def test_default_n_is_one_hundred(self):
        self.write("".join(f'{{"i": {i}}}\n' for i in range(1, 106)))
        reply = self.ask()
        self.assertTrue(reply["ok"])
        self.assertEqual(len(reply["entries"]), 100)
        self.assertEqual(reply["entries"][0], {"i": 6})

    def test_the_op_never_changes_the_journal(self):
        self.write('{"i": 1}\nnot json\n')
        with open(self.path, "rb") as handle:
            before = handle.read()
        self.ask()
        self.ask(1)
        with open(self.path, "rb") as handle:
            self.assertEqual(handle.read(), before)

    def test_partial_first_line_of_a_cut_read_is_dropped_not_counted(self):
        self.write('{"i": 1}\n{"i": 2}\n{"i": 3}\n')
        with mock.patch.object(core_mod, "JOURNAL_TAIL_BYTES", 12):  # the cut starts inside the line {"i": 2}
            self.assertEqual(self.core.journal_tail(10), {"entries": [{"i": 3}], "skipped": 0})

    def test_read_is_capped_at_the_last_mebibyte(self):
        padding = b" " * ((1 << 20) + 1000)  # longer than the cap, so the read starts inside this line
        with open(self.path, "wb") as handle:
            handle.write(b'{"i": "first"}\n' + padding + b"\n" + b'{"i": "last"}\n')
        self.assertEqual(self.core.journal_tail(10), {"entries": [{"i": "last"}], "skipped": 0})

    def test_a_full_current_file_never_reads_the_rotated_file(self):
        self.write('{"i": 1}\n{"i": 2}\n')
        os.makedirs(self.path + ".1")  # a directory: reading it would raise
        self.assertEqual(self.core.journal_tail(2), {"entries": [{"i": 1}, {"i": 2}], "skipped": 0})

    def test_an_unreadable_rotated_file_is_an_error_not_an_empty_journal(self):
        self.write('{"i": 1}\n')
        os.makedirs(self.path + ".1")
        reply = self.ask(5)
        self.assertFalse(reply["ok"])
        self.assertIn("internal error", reply["error"])
