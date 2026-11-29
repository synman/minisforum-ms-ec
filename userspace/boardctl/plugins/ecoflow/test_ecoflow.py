"""ecoflow plugin tests: fake ecoflow-mcp transport, fake token and fake clock only; no network, no vault, no device."""
import contextlib
import io
import json
import os
import shutil
import tempfile
import threading
import time
import unittest

from userspace.boardctl.core import Core
from userspace.boardctl.plugin import OwnerActive
from userspace.boardctl.plugins import ecoflow as eco
from userspace.boardctl.plugins.ecoflow import SN, URL, EcoFlowPlugin, McpError

PLUGINS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
PREFIX = "ecoflow/"
TOKEN = "TOKEN-DO-NOT-LEAK-7731"
MAX, MIN_D, BACKUP = "max_charge_soc", "min_discharge_soc", "backup_reserve_soc"
PROTOCOL_VERSION = "2025-06-18"
# The mapping under test, written out from the live server rather than imported from the plugin.
STATUS_FIELD = {MAX: "max_charge_soc_percent", MIN_D: "min_discharge_soc_percent", BACKUP: "backup_reserve_soc_percent",
                "ac_output": "ac_output_enabled", "dc_output": "dc_output_enabled", "car_charger": "car_output_enabled"}
QUOTA_KEY = {"xboost": "mppt.cfgAcXboost", "quiet_mode": "mppt.beepState", "ac_charge_watts": "mppt.cfgChgWatts",
             "car_input_current_ma": "mppt.dcChgCurrent"}
ENABLED = ("ac_output", "dc_output", "car_charger")
# The live values: max 100, min 15, reserve 60, AC on, DC off, car off, xboost 1, beepMode 0, charge watts 1000, car 8000.
LIVE_READING = {MAX: 100, MIN_D: 15, BACKUP: 60, "ac_output": 1, "dc_output": 0, "car_charger": 0, "xboost": 1,
                "quiet_mode": 0, "ac_charge_watts": 1000, "car_input_current_ma": 8000}


def device(**over):
    dev = {"sn": SN, "name": "Core", "model": "DELTA 3 1500", "format": "json", "online": True,
           "data_age_seconds": 3, "max_charge_soc_percent": 100, "min_discharge_soc_percent": 15,
           "backup_reserve_soc_percent": 60, "backup_reserve_enabled": True, "ac_output_enabled": True,
           "dc_output_enabled": False, "car_output_enabled": False, "soc_percent": 64, "main_battery_soc_percent": 64,
           "input_watts": 0, "output_watts": 210, "ac_input_watts": 0, "ac_output_watts": 200,
           "solar_input_watts": 0, "car_output_watts": 0, "charge_remaining_minutes": None,
           "discharge_remaining_minutes": None, "remaining_minutes": None}
    dev.update(over)
    return dev


