"""Tests for the lanes plugin: config lanes, lane specs and bearer keys, slots and metrics mapping, timeouts,
staleness, read-only, body cap."""
import contextlib
import http.server
import io
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest import mock

from userspace.boardctl.plugin import Plugin
from userspace.boardctl.plugins.lanes import (DOWN, MAX_BODY, MAX_KEY, PERIOD, PLUGIN, STALE, TIMEOUT, LanesPlugin,
                                              _lanes_from, http_get)
from userspace.tests.log_checks import Env

HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN_SRC = os.path.join(HERE, "__init__.py")
FORBIDDEN_IMPORT = re.compile(r"^\s*(?:from\s+\.|from\s+\S*plugins\.|import\s+\S*plugins\.|"
                              r"from\s+\S*(policy|client)\S*\s+import|import\s+\S*(policy|client)\S*)", re.M)
SLOTS = '[{"id": 0, "is_processing": true}, {"id": 1, "is_processing": false}]'
METRICS = ("# HELP llamacpp:predicted_tokens_seconds Average generation throughput\n"
           "# TYPE llamacpp:predicted_tokens_seconds gauge\n"
           "llamacpp:predicted_tokens_seconds 41.5\n"
           "llamacpp:requests_processing 1\n")
CONFIG = {"plugins": {"lanes": {"enabled": True, "lanes": {"chat": 8080, "embed": 8081}}}}


class FakeClock:
    def __init__(self, t=0.0):
        self.t = t

    def __call__(self):
        return self.t


class FakeGetter:
    def __init__(self, routes):
        self.routes = routes
        self.calls = []
        self.headers = []

    def __call__(self, url, headers=None):
        self.calls.append(url)
        self.headers.append(dict(headers or {}))
        result = self.routes[url]
        if isinstance(result, Exception):
            raise result
        return result


def healthy_routes():
    routes = {}
    for port in (8080, 8081):
        routes[f"http://127.0.0.1:{port}/slots"] = SLOTS
        routes[f"http://127.0.0.1:{port}/metrics"] = METRICS
    return routes


def source():
    with open(PLUGIN_SRC) as f:
        return f.read()


class CountingLock:
    def __init__(self, inner):
        self.inner = inner
        self.count = 0

    def __enter__(self):
        self.count += 1
        return self.inner.__enter__()

    def __exit__(self, *exc):
        return self.inner.__exit__(*exc)


# A /proc/net/route copy: the LAN 10.151.51.0/24 and a Docker bridge 172.30.88.0/24 linked, a default and
# 172.20.0.0/16 via the gateway 10.151.51.1.
ROUTE_TABLE = ("Iface\tDestination\tGateway \tFlags\tRefCnt\tUse\tMetric\tMask\t\tMTU\tWindow\tIRTT\n"
               "eno3\t00000000\t0133970A\t0003\t0\t0\t1002\t00000000\t0\t0\t0\n"
               "eno3\t0033970A\t00000000\t0001\t0\t0\t1002\t00FFFFFF\t0\t0\t0\n"
               "br-f9d6d1509a54\t00581EAC\t00000000\t0001\t0\t0\t0\t00FFFFFF\t0\t0\t0\n"
               "eno3\t000014AC\t0133970A\t0003\t0\t0\t0\t0000FFFF\t0\t0\t0\n")  # 172.20.0.0/16 via the LAN gateway


class LanesTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.route_file = os.path.join(tmp.name, "route")
        with open(self.route_file, "w") as f:
            f.write(ROUTE_TABLE)
        patcher = mock.patch("userspace.boardctl.plugins.lanes.ROUTES", self.route_file)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_keyed_lane_off_link_reads_down_and_sends_no_key(self):
        path = os.path.join(os.path.dirname(self.route_file), "key")
        with open(path, "w") as f:
            f.write("k\n")
        for host in ("172.20.0.5", "172.30.89.2"):  # inside 172.16.0.0/12: one routed via the gateway, one on no route
            with self.subTest(host=host):
                plugin = self.make({})
                plugin.set_lanes({"chat": {"host": host, "port": 8080, "auth_file": path}})
                plugin.poll_once(0.0)
                self.assertEqual(self.getter.calls, [])
                self.assertEqual(plugin.read()["lanes.chat.up"], 0)
        os.remove(self.route_file)  # an unreadable table fails closed
        plugin = self.make()
        plugin.set_lanes({"chat": {"host": "172.30.88.10", "port": 8080, "auth_file": path}})
        plugin.poll_once(0.0)
        self.assertEqual(self.getter.calls, [])

    def test_most_specific_route_decides_the_link(self):
        path = os.path.join(os.path.dirname(self.route_file), "key")
        with open(path, "w") as f:
            f.write("k\n")
        with open(self.route_file, "w") as f:
            f.write(ROUTE_TABLE + "eno3\t80581EAC\t0133970A\t0003\t0\t0\t0\t80FFFFFF\t0\t0\t0\n")
        plugin = self.make({})
        plugin.set_lanes({"chat": {"host": "172.30.88.200", "port": 8080, "auth_file": path}})
        plugin.poll_once(0.0)
        self.assertEqual(self.getter.calls, [])
        self.assertEqual(plugin.read()["lanes.chat.up"], 0)
        routes = {"http://172.30.88.10:8080/slots": SLOTS, "http://172.30.88.10:8080/metrics": METRICS}
        plugin = self.make(routes)
        plugin.set_lanes({"chat": {"host": "172.30.88.10", "port": 8080, "auth_file": path}})
        plugin.poll_once(0.0)
        self.assertEqual(self.getter.calls, ["http://172.30.88.10:8080/slots", "http://172.30.88.10:8080/metrics"])
        self.assertEqual(plugin.read()["lanes.chat.up"], 1)

    def test_a_gateway_less_route_that_is_not_a_docker_bridge_sends_no_key(self):
        path = os.path.join(os.path.dirname(self.route_file), "key")
        with open(path, "w") as f:
            f.write("k\n")
        for iface in ("wg0", "tun0", "eno3", "br-f9d6", "docker1"):
            with self.subTest(iface=iface):
                with open(self.route_file, "w") as f:  # 172.31.0.0/16, linked with no gateway
                    f.write(ROUTE_TABLE + f"{iface}\t00001FAC\t00000000\t0001\t0\t0\t0\t0000FFFF\t0\t0\t0\n")
                plugin = self.make({})
                plugin.set_lanes({"chat": {"host": "172.31.0.5", "port": 8080, "auth_file": path}})
                plugin.poll_once(0.0)
                self.assertEqual(self.getter.calls, [])
                self.assertEqual(plugin.read()["lanes.chat.up"], 0)
        with open(self.route_file, "w") as f:
            f.write(ROUTE_TABLE + "docker0\t00001FAC\t00000000\t0001\t0\t0\t0\t0000FFFF\t0\t0\t0\n")
        routes = {"http://172.31.0.5:8080/slots": SLOTS, "http://172.31.0.5:8080/metrics": METRICS}
        plugin = self.make(routes)
        plugin.set_lanes({"chat": {"host": "172.31.0.5", "port": 8080, "auth_file": path}})
        plugin.poll_once(0.0)
        self.assertEqual(plugin.read()["lanes.chat.up"], 1)

    def test_equal_prefix_tie_goes_to_lowest_metric(self):
        path = os.path.join(os.path.dirname(self.route_file), "key")
        with open(path, "w") as f:
            f.write("k\n")
        header = ROUTE_TABLE.splitlines(True)[0]
        with open(self.route_file, "w") as f:
            f.write(header + "eno3\t00581EAC\t0133970A\t0003\t0\t0\t100\t00FFFFFF\t0\t0\t0\n"
                    + "br-f9d6d1509a54\t00581EAC\t00000000\t0001\t0\t0\t0\t00FFFFFF\t0\t0\t0\n")
        routes = {"http://172.30.88.10:8080/slots": SLOTS, "http://172.30.88.10:8080/metrics": METRICS}
        plugin = self.make(routes)
        plugin.set_lanes({"chat": {"host": "172.30.88.10", "port": 8080, "auth_file": path}})
        plugin.poll_once(0.0)
        self.assertEqual(self.getter.calls, ["http://172.30.88.10:8080/slots", "http://172.30.88.10:8080/metrics"])
        self.assertEqual(plugin.read()["lanes.chat.up"], 1)

    def make(self, routes=None, clock=None, threaded=False):
        self.getter = FakeGetter(routes if routes is not None else healthy_routes())
        self.clock = clock or FakeClock()
        return LanesPlugin(clock=self.clock, getter=self.getter, threaded=threaded)

    def test_default_is_disabled(self):
        plugin = self.make()
        self.assertFalse(plugin.default_enabled)
        self.assertFalse(plugin.enabled({}))

    def test_lanes_come_from_config(self):
        plugin = self.make()
        self.assertTrue(plugin.enabled(CONFIG))
        plugin.poll_once(0.0)
        got = plugin.read()
        self.assertEqual(got["lanes.chat.up"], 1)
        self.assertEqual(got["lanes.embed.up"], 1)
        self.assertEqual(set(got), {f"lanes.{n}.{k}" for n in ("chat", "embed")
                                    for k in ("up", "slots_total", "slots_busy", "tokens_per_s",
                                              "requests_processing")})

    def test_constructor_lanes_and_set_lanes(self):
        self.make()
        plugin = LanesPlugin(lanes={"chat": 8080}, clock=self.clock, getter=self.getter, threaded=False)
        plugin.poll_once(0.0)
        self.assertEqual(set(plugin.read()), {f"lanes.chat.{k}" for k in
                                              ("up", "slots_total", "slots_busy", "tokens_per_s",
                                               "requests_processing")})
        plugin.set_lanes({"embed": 8081})
        plugin.poll_once(0.0)
        self.assertEqual(plugin.read()["lanes.embed.up"], 1)
        self.assertNotIn("lanes.chat.up", plugin.read())

    def test_malformed_config_gives_no_lanes(self):
        bad_values = [None, [], "8080", {"chat": "8080"}, {"chat": True}, {"chat": 0}, {"chat": 70000},
                      {"": 8080}, {"chat": 8080, "embed": None}, {1: 8080}]
        for bad in bad_values:
            with self.subTest(bad=bad):
                plugin = self.make()
                plugin.set_lanes(bad)
                plugin.poll_once(0.0)
                self.assertEqual(plugin.read(), {})
        for cfg in ({}, {"plugins": {}}, {"plugins": {"lanes": {"lanes": None}}}, {"plugins": {"lanes": "x"}}):
            with self.subTest(cfg=cfg):
                plugin = self.make()
                plugin.enabled(cfg)
                plugin.poll_once(0.0)
                self.assertEqual(plugin.read(), {})

    def test_slots_and_metrics_map_to_values(self):
        plugin = self.make()
        plugin.set_lanes({"chat": 8080})
        plugin.poll_once(0.0)
        got = plugin.read()
        self.assertEqual(got["lanes.chat.up"], 1)
        self.assertEqual(got["lanes.chat.slots_total"], 2)
        self.assertEqual(got["lanes.chat.slots_busy"], 1)
        self.assertEqual(got["lanes.chat.tokens_per_s"], 41.5)
        self.assertEqual(got["lanes.chat.requests_processing"], 1.0)

    def test_metric_absent_is_none_and_lane_stays_up(self):
        routes = healthy_routes()
        routes["http://127.0.0.1:8080/metrics"] = "llamacpp:requests_processing 2\n"
        plugin = self.make(routes)
        plugin.set_lanes({"chat": 8080})
        plugin.poll_once(0.0)
        got = plugin.read()
        self.assertIsNone(got["lanes.chat.tokens_per_s"])
        self.assertEqual(got["lanes.chat.requests_processing"], 2.0)
        self.assertEqual(got["lanes.chat.up"], 1)

    def test_non_numeric_metric_fails_the_poll(self):
        routes = healthy_routes()
        routes["http://127.0.0.1:8080/metrics"] = "llamacpp:predicted_tokens_seconds abc\n"
        plugin = self.make(routes)
        plugin.set_lanes({"chat": 8080})
        plugin.poll_once(0.0)
        self.assertEqual(plugin.read()["lanes.chat.up"], 0)
        self.assertIsNone(plugin.read()["lanes.chat.slots_total"])

    def test_non_finite_metric_reads_as_none(self):
        for bad in ("NaN", "+Inf", "-Inf", "1e999", "-1e999"):
            with self.subTest(bad=bad):
                routes = healthy_routes()
                routes["http://127.0.0.1:8080/metrics"] = (f"llamacpp:predicted_tokens_seconds {bad}\n"
                                                           f"llamacpp:requests_processing {bad}\n")
                plugin = self.make(routes)
                plugin.set_lanes({"chat": 8080})
                plugin.poll_once(0.0)
                got = plugin.read()
                self.assertIsNone(got["lanes.chat.tokens_per_s"])
                self.assertIsNone(got["lanes.chat.requests_processing"])
                self.assertEqual(got["lanes.chat.up"], 1)
                self.assertEqual(got["lanes.chat.slots_total"], 2)

    def test_non_finite_readings_serialize_as_strict_json(self):
        routes = healthy_routes()
        routes["http://127.0.0.1:8080/metrics"] = ("llamacpp:predicted_tokens_seconds NaN\n"
                                                   "llamacpp:requests_processing -Inf\n")
        routes["http://127.0.0.1:8081/metrics"] = ("llamacpp:predicted_tokens_seconds +Inf\n"
                                                   "llamacpp:requests_processing 1e999\n")
        plugin = self.make(routes)
        plugin.enabled(CONFIG)
        plugin.poll_once(0.0)
        got = plugin.read()
        self.assertIsNone(got["lanes.chat.tokens_per_s"])
        self.assertIsNone(got["lanes.embed.requests_processing"])
        json.dumps(got, allow_nan=False)

    def test_lane_timeout_reads_down(self):
        routes = healthy_routes()
        routes["http://127.0.0.1:8081/slots"] = TimeoutError("timed out")
        plugin = self.make(routes)
        plugin.enabled(CONFIG)
        plugin.poll_once(0.0)
        got = plugin.read()
        self.assertEqual(got["lanes.embed.up"], 0)
        for key in ("slots_total", "slots_busy", "tokens_per_s", "requests_processing"):
            self.assertIsNone(got[f"lanes.embed.{key}"], key)
        self.assertEqual(got["lanes.chat.up"], 1)

    def test_non_list_slots_or_bad_json_reads_down(self):
        for body in ('{"slots": []}', "not json", "[1,"):
            with self.subTest(body=body):
                routes = healthy_routes()
                routes["http://127.0.0.1:8080/slots"] = body
                plugin = self.make(routes)
                plugin.set_lanes({"chat": 8080})
                plugin.poll_once(0.0)
                self.assertEqual(plugin.read()["lanes.chat.up"], 0)

    def test_staleness_uses_injected_clock(self):
        clock = FakeClock(100.0)
        plugin = self.make(clock=clock)
        plugin.enabled(CONFIG)
        self.assertTrue(all(v is None for v in plugin.read().values()))  # no poll yet
        plugin.poll_once(clock())
        clock.t = 100.0 + STALE
        self.assertEqual(plugin.read()["lanes.chat.up"], 1)
        clock.t = 100.0 + STALE + 0.5
        self.assertTrue(all(v is None for v in plugin.read().values()))
        self.assertEqual(STALE, 15.0)

    def test_poll_period_is_five_seconds(self):
        self.assertEqual(PERIOD, 5.0)

    def test_read_makes_no_getter_call(self):
        plugin = self.make()
        plugin.enabled(CONFIG)
        plugin.read()
        plugin.poll_once(0.0)
        self.getter.calls.clear()
        plugin.read()
        plugin.read()
        self.assertEqual(self.getter.calls, [])

    def test_unthreaded_read_starts_no_thread(self):
        plugin = self.make()
        plugin.enabled(CONFIG)
        plugin.read()
        self.assertIsNone(plugin._thread)
        self.assertEqual(self.getter.calls, [])

    def test_no_actuators(self):
        plugin = self.make()
        self.assertEqual(plugin.actuators(), [])
        for method in ("claim", "write", "release", "floor"):
            with self.subTest(method=method):
                self.assertIs(getattr(LanesPlugin, method), getattr(Plugin, method))

    def test_values_are_numbers_or_none(self):
        routes = healthy_routes()
        routes["http://127.0.0.1:8081/metrics"] = TimeoutError("down")
        plugin = self.make(routes)
        plugin.enabled(CONFIG)
        plugin.poll_once(0.0)
        for key, value in plugin.read().items():
            with self.subTest(key=key):
                self.assertTrue(value is None or (isinstance(value, (int, float)) and not isinstance(value, bool)))

    def test_body_read_is_capped_at_one_mib(self):
        resp = mock.MagicMock()
        resp.__enter__.return_value = resp
        resp.read.return_value = b"[]"
        opener = mock.MagicMock()
        opener.open.return_value = resp
        with mock.patch("userspace.boardctl.plugins.lanes._OPENER", opener):
            self.assertEqual(http_get("http://127.0.0.1:8080/slots"), "[]")
        resp.read.assert_called_once_with(MAX_BODY)
        self.assertEqual(MAX_BODY, 1 << 20)
        self.assertEqual(opener.open.call_args.kwargs.get("timeout"), 1.0)

    def test_threaded_poll_and_stop_within_two_seconds(self):
        seen = threading.Event()
        routes = healthy_routes()
        inner = FakeGetter(routes)

        def getter(url, headers=None):
            seen.set()
            return inner(url, headers)

        plugin = LanesPlugin(lanes={"chat": 8080}, getter=getter, threaded=True)
        plugin.read()
        self.assertTrue(seen.wait(2.0))
        deadline = time.monotonic() + 2.0
        while plugin.read()["lanes.chat.up"] is None and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(plugin.read()["lanes.chat.up"], 1)
        start = time.monotonic()
        plugin.stop()
        self.assertLess(time.monotonic() - start, 2.0)
        self.assertFalse(plugin._thread.is_alive())

    def test_shipped_constants(self):
        self.assertEqual(STALE, 3 * PERIOD)
        self.assertEqual(STALE, 15.0)
        self.assertEqual(TIMEOUT, 1.0)
        self.assertEqual(MAX_BODY, 1 << 20)
        self.assertEqual(DOWN, {"up": 0, "slots_total": None, "slots_busy": None,
                                "tokens_per_s": None, "requests_processing": None})

    def test_poll_cadence_waits_one_period(self):
        plugin = self.make()
        plugin.enabled(CONFIG)
        waits = []

        class StopOnce:
            def wait(self, timeout):
                waits.append(timeout)
                if len(waits) > 1:
                    raise AssertionError("poll loop kept running after stop")
                return True

        plugin._stop = StopOnce()
        plugin._run()
        self.assertEqual(waits, [PERIOD])

    def test_module_defaults(self):
        plugin = LanesPlugin()
        self.assertIs(plugin.clock, time.monotonic)
        self.assertIs(plugin._getter, http_get)
        self.assertTrue(plugin._threaded)
        self.assertIsInstance(PLUGIN, LanesPlugin)
        self.assertEqual(PLUGIN.name, "lanes")

    def test_port_bounds_are_inclusive(self):
        for port in (1, 65535):
            with self.subTest(port=port):
                plugin = self.make()
                plugin.set_lanes({"chat": port})
                self.assertEqual(plugin._lanes, {"chat": ("127.0.0.1", port, None)})

    def test_one_bad_entry_voids_all_lanes(self):
        for bad in ({"": 8080, "chat": 8080}, {1: 8080, "chat": 8080}, {"chat": 8080, "embed": 8081.0},
                    {"chat": 8080, "embed": True}):
            with self.subTest(bad=bad):
                plugin = self.make()
                plugin.set_lanes(bad)
                plugin.poll_once(0.0)
                self.assertEqual(plugin.read(), {})

    def test_constructor_rejects_malformed_lanes(self):
        self.make()
        plugin = LanesPlugin(lanes={"chat": "8080"}, clock=self.clock, getter=self.getter, threaded=False)
        plugin.poll_once(0.0)
        self.assertEqual(plugin.read(), {})

    def test_busy_counts_only_processing_dict_slots(self):
        routes = healthy_routes()
        routes["http://127.0.0.1:8080/slots"] = '[1, {}, {"is_processing": null}, {"is_processing": true}]'
        plugin = self.make(routes)
        plugin.set_lanes({"chat": 8080})
        plugin.poll_once(0.0)
        got = plugin.read()
        self.assertEqual(got["lanes.chat.up"], 1)
        self.assertEqual(got["lanes.chat.slots_total"], 4)
        self.assertEqual(got["lanes.chat.slots_busy"], 1)

    def test_labelled_and_tab_separated_metrics(self):
        routes = healthy_routes()
        routes["http://127.0.0.1:8080/metrics"] = ('llamacpp:requests_processing{slot="0"} 3\n'
                                                   "llamacpp:predicted_tokens_seconds\t12.5\n")
        plugin = self.make(routes)
        plugin.set_lanes({"chat": 8080})
        plugin.poll_once(0.0)
        got = plugin.read()
        self.assertEqual(got["lanes.chat.requests_processing"], 3.0)
        self.assertEqual(got["lanes.chat.tokens_per_s"], 12.5)

    def test_body_decodes_invalid_utf8_with_replacement(self):
        resp = mock.MagicMock()
        resp.__enter__.return_value = resp
        resp.read.return_value = b"[\xff]"
        opener = mock.MagicMock()
        opener.open.return_value = resp
        with mock.patch("userspace.boardctl.plugins.lanes._OPENER", opener):
            self.assertEqual(http_get("http://127.0.0.1:8080/slots"), "[�]")

    def test_removed_lane_is_not_revived_by_stale_value(self):
        plugin = self.make()
        plugin.set_lanes({"chat": 8080})
        plugin.poll_once(0.0)
        plugin.set_lanes({"embed": 8081})
        plugin.poll_once(0.0)
        plugin.set_lanes({"chat": 8080})
        self.assertIsNone(plugin.read()["lanes.chat.up"])

    def test_poll_does_not_swallow_interrupts(self):
        def getter(url, headers=None):
            raise KeyboardInterrupt

        plugin = LanesPlugin(lanes={"chat": 8080}, clock=FakeClock(), getter=getter, threaded=False)
        with self.assertRaises(KeyboardInterrupt):
            plugin.poll_once(0.0)

    def test_lock_guards_snapshot_write_and_read(self):
        plugin = self.make()
        plugin.enabled(CONFIG)
        plugin._lock = CountingLock(plugin._lock)
        plugin.poll_once(0.0)
        self.assertEqual(plugin._lock.count, 2)
        plugin._lock.count = 0
        plugin.set_lanes({"chat": 8080})
        self.assertEqual(plugin._lock.count, 1)
        plugin._lock.count = 0
        plugin.read()
        self.assertEqual(plugin._lock.count, 2)

    def test_read_after_stop_starts_no_thread(self):
        plugin = LanesPlugin(lanes={"chat": 8080}, clock=FakeClock(), getter=FakeGetter(healthy_routes()),
                             threaded=True)
        plugin.stop()
        plugin.read()
        self.assertIsNone(plugin._thread)

    def test_poll_thread_is_daemon(self):
        plugin = LanesPlugin(lanes={"chat": 8080}, clock=FakeClock(), getter=FakeGetter(healthy_routes()),
                             threaded=True)
        plugin.read()
        self.assertTrue(plugin._thread.daemon)
        plugin.stop()

    def test_stop_without_thread_is_safe(self):
        self.make().stop()

    def test_old_key_file_name_is_refused_like_any_unknown_field(self):
        plugin = self.make()
        plugin.set_lanes({"chat": {"host": "127.0.0.1", "port": 8080, "key_file": self.key_path("k\n")}})
        plugin.poll_once(0.0)
        self.assertEqual(plugin.read(), {})
        self.assertEqual(self.getter.calls, [])

    def test_auth_file_config_names_no_secret(self):
        from userspace.boardctl import config
        cfg = {"plugins": {"lanes": {"enabled": True, "lanes": {
            "chat": {"host": "127.0.0.1", "port": 8080, "auth_file": self.key_path("k\n")}}}}}
        self.assertEqual(config.secret_names(cfg), [])

    def key_path(self, text=None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, "key")
        if text is not None:
            with open(path, "w") as f:
                f.write(text)
        return path

    def test_object_spec_sends_bearer_on_both_gets(self):
        path = self.key_path("sekrit-key-123\n")
        routes = {"http://172.30.88.10:8080/slots": SLOTS, "http://172.30.88.10:8080/metrics": METRICS}
        plugin = self.make(routes)
        plugin.set_lanes({"chat": {"host": "172.30.88.10", "port": 8080, "auth_file": path}})
        plugin.poll_once(0.0)
        self.assertEqual(self.getter.calls, ["http://172.30.88.10:8080/slots", "http://172.30.88.10:8080/metrics"])
        self.assertEqual(self.getter.headers, [{"Authorization": "Bearer sekrit-key-123"}] * 2)
        self.assertEqual(plugin.read()["lanes.chat.up"], 1)

    def test_int_spec_unchanged(self):
        plugin = self.make()
        plugin.set_lanes({"chat": 8080})
        plugin.poll_once(0.0)
        self.assertEqual(self.getter.calls, ["http://127.0.0.1:8080/slots", "http://127.0.0.1:8080/metrics"])
        self.assertEqual(self.getter.headers, [{}, {}])
        self.assertEqual(plugin.read()["lanes.chat.up"], 1)

    def test_auth_file_first_line_stripped_and_capped(self):
        plugin = self.make()
        path = self.key_path("  first-line  \nsecond\n")
        plugin.set_lanes({"chat": {"host": "127.0.0.1", "port": 8080, "auth_file": path}})
        plugin.poll_once(0.0)
        self.assertEqual(self.getter.headers[0], {"Authorization": "Bearer first-line"})
        plugin = self.make()
        plugin.set_lanes({"chat": {"host": "127.0.0.1", "port": 8080, "auth_file": self.key_path("k" * 5000)}})
        plugin.poll_once(0.0)
        self.assertEqual(self.getter.headers[0], {"Authorization": "Bearer " + "k" * MAX_KEY})

    def test_missing_auth_file_reads_down(self):
        plugin = self.make()
        missing = os.path.join(os.path.dirname(self.key_path()), "absent")
        plugin.set_lanes({"chat": {"host": "127.0.0.1", "port": 8080, "auth_file": missing}})
        plugin.poll_once(0.0)
        self.assertEqual(self.getter.calls, [])
        self.assertEqual(plugin.read()["lanes.chat.up"], 0)
        self.assertIsNone(plugin.read()["lanes.chat.slots_total"])

    def test_empty_auth_file_reads_down(self):
        plugin = self.make()
        plugin.set_lanes({"chat": {"host": "127.0.0.1", "port": 8080, "auth_file": self.key_path("\n")}})
        plugin.poll_once(0.0)
        self.assertEqual(self.getter.calls, [])
        self.assertEqual(plugin.read()["lanes.chat.up"], 0)

    def test_malformed_object_spec_gives_no_lanes(self):
        good_key = self.key_path("k\n")
        bad_specs = [{"host": "10.0.0.256", "port": 8080}, {"host": "example.com", "port": 8080},
                     {"host": "::1", "port": 8080}, {"host": 127, "port": 8080},
                     {"host": "127.0.0.1", "port": 0}, {"host": "127.0.0.1", "port": True},
                     {"host": "127.0.0.1"}, {"port": 8080}, {"host": "127.0.0.1", "port": 8080, "token": "x"},
                     {"host": "127.0.0.1", "port": 8080, "auth_file": "keys/chat"},
                     {"host": "127.0.0.1", "port": 8080, "auth_file": ""},
                     {"host": "127.0.0.1", "port": 8080, "auth_file": 5},
                     {"host": "127.0.0.1", "port": 8080, "auth_file": good_key, "extra": 1}]
        for bad in bad_specs:
            with self.subTest(bad=bad):
                plugin = self.make()
                plugin.set_lanes({"chat": bad})
                plugin.poll_once(0.0)
                self.assertEqual(plugin.read(), {})
                self.assertEqual(self.getter.calls, [])

    def test_key_never_in_readings_or_logs(self):
        secret = "sk-TOPSECRET-42"
        routes = healthy_routes()
        routes["http://127.0.0.1:8081/slots"] = TimeoutError("timed out")
        plugin = self.make(routes)
        plugin.set_lanes({"chat": {"host": "127.0.0.1", "port": 8080, "auth_file": self.key_path(secret + "\n")},
                          "embed": {"host": "127.0.0.1", "port": 8081, "auth_file": self.key_path(secret + "\n")}})
        records = []
        root, handler = logging.getLogger(), logging.Handler()
        handler.emit = records.append
        root.addHandler(handler)
        root.setLevel(logging.DEBUG)
        self.addCleanup(root.removeHandler, handler)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            plugin.poll_once(0.0)
            got = plugin.read()
        self.assertEqual(self.getter.headers[0], {"Authorization": f"Bearer {secret}"})  # the key was sent
        logged = "".join(r.getMessage() for r in records) + out.getvalue() + err.getvalue()
        self.assertNotIn(secret, logged)
        self.assertNotIn(secret, str(got))
        self.assertNotIn(secret, repr(plugin))
        self.assertEqual(got["lanes.chat.up"], 1)
        self.assertEqual(got["lanes.embed.up"], 0)

    def serve(self, routes):
        """A real HTTP server on 127.0.0.1. routes maps a path to (status, headers, body); hits records each request."""
        hits = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                hits.append((self.path, self.headers.get("Authorization")))
                status, headers, body = routes.get(self.path, (404, {}, ""))
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body.encode())

            def log_message(self, *args):
                pass

        httpd = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        return httpd, hits

    def test_real_transport_sends_bearer_to_configured_host(self):
        key = self.key_path("sekrit-key-123\n")
        httpd, hits = self.serve({"/slots": (200, {}, SLOTS), "/metrics": (200, {}, METRICS)})
        plugin = LanesPlugin(lanes={"chat": {"host": "127.0.0.1", "port": httpd.server_port, "auth_file": key}},
                             clock=FakeClock(), threaded=False)
        plugin.poll_once(0.0)
        self.assertEqual(plugin.read()["lanes.chat.up"], 1)
        self.assertEqual(hits, [("/slots", "Bearer sekrit-key-123"), ("/metrics", "Bearer sekrit-key-123")])

    def test_redirect_is_not_followed_and_key_stays_home(self):
        key = self.key_path("sekrit-key-123\n")
        target, target_hits = self.serve({"/slots": (200, {}, SLOTS), "/metrics": (200, {}, METRICS)})
        origin, _ = self.serve({"/slots": (302, {"Location": f"http://127.0.0.1:{target.server_port}/slots"}, "")})
        with self.assertRaises(urllib.error.HTTPError):
            http_get(f"http://127.0.0.1:{origin.server_port}/slots", {"Authorization": "Bearer sekrit-key-123"})
        plugin = LanesPlugin(lanes={"chat": {"host": "127.0.0.1", "port": origin.server_port, "auth_file": key}},
                             clock=FakeClock(), threaded=False)
        plugin.poll_once(0.0)
        self.assertEqual(plugin.read()["lanes.chat.up"], 0)
        self.assertEqual(target_hits, [])

    def test_localhost_object_spec_polls_localhost(self):
        plugin = self.make({"http://localhost:8080/slots": SLOTS, "http://localhost:8080/metrics": METRICS})
        plugin.set_lanes({"chat": {"host": "localhost", "port": 8080}})
        plugin.poll_once(0.0)
        self.assertEqual(self.getter.calls, ["http://localhost:8080/slots", "http://localhost:8080/metrics"])
        self.assertEqual(plugin.read()["lanes.chat.up"], 1)

    def test_loopback_and_docker_private_hosts_are_accepted(self):
        for host in ("172.30.88.10", "127.0.0.1", "172.16.0.1", "172.31.255.254"):
            with self.subTest(host=host):
                plugin = self.make({f"http://{host}:8080/slots": SLOTS, f"http://{host}:8080/metrics": METRICS})
                plugin.set_lanes({"chat": {"host": host, "port": 8080}})
                plugin.poll_once(0.0)
                self.assertEqual(self.getter.calls, [f"http://{host}:8080/slots", f"http://{host}:8080/metrics"])
                self.assertEqual(plugin.read()["lanes.chat.up"], 1)

    def test_lan_and_public_hosts_give_no_lanes_and_no_get(self):
        for host in ("10.151.51.25", "192.168.1.5", "8.8.8.8", "172.15.255.255", "172.32.0.1", "128.0.0.1"):
            with self.subTest(host=host):
                plugin = self.make()
                plugin.set_lanes({"chat": {"host": host, "port": 8080, "auth_file": self.key_path("k\n")}})
                plugin.poll_once(0.0)
                self.assertEqual(plugin.read(), {})
                self.assertEqual(self.getter.calls, [])

    def test_opener_ignores_proxy_environment(self):
        proxy = "http://127.0.0.1:9"
        env = Env(os.environ, http_proxy=proxy, https_proxy=proxy, all_proxy=proxy)
        code = ("import urllib.request\n"
                "import userspace.boardctl.plugins.lanes as m\n"
                "print(sorted(set().union(*(h.proxies for h in m._OPENER.handlers "
                "if isinstance(h, urllib.request.ProxyHandler)))))")
        root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(HERE))))
        out = subprocess.run([sys.executable, "-c", code], cwd=root, env=env, capture_output=True, text=True,
                             check=True).stdout
        self.assertEqual(out.strip(), "[]")

    def test_flip_imports_nothing_from_other_plugins_or_clients(self):
        self.assertIsNone(FORBIDDEN_IMPORT.search(source()))


class SectionSchemaTests(unittest.TestCase):
    """The plugins.lanes section schema file and this module give the same verdict on every case (spec §4.3)."""

    def test_schema_cases_agree_with_this_module(self):
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.schema.json")
        with open(path, encoding="utf-8") as handle:
            section = json.load(handle)
        for case in section["cases"]:
            with self.subTest(name=case["name"]):
                lanes = case["value"].get("lanes", {})
                self.assertEqual(lanes == {} or bool(_lanes_from(lanes)), case["ok"])


if __name__ == "__main__":
    unittest.main()
