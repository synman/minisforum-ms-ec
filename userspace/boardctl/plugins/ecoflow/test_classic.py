"""DELTA 3 Classic tests: the messages of classic.py, and the plugin over a fake broker with a fake station that speaks
them. No network, no vault, no device."""
import base64
import json
import os
import shutil
import struct
import tempfile
import unittest

from userspace.boardctl.plugin import OwnerActive
from userspace.boardctl.plugins.ecoflow import EcoFlowPlugin, classic, mqtt
from userspace.boardctl.plugins.ecoflow.appapi import AppApi, AppApiError
from userspace.boardctl.plugins.ecoflow.test_ecoflow import CREDS, FakeClock, FakeCloud, FakeSocket

SN = "P321TEST00000001"  # made up
OTHER = "P321TEST00000002"
# the fields a set changes: Delta3SetCommand field -> DisplayPropertyUpload field (ef_delta3.proto)
SHOWN = {33: 270, 34: 271, 25: 25, 26: 146, 141: 147, 12: 18, 10: 19, 11: 20, 13: 17, 9: 195}
FLOWS = {76: (367,), 18: (33,), 19: (13, 14, 15, 16)}
# the station's status, as its fields: 86 % charge, 60 % limit, AC and USB on, 12 V off
FIELDS = {3: 181.0, 4: 181.0, 7: 0, 8: 60, 13: 14, 14: 14, 15: 14, 16: 14, 17: 0, 18: 1800, 19: 0, 20: 120, 25: 1, 33: 0,
          37: 0.0, 54: 181.0, 146: 0, 147: 1, 195: 1, 209: 500, 242: 86.0, 262: 86.04, 268: 3103, 269: 5939, 270: 60,
          271: 10, 361: 0.0, 367: 14, 368: -181.0}


def fixed(fields):
    """A status body: floats as fixed32, ints as varints."""
    out = b""
    for num, value in fields.items():
        out += classic._varint(num << 3 | 5) + struct.pack("<f", value) if isinstance(value, float) \
            else classic.encode([(num, value)])
    return out


def frame(body, cmd_id, seq=0x1234, masked=False, src=2, func=254):
    if masked:
        body = bytes(byte ^ (seq & 0xFF) for byte in body)
    return classic.encode([(1, [(1, body), (2, src), (6, 1 if masked else 0), (8, func), (9, cmd_id), (14, seq)])])


class StationSocket(FakeSocket):
    """The broker end, with bodies passed to the station as bytes."""

    def _handle(self, first, body):
        if first >> 4 != mqtt.PUBLISH:
            super()._handle(first, body)
            return
        topic, payload, pid = mqtt.publish_fields(first, body)
        self.out += mqtt.puback_packet(pid)
        for reply_topic, reply in self.cloud.answer(topic, payload):
            self.out += mqtt._packet(0x30, mqtt._str(reply_topic) + reply)


class Station(FakeCloud):
    """The app route with a DELTA 3 Classic behind it. It ignores a JSON request, as the real one does."""

    def __init__(self):
        super().__init__()
        self.fields = dict(FIELDS)
        self.sets = []         # (serial in the header, the decoded set fields)
        self.masked = True
        self.partial_first = False
        self.refuse = False    # answers config_ok 0 and applies nothing
        self.wrong_seq = False

    def open(self, host, port, timeout):
        self.opens += 1
        return StationSocket(self)

    def answer(self, topic, payload):
        leaf = topic.rsplit("/", 1)[-1]
        base = topic[:-len(leaf)]
        if self.mute or payload[:1] == b"{":
            return []
        (_, raw), = classic.decode(payload)
        header = dict(classic.decode(raw))
        if leaf == "get":
            assert (header[2], header[3]) == (32, 32) and 1 not in header, header
            full = [(base + "get_reply", frame(fixed(self.fields), 21, masked=self.masked))]
            if self.partial_first:
                full.insert(0, (base + "get_reply", frame(fixed({3: 1.0}), 21)))
            return full
        assert leaf == "set" and [header[k] for k in (2, 3, 4, 5, 8, 9, 11, 15, 16, 17)] == [32, 2, 1, 1, 254, 17, 1, 1, 19, 1]
        assert header[10] == len(header[1]), "data_len"
        fields = classic.decode(header[1])
        self.sets.append((header[25].decode(), fields))
        if self.confirm and not self.refuse:
            self.apply(dict(fields))
        if self.silent_sets:
            return []
        seq = header[14] + (1 if self.wrong_seq else 0)
        return [(base + "set_reply", frame(classic.encode([(1, 1), (2, 0 if self.refuse else 1)]), 18, seq, self.masked))]

    def apply(self, fields):
        for num, value in fields.items():
            if num in SHOWN:
                self.fields[SHOWN[num]] = value
            for flow in FLOWS.get(num, ()):
                self.fields[flow] = 14 if value else 0
        if 54 in fields and fields.get(125) == 0:  # 54 alone is acknowledged and not applied
            self.fields[209] = fields[54]
        if 43 in fields:
            backup = dict(classic.decode(fields[43]))
            self.fields[7], self.fields[8] = backup.get(1, 0), backup[2]


