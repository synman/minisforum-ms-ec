"""History module tests: one test per rule, the cap after every write, a seeded fuzz, and an import flip test.
All paths are temp dirs; the fake daemon is a Unix socket in a temp dir."""
import argparse
import ast
import json
import os
import random
import re
import runpy
import shutil
import sys
import socket
import tempfile
import threading
import unittest
from unittest import mock

from . import history as hist
from .history import Client, ClientError, Feature, read_history, segments

READINGS = {"ec/temp_cpu": 60, "ec/temp_gpu": 61}
SEG_NAME = re.compile(r"seg-\d{12}\.jsonl$")


class Stop(Exception):
    """Ends the polling loop in main() after one pass."""


class FakeClient:
    """Stands in for the daemon client: returns fixed readings, or raises ClientError when told to."""

    def __init__(self, readings=None):
        self.readings = READINGS if readings is None else readings
        self.fail = None
        self.calls = []

    def call(self, req):
        self.calls.append(req)
        if self.fail:
            raise ClientError(self.fail)
        return {"ok": True, "readings": self.readings}


class Ticker:
    """An injected clock: 1.0, 2.0, 3.0, ..."""

    def __init__(self):
        self.now = 0.0

    def __call__(self):
        self.now += 1.0
        return self.now


def total_bytes(directory):
    return sum(os.path.getsize(path) for _, path in segments(directory))


def serve_once(path, reply):
    """A fake daemon: accepts one connection on a Unix socket, records the request line, sends reply."""
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(path)
    server.listen(1)
    received = []

    def run():
        conn, _ = server.accept()
        with conn:
            received.append(conn.makefile("rb").readline())
            conn.sendall(reply)
        server.close()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, received


class HistoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.dir = os.path.join(self.tmp, "history")

    def feature(self, cap=10**6, client=None):
        return Feature(client or FakeClient(), self.dir, cap, clock=Ticker())

    def test_rule1_list_op_appends_one_compact_line(self):
        client = FakeClient()
        self.assertTrue(self.feature(client=client).poll_once())
        self.assertEqual(client.calls, [{"op": "list"}])
        (number, path), = segments(self.dir)
        with open(path) as handle:
            lines = handle.read().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(json.loads(lines[0]), {"t": 1.0, "r": READINGS})
        self.assertNotIn(": ", lines[0])

    def test_rule2_segment_names_and_roll_at_eighth_of_cap(self):
        feature = self.feature(cap=800)
        for _ in range(30):
            feature.poll_once()
        open(os.path.join(self.dir, "notes.txt"), "w").close()  # a stray file is not a segment
        names = [os.path.basename(p) for _, p in segments(self.dir)]
        self.assertGreater(len(names), 1)
        for name in names:
            self.assertRegex(name, SEG_NAME)
        for _, path in segments(self.dir)[:-1]:
            self.assertGreaterEqual(os.path.getsize(path), 100)
            self.assertLess(os.path.getsize(path), 100 + 60, "a segment closes on the first line past cap/8")

    def test_rule2_restart_opens_the_segment_after_the_highest_existing(self):
        self.feature().poll_once()
        self.assertEqual([n for n, _ in segments(self.dir)], [0])
        restarted = self.feature()
        restarted.poll_once()
        self.assertEqual([n for n, _ in segments(self.dir)], [0, 1])

    def test_rule2_cap_holds_after_every_write_over_five_times_the_cap(self):
        cap = 2000
        feature = self.feature(cap=cap)
        longest = 0
        written = 0
        while written < 5 * cap:
            self.assertTrue(feature.poll_once())
            written += len(json.dumps({"t": 0.0, "r": READINGS}, separators=(",", ":"))) + 1
            longest = max(longest, max(os.path.getsize(p) for _, p in segments(self.dir)))
            self.assertLessEqual(total_bytes(self.dir), cap + longest)
        self.assertGreater(segments(self.dir)[0][0], 0, "oldest segments must have been deleted")
        self.assertEqual(read_history(self.dir)[-1]["t"], feature.clock.now, "the newest row survives")

    def test_rule3_read_history_since_and_keys(self):
        feature = self.feature()
        feature.client = FakeClient({"ec/temp_cpu": 50, "ec/temp_gpu": 51, "ec/pwm1": 9})
        for _ in range(4):
            feature.poll_once()
        rows = read_history(self.dir, since=2.0, keys=["ec/temp_cpu", "ec/pwm1"])
        self.assertEqual([row["t"] for row in rows], [2.0, 3.0, 4.0])
        self.assertEqual(rows[0], {"t": 2.0, "r": {"ec/temp_cpu": 50, "ec/pwm1": 9}})

    def test_rule3_deep_line_on_disk_is_skipped_like_a_torn_line(self):
        feature = self.feature()
        feature.poll_once()
        (_, path), = segments(self.dir)
        with open(path, "ab") as handle:
            handle.write(b"[" * 200000 + b"]" * 200000 + b"\n")
        feature.poll_once()
        self.assertEqual([row["t"] for row in read_history(self.dir)], [1.0, 2.0])

    def test_rule3_torn_last_line_is_skipped(self):
        feature = self.feature()
        feature.poll_once()
        feature.poll_once()
        (_, path), = segments(self.dir)
        with open(path, "ab") as handle:
            handle.write(b'[1]\n{"t": 5.0, "r": []}\n{"t": 3.0, "r": {"ec/te')  # non-row, bad r, torn
        rows = read_history(self.dir)
        self.assertEqual([row["t"] for row in rows], [1.0, 2.0])

    def test_rule4_socket_failure_skips_the_loop_without_a_row(self):
        client = FakeClient()
        client.fail = "socket down"
        feature = self.feature(client=client)
        with self.assertLogs("history", "WARNING") as logs:
            self.assertFalse(feature.poll_once())
        self.assertIn("list skipped", logs.output[0])
        self.assertEqual(segments(self.dir), [])

    def test_rule4_ok_false_and_missing_socket_are_client_errors(self):
        with self.assertRaises(ClientError):
            Client(os.path.join(self.tmp, "absent.sock")).call({"op": "list"})
        sock_path = os.path.join(self.tmp, "d.sock")
        thread, received = serve_once(sock_path, b'{"ok": false, "error": "busy"}\n')
        feature = self.feature(client=Client(sock_path))
        self.assertFalse(feature.poll_once())
        thread.join(5)
        self.assertEqual(json.loads(received[0]), {"op": "list"})

    def test_rule4_malformed_reply_skips_the_loop(self):
        for i, reply in enumerate([b"nope\n", b"[1]\n"]):
            sock_path = os.path.join(self.tmp, f"m{i}.sock")
            thread, _ = serve_once(sock_path, reply)
            self.assertFalse(self.feature(client=Client(sock_path)).poll_once())
            thread.join(5)
        self.assertEqual(segments(self.dir), [])

    def test_rule4_deep_daemon_reply_skips_one_loop_and_the_next_writes(self):
        deep, good = os.path.join(self.tmp, "deep.sock"), os.path.join(self.tmp, "good.sock")
        thread, _ = serve_once(deep, b"[" * 200000 + b"]" * 200000 + b"\n")
        thread2, _ = serve_once(good, b'{"ok": true, "readings": {"ec/temp_cpu": 64}}\n')
        feature = self.feature(client=Client(deep))
        with self.assertLogs("history", "WARNING") as logs:
            self.assertFalse(feature.poll_once())
        thread.join(5)
        self.assertIn("malformed reply", logs.output[0])
        feature.client.path = good
        self.assertTrue(feature.poll_once())
        thread2.join(5)
        self.assertEqual([row["r"] for row in read_history(self.dir)], [{"ec/temp_cpu": 64}])

    def test_truthy_non_true_ok_is_a_failed_call(self):
        for i, reply in enumerate([b'{"ok": "false", "error": "x"}\n', b'{"ok": 1}\n']):
            sock_path = os.path.join(self.tmp, f"ok{i}.sock")
            thread, _ = serve_once(sock_path, reply)
            with self.assertRaises(ClientError):
                Client(sock_path).call({"op": "list"})
            thread.join(5)

    def test_rule4_client_sets_the_socket_timeout(self):
        conn = mock.MagicMock()
        conn.makefile.return_value.__enter__.return_value.readline.return_value = b'{"ok": true}\n'
        with mock.patch.object(hist.socket, "socket") as make:
            make.return_value.__enter__.return_value = conn
            Client("/unused").call({"op": "list"})
        conn.settimeout.assert_called_once_with(hist.TIMEOUT_S)

    def test_rule4_real_socket_round_trip_writes_a_row(self):
        sock_path = os.path.join(self.tmp, "d.sock")
        thread, _ = serve_once(sock_path, b'{"ok": true, "readings": {"ec/temp_cpu": 61}}\n')
        self.assertTrue(self.feature(client=Client(sock_path)).poll_once())
        thread.join(5)
        self.assertEqual(read_history(self.dir), [{"t": 1.0, "r": {"ec/temp_cpu": 61}}])

    def test_rule4_write_error_logs_once_and_keeps_looping(self):
        feature = self.feature()
        with mock.patch("builtins.open", side_effect=OSError(28, "No space left on device")):
            with self.assertLogs("history", "ERROR") as logs:
                self.assertFalse(feature.poll_once())
                self.assertFalse(feature.poll_once())
                self.assertFalse(feature.poll_once())
        self.assertEqual(len(logs.records), 1)
        with self.assertLogs("history", "INFO") as recovered:
            self.assertTrue(feature.poll_once())
        self.assertIn("recovered", recovered.output[0])
        self.assertFalse(feature.write_failed)
        self.assertEqual(len(read_history(self.dir)), 1)

    def test_H2_rows_in_time_order_across_segments(self):
        feature = self.feature(cap=3200)  # segments roll at 400 bytes; 40 rows fit under the cap, so none is deleted
        for _ in range(40):
            feature.poll_once()
        self.assertGreater(len(segments(self.dir)), 1)
        times = [row["t"] for row in read_history(self.dir)]
        self.assertEqual(times, sorted(times))
        self.assertEqual(len(times), 40)

    def test_read_history_absent_dir_is_empty_and_listing_order_is_irrelevant(self):
        self.assertEqual(read_history(os.path.join(self.tmp, "none")), [])
        feature = self.feature(cap=3200)
        for _ in range(40):
            feature.poll_once()
        real_listdir = os.listdir
        with mock.patch.object(os, "listdir", side_effect=lambda d: sorted(real_listdir(d), reverse=True)):
            times = [row["t"] for row in read_history(self.dir)]
        self.assertEqual(times, sorted(times))
        self.assertEqual(len(times), 40)

    def test_main_polls_the_socket_into_the_dir_with_a_1024_mb_default_cap(self):
        sock_path = os.path.join(self.tmp, "d.sock")
        thread, _ = serve_once(sock_path, b'{"ok": true, "readings": {"ec/temp_cpu": 62}}\n')
        with mock.patch.object(hist, "Feature", wraps=Feature) as make, \
                mock.patch.object(hist.time, "sleep", side_effect=Stop):
            with self.assertRaises(Stop):
                hist.main(["--socket", sock_path, "--dir", self.dir, "--period", "0"])
        thread.join(5)
        self.assertEqual(make.call_args.args[2], 1024 * 1024 * 1024)
        self.assertEqual([row["r"] for row in read_history(self.dir)], [{"ec/temp_cpu": 62}])

    def test_module_run_as_main_starts_the_loop(self):
        sock_path = os.path.join(self.tmp, "d.sock")
        thread, _ = serve_once(sock_path, b'{"ok": true, "readings": {"ec/temp_cpu": 63}}\n')
        argv = ["history", "--socket", sock_path, "--dir", self.dir, "--period", "0"]
        with mock.patch.object(sys, "argv", argv), mock.patch("time.sleep", side_effect=Stop):
            with self.assertRaises(Stop):
                runpy.run_module("userspace.boardctl.history", run_name="__main__")
        thread.join(5)
        self.assertEqual([row["r"] for row in read_history(self.dir)], [{"ec/temp_cpu": 63}])

    def test_fuzz_200_seeds_H1_H2_H3(self):
        failures = []
        for seed in range(200):
            rng = random.Random(seed)
            cap = rng.randint(64, 4000)
            directory = os.path.join(self.tmp, f"seed{seed}")
            feature = Feature(FakeClient(), directory, cap, clock=Ticker())
            longest = 0
            try:
                for _ in range(rng.randint(5, 60)):
                    feature.client.readings = {"ec/temp_cpu": rng.randint(0, 99), "pad": "x" * rng.randint(0, 300)}
                    feature.poll_once()
                    longest = max(longest, max(os.path.getsize(p) for _, p in segments(directory)))
                    if total_bytes(directory) > cap + longest:
                        failures.append((seed, "H1"))
                        break
                times = [row["t"] for row in read_history(directory)]
                if times != sorted(times):
                    failures.append((seed, "H2"))
                if not times or times[-1] != feature.clock.now:
                    failures.append((seed, "newest row lost"))
                rows_before = read_history(directory)
                (_, last), = segments(directory)[-1:]
                with open(last, "ab") as handle:
                    handle.write(b'{"t": 99.0, "r": {"ec/')
                if read_history(directory) != rows_before:
                    failures.append((seed, "H3"))
            except Exception as exc:  # a crash is a failing seed, never a silent pass
                failures.append((seed, repr(exc)))
        self.assertEqual(failures, [], f"{len(failures)} failing seeds")

    def test_shipped_constants_hold_their_shipped_values(self):
        self.assertEqual(hist.DEFAULT_SOCKET, "/run/boardctl/boardctl.sock")
        self.assertEqual(hist.DEFAULT_DIR, "/var/lib/boardctl/history")
        self.assertEqual(hist.TIMEOUT_S, 5.0)
        self.assertEqual(hist.SEG_RE.pattern, r"seg-(\d{12})\.jsonl$")

    def test_main_defaults_socket_dir_period_and_cap(self):
        with mock.patch.object(hist, "Client") as client, mock.patch.object(hist, "Feature") as feature, \
                mock.patch.object(hist.logging, "basicConfig"), \
                mock.patch.object(hist.time, "sleep", side_effect=Stop) as sleep:
            with self.assertRaises(Stop):
                hist.main([])
        client.assert_called_once_with(hist.DEFAULT_SOCKET)
        self.assertEqual(feature.call_args.args[1:], (hist.DEFAULT_DIR, 1024 * 1024 * 1024))
        sleep.assert_called_once_with(10)

    def test_main_period_must_be_0_to_a_day(self):
        for bad in ("-1", "nan", "inf", "86400.5", "1e10"):
            with self.subTest(period=bad):
                with mock.patch.object(hist, "Client"), mock.patch.object(hist, "Feature") as feature, \
                        mock.patch.object(hist.logging, "basicConfig"), mock.patch("sys.stderr"), \
                        mock.patch.object(hist.time, "sleep", side_effect=Stop):
                    with self.assertRaises(SystemExit):
                        hist.main(["--period", bad])
                feature.assert_not_called()
        self.assertEqual((hist._period("0"), hist._period("86400")), (0.0, 86400.0))
        with self.assertRaisesRegex(argparse.ArgumentTypeError, r"^--period must be 0 to 86400 seconds, not -1$"):
            hist._period("-1")

    def test_main_cap_mb_takes_whole_megabytes_only(self):
        with mock.patch.object(hist, "Client"), mock.patch.object(hist, "Feature") as feature, \
                mock.patch.object(hist.logging, "basicConfig"), mock.patch("sys.stderr"), \
                mock.patch.object(hist.time, "sleep", side_effect=Stop):
            for bad in ("1.5", "0", "-1", "4097"):
                with self.subTest(cap=bad), self.assertRaises(SystemExit):
                    hist.main(["--cap-mb", bad])
        feature.assert_not_called()
        self.assertEqual((hist._cap_mb("1"), hist._cap_mb("4096")), (1, 4096))
        with self.assertRaisesRegex(argparse.ArgumentTypeError,
                                    r"^--cap-mb must be a whole number of megabytes, 1 to 4096, not 0$"):
            hist._cap_mb("0")

    def test_main_period_option_takes_fractional_seconds(self):
        with mock.patch.object(hist, "Feature"), mock.patch.object(hist.logging, "basicConfig"), \
                mock.patch.object(hist.time, "sleep", side_effect=Stop) as sleep:
            with self.assertRaises(Stop):
                hist.main(["--period", "2.5"])
        sleep.assert_called_once_with(2.5)

    def test_main_configures_info_logging_with_its_format(self):
        with mock.patch.object(hist.logging, "basicConfig") as config, mock.patch.object(hist, "Feature"), \
                mock.patch.object(hist.time, "sleep", side_effect=Stop):
            with self.assertRaises(Stop):
                hist.main(["--period", "0"])
        config.assert_called_once_with(level=hist.logging.INFO, format="history: %(levelname)s %(message)s")

    def test_default_clock_is_wall_time(self):
        self.assertIs(Feature(FakeClient(), self.dir, 1).clock, hist.time.time)

    def test_list_reply_without_readings_writes_an_empty_map(self):
        class NoReadings:
            def call(self, req):
                return {"ok": True}

        feature = self.feature(client=NoReadings())
        self.assertTrue(feature.poll_once())
        self.assertEqual(read_history(self.dir), [{"t": 1.0, "r": {}}])

    def test_client_error_messages_name_the_cause(self):
        with self.assertRaisesRegex(ClientError, "unreachable"):
            Client(os.path.join(self.tmp, "absent.sock")).call({"op": "list"})
        cases = [(b'{"ok": false, "error": "busy"}\n', "busy"), (b'{"ok": false}\n', "refused")]
        for i, (reply, text) in enumerate(cases):
            sock_path = os.path.join(self.tmp, f"e{i}.sock")
            thread, _ = serve_once(sock_path, reply)
            with self.assertRaisesRegex(ClientError, text):
                Client(sock_path).call({"op": "list"})
            thread.join(5)

    def test_client_request_line_is_newline_terminated_and_reply_read_to_the_line(self):
        sock_path = os.path.join(self.tmp, "nl.sock")
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(sock_path)
        server.listen(1)
        received = []
        done = threading.Event()

        def run():
            conn, _ = server.accept()
            with conn:
                received.append(conn.makefile("rb").readline())
                conn.sendall(b'{"ok": true}\n')
                done.wait(10)  # keeps the connection open after the reply, as a live daemon does
            server.close()

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        try:
            reply = Client(sock_path).call({"op": "list"})
        finally:
            done.set()
            thread.join(5)
        self.assertTrue(received[0].endswith(b"\n"))
        self.assertEqual(reply, {"ok": True})

    def test_reply_cap_is_one_mebibyte(self):
        self.assertEqual(hist.REPLY_CAP, 1048576)

    def test_reply_read_is_bounded_by_reply_cap(self):
        conn = mock.MagicMock()
        stream = conn.makefile.return_value.__enter__.return_value
        stream.readline.return_value = b'{"ok": true}\n'
        with mock.patch.object(hist.socket, "socket") as make:
            make.return_value.__enter__.return_value = conn
            Client("/unused").call({"op": "list"})
        stream.readline.assert_called_once_with(hist.REPLY_CAP + 2)

    def test_reply_cap_counts_content_and_not_the_newline(self):
        head, tail = b'{"ok": true, "pad": "', b'"}'
        at_cap = head + b"x" * (hist.REPLY_CAP - len(head) - len(tail)) + tail
        over_cap = at_cap[:-len(tail)] + b"x" + tail
        self.assertEqual(len(at_cap), hist.REPLY_CAP)
        self.assertEqual(len(over_cap), hist.REPLY_CAP + 1)
        for i, (content, accepted) in enumerate([(at_cap, True), (over_cap, False)]):
            sock_path = os.path.join(self.tmp, f"cap{i}.sock")
            thread, _ = serve_once(sock_path, content + b"\n")
            client = Client(sock_path)
            if accepted:
                self.assertTrue(client.call({"op": "list"})["ok"])
            else:
                with self.assertRaisesRegex(ClientError, "reply too long"):
                    client.call({"op": "list"})
            thread.join(5)

    def test_non_strict_reply_skips_the_loop_and_writes_nothing(self):
        for i, token in enumerate([b"NaN", b"Infinity", b"-Infinity", b"1e999"]):
            sock_path = os.path.join(self.tmp, f"ns{i}.sock")
            thread, _ = serve_once(sock_path, b'{"ok": true, "readings": {"ec/temp_cpu": %s}}\n' % token)
            with self.assertLogs("history", "WARNING") as logs:
                self.assertFalse(self.feature(client=Client(sock_path)).poll_once())
            thread.join(5)
            self.assertIn("malformed reply", logs.output[0])
        self.assertEqual(segments(self.dir), [])

    def test_unserializable_reading_skips_the_loop_and_writes_nothing(self):
        for value in [float("nan"), float("inf")]:
            feature = self.feature(client=FakeClient({"ec/temp_cpu": value}))
            with self.assertLogs("history", "WARNING") as logs:
                self.assertFalse(feature.poll_once())
            self.assertIn("not strict JSON", logs.output[0])
        self.assertEqual(segments(self.dir), [])

    def test_runaway_reply_is_logged_writes_nothing_and_next_loop_works(self):
        long_line = b'{"ok": true, "pad": "' + b"x" * (hist.REPLY_CAP + 10 - 24) + b'"}\n'
        self.assertEqual(len(long_line), hist.REPLY_CAP + 10)
        deep, good = os.path.join(self.tmp, "big.sock"), os.path.join(self.tmp, "ok.sock")
        thread, _ = serve_once(deep, long_line)
        thread2, _ = serve_once(good, b'{"ok": true, "readings": {"ec/temp_cpu": 66}}\n')
        feature = self.feature(client=Client(deep))
        with self.assertLogs("history", "WARNING") as logs:
            self.assertFalse(feature.poll_once())
        thread.join(5)
        self.assertIn("reply too long", logs.output[0])
        self.assertEqual(segments(self.dir), [])
        feature.client.path = good
        self.assertTrue(feature.poll_once())
        thread2.join(5)
        self.assertEqual([row["r"] for row in read_history(self.dir)], [{"ec/temp_cpu": 66}])

    def test_segment_names_must_match_the_whole_name(self):
        feature = self.feature()
        feature.poll_once()
        for stray in ["x-seg-000000000009.jsonl", "seg-000000000003.jsonl.bak"]:
            open(os.path.join(self.dir, stray), "w").close()
        self.assertEqual([n for n, _ in segments(self.dir)], [0])

    def test_segment_rolls_exactly_at_an_eighth_of_cap(self):
        line_len = len(json.dumps({"t": 1.0, "r": READINGS}, separators=(",", ":"))) + 1
        feature = Feature(FakeClient(), self.dir, 8 * line_len, clock=lambda: 1.0)
        for _ in range(4):
            feature.poll_once()
        self.assertEqual(len(segments(self.dir)), 4)
        for _, path in segments(self.dir):
            with open(path) as handle:
                self.assertEqual(len(handle.read().splitlines()), 1)

    def test_a_large_cap_rolls_at_seg_max_not_at_an_eighth(self):
        line_len = len(json.dumps({"t": 1.0, "r": READINGS}, separators=(",", ":"))) + 1
        with mock.patch.object(hist, "SEG_MAX", line_len):
            feature = Feature(FakeClient(), self.dir, 1000 * line_len, clock=lambda: 1.0)
            for _ in range(3):
                feature.poll_once()
        self.assertEqual(len(segments(self.dir)), 3)  # an eighth of the cap would have kept all three in one

    def test_cap_keeps_a_total_equal_to_the_cap_and_never_exceeds_it(self):
        line_len = len(json.dumps({"t": 1.0, "r": READINGS}, separators=(",", ":"))) + 1
        cap = 8 * line_len
        feature = Feature(FakeClient(), self.dir, cap, clock=lambda: 1.0)
        for _ in range(8):
            feature.poll_once()
        self.assertEqual(total_bytes(self.dir), cap)
        self.assertEqual(len(read_history(self.dir)), 8)
        feature.poll_once()
        self.assertLessEqual(total_bytes(self.dir), cap)
        self.assertEqual(len(read_history(self.dir)), 8)

    def test_tiny_cap_keeps_the_first_segment_at_zero(self):
        feature = self.feature(cap=1)
        feature.poll_once()
        self.assertEqual([n for n, _ in segments(self.dir)], [0])
        self.assertEqual(len(read_history(self.dir)), 1)

    def test_import_flip_module_imports_only_stdlib(self):
        with open(hist.__file__) as handle:
            tree = ast.parse(handle.read())
        names = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                names.add((node.module or "").split(".")[0] if node.level == 0 else "relative")
        self.assertEqual(names, {"argparse", "json", "logging", "os", "re", "socket", "sys", "time"})


if __name__ == "__main__":
    unittest.main()
