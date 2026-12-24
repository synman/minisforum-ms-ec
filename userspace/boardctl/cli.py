"""boardctl command line: one request to the daemon's Unix socket, the reply in plain words.

Run: python3 -m userspace.boardctl.cli [--socket PATH] <op> ...
Exit: 0 ok, 1 refused or failed request, 2 usage error or unreachable socket.
"""
import argparse
import copy
import json
import logging
import os
import shlex
import socket
import subprocess
import sys
import tempfile

from . import budget as budget_mod
from . import config as config_mod

log = logging.getLogger("boardctl.cli")

DEFAULT_SOCKET = "/run/boardctl/boardctl.sock"
SEND_TIMEOUT_S = 10.0  # a daemon slower than this to answer is not down: a write is refused, never sent around it


def _request(args):
    if args.op in ("status", "list"):
        return {"op": args.op}
    if args.op == "get":
        return {"op": "get", "key": args.key}
    if args.op == "set":
        return {"op": "set", "key": args.key, "value": args.value}
    if args.op == "clear":
        return {"op": "clear", "key": args.key}
    return {"op": "plugin", "name": args.name, "enabled": args.state == "on"}


def _send(path, req):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        log.debug("daemon call op=%s", req.get("op"))
        sock.settimeout(SEND_TIMEOUT_S)
        sock.connect(path)
        sock.sendall((json.dumps(req) + "\n").encode())
        with sock.makefile("rb") as stream:
            line = stream.readline()
    return json.loads(line)


def _fmt(value):
    return "none" if value is None else str(value)


def _render(op, reply):
    if op == "status":
        lines = [f"plugin {name}: {p['state']}" + (f" ({p['error']})" if p.get("error") else "")
                 for name, p in sorted(reply["plugins"].items())]
        lines.append(f"tripped: {'yes' if reply['tripped'] else 'no'}")
        budget = reply.get("budget")
        if budget:
            split = budget.get("split") or {}
            parts = [f"{label} {split[key]} W" for label, key in zip(("B", "A", "P1", "P2"), budget_mod.KEYS) if key in split]
            lines.append(f"budget: {budget['state']} ({budget['reason']})" + (f"; split {', '.join(parts)}" if parts else ""))
        waits = reply.get("waits")
        if waits:
            lines.append("waits: " + ", ".join(f"{key} {secs} s" for key, secs in sorted(waits.items())))
        unsaved = reply.get("unsaved")
        if unsaved:
            lines.append("unsaved: " + ", ".join(unsaved))
        lines += [f"claimed: {key} by {owner}" for key, owner in sorted(reply["claims"].items())]
        for field in ("config_error", "journal_error"):
            if reply.get(field):
                lines.append(f"{field}: {reply[field]}")
        return lines
    if op == "list":
        lines = [f"{key} {_fmt(value)}" for key, value in sorted(reply["readings"].items())]
        lines += [f"{key} {_fmt(a['value'])} {_fmt(a['floor'])} {_fmt(a['owner'])}"
                  for key, a in sorted(reply["actuators"].items())]
        return lines
    if op == "get":
        return [f"{reply['key']} {_fmt(reply['value'])} {_fmt(reply['floor'])} {_fmt(reply['owner'])}"]
    return ["ok"]


def daemon_state(path):
    """'down' only when nothing listens: the socket is absent or refuses the connection. A daemon that answers is 'up'.
    Any other failure (a timeout, a broken reply) is 'unknown', and the write is refused rather than sent around it."""
    try:
        _send(path, {"op": "status"})
    except (FileNotFoundError, ConnectionRefusedError) as err:
        log.debug("daemon is down error=%s", type(err).__name__)
        return "down"
    except (OSError, ValueError) as err:
        log.debug("daemon state is unknown error=%s", type(err).__name__)
        return "unknown"
    return "up"