class MessageTests(unittest.TestCase):
    def test_the_charge_limit_set_is_the_known_good_frame(self):
        """The body is what ecoflow-mcp's encodeCmsMaxChgSoc builds: field 33, varint."""
        message, seq, readback = classic.set_request(SN, "max_charge_soc", 65, {})
        (_, raw), = classic.decode(message)
        header = dict(classic.decode(raw))
        self.assertEqual(header[1], bytes([0x88, 0x02, 65]))
        self.assertEqual((header[14], header[25]), (seq, SN.encode()))
        self.assertEqual(readback, "bms_emsStatus.maxChargeSoc")

    def test_the_charge_power_body_is_the_app_s_own_bytes(self):
        """delta3.py: b0 03 <watts> e8 07 00, captured from the app."""
        (_, raw), = classic.decode(classic.set_request(SN, "ac_charge_watts", 500, {})[0])
        self.assertEqual(dict(classic.decode(raw))[1], bytes.fromhex("b003f403e80700"))

    def test_status_reads_masked_raw_and_base64_frames_alike(self):
        want = classic.status(frame(fixed(FIELDS), 21))
        masked = frame(fixed(FIELDS), 21, masked=True)
        self.assertEqual(classic.status(masked), want)
        self.assertEqual(classic.status(base64.b64encode(masked)), want)
        self.assertEqual(want["inv.outputWatts"], 181.0)  # the station signs it
        self.assertEqual(want["bms_emsStatus.lcdShowSoc"], 86.0)

    def test_our_own_frames_are_never_unmasked(self):
        body = fixed(FIELDS)
        sent = classic.encode([(1, [(1, body), (2, 32), (6, 1), (8, 254), (9, 21), (14, 7)])])
        self.assertEqual(classic.status(sent)["bms_emsStatus.maxChargeSoc"], 60)

    def test_a_partial_or_foreign_frame_is_no_status(self):
        for payload in (frame(fixed({3: 1.0}), 21), frame(fixed(FIELDS), 22), frame(fixed(FIELDS), 21, func=32), b"",
                        b'{"operateType": "latestQuotas"}', b"\x0a\xff", b"\x0a", b"\x00\x01", b"\x0b", b"\xff" * 12,
                        frame(fixed(FIELDS) + classic.encode([(999, b"x" * classic.MAX_FRAME)]), 21)):
            with self.subTest(payload=payload[:20]), self.assertRaises(ValueError):
                classic.status(payload)

    def test_a_message_cut_inside_a_field_is_refused(self):
        for cut in (b"\x0a\x05ab", b"\x1d\x00\x00", b"\x09\x00"):
            with self.subTest(cut=cut), self.assertRaises(ValueError):
                classic.decode(cut)

    def test_a_switch_reads_nothing_on_a_passing_flow_code(self):
        for num, key in ((367, "mppt.cfgAcEnabled"), (33, "pd.carState")):
            for code, want in ((14, 1), (4, 0), (0, 0), (9, None)):
                with self.subTest(field=num, code=code):
                    self.assertEqual(classic.status(frame(fixed({**FIELDS, num: code}), 21)).get(key), want)

    def test_usb_is_on_when_one_port_is_and_off_only_when_all_are(self):
        for codes, want in (((14, 0, 0, 0), 1), ((0, 0, 4, 0), 0), ((0, 9, 0, 0), None)):
            fields = {**FIELDS, **dict(zip(classic.FLOW_USB, codes))}
            self.assertEqual(classic.status(frame(fixed(fields), 21)).get("pd.dcOutState"), want, codes)

    def test_a_lost_number_reads_nothing(self):
        self.assertNotIn("pd.wattsInSum", classic.status(frame(fixed({**FIELDS, 3: float("nan")}), 21)))

    def test_every_message_has_its_own_int32_seq(self):
        seqs = {classic.set_request(SN, "xboost", 1, {})[1] for _ in range(50)}
        self.assertGreater(len(seqs), 45)
        self.assertTrue(all(0 < seq < 2 ** 31 for seq in seqs))


class PluginTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ecoflow-classic")
        self.addCleanup(shutil.rmtree, self.root, True)
        self.clock, self.fake = FakeClock(), Station()
        self.plugin = self.make(SN)

    def make(self, serial):
        api = AppApi(credentials=lambda: CREDS, http=self.fake.http, opener=self.fake.open, readback_poll=0,
                     clock=self.clock, sleep=self.clock.advance)
        return EcoFlowPlugin(root=self.root, cloud=api, clock=self.clock, threaded=False, serial=serial)

    def read(self):
        self.plugin.refresh()
        return self.plugin.read()

    def test_the_readings_come_through_under_the_same_names(self):
        got = self.read()
        want = {"online": 1, "soc_percent": 86.0, "max_charge_soc": 60, "min_discharge_soc": 10, "backup_reserve_soc": 60,
                "soc_over_cap": 26.0, "ac_input_watts": 181.0, "ac_output_watts": 181.0, "ac_output": 1, "dc_output": 1,
                "car_charger": 0, "xboost": 1, "quiet_mode": 0, "ac_charge_watts": 500, "grid_bypass_disabled": 0,
                "ac_always_on": 1, "backup_reserve_enabled": 0, "screen_timeout_seconds": 1800, "ac_timeout_minutes": 0,
                "car_timeout_minutes": 120, "unit_timeout_minutes": 0, "discharge_remaining_minutes": 3103,
                "charge_remaining_minutes": 5939, "car_input_current_ma": None, "solar_charge_priority": None}
        self.assertEqual({key: got[key] for key in want}, want)

    def test_every_setting_lands_and_goes_back(self):
        """Each key is claimed, set, read back from the station, and given back its first value."""
        targets = {"max_charge_soc": 65, "min_discharge_soc": 5, "backup_reserve_soc": 50, "ac_charge_watts": 800,
                   "ac_output": 0, "xboost": 0, "car_charger": 1, "dc_output": 0, "quiet_mode": 1,
                   "grid_bypass_disabled": 1, "ac_always_on": 0, "screen_timeout_seconds": 60, "ac_timeout_minutes": 30,
                   "car_timeout_minutes": 60, "unit_timeout_minutes": 120}
        self.assertEqual(set(targets) | {"backup_reserve_enabled"}, set(classic.SETTINGS))
        for aid, target in targets.items():
            with self.subTest(aid=aid):
                before = self.read()[aid]
                self.assertNotEqual(before, target)
                self.plugin.claim(aid)
                self.plugin.write(aid, target)
                self.assertEqual(self.read()[aid], target)
                self.assertEqual(self.plugin.release(aid), [])
                self.assertEqual(self.read()[aid], before)
        self.assertEqual({sn for sn, _ in self.fake.sets}, {SN})

    def test_the_backup_reserve_turns_off_and_keeps_its_level(self):
        self.fake.fields[7] = 1
        self.read()
        self.plugin.claim("backup_reserve_enabled")
        self.plugin.write("backup_reserve_enabled", 0)
        got = self.read()
        self.assertEqual((got["backup_reserve_enabled"], got["backup_reserve_soc"]), (0, 60))

    def test_a_backup_reserve_level_turns_the_reserve_on(self):
        """As on the DELTA 3 1500, whose command sends isConfig 1 with the level."""
        self.read()
        self.plugin.claim("backup_reserve_soc")
        self.plugin.write("backup_reserve_soc", 50)
        got = self.read()
        self.assertEqual((got["backup_reserve_enabled"], got["backup_reserve_soc"]), (1, 50))

    def test_a_setting_the_station_lacks_is_never_claimed_or_sent(self):
        self.read()
        for aid in ("car_input_current_ma", "solar_charge_priority"):
            with self.assertRaises(RuntimeError):
                self.plugin.claim(aid)
            with self.assertRaisesRegex(AppApiError, "no EcoFlow command"):
                self.plugin.cloud.set_setting(SN, aid, 1)
        self.assertEqual(self.fake.sets, [])

    def test_a_partial_status_is_passed_over(self):
        self.fake.partial_first = True
        self.assertEqual(self.read()["max_charge_soc"], 60)

    def test_an_acknowledged_set_that_does_not_show_is_not_confirmed(self):
        self.fake.confirm = False
        result = self.plugin.cloud.set_setting(SN, "max_charge_soc", 65)
        self.assertEqual((result["acknowledged"], result["confirmed"], result["observed"]), (True, False, 60))

    def test_a_refused_set_is_not_acknowledged(self):
        self.fake.refuse = True
        result = self.plugin.cloud.set_setting(SN, "max_charge_soc", 65)
        self.assertEqual((result["acknowledged"], result["confirmed"]), (False, False))

    def test_another_client_s_set_reply_is_not_ours(self):
        self.fake.wrong_seq = True
        result = self.plugin.cloud.set_setting(SN, "max_charge_soc", 65)
        self.assertEqual((result["acknowledged"], result["confirmed"]), (False, True))  # the readback decides
        self.assertIn("no set_reply", result["note"])

    def test_a_silent_station_reads_offline(self):
        self.read()
        self.fake.mute = True
        self.clock.advance(130)
        self.assertFalse(self.plugin.refresh())
        got = self.plugin.read()
        self.assertEqual((got["online"], got["max_charge_soc"]), (0, None))

    def test_one_station_s_saved_values_are_never_given_to_another(self):
        self.read()
        self.plugin.claim("max_charge_soc")
        self.plugin.write("max_charge_soc", 80)
        self.plugin.stop()
        other = self.make(OTHER)
        other.refresh()
        other.read()
        other.retry_releases()
        self.assertEqual({sn for sn, _ in self.fake.sets}, {SN})
        self.assertIsNone(other.prior("max_charge_soc"))
        with open(os.path.join(self.root, "var", "lib", "boardctl", f"ecoflow-saved-{SN}.json")) as f:
            self.assertEqual(json.load(f), {"max_charge_soc": 60})


