"""ecoflow plugin tests: a fake app route (HTTPS and a fake MQTT broker, in process), a fake clock, and fake credentials.
No network, no vault, no device."""
import base64
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
import types
import unittest
import uuid
from unittest import mock

from userspace.boardctl.plugin import Refused
from userspace.boardctl.core import Core
from userspace.boardctl.plugin import Actuator, OwnerActive, Plugin
from userspace.boardctl.plugins import ecoflow as eco
from userspace.boardctl.plugins.ecoflow import appapi
from userspace.boardctl.plugins.ecoflow import EcoFlowPlugin, mqtt
from userspace.boardctl.plugins.ecoflow.appapi import (VAULT_CONFIG, AppApi, AppApiError, setting_command,
                                                       vault_credentials)

PLUGINS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
PREFIX = "ecoflow/"
SN = "D361TEST00000001"  # a made-up DELTA 3 1500
EMAIL = "owner@example.invalid"
PASSWORD = "app-pw-" + uuid.uuid4().hex  # a fake made per run: never a real login, and unique for the leak checks
TOKEN = "TOKEN-DO-NOT-LEAK-7731"
BROKER_PASSWORD = "BROKER-DO-NOT-LEAK-8806"
CREDS = {"email": EMAIL, "password": PASSWORD}
UID = "4242"
HOST = "mqtt.ecoflow.com"
MAX, MIN_D, BACKUP = "max_charge_soc", "min_discharge_soc", "backup_reserve_soc"
ENABLED = ("ac_output", "dc_output", "car_charger")
# The device's live raw quota values (the DELTA 3 1500 state the fake answers latestQuotas with).
STATE = {"bms_emsStatus.maxChargeSoc": 100, "bms_emsStatus.minDsgSoc": 15, "bms_emsStatus.lcdShowSoc": 64,
         "bms_bmsStatus.soc": 64, "pd.bpPowerSoc": 60, "pd.watchIsConfig": 1, "mppt.cfgAcEnabled": 1,
         "mppt.cfgAcXboost": 1, "mppt.cfgAcOutVol": 120, "mppt.cfgAcOutFreq": 60, "mppt.cfgChgWatts": 1000,
         "mppt.chgPauseFlag": 0, "pd.carState": 0, "pd.dcOutState": 0, "mppt.beepState": 0,
         "mppt.dcChgCurrent": 8000, "pd.wattsOutSum": 210, "inv.outputWatts": 200,
         "pd.reserved.1": 0, "pd.acAutoOutConfig": 0, "pd.minAcoutSoc": 5, "pd.pvChgPrioSet": 0, "pd.lcdOffSec": 60,
         "pd.brightLevel": 255, "mppt.acStandbyMins": 0, "mppt.carStandbyMin": 0, "pd.standbyMin": 0}
# setting -> the raw key its readback reads (the readings of appapi.READINGS)
STATE_OF = {MAX: "bms_emsStatus.maxChargeSoc", MIN_D: "bms_emsStatus.minDsgSoc", BACKUP: "pd.bpPowerSoc",
            "ac_output": "mppt.cfgAcEnabled", "xboost": "mppt.cfgAcXboost", "ac_charge_watts": "mppt.cfgChgWatts",
            "car_charger": "pd.carState", "dc_output": "pd.dcOutState", "quiet_mode": "mppt.beepState",
            "car_input_current_ma": "mppt.dcChgCurrent"}
# (operateType, param key) -> the raw key the device holds it in, and -> the setting a change of it is
PARAM_STATE = {("upsConfig", "maxChgSoc"): "bms_emsStatus.maxChargeSoc",
               ("dsgCfg", "minDsgSoc"): "bms_emsStatus.minDsgSoc",
               ("watthConfig", "bpPowerSoc"): "pd.bpPowerSoc",
               ("watthConfig", "minDsgSoc"): "bms_emsStatus.minDsgSoc",
               ("watthConfig", "minChgSoc"): "bms_emsStatus.maxChargeSoc",
               ("watthConfig", "isConfig"): "pd.watchIsConfig",
               ("acOutCfg", "enabled"): "mppt.cfgAcEnabled", ("acOutCfg", "xboost"): "mppt.cfgAcXboost",
               ("acChgCfg", "chgWatts"): "mppt.cfgChgWatts", ("acChgCfg", "chgPauseFlag"): "mppt.chgPauseFlag",
               ("mpptCar", "enabled"): "pd.carState", ("dcOutCfg", "enabled"): "pd.dcOutState",
               ("quietMode", "enabled"): "mppt.beepState", ("dcChgCfg", "dcChgCfg"): "mppt.dcChgCurrent",
               ("bypassBan", "banBypassEn"): "pd.reserved.1", ("acAutoOutConfig", "acAutoOutConfig"): "pd.acAutoOutConfig",
               ("pvChangePrio", "pvChangeSet"): "pd.pvChgPrioSet", ("lcdCfg", "delayOff"): "pd.lcdOffSec",
               ("standbyTime", "standbyMins"): "mppt.acStandbyMins", ("carStandby", "standbyMins"): "mppt.carStandbyMin",
               ("standbyTime", "standbyMin"): "pd.standbyMin"}
SETTING_OF = {("upsConfig", "maxChgSoc"): MAX, ("dsgCfg", "minDsgSoc"): MIN_D,
              ("watthConfig", "bpPowerSoc"): BACKUP, ("acOutCfg", "enabled"): "ac_output",
              ("acOutCfg", "xboost"): "xboost", ("acChgCfg", "chgWatts"): "ac_charge_watts",
              ("mpptCar", "enabled"): "car_charger", ("dcOutCfg", "enabled"): "dc_output",
              ("quietMode", "enabled"): "quiet_mode", ("dcChgCfg", "dcChgCfg"): "car_input_current_ma",
              ("bypassBan", "banBypassEn"): "grid_bypass_disabled", ("acAutoOutConfig", "acAutoOutConfig"): "ac_always_on",
              ("pvChangePrio", "pvChangeSet"): "solar_charge_priority", ("watthConfig", "isConfig"): "backup_reserve_enabled",
              ("lcdCfg", "delayOff"): "screen_timeout_seconds", ("standbyTime", "standbyMins"): "ac_timeout_minutes",
              ("carStandby", "standbyMins"): "car_timeout_minutes", ("standbyTime", "standbyMin"): "unit_timeout_minutes"}
# The live values the plugin must read back (the same names as before the transport change).
LIVE_READING = {MAX: 100, MIN_D: 15, BACKUP: 60, "ac_output": 1, "dc_output": 0, "car_charger": 0, "xboost": 1,
                "quiet_mode": 0, "ac_charge_watts": 1000, "car_input_current_ma": 8000}


def _read_str(body, pos):
    (n,) = mqtt.struct.unpack(">H", body[pos:pos + 2])
    return body[pos + 2:pos + 2 + n].decode("utf-8"), pos + 2 + n


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class FakeSocket:
    """The broker end of one TLS socket: each packet the client sends is answered as it arrives."""

    def __init__(self, cloud):
        self.cloud = cloud
        self.out = b""

    def settimeout(self, seconds):
        pass

    def sendall(self, data):
        if self.cloud.drop_publish and data[0] >> 4 == mqtt.PUBLISH:
            raise OSError("connection reset")
        packets, _ = mqtt.split_packets(data)
        for first, body in packets:
            self._handle(first, body)

    def recv(self, n):
        if not self.out:
            raise socket.timeout("timed out")  # nothing arrived: the client's wait runs out at once
        chunk, self.out = self.out[:n], self.out[n:]
        return chunk

    def close(self):
        pass

    def _handle(self, first, body):
        kind, cloud = first >> 4, self.cloud
        if kind == mqtt.CONNECT:
            client_id, pos = _read_str(body, 10)
            username, pos = _read_str(body, pos)
            password, _ = _read_str(body, pos)
            cloud.connects.append((client_id, username, password))
            self.out += bytes([0x20, 0x02, 0x00, 5 if cloud.fail_connect else 0])  # 5 = not authorised
        elif kind == mqtt.SUBSCRIBE:
            self.out += mqtt._packet(0x90, body[:2] + b"\x01")
        elif kind == mqtt.PUBLISH:
            topic, payload, pid = mqtt.publish_fields(first, body)
            doc = json.loads(payload.decode())
            cloud.published.append((topic, doc))
            self.out += mqtt.puback_packet(pid)
            for reply_topic, reply in cloud.answer(topic, doc):
                self.out += mqtt._packet(0x30, mqtt._str(reply_topic) + json.dumps(reply).encode())


class FakeCloud:
    """The app route in process: HTTPS sign-in and certification, and an MQTT broker that answers latestQuotas and
    set requests from one device's state. Records every request so the tests can read the payloads."""

    def __init__(self):
        self.quotas = dict(STATE)
        self.device_online = True
        self.token = None
        self.logins = 0
        self.login_bodies = []
        self.login_status = None
        self.http_calls = []
        self.http_error = None
        self.broker_port = 8883
        self.connects = []
        self.fail_connect = False
        self.published = []  # (topic, decoded payload) of every MQTT publish
        self.set_calls = []  # {"sn", "setting", "value", "confirmed"} for every set the device received
        self.confirm = True  # the device applies a set
        self.mute = False    # no reply to anything, nothing applied: an unreachable device
        self.silent_sets = False  # sets are applied but their set_reply never comes
        self.drop_publish = False
        self.gate_reads = None
        self.gate_sets = None
        self.throttle = []     # statuses of the next HTTPS answers, when they are throttled
        self.retry_after = None
        self.opens = 0         # MQTT connections opened
        self.set_requests = 0  # set publishes the device has answered (counted under set_cond)
        self.set_cond = threading.Condition()
        self.set_entered = threading.Event()  # a set has reached the device and may be held there
        self.stale_get = False  # the next get is answered after a reply with another operateType, first on the wire
        self.no_id_get = False  # get replies carry no request id

    def expire(self):
        self.token = None

    def value(self, setting):
        return self.quotas[STATE_OF[setting]]

    def put(self, setting, value):
        self.quotas[STATE_OF[setting]] = bool(value) if setting in ENABLED else value

    def last_set(self):
        return [doc for topic, doc in self.published if topic.endswith("/set")][-1]

    def http(self, method, url, headers, body, timeout):
        if self.throttle:  # the next answers are 429 or 503 with the Retry-After header
            self.http_calls.append(url.split("?")[0].rsplit("/", 1)[-1])
            return self.throttle.pop(0), "", self.retry_after
        status, text = self._http_raw(method, url, headers, body, timeout)
        return status, text, None

    def _http_raw(self, method, url, headers, body, timeout):
        self.http_calls.append(url.split("?")[0].rsplit("/", 1)[-1])
        if self.http_error is not None:
            raise self.http_error
        if url.endswith("/auth/login"):
            self.logins += 1
            doc = json.loads(body.decode())
            self.login_bodies.append(doc)
            if self.login_status is not None:
                return self.login_status, ""
            if doc["password"] != base64.b64encode(PASSWORD.encode()).decode():
                return 401, ""
            self.token = f"{TOKEN}-{self.logins}"
            return 200, json.dumps({"code": "0", "message": "Success",
                                    "data": {"token": self.token, "user": {"userId": int(UID)}}})
        if self.token is None or headers.get("Authorization") != f"Bearer {self.token}":
            return 401, ""
        return 200, json.dumps({"code": "0", "message": "Success", "data": {
            "url": HOST, "port": self.broker_port, "certificateAccount": "ACC-1",
            "certificatePassword": BROKER_PASSWORD}})

    def open(self, host, port, timeout):
        self.opens += 1
        return FakeSocket(self)

    def answer(self, topic, doc):
        leaf = topic.rsplit("/", 1)[-1]
        base = topic[:-len(leaf)]
        if leaf == "get":
            if self.gate_reads is not None:
                self.gate_reads.wait(10)
            if self.mute:
                return []
            data = {"online": 1 if self.device_online else 0,
                    "quotaMap": dict(self.quotas) if self.device_online else {}}
            reply = {"operateType": "latestQuotas", "data": data}
            if not self.no_id_get:
                reply["id"] = doc["id"]  # the fixture in ecoflow_test.go:258 echoes the request id; hub.go:553 ignores it
            replies = [(base + "get_reply", reply)]
            if self.stale_get:  # an earlier reply with another operateType, first on the wire: ignored by operateType
                stale = {"id": "stale-0", "operateType": "otherQuotas",
                         "data": {"online": 1, "quotaMap": {"bms_emsStatus.maxChargeSoc": 1}}}
                replies.insert(0, (base + "get_reply", stale))
            return replies
        if leaf == "set":
            self.set_entered.set()
            if self.gate_sets is not None:
                self.gate_sets.wait(10)
            if self.mute:
                return []
            self._apply(doc)
            with self.set_cond:
                self.set_requests += 1
                self.set_cond.notify_all()
            if self.silent_sets:
                return []
            return [(base + "set_reply", {"id": doc["id"], "operateType": doc["operateType"], "data": {"ack": 0}})]
        return []

    def wait_for_sets(self, count):
        """Blocks until the device has answered count set publishes: an event, not a clock (the 10 s is a bound only)."""
        with self.set_cond:
            return self.set_cond.wait_for(lambda: self.set_requests >= count, timeout=10)

    def _apply(self, doc):
        op = doc["operateType"]
        changes = [(k, v) for k, v in doc["params"].items()
                   if (op, k) in PARAM_STATE and self.quotas[PARAM_STATE[(op, k)]] != v]
        for key, value in changes:
            if (op, key) in SETTING_OF:
                self.set_calls.append({"sn": SN, "setting": SETTING_OF[(op, key)], "value": value,
                                       "confirmed": self.confirm})
        if self.confirm:
            for key, value in changes:
                self.quotas[PARAM_STATE[(op, key)]] = value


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


