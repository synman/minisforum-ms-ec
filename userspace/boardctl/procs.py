"""boardctl process sampler: one read of /proc per refresh, for the btop-style process list.

Stdlib only and read-only: it opens /proc files and never signals a process. update() never raises. A pid that
vanishes or cannot be parsed mid-read is skipped; an unreadable /proc/stat or /proc/meminfo gives [].
"""
import logging
import os
import pwd

log = logging.getLogger("boardctl.procs")

HIST_LEN = 10  # cpu values kept per pid, oldest first
USER_LEN = 8  # user names are cut to this many characters
CPU_FIELDS = 8  # the first /proc/stat line: user nice system idle iowait irq softirq steal


class Sampler:
    """Process rows whose cpu is per core since the previous update, as btop's proc_per_core: 100 is one core busy."""

    def __init__(self, root="/proc", page=None):
        self.root = root
        self.page = os.sysconf("SC_PAGE_SIZE") if page is None else page
        self._prev = {}  # pid -> (starttime, ticks, hist) from the newest read
        self._prev_total = None  # total jiffies of the newest read
        self._cores = 1  # cpuN lines in the newest /proc/stat
        self._users = {}  # uid -> user name, cut to USER_LEN

    def update(self):
        """The processes as dicts, sorted by cpu, then rss, then pid. [] when /proc/stat or /proc/meminfo cannot be read."""
        try:
            total, cores = self._total_jiffies()
            mem_bytes = self._mem_total_kb() * 1024
            names = os.listdir(self.root)
        except (OSError, ValueError, IndexError) as err:
            log.debug("process totals not read error=%s", type(err).__name__)
            return []
        self._cores = cores
        rows, state = [], {}
        for name in names:
            if not name.isdigit():
                continue
            pid = int(name)
            try:
                info = self._read(pid)
            except (OSError, ValueError, IndexError) as err:
                log.debug("process ended before it was read error=%s", type(err).__name__)
                continue
            before = self._prev.get(pid)
            if before is None or before[0] != info["start"]:
                hist, cpu = [], 0.0
            else:
                hist = before[2]
                cpu = self._cpu(info["ticks"] - before[1], total)
            hist = (hist + [cpu])[-HIST_LEN:]
            state[pid] = (info["start"], info["ticks"], hist)
            rows.append({"pid": pid, "name": info["name"], "user": self._user(info["uid"]), "rss": info["rss"],
                         "mem": info["rss"] / mem_bytes * 100 if mem_bytes else 0.0, "cpu": cpu, "hist": hist,
                         "threads": info["threads"]})
        self._prev, self._prev_total = state, total
        rows.sort(key=lambda row: (-row["cpu"], -row["rss"], row["pid"]))
        return rows

    def _total_jiffies(self):
        """(total jiffies of the cpu line, count of cpuN lines, at least 1)."""
        with open(f"{self.root}/stat", encoding="utf-8") as handle:
            lines = handle.read().splitlines()
        first = lines[0].split() if lines else []
        if not first or first[0] != "cpu":
            raise ValueError("no cpu line in stat")
        cores = sum(1 for line in lines if line.startswith("cpu") and line[3:4].isdigit())
        return sum(int(value) for value in first[1:1 + CPU_FIELDS]), max(cores, 1)

    def _mem_total_kb(self):
        with open(f"{self.root}/meminfo", encoding="utf-8") as handle:
            for line in handle:
                if line.startswith("MemTotal:"):
                    return int(line.split()[1])
        raise ValueError("no MemTotal in meminfo")

    def _read(self, pid):
        """One pid's stat fields. Fields after the last ')' start at stat field 3, so field N is index N - 3."""
        base = f"{self.root}/{pid}"
        with open(f"{base}/stat", encoding="utf-8") as handle:
            text = handle.read()
        open_at, close_at = text.find("("), text.rfind(")")
        if open_at < 0 or close_at < open_at:
            raise ValueError("no comm in stat")
        fields = text[close_at + 1:].split()
        return {"name": text[open_at + 1:close_at], "start": int(fields[19]),
                "ticks": int(fields[11]) + int(fields[12]), "rss": int(fields[21]) * self.page,
                "threads": int(fields[17]),
                "uid": os.stat(base).st_uid}

    def _cpu(self, proc_delta, total):
        """Process jiffies over total jiffies since the previous read, times the core count, clamped to 0..100 per core."""
        total_delta = total - self._prev_total
        if total_delta <= 0:
            return 0.0
        return min(max(100.0 * self._cores * proc_delta / total_delta, 0.0), 100.0 * self._cores)

    def _user(self, uid):
        if uid not in self._users:
            try:
                name = pwd.getpwuid(uid).pw_name
            except KeyError:
                log.debug("user id has no name")
                name = str(uid)
            self._users[uid] = name[:USER_LEN]
        return self._users[uid]