def _write(new, store, sig, socket_path):
    """Check, then write. With a daemon running the write goes through its config_put op, which refuses a stale
    signature; with none, the store is written directly after the same signature check."""
    try:
        config_mod.check(new)
    except config_mod.ConfigError as exc:
        log.debug("new config refused")
        print(f"boardctl: refused: {exc}", file=sys.stderr)
        return 1
    state = daemon_state(socket_path)
    if state == "unknown":
        print("boardctl: refused: the daemon did not answer; nothing was written", file=sys.stderr)
        return 1
    if state == "up":
        try:
            reply = _send(socket_path, {"op": "config_put", "doc": new, "expect": sig})
        except (OSError, ValueError) as exc:
            log.debug("daemon gave no confirmation error=%s", type(exc).__name__)
            print(f"boardctl: refused: no confirmation from the daemon ({exc}); run `boardctl config show` before retrying",
                  file=sys.stderr)
            return 1
        if not reply.get("ok"):
            print(f"boardctl: {reply.get('error', 'the daemon refused the write')}", file=sys.stderr)
            return 1
        print("boardctl: config written through the daemon")
        return 0
    try:
        if store.signature() != sig:
            raise config_mod.ConfigError("the config entry changed since it was read; nothing was written, read it again")
        try:
            old = store.read() or {}
        except config_mod.ConfigError:
            log.debug("stored entry not read, every fault counts as new")
            old = {}  # an unreadable entry keeps no fault: every fault of the new document counts as new
        bad = config_mod.blocking(old, new, config_mod.sections(config_mod.check(new)["plugins_dir"])[0])
        if bad:
            print(f"boardctl: refused: the config has {len(bad)} new fault(s): {bad[0]['message']}", file=sys.stderr)
            return 1
        store.write(new)
    except config_mod.ConfigError as exc:
        log.debug("entry not written")
        print(f"boardctl: refused: {exc}", file=sys.stderr)
        return 1
    print("boardctl: config written to the vault entry")
    return 0


def config_main(args, store, runner, socket_path):
    """boardctl config show | edit | set | import | check. Show reads the entry. A write goes through the running daemon when
    there is one, and to the entry directly when there is not; either way a changed entry is refused."""
    if args.csub == "check":
        try:
            if args.file == "-":
                text = sys.stdin.read()
            else:
                with open(args.file) as handle:
                    text = handle.read()
        except OSError as exc:
            log.debug("file not read error=%s", type(exc).__name__)
            print(f"boardctl: refused: cannot read {args.file}: {exc.strerror}", file=sys.stderr)
            return 1
        try:
            doc = json.loads(text)
        except ValueError as exc:
            log.debug("file is not JSON")
            print(f"boardctl: not JSON: {exc}", file=sys.stderr)
            return 1
        plugins_dir = doc["plugins_dir"] if isinstance(doc, dict) and isinstance(doc.get("plugins_dir"), str) \
            else config_mod.defaults()["plugins_dir"]
        problems = config_mod.faults(doc, config_mod.sections(plugins_dir)[0])
        for fault in problems:
            print(fault["message"])
        if problems:
            return 1
        print("boardctl: no faults")
        return 0
    raw = None  # the entry's raw text when it is not JSON: show prints it, edit opens it, import replaces it
    try:
        sig = store.signature() if args.csub != "show" else None
        doc = store.read() or {}
    except config_mod.ConfigError as exc:
        log.debug("entry not read")
        try:  # the signature is taken before the text, as above, so an entry changed in between is refused as stale
            sig = store.signature() if args.csub != "show" else None
            raw = store.read_text() if hasattr(store, "read_text") else None
        except config_mod.ConfigError:
            log.debug("entry text not read")
            raw = None
        if raw is None:
            print(f"boardctl: refused: {exc}", file=sys.stderr)
            return 1
        doc = None
    if args.csub == "show":
        if doc is None:
            print(raw)
            print("boardctl: the entry above is not valid JSON; fix it with `boardctl config edit` or `boardctl config import`",
                  file=sys.stderr)
        else:
            print(json.dumps(doc, indent=2, sort_keys=True))
        return 0
    if args.csub == "import":
        try:
            with open(args.file) as handle:
                raw = json.load(handle)
        except (OSError, ValueError) as exc:
            log.debug("file not read error=%s", type(exc).__name__)
            print(f"boardctl: refused: cannot read {args.file}: {exc}", file=sys.stderr)
            return 1
        return _write(raw, store, sig, socket_path)
    if args.csub == "set":
        if doc is None:
            print("boardctl: refused: the entry is not a JSON object, so there is no key to set; use `boardctl config edit` "
                  "or `boardctl config import`", file=sys.stderr)
            return 1
        try:
            value = json.loads(args.value)
        except ValueError:
            log.debug("value is not JSON")
            print("boardctl: the value is not JSON", file=sys.stderr)
            return 2
        new = copy.deepcopy(doc)
        *parents, leaf = args.key.split(".")
        node = new
        for part in parents:
            if not isinstance(node.get(part, {}), dict):
                print(f"boardctl: refused: {args.key}: {part} is not an object", file=sys.stderr)
                return 1
            node = node.setdefault(part, {})
        node[leaf] = value
        return _write(new, store, sig, socket_path)
    fd, path = tempfile.mkstemp(prefix="boardctl-config-", suffix=".json")  # created mode 0600
    try:
        with os.fdopen(fd, "w") as handle:
            handle.write((raw if doc is None else json.dumps(doc, indent=2, sort_keys=True)) + "\n")
        if runner(shlex.split(os.environ.get("EDITOR") or "vi") + [path]) != 0:
            print("boardctl: the editor exited non-zero; nothing was written", file=sys.stderr)
            return 1
        with open(path) as handle:
            text = handle.read()
    finally:
        os.unlink(path)
    try:
        new = json.loads(text)
    except ValueError as exc:
        log.debug("edited text is not JSON")
        print(f"boardctl: refused: not valid JSON: {exc}", file=sys.stderr)
        return 1
    return _write(new, store, sig, socket_path)


