"""boardctl powerwatch plugin: the newest row of the local power log, read from the tail of its file.

Read-only and threadless. It reads only the newest power-*.csv under root/log_dir by mtime: the header from the first
4 KiB, and the last complete line from the final 4 KiB. It writes nothing and opens no network or vault. The row's date comes from the file name
(power-YYYYMMDD-HHMM.csv or power-YYYYMMDD.csv) and its time from the HH:MM:SS column. A row more than 30 s old, or more
than 30 s in the future (clock or name skew), reads as None for every key except age_s. When the age cannot be computed (no date in the name, or a bad time), every key reads
as None, age_s included. No file, a read error, a file with no complete data row, or a row shorter than the
header gives no readings at all (an empty dict), since the keys come from that file's header. The logger starts a new
file at each service start and on the first write of each local day (/opt/ultra-power/powerwatch.py), so a file holds
one day's rows, but for a row stamped just after midnight before the date check saw the new day. A row whose instants on
the file's date all fall before the file's start is dated the next day.
"""
import glob
import logging
import math
import os
import re
import time
from datetime import datetime, timedelta

from userspace.boardctl.plugin import Plugin

log = logging.getLogger("boardctl.powerwatch")

LOG_DIR = "var/log/ultra-power"
PATTERN = "power-*.csv"
NAME_RE = re.compile(r"power-(\d{8})(?:-(\d{4}))?\.csv")
CHUNK = 4096
STALE_S = 30
TIME_FMT = "%H:%M:%S"


# Helpers are copied from nic and the other plugins, not shared: each plugin must turn off alone.
def _num(text):
    try:
        value = float(text)
    except (TypeError, ValueError) as err:
        log.debug("value is not a number error=%s", type(err).__name__)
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


def _file_start(path):
    """Local start of power-YYYYMMDD-HHMM.csv or power-YYYYMMDD.csv (midnight without HHMM); None for any other name."""
    match = NAME_RE.fullmatch(os.path.basename(path))
    if match is None:
        return None
    try:
        return datetime.strptime(match.group(1) + (match.group(2) or "0000"), "%Y%m%d%H%M")
    except ValueError:
        log.debug("log file name holds no date")
        return None


def _epoch(start, columns, fields, written):
    """Epoch of the row's HH:MM:SS on the file's date. In a repeated local hour (DST fall-back) a time has two
    instants, so the comparison is by instant: the row's instants on the file's date that are not before the file's
    earliest start instant are kept, and when none is, midnight passed and the next day's instants are taken. Of those,
    the one nearer the file's mtime, the instant of the last write, is taken."""
    if start is None:
        return None
    try:  # a header without a time column raises ValueError from list.index, caught here with a bad parse
        clock = datetime.strptime(fields[columns.index("time")], TIME_FMT).time()
        begun = start.replace(fold=0).timestamp()

        def instants(day):
            dt = datetime.combine(start.date() + timedelta(days=day), clock)
            return {dt.replace(fold=0).timestamp(), dt.replace(fold=1).timestamp()}
        candidates = [ts for ts in instants(0) if ts >= begun] or list(instants(1))
        return min(candidates, key=lambda ts: abs(written - ts))
    except (ValueError, OverflowError, OSError) as err:
        log.debug("row time not parsed error=%s", type(err).__name__)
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
            written = os.stat(path).st_mtime
            head = _first_line(path)
            last = _last_line(path)
        except OSError as err:
            log.debug("power log not read error=%s", type(err).__name__)
            return {}
        if head is None or last is None or last == head:
            return {}
        columns = [c.strip() for c in head.split(",")]
        fields = [f.strip() for f in last.split(",")]
        if len(fields) < len(columns):
            return {}
        now = self.clock()
        ts = _epoch(_file_start(path), columns, fields, written)
        stale = ts is None or not -STALE_S <= now - ts <= STALE_S
        out = {}
        for column, text in zip(columns, fields):
            if column != "time":
                out[f"powerwatch.{column}"] = None if stale else _num(text)
        out["powerwatch.age_s"] = None if ts is None else int(now - ts)
        return out


PLUGIN = PowerwatchPlugin()
