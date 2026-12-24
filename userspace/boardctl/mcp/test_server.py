"""Tests for the boardctl MCP server. A fake daemon serves a unix socket in a temp dir under /tmp."""
import ast
import io
import json
import os
import shutil
import socketserver
import tempfile
import threading
import time
import types
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from userspace.boardctl.mcp import server

WRITE_TOOLS = ("boardctl_set", "boardctl_clear", "boardctl_plugin")
READ_TOOLS = ("boardctl_status", "boardctl_list", "boardctl_get")


class _Handler(socketserver.StreamRequestHandler):
    def handle(self):
        fake = self.server.fake
        fake.requests.append(json.loads(self.rfile.readline()))
        if fake.silent:
            time.sleep(9)  # longer than the client's 5 s timeout
            return
        self.wfile.write((json.dumps(fake.reply) + "\n").encode())


class FakeDaemon:
    def __init__(self, path):
        self.requests, self.reply, self.silent = [], {"ok": True, "value": 1}, False
        self.server = socketserver.ThreadingUnixStreamServer(path, _Handler)
        self.server.daemon_threads = True
        self.server.fake = self
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(dir="/tmp")
        self.sock = os.path.join(self.dir, "b.sock")
        self.daemon = FakeDaemon(self.sock)

    def tearDown(self):
        self.daemon.close()
        shutil.rmtree(self.dir, ignore_errors=True)

    def call(self, name, args=None, socket_path=None):
        msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
               "params": {"name": name, "arguments": {} if args is None else args}}
        return server.handle(msg, socket_path or self.sock)["result"]


class ToolsListTest(Base):
    def test_six_tools_with_annotations(self):
        reply = server.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, self.sock)
        tools = reply["result"]["tools"]
        self.assertEqual(sorted(t["name"] for t in tools), sorted(server.TOOLS))
        self.assertEqual(len(tools), 6)
        for tool in tools:
            self.assertIn("title", tool["annotations"])
            self.assertIn("readOnlyHint", tool["annotations"])
            self.assertEqual(tool["annotations"]["readOnlyHint"], tool["name"] in READ_TOOLS)
            if tool["name"] in WRITE_TOOLS:
                self.assertIs(tool["annotations"]["destructiveHint"], False)

    def test_schema_required_and_defaults(self):
        tools = {t["name"]: t for t in server.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
                                                    self.sock)["result"]["tools"]}
        self.assertEqual(tools["boardctl_set"]["inputSchema"]["required"], ["key", "value"])
        self.assertEqual(tools["boardctl_get"]["inputSchema"]["required"], ["key"])
        self.assertIs(tools["boardctl_set"]["inputSchema"]["properties"]["persist"]["default"], True)
        self.assertIs(tools["boardctl_clear"]["inputSchema"]["properties"]["persist"]["default"], True)
        self.assertIs(tools["boardctl_plugin"]["inputSchema"]["properties"]["persist"]["default"], True)
        self.assertIs(tools["boardctl_set"]["inputSchema"]["properties"]["confirmed"]["default"], False)

    def test_config_put_not_exposed(self):
        names = [t["name"] for t in server.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
                                                 self.sock)["result"]["tools"]]
        self.assertFalse(any("config" in n for n in names))


class WritePreviewTest(Base):
    CASES = [
        ("boardctl_set", {"key": "fan/cpu", "value": 80},
         {"op": "set", "key": "fan/cpu", "value": 80, "persist": True}),
        ("boardctl_set", {"key": "fan/cpu", "value": 80, "persist": False, "reason": "trial"},
         {"op": "set", "key": "fan/cpu", "value": 80, "persist": False, "reason": "trial"}),
        ("boardctl_clear", {"key": "fan/cpu"},
         {"op": "clear", "key": "fan/cpu", "persist": True}),
        ("boardctl_plugin", {"name": "ecoflow", "enabled": False},
         {"op": "plugin", "name": "ecoflow", "enabled": False, "persist": True}),
        ("boardctl_plugin", {"name": "ecoflow", "enabled": True, "persist": False},
         {"op": "plugin", "name": "ecoflow", "enabled": True, "persist": False}),
    ]

    def test_without_confirmed_sends_nothing(self):
        for name, args, expected in self.CASES:
            with self.subTest(tool=name, args=args):
                result = self.call(name, args)
                self.assertFalse(result["isError"])
                self.assertEqual(json.loads(result["content"][0]["text"]),
                                 {"preview": True, "would_send": expected})
        self.assertEqual(self.daemon.requests, [])

    def test_with_confirmed_sends_exact_request(self):
        for name, args, expected in self.CASES:
            with self.subTest(tool=name, args=args):
                before = len(self.daemon.requests)
                result = self.call(name, {**args, "confirmed": True})
                self.assertFalse(result["isError"])
                self.assertEqual(self.daemon.requests[before:], [expected])
                self.assertNotIn("confirmed", self.daemon.requests[-1])

    def test_confirmed_false_is_preview(self):
        self.call("boardctl_set", {"key": "fan/cpu", "value": 1, "confirmed": False})
        self.assertEqual(self.daemon.requests, [])