class SerialTests(PluginTests):
    """The serial comes from the config, once."""

    def make(self, serial):
        plugin = super().make(None)
        plugin.enabled({"plugins": {"ecoflow": {"enabled": True, "serial": serial}}})
        return plugin

    def test_with_no_usable_serial_nothing_is_read_or_claimed(self):
        for entry in ({}, {"serial": None}, {"serial": 7}, {"serial": "P321/../x"}, {"serial": "short"}, None):
            with self.subTest(entry=entry):
                plugin = super().make(None)
                self.assertFalse(plugin.enabled({"plugins": {"ecoflow": entry}}))
                self.assertFalse(plugin.refresh())
                self.assertEqual(plugin.read()["online"], 0)
                with self.assertRaisesRegex(OwnerActive, "plugins.ecoflow.serial"):
                    plugin.claim("max_charge_soc")
        self.assertEqual((self.fake.opens, os.listdir(self.root)), (0, []))

    def test_a_changed_serial_waits_for_the_next_start(self):
        self.plugin.enabled({"plugins": {"ecoflow": {"serial": OTHER}}})
        self.read()
        self.plugin.claim("max_charge_soc")
        self.plugin.write("max_charge_soc", 70)
        self.assertEqual({sn for sn, _ in self.fake.sets}, {SN})

    def test_a_serial_set_later_still_restores_what_the_last_run_left(self):
        self.read()
        self.plugin.claim("max_charge_soc")
        self.plugin.write("max_charge_soc", 80)
        late = super().make(None)
        late.read()  # no serial yet
        late.enabled({"plugins": {"ecoflow": {"serial": SN}}})
        late.refresh()
        late.read()
        late.retry_releases()
        self.assertEqual(self.fake.fields[270], 60)


if __name__ == "__main__":
    unittest.main()
