"""boardctl MCP server: six boardctl tools over stdio, as a client of the daemon socket.

Class Feature. Its switch is its client registration (no unit in this packet); removable alone.
The module imports nothing from core, policy, api or plugins: it speaks the daemon's
newline-delimited JSON socket protocol itself. Its client is derived from policy.py Client.call, 5 s timeout,
with four differences: a reply line is capped at REPLY_CAP, a reply nested past the parser's recursion limit
is malformed, NaN and non-finite numbers are rejected as not JSON, and only a reply whose ok is true is success.
Run: python3 -m userspace.boardctl.mcp.server [--socket PATH]
Transport: newline-delimited JSON-RPC 2.0 on stdin and stdout; logs on stderr only.
A write tool called without confirmed true sends nothing and returns the request it would send.
"""
import argparse
import json
import logging
import math
import socket
import sys

log = logging.getLogger("boardctl.mcp")

DEFAULT_SOCKET = "/run/boardctl/boardctl.sock"
TIMEOUT_S = 5.0
REPLY_CAP = 1 << 20  # the longest daemon reply line read; a longer one is refused, never buffered
PROTOCOL_VERSION = "2025-06-18"
SERVER_INFO = {"name": "boardctl", "version": "1.0.0"}
ERR_PARSE, ERR_INVALID, ERR_METHOD, ERR_INTERNAL = -32700, -32600, -32601, -32603
PY_TYPES = {"string": str, "boolean": bool}
NO_REPLY = object()  # the fault answer for a message with no id: a notification, so nothing is written


def _reject_constant(name):
    """NaN, Infinity and -Infinity are not JSON, so a line carrying one is a parse error."""
    raise ValueError(f"non-JSON constant {name}")


def _reject_float(text):
    """A number that overflows to infinity is not finite, so it is not JSON either."""
    value = float(text)
    if not math.isfinite(value):
        raise ValueError(f"non-finite number {text}")
    return value


def _loads(text):
    return json.loads(text, parse_constant=_reject_constant, parse_float=_reject_float)


def _internal_error(req_id):
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": ERR_INTERNAL, "message": "internal error"}}


def _line(reply):
    """One output line of strict JSON. A reply that cannot be written as such becomes -32603 with a null id."""
    try:
        return json.dumps(reply, allow_nan=False) + "\n"
    except ValueError:
        log.debug("reply is not strict JSON")
        return json.dumps(_internal_error(None), allow_nan=False) + "\n"

TOOLS = {
    "boardctl_status": {
        "title": "Board status", "description": "Read the daemon status.", "op": "status", "write": False,
        "fields": {}, "required": [], "defaults": {},
    },
    "boardctl_list": {
        "title": "List board keys", "description": "List the board keys and their values.", "op": "list",
        "write": False, "fields": {}, "required": [], "defaults": {},
    },
    "boardctl_get": {
        "title": "Get a board key", "description": "Read one board key.", "op": "get", "write": False,
        "fields": {"key": "string"}, "required": ["key"], "defaults": {},
    },
    "boardctl_set": {
        "title": "Set a board key", "description": "Set one board key to an integer value.", "op": "set",
        "write": True, "fields": {"key": "string", "value": "integer", "persist": "boolean", "reason": "string"},
        "required": ["key", "value"], "defaults": {"persist": True},
    },
    "boardctl_clear": {
        "title": "Clear a board key", "description": "Clear one board key's target or override; the core then holds, falls back or releases the key.", "op": "clear",
        "write": True, "fields": {"key": "string", "persist": "boolean", "reason": "string"},
        "required": ["key"], "defaults": {"persist": True},
    },
    "boardctl_plugin": {
        "title": "Enable or disable a plugin", "description": "Turn one board plugin on or off.", "op": "plugin",
        "write": True, "fields": {"name": "string", "enabled": "boolean", "persist": "boolean", "reason": "string"},
        "required": ["name", "enabled"], "defaults": {"persist": True},
    },
}


class ArgError(Exception):
    """Bad tool arguments: nothing is sent."""