class ReadToolTest(Base):
    def test_read_tools_send_without_confirmed(self):
        self.call("boardctl_status")
        self.call("boardctl_list")
        self.call("boardctl_get", {"key": "fan/cpu"})
        self.assertEqual(self.daemon.requests, [{"op": "status"}, {"op": "list"}, {"op": "get", "key": "fan/cpu"}])


class DaemonFailureTest(Base):
    def test_daemon_ok_false_is_iserror_not_rpc_error(self):
        self.daemon.reply = {"ok": False, "error": "refused: nope"}
        reply = server.handle({"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                               "params": {"name": "boardctl_set",
                                          "arguments": {"key": "fan/cpu", "value": 5, "confirmed": True}}},
                              self.sock)
        self.assertNotIn("error", reply)
        self.assertTrue(reply["result"]["isError"])
        self.assertIn("refused: nope", reply["result"]["content"][0]["text"])

    def test_unreachable_socket_is_iserror(self):
        missing = os.path.join(self.dir, "absent.sock")
        reply = server.handle({"jsonrpc": "2.0", "id": 5, "method": "tools/call",
                               "params": {"name": "boardctl_status", "arguments": {}}}, missing)
        self.assertNotIn("error", reply)
        self.assertTrue(reply["result"]["isError"])
        self.assertEqual(self.daemon.requests, [])

    def test_silent_daemon_times_out(self):
        self.daemon.silent = True
        self.assertEqual(server.TIMEOUT_S, 5.0)
        started = time.monotonic()
        with mock.patch.object(server, "TIMEOUT_S", 0.3):
            result = self.call("boardctl_status")
        self.assertTrue(result["isError"])
        self.assertGreaterEqual(time.monotonic() - started, 0.3)
        self.assertLess(time.monotonic() - started, 8)  # the daemon stays silent for 9 s


class BadArgumentTest(Base):
    def test_bad_arguments_iserror_and_nothing_sent(self):
        cases = [
            ("boardctl_set", {"key": "fan/cpu"}, "value"),
            ("boardctl_set", {"key": "fan/cpu", "value": "5"}, "value"),
            ("boardctl_set", {"key": "fan/cpu", "value": True}, "value"),
            ("boardctl_set", {"key": "fan/cpu", "value": 5, "persist": "yes"}, "persist"),
            ("boardctl_set", {"key": "fan/cpu", "value": 5, "confirmed": "yes"}, "confirmed"),
            ("boardctl_get", {}, "key"),
            ("boardctl_plugin", {"name": "ecoflow"}, "enabled"),
            ("boardctl_nope", {}, "boardctl_nope"),
        ]
        for name, args, field in cases:
            with self.subTest(tool=name, args=args):
                result = self.call(name, args)
                self.assertTrue(result["isError"])
                self.assertIn(field, result["content"][0]["text"])
        self.assertEqual(self.daemon.requests, [])


