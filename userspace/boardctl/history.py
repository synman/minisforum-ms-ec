"""History module: records the daemon's readings in a bounded on-disk ring of JSON-lines segments.

Class Feature. Its one switch is its own unit, packaging/boardctl-history.service.
Run: python3 -m userspace.boardctl.history [--socket PATH] [--dir PATH] [--period 10] [--cap-mb 1024]

It is an API client of the boardctl daemon. It imports nothing from core, policy, drift, mcp or plugins;
its client is adapted from policy.py Client.call, adding the reply cap below. Each loop it sends op "list" and appends one line
{"t": unix seconds, "r": readings} to the current segment. A socket failure, a reply longer than
REPLY_CAP (1 MiB), a reply that is not strict JSON (NaN, Infinity, or a number that overflows to inf),
or ok false skips that loop. A reading that cannot be written as strict JSON is logged and skipped the same way.

State model, in memory, rebuilt from the directory at the first write:
- seg: the number of the current segment. The next write opens seg + 1 once the current segment has
  reached cap/8 bytes or SEG_MAX (16 MiB), whichever is smaller, so a reader of a short window opens little.
  The first write after start opens max(existing) + 1, so a torn line left by a
  crash is never appended to.
- size: bytes in the current segment, read from disk after each write.
- total: bytes on disk across all segments, summed from the directory after each write.
Segments are named seg-<12-digit number>.jsonl, and the oldest are deleted first.

Invariants:
- H1 the cap: after every write, total bytes <= cap + one line. Oldest segments are deleted until
  total <= cap; the current segment is never deleted.
- H2 rows in time order across segments: segments are read in number order and written in time order.
- H3 a torn line never breaks read_history: a line that does not parse as a row is skipped.
"""
import argparse
import json
import logging
import os
import re
import socket
import sys
import time

log = logging.getLogger("boardctl.history")

DEFAULT_SOCKET = "/run/boardctl/boardctl.sock"
DEFAULT_DIR = "/var/lib/boardctl/history"
TIMEOUT_S = 5.0
REPLY_CAP = 1 << 20
SEG_MAX = 16 << 20  # the largest segment; a large cap makes many segments, never a few huge ones
SEG_RE = re.compile(r"seg-(\d{12})\.jsonl$")
_INF = float("inf")


def _reject_constant(name):
    raise ValueError(f"non-strict JSON constant {name}")


def _finite_float(text):
    number = float(text)
    if number != number or number in (_INF, -_INF):
        raise ValueError("non-finite float")
    return number


class ClientError(Exception):
    """A socket failure, a malformed reply, or ok false. `kind` is fixed words for the log: the text of a refusal is the
    daemon's own, and must not reach a line."""

    def __init__(self, text, kind="refused"):
        super().__init__(text)
        self.kind = kind


class Client:
    """One request, one reply, over the daemon's Unix socket."""

    def __init__(self, path=DEFAULT_SOCKET):
        self.path = path

    def call(self, req):
        """Raises ClientError on a socket failure, a malformed reply, or ok false."""
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                log.debug("daemon call op=%s", req.get("op"))
                sock.settimeout(TIMEOUT_S)
                sock.connect(self.path)
                sock.sendall((json.dumps(req) + "\n").encode())
                with sock.makefile("rb") as stream:
                    line = stream.readline(REPLY_CAP + 2)
        except OSError as exc:
            raise ClientError(f"socket {self.path} unreachable: {exc}", f"socket unreachable {type(exc).__name__}") from exc
        if len(line.rstrip(b"\n")) > REPLY_CAP:
            raise ClientError("reply too long", "reply too long")
        try:
            reply = json.loads(line, parse_constant=_reject_constant, parse_float=_finite_float)
        except (ValueError, RecursionError) as exc:
            raise ClientError("malformed reply", "malformed reply") from exc
        if not isinstance(reply, dict):
            raise ClientError("malformed reply", "malformed reply")
        if reply.get("ok") is not True:
            raise ClientError(str(reply.get("error", "refused")))
        return reply


def segments(directory):
    """Sorted (number, path) pairs of the segment files in directory; empty when the directory is absent."""
    if not os.path.isdir(directory):
        return []
    found = []
    for name in os.listdir(directory):
        match = SEG_RE.match(name)
        if match:
            found.append((int(match.group(1)), os.path.join(directory, name)))
    return sorted(found)