class ClientError(Exception):
    """The socket is unreachable, the reply is malformed, or the daemon refused the request."""


def daemon_call(path, req):
    """One request, one reply, over the daemon socket. Derived from policy.py Client.call, 5 s timeout; see the module header for its differences."""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            log.debug("daemon call op=%s", req.get("op"))
            sock.settimeout(TIMEOUT_S)
            sock.connect(path)
            sock.sendall((json.dumps(req) + "\n").encode())
            with sock.makefile("rb") as stream:
                line = stream.readline(REPLY_CAP + 1)
    except OSError as exc:
        raise ClientError(f"socket {path} unreachable: {exc}") from exc
    if len(line) > REPLY_CAP:
        raise ClientError("reply too long")
    try:
        reply = _loads(line)
    except (ValueError, RecursionError) as exc:  # nested past the parser's recursion limit is malformed too
        raise ClientError("malformed reply") from exc
    if not isinstance(reply, dict):
        raise ClientError("malformed reply")
    if reply.get("ok") is not True:
        raise ClientError(str(reply.get("error", "refused")))
    return reply


def _params(spec):
    """Every argument a tool accepts, with its JSON type; write tools also take confirmed."""
    params = dict(spec["fields"])
    if spec["write"]:
        params["confirmed"] = "boolean"
    return params


def _type_ok(json_type, value):
    if json_type == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    return isinstance(value, PY_TYPES[json_type])


def check_args(spec, args):
    """Raise ArgError naming the first bad field; nothing is sent on a bad argument."""
    if not isinstance(args, dict):
        raise ArgError("arguments must be an object")
    params = _params(spec)
    for name in spec["required"]:
        if name not in args:
            raise ArgError(f"missing required field {name}")
    for name, json_type in params.items():
        if name in args and not _type_ok(json_type, args[name]):
            raise ArgError(f"field {name} must be {json_type}")


def build_request(spec, args):
    """The daemon request for a tool call. confirmed is never part of it."""
    req = {"op": spec["op"]}
    for name in spec["fields"]:
        if name in args:
            req[name] = args[name]
        elif name in spec["defaults"]:
            req[name] = spec["defaults"][name]
    return req


def tool_result(payload, is_error):
    return {"content": [{"type": "text", "text": json.dumps(payload, allow_nan=False)}], "isError": is_error}


def call_tool(name, args, socket_path):
    spec = TOOLS.get(name) if isinstance(name, str) else None
    if spec is None:
        return tool_result({"error": f"unknown tool {name}"}, True)
    try:
        check_args(spec, args)
    except ArgError as exc:
        sys.stderr.write(f"boardctl-mcp: {name} refused: {exc}\n")
        return tool_result({"error": str(exc)}, True)
    req = build_request(spec, args)
    if spec["write"] and not args.get("confirmed", False):
        sys.stderr.write(f"boardctl-mcp: {name} preview\n")
        return tool_result({"preview": True, "would_send": req}, False)
    try:
        reply = daemon_call(socket_path, req)
    except ClientError as exc:
        sys.stderr.write(f"boardctl-mcp: {name} failed: {exc}\n")
        return tool_result({"error": str(exc)}, True)
    sys.stderr.write(f"boardctl-mcp: {name} sent\n")
    return tool_result(reply, False)


def tool_schema(name):
    spec = TOOLS[name]
    properties, required = {}, list(spec["required"])
    for param, json_type in _params(spec).items():
        properties[param] = {"type": json_type}
    for param, default in spec["defaults"].items():
        properties[param]["default"] = default
    if spec["write"]:
        properties["confirmed"]["default"] = False
    annotations = {"title": spec["title"], "readOnlyHint": not spec["write"]}
    if spec["write"]:
        annotations["destructiveHint"] = False
    return {
        "name": name, "title": spec["title"], "description": spec["description"],
        "inputSchema": {"type": "object", "properties": properties, "required": required},
        "annotations": annotations,
    }