class ProtocolTest(Base):
    def test_initialize_shape(self):
        reply = server.handle({"jsonrpc": "2.0", "id": 0, "method": "initialize",
                               "params": {"protocolVersion": "2025-06-18"}}, self.sock)
        self.assertEqual(reply, {"jsonrpc": "2.0", "id": 0, "result": {
            "protocolVersion": "2025-06-18",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "boardctl", "version": "1.0.0"},
        }})

    def test_ping(self):
        reply = server.handle({"jsonrpc": "2.0", "id": 9, "method": "ping"}, self.sock)
        self.assertEqual(reply, {"jsonrpc": "2.0", "id": 9, "result": {}})

    def test_unknown_method_32601(self):
        reply = server.handle({"jsonrpc": "2.0", "id": 7, "method": "resources/list"}, self.sock)
        self.assertEqual(reply["error"]["code"], -32601)
        self.assertEqual(reply["id"], 7)

    def test_bad_line_32700_null_id(self):
        reply = server.handle_line("{not json", self.sock)
        self.assertEqual(reply["error"]["code"], -32700)
        self.assertIsNone(reply["id"])

    def test_deeply_nested_json_32700_from_handle_line(self):
        reply = server.handle_line("[" * 200000 + "]" * 200000, self.sock)
        self.assertEqual(reply["error"]["code"], -32700)
        self.assertIsNone(reply["id"])

    def test_non_object_json_32600(self):
        reply = server.handle_line("[1, 2]", self.sock)
        self.assertEqual(reply["error"]["code"], -32600)
        self.assertIsNone(reply["id"])

    def test_non_object_params_become_empty_and_iserror(self):
        reply = server.handle({"jsonrpc": "2.0", "id": 8, "method": "tools/call", "params": [1]}, self.sock)
        self.assertTrue(reply["result"]["isError"])
        self.assertEqual(self.daemon.requests, [])

    def test_notifications_get_no_reply(self):
        self.assertIsNone(server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}, self.sock))
        self.assertIsNone(server.handle({"jsonrpc": "2.0", "method": "notifications/unknown"}, self.sock))

    def run_stdio(self, data):
        """Feed raw bytes to the stdio loop as stdin; return the parsed reply lines."""
        out = io.StringIO()
        with mock.patch("sys.stdin", types.SimpleNamespace(buffer=io.BytesIO(data))), redirect_stdout(out):
            self.assertEqual(server.main(["--socket", self.sock]), 0)
        return [json.loads(line) for line in out.getvalue().splitlines()]

    def test_stdio_loop_replies_once_per_request(self):
        lines = [
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
            "{bad",
            "",
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"}),
        ]
        replies = self.run_stdio(("\n".join(lines) + "\n").encode("utf-8"))
        self.assertEqual([r["id"] for r in replies], [1, None, 2])
        self.assertEqual(replies[1]["error"]["code"], -32700)

    def test_unexpected_exception_is_internal_error_and_server_keeps_answering(self):
        real_dispatch, calls = server.dispatch, []

        def flaky(method, params, socket_path):
            calls.append(method)
            if len(calls) == 1:
                raise RuntimeError("secret detail that must not reach stderr")
            return real_dispatch(method, params, socket_path)

        request = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).encode("utf-8")
        ping = json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"}).encode("utf-8")
        err = io.StringIO()
        with mock.patch.object(server, "dispatch", flaky), redirect_stderr(err):
            replies = self.run_stdio(request + b"\n" + ping + b"\n")
        self.assertEqual([r["id"] for r in replies], [1, 2])
        self.assertEqual(replies[0]["error"], {"code": -32603, "message": "internal error"})
        self.assertEqual(replies[1]["result"], {})
        self.assertIn("RuntimeError", err.getvalue())
        self.assertNotIn("secret detail", err.getvalue())

    def test_nested_json_line_is_parse_error_and_server_keeps_answering(self):
        nested = ("[" * 200000 + "]" * 200000).encode("utf-8")
        with self.assertRaises(RecursionError):
            json.loads(nested)  # the line really exhausts the parser's recursion limit
        ping = json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"}).encode("utf-8")
        replies = self.run_stdio(nested + b"\n" + ping + b"\n")
        self.assertEqual([r["id"] for r in replies], [None, 2])
        self.assertEqual(replies[0]["error"]["code"], -32700)
        self.assertEqual(replies[1]["result"], {})

    def test_bad_utf8_line_is_parse_error_and_server_keeps_answering(self):
        bad = b'\xff\xfe{"jsonrpc":"2.0","id":1,"method":"ping"}'
        ping = json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"}).encode("utf-8")
        replies = self.run_stdio(bad + b"\n" + ping + b"\n")
        self.assertEqual([r["id"] for r in replies], [None, 2])
        self.assertEqual(replies[0]["error"]["code"], -32700)
        self.assertEqual(replies[1]["result"], {})

    def test_non_scalar_id_is_invalid_request_and_not_dispatched(self):
        for bad_id in ([1], {"a": 1}, True, False):
            with self.subTest(id=bad_id):
                reply = server.handle({"jsonrpc": "2.0", "id": bad_id, "method": "tools/call",
                                       "params": {"name": "boardctl_set",
                                                  "arguments": {"key": "fan/cpu", "value": 5, "confirmed": True}}},
                                      self.sock)
                self.assertEqual(reply["error"]["code"], -32600)
                self.assertIsNone(reply["id"])
        self.assertEqual(self.daemon.requests, [])

    def test_faulting_request_without_id_gets_no_reply(self):
        real_dispatch = server.dispatch

        def boom_on_call(method, params, socket_path):
            if method == "tools/call":
                raise RuntimeError("fault in a notification")
            return real_dispatch(method, params, socket_path)

        notice = json.dumps({"jsonrpc": "2.0", "method": "tools/call",
                             "params": {"name": "boardctl_status", "arguments": {}}}).encode("utf-8")
        ping = json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"}).encode("utf-8")
        with mock.patch.object(server, "dispatch", boom_on_call), redirect_stderr(io.StringIO()):
            replies = self.run_stdio(notice + b"\n" + ping + b"\n")
        self.assertEqual([r["id"] for r in replies], [2])

    def test_bool_id_on_a_faulting_line_is_answered_with_null_id(self):
        def boom(message, socket_path):
            raise RuntimeError("fault while handling")

        lines = [json.dumps({"jsonrpc": "2.0", "id": flag, "method": "ping"}) for flag in (True, False)]
        with mock.patch.object(server, "handle", boom), redirect_stderr(io.StringIO()):
            replies = self.run_stdio(("\n".join(lines) + "\n").encode("utf-8"))
        self.assertEqual([(r["id"], r["error"]["code"]) for r in replies], [(None, -32603), (None, -32603)])