def read_history(directory, since=0.0, keys=None):
    """Rows {"t", "r"} with t >= since, in time order, keys filtered when given. Torn lines are skipped (H3)."""
    rows = []
    for _, path in segments(directory):
        with open(path, "rb") as handle:
            for raw in handle:
                try:
                    row = json.loads(raw)
                except (ValueError, RecursionError) as err:
                    log.debug("torn history line skipped error=%s", type(err).__name__)
                    continue
                if not isinstance(row, dict):
                    continue
                t, r = row.get("t"), row.get("r")
                if not isinstance(t, (int, float)) or not isinstance(r, dict) or t < since:
                    continue
                if keys is not None:
                    r = {k: v for k, v in r.items() if k in keys}
                rows.append({"t": t, "r": r})
    return rows


class Feature:
    """The history recorder: one poll per call, then one append and the cap."""

    def __init__(self, client, directory, cap_bytes, clock=time.time):
        self.client = client
        self.dir = directory
        self.cap = cap_bytes
        self.clock = clock
        self.seg = None  # set from the directory at the first write
        self.size = 0
        self.write_failed = False

    def path(self, number):
        return os.path.join(self.dir, f"seg-{number:012d}.jsonl")

    def poll_once(self):
        """One loop: list, append, enforce the cap. Returns True when a row was written."""
        try:
            reply = self.client.call({"op": "list"})
        except ClientError as exc:
            log.warning("list skipped: %s", exc.kind)
            return False
        record = {"t": self.clock(), "r": reply.get("readings", {})}
        try:
            line = json.dumps(record, separators=(",", ":"), allow_nan=False) + "\n"
        except ValueError as exc:
            log.warning("list skipped, reading is not strict JSON error=%s", type(exc).__name__)
            return False
        try:
            self.append(line.encode())
        except OSError as exc:
            if not self.write_failed:
                log.error("history write failed, will keep trying error=%s errno=%s", type(exc).__name__, exc.errno)
            self.write_failed = True
            return False
        if self.write_failed:
            log.info("history write recovered")
            self.write_failed = False
        return True

    def append(self, data):
        if self.seg is None:
            existing = segments(self.dir)
            self.seg = existing[-1][0] + 1 if existing else 0
            os.makedirs(self.dir, exist_ok=True)
        if self.size >= max(1, min(self.cap // 8, SEG_MAX)):
            self.seg += 1
            self.size = 0
        with open(self.path(self.seg), "ab") as handle:
            handle.write(data)
        self.size = os.path.getsize(self.path(self.seg))
        self.enforce_cap()

    def enforce_cap(self):
        found = segments(self.dir)
        total = sum(os.path.getsize(path) for _, path in found)
        for number, path in found:
            if total <= self.cap:
                break
            if number == self.seg:
                continue
            total -= os.path.getsize(path)
            os.remove(path)


MAX_PERIOD_S = 86400  # one day; time.sleep overflows far above this


def _period(text):
    """A poll period in seconds, 0 to MAX_PERIOD_S, else argparse refuses it: time.sleep raises on a negative or NaN
    period and overflows on a huge one. NaN fails both comparisons. 0 means no pause between polls."""
    value = float(text)
    if not 0 <= value <= MAX_PERIOD_S:
        raise argparse.ArgumentTypeError(f"--period must be 0 to {MAX_PERIOD_S} seconds, not {text}")
    return value


MAX_CAP_MB = 4096  # 4 GiB, four times the 1024 MB default


def _cap_mb(text):
    """The ring's cap in whole megabytes, 1 to MAX_CAP_MB, else argparse refuses it: a larger cap would let the ring
    fill the disk before it prunes."""
    value = int(text)
    if not 1 <= value <= MAX_CAP_MB:
        raise argparse.ArgumentTypeError(f"--cap-mb must be a whole number of megabytes, 1 to {MAX_CAP_MB}, not {text}")
    return value


def main(argv=None):
    parser = argparse.ArgumentParser(description="Record daemon readings to a bounded history ring.")
    parser.add_argument("--socket", default=DEFAULT_SOCKET)
    parser.add_argument("--dir", default=DEFAULT_DIR)
    parser.add_argument("--period", type=_period, default=10)
    parser.add_argument("--cap-mb", type=_cap_mb, default=1024)
    args = parser.parse_args(argv)
    feature = Feature(Client(args.socket), args.dir, args.cap_mb * 1024 * 1024)
    while True:
        feature.poll_once()
        time.sleep(args.period)


if __name__ == "__main__":
    from userspace.boardctl import logs
    logs.start("history", daemon=True)
    sys.exit(main())
