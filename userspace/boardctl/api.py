"""Unix-socket API: one newline-delimited JSON request and one reply per connection."""
import grp
import json
import os
import pwd
import socket
import socketserver
import struct
import sys
import threading

from .core import Refused

WRITE_OPS = ("set", "clear", "plugin")


def default_may_write(group):
    """Allow uid 0 or a member of `group`, judged by SO_PEERCRED. No credentials, no write."""
    def check(uid, gid):
        if uid == 0:
            return True
        if uid < 0:
            return False
        try:
            entry = grp.getgrnam(group)
            user = pwd.getpwuid(uid).pw_name
        except KeyError:
            return False
        return gid == entry.gr_gid or user in entry.gr_mem
    return check


def _peer(conn):
    option = getattr(socket, "SO_PEERCRED", None)
    if option is None:  # no peer credentials on this platform: writes are refused
        return -1, -1
    _pid, uid, gid = struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, option, struct.calcsize("3i")))
    return uid, gid


class Api:
    def __init__(self, core, may_write=None):
        self.core = core
        self.may_write = may_write

    def allowed(self, uid, gid):
        if self.may_write is not None:
            return self.may_write(uid, gid)
        return default_may_write(self.core.cfg["write_group"])(uid, gid)

    def reply(self, raw, uid, gid):
        try:
            req = json.loads(raw)
        except ValueError:
            return {"ok": False, "error": "request is not valid JSON"}
        if not isinstance(req, dict):
            return {"ok": False, "error": "request must be a JSON object"}
        try:
            return {"ok": True, **self._do(req, uid, gid)}
        except Refused as exc:
            return {"ok": False, "error": str(exc)}
        except KeyError as exc:
            return {"ok": False, "error": f"missing field {exc}"}
        except Exception as exc:  # the client always gets a reply
            return {"ok": False, "error": f"internal error: {type(exc).__name__}: {exc}"}

    def _do(self, req, uid, gid):
        core, op = self.core, req.get("op")
        if op == "status":
            return core.status()
        if op == "list":
            return core.listing()
        if op == "get":
            return core.get(req["key"])
        if op not in WRITE_OPS:
            raise Refused(f"unknown op {op!r}")
        if not self.allowed(uid, gid):
            raise Refused("refused: this peer may not write (not uid 0 or in the write group)")
        source = f"uid {uid}"
        if op == "set":
            core.set(req["key"], req["value"], source)
        elif op == "clear":
            core.clear(req["key"], source)
        else:
            core.plugin_enable(req["name"], req["enabled"], source)
        return {}


def serve(core, may_write=None):
    """Start the socket server in a daemon thread. Requests run under the core lock."""
    api = Api(core, may_write)
    path = core.cfg["socket"]
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    if os.path.exists(path):
        os.unlink(path)

    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            uid, gid = _peer(self.request)
            reply = api.reply(self.rfile.readline(65536), uid, gid)
            self.wfile.write((json.dumps(reply) + "\n").encode())

    server = socketserver.UnixStreamServer(path, Handler)
    os.chmod(path, 0o660)
    try:
        gid = grp.getgrnam(core.cfg["write_group"]).gr_gid
    except KeyError:
        gid = None  # no such group: keep the default group
    if gid is not None:
        try:
            os.chown(path, -1, gid)
        except OSError as exc:
            print(f"boardctl: cannot set socket group: {exc}", file=sys.stderr)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def close(server):
    server.shutdown()
    server.server_close()
    if os.path.exists(server.server_address):
        os.unlink(server.server_address)