def dispatch(method, params, socket_path):
    """Return (result, error). error is a (code, message) pair; both None for a notification ack."""
    if method == "initialize":
        return {"protocolVersion": PROTOCOL_VERSION, "capabilities": {"tools": {}}, "serverInfo": SERVER_INFO}, None
    if method == "notifications/initialized":
        return None, None
    if method == "ping":
        return {}, None
    if method == "tools/list":
        return {"tools": [tool_schema(name) for name in TOOLS]}, None
    if method == "tools/call":
        return call_tool(params.get("name"), params.get("arguments", {}), socket_path), None
    return None, (ERR_METHOD, f"method not found: {method}")


def _scalar_id(req_id):
    """A JSON-RPC id is a string, a number or null; a number must be finite to be written back as JSON."""
    if req_id is None:
        return True
    if isinstance(req_id, bool) or not isinstance(req_id, (str, int, float)):
        return False
    return not isinstance(req_id, float) or math.isfinite(req_id)


def handle(message, socket_path):
    """One parsed JSON-RPC message. Returns the reply dict, or None when no reply is due."""
    if not isinstance(message, dict):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": ERR_INVALID, "message": "request must be a JSON object"}}
    if "id" in message and not _scalar_id(message["id"]):  # refused before dispatch: nothing runs for it
        return {"jsonrpc": "2.0", "id": None, "error": {"code": ERR_INVALID, "message": "request id must be a string, number or null"}}
    params = message.get("params", {})
    if not isinstance(params, dict):
        params = {}
    result, error = dispatch(message.get("method"), params, socket_path)
    if "id" not in message:
        return None
    if error is not None:
        return {"jsonrpc": "2.0", "id": message["id"], "error": {"code": error[0], "message": error[1]}}
    return {"jsonrpc": "2.0", "id": message["id"], "result": result}


def parse_error():
    return {"jsonrpc": "2.0", "id": None, "error": {"code": ERR_PARSE, "message": "parse error: line is not JSON"}}


def handle_line(line, socket_path):
    try:
        message = _loads(line)
    except (ValueError, RecursionError) as err:  # deeply nested JSON exhausts the parser's recursion limit
        log.debug("request is not JSON error=%s", type(err).__name__)
        return parse_error()
    return handle(message, socket_path)


def _fault_id(raw):
    """The id a faulted line is answered with: its scalar id or null, or NO_REPLY when it has no id."""
    try:
        message = _loads(raw.decode("utf-8"))
    except Exception as err:  # the line is unreadable here; the id is then null
        log.debug("request id not read error=%s", type(err).__name__)
        return None
    if not isinstance(message, dict):
        return None
    if "id" not in message:
        return NO_REPLY
    return message["id"] if _scalar_id(message["id"]) else None


def serve_line(raw, socket_path):
    """One raw stdin line to one output line, or None when no reply is due. A bad line never ends the server."""
    try:
        reply = handle_line(raw.decode("utf-8"), socket_path)  # a line that is not UTF-8 is a parse error
        return None if reply is None else _line(reply)
    except UnicodeDecodeError:
        log.debug("request is not UTF-8")
        return _line(parse_error())
    except Exception as exc:  # any other fault in handling: answer it, keep serving; the text is never shown
        log.debug("request handling failed error=%s", type(exc).__name__)
        sys.stderr.write(f"boardctl-mcp: internal error: {type(exc).__name__}\n")
        req_id = _fault_id(raw)
        if req_id is NO_REPLY:  # an id-less message is a notification: no reply, not even a fault
            return None
        return _line(_internal_error(req_id))


def main(argv=None):
    parser = argparse.ArgumentParser(description="boardctl MCP server (stdio)")
    parser.add_argument("--socket", default=DEFAULT_SOCKET, help="boardctl daemon socket path")
    args = parser.parse_args(argv)
    for raw in sys.stdin.buffer:
        line = raw.strip()
        if not line:
            continue
        out = serve_line(line, args.socket)
        if out is not None:
            sys.stdout.write(out)
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    from userspace.boardctl import logs
    logs.start("mcp")
    sys.exit(main())