class NonFiniteTest(Base):
    """NaN, Infinity and -Infinity are not JSON: no inbound line carries one, no output line does."""

    def test_nan_and_infinity_constants_in_a_line_are_parse_errors(self):
        lines = ['{"jsonrpc":"2.0","id":NaN,"method":"ping"}',
                 '{"jsonrpc":"2.0","id":-Infinity,"method":"ping"}',
                 '{"jsonrpc":"2.0","id":1,"method":"ping","params":{"x":Infinity}}']
        for line in lines:
            with self.subTest(line=line):
                reply = server.handle_line(line, self.sock)
                self.assertEqual(reply["error"]["code"], -32700)
                self.assertIsNone(reply["id"])

    def test_infinity_value_in_params_is_never_sent(self):
        line = ('{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"boardctl_set",'
                '"arguments":{"key":"fan/cpu","value":Infinity,"confirmed":true}}}')
        self.assertEqual(server.handle_line(line, self.sock)["error"]["code"], -32700)
        self.assertEqual(self.daemon.requests, [])

    def test_nan_constant_on_a_faulting_line_is_not_an_idless_notification(self):
        self.assertIsNone(server._fault_id(b'{"method": NaN}'))

    def test_1e999_id_is_a_parse_error_and_the_output_stays_strict(self):
        line = '{"jsonrpc":"2.0","id":1e999,"method":"ping"}'
        reply = server.handle_line(line, self.sock)
        self.assertEqual(reply["error"]["code"], -32700)
        self.assertIsNone(reply["id"])
        out = server.serve_line(line.encode("utf-8"), self.sock)
        self.assertEqual(server._loads(out)["error"]["code"], -32700)

    def test_infinite_id_object_is_refused_with_null_id(self):
        reply = server.handle({"jsonrpc": "2.0", "id": float("inf"), "method": "ping"}, self.sock)
        self.assertEqual(reply["error"]["code"], -32600)
        self.assertIsNone(reply["id"])

    def _reply_from_daemon(self, payload):
        """The server's answer to one status call when the fake daemon writes payload raw."""
        tmp = tempfile.mkdtemp(prefix="mcp-raw")
        self.addCleanup(shutil.rmtree, tmp, True)
        path = os.path.join(tmp, "s")

        class Raw(socketserver.StreamRequestHandler):
            def handle(self):
                self.rfile.readline()
                self.wfile.write(payload)

        srv = socketserver.ThreadingUnixStreamServer(path, Raw)
        threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return server.handle({"jsonrpc": "2.0", "id": 6, "method": "tools/call",
                              "params": {"name": "boardctl_status", "arguments": {}}}, path)

    def assertMalformedIsError(self, reply):
        self.assertNotIn("error", reply)
        self.assertTrue(reply["result"]["isError"])
        self.assertIn("malformed reply", reply["result"]["content"][0]["text"])

    def test_daemon_nan_is_a_malformed_reply_not_a_result(self):
        self.assertMalformedIsError(self._reply_from_daemon(b'{"ok": true, "value": NaN}\n'))

    def test_daemon_ok_must_be_boolean_true(self):
        for payload in (b'{"ok": "false", "error": "x"}\n', b'{"ok": 1, "value": 1}\n'):
            with self.subTest(payload=payload):
                reply = self._reply_from_daemon(payload)
                self.assertNotIn("error", reply)
                self.assertTrue(reply["result"]["isError"])

    def test_daemon_overflowing_float_is_malformed_for_ok_true_and_ok_false(self):
        for payload in (b'{"ok": true, "value": 1e999}\n', b'{"ok": false, "error": 1e999}\n',
                        b'{"ok": true, "value": -1e999}\n'):
            with self.subTest(payload=payload):
                self.assertMalformedIsError(self._reply_from_daemon(payload))

    def test_overflowing_float_in_params_is_parse_error_and_never_sent(self):
        for number in ("1e999", "-1e999"):
            with self.subTest(number=number):
                line = ('{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"boardctl_set",'
                        '"arguments":{"key":"fan/cpu","value":' + number + ',"confirmed":true}}}')
                self.assertEqual(server.handle_line(line, self.sock)["error"]["code"], -32700)
        self.assertEqual(self.daemon.requests, [])

    def test_unserializable_reply_becomes_internal_error_with_null_id(self):
        def nan_result(method, params, socket_path):
            return {"value": float("nan")}, None

        with mock.patch.object(server, "dispatch", nan_result):
            out = server.serve_line(b'{"jsonrpc":"2.0","id":3,"method":"ping"}', self.sock)
        reply = server._loads(out)  # strict: the output line is itself valid JSON
        self.assertIsNone(reply["id"])
        self.assertEqual(reply["error"]["code"], -32603)