def topic(leaf):
    return f"/app/{UID}/{SN}/thing/property/{leaf}"


class ProbePlugin(Plugin):
    """A second plugin in the same core: it records its claim, write, release and stop calls, nothing else."""

    name = "probe"
    default_enabled = False

    def __init__(self):
        self.calls = []

    def actuators(self):
        return [Actuator("x", "", 0, 10, "handback", untargeted="hold")]

    def read(self):
        return {"x": 5, "online": 1}

    def floor(self, aid, readings):
        return 0

    def claim(self, aid):
        self.calls.append(("claim", aid))

    def write(self, aid, value):
        self.calls.append(("write", aid, value))

    def release(self, aid):
        self.calls.append(("release", aid))

    def stop(self):
        self.calls.append(("stop",))


class EcoFlowTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ecoflow")
        self.addCleanup(shutil.rmtree, self.root, True)
        # The tests never read the operator's vault: vault_secrets.core is replaced by a stub for each test.
        stub = types.ModuleType("vault_secrets.core")
        stub.get_secret_value = lambda name: None
        previous = sys.modules.get("vault_secrets.core")
        sys.modules["vault_secrets.core"] = stub

        def restore():
            if previous is None:
                sys.modules.pop("vault_secrets.core", None)
            else:
                sys.modules["vault_secrets.core"] = previous
        self.addCleanup(restore)
        # vault_credentials may set NVAULT_CONFIG: each test gets its own environment, restored afterwards, so no
        # other module sees a variable this one set.
        environ = mock.patch.dict(os.environ)
        environ.start()
        self.addCleanup(environ.stop)
        self.fake = FakeCloud()
        self.clock = FakeClock()
        self.sleeps = []
        self.plugin = self.make(self.root)

    def stop_threads(self, plugin):
        """Stops the plugin's threads and waits for them, so no worker writes into the temp root after cleanup."""
        plugin.stop()
        for thread in (plugin._thread, getattr(plugin, "_sender", None)):
            if thread is not None:
                thread.join(10)

    def settle(self, plugin, seconds=10):
        """Waits for a threaded plugin's queue to empty: a state bound, never a send count."""
        deadline = time.monotonic() + seconds
        while plugin._pending and time.monotonic() < deadline:
            time.sleep(0.01)

    def sleep(self, seconds):
        self.sleeps.append(seconds)  # the limiter and Retry-After waits: recorded, and they move the fake clock
        self.clock.advance(seconds)

    def cloud(self, login=True, readback_poll=0):
        creds = CREDS if login else None
        return AppApi(credentials=lambda: creds, http=self.fake.http, opener=self.fake.open,
                      readback_poll=readback_poll, clock=self.clock, sleep=self.sleep)

    def make(self, root, login=True, cloud=None, threaded=False):
        return EcoFlowPlugin(root=root, cloud=cloud or self.cloud(login), clock=self.clock, threaded=threaded, serial=SN)

    def refresh_read(self):
        self.plugin.refresh()
        return self.plugin.read()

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
        path = os.path.join(self.root, eco.SAVED.format(serial=SN))
        if not os.path.exists(path):
            return {}
        with open(path) as f:
            return json.load(f)

    # ----- sign-in, token reuse, certification -----------------------------

    def test_sign_in_sends_the_base64_password_with_scene_and_user_type(self):
        """api.go:333-338: the password travels base64-encoded, with scene IOT_APP and userType ECOFLOW."""
        self.refresh_read()
        body = self.fake.login_bodies[0]
        self.assertEqual(body, {"email": EMAIL, "password": base64.b64encode(PASSWORD.encode()).decode(),
                                "scene": "IOT_APP", "userType": "ECOFLOW"})

    def test_token_and_broker_are_reused_across_refreshes(self):
        """api.go token reuse: one sign-in and one certification serve every later read."""
        self.refresh_read()
        self.clock.advance(20)
        self.refresh_read()
        self.assertEqual(self.fake.logins, 1)
        self.assertEqual(self.fake.http_calls, ["login", "certification"])

    def test_stale_token_signs_in_once_and_retries(self):
        self.refresh_read()
        self.fake.mute = True  # the broker goes silent: the held session fails, is dropped and backs off
        self.assertFalse(self.plugin.refresh())
        self.fake.mute = False
        self.fake.expire()  # the token is now stale: the next certification is refused once
        self.clock.advance(20)
        self.assertTrue(self.plugin.refresh())
        self.assertEqual(self.fake.logins, 2)

    def test_login_refusal_is_not_retried(self):
        self.fake.login_status = 401
        with self.assertRaises(AppApiError):
            self.cloud().read_quotas(SN)
        self.assertEqual(self.fake.logins, 1)  # a rejected sign-in is never retried in a loop

    def test_secrets_never_reach_an_exception(self):
        self.fake.http_error = OSError(f"connect refused, request carried {PASSWORD} {TOKEN}")
        with self.assertRaises(AppApiError) as refused:
            self.cloud().read_quotas(SN)
        self.assertNotIn(PASSWORD, str(refused.exception))
        self.assertNotIn(TOKEN, str(refused.exception))
        self.fake.http_error = None
        self.fake.fail_connect = True
        with self.assertRaises(AppApiError) as broker:
            self.cloud().read_quotas(SN)
        self.assertNotIn(BROKER_PASSWORD, str(broker.exception))
        self.assertNotIn(PASSWORD, str(broker.exception))

    def test_claim_without_login_raises_owner_active_and_sends_nothing(self):
        plugin = self.make(self.root, login=False)
        with self.assertRaises(OwnerActive) as refused:
            plugin.claim(MAX)
        self.assertIn("no EcoFlow app login in the board-center vault", str(refused.exception))
        self.assertEqual((self.fake.http_calls, self.fake.published), ([], []))

    def test_certification_must_name_an_ecoflow_broker_on_port_8883(self):
        """api.go:115-120: only a host under ecoflow.com on port 8883 is accepted."""
        self.fake.broker_port = 1883
        with self.assertRaises(AppApiError) as refused:
            self.cloud().read_quotas(SN)
        self.assertIn("unexpected broker", str(refused.exception))

    # ----- MQTT client -------------------------------------------------------

    def test_mqtt_session_connects_subscribes_publishes_and_reads_the_reply(self):
        session = mqtt.Session(self.fake.open(HOST, 8883, 15), 15)
        session.connect(f"ANDROID_TEST_{UID}", "ACC-1", BROKER_PASSWORD)
        session.subscribe(topic("get_reply"))
        session.publish(topic("get"), json.dumps({"from": "HomeAssistant", "id": "9", "version": "1.1",
                                                  "moduleType": 0, "operateType": "latestQuotas",
                                                  "params": {}}).encode())
        reply = session.wait_for(topic("get_reply"), lambda doc: doc.get("operateType") == "latestQuotas", 10)
        session.close()
        self.assertEqual(self.fake.connects, [(f"ANDROID_TEST_{UID}", "ACC-1", BROKER_PASSWORD)])
        self.assertEqual(reply["data"]["online"], 1)
        self.assertEqual(self.fake.published[0][0], topic("get"))

    def test_mqtt_connect_refusal_names_the_code_and_no_password(self):
        self.fake.fail_connect = True
        session = mqtt.Session(self.fake.open(HOST, 8883, 15), 15)
        with self.assertRaises(mqtt.MqttError) as refused:
            session.connect("ANDROID_TEST", "ACC-1", BROKER_PASSWORD)
        self.assertIn("code 5", str(refused.exception))
        self.assertNotIn(BROKER_PASSWORD, str(refused.exception))

    def test_mqtt_reply_wait_times_out_as_a_transport_error(self):
        self.fake.mute = True
        session = mqtt.Session(self.fake.open(HOST, 8883, 15), 15)
        session.connect("ANDROID_TEST", "ACC-1", BROKER_PASSWORD)
        with self.assertRaises(mqtt.MqttError) as timed_out:
            session.wait_for(topic("get_reply"), lambda doc: True, 1)
        self.assertIsInstance(timed_out.exception, mqtt.MqttTimeout)

    def test_mqtt_packets_carry_long_lengths_and_publish_fields(self):
        packet = mqtt.publish_packet(7, "/app/t", b"x" * 300)
        packets, rest = mqtt.split_packets(packet)
        self.assertEqual((len(packets), rest), (1, b""))
        first, body = packets[0]
        self.assertEqual(mqtt.publish_fields(first, body), ("/app/t", b"x" * 300, 7))
        self.assertEqual(mqtt.connect_packet("c", "u", "p")[0], 0x10)

    # ----- reads -----------------------------------------------------------

    def test_status_and_quotas_share_one_refresh_and_read_makes_no_call(self):
        self.plugin.refresh()
        self.assertEqual([t for t, _ in self.fake.published].count(topic("get")), 1)
        self.clock.advance(10)
        reading = self.plugin.read()
        self.assertEqual(len(self.fake.published), 1)  # read() makes no call of its own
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

    def test_named_fields_read_from_the_family_keys_as_one_or_zero(self):
        reading = self.refresh_read()
        self.assertEqual(reading["online"], 1)
        self.assertEqual(reading["soc_percent"], 64)  # bms_emsStatus.lcdShowSoc
        self.assertEqual(reading["data_age_seconds"], 0)
        self.assertEqual(reading["backup_reserve_enabled"], 1)  # the real value of pd.watchIsConfig, outside its range
        self.assertEqual(reading["dc_output_enabled"], 0)
        self.assertIsNone(reading.get("remaining_minutes"))  # a key the device did not report is no reading

    def test_soc_over_cap_is_charge_minus_the_charge_limit(self):
        self.assertEqual(self.refresh_read()["soc_over_cap"], 64 - 100)  # lcdShowSoc 64, maxChargeSoc 100
        self.fake.quotas["bms_emsStatus.maxChargeSoc"] = 60
        self.fake.quotas["bms_emsStatus.lcdShowSoc"] = 99
        self.assertEqual(self.refresh_read()["soc_over_cap"], 39)

    def test_soc_over_cap_is_none_when_either_reading_is_lost(self):
        del self.fake.quotas["bms_emsStatus.lcdShowSoc"]
        self.assertIsNone(self.refresh_read()["soc_over_cap"])
        self.fake.device_online = False
        self.assertIsNone(self.refresh_read()["soc_over_cap"])

    def test_soc_over_cap_reads_none_with_no_device_record(self):
        self.assertIsNone(self.plugin.read()["soc_over_cap"])

    def test_array_keys_flatten_to_element_names(self):
        """sanitize.go:70-93: element 1 of pd.reserved is the grid bypass state."""
        self.fake.quotas["pd.reserved"] = [1, 0]  # element 1 is 0: inside the grid range 0..1, so it reads
        self.assertEqual(self.refresh_read()["grid_bypass_disabled"], 0)

    def test_offline_device_reads_none_for_every_value(self):
        self.fake.device_online = False
        reading = self.refresh_read()
        self.assertEqual(reading["online"], 0)
        self.assertIsNone(reading[MAX])
        self.assertIsNone(reading["soc_percent"])
        self.fake.device_online = True
        reading = self.refresh_read()
        self.assertEqual((reading["online"], reading[MAX]), (1, 100))

    def test_floors_are_setting_minimums(self):
        readings = {f"ecoflow/{k}": v for k, v in self.refresh_read().items()}  # the core prefixes reading keys
        for aid in ("ac_output", "ac_always_on", "grid_bypass_disabled", "ac_timeout_minutes", "unit_timeout_minutes"):
            self.assertEqual(self.plugin.floor(aid, readings), 0, aid)
        self.assertEqual(self.plugin.floor(MAX, readings), 50)
        self.assertEqual(self.plugin.floor(MIN_D, readings), 0)
        self.assertEqual(self.plugin.floor("car_input_current_ma", readings), 4000)
        self.assertIsNone(self.plugin.floor("xboost", {"ecoflow/xboost": None}))

    # ----- writes: the MQTT payload of each setting -------------------------

    def last_set(self):
        return self.fake.last_set()

    def test_each_setting_sends_the_ecoflow_mcp_payload(self):
        """The expected payloads are written from ecoflow-mcp's rows; the Go line is cited beside each case."""
        self.refresh_read()
        cases = [
            (BACKUP, 50, 1, "watthConfig", {"isConfig": 1, "bpPowerSoc": 50, "minDsgSoc": 15, "minChgSoc": 100}),
            (MIN_D, 10, 2, "dsgCfg", {"minDsgSoc": 10}),  # riversettings.go:88-93
            (MAX, 90, 2, "upsConfig", {"maxChgSoc": 90}),  # riversettings.go:79-86
            ("xboost", 0, 5, "acOutCfg", {"xboost": 0, "enabled": 1, "out_voltage": -1, "out_freq": 255}),  # :122-130
            ("ac_charge_watts", 1200, 5, "acChgCfg", {"chgWatts": 1200, "chgPauseFlag": 0}),  # :131-142
            ("car_charger", 1, 5, "mpptCar", {"enabled": 1}),  # riversettings.go:143-144
            ("dc_output", 1, 1, "dcOutCfg", {"enabled": 1}),  # riversettings.go:145-146
            ("quiet_mode", 1, 5, "quietMode", {"enabled": 1}),  # riversettings.go:147-148, delta3settings.go:132
            ("car_input_current_ma", 6000, 5, "dcChgCfg", {"dcChgCfg": 6000}),  # riversettings.go:151-152
        ]
        self.hold(*(case[0] for case in cases))
        for setting, value, module, op, params in cases:
            self.plugin.write(setting, value)
            doc = self.last_set()
            self.assertEqual((doc["moduleType"], doc["operateType"], doc["params"]), (module, op, params), setting)
            self.assertEqual((doc["from"], doc["version"]), ("HomeAssistant", "1.0"), setting)  # hub.go:37

    def test_each_setter_writes_its_own_setting_and_value(self):
        self.refresh_read()
        cases = {"ac_charge_watts": 1200, "xboost": 0, "car_charger": 1, "dc_output": 1, "quiet_mode": 1,
                 "car_input_current_ma": 6000, MAX: 90}
        self.hold(*cases)
        for aid, value in cases.items():
            self.plugin.write(aid, value)
            self.assertEqual(self.sets(aid)[-1], {"sn": SN, "setting": aid, "value": value, "confirmed": True})
            self.assertEqual(self.fake.value(aid), value)

    def test_write_equal_to_the_mapped_current_value_sends_nothing(self):
        self.refresh_read()
        self.hold("xboost", "ac_output", MAX)
        self.plugin.write("xboost", 1)
        self.plugin.write("ac_output", 1)
        self.plugin.write(MAX, 100)
        self.assertEqual(self.fake.set_calls, [])

    def test_unconfirmed_reply_is_retried_as_owner_active_not_a_fault(self):
        self.refresh_read()
        self.fake.confirm = False
        self.hold("xboost")
        self.plugin.write("xboost", 0)  # sent, not confirmed by the readback: the write does not raise
        with self.assertRaises(OwnerActive) as refused:
            self.plugin.write("xboost", 0)
        self.assertIn("did not confirm", str(refused.exception))

    def test_charge_watts_and_car_current_round_to_allowed_steps(self):
        self.refresh_read()
        self.hold("ac_charge_watts", "car_input_current_ma")
        for value, want in ((1449, 1400), (1450, 1500), (200, 200)):
            self.plugin.write("ac_charge_watts", value)
            self.assertEqual(self.sets("ac_charge_watts")[-1]["value"], want)
        for value, want in ((5500, 6000), (5000, 4000), (7000, 6000), (8000, 8000)):
            self.plugin.write("car_input_current_ma", value)
            self.assertEqual(self.sets("car_input_current_ma")[-1]["value"], want)

    # ----- pair planner ----------------------------------------------------

    def test_lowering_max_charge_under_reserve_moves_reserve_first(self):
        self.fake.put(MAX, 90)
        self.fake.put(BACKUP, 80)
        self.fake.put(MIN_D, 10)
        self.refresh_read()
        self.hold(BACKUP, MAX)
        self.plugin.write(MAX, 60)
        self.assertEqual(self.set_log(), [(BACKUP, 60), (MAX, 60)])

    def test_reserve_above_max_charge_is_clamped_to_max_charge(self):
        self.fake.put(MAX, 90)
        self.fake.put(BACKUP, 80)
        self.refresh_read()
        self.hold(BACKUP)
        self.plugin.write(BACKUP, 95)
        self.assertEqual(self.set_log(), [(BACKUP, 90)])

    def test_discharge_above_reserve_minus_five_is_clamped_and_never_pushes_reserve(self):
        self.fake.put(MIN_D, 10)
        self.fake.put(BACKUP, 20)
        self.refresh_read()
        self.hold(MIN_D)
        self.plugin.write(MIN_D, 30)
        self.assertEqual(self.set_log(), [(MIN_D, 15)])
        self.assertEqual(self.fake.value(BACKUP), 20)

    def test_lowering_reserve_below_discharge_plus_five_moves_discharge_down_first(self):
        self.fake.put(MIN_D, 25)
        self.fake.put(BACKUP, 60)
        self.refresh_read()
        self.hold(MIN_D, BACKUP)
        self.plugin.write(BACKUP, 20)
        self.assertEqual(self.set_log(), [(MIN_D, 15), (BACKUP, 20)])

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

    def test_claimed_key_written_past_an_unclaimed_partner_never_moves_it(self):
        self.fake.put(MAX, 90)
        self.refresh_read()
        self.hold(BACKUP)
        self.plugin.write(BACKUP, 95)
        self.assertEqual(self.set_log(), [(BACKUP, 90)])  # the reserve yields to the unclaimed max charge
        self.assertEqual(self.fake.value(MAX), 90)

    def test_release_never_moves_an_unclaimed_partner(self):
        self.fake.put(MAX, 55)
        self.refresh_read()
        self.hold(BACKUP)  # the max charge stays unclaimed
        self.plugin.write(BACKUP, 50)
        self.plugin.release(BACKUP)  # its prior 60 is above the unclaimed max 55: the reserve yields to 55
        self.assertEqual((self.fake.value(BACKUP), self.fake.value(MAX)), (55, 55))
        self.assertFalse(self.sets(MAX))

    def test_release_in_sorted_order_yields_each_restore_to_a_claimed_partner(self):
        self.refresh_read()
        self.hold(MAX, BACKUP, MIN_D)
        self.plugin.write(MAX, 55)  # the claimed reserve moves down with it
        self.assertEqual(self.set_log(), [(BACKUP, 55), (MAX, 55)])
        for key in sorted([MAX, BACKUP, MIN_D]):  # the core releases in sorted key order
            self.plugin.release(key)
        self.assertEqual((self.fake.value(BACKUP), self.fake.value(MAX), self.fake.value(MIN_D)), (60, 100, 15))
        self.assertEqual(self.plugin._claimed, set())

    # ----- failures: an unreachable or offline device is an owner's absence --

    def test_write_with_unreachable_device_fails_on_the_send_and_surfaces_on_the_next_write(self):
        self.refresh_read()
        self.hold("xboost")
        self.fake.mute = True
        self.plugin.write("xboost", 0)  # sent and failed: the write does not wait for the send
        with self.assertRaises(OwnerActive) as refused:
            self.plugin.write("xboost", 0)  # the failure surfaces here and the set is queued again
        self.assertIn("timed out", str(refused.exception))
        self.assertEqual(self.fake.set_calls, [])

    def test_write_with_offline_device_raises_owner_active_and_sends_nothing(self):
        self.refresh_read()
        self.fake.device_online = False
        self.clock.advance(20)
        self.plugin.refresh()  # writes judge the device from the last refresh: the offline state must reach it
        with self.assertRaises(OwnerActive) as refused:
            self.plugin.write("xboost", 0)
        self.assertIn(SN, str(refused.exception))
        self.assertEqual(self.fake.set_calls, [])

    def test_write_with_a_dropped_send_surfaces_the_failure_on_the_next_write(self):
        self.refresh_read()
        self.hold("xboost")
        self.fake.drop_publish = True
        self.plugin.write("xboost", 0)
        with self.assertRaises(OwnerActive) as refused:
            self.plugin.write("xboost", 0)
        self.assertIn("send failed", str(refused.exception))

    def test_release_with_unreachable_device_keeps_the_entry_until_confirmed(self):
        self.refresh_read()
        self.plugin.claim(MAX)
        self.plugin.write(MAX, 90)
        self.fake.mute = True
        self.plugin.release(MAX)  # queued; the send fails, so nothing is removed
        self.assertEqual(self.load_saved(), {MAX: 100})
        self.assertIn(MAX, self.plugin._due)
        self.fake.mute = False
        self.clock.advance(400)  # the dropped session's backoff has passed
        self.plugin.refresh()    # a reconnect; without it the cached device record is older than STALE_S
        self.assertEqual(self.plugin.retry_releases(), 1)  # the restore pass sends it again, and it lands
        self.assertEqual(self.load_saved(), {})
        self.assertEqual(self.fake.value(MAX), 100)

    def test_claim_with_offline_device_raises_owner_active_naming_it(self):
        self.fake.device_online = False
        self.plugin.refresh()
        with self.assertRaises(OwnerActive) as refused:
            self.plugin.claim(MAX)
        self.assertIn(SN, str(refused.exception))

    def test_claim_saves_prior_and_release_restores_it(self):
        self.refresh_read()
        self.plugin.claim(MAX)
        self.assertEqual(self.load_saved(), {MAX: 100})
        self.assertTrue(os.path.exists(os.path.join(self.root, "var", "lib", "boardctl", f"ecoflow-saved-{SN}.json")))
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
        self.assertEqual(self.load_saved(), {})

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
        self.fake.mute = True
        self.clock.advance(130)  # the cache goes stale: the release meets OwnerActive, not a fault
        self.tick(core)
        self.tick(core)
        self.assertEqual(core.state["ecoflow"], "running")
        self.assertNotIn("ecoflow", core.errors)

    def test_read_returns_at_once_while_the_refresh_thread_is_blocked(self):
        gate = threading.Event()
        self.fake.gate_reads = gate
        plugin = EcoFlowPlugin(root=self.root, cloud=self.cloud(), clock=self.clock, serial=SN)
        self.addCleanup(self.stop_threads, plugin)
        self.addCleanup(gate.set)
        self.assertIsNone(plugin.read()[MAX])  # starts the refresh thread, whose read is held at the gate
        gate.set()
        self.assertTrue(plugin.refresh())
        self.assertEqual(plugin.read()[MAX], 100)

    def test_refresh_waits_ten_seconds_and_writes_wait_fifteen(self):
        seen = []
        real = mqtt.Session.wait_for

        def spy(session, wait_topic, predicate, timeout, *decode):
            seen.append((wait_topic.rsplit("/", 1)[-1], timeout))
            return real(session, wait_topic, predicate, timeout, *decode)

        with mock.patch.object(mqtt.Session, "wait_for", spy):
            self.refresh_read()
            refresh_waits = list(seen)
            self.plugin.claim("xboost")
            self.plugin.write("xboost", 0)
        self.assertEqual(refresh_waits, [("get_reply", eco.READ_TIMEOUT_S)])  # the refresh's one reply wait
        self.assertIn(("set_reply", eco.WRITE_TIMEOUT_S), seen)
        self.assertEqual((eco.READ_TIMEOUT_S, eco.WRITE_TIMEOUT_S), (10, 15))

    def test_release_wait_fits_the_shutdown_budget(self):
        """Shutdown terms against TimeoutStopSec=20: cpu-freq 3.72 s + the xe-b70 restore and its reap + this wait + 0.05 s
        pacing, with at least 1 s left for the unbounded sysfs and NVML I/O."""
        from userspace.boardctl.plugins import xe_b70
        self.assertEqual(eco.RELEASE_WAIT_S, 9)
        self.assertLessEqual(3.72 + xe_b70.RESTORE_TIMEOUT_S + xe_b70.REAP_S + eco.RELEASE_WAIT_S + 0.05, 19)

    def gated_plugin(self):
        """A plugin whose set calls block on a gate: the first set holds the send thread until the gate opens."""
        gate = threading.Event()
        self.fake.gate_sets = gate
        plugin = EcoFlowPlugin(root=self.root, cloud=self.cloud(), clock=self.clock, serial=SN)
        self.addCleanup(self.stop_threads, plugin)
        self.addCleanup(gate.set)
        plugin.read()  # starts the threads
        self.assertTrue(plugin.refresh())
        return plugin, gate

    def test_write_queues_and_returns_while_the_send_is_blocked(self):
        plugin, gate = self.gated_plugin()
        plugin.claim("xboost")
        plugin.claim(MAX)
        plugin.write("xboost", 0)  # its send blocks on the gate
        plugin.write(MAX, 90)      # queued behind it: both writes returned while the send is held
        self.assertEqual(self.fake.set_requests, 0)
        gate.set()
        self.assertTrue(self.fake.wait_for_sets(2))
        self.assertEqual(self.fake.value(MAX), 90)

    def test_a_queued_write_replaced_by_a_later_write_of_its_key_is_dropped(self):
        plugin, gate = self.gated_plugin()
        plugin.claim("xboost")
        plugin.claim(MAX)
        plugin.write("xboost", 0)  # blocks in its send
        plugin.write(MAX, 90)
        plugin.write(MAX, 80)  # replaces the queued 90, which is never sent
        gate.set()
        self.assertTrue(self.fake.wait_for_sets(2))  # the xboost set and the 80: the 90 is never sent
        self.assertEqual([c["value"] for c in self.sets(MAX)], [80])

    def test_a_timed_out_set_is_retried_as_owner_active(self):
        self.refresh_read()
        self.fake.confirm = False
        self.fake.silent_sets = True  # sent, no set_reply, and the readback shows nothing changed
        self.hold("xboost")
        self.plugin.write("xboost", 0)
        with self.assertRaises(OwnerActive) as refused:
            self.plugin.write("xboost", 0)
        self.assertIn("did not confirm", str(refused.exception))

    # ----- the eight DELTA 3 setters from delta3settings.go:97-128 -----------

    def test_new_setters_send_the_go_payloads(self):
        self.fake.quotas.update({"pd.reserved.1": 0, "pd.acAutoOutConfig": 0, "pd.pvChgPrioSet": 0,
                                 "pd.lcdOffSec": 60, "mppt.acStandbyMins": 720, "mppt.carStandbyMin": 0,
                                 "pd.standbyMin": 720})
        self.refresh_read()
        cases = [  # (setting, value, module, operateType, params): the rows of delta3settings.go, lines cited
            ("ac_always_on", 1, 1, "acAutoOutConfig", {"acAutoOutConfig": 1, "minAcOutSoc": 5}),  # :102-104
            ("solar_charge_priority", 1, 1, "pvChangePrio", {"pvChangeSet": 1}),  # :105-106
            ("backup_reserve_enabled", 0, 1, "watthConfig",  # :107-115
             {"isConfig": 0, "bpPowerSoc": 60, "minDsgSoc": 15, "minChgSoc": 100}),
            ("screen_timeout_seconds", 300, 1, "lcdCfg", {"delayOff": 300, "brighLevel": 255}),  # :116-122
            ("ac_timeout_minutes", 0, 5, "standbyTime", {"standbyMins": 0}),  # :123-124
            ("car_timeout_minutes", 720, 5, "carStandby", {"standbyMins": 720}),  # :125-126
            ("unit_timeout_minutes", 0, 1, "standbyTime", {"standbyMin": 0}),  # :127-128
        ]
        self.hold(*(case[0] for case in cases))
        for setting, value, module, op, params in cases:
            self.plugin.write(setting, value)
            doc = self.last_set()
            self.assertEqual((doc["moduleType"], doc["operateType"], doc["params"]), (module, op, params), setting)
            state_key = {"grid_bypass_disabled": "pd.reserved.1", "ac_always_on": "pd.acAutoOutConfig",
                         "solar_charge_priority": "pd.pvChgPrioSet", "backup_reserve_enabled": "pd.watchIsConfig",
                         "screen_timeout_seconds": "pd.lcdOffSec", "ac_timeout_minutes": "mppt.acStandbyMins",
                         "car_timeout_minutes": "mppt.carStandbyMin", "unit_timeout_minutes": "pd.standbyMin"}[setting]
            self.assertEqual(self.fake.quotas[state_key], value, setting)  # the readback the device applied

    def test_timeout_values_send_their_allowed_value(self):
        """delta3settings.go:123-128: the AC and unit timeouts take 720 and 1440 as written."""
        self.fake.quotas.update({"mppt.acStandbyMins": 0, "pd.standbyMin": 0})
        self.refresh_read()
        self.hold("ac_timeout_minutes", "unit_timeout_minutes")
        self.plugin.write("ac_timeout_minutes", 720)
        self.assertEqual(self.fake.quotas["mppt.acStandbyMins"], 720)
        self.plugin.write("unit_timeout_minutes", 1440)
        self.assertEqual(self.fake.quotas["pd.standbyMin"], 1440)

    def test_timeout_outside_its_allowed_values_is_refused_and_nothing_is_sent(self):
        self.refresh_read()
        self.hold("ac_timeout_minutes")
        with self.assertRaises(OwnerActive) as refused:
            self.plugin.write("ac_timeout_minutes", 45)
        self.assertIn("not an allowed value", str(refused.exception))
        self.assertEqual(self.fake.set_calls, [])

    def test_timeout_30_is_sent_as_written(self):
        """The device's option lists include 30 for the AC, car and unit timeouts: each 30 is sent as written."""
        self.refresh_read()
        self.hold("ac_timeout_minutes", "car_timeout_minutes", "unit_timeout_minutes")
        for setting, state_key in (("ac_timeout_minutes", "mppt.acStandbyMins"),
                                   ("car_timeout_minutes", "mppt.carStandbyMin"),
                                   ("unit_timeout_minutes", "pd.standbyMin")):
            self.plugin.write(setting, 30)
            self.assertEqual(self.sets(setting)[-1]["value"], 30, setting)
            self.assertEqual(self.fake.quotas[state_key], 30, setting)

    def test_zero_and_one_switches_send_their_value_with_the_go_payload(self):
        """ac_output and the switches at delta3settings.go:98-104 take 0 or 1 as written; each send is the Go payload."""
        self.fake.quotas.update({"mppt.cfgAcEnabled": 1, "pd.acAutoOutConfig": 1, "pd.reserved.1": 0})
        self.refresh_read()
        cases = (("ac_output", "mppt.cfgAcEnabled", 0), ("ac_always_on", "pd.acAutoOutConfig", 0),
                 ("grid_bypass_disabled", "pd.reserved.1", 1))
        self.hold(*(case[0] for case in cases))
        for aid, state_key, value in cases:
            command = setting_command(aid, value, self.fake.quotas)
            self.plugin.write(aid, value)
            self.assertEqual(self.sets(aid)[-1]["value"], value, aid)
            self.assertEqual((self.last_set()["moduleType"], self.last_set()["operateType"], self.last_set()["params"]),
                             (command["moduleType"], command["operateType"], command["params"]), aid)
            self.assertEqual(self.fake.quotas[state_key], value, aid)

    def test_go_payloads_for_zero_and_marker_fields_match_their_literals(self):
        """Literal payloads, checked against what the fake received, never against setting_command's own output.
        ac_output 0: delta3settings.go:154-163 and riversettings.go:109-121 (out_voltage -1, out_freq 255 markers,
        X-Boost resent as reported). grid_bypass_disabled 1: delta3settings.go:97-100. ac_always_on 0:
        delta3settings.go:102-104 (minAcOutSoc resent as reported)."""
        self.fake.quotas.update({"mppt.cfgAcEnabled": 1, "pd.acAutoOutConfig": 1, "pd.reserved.1": 0})
        self.refresh_read()
        xboost, min_ac_out_soc = self.fake.quotas["mppt.cfgAcXboost"], self.fake.quotas["pd.minAcoutSoc"]
        cases = [
            ("ac_output", 0, 5, "acOutCfg", {"enabled": 0, "xboost": xboost, "out_voltage": -1, "out_freq": 255}),
            ("grid_bypass_disabled", 1, 1, "bypassBan", {"banBypassEn": 1}),
            ("ac_always_on", 0, 1, "acAutoOutConfig", {"acAutoOutConfig": 0, "minAcOutSoc": min_ac_out_soc}),
        ]
        self.hold(*(case[0] for case in cases))
        for setting, value, module, op, params in cases:
            self.plugin.write(setting, value)
            doc = self.last_set()
            self.assertEqual((doc["moduleType"], doc["operateType"], doc["params"]), (module, op, params), setting)
            self.assertEqual(self.sets(setting)[-1]["value"], value, setting)

    def test_release_waits_for_its_drain_and_reports_sends_still_unconfirmed(self):
        plugin, gate = self.gated_plugin()
        plugin.claim(MAX)
        plugin.write(MAX, 90)  # its send blocks on the gate
        self.assertTrue(self.fake.set_entered.wait(10))  # the set is inside the device, past its staleness check
        # The gate is shut, so the drain cannot finish: the wait ends on its bound and the send is still unconfirmed.
        with mock.patch.object(eco, "RELEASE_WAIT_S", 0.01):
            unconfirmed = plugin.release(MAX)
        self.assertEqual(unconfirmed, [MAX])
        gate.set()
        self.assertTrue(self.fake.wait_for_sets(2))  # the write's set and the release's set
        self.assertEqual(self.fake.value(MAX), 100)

    def test_a_voided_release_send_behind_a_blocked_send_is_never_sent(self):
        """A release queued behind a blocked send, then a claim and a new write before the gate opens: the release's
        prior is never sent, the new target lands, and the entry and the claim stay."""
        plugin, gate = self.gated_plugin()
        plugin.claim(MAX)
        plugin.write(MAX, 90)  # its send blocks on the gate
        self.assertTrue(self.fake.set_entered.wait(10))
        plugin.release(MAX)  # queued behind the blocked send, with its done item
        plugin.claim(MAX)  # voids that release's send and its done
        plugin.write(MAX, 95)  # the newer request
        gate.set()
        self.stop_threads(plugin)  # joins the send loop: the release's done item has been reached
        self.assertEqual([c["value"] for c in self.sets(MAX)], [90, 95])  # the release's 100 is never sent
        self.assertEqual(self.fake.value(MAX), 95)
        self.assertEqual(self.load_saved(), {MAX: 100})
        self.assertIn(MAX, plugin._claimed)

    def test_a_claim_alone_voids_a_queued_release_send_behind_a_blocked_send(self):
        """No write after the claim: the voided release send is still the newest for its key, so only the generation
        check in _run() keeps its prior from being sent, and the voided done must not drop the entry or the claim."""
        plugin, gate = self.gated_plugin()
        plugin.claim(MAX)
        plugin.write(MAX, 90)
        self.assertTrue(self.fake.set_entered.wait(10))
        plugin.release(MAX)
        plugin.claim(MAX)
        gate.set()
        self.stop_threads(plugin)
        self.assertEqual([c["value"] for c in self.sets(MAX)], [90])
        self.assertEqual(self.fake.value(MAX), 90)
        self.assertEqual(self.load_saved(), {MAX: 100})
        self.assertIn(MAX, plugin._claimed)

    def test_a_voided_send_in_flight_that_fails_records_no_failure(self):
        """A release's send is inside the device when a claim lands; the send then fails. Its failure is void: nothing
        is stored in _failed, so the next write sends its own value instead of requeueing the old prior."""
        plugin, gate = self.gated_plugin()
        gate.set()
        plugin.claim(MAX)
        plugin.write(MAX, 90)
        self.assertTrue(self.fake.wait_for_sets(1))
        hold = threading.Event()
        self.fake.gate_sets = hold
        self.fake.set_entered.clear()
        plugin.release(MAX)  # its send is now held inside the device
        self.assertTrue(self.fake.set_entered.wait(10))
        plugin.claim(MAX)  # a claim while the send is in flight
        self.fake.mute = True
        hold.set()  # the send fails: the device never answers
        self.settle(plugin)
        self.assertNotIn(MAX, plugin._failed)
        self.fake.mute = False
        self.clock.advance(400)
        plugin.refresh()
        plugin.write(MAX, 95)  # no OwnerActive: nothing requeues the old prior
        self.stop_threads(plugin)  # joins the sender, so the 95 is sent before the asserts
        self.assertEqual([c["value"] for c in self.sets(MAX)], [90, 95])  # the failed 100 never applied
        self.assertEqual(self.fake.value(MAX), 95)
        self.assertEqual(self.load_saved(), {MAX: 100})
        self.assertIn(MAX, plugin._claimed)

    def test_a_retry_never_moves_a_claimed_partner(self):
        """BACKUP is released with prior 60 while MAX is claimed at 55 (the pair rule's bound). The restore yields BACKUP to
        55 and never raises MAX. The cloud is down at release, so the restore waits in the retry until it lands."""
        self.conflict()
        self.fake.mute = True
        self.plugin.release(BACKUP)
        self.fake.mute = False
        self.clock.advance(400)
        self.plugin.refresh()
        self.assertEqual(self.plugin.retry_releases(), 1)
        self.assertEqual((self.fake.value(BACKUP), self.fake.value(MAX)), (55, 55))
        self.assertEqual(self.sets(MAX)[-1]["value"], 55)  # MAX was never raised
        self.assertEqual(self.load_saved(), {MAX: 100, BACKUP: 60})  # bounded by the claimed MAX: BACKUP stays DUE
        self.assertIn(BACKUP, self.plugin._due)

    def test_a_claim_again_drops_the_due_release_so_the_retry_cannot_overwrite_it(self):
        self.refresh_read()
        self.plugin.claim(MAX)
        self.plugin.write(MAX, 90)
        self.fake.mute = True
        self.plugin.release(MAX)  # due: its send failed
        self.fake.mute = False
        self.clock.advance(400)
        self.plugin.refresh()
        self.plugin.claim(MAX)  # claimed again: the due release is dropped and its failure forgotten
        self.plugin.write(MAX, 95)
        self.assertEqual(self.plugin.retry_releases(), 0)
        self.assertEqual(self.fake.value(MAX), 95)
        self.assertEqual(self.load_saved(), {MAX: 100})

    def test_a_release_superseded_by_a_claim_and_a_newer_write_keeps_its_entry_and_is_not_restored(self):
        """A release's send is queued behind a blocked send. A claim then voids the restore, and a newer write takes the
        key before the gate opens. The newer write stands and the prior never lands, so the entry stays."""
        plugin, gate = self.gated_plugin()
        plugin.claim(MAX)
        plugin.write(MAX, 90)  # its send blocks on the gate
        self.assertTrue(self.fake.set_entered.wait(10))
        plugin.release(MAX)  # queued behind it
        plugin.claim(MAX)  # voids the restore
        plugin.write(MAX, 95)  # the newer request
        gate.set()
        self.stop_threads(plugin)
        self.assertEqual([c["value"] for c in self.sets(MAX)], [90, 95])  # the release's 100 is never sent
        self.assertEqual(self.fake.value(MAX), 95)
        self.assertEqual(self.load_saved(), {MAX: 100})
        self.assertIn(MAX, plugin._claimed)
        self.assertNotIn(MAX, plugin._due)

    def test_a_write_after_a_failed_write_sends_only_its_own_value(self):
        self.refresh_read()
        self.hold(MAX)
        self.fake.mute = True
        self.plugin.write(MAX, 90)  # sent and failed
        self.fake.mute = False
        self.clock.advance(400)
        self.plugin.refresh()
        with self.assertRaises(OwnerActive) as reported:
            self.plugin.write(MAX, 80)  # the earlier failure is reported once; the newer value is sent
        self.assertIn("timed out", str(reported.exception))
        self.assertEqual([c["value"] for c in self.sets(MAX)], [80])
        self.assertEqual(self.fake.value(MAX), 80)

    def test_a_partner_rewritten_before_the_release_lands_does_not_keep_the_entry(self):
        """BACKUP's restore to 50 (the bound of the claimed MAX) is held in the device. MAX is rewritten to 70 meanwhile.
        When BACKUP's send lands, the entry goes, and MAX keeps its newer target."""
        plugin, gate = self.gated_plugin()
        gate.set()
        self.fake.put(BACKUP, 60)
        plugin.refresh()
        plugin.claim(BACKUP)
        plugin.claim(MAX)
        self.fake.put(MAX, 50)
        plugin.refresh()
        hold = threading.Event()
        self.fake.gate_sets = hold
        self.fake.set_entered.clear()
        plugin.release(BACKUP)  # BACKUP's restore to 50 is inside the device
        self.assertTrue(self.fake.set_entered.wait(10))
        plugin.write(MAX, 70)  # the claimed partner's rewrite
        hold.set()
        self.settle(plugin)  # BACKUP's send lands and its done marker runs before stop() could re-plan it
        self.stop_threads(plugin)
        self.assertEqual(self.fake.value(BACKUP), 60)  # MAX at 70 now bounds the restore at the prior 60
        self.assertEqual(self.fake.value(MAX), 70)
        self.assertEqual(self.load_saved(), {MAX: 100})
        self.assertNotIn(BACKUP, plugin._claimed)

    def test_a_release_whose_prior_is_out_of_range_removes_its_entry_and_sends_nothing(self):
        self.refresh_read()
        self.fake.put(MAX, 5)  # outside the range 50..100: it can never be restored
        self.plugin.refresh()
        self.plugin.claim(MAX)
        self.assertEqual(self.load_saved(), {MAX: 5})
        self.assertEqual(self.plugin.release(MAX), [MAX])  # reported as unrestored
        self.assertEqual(self.load_saved(), {})
        self.assertNotIn(MAX, self.plugin._claimed)
        self.assertEqual(self.sets(MAX), [])
        self.assertEqual(self.fake.value(MAX), 5)

    def test_a_retry_drops_an_entry_whose_prior_is_out_of_range(self):
        self.refresh_read()
        self.plugin.claim(MAX)
        self.plugin.write(MAX, 90)
        self.fake.mute = True
        self.plugin.release(MAX)  # due: its send failed
        self.fake.mute = False
        self.clock.advance(400)
        self.plugin.refresh()
        self.plugin._store({MAX: 5})  # the saved prior is now outside the range
        self.assertEqual(self.plugin.retry_releases(), 0)
        self.assertEqual(self.load_saved(), {})
        self.assertNotIn(MAX, self.plugin._claimed)
        self.assertNotIn(MAX, self.plugin._due)
        self.assertEqual(self.fake.value(MAX), 90)

    def test_unthreaded_release_reports_nothing_unconfirmed(self):
        self.refresh_read()
        self.plugin.claim(MAX)
        self.assertEqual(self.plugin.release(MAX), [])

    # ----- pacing and the held session (api.go:244, api.go:298-309, hub.go:315-352) -----

    def test_limiter_spaces_a_burst_one_request_a_second(self):
        api = self.cloud()
        for _ in range(5):
            api._pace()
        self.assertEqual(self.sleeps, [1.0, 1.0])  # three free in the burst, then one a second

    def test_a_429_with_retry_after_waits_once_then_succeeds(self):
        self.fake.throttle = [429]
        self.fake.retry_after = "3"
        self.assertTrue(self.plugin.refresh())
        self.assertEqual(self.sleeps, [3])
        self.assertEqual(self.fake.logins, 1)

    def test_a_second_429_fails_after_one_bounded_wait(self):
        self.fake.throttle = [429, 429]
        self.fake.retry_after = None  # no header: the default 2 s
        with self.assertRaises(AppApiError) as refused:
            self.cloud().read_quotas(SN)
        self.assertIn("HTTP 429", str(refused.exception))
        self.assertEqual(self.sleeps, [2])

    def test_two_reads_reuse_one_mqtt_session(self):
        self.refresh_read()
        self.clock.advance(20)
        self.refresh_read()
        self.assertEqual(self.fake.opens, 1)

    def test_a_dropped_session_reconnects_only_after_its_backoff(self):
        self.refresh_read()
        self.fake.mute = True
        self.assertFalse(self.plugin.refresh())  # the session drops: the backoff starts at 5 s
        self.fake.mute = False
        self.assertFalse(self.plugin.refresh())  # still backing off: no connect is attempted
        self.assertEqual(self.fake.opens, 1)
        self.clock.advance(5)
        self.assertTrue(self.plugin.refresh())
        self.assertEqual(self.fake.opens, 2)

    def test_repeated_failures_double_the_backoff_to_its_cap(self):
        api = self.cloud()
        delays = []
        for _ in range(8):
            api._fail()
            delays.append(api._retry_at - self.clock.now)
        self.assertEqual(delays, [5, 10, 20, 40, 80, 160, 300, 300])

    # ----- round 3: nothing unasked, sign-in backoff, client id, reply id -------------

    # live values outside their range, one per ranged key: the device starts here
    OUT_OF_RANGE = {"ac_timeout_minutes": ("mppt.acStandbyMins", 1500), "unit_timeout_minutes": ("pd.standbyMin", 1500),
                    "ac_always_on": ("pd.acAutoOutConfig", 2), "grid_bypass_disabled": ("pd.reserved.1", 2),
                    "ac_output": ("mppt.cfgAcEnabled", 2)}

    def _start_out_of_range(self):
        for quota, live in self.OUT_OF_RANGE.values():
            self.fake.quotas[quota] = live

    def _sets_sent(self):
        return sum(1 for topic, _ in self.fake.published if topic.endswith("/set"))

    def test_claim_and_read_send_nothing_from_a_live_value_outside_its_range(self):
        """A claim saves the prior and sends nothing, whatever the live value. read() reports the real live value for
        each key (status shows what the device holds). The core sends nothing for these keys without a target; that is
        checked by test_untargeted_hold_sends_nothing_for_those_keys."""
        self._start_out_of_range()
        reading = self.refresh_read()
        for aid in self.OUT_OF_RANGE:
            self.plugin.claim(aid)
            self.assertEqual(reading[aid], self.OUT_OF_RANGE[aid][1], aid)  # the real value is reported
        self.assertEqual(self.fake.set_calls, [])
        self.assertEqual(self._sets_sent(), 0)

    def test_untargeted_hold_sends_nothing_for_those_keys(self):
        self._start_out_of_range()
        core_dir = os.path.join(self.root, "hold")
        os.makedirs(core_dir)
        keys = [PREFIX + aid for aid in self.OUT_OF_RANGE]
        core = Core(write_config(core_dir, keys, {}))  # managed, no target: every key is an untargeted hold
        core.clock = self.clock
        core.plugins["ecoflow"] = self.plugin
        core.plugin_enable("ecoflow", True, "test")
        self.tick(core)
        self.tick(core)
        self.assertEqual(self.fake.set_calls, [])
        self.assertEqual(self._sets_sent(), 0)
        self.assertEqual(core.state["ecoflow"], "running")

    def test_release_with_an_out_of_range_prior_sends_nothing_and_reports_it(self):
        self.fake.quotas["mppt.acStandbyMins"] = 1500
        self.refresh_read()
        self.plugin.claim("ac_timeout_minutes")
        self.assertEqual(self.plugin.release("ac_timeout_minutes"), ["ac_timeout_minutes"])
        self.assertEqual(self.fake.set_calls, [])
        self.assertEqual(self.load_saved(), {})  # the entry goes: an out-of-range prior can never be restored
        self.assertNotIn("ac_timeout_minutes", self.plugin._claimed)

    def test_a_refused_sign_in_backs_off_60_seconds_then_doubles_to_an_hour(self):
        api = self.cloud()
        self.fake.login_status = 401
        with self.assertRaises(AppApiError):
            api.read_quotas(SN)
        self.assertEqual(self.fake.logins, 1)
        with self.assertRaises(AppApiError) as waiting:
            api.read_quotas(SN)
        self.assertIn("backing off", str(waiting.exception))
        self.assertEqual(self.fake.logins, 1)  # no sign-in is attempted while backing off
        self.clock.advance(10)  # past the session's own 5 s backoff: now only the sign-in backoff can hold
        with self.assertRaises(AppApiError) as signing_in:
            api.read_quotas(SN)
        self.assertIn("sign-in is backing off", str(signing_in.exception))
        self.assertEqual(self.fake.logins, 1)
        self.clock.advance(50)  # 60 s after the refusal
        with self.assertRaises(AppApiError):
            api.read_quotas(SN)
        self.assertEqual(self.fake.logins, 2)
        self.assertEqual(api._login_retry_at - self.clock.now, 120)  # the second refusal doubles the wait
        api._login_failures = 10
        self.clock.advance(120)
        with self.assertRaises(AppApiError):
            api.read_quotas(SN)
        self.assertEqual(api._login_retry_at - self.clock.now, 3600)  # capped at an hour

    def test_client_id_has_the_source_form(self):
        """hub.go:385: "ANDROID_" + randomHexUpper(16) + "_" + uid, randomHexUpper at hub.go:307-311. The 16 random
        bytes make a collision with ecoflow-mcp's id on the same account a non-event."""
        self.refresh_read()
        self.assertRegex(self.fake.connects[0][0], r"^ANDROID_[0-9A-F]{32}_4242$")

    def test_get_replies_are_matched_by_operatetype_as_the_source_does(self):
        """hub.go:552-553 matches a get reply by operateType and never reads the request id. A reply with another
        operateType, first on the wire, is ignored."""
        self.fake.stale_get = True
        self.refresh_read()
        self.assertEqual(self.plugin.read()[MAX], 100)

    def test_a_get_reply_without_a_request_id_is_accepted(self):
        """So a device that does not echo the request id cannot make a live read time out (hub.go:553)."""
        self.fake.no_id_get = True
        self.assertEqual(self.refresh_read()[MAX], 100)

    # ----- round 5: real values, queued releases, one drain deadline, a bounded vault ---

    def test_core_sends_an_explicit_target_over_an_out_of_range_live_value(self):
        """The device holds 1500 on ac_timeout_minutes, outside its range 0..1440. status (the reading) shows 1500 before
        the core acts; with an explicit target of 0 the core sends 0."""
        self.fake.quotas["mppt.acStandbyMins"] = 1500
        self.refresh_read()
        self.assertEqual(self.plugin.read()["ac_timeout_minutes"], 1500)
        core_dir = os.path.join(self.root, "explicit")
        os.makedirs(core_dir)
        key = PREFIX + "ac_timeout_minutes"
        core = Core(write_config(core_dir, [key], {key: 0}))
        core.clock = self.clock
        core.plugins["ecoflow"] = self.plugin
        core.plugin_enable("ecoflow", True, "test")
        self.tick(core)
        self.tick(core)
        self.assertIn(0, [c["value"] for c in self.fake.set_calls if c["setting"] == "ac_timeout_minutes"])
        self.assertEqual(self.fake.quotas["mppt.acStandbyMins"], 0)
        self.assertEqual(core.state["ecoflow"], "running")

    def test_core_power_cut_targets_send_as_written_and_the_plugin_keeps_running(self):
        """Modelled on the deleted test_core_clamps_power_cut_targets_and_the_plugin_keeps_running (git 96c88c0): the
        device holds 720 on ac_timeout_minutes. The core takes the config target 30, which is an allowed value, so it
        sends exactly 30; the device then reads 30. An ac_output target 0 sends 0. The plugin stays running."""
        self.fake.quotas["mppt.acStandbyMins"] = 720
        self.refresh_read()
        core_dir = os.path.join(self.root, "power-cut")
        os.makedirs(core_dir)
        keys = [PREFIX + "ac_timeout_minutes", PREFIX + "ac_output"]
        config = write_config(core_dir, keys, {PREFIX + "ac_timeout_minutes": 30, PREFIX + "ac_output": 0})
        core = Core(config)
        core.clock = self.clock
        core.plugins["ecoflow"] = self.plugin
        core.plugin_enable("ecoflow", True, "test")
        self.tick(core)
        self.tick(core)
        self.assertEqual([c["value"] for c in self.fake.set_calls if c["setting"] == "ac_timeout_minutes"], [30])
        self.assertEqual([c["value"] for c in self.fake.set_calls if c["setting"] == "ac_output"], [0])
        self.assertEqual(self.fake.quotas["mppt.acStandbyMins"], 30)
        self.assertEqual(core.state["ecoflow"], "running")
        self.assertNotIn("ecoflow", core.errors)

    def test_three_queued_releases_return_at_once_and_stop_reports_them_within_one_deadline(self):
        """A dead cloud holds every send. Each release queues and returns at once; stop() waits one deadline shared by
        all of them (RELEASE_WAIT_S, 0.5 s here) and reports the three unconfirmed keys. Waiting inside release, or
        one wait per release, each turns this red by time."""
        keys = ["xboost", "car_charger", "dc_output"]
        with mock.patch.object(eco, "RELEASE_WAIT_S", 0.5):
            plugin, gate = self.gated_plugin()
            for key in keys:
                plugin.claim(key)
            plugin.write("xboost", 0)
            plugin.write("car_charger", 1)
            plugin.write("dc_output", 1)
            self.assertTrue(self.fake.set_entered.wait(10))  # the first send is held inside the device
            started = time.monotonic()
            returned = {key: plugin.release(key) for key in keys}
            self.assertLess(time.monotonic() - started, 0.4)  # three releases, none of them waited
            self.assertEqual(returned, {key: [key] for key in keys})
            started = time.monotonic()
            reported = plugin.stop()
            self.assertLess(time.monotonic() - started, 1.0)  # one shared deadline, not one per release
            self.assertEqual(sorted(reported), sorted(keys))
            gate.set()

    def test_a_blocked_vault_read_is_owner_active_within_its_bound_and_never_stacks(self):
        """vault_credentials reads in a worker thread bounded at VAULT_READ_BOUND_S. A read still blocked refuses the
        next call at once, so the tick never waits on the vault and never starts a second read."""
        blocker = threading.Event()
        calls = []

        def blocked_read():
            calls.append(1)
            blocker.wait(5)  # stands for the vault lock; the test releases it at the end
            return None

        with mock.patch.object(appapi, "_read_vault_raw", blocked_read), \
                mock.patch.object(appapi, "VAULT_READ_BOUND_S", 0.05):
            with self.assertRaises(OwnerActive) as first:
                appapi.vault_credentials()
            self.assertIn("timed out", str(first.exception))
            with self.assertRaises(OwnerActive):
                appapi.vault_credentials()
            self.assertEqual(len(calls), 1)  # the second call did not start a second read
        blocker.set()
        appapi._VAULT_READ._thread.join(5)
        self.assertIsNone(appapi.vault_credentials())  # once the read returns, the vault is usable again

    def test_a_blocked_vault_never_holds_a_claim_on_the_tick(self):
        blocker = threading.Event()

        def blocked_read():
            blocker.wait(5)
            return None

        with mock.patch.object(appapi, "_read_vault_raw", blocked_read), \
                mock.patch.object(appapi, "VAULT_READ_BOUND_S", 0.05):
            plugin = EcoFlowPlugin(root=self.root, threaded=False, clock=self.clock, serial=SN, cloud=AppApi(
                credentials=appapi.vault_credentials, http=self.fake.http, opener=self.fake.open,
                clock=self.clock, sleep=self.sleep))
            with self.assertRaises(OwnerActive) as refused:
                plugin.claim(MAX)
            self.assertIn("vault", str(refused.exception))
        blocker.set()
        appapi._VAULT_READ._thread.join(5)

    # ----- round 6: retries that land, shutdown through the core, the backoff -------

    def test_a_failed_release_is_retried_until_it_lands(self):
        """Unmanage with a dead cloud: the release's send fails and its entry stays. When the cloud returns, the retry
        queues the send again and the prior lands, with the entry removed."""
        self.refresh_read()
        self.plugin.claim(MAX)
        self.plugin.write(MAX, 90)
        self.fake.mute = True
        self.plugin.release(MAX)
        self.assertEqual(self.load_saved(), {MAX: 100})  # not dropped while the cloud is dead
        self.fake.mute = False
        self.clock.advance(400)  # the session's own backoff has passed
        self.assertEqual(self.plugin.retry_releases(), 1)
        self.assertEqual(self.load_saved(), {})
        self.assertEqual(self.fake.value(MAX), 100)

    def test_a_claim_cancels_the_pending_retry_and_keeps_the_first_prior(self):
        """Release with a dead cloud leaves a pending retry. A re-claim cancels it and voids its queued sends. After the
        cloud returns, the new target stands, the entry keeps the first prior, and the claim stays."""
        self.refresh_read()
        self.plugin.claim(MAX)
        self.plugin.write(MAX, 90)
        self.fake.mute = True
        self.plugin.release(MAX)  # the send fails: the release is pending in the retry
        self.assertIn(MAX, self.plugin._due)
        self.plugin.claim(MAX)  # re-claimed while the cloud is still dead
        self.assertNotIn(MAX, self.plugin._due)
        self.fake.mute = False
        self.clock.advance(400)
        self.plugin.refresh()
        self.plugin.write(MAX, 95)  # the newer request
        self.assertEqual(self.plugin.retry_releases(), 0)  # the cancelled retry queues nothing
        self.plugin._drain()  # the send loop runs
        self.assertEqual(self.fake.value(MAX), 95)
        self.assertEqual(self.load_saved(), {MAX: 100})
        self.assertIn(MAX, self.plugin._claimed)

    def conflict(self):
        """BACKUP is claimed with prior 60. MAX is claimed with target 55, and the app has moved BACKUP to 50."""
        self.fake.put(BACKUP, 60)
        self.fake.put(MAX, 100)
        self.refresh_read()
        self.plugin.claim(BACKUP)
        self.plugin.claim(MAX)
        self.fake.put(BACKUP, 50)
        self.plugin.refresh()
        self.plugin.write(MAX, 55)

    def test_conflicting_partner_claimed_max_is_never_raised_when_backup_restores_with_the_cloud_down(self):
        self.conflict()
        self.fake.mute = True  # the cloud is down at release
        self.plugin.release(BACKUP)
        self.fake.mute = False
        self.clock.advance(400)
        self.plugin.refresh()
        self.assertEqual(self.plugin.retry_releases(), 1)
        self.assertEqual((self.fake.value(BACKUP), self.fake.value(MAX)), (55, 55))
        self.assertEqual(self.sets(MAX)[-1]["value"], 55)  # MAX was never raised above its 55
        self.assertEqual(self.load_saved(), {MAX: 100, BACKUP: 60})  # bounded: BACKUP stays DUE until MAX is released

    def test_conflicting_partner_free_max_never_moves(self):
        self.fake.put(BACKUP, 60)
        self.fake.put(MAX, 55)
        self.refresh_read()
        self.plugin.claim(BACKUP)
        self.fake.put(BACKUP, 50)
        self.plugin.refresh()
        self.plugin.release(BACKUP)
        self.assertEqual((self.fake.value(BACKUP), self.fake.value(MAX)), (55, 55))
        self.assertFalse(self.sets(MAX))  # the FREE max never moves; BACKUP finishes at the bound, which is the ruling
        self.assertEqual(self.load_saved(), {})
        self.assertNotIn(BACKUP, self.plugin._due)

    def test_a_restore_bounded_by_a_free_partner_is_reported_restored_by_release(self):
        """The ruling: BACKUP's prior 60 is bounded by the FREE MAX at 55, so release() finishes BACKUP at the bound and
        returns no unrestored key, which is what the core journals as restored. The same release bounded by a CLAIMED MAX
        returns BACKUP as still unrestored."""
        self.fake.put(BACKUP, 60)
        self.fake.put(MAX, 55)
        self.refresh_read()
        self.plugin.claim(BACKUP)
        self.fake.put(BACKUP, 50)
        self.plugin.refresh()
        self.assertEqual(self.plugin.release(BACKUP), [])
        self.assertEqual(self.fake.value(BACKUP), 55)
        self.assertEqual(self.load_saved(), {})

        self.fake.put(BACKUP, 60)
        self.fake.put(MAX, 55)
        self.plugin.refresh()
        self.plugin.claim(BACKUP)
        self.plugin.claim(MAX)
        self.fake.put(BACKUP, 50)
        self.plugin.refresh()
        self.assertEqual(self.plugin.release(BACKUP), [BACKUP])  # bounded by the CLAIMED MAX: still DUE
        self.assertIn(BACKUP, self.plugin._due)

    def test_a_restore_finished_at_the_bound_on_a_retry_pass_is_counted(self):
        """BACKUP (prior 60) is released while the cloud is down, and its bound is the FREE MAX at 55. The retry pass finishes
        it at the bound: the restore is counted in restored_at_bound, which status reads from the plugin's readings."""
        self.fake.put(BACKUP, 60)
        self.fake.put(MAX, 55)
        self.refresh_read()
        self.plugin.claim(BACKUP)
        self.fake.put(BACKUP, 50)
        self.plugin.refresh()
        self.fake.mute = True
        self.assertEqual(self.plugin.release(BACKUP), [BACKUP])
        self.assertEqual(self.plugin.read()["restored_at_bound"], 0)
        self.fake.mute = False
        self.clock.advance(400)
        self.plugin.refresh()
        self.assertEqual(self.plugin.retry_releases(), 1)
        self.assertEqual(self.fake.value(BACKUP), 55)
        self.assertEqual(self.plugin.read()["restored_at_bound"], 1)
        self.assertEqual(self.load_saved(), {})

    def test_conflicting_partner_with_max_due_restores_both_in_an_order_that_keeps_the_pair_rule(self):
        self.conflict()
        self.fake.mute = True
        self.plugin.release(MAX)     # its restore fails: MAX stays DUE
        self.plugin.release(BACKUP)  # its restore may move the DUE MAX, and fails too
        self.fake.mute = False
        self.clock.advance(400)
        self.plugin.refresh()
        self.plugin.retry_releases()
        self.plugin.retry_releases()  # the second pass finishes BACKUP once MAX has its prior
        self.assertEqual((self.fake.value(BACKUP), self.fake.value(MAX)), (60, 100))
        self.assertEqual(self.load_saved(), {})

    def test_a_release_reported_not_yet_restored_is_listed_once_when_a_later_pass_finishes_it(self):
        self.fake.put("xboost", 1)
        self.refresh_read()
        self.plugin.claim("xboost")
        self.fake.put("xboost", 0)
        self.plugin.refresh()
        self.fake.mute = True
        self.assertEqual(self.plugin.release("xboost"), ["xboost"])
        self.fake.mute = False
        self.clock.advance(400)
        self.plugin.refresh()
        self.assertEqual(self.plugin.retry_releases(), 1)
        self.assertEqual(self.fake.value("xboost"), 1)
        self.assertEqual(self.plugin.restored(), ["xboost"])
        self.assertEqual(self.plugin.restored(), [])

    def test_a_release_that_restores_at_once_is_never_listed(self):
        self.fake.put("xboost", 1)
        self.refresh_read()
        self.plugin.claim("xboost")
        self.fake.put("xboost", 0)
        self.plugin.refresh()
        self.assertEqual(self.plugin.release("xboost"), [])
        self.assertEqual(self.fake.value("xboost"), 1)
        self.assertEqual(self.plugin.restored(), [])

    def test_a_claim_before_the_restore_finishes_is_never_listed(self):
        self.fake.put("xboost", 1)
        self.refresh_read()
        self.plugin.claim("xboost")
        self.fake.put("xboost", 0)
        self.plugin.refresh()
        self.fake.mute = True
        self.assertEqual(self.plugin.release("xboost"), ["xboost"])
        self.fake.mute = False
        self.clock.advance(400)  # the failed send put the MQTT hub in backoff: the next send waits for it to pass
        self.plugin.refresh()
        self.plugin.claim("xboost")  # cancels the restore and drops the aid from the record
        self.assertEqual(self.plugin.restored(), [])
        self.assertEqual(self.plugin.release("xboost"), [])  # this release restores at once: nothing is reported for it
        self.assertEqual(self.plugin.restored(), [])

    def test_a_restart_due_entry_that_finishes_is_listed_once(self):
        self.fake.put("xboost", 1)
        self.refresh_read()
        self.plugin.claim("xboost")
        self.fake.put("xboost", 0)
        self.plugin.refresh()
        self.fake.mute = True
        self.assertEqual(self.plugin.release("xboost"), ["xboost"])
        self.fake.mute = False
        restarted = self.make(self.root)  # no claim holds the saved entry, so the restart finds it DUE
        restarted.read()
        self.assertIn("xboost", restarted._due)
        self.clock.advance(400)
        restarted.refresh()
        self.assertEqual(restarted.retry_releases(), 1)
        self.assertEqual(self.fake.value("xboost"), 1)
        self.assertEqual(restarted.restored(), ["xboost"])
        self.assertEqual(restarted.restored(), [])

    def test_stop_with_three_due_aids_and_the_cloud_down_returns_within_the_deadline(self):
        keys = ["xboost", "car_charger", "dc_output"]
        self.fake.put("xboost", 1)
        self.fake.put("car_charger", 0)
        self.fake.put("dc_output", 0)
        self.refresh_read()
        self.hold(*keys)
        for key, target in zip(keys, (0, 1, 1)):
            self.plugin.write(key, target)
        self.fake.mute = True
        for key in keys:
            self.assertEqual(self.plugin.release(key), [key])
        with mock.patch.object(eco, "RELEASE_WAIT_S", 0.5):
            started = time.monotonic()
            reported = self.plugin.stop()
        self.assertLess(time.monotonic() - started, 2.0)  # one deadline, not one per aid
        self.assertEqual(reported, sorted(keys))

    def test_a_send_that_raises_does_not_stop_the_loop(self):
        self.refresh_read()
        self.plugin.claim(MAX)
        real = self.plugin.cloud.set_setting
        calls = []

        def flaky(sn, setting, value, timeout):
            calls.append(setting)
            if len(calls) == 1:
                raise RuntimeError("boom")
            return real(sn, setting, value, timeout)

        with mock.patch.object(self.plugin.cloud, "set_setting", flaky):
            self.plugin.write(MAX, 90)  # the send raises: its failure is recorded and the loop goes on
            with self.assertRaises(OwnerActive):
                self.plugin.write(MAX, 95)  # reports that failure, and the newer value is sent
        self.assertEqual(self.fake.value(MAX), 95)
        self.plugin.release(MAX)  # its done marker raises once inside the send loop: the aid stays DUE, the loop goes on
        done = self.plugin._done
        calls = []

        def raising_done(aid, tokens):
            calls.append(aid)
            if len(calls) == 1:
                raise RuntimeError("done failed")
            return done(aid, tokens)

        self.plugin.claim(MAX)
        with mock.patch.object(self.plugin, "_done", raising_done):
            self.plugin.release(MAX)
        self.assertIn(MAX, self.plugin._due)
        self.assertEqual(self.plugin.retry_releases(), 1)
        self.assertEqual(self.load_saved(), {})

    def test_a_claim_and_a_restore_pass_on_separate_threads_keep_the_saved_file_whole(self):
        """Two read-modify-writes of the saved file race: claim(BACKUP) on one thread, and the restore pass forgetting DUE
        MAX on another (its prior 5 is out of range). The claim's thread is held between its read and its store until the
        other thread has finished. Under the lock that thread waits, so the claim stores after it and MAX stays gone.
        Without the lock the claim stores a snapshot that still holds MAX."""
        plugin = self.make(self.root)  # unthreaded: a restore pass queues and nothing is sent
        plugin._kick = lambda: None
        plugin.refresh()
        plugin._store({MAX: 5})
        plugin._due.add(MAX)
        real_load = plugin._load
        entered, gate = threading.Event(), threading.Event()
        barrier = threading.Barrier(2)

        def hooked_load():
            data = real_load()
            if threading.current_thread().name == "claimer":
                entered.set()
                gate.wait(0.5)  # held between the read and the store, so the other thread gets its chance
            return data

        plugin._load = hooked_load
        errors = []

        def claimer():
            try:
                barrier.wait(10)
                plugin.claim(BACKUP)
            except Exception as exc:  # the thread's failure is the test's failure
                errors.append(exc)

        def restorer():
            try:
                barrier.wait(10)
                self.assertTrue(entered.wait(10))
                plugin.retry_releases()  # forgets MAX; the lock makes it wait for the claim's store
            except Exception as exc:
                errors.append(exc)
            finally:
                gate.set()

        threads = [threading.Thread(target=claimer, name="claimer"), threading.Thread(target=restorer, name="restorer")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(20)
        self.assertEqual(errors, [])
        self.assertEqual(set(self.load_saved()), {BACKUP})  # MAX's entry is gone and BACKUP's is stored
        self.assertNotIn(MAX, plugin._due)
        self.assertIn(BACKUP, plugin._claimed)

    def test_a_pair_move_queued_by_a_write_is_void_once_its_writer_is_released(self):
        """write(MAX, 60) queues BACKUP's pair move to 60 with MAX. MAX is released before that send runs, so the move is
        void: BACKUP is not moved, and its claim and entry stand."""
        self.fake.put(MAX, 90)
        self.fake.put(BACKUP, 80)
        self.refresh_read()
        self.hold(MAX, BACKUP)
        self.plugin._kick = lambda: None  # the sends wait in the queue until the test drains it
        self.plugin.write(MAX, 60)
        self.plugin.release(MAX)
        self.plugin._drain()
        self.assertEqual(self.fake.value(BACKUP), 80)
        self.assertFalse(self.sets(BACKUP))
        self.assertIn(BACKUP, self.plugin._claimed)

    def test_stop_never_starts_a_refresh_it_cannot_finish_before_its_deadline(self):
        """The view is stale and a restore is DUE. With less than READ_TIMEOUT_S left, stop() must not refresh: a read that
        takes 3 s would otherwise carry stop() past its 0.5 s deadline."""
        self.fake.put("xboost", 1)
        self.refresh_read()
        self.plugin.claim("xboost")
        self.plugin.write("xboost", 0)
        self.fake.mute = True
        self.plugin.release("xboost")  # its restore to 1 fails: DUE
        self.clock.advance(400)  # the view is stale
        calls = []
        real_read = self.plugin.cloud.read_quotas

        def slow_read(sn, timeout):
            calls.append(timeout)
            time.sleep(3.0)
            return real_read(sn, timeout)

        with mock.patch.object(self.plugin.cloud, "read_quotas", slow_read), \
                mock.patch.object(eco, "RELEASE_WAIT_S", 0.5):
            started = time.monotonic()
            reported = self.plugin.stop()
            elapsed = time.monotonic() - started
        self.assertLess(elapsed, 1.5)  # the deadline, not the slow read
        self.assertEqual(calls, [])
        self.assertEqual(reported, ["xboost"])

    def test_a_write_that_would_move_an_unclaimed_partner_raises_so_it_waits(self):
        """The device already breaks the pair rule and the requested key cannot move the partner that must yield: the write
        raises Refused (state-blocked: a later claim or read can clear it) rather than moving a partner nobody asked to move.
        Nothing is sent."""
        self.fake.put(MAX, 30)  # BACKUP 40 sits above MAX 30, and only MIN is claimed
        self.fake.put(BACKUP, 40)
        self.fake.put(MIN_D, 10)
        self.refresh_read()
        self.hold(MIN_D)
        with self.assertRaises(Refused) as ctx:
            self.plugin.write(MIN_D, 12)  # the unclaimed MAX would have to move
        self.assertIs(type(ctx.exception), Refused)
        self.assertEqual(self.fake.set_calls, [])
        self.fake.put(MIN_D, 30)  # MIN 30 sits above BACKUP 20, and only MAX is claimed by a fresh plugin
        self.fake.put(BACKUP, 20)
        self.fake.put(MAX, 90)
        plugin = self.make(self.root)
        plugin.refresh()
        plugin.claim(MAX)
        with self.assertRaises(Refused) as ctx:
            plugin.write(MAX, 95)  # the unclaimed BACKUP would have to move
        self.assertIs(type(ctx.exception), Refused)
        self.assertEqual(self.fake.set_calls, [])

    def test_a_write_no_order_of_moves_can_keep_the_pair_rule_and_is_refused(self):
        """Min discharge and max charge sit at 10 and unclaimed, and BACKUP is claimed at 10. Any BACKUP that keeps the rule
        needs 15 <= BACKUP <= 10, which no order of moves reaches: the write is refused, nothing is sent."""
        self.fake.put(MIN_D, 10)
        self.fake.put(BACKUP, 10)
        self.fake.put(MAX, 10)
        self.refresh_read()
        self.hold(BACKUP)
        with self.assertRaises(Refused) as ctx:
            self.plugin.write(BACKUP, 10)
        self.assertIs(type(ctx.exception), Refused)
        self.assertEqual(self.fake.set_calls, [])

    def test_core_unmanaging_three_claimed_pair_keys_in_one_config_change_lands_every_prior(self):
        """Three pair keys are claimed, MAX is lowered by a target and BACKUP yields below it, then one config change manages
        nothing. Every key returns to its prior: BACKUP is bounded while MAX is still claimed, and is restored with MAX."""
        core_dir = os.path.join(self.root, "unmanage")
        os.makedirs(core_dir)
        keys = [PREFIX + MIN_D, PREFIX + BACKUP, PREFIX + MAX]
        self.fake.put(MIN_D, 15)
        self.fake.put(BACKUP, 60)
        self.fake.put(MAX, 100)
        config = write_config(core_dir, keys, {PREFIX + MAX: 55})
        core = Core(config)
        core.clock = self.clock
        core.plugins["ecoflow"] = self.plugin
        core.plugin_enable("ecoflow", True, "test")
        for _ in range(6):
            self.tick(core)
        self.assertEqual(self.fake.value(MAX), 55)
        with open(config) as f:  # one config change: nothing is managed any more
            doc = json.load(f)
        doc["manage"] = []
        with open(config, "w") as f:
            json.dump(doc, f)
        for _ in range(6):
            self.tick(core)
        self.assertEqual((self.fake.value(MIN_D), self.fake.value(BACKUP), self.fake.value(MAX)), (15, 60, 100))
        self.assertEqual(self.load_saved(), {})

    def test_stop_with_a_stale_view_and_one_set_in_flight_returns_by_its_deadline(self):
        """stop() reads nothing. The view is stale and one set is blocked in the device, so the restore waits on the queue
        until the deadline. A read would wait behind that set (one lock in the app API), and a slow read is never called."""
        self.fake.put("xboost", 1)
        plugin, gate = self.gated_plugin()
        plugin.claim("xboost")
        plugin.write("xboost", 0)  # blocked in flight
        self.assertTrue(self.fake.set_entered.wait(10))
        plugin.release("xboost")  # its restore to 1 is queued behind the blocked set
        self.clock.advance(400)  # the view is stale
        calls = []
        real_read = plugin.cloud.read_quotas

        def slow_read(sn, timeout):
            calls.append(timeout)
            time.sleep(3.0)
            return real_read(sn, timeout)

        with mock.patch.object(plugin.cloud, "read_quotas", slow_read), \
                mock.patch.object(eco, "RELEASE_WAIT_S", 0.5):
            started = time.monotonic()
            reported = plugin.stop()
            elapsed = time.monotonic() - started
        self.assertLess(elapsed, 1.5)
        self.assertEqual(calls, [])
        self.assertEqual(reported, ["xboost"])
        gate.set()

    def test_a_saved_entry_no_claim_holds_is_due_after_a_restart_and_the_restore_pass_restores_it(self):
        self.refresh_read()
        self.plugin.claim(MAX)
        self.plugin.write(MAX, 90)  # saved prior 100
        restarted = self.make(self.root)  # the same saved file, and no claim
        restarted.refresh()
        self.assertEqual(restarted.retry_releases(), 1)
        self.assertEqual(self.fake.value(MAX), 100)
        self.assertEqual(self.load_saved(), {})

    def test_forgetting_an_aid_drops_the_failures_its_writes_left(self):
        self.refresh_read()
        self.plugin.claim(MAX)
        self.fake.mute = True
        self.plugin.write(MAX, 90)  # its set fails and is recorded against MAX
        self.fake.mute = False
        self.plugin._store({MAX: 5})  # the saved prior is now outside the range: the release forgets the entry
        self.plugin.release(MAX)
        self.clock.advance(400)
        self.plugin.refresh()
        self.plugin.claim(MAX)
        self.plugin.write(MAX, 80)  # the forgotten failure is not reported: this write is sent alone
        self.assertEqual(self.fake.value(MAX), 80)

    def test_a_voided_send_that_lands_updates_the_view_the_device_holds(self):
        plugin, gate = self.gated_plugin()
        plugin.claim(MAX)
        plugin.write(MAX, 90)  # in flight, held by the gate
        self.assertTrue(self.fake.set_entered.wait(10))
        plugin.release(MAX)  # its restore queues behind the held set
        plugin.claim(MAX)  # voids the in-flight write and the restore
        gate.set()
        self.settle(plugin)
        self.assertEqual(self.fake.value(MAX), 90)
        self.assertEqual(plugin.read()[MAX], 90)  # the view agrees with the device

    def test_a_replaced_send_voids_the_rest_of_its_plan_and_the_pair_rule_holds_after_every_set(self):
        """BACKUP (prior 60) and MAX (prior 100) are released while the app has moved MAX to 50. BACKUP's plan queues MAX at
        60 and BACKUP at 60, and MAX's own plan replaces MAX's 60 with 100. The replaced plan is void, so BACKUP is never
        sent 60 over MAX at 50. Every applied set is replayed against the pair rule."""
        self.fake.put(BACKUP, 60)
        self.fake.put(MAX, 100)
        self.refresh_read()
        self.plugin.claim(BACKUP)
        self.plugin.claim(MAX)
        self.fake.put(BACKUP, 40)
        self.fake.put(MAX, 50)
        self.plugin.refresh()
        state = {MIN_D: self.fake.value(MIN_D), BACKUP: 40, MAX: 50}
        start = len(self.fake.set_calls)
        self.plugin.release(BACKUP)  # bounded by the claimed MAX at 50: BACKUP yields to 50 and stays DUE
        self.plugin.release(MAX)
        for call in self.fake.set_calls[start:]:  # the pair rule after every applied set, first
            state[call["setting"]] = call["value"]
            self.assertTrue(state[MIN_D] + 5 <= state[BACKUP] <= state[MAX], state)
        self.assertEqual(self.set_log()[start:], [(BACKUP, 50), (MAX, 100), (BACKUP, 60)])
        self.assertEqual((self.fake.value(BACKUP), self.fake.value(MAX)), (60, 100))
        self.assertEqual(self.load_saved(), {})

    def test_a_failed_send_voids_the_rest_of_its_plan(self):
        """BACKUP (prior 60) and MAX (prior 60) are claimed; the app moves them to 40 and 50. BACKUP's release sets it to 50,
        under MAX. MAX's release plans MAX to 60 then BACKUP to 60, and the first of them fails: the rest of that plan is
        void, so BACKUP is never sent 60 over MAX at 50."""
        self.fake.put(BACKUP, 60)
        self.fake.put(MAX, 60)
        self.refresh_read()
        self.plugin.claim(BACKUP)
        self.plugin.claim(MAX)
        self.fake.put(BACKUP, 40)
        self.fake.put(MAX, 50)
        self.plugin.refresh()
        self.plugin.release(BACKUP)
        start = len(self.fake.set_calls)
        real = self.plugin.cloud.set_setting
        calls = []

        def fail_first(sn, setting, value, timeout):
            calls.append(setting)
            if len(calls) == 1:
                raise AppApiError("one send fails")  # MAX at 60: not applied
            return real(sn, setting, value, timeout)

        with mock.patch.object(self.plugin.cloud, "set_setting", fail_first):
            self.plugin.release(MAX)
        self.assertEqual(self.set_log()[start:], [])
        self.assertEqual((self.fake.value(BACKUP), self.fake.value(MAX)), (50, 50))
        self.assertIn(BACKUP, self.plugin._due)
        self.assertIn(MAX, self.plugin._due)

    def test_release_retry_backs_off_5_seconds_doubling_to_300(self):
        delay, seen = eco.RELEASE_RETRY_START_S, []
        for _ in range(7):
            delay = eco.retry_backoff(delay, due=True)
            seen.append(delay)
        self.assertEqual(seen, [10, 20, 40, 80, 160, 300, 300])
        self.assertEqual(eco.retry_backoff(delay, due=False), 5)

    def test_core_shutdown_releases_every_key_and_stop_returns_within_the_deadline(self):
        """Through the real core, with a second plugin: three claimed ecoflow keys and one probe key; the cloud is dead
        at shutdown. The probe's release runs, ecoflow's stop() returns, the whole shutdown stays under 20 s, and the
        entries stay saved because the releases did not land."""
        core_dir = os.path.join(self.root, "shutdown")
        os.makedirs(core_dir)
        keys = [PREFIX + MAX, PREFIX + "xboost", PREFIX + "car_charger", "probe/x"]
        targets = {PREFIX + MAX: 90, PREFIX + "xboost": 0, PREFIX + "car_charger": 1, "probe/x": 5}
        core = Core(write_config(core_dir, keys, targets))
        core.clock = self.clock
        core.plugins["ecoflow"] = self.plugin
        probe = ProbePlugin()
        core.plugins["probe"] = probe
        core.plugin_enable("ecoflow", True, "test")
        core.plugin_enable("probe", True, "test")
        self.tick(core)
        self.tick(core)
        self.assertEqual((self.fake.value(MAX), self.fake.value("xboost"), self.fake.value("car_charger")), (90, 0, 1))
        self.fake.mute = True  # the dead cloud
        started = time.monotonic()
        # 1 s here. The real 9 s and its fit in the core's 20 s are pinned beside READ_TIMEOUT_S above.
        with mock.patch.object(eco, "RELEASE_WAIT_S", 1):
            core.shutdown()
        self.assertGreaterEqual(time.monotonic() - started, 1.0)  # stop() used its whole wait on the dead cloud
        self.assertLess(time.monotonic() - started, 12.0)
        self.assertIn(("release", "x"), probe.calls)
        self.assertEqual(probe.calls[-1], ("stop",))
        self.assertEqual(self.load_saved().keys(), {MAX, "xboost", "car_charger"})  # the releases did not land
        self.assertEqual(self.fake.value(MAX), 90)  # nothing restored while the cloud is dead

    # ----- the vault store the core reads: NVAULT_CONFIG is never overwritten --------

    def test_vault_config_env_is_set_only_when_absent(self):
        with mock.patch.dict(os.environ):  # restored by setUp too; this keeps the test's own intent visible
            os.environ.pop("NVAULT_CONFIG", None)
            vault_credentials()
            self.assertEqual(os.environ["NVAULT_CONFIG"], VAULT_CONFIG)

    def test_vault_config_env_already_naming_our_path_is_left_alone(self):
        with mock.patch.dict(os.environ, {"NVAULT_CONFIG": VAULT_CONFIG}):
            vault_credentials()
            self.assertEqual(os.environ["NVAULT_CONFIG"], VAULT_CONFIG)

    def test_vault_config_env_naming_another_path_raises_owner_active(self):
        other = "/tmp/other-vault-config.json"
        with mock.patch.dict(os.environ, {"NVAULT_CONFIG": other}):
            with self.assertRaises(OwnerActive) as refused:
                vault_credentials()
            self.assertIn(other, str(refused.exception))
            self.assertEqual(os.environ["NVAULT_CONFIG"], other)


class VaultOverrideTests(unittest.TestCase):
    def run_read(self, extra, config=None):
        fake = types.ModuleType("vault_secrets.core")
        fake.get_secret_value = mock.Mock(return_value="tok")
        with mock.patch.dict(os.environ), mock.patch.dict(sys.modules, {"vault_secrets.core": fake}):
            os.environ.pop("NVAULT_CONFIG", None)
            if config is not None:
                os.environ["NVAULT_CONFIG"] = config
            os.environ.update(extra)
            with self.assertRaises(OwnerActive):
                appapi._read_vault_raw()
        fake.get_secret_value.assert_not_called()

    def test_vault_path_override_refused_with_config_unset(self):
        self.run_read({"NVAULT_VAULT_PATH": "/elsewhere"})

    def test_vault_path_override_refused_with_config_default(self):
        self.run_read({"NVAULT_VAULT_PATH": "/elsewhere"}, config=appapi.VAULT_CONFIG)

    def test_master_key_override_refused_with_config_unset(self):
        self.run_read({"NVAULT_MASTER_KEY_FILE": "/elsewhere.key"})

    def test_master_key_override_refused_with_config_default(self):
        self.run_read({"NVAULT_MASTER_KEY_FILE": "/elsewhere.key"}, config=appapi.VAULT_CONFIG)


if __name__ == "__main__":
    unittest.main()
