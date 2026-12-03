"""boardctl powerwatch plugin: the newest row of the local power log, read from the tail of its file.

Read-only and threadless. It reads only the newest power-*.csv under root/log_dir by mtime: the header from the first
4 KiB, and the last complete line from the final 4 KiB. It writes nothing and opens no network or vault. A row whose
time is older than 30 s reads as None for every key except age_s.
"""
import glob
import math
import os
import time
from datetime import datetime

from userspace.boardctl.plugin import Plugin

LOG_DIR = "var/log/ultra-power"
PATTERN = "power-*.csv"
CHUNK = 4096
STALE_S = 30
TIME_FMT = "%Y-%m-%d %H:%M:%S"


# Helpers are copied from nic and the other plugins, not shared: each plugin must turn off alone.
def _num(text):
    try:
        value = float(text)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(value):  # nan and inf are not JSON; the status must stay strict-JSON serializable
        return None
    return int(value) if value.is_integer() else value


def _newest(directory):
    files = glob.glob(os.path.join(directory, PATTERN))
    return max(files, key=os.path.getmtime) if files else None


def _first_line(path):
    with open(path, "rb") as f:
        chunk = f.read(CHUNK)
    end = chunk.find(b"\n")
    return None if end < 0 else chunk[:end].decode("utf-8", "replace")


def _last_line(path):
    with open(path, "rb") as f:
        size = f.seek(0, os.SEEK_END)
        f.seek(max(0, size - CHUNK - 1))  # one byte before the window: shows whether its first piece starts a line
        chunk = f.read()
    # Complete lines only: the piece after the final newline is incomplete. When the chunk starts before the window,
    # its first piece is cut at the window edge or is the empty piece before a newline; drop it.
    pieces = chunk.split(b"\n")[:-1]
    if size > CHUNK:
        pieces = pieces[1:]
    return pieces[-1].decode("utf-8", "replace") if pieces else None


def _epoch(columns, fields):
    try:  # a header without a time column raises ValueError from list.index, caught here with a bad parse
        return datetime.strptime(fields[columns.index("time")], TIME_FMT).timestamp()
    except (ValueError, OverflowError, OSError):
        return None


class PowerwatchPlugin(Plugin):
    name = "powerwatch"
    default_enabled = False

    def __init__(self, root="/", log_dir=LOG_DIR, clock=time.time):
        self.dir = os.path.join(root, log_dir)
        self.clock = clock

    def read(self):
        try:
            path = _newest(self.dir)
            if path is None:
                return {}
            head = _first_line(path)
            last = _last_line(path)
        except OSError:
            return {}
        if head is None or last is None or last == head:
            return {}
        columns = [c.strip() for c in head.split(",")]
        fields = [f.strip() for f in last.split(",")]
        if len(fields) < len(columns):
            return {}
        ts = _epoch(columns, fields)
        now = self.clock()
        stale = ts is not None and now - ts > STALE_S
        out = {}
        for column, text in zip(columns, fields):
            if column != "time":
                out[f"powerwatch.{column}"] = None if stale else _num(text)
        out["powerwatch.age_s"] = None if ts is None else int(now - ts)
        return out


PLUGIN = PowerwatchPlugin()
