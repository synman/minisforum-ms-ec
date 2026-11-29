"""boardctl command line: one request to the daemon's Unix socket, the reply in plain words.

Run: python3 -m userspace.boardctl.cli [--socket PATH] <op> ...
Exit: 0 ok, 1 refused or failed request, 2 usage error or unreachable socket.
"""
import argparse
import json
import socket
import sys

from . import budget as budget_mod

DEFAULT_SOCKET = "/run/boardctl/boardctl.sock"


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
        sock.settimeout(10)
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


def main(argv=None):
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
    plugin_p = sub.add_parser("plugin")
    plugin_p.add_argument("name")
    plugin_p.add_argument("state", choices=["on", "off"])
    args = parser.parse_args(argv)

    try:
        reply = _send(args.socket, _request(args))
    except OSError as exc:
        print(f"boardctl: cannot reach the daemon at {args.socket}: {exc.strerror or exc}", file=sys.stderr)
        return 2
    except ValueError:
        print("boardctl: the daemon sent no usable reply", file=sys.stderr)
        return 1
    if not reply.get("ok"):
        print(f"boardctl: {reply.get('error', 'request failed')}", file=sys.stderr)
        return 1
    for line in _render(args.op, reply):
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