class FlipTest(unittest.TestCase):
    """server.py must not depend on core, policy, api or plugins."""

    def test_no_forbidden_imports(self):
        with open(server.__file__, encoding="utf-8") as src:
            tree = ast.parse(src.read())
        banned = {"core", "policy", "api", "plugins"}
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0)
                parts = (node.module or "").split(".") + [alias.name for alias in node.names]
            elif isinstance(node, ast.Import):
                parts = [part for alias in node.names for part in alias.name.split(".")]
            else:
                continue
            self.assertFalse(banned & set(parts), f"forbidden import in server.py: {ast.dump(node)}")


class ReplyCapTests(unittest.TestCase):
    def test_a_reply_line_over_the_cap_is_an_error_result(self):
        tmp = tempfile.mkdtemp(prefix="mcp-long")
        self.addCleanup(shutil.rmtree, tmp, True)
        path = os.path.join(tmp, "s")

        class Long(socketserver.StreamRequestHandler):
            def handle(self):
                self.rfile.readline()
                self.wfile.write(b"x" * (server.REPLY_CAP + 10))

        srv = socketserver.ThreadingUnixStreamServer(path, Long)
        threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        result = server.call_tool("boardctl_status", {}, path)
        self.assertTrue(result["isError"])
        self.assertIn("reply too long", result["content"][0]["text"])

    def test_daemon_reply_nested_past_the_parser_limit_is_iserror(self):
        tmp = tempfile.mkdtemp(prefix="mcp-deep")
        self.addCleanup(shutil.rmtree, tmp, True)
        path = os.path.join(tmp, "s")
        deep = b'{"ok":true,"v":' + b"[" * 200000 + b"]" * 200000 + b"}\n"

        class Deep(socketserver.StreamRequestHandler):
            def handle(self):
                self.rfile.readline()
                self.wfile.write(deep)

        srv = socketserver.ThreadingUnixStreamServer(path, Deep)
        threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        reply = server.handle({"jsonrpc": "2.0", "id": 6, "method": "tools/call",
                               "params": {"name": "boardctl_status", "arguments": {}}}, path)
        self.assertNotIn("error", reply)
        self.assertTrue(reply["result"]["isError"])
        self.assertIn("malformed reply", reply["result"]["content"][0]["text"])


if __name__ == "__main__":
    unittest.main()
