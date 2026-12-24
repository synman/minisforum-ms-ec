"""Unix-socket API: one newline-delimited JSON request and one reply per connection."""
import grp
import json
import logging
import os
import pwd
import socket
import socketserver
import struct
import sys
import threading

from .core import Refused

log = logging.getLogger("boardctl.api")

WRITE_OPS = ("set", "clear", "plugin", "config_put")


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
            log.debug("user or group is unknown, write refused")
            return False
        return gid == entry.gr_gid or user in entry.gr_mem
    return check


SOL_LOCAL, LOCAL_PEERCRED = 0, 0x001  # macOS
XUCRED = "<IIh2x16I"  # macOS struct xucred: version, uid, ngroups, groups[16]; groups[0] is the gid


def _peer(conn):
    """Peer (uid, primary gid): SO_PEERCRED on Linux, LOCAL_PEERCRED on macOS, else (-1, -1): writes refused."""
    if hasattr(socket, "SO_PEERCRED"):
        _pid, uid, gid = struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED,
                                                             struct.calcsize("3i")))
        return uid, gid
    if sys.platform == "darwin":
        fields = struct.unpack(XUCRED, conn.getsockopt(SOL_LOCAL, LOCAL_PEERCRED, struct.calcsize(XUCRED)))
        return fields[1], fields[3]
    return -1, -1


class Api:
    def __init__(self, core, may_write=None):
        self.core = core
        self.may_write = may_write

    def allowed(self, uid, gid):
        if self.may_write is not None:
            return self.may_write(uid, gid)
        return default_may_write(self.core.cfg["write_group"])(uid, gid)

    def reply(self, raw, uid, gid):
        out = self._reply(raw, uid, gid)
        log.debug("request uid=%s ok=%s", uid, out["ok"])
        return out

    def _reply(self, raw, uid, gid):
        try:
            req = json.loads(raw)
        except ValueError:
            log.debug("request is not JSON")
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
            log.error("request failed op=%.40r error=%s", req.get("op"), type(exc).__name__)
            return {"ok": False, "error": f"internal error: {type(exc).__name__}: {exc}"}

    def _do(self, req, uid, gid):
        core, op = self.core, req.get("op")
        if op == "status":
            return core.status()
        if op == "list":
            return core.listing()
        if op == "config_schema":
            return core.config_schema()
        if op == "config_check":
            return core.config_check(req["doc"])
        if op == "config_defaults":
            return core.config_defaults()
        if op == "config_versions":
            return core.config_versions()
        if op == "config_version":
            return core.config_version(req["id"])
        if op == "get":
            return core.get(req["key"])
        if op == "journal":
            n = req.get("n", 100)
            if type(n) is not int or not 1 <= n <= 500:  # type() keeps a bool out: True is an int to isinstance
                raise Refused("refused: n must be an integer from 1 to 500")
            return core.journal_tail(n)
        if op not in WRITE_OPS:
            raise Refused(f"unknown op {op!r}")
        if not self.allowed(uid, gid):
            raise Refused("refused: this peer may not write (not uid 0 or in the write group)")
        if "persist" in req and op not in ("set", "clear", "plugin"):
            raise Refused("refused: persist is only for set, clear and plugin")
        if op == "config_put" and "reason" in req:
            raise Refused("refused: config_put takes no reason")
        source = f"uid {uid}"
        persist, note = req.get("persist", True), req.get("reason")  # malformed options are refused before anything changes
        if not isinstance(persist, bool):
            raise Refused("refused: persist must be true or false")
        if note is not None and (not isinstance(note, str) or len(note) > 200):
            raise Refused("refused: reason must be a string of at most 200 characters")
        reason = None  # set and clear return why the change was kept in memory only, None when it was saved
        if op == "set":
            reason = core.set(req["key"], req["value"], source, persist=persist, client_reason=note)
        elif op == "clear":
            reason = core.clear(req["key"], source, persist=persist, client_reason=note)
        elif op == "config_put":
            core.config_put(req["doc"], req["expect"], source)
        else:
            reason = core.plugin_enable(req["name"], req["enabled"], source, persist=persist, client_reason=note)
        return {} if reason is None else {"saved": False, "reason": reason}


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
        log.debug("write group is unknown, socket keeps its group")
        gid = None  # no such group: keep the default group
    if gid is not None:
        try:
            os.chown(path, -1, gid)
        except OSError as exc:
            log.debug("socket group not set error=%s", type(exc).__name__)
            print(f"boardctl: cannot set socket group: {exc}", file=sys.stderr)
    core.serving = {"socket": path, "write_group": core.cfg["write_group"]}
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def close(server):
    server.shutdown()
    server.server_close()
    if os.path.exists(server.server_address):
        os.unlink(server.server_address)