QUOTAS = {"mppt.cfgAcXboost": 1, "mppt.beepState": 0, "mppt.cfgChgWatts": 1000, "mppt.dcChgCurrent": 8000}


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class FakeEcoFlow:
    """Stands in for the ecoflow-mcp server: records every request and answers from one device and its quotas."""

    def __init__(self):
        self.device = device()
        self.quotas = dict(QUOTAS)
        self.requests = []
        self.tool_calls = []
        self.sessions = 0
        self.session_id = None
        self.always_404 = False  # every tools/call answers 404, as a server that never accepts the session
        self.status_code = None  # every tools/call answers this HTTP status
        self.sse = False         # answer with an SSE body instead of a JSON body
        self.confirm = True      # the device reports the new value
        self.set_calls = []

    def count(self, method):
        return sum(1 for r in self.requests if r["method"] == method)

    def value(self, setting):
        """What the device holds for a setting, booleans as 1 or 0."""
        raw = self.device[STATUS_FIELD[setting]] if setting in STATUS_FIELD else self.quotas[QUOTA_KEY[setting]]
        return int(raw) if isinstance(raw, bool) else raw

    def put(self, setting, value):
        if setting in STATUS_FIELD:
            self.device[STATUS_FIELD[setting]] = bool(value) if setting in ENABLED else value
        else:
            self.quotas[QUOTA_KEY[setting]] = value

    def _encode(self, reply):
        return f"event: message\ndata: {json.dumps(reply)}\n\n" if self.sse else json.dumps(reply)

    def __call__(self, url, headers, body, timeout):
        payload = json.loads(body.decode())
        method = payload["method"]
        session = headers.get("Mcp-Session-Id")
        self.requests.append({"url": url, "method": method, "session": session, "accept": headers.get("Accept"),
                              "params": payload.get("params"), "timeout": timeout})
        if method == "initialize":
            self.sessions += 1
            self.session_id = f"sess-{self.sessions}"
            reply = {"jsonrpc": "2.0", "id": payload["id"], "result": {"protocolVersion": PROTOCOL_VERSION}}
            return 200, {"Mcp-Session-Id": self.session_id}, self._encode(reply)
        if method == "notifications/initialized":
            return 202, {}, ""
        if self.always_404 or session != self.session_id:
            return 404, {}, ""
        if self.status_code:
            return self.status_code, {}, "internal error"
        params = payload["params"]
        self.tool_calls.append(params["name"])
        if params["name"] == "ecoflow_get_status":
            result = {"devices": [dict(self.device)]}
        elif params["name"] == "ecoflow_get_quotas":
            result = {"sn": SN, "quotas": dict(self.quotas)}
        else:
            args = params["arguments"]
            self.set_calls.append(dict(args))
            if self.confirm:
                self.put(args["setting"], args["value"])
            result = {"sn": args["sn"], "command": args["setting"], "sent": True, "acknowledged": self.confirm,
                      "reply": {}, "observed": args["value"], "confirmed": self.confirm, "note": ""}
        reply = {"jsonrpc": "2.0", "id": payload["id"],
                 "result": {"content": [{"type": "text", "text": json.dumps(result)}], "isError": False}}
        return 200, {"Mcp-Session-Id": self.session_id}, self._encode(reply)


def private_plugins(parent):
    """A plugins_dir holding a copy of only the ecoflow directory, never the real one."""
    dest = os.path.join(parent, "plugins")
    shutil.copytree(os.path.join(PLUGINS_DIR, "ecoflow"), os.path.join(dest, "ecoflow"),
                    ignore=shutil.ignore_patterns("test_*.py", "__pycache__"))
    return dest


def write_config(tmp, manage, targets=None, extra=None):
    doc = {"plugins_dir": private_plugins(tmp), "journal": os.path.join(tmp, "journal.jsonl"),
           "manage": manage, "targets": targets or {}}
    doc.update(extra or {})
    path = os.path.join(tmp, "config.json")
    with open(path, "w") as f:
        json.dump(doc, f)
    return path


def journal_entries(tmp):
    with open(os.path.join(tmp, "journal.jsonl")) as f:
        return [json.loads(line) for line in f]


class EcoFlowTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ecoflow")
        self.addCleanup(shutil.rmtree, self.root, True)
        self.fake = FakeEcoFlow()
        self.clock = FakeClock()
        self.plugin = self.make(self.root)

    def make(self, root, token=TOKEN, transport=None):
        return EcoFlowPlugin(root=root, token=lambda: token, transport=transport or self.fake, clock=self.clock,
                             threaded=False)

    def wait_for(self, predicate):
        deadline = time.monotonic() + 10
        while not predicate() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(predicate())

    def refresh_read(self):
        self.plugin.refresh()
        return self.plugin.read()

    def test_the_fetch_thread_starts_on_the_first_read_not_on_the_table(self):
        p = EcoFlowPlugin(root=self.root, token=lambda: TOKEN, transport=self.fake, clock=self.clock, threaded=True)
        self.addCleanup(p.stop)
        p.actuators()  # the core reads every plugin's table, an off plugin's too
        self.assertIsNone(p._thread)  # so an off plugin never polls the server
        p.read()
        self.assertIsNotNone(p._thread)

    def tick(self, core):
        self.plugin.refresh()
        core.tick()

    def hold(self, *keys):
        self.plugin.refresh()
        for key in keys:
            self.plugin.claim(key)

    def sets(self, setting):
        return [c for c in self.fake.set_calls if c["setting"] == setting]

    def set_log(self):
        return [(c["setting"], c["value"]) for c in self.fake.set_calls]

    def load_saved(self):
        path = os.path.join(self.root, eco.SAVED)
        if not os.path.exists(path):
            return {}
        with open(path) as f:
            return json.load(f)

    # ----- MCP client ------------------------------------------------------

    def test_handshake_order_and_session_reuse(self):
        self.refresh_read()
        self.clock.advance(20)
        self.refresh_read()
        self.assertEqual([r["method"] for r in self.fake.requests],
                         ["initialize", "notifications/initialized", "tools/call", "tools/call",
                          "tools/call", "tools/call"])
        self.assertIsNone(self.fake.requests[0]["session"])
        self.assertEqual({r["session"] for r in self.fake.requests[1:]}, {"sess-1"})
        self.assertEqual(self.fake.requests[0]["accept"], "application/json, text/event-stream")
        self.assertEqual(self.fake.requests[0]["url"], URL)
        init = self.fake.requests[0]["params"]
        self.assertEqual(init["protocolVersion"], "2025-06-18")
        self.assertEqual(init["clientInfo"]["name"], "boardctl-ecoflow")
        self.assertEqual(self.fake.requests[2]["params"]["name"], "ecoflow_get_status")
        self.assertEqual(self.fake.requests[2]["params"]["arguments"], {"sn": SN})

    def test_sse_and_json_bodies_both_parse(self):
        self.fake.sse = True
        self.assertEqual(self.refresh_read()[MAX], 100)
        self.fake.sse = False
        self.clock.advance(20)
        self.assertEqual(self.refresh_read()[MAX], 100)

    def test_stale_session_reinitializes_once_and_retries(self):
        self.refresh_read()
        self.fake.session_id = None  # the server forgets sess-1: its next answer is 404
        self.clock.advance(20)
        self.assertEqual(self.refresh_read()[MAX], 100)
        self.assertEqual(self.fake.count("initialize"), 2)
        self.assertEqual(self.fake.requests[-1]["session"], "sess-2")

    def test_second_stale_answer_raises_after_one_reinitialize(self):
        self.fake.always_404 = True
        with self.assertRaises(McpError):
            self.plugin.reader.call("ecoflow_get_status", {"sn": SN})
        self.assertEqual(self.fake.count("initialize"), 2)

    def test_token_never_reaches_an_exception_or_a_log(self):
        out = io.StringIO()
        self.fake.status_code = 500
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            with self.assertRaises(McpError) as refused:
                self.plugin.reader.call("ecoflow_get_status", {"sn": SN})
        self.assertNotIn(TOKEN, str(refused.exception))
        self.assertNotIn(TOKEN, out.getvalue())

        def broken(url, headers, body, timeout):
            raise OSError(f"connect failed with {headers['Authorization']}")

        plugin = self.make(self.root, transport=broken)
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            with self.assertRaises(McpError) as unreachable:
                plugin.writer.call("ecoflow_get_status", {"sn": SN}, timeout=5)
        self.assertNotIn(TOKEN, str(unreachable.exception))
        self.assertNotIn(TOKEN, out.getvalue())

    # ----- reads -----------------------------------------------------------

    def test_status_and_quotas_share_one_refresh_and_read_makes_no_call(self):
        self.plugin.refresh()
        self.assertEqual(self.fake.tool_calls, ["ecoflow_get_status", "ecoflow_get_quotas"])
        quota_args = [r["params"]["arguments"] for r in self.fake.requests
                      if r["method"] == "tools/call" and r["params"]["name"] == "ecoflow_get_quotas"]
        self.assertEqual(quota_args, [{"sn": SN, "keys": ["mppt.cfgAcXboost", "mppt.beepState", "mppt.cfgChgWatts",
                                                          "mppt.dcChgCurrent"]}])
        self.clock.advance(10)
        reading = self.plugin.read()
        self.assertEqual(len(self.fake.tool_calls), 2)  # read() makes no call of its own
        self.assertEqual(reading["age_s"], 10.0)
        self.clock.advance(120)
        self.assertIsNone(self.plugin.read()[MAX])  # past STALE_S the last good result reads None

    def test_each_setting_reads_its_live_value(self):
        reading = self.refresh_read()
        self.assertEqual({aid: reading[aid] for aid in LIVE_READING}, LIVE_READING)
        for aid in LIVE_READING:  # True == 1 in Python: the type is what keeps a boolean out of the readings
            self.assertIs(type(reading[aid]), int)

    def test_car_charger_reads_the_car_switch_not_the_dc_switch(self):
        self.fake.put("dc_output", 1)  # DC on, car off: the two switches must read apart
        reading = self.refresh_read()
        self.assertEqual((reading["car_charger"], reading["dc_output"]), (0, 1))

    def test_fresh_device_reads_named_fields_with_booleans_as_one_or_zero(self):
        reading = self.refresh_read()
        self.assertEqual(reading["online"], 1)
        self.assertEqual(reading["soc_percent"], 64)
        self.assertEqual(reading["data_age_seconds"], 3)
        self.assertIs(type(reading["backup_reserve_enabled"]), int)
        self.assertEqual(reading["backup_reserve_enabled"], 1)
        self.assertEqual(reading["dc_output_enabled"], 0)
        self.assertIsNone(reading.get("remaining_minutes"))  # a null status field is no reading at all

    def test_offline_or_stale_device_reads_none_for_every_value(self):
        self.fake.device["online"] = False
        reading = self.refresh_read()
        self.assertEqual(reading["online"], 0)
        self.assertIsNone(reading[MAX])
        self.assertIsNone(reading["soc_percent"])
        self.fake.device["online"] = True
        self.fake.device["data_age_seconds"] = 200
        self.clock.advance(20)
        reading = self.refresh_read()
        self.assertEqual(reading["online"], 1)
        self.assertIsNone(reading[MAX])
        self.assertIsNone(reading["soc_percent"])

    def test_floors_are_setting_minimums_and_ac_output_is_one(self):
        readings = {f"ecoflow/{k}": v for k, v in self.refresh_read().items()}  # the core prefixes reading keys
        self.assertEqual(self.plugin.floor("ac_output", readings), 1)
        self.assertEqual(self.plugin.floor(MAX, readings), 50)
        self.assertEqual(self.plugin.floor(MIN_D, readings), 0)
        self.assertEqual(self.plugin.floor("car_input_current_ma", readings), 4000)
        self.assertIsNone(self.plugin.floor("xboost", {"ecoflow/xboost": None}))

    # ----- writes ----------------------------------------------------------

    def test_each_setter_writes_its_own_setting_and_value(self):
        self.refresh_read()
        cases = {"ac_charge_watts": 1200, "xboost": 0, "car_charger": 1, "dc_output": 1, "quiet_mode": 1,
                 "car_input_current_ma": 6000, MAX: 90}
        for aid, value in cases.items():
            self.plugin.write(aid, value)
            self.assertEqual(self.sets(aid)[-1], {"sn": SN, "setting": aid, "value": value, "confirmed": True})
            self.assertEqual(self.fake.value(aid), value)

    def test_write_equal_to_the_mapped_current_value_sends_nothing(self):
        self.refresh_read()
        self.plugin.write("xboost", 1)
        self.plugin.write("ac_output", 1)
        self.plugin.write(MAX, 100)
        self.assertEqual(self.fake.set_calls, [])

    def test_unconfirmed_reply_is_retried_as_owner_active_not_a_fault(self):
        self.refresh_read()
        self.fake.confirm = False
        self.plugin.write("xboost", 0)  # sent, not confirmed: the write does not raise
        with self.assertRaises(OwnerActive) as refused:
            self.plugin.write("xboost", 0)
        self.assertIn("did not confirm", str(refused.exception))

    def test_charge_watts_and_car_current_round_to_allowed_steps(self):
        self.refresh_read()
        for value, want in ((1449, 1400), (1450, 1500), (200, 200)):
            self.plugin.write("ac_charge_watts", value)
            self.assertEqual(self.sets("ac_charge_watts")[-1]["value"], want)
        for value, want in ((5500, 6000), (5000, 4000), (7000, 6000), (8000, 8000)):
            self.plugin.write("car_input_current_ma", value)
            self.assertEqual(self.sets("car_input_current_ma")[-1]["value"], want)

    def test_ac_output_is_never_sent_as_zero(self):
        self.fake.put("ac_output", 0)
        self.refresh_read()
        self.plugin.write("ac_output", 0)
        self.assertEqual(self.sets("ac_output")[-1]["value"], 1)
        self.assertTrue(all(c["value"] != 0 for c in self.sets("ac_output")))

    def test_lowering_max_charge_under_reserve_moves_reserve_first(self):
        self.fake.device.update({"max_charge_soc_percent": 90, "backup_reserve_soc_percent": 80,
                                 "min_discharge_soc_percent": 10})
        self.refresh_read()
        self.hold(BACKUP)
        self.plugin.write(MAX, 60)
        self.assertEqual(self.set_log(), [(BACKUP, 60), (MAX, 60)])

    def test_reserve_above_max_charge_is_clamped_to_max_charge(self):
        self.fake.device.update({"max_charge_soc_percent": 90, "backup_reserve_soc_percent": 80})
        self.refresh_read()
        self.plugin.write(BACKUP, 95)
        self.assertEqual(self.set_log(), [(BACKUP, 90)])

    def test_discharge_above_reserve_minus_five_is_clamped_and_never_pushes_reserve(self):
        self.fake.device.update({"min_discharge_soc_percent": 10, "backup_reserve_soc_percent": 20})
        self.refresh_read()
        self.plugin.write(MIN_D, 30)
        self.assertEqual(self.set_log(), [(MIN_D, 15)])
        self.assertEqual(self.fake.value(BACKUP), 20)

    def test_lowering_reserve_below_discharge_plus_five_moves_discharge_down_first(self):
        self.fake.device.update({"min_discharge_soc_percent": 25, "backup_reserve_soc_percent": 60})
        self.refresh_read()
        self.hold(MIN_D)
        self.plugin.write(BACKUP, 20)
        self.assertEqual(self.set_log(), [(MIN_D, 15), (BACKUP, 20)])

    # ----- unreachable or offline device is an owner's absence -------------

    def test_write_with_unreachable_device_fails_on_the_send_and_surfaces_on_the_next_write(self):
        self.refresh_read()
        self.fake.status_code = 500
        self.plugin.write("xboost", 0)  # sent and failed: the write does not wait for the send
        with self.assertRaises(OwnerActive) as refused:
            self.plugin.write("xboost", 0)  # the failure surfaces here and the set is queued again
        self.assertIn("refused (HTTP 500)", str(refused.exception))
        self.assertEqual(self.fake.set_calls, [])

    def test_write_with_offline_device_raises_owner_active_and_sends_nothing(self):
        self.refresh_read()
        self.fake.device["online"] = False
        self.clock.advance(20)
        self.plugin.refresh()  # writes judge the device from the last refresh: the offline state must reach it
        with self.assertRaises(OwnerActive) as refused:
            self.plugin.write("xboost", 0)
        self.assertIn(SN, str(refused.exception))
        self.assertEqual(self.fake.set_calls, [])

    def test_release_with_unreachable_device_keeps_the_entry_until_confirmed(self):
        self.refresh_read()
        self.plugin.claim(MAX)
        self.plugin.write(MAX, 90)
        self.fake.status_code = 500
        self.plugin.release(MAX)  # queued; the send fails, so nothing is removed
        self.assertEqual(self.load_saved(), {MAX: 100})
        self.assertIn(MAX, self.plugin._claimed)
        self.fake.status_code = None
        with self.assertRaises(OwnerActive):
            self.plugin.release(MAX)  # the failure surfaces and the set is queued again
        self.plugin.release(MAX)
        self.assertEqual(self.load_saved(), {})
        self.assertEqual(self.fake.value(MAX), 100)

    def test_claim_without_token_raises_owner_active_and_sends_nothing(self):
        """Held redundantly: claim's own no-token check refuses, and McpClient.call's no-bearer check refuses the same
        way if claim's check is removed. Removing only one leaves this test green; both must go to turn it red."""
        plugin = self.make(self.root, token=None)
        with self.assertRaises(OwnerActive) as refused:
            plugin.claim(MAX)
        self.assertIn("no ecoflow-mcp bearer", str(refused.exception))
        self.assertEqual(self.fake.requests, [])

    def test_claim_with_offline_device_raises_owner_active_naming_it(self):
        self.fake.device["online"] = False
        with self.assertRaises(OwnerActive) as refused:
            self.plugin.claim(MAX)
        self.assertIn(SN, str(refused.exception))

    def test_claim_saves_prior_and_release_restores_it(self):
        self.refresh_read()
        self.plugin.claim(MAX)
        self.assertEqual(self.load_saved(), {MAX: 100})
        self.assertTrue(os.path.exists(os.path.join(self.root, "var", "lib", "boardctl", "ecoflow-saved.json")))
        self.plugin.write(MAX, 90)
        self.plugin.release(MAX)
        self.assertEqual(self.fake.value(MAX), 100)
        self.assertEqual(self.load_saved(), {})

    def test_prior_is_kept_across_a_restart(self):
        self.refresh_read()
        self.plugin.claim(MAX)
        self.fake.put(MAX, 90)
        self.clock.advance(60)
        again = self.make(self.root)
        again.refresh()
        again.claim(MAX)
        self.assertEqual(self.load_saved(), {MAX: 100})
        again.release(MAX)
        self.assertEqual(self.fake.value(MAX), 100)

    # ----- core level ------------------------------------------------------

    def test_core_run_claims_writes_and_releases_through_the_fake(self):
        core_dir = os.path.join(self.root, "core")
        os.makedirs(core_dir)
        keys = [PREFIX + MAX, PREFIX + "ac_output"]
        config = write_config(core_dir, keys, {PREFIX + MAX: 90, PREFIX + "ac_output": 0})
        core = Core(config)
        core.plugins["ecoflow"] = self.plugin
        core.plugin_enable("ecoflow", True, "test")
        self.tick(core)
        self.tick(core)
        self.assertIn(PREFIX + MAX, core.status()["claims"])
        self.assertEqual(self.fake.value(MAX), 90)
        core.shutdown()
        self.assertEqual(self.fake.value(MAX), 100)
        self.assertTrue(all(c["value"] != 0 for c in self.sets("ac_output")))
        self.assertEqual(self.load_saved(), {})

    def test_discharge_and_reserve_targets_settle_without_oscillating(self):
        core_dir = os.path.join(self.root, "pair")
        os.makedirs(core_dir)
        keys = [PREFIX + MIN_D, PREFIX + BACKUP]
        config = write_config(core_dir, keys, {PREFIX + MIN_D: 30, PREFIX + BACKUP: 20}, {"refresh_s": 1.0})
        core = Core(config)
        core.clock = self.clock
        core.plugins["ecoflow"] = self.plugin
        core.plugin_enable("ecoflow", True, "test")
        self.tick(core)
        self.clock.advance(20)
        self.tick(core)
        settled = len(self.fake.set_calls)
        for _ in range(3):
            self.clock.advance(20)
            self.tick(core)
        self.assertEqual(self.fake.value(MIN_D), 15)
        self.assertEqual(self.fake.value(BACKUP), 20)
        self.assertEqual(len(self.fake.set_calls), settled)  # no writes after the first settled tick
        journal = [e for e in journal_entries(core_dir) if e["event"] == "write" and e["key"] in keys]
        core.shutdown()  # after the checks: shutdown releases both keys back to their priors
        self.assertTrue(journal)
        for key in keys:
            self.assertEqual({e["new"] for e in journal if e["key"] == key}, {20})
            self.assertTrue(all(e["reason"] == "ok" for e in journal if e["key"] == key))

    def test_core_keeps_plugin_running_when_the_device_is_unreachable(self):
        core_dir = os.path.join(self.root, "retry")
        os.makedirs(core_dir)
        config = write_config(core_dir, [PREFIX + "xboost"], {PREFIX + "xboost": 0})
        core = Core(config)
        core.clock = self.clock
        core.plugins["ecoflow"] = self.plugin
        core.plugin_enable("ecoflow", True, "test")
        self.tick(core)
        self.assertEqual(self.fake.value("xboost"), 0)
        self.fake.status_code = 500
        self.clock.advance(130)  # the cache goes stale: the release meets OwnerActive, not a fault
        self.tick(core)
        self.tick(core)
        self.assertEqual(core.state["ecoflow"], "running")
        self.assertNotIn("ecoflow", core.errors)

    def test_read_returns_at_once_while_the_refresh_thread_is_blocked(self):
        gate = threading.Event()
        fake = self.fake

        def blocking(url, headers, body, timeout):
            if json.loads(body.decode()).get("method") == "tools/call":
                gate.wait(10)
            return fake(url, headers, body, timeout)

        plugin = EcoFlowPlugin(root=self.root, token=lambda: TOKEN, transport=blocking, clock=self.clock)
        self.addCleanup(plugin.stop)
        self.addCleanup(gate.set)
        plugin.actuators()  # starts the refresh thread
        started = time.monotonic()
        self.assertIsNone(plugin.read()[MAX])
        self.assertLess(time.monotonic() - started, 1.0)
        gate.set()
        deadline = time.monotonic() + 10
        while plugin.read()[MAX] is None and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(plugin.read()[MAX], 100)

    def test_refresh_requests_carry_ten_seconds_and_writes_five(self):
        self.refresh_read()
        self.plugin.write("xboost", 0)
        reads = [r["timeout"] for r in self.fake.requests
                 if r["method"] == "tools/call" and r["params"]["name"].startswith("ecoflow_get_")]
        writes = [r["timeout"] for r in self.fake.requests
                  if r["method"] == "tools/call" and r["params"]["name"] == "ecoflow_set_delta3_setting"]
        self.assertEqual(set(reads), {10})
        self.assertEqual(set(writes), {15})

    def test_release_in_sorted_order_restores_every_prior_through_a_claimed_partner(self):
        self.refresh_read()
        self.hold(MAX, BACKUP, MIN_D)
        self.plugin.write(MAX, 55)  # the claimed reserve moves down with it
        self.assertEqual(self.set_log(), [(BACKUP, 55), (MAX, 55)])
        for key in sorted([MAX, BACKUP, MIN_D]):  # the core releases in sorted key order
            self.plugin.release(key)
        self.assertEqual((self.fake.value(BACKUP), self.fake.value(MAX), self.fake.value(MIN_D)), (60, 100, 15))
        self.assertEqual(self.plugin._claimed, set())

    def test_claimed_key_written_past_an_unclaimed_partner_never_moves_it(self):
        self.fake.device["max_charge_soc_percent"] = 90
        self.refresh_read()
        self.hold(BACKUP)
        self.plugin.write(BACKUP, 95)
        self.assertEqual(self.set_log(), [(BACKUP, 90)])  # the reserve yields to the unclaimed max charge
        self.assertEqual(self.fake.value(MAX), 90)

    def test_release_never_moves_an_unclaimed_partner(self):
        self.fake.device["max_charge_soc_percent"] = 55
        self.refresh_read()
        self.hold(BACKUP)  # the max charge stays unclaimed
        self.plugin.write(BACKUP, 50)
        self.plugin.release(BACKUP)  # its prior 60 is above the unclaimed max 55: the reserve yields to 55
        self.assertEqual((self.fake.value(BACKUP), self.fake.value(MAX)), (55, 55))
        self.assertFalse(self.sets(MAX))

    def gated_plugin(self):
        """A plugin whose set calls block on a gate: the first set holds the send thread until the gate opens."""
        gate = threading.Event()
        fake = self.fake

        def slow_set(url, headers, body, timeout):
            if json.loads(body.decode()).get("params", {}).get("name") == "ecoflow_set_delta3_setting":
                gate.wait(10)
            return fake(url, headers, body, timeout)

        plugin = EcoFlowPlugin(root=self.root, token=lambda: TOKEN, transport=slow_set, clock=self.clock)
        self.addCleanup(plugin.stop)
        self.addCleanup(gate.set)
        self.wait_for(lambda: plugin.read()[MAX] is not None)  # the first read starts the threads
        return plugin, gate

    def test_write_queues_and_returns_while_the_send_is_blocked(self):
        plugin, gate = self.gated_plugin()
        started = time.monotonic()
        plugin.write("xboost", 0)  # its send blocks on the gate
        plugin.write(MAX, 90)      # queued behind it
        self.assertLess(time.monotonic() - started, 1.0)
        gate.set()
        self.wait_for(lambda: self.fake.value(MAX) == 90)

    def test_a_queued_write_replaced_by_a_later_write_of_its_key_is_dropped(self):
        plugin, gate = self.gated_plugin()
        plugin.write("xboost", 0)  # blocks in its send
        plugin.write(MAX, 90)
        plugin.write(MAX, 80)  # replaces the queued 90, which is never sent
        gate.set()
        self.wait_for(lambda: self.fake.value(MAX) == 80)
        self.assertEqual([c["value"] for c in self.sets(MAX)], [80])

    def test_a_timed_out_set_is_retried_as_owner_active(self):
        def timing_out(url, headers, body, timeout):
            if json.loads(body.decode()).get("params", {}).get("name") == "ecoflow_set_delta3_setting":
                raise TimeoutError("timed out")
            return self.fake(url, headers, body, timeout)

        plugin = self.make(self.root, transport=timing_out)
        plugin.refresh()
        plugin.write("xboost", 0)
        with self.assertRaises(OwnerActive) as refused:
            plugin.write("xboost", 0)
        self.assertIn("timed out", str(refused.exception))

if __name__ == "__main__":
    unittest.main()