def main(argv=None, store=None, runner=None):
    parser = argparse.ArgumentParser(prog="boardctl")
    parser.add_argument("--socket", default=DEFAULT_SOCKET)
    sub = parser.add_subparsers(dest="op", required=True)
    sub.add_parser("status")
    sub.add_parser("list")
    sub.add_parser("get").add_argument("key")
    set_p = sub.add_parser("set")
    set_p.add_argument("key")
    set_p.add_argument("value", type=int)
    sub.add_parser("clear").add_argument("key")
    config_p = sub.add_parser("config")
    csub = config_p.add_subparsers(dest="csub", required=True)
    csub.add_parser("show")
    csub.add_parser("edit")
    config_set = csub.add_parser("set")
    config_set.add_argument("key")
    config_set.add_argument("value")
    config_import = csub.add_parser("import")
    config_import.add_argument("file")
    csub.add_parser("check").add_argument("file")
    plugin_p = sub.add_parser("plugin")
    plugin_p.add_argument("name")
    plugin_p.add_argument("state", choices=["on", "off"])
    args = parser.parse_args(argv)
    if args.op == "config":
        return config_main(args, store or config_mod.VaultStore(), runner or subprocess.call, args.socket)

    try:
        reply = _send(args.socket, _request(args))
    except OSError as exc:
        log.debug("daemon not reached error=%s", type(exc).__name__)
        print(f"boardctl: cannot reach the daemon at {args.socket}: {exc.strerror or exc}", file=sys.stderr)
        return 2
    except ValueError:
        log.debug("daemon reply is not JSON")
        print("boardctl: the daemon sent no usable reply", file=sys.stderr)
        return 1
    if not reply.get("ok"):
        print(f"boardctl: {reply.get('error', 'request failed')}", file=sys.stderr)
        return 1
    if reply.get("saved") is False:  # accepted in memory only: say why it was not saved; still a success
        print(f"boardctl: {reply['reason']}", file=sys.stderr)
    for line in _render(args.op, reply):
        print(line)
    return 0


if __name__ == "__main__":
    from userspace.boardctl import logs
    logs.start("cli")
    sys.exit(main())
