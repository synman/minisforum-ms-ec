"""boardctl core: actuator claims, the tick, trips, requests, journal and shutdown.

Run: python3 -m userspace.boardctl.core --config /etc/boardctl/config.json
"""
import argparse
import copy
import json
import logging
import os
import re
import signal
import sys
import threading
import time

from . import budget as budget_mod
from . import config
from . import schema
from . import versions
from . import plugin as plugin_mod

log = logging.getLogger("boardctl.core")

_FAIL = object()   # a plugin call raised; that plugin is now faulted
_UNSET = object()  # config not read yet
URGENT_WRITES = ("safe fallback", "release failed")  # a trip's and a failed release's writes never wait
_WAIT = object()   # a plugin call met OwnerActive: not a fault, retried next tick
TABLE_RETRY_S = 30.0  # a running plugin whose table is short of a managed key is re-read at most this often
GROUP = budget_mod.KEYS  # the packet power budget: managed, claimed and released as one group
CPU_KEYS = (budget_mod.P1_KEY, budget_mod.P2_KEY)  # the CPU limits: with both absent the guard does nothing
JOURNAL_KEEP_S = 90 * 86400  # the rotated journal is deleted once its last line is this old
JOURNAL_AGE_CHECK_S = 3600.0  # how often a tick looks at that age
FREQUENT_EVENTS = ("write", "set", "clear")  # a temperature curve makes hundreds an hour: logged at DEBUG, the rest at INFO
LAST_GOOD = "var/lib/boardctl/last-good-config.json"  # under root: the last config applied, the boot fallback
JOURNAL_TAIL_BYTES = 1 << 20  # the most of each journal file journal_tail reads, from its end


def budget_defaults():
    """The boot config when no last good config exists: the defaults, managing the budget group only."""
    cfg = config.defaults()
    cfg["manage"] = list(GROUP)
    cfg["plugins"] = {_split(key)[0]: {"enabled": True} for key in GROUP}  # the plugins that own the keys
    return cfg


def _is_num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _is_int(v):
    return isinstance(v, int) and not isinstance(v, bool)


class Refused(Exception):
    """A request the core declines. The message is plain words for the caller."""


def _split(key):
    name, _, aid = str(key).partition("/")
    return name, aid


def _stat_sig(path):
    st = os.stat(path)
    return (st.st_mtime_ns, st.st_size, st.st_ino)


# The deployed commit: the first line of COMMIT in the package root (the directory that holds userspace/).
PACKAGE_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
COMMIT_PATH = os.path.join(PACKAGE_ROOT, "COMMIT")


def _read_commit(path):
    """The hex commit in the file at path, or None when it is missing, unreadable, empty or not lowercase hex."""
    try:
        with open(path, encoding="utf-8") as fh:
            line = fh.readline().strip()
    except (OSError, UnicodeDecodeError) as err:
        log.debug("commit file not read error=%s", type(err).__name__)
        return None
    return line if re.fullmatch(r"[0-9a-f]{1,64}", line) else None


class Core:
    def __init__(self, config_path=None, root="/", store=None):
        self.lock = threading.RLock()
        self.commit = _read_commit(COMMIT_PATH)  # read once here, at daemon start
        self.config_path = config_path or config.DEFAULT_PATH  # the file the entry is imported from, or read in file mode
        if store is None and config_path is None:
            store = config.VaultStore()  # no path given: the vault entry is the default
        self.store = store  # the boardctl-config vault entry; None reads the config file at config_path
        self.doc = {}  # the entry as stored (store mode): what a set or clear writes back
        self.root = root
        self.cfg = config.defaults()
        self._applied = False  # a config has been applied: the boot fallback is over
        self.sig = _UNSET
        self.config_error = None
        self._versions_error = None  # the text of the last config version write that failed (§6 V8), or None
        self.plugins, self.skipped, self.acts = {}, {}, {}
        self._discovered = None
        self.state, self.errors = {}, {}
        self.claims, self.written, self.floors, self.overrides = {}, {}, {}, {}
        self.transient = set()  # keys whose override is in memory only (T1), never in the entry; a new Core has none (T7)
        self.holds = {}  # hold-mode actuators: the reading taken at claim time, the request until a target or override
        self.readings = {}
        self.quiet_writes = 0  # unchanged re-assert writes, landed but not journaled
        self._since_read = {}    # budget key -> the value it was written or restored to since this tick's read
        self.tripped, self.clear_ticks, self.stop = False, 0, False
        self.clock = time.monotonic  # injectable for tests
        self.journal_error = None
        self.serving = None  # the socket and write group the running daemon serves with: set by api.serve
        self.budget = budget_mod.Budget(root)
        self.split = {}          # this tick's budget split: the request for each budget key, {} when not managed
        self.group_prior = {}    # budget key -> the reading taken at claim: the prior its release returns to
        self._notes = {}         # standing condition -> the reason last journaled (journaled once per change)
        self._untaken = {}       # managed key -> why it is not taken, journaled once per change
        self._untaken_tick = {}
        self._reloaded = False   # the config changed since the budget confs were last read
        self._group_retried = False  # this tick's group release retry has run (_release_unrunnable)
        self._frozen = set()     # budget keys whose release failed: the group is frozen until they release
        self._held = {}          # budget key -> (release reason, message): an increase a release withheld, retried
        self._absent_now = set()  # budget keys their plugin reports absent, probed once per tick (_probe_absent)
        self._handed_back = False  # a trip released the group; cleared when the group is claimed again
        self._table_read = {}  # plugin name -> when its actuator table was last re-read
        self._streak = {}  # plugin name -> faults in a row, reset by a clean tick
        self._retry_at = {}  # plugin name -> clock time of its next retry after a fault
        self._journal_aged = None  # the clock time of the last look at the rotated journal's age
        self._faulted_now = set()  # plugins that faulted during this tick
        self._wait = {}  # slot (a key for its write, (key, "release") for its release) -> (target, waits in a row, retry time)
        self._last_read = {}  # budget key -> its last reading, for a key whose plugin is off and cannot be read now
        self._seen_max = {}  # budget key -> the highest limit its actuator listed while the core saw it: the most an unread key can hold
        self._store_read = False  # store mode: the entry's text has been read once in this run (a signature succeeded)
        self._failure = None  # the state after a check: None (good), "check", "read", "signature" or "absent" (see _reload)
        self._bad_sig = _UNSET  # the signature of a text that failed its check: not read again until it moves
        self.unsaved = set()  # keys set or cleared while the entry is check-failed or read-failed: in memory only
        self._held_infeasible = None  # a held group's overrun the claimed keys cannot lower away: the reason, else None
        self._vault_stat = None  # store mode: the vault data file's stat at the last completed check; None after a read-fail
        self._vault_checked = None  # store mode: the clock time of the last completed check; None after a read-fail, so the
        # next tick is due and reads again (the check is not recorded until the read it depends on has completed)
        self._loaded = None  # the config of the last good load: a load equal to it is taken back without _apply (_good)
        self._vault_stat_error = None  # store mode: why the vault data file cannot be stat'ed, while it cannot
        if self.store is not None:
            self._import_once(self.config_path)
        self._reload()

    # ----- journal and plugin plumbing -------------------------------------

    def _journal(self, event, **fields):
        """Append one line. A failure is kept as journal_error and printed; it never interrupts the caller. A failed
        rotation is kept the same way, and the append is still tried."""
        line = {"ts": round(time.time(), 3), "event": event, **fields}
        log.log(logging.DEBUG if event in FREQUENT_EVENTS else logging.INFO, "journal event=%s key=%.80r name=%.80r source=%s",
                event, fields.get("key"), fields.get("name"), fields.get("source"))
        try:
            path = self.cfg["journal"]
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
            error = self._rotate_journal(path)
            with open(path, "a") as handle:
                handle.write(json.dumps(line, sort_keys=True) + "\n")
            self.journal_error = error
            if error is not None:
                print(f"boardctl: journal {error}", file=sys.stderr)
        except Exception as exc:
            log.debug("journal write failed error=%s", type(exc).__name__)
            self.journal_error = f"{type(exc).__name__}: {exc}"
            print(f"boardctl: journal write failed: {self.journal_error}", file=sys.stderr)

    def _rotate_journal(self, path):
        """At journal_max_bytes the journal becomes path.1, replacing an older one, so at most two files exist. Returns
        the failure as text, or None when no rotation was needed or it worked."""
        try:
            if os.path.exists(path) and os.path.getsize(path) >= self.cfg["journal_max_bytes"]:
                os.replace(path, path + ".1")
            return None
        except OSError as exc:
            return f"rotation failed: {type(exc).__name__}: {exc}"

    def _age_journal(self):
        """Once an hour: delete path.1 when nothing was written to it for JOURNAL_KEEP_S. A failure is tried again."""
        now = self.clock()
        if self._journal_aged is not None and now - self._journal_aged < JOURNAL_AGE_CHECK_S:
            return
        self._journal_aged = now
        old = self.cfg["journal"] + ".1"
        try:
            if time.time() - os.path.getmtime(old) > JOURNAL_KEEP_S:
                os.remove(old)
                log.info("rotated journal deleted by age path=%s", old)
        except OSError as exc:
            log.debug("rotated journal not aged path=%s error=%s", old, type(exc).__name__)

    @staticmethod
    def _journal_lines(path):
        """The complete lines at the end of a journal file, oldest first: at most JOURNAL_TAIL_BYTES are read, and the first
        line of a cut read, possibly partial, is dropped. A missing file has no lines; any other OSError raises."""
        try:
            with open(path, "rb") as handle:
                start = max(0, handle.seek(0, os.SEEK_END) - JOURNAL_TAIL_BYTES)
                handle.seek(start)
                data = handle.read()
        except FileNotFoundError:
            log.debug("no journal file path=%s", path)
            return []
        lines = data.split(b"\n")
        if lines[-1] == b"":
            lines.pop()  # the newline that ends the last line
        return lines[1:] if start > 0 else lines

    def journal_tail(self, n):
        """The newest n journal entries, oldest first: the current file, then path.1 when the current file holds fewer than
        n. A line that is not a JSON object is not returned and is counted in skipped. Read without the lock: the
        journal is append-only and only this process writes it."""
        path = self.cfg["journal"]
        newest, skipped = [], 0
        for part in (path, path + ".1"):
            for raw in reversed(self._journal_lines(part)):
                if len(newest) >= n:
                    break
                try:
                    entry = json.loads(raw)
                except ValueError:
                    log.debug("journal line is not JSON, skipped")
                    skipped += 1
                    continue
                if isinstance(entry, dict):
                    newest.append(entry)
                else:
                    skipped += 1
            if len(newest) >= n:
                break
        return {"entries": newest[::-1], "skipped": skipped}

    def _note(self, tag, reason):
        """Journal a standing condition once per change: the same reason again is silent, None clears it."""
        if reason is None:
            self._notes.pop(tag, None)
        elif self._notes.get(tag) != reason:
            self._notes[tag] = reason
            self._journal("config", reason=reason, source="budget")

    def _refuse(self, msg, source, **where):
        self._journal("refused", reason=msg, source=source, **where)
        return Refused(f"refused: {msg}")

    @staticmethod
    def _backoff(streak):
        """Seconds before the retry after the streak-th fault in a row: 5 s, doubled per fault, at most 300 s."""
        return min(5.0 * 2 ** (streak - 1), 300.0)

    def _wait_state(self, slot, value):
        """The wait on slot for this target; a wait set for another target ends at once."""
        wait = self._wait.get(slot)
        if wait is not None and wait[0] != value:
            del self._wait[slot]
            return None
        return wait

    def _wait_more(self, slot, value, wait):
        streak = 1 if wait is None else wait[1] + 1
        self._wait[slot] = (value, streak, self.clock() + self._backoff(streak))

    def _clear_waits(self, key=None, name=None):
        """End the waits of one key, or of every key of one plugin: a new claim starts clean."""
        for slot in list(self._wait):
            k = slot[0] if isinstance(slot, tuple) else slot
            if k == key or (name is not None and _split(k)[0] == name):
                del self._wait[slot]

    def _fault(self, name, exc):
        self.errors[name] = f"{type(exc).__name__}: {exc}"
        self._faulted_now.add(name)
        if self.state.get(name) != "faulted":  # one fault per outage: further failed calls while faulted add no backoff
            streak = self._streak.get(name, 0) + 1
            self._streak[name] = streak
            self._retry_at[name] = self.clock() + self._backoff(streak)
            self.state[name] = "faulted"
            log.warning("plugin faulted name=%s error=%s", name, type(exc).__name__)
            self._journal("plugin", name=name, new="faulted", reason=self.errors[name], source="core")

    def _run(self, name, fn):
        """Run one plugin call; any exception faults that plugin and returns _FAIL."""
        try:
            return fn()
        except Exception as exc:
            log.debug("plugin call failed plugin=%s error=%s", name, type(exc).__name__)
            self._fault(name, exc)
            return _FAIL

    def _retry_faulted(self):
        """A plugin faulted by an exception is set back to running once its backoff has passed, with its table
        re-read. A plugin that is off (by config or plugin_enable) is never retried: only a faulted one is."""
        now = self.clock()
        for name in sorted(self.plugins):
            at = self._retry_at.get(name)
            if self.state.get(name) != "faulted" or at is None or now < at:
                continue
            self.errors.pop(name, None)
            self.state[name] = "running"
            self._journal("plugin", name=name, new="running", reason="retry after fault", source="core")
            self._load_acts(name)  # a fault here faults the plugin again, with the longer backoff

    def _settle_streaks(self):
        """A clean tick, with no fault from a running plugin, resets its backoff."""
        for name in self.plugins:
            if self.state.get(name) == "running" and name not in self._faulted_now:
                self._streak.pop(name, None)
                self._retry_at.pop(name, None)

    def _retry_in(self, name, state):
        if state != "faulted" or name not in self._retry_at:
            return None
        return round(max(0.0, self._retry_at[name] - self.clock()), 1)

    def _refresh_tables(self):
        """A running plugin whose table lacks a key the config manages is re-read at most once every TABLE_RETRY_S
        seconds, so hardware that appears after start is picked up with no edit to the config. A plugin that owns a
        budget key is re-read every tick, since a card leaving the chassis removes its actuator. A plugin with no
        managed key missing, such as a read-only one with an empty table, is never re-read."""
        manage = set(self.cfg["manage"])
        now = self.clock()
        for name in sorted(self.plugins):
            if self.state.get(name) != "running":
                continue
            table = self.acts.get(name, {})
            missing = [k for k in manage if _split(k)[0] == name and _split(k)[1] not in table]
            budget = any(k in GROUP and _split(k)[0] == name for k in manage)  # a budget plugin's table is read every tick: a card
            last = self._table_read.get(name)                                   # leaving or returning is seen on that tick
            if not missing and not budget:
                continue
            if not budget and last is not None and now - last < TABLE_RETRY_S:
                continue
            self._table_read[name] = now
            before = set(table)
            if self._load_acts(name):  # the fresh table is used as read, bounds included
                if set(self.acts[name]) != before:
                    self._journal("plugin", name=name, new=sorted(self.acts[name]), reason="actuator table changed",
                                  source="core")

    def _run_wait(self, name, fn, tag):
        """Run a plugin write or release. OwnerActive (a remote or owner not reachable now) is journaled once per change
        and returns _WAIT, never a fault; any other exception faults the plugin as _run does."""
        try:
            out = fn()
        except plugin_mod.OwnerActive as exc:
            log.debug("plugin call waits for an owner plugin=%s", name)
            self._note(tag, str(exc))
            return _WAIT
        except Exception as exc:
            log.debug("plugin call failed plugin=%s error=%s", name, type(exc).__name__)
            self._fault(name, exc)
            return _FAIL
        self._note(tag, None)
        return out

    def _claim_one(self, name, aid):
        """Claim one key. An owner that is still active is not a fault: the claim waits and is retried next tick."""
        try:
            self.plugins[name].claim(aid)
        except plugin_mod.OwnerActive as exc:
            log.debug("claim waits for an owner key=%s/%s", name, aid)
            self._note(f"owner {name}/{aid}", str(exc))
            return False
        except Exception as exc:
            log.debug("claim failed key=%s/%s error=%s", name, aid, type(exc).__name__)
            self._fault(name, exc)
            return False
        self._note(f"owner {name}/{aid}", None)
        return True

    def _prior_of(self, key, reading):
        """The prior a release restores: the plugin's own when it keeps one, else the reading taken at claim."""
        name, aid = _split(key)
        prior = self._run(name, lambda: self.plugins[name].prior(aid))
        return reading if prior is _FAIL or prior is None else prior

    def _budget_status(self):
        """The budget guard's state, its reason and the current split, for status and the CLI."""
        off = sorted({_split(k)[0] for k in GROUP if self.state.get(_split(k)[0]) != "running"})
        refused = self._notes.get("claim")  # a claim refusal is the reason, ahead of any split note
        owners = {f"owner {key}" for key in GROUP}  # only the budget keys' own claim notes, never another plugin's key
        waiting = [refused] if refused else [v for tag, v in self._notes.items() if tag == "split" or tag in owners]
        absent = self._absent()
        unlisted = self._unlisted(absent)
        if self._frozen:
            state, reason = "frozen", f"a budget release failed; retrying {', '.join(sorted(self._frozen))}"
        elif self._held and self._held_infeasible:  # the claimed keys cannot lower the held group to the budget in force
            state, reason = "infeasible", self._held_infeasible
        elif self._held:  # a release in progress, not frozen, reads as such, whatever the manage says
            state, reason = "release held", "; ".join(msg for _, msg in self._held.values()) + "; retried each tick"
        elif not self._group_on():
            state, reason = "inactive", "manage does not list all four budget keys"
        elif set(CPU_KEYS) <= absent:
            state, reason = "inactive", "both cpu-power keys are absent: the budget guard does nothing"
        elif self.budget.infeasible:
            state, reason = "infeasible", self._notes.get("split", "no split reaches the budget")
        elif unlisted:  # an unlisted key is named whether or not keys are claimed; a claimed group is not inactive
            state = "waiting" if any(k in self.claims for k in GROUP) else "inactive"
            reason = self._notes.get("split") or f"waiting: {unlisted[0]} has no actuator and is not reported absent"  # and any split refusal
        elif all(k in self.claims for k in GROUP if k not in absent):
            if absent:
                state, reason = "active", f"all present budget keys claimed; absent: {', '.join(sorted(absent))}"
            else:
                state, reason = "enforcing", "all four keys claimed"
        elif self._handed_back:
            state, reason = "handed back", "a missing input of a budget key handed the group back; claimed again when it returns"
        elif off:
            state, reason = "inactive", f"plugins not running: {', '.join(off)}"
        else:
            state, reason = "inactive", waiting[0] if waiting else "budget group not claimed yet"
        return {"state": state, "reason": reason, "split": dict(self.split)}

    # ----- config -----------------------------------------------------------

    def _reload(self):
        """The entry-read state machine, one table for store mode and file mode. "Loaded" means the text whose config is in
        force (self.sig). A check runs when the entry or file is due, as before.

        State after a check:
        | State | How it is reached | config_error | set / clear |
        |---|---|---|---|
        | Good | signature ok, read ok, config.check ok: the config is applied | None | saved, as now |
        | Check-fail | text read, config.check (or JSON) fails | the error | store: not saved, in memory only; file: unchanged |
        | Read-fail | signature ok, then store.read raises (both read the entry text, so this is a failure between the two calls, such as the lock taken in between; a lock wait at the start of a check is a Signature-fail) (or, file mode, config.load raises with an OSError cause) | the error | store: not saved, in memory only; file: unchanged |
        | Signature-fail | store.signature raises (vault unreadable); from Check-fail or Read-fail the state stays that one (only the error changes, and the text is read again at the next good signature) | the error | refused while the entry has never been read in this run (as now); once the entry has been read, a set or clear made while the signature cannot be read is not saved (the Check-fail and Read-fail rule: in memory only, written nowhere) |
        | Absent | no entry (store) after a config was applied | "the entry is absent" | saved: writes the config in force plus the change (operator poll 1796069449111, as now). Changes unsaved when the entry was deleted stay in force and unsaved; the next saved set or clear writes them with its own change, and unsaved empties |

        Transitions (each a rule; each tested):
        1. A text that failed its check is not read again while its signature (or file stat) stays the same; a read-fail is
           retried at the next tick (rule 9: its check is left unrecorded).
        2. Any check that reaches Good, Absent, or the loaded text again is a load of what is there now: re-read it, and
           re-apply it only when it differs from the config of the last good load (kept as self._loaded), so a load equal to it
           takes the config back without re-deciding plugin switches, errors or waits. Journal nothing new
           when the config is unchanged, and set config_error from that load. Absent after a failure reports "absent" again.
        3. A good load (and config_put, and our own _commit) makes the in-memory state exactly the entry's: every override,
           every target, and the unsaved set below.
        4. Not saved (store mode; Check-fail, Read-fail; file mode is unchanged): a set or clear goes through the same document path a saved one does: build the
           document with the change from the config in force, run config.check on it (a value a saved set would refuse is
           refused the same way), make it the config in force (doc and cfg, targets and overrides alike), write nothing to the
           store, and add the key to an unsaved set. A clear of a key the entry does not hold changes nothing, in every
           state, and is not listed. The reply, journal and CLI carry the not-saved reason as now. So a clear
           of a non-budget key held in targets stops driving it at once, through tick(). A set or clear first compares the
           entry's signature with the loaded one (whatever the last load found, except in Check-fail and Read-fail, where
           nothing is written): a changed entry is loaded as a check, and the change follows the state that load reaches.
        5. status carries unsaved (sorted keys) while it is non-empty, and cli status prints an unsaved: line, as it prints
           waits:.
        6. Our own write (_commit, config_put) is a good load of the written text: it ends any failure and empties unsaved.
        7. The journal row "kept previous config" is written once per distinct error, in both modes.
        8. File mode: set and clear are unchanged from before the entry was stored: an in-memory override with no
           not-saved reason, nothing staged into cfg, and no write.
        9. A read that fails leaves its check unrecorded (_vault_checked, _vault_stat), so the next tick reads again.
        """
        if self.store is not None:
            return self._reload_vault()
        try:
            st = os.stat(self.config_path)
            sig = (st.st_mtime_ns, st.st_size, st.st_ino)
        except OSError as err:
            log.debug("config file not found error=%s", type(err).__name__)
            sig = None
        if sig == self.sig and self._failure is None:  # the loaded text, nothing failed: nothing to load
            return
        if sig == self._bad_sig:  # rule 1: the text that failed its check is unchanged, not read again
            return
        if self.sig is _UNSET and sig is None:  # no config file at boot is a failed first read too: the boot fallback
            self.sig = sig
            self._boot_fallback()
            return
        try:
            new = config.load(self.config_path)
        except config.ConfigError as exc:
            log.debug("config file not loaded, last good config kept")
            if isinstance(exc.__cause__, OSError):  # read-fail: retried at the next tick
                self._fail("read", exc, _UNSET, "reload")
            else:  # check-fail: a file that was read and fails its check is not read again until its stat moves
                self._fail("check", exc, sig, "reload")
            return
        self._good(sig, new, copy.deepcopy(new))

    def _fail(self, kind, exc, bad_sig, source):
        """A failed check or read (states Check-fail and Read-fail, or Signature-fail): the config in force is kept (the
        boot fallback until one is applied), and the failure is journaled once per distinct error (rule 7)."""
        self._boot_fallback()
        if self.config_error != str(exc):
            log.warning("config refused, the one in force is kept kind=%s error=%s", kind, type(exc).__name__)
            self._journal("config", reason=f"kept previous config: {exc}", source=source)
        self.config_error = str(exc)
        if kind == "signature" and self._failure in ("check", "read"):
            kind = self._failure  # an unreadable vault says nothing new about the entry: its bad state stands, so a set stays
            # in memory; the text is read again at the next good signature (bad_sig is unset), which restores its own error
        self._failure, self._bad_sig = kind, bad_sig

    def _good(self, sig, cfg, doc):
        """A good load (rule 3): the text is the config in force, and the in-memory overrides, targets and unsaved set are
        the entry's own. doc is the entry as stored (store mode) or the checked config (file mode).

        The config of the last good load is kept (self._loaded). A load equal to it takes the config back (doc, cfg,
        overrides, unsaved cleared) without _apply, so the runtime state a plugin switch, an error or a wait sets survives
        it: a return to the loaded text after an unsaved change drops that change and nothing else. Any other load applies."""
        same = self._applied and cfg == self._loaded
        self.sig, self.doc, self._loaded = sig, doc, cfg
        self._failure, self._bad_sig, self.config_error = None, _UNSET, None
        self.unsaved = set()
        if same:
            self.cfg = cfg  # _reloaded only forces the rtx-power confs to be reparsed (budget._read); no set, clear or take-back changes them
        else:
            self._apply(cfg)
        if self.store is not None:
            newest = versions.newest_sig(os.path.join(self.root, versions.DIR))
            if newest is None:
                self._record_version(doc, sig, "found at start", False)
            else:
                self._record_version(doc, sig, "outside the daemon", True)
            self._adopt_overrides(cfg)

    def _reload_vault(self, force=False):
        """Store mode: the config is the vault entry. The entry is decrypted (signature) only when the vault data file's
        stat moved, or vault_check_s passed since the last full check, or the store names no data file. A change is
        read and checked, and the state table on _reload says what each outcome is. force skips the stat and the clock
        gate: the entry is checked now (a write about to stage over it)."""
        now = self.clock()
        path = self.store.data_path()
        if path is not None:
            try:
                stat_sig = _stat_sig(path)
            except OSError as exc:  # keeps the last good config; journaled once per change, retried next tick
                log.debug("vault data file has no stat, last good config kept error=%s", type(exc).__name__)
                self._boot_fallback()
                reason = f"cannot stat the vault data file {path}: {exc.strerror}"
                if self._vault_stat_error != reason:
                    self._vault_stat_error = reason
                    self._journal("config", reason=f"kept previous config: {reason}", source="vault")
                self.config_error = reason
                return
            if self._vault_stat_error is not None:
                if self.config_error == self._vault_stat_error:
                    self.config_error = None
                self._vault_stat_error = None
            due = force or stat_sig != self._vault_stat or self._vault_full_check_due(now)
        else:  # no data file to stat: the entry is checked on the first tick and then once per vault_check_s
            due = force or self._vault_full_check_due(now)
        if not due:
            return
        try:
            sig = self.store.signature()
        except config.ConfigError as exc:  # Signature-fail: an unreadable vault is not a bad entry, nothing is known of it
            log.debug("vault signature failed, last good config kept")
            self._fail("signature", exc, _UNSET, "vault")
            return
        self._store_read = True  # the signature is a digest of the entry's text: the vault is readable from here on
        self._vault_checked = now
        if path is not None:
            self._vault_stat = stat_sig  # recorded only once the entry was checked, so a failed check retries
        if sig == self.sig and self._failure is None:  # the loaded text, nothing failed: nothing to load
            return
        if sig == self._bad_sig:  # rule 1: the text that failed its check is unchanged, not read again
            return
        try:
            doc = self.store.read()
        except config.ConfigError as exc:
            log.debug("vault entry not read, last good config kept")
            if isinstance(exc.__cause__, ValueError):  # Check-fail: the entry text is not JSON, so it is not read again
                self._fail("check", exc, sig, "vault")
            else:  # Read-fail: a failure after a good signature is no verdict on the entry; retried at the next tick
                self._fail("read", exc, _UNSET, "vault")
                self._vault_checked, self._vault_stat = None, None  # the read did not complete: the next tick checks again
            return
        if doc is None:  # Absent: a config applied stays in force, and the absence is reported
            self.sig, self._failure, self._bad_sig = sig, None, _UNSET
            if not self._applied:
                self._boot_fallback()
                return
            reason = f"the {config.VAULT_ENTRY} vault entry is absent"
            if self.config_error != reason:
                self._journal("config", reason=f"kept previous config: {reason}", source="vault")
            self.config_error = reason
            self._failure = "absent"
            return
        try:
            new = config.check(doc)
        except config.ConfigError as exc:  # Check-fail: the text read fails its check, not read again until the signature moves
            log.debug("vault entry fails its check, last good config kept")
            self._fail("check", exc, sig, "vault")
            return
        self._good(sig, new, doc)

    def _client(self, reason):
        """The journal field for a client's reason (T8): none when there is no reason, so the entry stays byte-equal to today's."""
        return {} if reason is None else {"client_reason": reason}

    def _drop_transient(self, key, reason, source, **extra):
        """Drop a transient override and its mark, journaled as a clear (T4, T5, T6). A key that is not transient is left alone."""
        if key not in self.transient:
            return
        self.transient.discard(key)
        self.overrides.pop(key, None)
        self._journal("clear", key=key, reason=reason, source=source, **extra)
        self._release_unasked(key)

    def _release_unasked(self, key):
        """A claimed key left with no request by a clear is released now, by the rule tick() applies: a firmware key goes back
        to the firmware, any other key with no floor to fall back to is released. Without this the claim stood with nothing
        to write until the next tick (fuzz invariant I7, seen at 80a26d6 seed 655)."""
        if key not in self.claims or key in GROUP or key in self.overrides or key in self.cfg["targets"] or key in self.holds:
            return
        act = self._act(key)
        if act is not None and act.untargeted == "firmware" and act.safe == "full" and self._unsafe(key, self.readings):
            return  # a trip or a missing input: the tick holds it at max, so it is not released here (F5)
        if act is not None and act.untargeted == "firmware":
            self._release(key, "no target: firmware", force=True)
        elif self.floors.get(key) is None:
            self._release(key, "no target and no floor")

    def _adopt_overrides(self, cfg):
        """In store mode a good load makes the in-memory overrides exactly what the entry holds, for every key: a budget
        key's override is the entry's overrides map, and any other key has no override, so _request takes its value from
        the entry's targets. An in-memory set of a non-budget key made while the entry was bad is dropped here. A transient
        override (T5) is not the entry's and is kept: _apply drops it when its key leaves manage."""
        for key in list(self.overrides):
            if key not in self.transient:
                del self.overrides[key]
        for key in GROUP:
            if key in cfg["overrides"]:
                self.overrides[key] = (cfg["overrides"][key], "vault")

    def _import_once(self, path):
        """Entry absent and the config file present: import the file into the entry once, journal it and rename it."""
        if not os.path.exists(path):
            return
        try:
            if self.store.read() is not None:
                return
            with open(path) as handle:
                raw = json.load(handle)
            cfg = config.check(raw)
            self.store.write(raw)
        except (OSError, ValueError, config.ConfigError) as exc:
            log.debug("config file not imported error=%s", type(exc).__name__)
            # left as it is, and journaled so the failure is visible; the file is not renamed, so the next start retries
            self._journal("config", reason=f"not imported from {path}: {exc}", source="import")
            return
        self.cfg, self.doc = cfg, raw
        stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime())
        try:
            os.rename(path, f"{path}.imported-{stamp}")
            note = f"renamed to {path}.imported-{stamp}"
        except OSError as exc:
            log.debug("imported config file not renamed error=%s", type(exc).__name__)
            note = f"rename failed: {exc.strerror}"
        self._journal("config", reason=f"imported {path} into the {config.VAULT_ENTRY} vault entry; {note}",
                      source="import")

    def _staged(self, key, value):
        """The entry document with one change: a budget key in overrides, any other in targets; value None clears it."""
        bucket = "overrides" if key in GROUP else "targets"
        table = dict(self.doc.get(bucket, {}))
        if value is None:
            table.pop(key, None)
        else:
            table[key] = value
        return dict(self.doc, **{bucket: table})

    def _persist(self, key, value, source, unconfirmed=False):
        """Store an accepted set (value) or a clear (None) in the vault entry. In a check-fail or read-fail state, or when
        the entry's signature could not be read to confirm it is unchanged (unconfirmed), the change is not saved: it is
        made the config in force in memory only (state table on _reload). Returns None when the change is stored (or
        nothing is stored in file mode), else the reason it is not."""
        if self.store is not None and not self._store_read:
            raise self._refuse(f"the {config.VAULT_ENTRY} vault entry has not been read yet (the vault is unreadable): "
                               "nothing is written over it", source, key=key)
        if self.store is None:
            return None  # file mode: set and clear are unchanged
        bucket = "overrides" if key in GROUP else "targets"
        table = dict(self.doc.get(bucket, {}))
        if value is None and key not in table:
            return None  # a clear of a key the entry does not hold changes nothing, saved or not
        if unconfirmed or self._failure in ("check", "read"):
            return self._unsaved_change(key, self._staged(key, value), source)
        doc = self._staged(key, value)
        self._commit(doc, key=key)
        if value is None:
            self._journal("clear", key=key, reason=f"removed from {bucket} in the vault entry", source="vault")
        else:
            self._journal("set", key=key, new=value, reason=f"stored in {bucket} of the vault entry", source="vault")
        return None

    def _staged_plugin(self, name, on):
        """The entry document with one plugin switch: plugins.<name>.enabled set, the entry's other fields kept."""
        plugins = dict(self.doc.get("plugins", {}))
        plugins[name] = {**plugins.get(name, {}), "enabled": on}
        return dict(self.doc, plugins=plugins)

    def _persist_plugin(self, name, on, source, unconfirmed=False):
        """_persist for a plugin switch: the same refusal, file-mode and not-saved paths, and the same commit, with the
        switch written to plugins.<name>.enabled. Returns None when stored (or in file mode), else the not-saved reason."""
        key = f"plugins.{name}"
        if self.store is not None and not self._store_read:
            raise self._refuse(f"the {config.VAULT_ENTRY} vault entry has not been read yet (the vault is unreadable): "
                               "nothing is written over it", source, key=key)
        if self.store is None:
            return None
        if unconfirmed or self._failure in ("check", "read"):
            return self._unsaved_change(key, self._staged_plugin(name, on), source)
        self._commit(self._staged_plugin(name, on), name=name)
        self._journal("plugin", name=name, new=on, reason="stored in plugins of the vault entry", source="vault")
        return None

    def _entry_in_force(self, key, source):
        """Load a changed vault entry before a set or clear runs any check: every check runs against the entry in force,
        and a load that fails refuses the change. Nothing is written here. Returns True when the entry's signature could
        not be read: the change cannot be confirmed to leave an edit alone, so it takes the not-saved path (_persist).
        Checked once the entry has been read in this run, whatever the last load found, except in a check-fail or read-fail
        state: a set or clear there is never written (_persist), so there is no unread edit for it to overwrite."""
        if self.store is None or not self._store_read or self._failure in ("check", "read"):
            return False
        if self.sig is _UNSET:  # our own write stands but its signature could not be read: nothing to compare until a check reads it
            return True
        return self._take_changed_entry(key, source)

    def _take_changed_entry(self, key, source):
        """A set or clear that would stage over an entry it has not read: when the vault signature moved, the entry is
        loaded now through the reload path, forced past the stat and clock gates, and the change then follows the state
        that load reached (state table on _reload): saved after a good or absent load, in memory only after a check-fail
        or read-fail. A signature that cannot be read is a Signature-fail and so is a vault data file that cannot be
        stat'd: nothing says the entry is unchanged, so this returns True and the change is kept in memory only."""
        try:
            sig = self.store.signature()
        except config.ConfigError as exc:
            log.debug("vault signature failed before a change")
            self._fail("signature", exc, _UNSET, "vault")
            return True
        if sig == self.sig or sig is None:  # unchanged, or no entry: there is no unread edit to overwrite
            return False
        self._reload_vault(force=True)
        return self._failure == "signature" or (self._failure is None and self.sig != sig)  # the entry was not loaded

    def _unsaved_change(self, key, doc, source):
        """Not saved (rule 4): the change goes through the document path a saved one takes, is checked, becomes the config in
        force, and is written nowhere. The key joins unsaved until a good load or write ends that. key labels the change: a
        budget key, or plugins.<name> for a plugin switch; doc is the whole entry document with the change."""
        try:
            cfg = config.check(doc)
        except config.ConfigError as exc:
            raise self._refuse(f"{key} refused: {exc}", source, key=key)
        error, state = self.config_error, self._failure
        self.doc, self.cfg = doc, cfg  # the change alone: plugin states and claims are not re-decided, and no budget conf is reread
        self.unsaved.add(key)
        where = f"the {config.VAULT_ENTRY} vault entry"  # store mode only: _persist returns before here in file mode
        word = "unreadable" if state in ("read", "signature") else "invalid"  # the state names what the last read found; config_error is
        # the latest error, which after a signature failure is the vault's, not the entry's
        return f"not saved: {where} last read as {word} (now: {error}); in memory only until a good entry loads"

    def _commit(self, doc, version_source="daemon", **where):
        """Check a whole entry document and write it. The config is taken only once the store wrote it: a refused
        write raises Refused and changes nothing. The written document is kept as a config version (§6)."""
        try:
            cfg = config.check(doc)
            self.store.write(doc)
        except Exception as exc:
            raise self._refuse(f"not stored in the {config.VAULT_ENTRY} vault entry: {exc}", "vault", **where)
        self.doc, self.cfg = doc, cfg
        self._loaded = cfg  # our own write is a good load of the written text
        self._failure, self._bad_sig, self.config_error = None, _UNSET, None  # our own write is a good load (rule 6)
        self.unsaved = set()
        self._store_read = True  # the signature was just read and the entry written: the vault is readable
        self._vault_checked, self._vault_stat = self.clock(), self._own_stat()  # our own write is not a re-read
        try:
            self.sig = self.store.signature()
        except Exception as exc:  # the write stands; its signature is unknown, so the next due check reads the entry again
            log.debug("vault signature failed after a write error=%s", type(exc).__name__)
            self.sig = _UNSET
            self._fail("signature", exc, _UNSET, "vault")
            self._vault_checked, self._vault_stat = None, None
        self._record_version(doc, self.sig, version_source, False)
        return cfg

    def _record_version(self, doc, sig, source, outside):
        """Keep doc as a config version (§6 V8, V10). A document that names a secret is never kept. A failed write is
        journaled once and never fails the config write, which already stands."""
        if self.store is None or not isinstance(sig, str) or config.secret_names(doc):
            return
        try:
            versions.record(os.path.join(self.root, versions.DIR), doc, sig, source, outside, time.time())
        except OSError as exc:
            log.debug("config version not saved error=%s", type(exc).__name__)
            self._versions_error = f"config version not saved: {exc.strerror}"
            self._note("versions", self._versions_error)
        else:
            self._versions_error = None
            self._note("versions", None)

    def _vault_full_check_due(self, now):
        """The first full check after start, then one each vault_check_s."""
        return self._vault_checked is None or now - self._vault_checked >= self.cfg["vault_check_s"]

    def _own_stat(self):
        path = self.store.data_path()
        if path is None:
            return None
        try:
            return _stat_sig(path)
        except OSError as err:
            log.debug("vault data file has no stat, checked again next tick error=%s", type(err).__name__)
            return None  # no stat recorded: the next tick checks the entry once, and finds it unchanged

    def config_put(self, doc, expect, source):
        """The whole-entry write a CLI sends while the daemon runs. Refused unless the entry still has the signature the
        client read it at, so a stale edit never overwrites a newer entry."""
        with self.lock:
            if self.store is None:
                raise self._refuse("the daemon reads a config file, not the vault entry: nothing to write", source)
            if isinstance(expect, list):  # JSON gives a list; the store's signature is a tuple
                expect = tuple(expect)
            if self.store.signature() != expect:
                raise self._refuse("the config entry changed since it was read; nothing was written, read it again", source)
            try:
                config.check(doc)
            except Exception as err:
                log.debug("stored config fails its check error=%s", type(err).__name__)
                bad = []  # a core fault keeps today's refusal text, which _commit raises below (R2)
            else:
                bad = config.blocking(self.doc, doc, config.sections(self.cfg["plugins_dir"])[0])
            if bad:
                raise self._refuse(f"the config has {len(bad)} new fault(s): {bad[0]['message']}", source)
            cfg = self._commit(doc, version_source=source)
            self._apply(cfg)
            self._adopt_overrides(cfg)
            self._journal("config", reason=f"entry written by {source}", source=source)

    def _last_good_path(self):
        return os.path.join(self.root, LAST_GOOD)

    def _read_last_good(self):
        """The last good config on disk, checked again; None when absent, unreadable or invalid."""
        path = self._last_good_path()
        try:
            with open(path) as handle:
                return config.check(json.load(handle))
        except (OSError, ValueError, config.ConfigError) as err:
            log.debug("no last good config error=%s", type(err).__name__)
            return None

    def _save_last_good(self, cfg):
        """Write the applied config atomically, mode 0600, only when it differs from the file. A failure is journaled."""
        path = self._last_good_path()
        text = json.dumps(cfg, sort_keys=True, indent=1) + "\n"
        try:
            try:
                with open(path) as handle:
                    if handle.read() == text:
                        return
            except OSError as err:
                log.debug("no saved last good config to compare error=%s", type(err).__name__)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = path + ".tmp"
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w") as handle:
                handle.write(text)
            os.replace(tmp, path)
            self._note("last-good", None)
        except OSError as exc:
            log.debug("last good config not saved error=%s", type(exc).__name__)
            self._note("last-good", f"last good config not saved: {exc.strerror}")

    def _boot_fallback(self):
        """The first config read failed or found no config, and nothing is applied yet: start from the last good config on disk, else the
        budget defaults, so the budget guard is not off. Once; a good read later replaces it as any change does."""
        if self._applied:
            return
        cfg = self._read_last_good()
        source = "last good config"
        if cfg is None:
            cfg, source = budget_defaults(), "budget defaults"
        self._apply(cfg, persist=False)
        self.doc = copy.deepcopy(cfg)  # the config in force is the base a persisted set or clear writes from
        if self.store is not None:
            self._adopt_overrides(cfg)  # and what the budget enforces, as a good load does
        self._journal("config", reason=f"boot: started from the {source}", source="boot")

    def _apply(self, new, persist=True):
        changed = new != self.cfg  # a good load equal to the config in force journals nothing new
        self.cfg = new
        self._applied = True
        self.config_error = None
        self._reloaded = True
        if new["plugins_dir"] != self._discovered:
            self._release_all("plugins_dir changed", force=True)  # an operator reload: every release tried once, none waits
            self._discovered = new["plugins_dir"]
            self.plugins, self.skipped = plugin_mod.discover(self._discovered)
            self.acts, self.state, self.errors = {}, {}, {}
            self._wait = {}
        for name in self.plugins:  # each applied config change decides every switch again
            self.errors.pop(name, None)
            self.state[name] = "off"
            if not self._load_acts(name):
                continue
            on = self._run(name, lambda: self.plugins[name].enabled(new))
            if on is _FAIL:
                continue
            self.state[name] = "running" if on else "off"
        for name in self.plugins:
            if self.state.get(name) == "off":
                self._clear_waits(name=name)  # a plugin that is off holds no wait
        for key in sorted(self.transient):  # T5: a transient override ends when its key leaves manage; T6 ends it at the key's release
            if key not in self._managed():
                self._drop_transient(key, "key left manage", "reload")
        if self._group_on() and set(GROUP) & set(new["targets"]):
            self._journal("config", reason="budget targets ignored: the budget split is the request", source="reload")
        if changed:
            self._journal("config", reason="applied", source="reload")
        if persist:
            self._save_last_good(new)

    def _load_acts(self, name):
        """(Re)read a plugin's actuator table. A failure faults the plugin and keeps any older table."""
        acts = self._run(name, lambda: {a.id: a for a in self.plugins[name].actuators()})
        if acts is _FAIL:
            return False
        self.acts[name] = acts
        for aid, act in acts.items():
            if f"{name}/{aid}" in GROUP:
                self._seen_max[f"{name}/{aid}"] = act.max
        return True

    def _act(self, key):
        name, aid = _split(key)
        return self.acts.get(name, {}).get(aid)

    def _absent(self):
        """The budget keys this tick's probe found absent (_probe_absent): a card out of the chassis."""
        return self._absent_now

    def _probe_absent(self):
        """The budget keys their running plugin reports absent (its absent(), probed once a tick). A plugin whose absent()
        raises reports nothing absent, journaled once per change (AB4)."""
        out = set()
        for name in sorted({_split(k)[0] for k in GROUP} & set(self.plugins)):
            if self.state.get(name) != "running":
                continue
            try:
                gone = set(self.plugins[name].absent())
            except Exception as exc:
                log.debug("absent() failed plugin=%s error=%s", name, type(exc).__name__)
                gone = set()
                self._note(f"absent {name}", f"{name} absent() failed, so it reports nothing absent: {type(exc).__name__}: {exc}")
            else:
                self._note(f"absent {name}", None)
            out |= {k for k in GROUP if _split(k)[0] == name and _split(k)[1] in gone}
        return out

    def _unlisted(self, absent):
        """Budget keys whose running plugin lists no actuator for them and does not report them absent: present in the
        chassis but not writable. Named in status. A group that is not yet claimed is not claimed while one lacks its
        actuator (_plan_group). While one exists the split still follows the config and every lowering is still written,
        but no present key is raised (_drive_all), and the key counts at its last hardware reading in every sum that
        judges whether the packet fits (_set_split, _release, _held_lowering)."""
        return [k for k in GROUP if k not in absent and self._act(k) is None and self.state.get(_split(k)[0]) == "running"]

    def _last_hardware(self, key, readings):
        """The last watts the hardware read for a budget key: this tick's reading, else the last one taken."""
        return readings.get(key) if readings.get(key) is not None else self._last_read.get(key)

    def _drop_absent(self, key):
        """Drop an absent key's per-key state without a release: there is no device to hand it back to. Its frozen and
        release-held marks and its waits go too. Journaled once, when it held any."""
        tables = (self.claims, self.holds, self.group_prior, self.written, self._since_read, self._last_read, self._held)
        had = key in self._frozen or any(key in table for table in tables)
        for table in tables:
            table.pop(key, None)
        self._frozen.discard(key)
        self._clear_waits(key=key)
        if had:
            self._journal("release", key=key, reason="absent: no device, dropped from the budget claims without a release",
                          source="core")

    def _group_on(self):
        return set(GROUP) <= set(self.cfg["manage"])

    def _partial(self):
        return bool(set(GROUP) & set(self.cfg["manage"])) and not self._group_on()

    def _managed(self):
        """The keys the config manages. A partial budget group manages none of its four keys."""
        manage = set(self.cfg["manage"])
        return manage if self._group_on() else manage - set(GROUP)

    # ----- tick -------------------------------------------------------------

    def tick(self):
        with self.lock:
            self._reload()
            self._age_journal()
            self._faulted_now = set()
            self._group_retried = False  # a group release retry runs at most once per tick (_release_unrunnable)
            self._retry_faulted()
            readings = self._read_all()
            self._absent_now = self._probe_absent()
            self.readings = readings
            self._last_read.update({k: v for k, v in readings.items() if k in GROUP and v is not None
                                    and k not in self._absent_now})
            self._since_read = {}  # the hardware's reading is now the truth; no write has happened since it
            self._collect_restored()
            self._refresh_tables()
            self._update_trip(readings)
            self.floors = {}
            self._read_floors(readings)
            self._note("group", "budget needs all four keys" if self._partial() else None)
            self._set_split()
            self._plan_group(readings)
            self._untaken_tick = {}  # rebuilt every tick: a key is untaken only while _plan_key says so this tick
            for key in sorted(self._managed()):
                if key not in GROUP:
                    self._plan_key(key, readings)
            self._untaken = self._untaken_tick
            self._release_unrunnable()
            self._drive_all(readings)
            self._release_unrunnable()
            self._lower_held()  # a release held by the passes above is judged on the hardware as it is now
            self._settle_streaks()

    def _set_split(self):
        """Read this tick's budget split. Budget overrides that no longer fit the split are dropped. An absent key counts
        0 W in the split and is dropped from its per-key state first, without a release. A key that lists no actuator and
        is not reported absent is read like any other key, but it holds its last hardware reading in the split (it cannot be
        written), and the group is not claimed while it lacks its actuator (_plan_group)."""
        absent = self._absent()
        for key in sorted(absent):
            self._drop_absent(key)
        if not self._group_on():
            self.split = {}
            return
        if set(CPU_KEYS) <= absent:  # both CPU keys absent: the guard does nothing, so a claimed group is handed back
            self.split = {}
            if any(k in self.claims for k in GROUP):
                self._release(GROUP[0], "both cpu-power keys are absent")  # budget keys never wait
            return
        unlisted = self._unlisted(absent)
        self.split = {}
        bounds = {}
        for key in GROUP:
            act = self._act(key)
            if act is not None:
                bounds[key] = (act.min, act.max)
        for key in unlisted:  # a key boardctl cannot write holds what the hardware reads: the others are split around it
            watts = self._last_hardware(key, self.readings)
            if watts is None:  # never read: fail closed, at the most its actuator ever allowed (none seen: nothing can be claimed)
                watts = self._seen_max.get(key)
            if watts is not None:
                bounds[key] = (watts, watts)
        limits = {k: self.cfg[k] for k in ("budget_w", "pl1_w", "pl2_min_w", "pl2_max_w", "split_w")}
        readings = {k: self.readings.get(k) for k in GROUP}
        split, refusal = self.budget.refresh(bounds, self._reloaded, limits, readings, absent=absent)
        self._reloaded = False
        waiting = f"waiting: {unlisted[0]} has no actuator and is not reported absent" if unlisted else None
        self._note("split", "; ".join(x for x in (waiting, refusal) if x) or None)
        if split is None:  # no split ever passed: nothing is claimed yet
            if any(k in self.claims for k in GROUP):
                self._release(GROUP[0], f"no budget split in force: {refusal}")  # budget keys never wait
            return
        self.split = split
        watts = {k: self.overrides[k][0] if k in self.overrides else self.split[k] for k in GROUP}
        if not budget_mod.budget_ok(watts, self.cfg["budget_w"]):
            for key in GROUP:
                if self.overrides.pop(key, None) is not None:
                    self._journal("clear", key=key, reason="override no longer fits the packet budget", source="budget")

    def _read_all(self):
        readings = {}
        for name in self.plugins:
            if self.state.get(name) != "running":
                continue
            values = self._run(name, lambda: self.plugins[name].read())
            if values is _FAIL:
                continue
            if not isinstance(values, dict) or not all(v is None or _is_num(v) for v in values.values()):
                self._fault(name, TypeError("read() must return a dict of numbers or None"))
                continue
            readings.update({f"{name}/{k}": v for k, v in values.items()})
        return readings

    def _collect_restored(self):
        """Journal each key a running plugin reports restored after a release that returned it as not yet restored. A
        result that is not a list of strings faults the plugin, as a bad read() result does."""
        for name in sorted(self.plugins):
            if self.state.get(name) != "running":
                continue
            keys = self._run(name, lambda: self.plugins[name].restored())
            if keys is _FAIL:
                continue
            if not isinstance(keys, list) or not all(isinstance(k, str) for k in keys):
                self._fault(name, TypeError("restored() must return a list of strings"))
                continue
            for aid in keys:
                self._journal("release", key=f"{name}/{aid}", reason="restored after release", source=name)

    def _update_trip(self, readings):
        hyst = self.cfg["trip_hysteresis"]
        hot, below = False, True
        for key, limit in self.cfg["trips"].items():
            if self.state.get(key.split("/", 1)[0]) == "off":
                continue  # a switched-off plugin's readings are deliberately left out
            value = readings.get(key)
            if value is None:  # a missing trip reading fails closed
                hot, below = True, False
                continue
            if value >= limit:
                hot = True
            if value >= limit - hyst:
                below = False
        was = self.tripped
        if hot:
            self.tripped, self.clear_ticks = True, 0
        elif self.tripped:
            self.clear_ticks = self.clear_ticks + 1 if below else 0
            if self.clear_ticks >= self.cfg["trip_clear_ticks"]:
                self.tripped, self.clear_ticks = False, 0
        if self.tripped != was:
            self._journal("trip", new=self.tripped, reason="trip readings", source="core")

    def _unsafe(self, key, readings):
        return self.tripped or any(readings.get(r) is None for r in self.cfg["inputs"].get(key, []))

    def _input_unsafe(self, key, readings):
        """A budget key's own inputs: a missing one hands the group back; a trip alone does not."""
        return any(readings.get(r) is None for r in self.cfg["inputs"].get(key, []))

    @staticmethod
    def _floor_ok(act, floor):
        return floor is not None and floor <= act.max

    def _read_floors(self, readings):
        """Ask every running plugin for the floor of every actuator, managed or not."""
        for name in sorted(self.acts):
            for aid, act in self.acts[name].items():
                if self.state.get(name) != "running":
                    break  # a call above faulted this plugin
                self._read_floor(name, aid, act, readings)

    def _read_floor(self, name, aid, act, readings):
        floor = self._run(name, lambda: self.plugins[name].floor(aid, readings))
        if floor is _FAIL:
            return
        if floor is not None and not _is_int(floor):
            self._fault(name, TypeError("floor() must return an int or None"))
            return
        if self._floor_ok(act, floor):
            self.floors[f"{name}/{aid}"] = floor

    def _plan_key(self, key, readings):
        name, aid = _split(key)
        act = self.acts.get(name, {}).get(aid)
        if self.state.get(name) != "running" or act is None or key in self.claims:
            return
        if act.safe == "handback" and self._unsafe(key, readings):
            return  # do not take over a key that must hand back this tick
        held = None
        if act.untargeted == "hold":  # always kept, so a target removed later falls back to it, never to the floor
            held = readings.get(key)
            if held is not None and not act.min <= held <= act.max:
                held = None  # a reading outside the range is a setting boardctl may not hold at
            if held is None and key not in self.cfg["targets"] and key not in self.overrides:
                reading = readings.get(key)
                why = "no reading to hold at" if reading is None else \
                    f"reading {reading} is outside {act.min}..{act.max}; set a target to take it"
                if self._untaken.get(key) != why:  # journaled once per change, against last tick's list
                    self._journal("skip", key=key, reason=why, source="core")
                self._untaken_tick[key] = why
                return  # nothing to hold at and nothing asked: boardctl writes nothing it was not asked for
        unowned = act.untargeted == "firmware" and key not in self.overrides and key not in self.cfg["targets"]
        trip_fallback = unowned and act.safe == "full" and self._unsafe(key, readings)  # a trip or missing input takes it to max
        if unowned and not trip_fallback:
            why = "no target: firmware owns it"
            if self._untaken.get(key) != why:  # journaled once per change, against last tick's list
                self._journal("skip", key=key, reason=why, source="core")
            self._untaken_tick[key] = why
            return  # with no target or override the firmware keeps the key: boardctl claims nothing
        if self.floors.get(key) is None and key not in self.overrides and key not in self.cfg["targets"] and held is None \
                and not unowned:
            return  # the request would fall back to the floor, so the floor must be known before the key is claimed
        if not self._claim_one(name, aid):
            return
        self.claims[key] = name
        if held is not None:
            self.holds[key] = held
        self._journal("claim", key=key, reason="claimed", source="core")

    def _plan_group(self, readings):
        """Claim the budget group over the keys present, all together: running, actuated, read and safe. A present key
        not yet claimed (a card that returned) joins the claim the same way, all or none of the missing keys. No budget
        check gates the claim: an over-budget claim is driven down by the tick, decreases first."""
        if not self._group_on() or not self.split:
            return
        absent = self._absent()
        if set(CPU_KEYS) <= absent:
            return  # both CPU keys absent: the guard does nothing, and status says so
        missing = [k for k in GROUP if k not in absent and k not in self.claims]
        if not missing:
            return
        if any(k in self.claims for k in GROUP) and (self._frozen or self._held):
            return  # a release in progress holds the group: no key joins it until that release finishes
        for key in missing:
            name = _split(key)[0]
            if (self.state.get(name) != "running" or self._act(key) is None
                    or readings.get(key) is None or self._input_unsafe(key, readings)):
                return
        # a release returns each key to its prior: the plugin's own prior when it keeps one, else the reading at claim.
        # Priors are not checked here: a release withholds any raise the budget cannot take, so a prior over budget is safe.
        priors = {key: self._prior_of(key, readings[key]) for key in missing}
        joined = []
        for key in missing:
            name, aid = _split(key)
            if not self._claim_one(name, aid):
                for done in joined:
                    self._release_one(done, "budget claim failed")  # budget keys never wait: a failed claim rolls back at once
                return self._note("claim", f"budget group not claimed: {key} is not claimable this tick; released the others")
            self.claims[key] = name
            self.holds[key] = readings[key]
            self.group_prior[key] = priors[key]
            joined.append(key)
        self._handed_back = False
        self._note("claim", None)
        self._journal("claim", key="budget", reason="budget group claimed", source="core")

    def _drive_all(self, readings):
        """Plan every claimed key, then write every decrease before any increase. A failed budget decrease skips
        every budget increase of the tick."""
        wanted = {}  # claimed key -> (target, source) this tick
        for key in sorted(self.claims):
            if key not in self.claims:
                continue  # a release earlier in this loop took it: budget keys release together
            name = _split(key)[0]
            act = self._act(key)
            if key in GROUP and (self._frozen or self._held):
                # a failed or withheld budget release raises nothing: it takes the put-back of a key read above its last
                # write and any decrease the budget in force asks (a lowered budget_w lowers a held group too)
                last = self.written.get(key)
                if self.state.get(name) == "running" and act is not None and last is not None and readings.get(key) is not None:
                    # never asked below what a free key whose below names this one forces: the larger of the written value and that key's reading
                    forced = self._free_partner_reading(key, readings) or 0
                    target, source = max(last[0], forced), "drift put-back"
                    if self.split:
                        request = min(max(self._request(key, self.floors.get(key))[0], act.min), act.max)
                        if request < target:
                            target, source = max(request, forced), "budget"
                    if readings[key] - target > 1 or (source == "budget" and last[0] != target):
                        wanted[key] = (target, source)
                continue
            if self.state.get(name) != "running" or act is None:
                continue  # released by _release_unrunnable
            floor = self.floors.get(key)
            falls_back = (key not in GROUP and key not in self.holds
                          and key not in self.overrides and key not in self.cfg["targets"])
            unowned = act.untargeted == "firmware" and key not in self.overrides and key not in self.cfg["targets"]
            unsafe = self._input_unsafe(key, readings) if key in GROUP else self._unsafe(key, readings)
            fallback = unowned and act.safe == "full" and unsafe  # a trip or missing input takes an unowned full key to max
            if unowned and not fallback:
                self._release(key, "no target: firmware", force=True)  # on this tick: the firmware takes the key back
                continue
            if floor is None and falls_back and not fallback:  # the request would be the floor, and there is none to write
                self._release(key, "no target and no floor")  # ordinary: may wait
                continue
            if (act.untargeted == "hold" and key not in GROUP and key not in self.holds
                    and key not in self.overrides and key not in self.cfg["targets"]):
                self._release(key, "no target and no hold in range")  # ordinary: may wait
                continue
            if unsafe:
                if act.safe == "handback":
                    self._release(key, "safe handback", force=True)  # a trip or missing input hands back at once, never waits
                    continue
                target, source = act.max, "safe fallback"
            else:
                request, source = self._request(key, floor)
                target = min(max(request, act.min), act.max)  # the stock floor is shown, never enforced on a request
                if key in GROUP and self.tripped and readings.get(key) is not None:
                    target = min(target, readings[key])  # a trip never raises a budget key
            wanted[key] = (target, source)
        for key, (target, source) in sorted(wanted.items()):  # a low side yields: never above its partner's target
            act = self._act(key)
            if act.below:
                partner = f"{_split(key)[0]}/{act.below}"
                held = wanted[partner][0] if partner in wanted else readings.get(partner)
                if held is not None:
                    wanted[key] = (max(min(target, held), act.min), source)
        plans = []
        for key, (target, source) in sorted(wanted.items()):
            last = self.written.get(key)
            # a budget key that reads more than 1 W off its last write is put back this tick, whatever refresh_s says
            drift = key in GROUP and readings.get(key) is not None and last is not None \
                and abs(readings[key] - last[0]) > 1
            if drift or last is None or last[0] != target or self.clock() - last[1] >= self.cfg["refresh_s"]:
                plans.append((key, target, source))

        def current(key):  # a budget key is judged from what the hardware reads, not from what boardctl last wrote
            if key in GROUP and readings.get(key) is not None:
                return readings[key]
            last = self.written.get(key)
            return last[0] if last is not None else readings.get(key)

        down = [p for p in plans if current(p[0]) is not None and p[1] < current(p[0])]
        up = [p for p in plans if p not in down]
        unlisted = self._unlisted(self._absent())  # a key boardctl cannot write: nothing in its group may rise past its reading
        raise_held = None
        budget_failed = False
        for key, target, source in down:
            if key not in self.claims or self.state.get(_split(key)[0]) != "running":
                continue  # a key a hand-back released earlier in this tick is not written
            if not self._write(key, target, source) and key in GROUP:  # ordinary drive: may wait, except a trip's safe fallback
                budget_failed = True
        for key, target, source in up:
            if key not in self.claims or self.state.get(_split(key)[0]) != "running":
                continue  # a key a hand-back released earlier in this tick is not written
            if key in GROUP and budget_failed:
                self._journal("skip", key=key, new=target, reason="a budget decrease failed this tick", source=source)
                continue
            if key in GROUP and unlisted:  # held at its reading, or at what the card itself forces it up to, until none is unlisted
                reading = current(key)
                if reading is None or target > reading:
                    cap = None if reading is None else max(reading, self._forced_min(key))
                    if cap is None or target > cap:
                        raise_held = f"a budget raise waits: {unlisted[0]} has no actuator and is not reported absent"
                    if cap is None or cap <= reading:
                        continue
                    target = min(target, cap)
            self._write(key, target, source)  # ordinary drive: may wait, except a trip's safe fallback
        self._note("raise", raise_held)

    def _forced_min(self, key):
        """The lowest watts the card holds a budget key at: its own minimum, and PL2 never under PL1's."""
        act = self._act(key)
        low = act.min if act is not None else 0
        if key == budget_mod.P2_KEY:
            p1 = self._act(budget_mod.P1_KEY)
            low = max(low, p1.min if p1 is not None else 0)
        return low

    def _held_lowering(self, readings):
        """A held group (not frozen) whose hardware breaks the budget in force: the keys still claimed on running plugins
        are lowered toward their floors, PL2 first (the CPU gives first), then B and A with B taking the rounded-up half.
        Decreases only. Returns key -> target; an overrun they cannot reach is kept in _held_infeasible."""
        self._held_infeasible = None
        if not self._held or self._frozen:
            return {}
        absent = self._absent()
        watts = {k: 0 if k in absent else (readings.get(k) if readings.get(k) is not None else self._last_read.get(k))
                 for k in (budget_mod.B_KEY, budget_mod.A_KEY, budget_mod.P2_KEY)}
        if any(v is None for v in watts.values()):
            return {}
        budget_w = self.cfg["budget_w"]
        over = sum(watts.values()) - budget_w
        if over <= 0:
            return {}

        def room(key):
            act = self._act(key)
            if key not in self.claims or act is None or self.state.get(_split(key)[0]) != "running":
                return 0
            floor = act.min
            if key == budget_mod.P2_KEY:
                p1 = self._act(budget_mod.P1_KEY)
                floor = max(floor, self.cfg["pl2_min_w"], p1.min if p1 is not None else 0)
                if budget_mod.P1_KEY not in self.claims:  # the plugin yields PL2 to a free PL1: it cannot go under its reading
                    free = readings.get(budget_mod.P1_KEY)
                    floor = max(floor, free if free is not None else self._last_read.get(budget_mod.P1_KEY, 0))
            return max(0, watts[key] - floor)

        out, rest = {}, over
        cut = min(rest, room(budget_mod.P2_KEY))
        if cut:
            out[budget_mod.P2_KEY] = watts[budget_mod.P2_KEY] - cut
            rest -= cut
        cut_b = min(room(budget_mod.B_KEY), (rest + 1) // 2)
        cut_a = min(room(budget_mod.A_KEY), rest - cut_b)
        cut_b = min(room(budget_mod.B_KEY), rest - cut_a)
        for key, amount in ((budget_mod.B_KEY, cut_b), (budget_mod.A_KEY, cut_a)):
            if amount:
                out[key] = watts[key] - amount
        rest -= cut_b + cut_a
        p1_reading = readings.get(budget_mod.P1_KEY)
        if budget_mod.P2_KEY in out and budget_mod.P1_KEY in self.claims and p1_reading is not None \
                and self.state.get(_split(budget_mod.P1_KEY)[0]) == "running":
            p1 = self._act(budget_mod.P1_KEY)
            if p1 is not None and p1_reading > out[budget_mod.P2_KEY]:  # PL1 never sits above PL2
                out[budget_mod.P1_KEY] = max(p1.min, out[budget_mod.P2_KEY])
        if rest > 0:
            self._held_infeasible = (f"a release is held and the claimed keys cannot lower the hardware to the "
                                     f"{budget_w} W budget: {rest} W over after lowering to their floors")
        return out

    def _lower_held(self):
        """The held lowering for a group that became held, or stayed over the budget, during this tick."""
        if not self._held or self._frozen:
            self._held_infeasible = None  # the lowering does not run: no stale reason
            return
        for key, target in sorted(self._held_lowering(self._fresh_readings()).items()):
            if self.state.get(_split(key)[0]) == "running":
                self._write(key, target, "budget")  # budget keys never wait

    def _request(self, key, floor):
        """The requested value and its source: an override, else the budget split, else a target, else a hold, else the floor."""
        if key in self.overrides:
            return self.overrides[key]
        if key in GROUP:
            return self.split[key], "budget"
        if key in self.cfg["targets"]:
            return self.cfg["targets"][key], "tick"
        if key in self.holds:
            return self.holds[key], "hold"
        return floor, "tick"

    def _request_view(self, key):
        """The branch _request takes now, as (kind, value) for status: override, transient, budget, target, hold or none."""
        if key in self.overrides:
            kind = "transient" if key in self.transient else "override"
            return kind, self.overrides[key][0]
        if key in GROUP:
            return "budget", self.split.get(key)  # split is {} until the first tick: null until then
        if key in self.cfg["targets"]:
            return "target", self.cfg["targets"][key]
        if key in self.holds:
            return "hold", self.holds[key]
        return "none", None

    def _release_unrunnable(self):
        managed = self._managed()
        for key in sorted(self.claims):
            if key not in self.claims:
                continue  # a group release above took it
            if self.state.get(self.claims[key]) != "running":
                reason = "plugin not running"  # ordinary per-tick retry: may wait
            elif key not in managed:
                reason = "key not managed"  # ordinary per-tick retry: may wait
            elif key in self._frozen or key in self._held:  # budget keys never wait
                reason = "retry: a budget release failed" if key in self._frozen else self._held[key][0]
            else:
                continue
            if key in GROUP:  # a budget key's release runs the whole group pass: once per tick, whichever branch asks
                if self._group_retried:
                    continue
                self._group_retried = True
            self._release(key, reason)

    def _write(self, key, value, source):
        name, aid = _split(key)
        old = self.written.get(key, (None, 0))[0]
        urgent = source in URGENT_WRITES  # a trip or a failed release acts at once and never starts or extends a wait
        wait = self._wait_state(key, value)  # a new target ends the backoff at once
        if wait is not None and self.clock() < wait[2] and not urgent:
            return False  # still backing off: the device is not written again yet
        res = self._run_wait(name, lambda: self.plugins[name].write(aid, value), f"wait {key}")
        if res is _WAIT:  # retried once the backoff has passed (a budget key is retried next tick: its put-back never waits)
            if key not in GROUP and not urgent:  # a budget key is retried next tick; its refusal is journaled once per run (_note)
                self._wait_more(key, value, wait)
            return False
        self._wait.pop(key, None)  # a write that landed or faulted ends the run of waits
        ok = res is not _FAIL
        # A re-assert of the value already written changes nothing and is counted, not journaled (2026-12-13). A budget
        # key whose reading drifted more than 1 W off it is a put-back of an outside change, so it is journaled.
        reading = self.readings.get(key) if key in GROUP else None
        if ok and value == old and (reading is None or abs(reading - value) <= 1):
            self.quiet_writes += 1
        else:
            self._journal("write", key=key, old=old, new=value, source=source,
                          reason="ok" if ok else f"failed: {self.errors[name]}")
        if ok:
            self.written[key] = (value, self.clock())
            if key in GROUP:
                self._since_read[key] = value  # the hardware now holds the value written: a release judges it so
        return ok

    def _release(self, key, reason, force=False):
        """Release one key. A budget key releases the whole group in one pass: decreases first, then increases. An
        increase to its prior is withheld when the budget in force would not hold with it: the key stays claimed at
        its written value, the release is retried each tick, and the withheld hold is journaled once. A failed budget
        release stops the pass and freezes the group until that key releases."""
        if key not in GROUP:
            return self._release_one(key, reason, force)  # waits unless forced, as the caller says
        keys = [k for k in GROUP if k in self.claims]
        if reason == "safe handback":
            self._handed_back = True
        # the judgement view: each key's hardware reading now, else its written value, and never below a value written or
        # restored since that reading (a conservative view: a raise it wrongly withholds is retried next tick). A key in
        # neither is absent from the view, and a raise that needs it is withheld (fail closed).
        judged = {k: v for k, v in self._fresh_readings().items() if v is not None and k in GROUP}
        for k, v in self._since_read.items():
            judged[k] = max(judged[k], v) if k in judged else v
        view = {k: judged[k] if k in judged else self.written[k][0]
                for k in GROUP if k in judged or k in self.written}
        for k in self._unlisted(self._absent()):  # a key that cannot be written holds its last hardware reading, whatever was written
            watts = self._last_hardware(k, judged)
            if watts is not None:
                view[k] = watts
        for k in self._absent():  # an absent key counts 0 W in every sum, whatever it reads or was written
            view[k] = 0

        def decrease(k):
            return k in view and view[k] > self.group_prior[k]

        for k in sorted(keys, key=lambda k: (not decrease(k), k)):
            prior = self.group_prior[k]
            act = self._act(k)
            partner = f"{_split(k)[0]}/{act.below}" if act is not None and act.below else None
            watts = dict(view, **{k: prior})
            if partner in view:  # PL1 never sits above PL2: its release raises PL2 first where it must, so PL2 is judged too
                watts[partner] = max(view[partner], prior)
            if any(j not in view or watts[j] > view[j] for j in watts):  # an increase: withheld unless the budget in force holds

                if len(watts) < len(GROUP) or not budget_mod.budget_ok(watts, self.cfg["budget_w"]):
                    msg = f"release held: prior {prior} W of {k} would break the {self.cfg['budget_w']} W budget"
                    if k not in self._held:  # journaled once per hold, not on every retry
                        self._journal("release", key=k, reason=msg, source="core")
                    self._held[k] = (reason, msg)
                    continue
            if not self._release_one(k, reason):  # budget keys never wait, forced or not
                return
            view[k] = prior  # released: the key holds its prior from here on in this pass
            if partner in view:  # a release that raised its below partner (PL1 over PL2) left that partner at least its prior
                view[partner] = max(view[partner], prior)

    def _fresh_readings(self):
        """The budget keys' readings as the hardware holds them now. A write or an external change since the tick's read
        is not in self.readings, so each budget plugin is read again before a release judges the budget. A key the tick
        had no reading for stays absent (fail closed); a plugin that is faulted, or whose read fails, keeps its tick reading."""
        readings = dict(self.readings)
        for name in sorted({_split(k)[0] for k in GROUP}):
            if self.state.get(name) == "faulted":
                continue
            values = self._run(name, lambda: self.plugins[name].read())
            if values is _FAIL or not isinstance(values, dict):
                continue
            for aid, v in values.items():
                key = f"{name}/{aid}"
                if key in GROUP and _is_num(v) and readings.get(key) is not None:
                    readings[key] = v
        return readings

    def _free_partner_reading(self, key, readings):
        """The highest reading of an unclaimed budget key whose below names key: a free PL1 forces PL2 up to it."""
        forced = []
        for k in GROUP:
            act = self._act(k)
            if k not in self.claims and act is not None and act.below and f"{_split(k)[0]}/{act.below}" == key:
                forced.append(readings.get(k))
        forced = [v for v in forced if v is not None]
        return max(forced) if forced else None

    def _release_one(self, key, reason, force=False):
        """Release one key; True when the plugin released it. A failed budget release keeps the claim and freezes."""
        name, aid = _split(key)
        old = self.written.get(key, (None, 0))[0]
        slot = (key, "release")
        wait = self._wait_state(slot, None)
        if wait is not None and self.clock() < wait[2] and not force:
            return False  # a refused release backs off like a refused write; a budget key's is retried every tick
        res = self._run_wait(name, lambda: self.plugins[name].release(aid), f"wait {key} release")  # its own run: a write
        # and a release of one key each journal their refusals once, whatever the other does
        if res is _WAIT:  # the claim stays; retried once the backoff has passed
            if key in GROUP:  # a refused budget release is a failed one: the group freezes until that key releases (journaled once per run by _note)
                self._frozen.add(key)
                return False
            if not force:  # a forced release (safe handback, shutdown, reload) starts no wait
                self._wait_more(slot, None, wait)
            return False
        self._wait.pop(slot, None)
        if res is not _FAIL:
            self._clear_waits(key=key)  # the key is free: a new claim starts clean
            if isinstance(res, (list, tuple, set)) and res:  # the plugin says these keys are not restored yet
                self._journal("release", key=key, reason=f"{reason}; not yet restored: {sorted(map(str, res))}",
                              source="core")
            self.claims.pop(key, None)
            self.holds.pop(key, None)
            self._drop_transient(key, "released", "core")
            self.written.pop(key, None)
            if key in GROUP:
                self._since_read[key] = self.group_prior[key]  # the plugin restored the prior: the hardware holds it now
            self.group_prior.pop(key, None)  # a failed release keeps it: the plugin still holds that prior
            self._held.pop(key, None)
            self._frozen.discard(key)
            self._journal("release", key=key, old=old, reason=reason, source="core")
            return True
        self._journal("release", key=key, old=old, source="core",
                      reason=f"{reason}; release failed: {self.errors[name]}")
        if key in GROUP:
            self._frozen.add(key)  # the claim stays and the next tick retries it
            return False
        self.claims.pop(key, None)
        self.holds.pop(key, None)
        self._drop_transient(key, "released", "core")
        act = self._act(key)
        if act is not None and act.safe == "full":  # full speed is safe only for a key whose max is safe; a handback key writes nothing
            self._write(key, act.max, "release failed")  # a failed release falls back at once: never waits
        self.written.pop(key, None)
        return False

    def _release_all(self, reason, force=False):
        """Release every key. force: a release inside its backoff is tried once anyway (shutdown, a plugin reload)."""
        for key in sorted(self.claims):
            if key in self.claims:
                self._release(key, reason, force)  # waits unless forced, as the caller says

    # ----- requests ---------------------------------------------------------

    def _budget_check(self, key, value, source):
        """A budget override must keep the packet budget against the other keys' current requests."""
        watts = {k: self.overrides[k][0] if k in self.overrides else self.split[k] for k in GROUP}
        watts[key] = value
        budget_w = self.cfg["budget_w"]
        if not budget_mod.budget_ok(watts, budget_w):
            raise self._refuse(f"{value} W for {key} would break the {budget_w} W packet power budget "
                               "(B + A + PL2 <= budget_w, PL1 <= PL2) against the other keys' requests", source, key=key)

    def set(self, key, value, source, persist=True, client_reason=None):
        """persist false (T1): every check a set runs still runs, and the value is in memory only, marked transient: _persist
        is not called, so the entry is never written. A budget key is refused (T2)."""
        with self.lock:
            if not persist and key in GROUP:
                raise self._refuse(f"{key} is a budget key: a transient set is refused, the split stays in the vault", source, key=key)
            if not persist and (key in self.cfg["targets"] or (key in self.overrides and key not in self.transient)):
                raise self._refuse(f"{key} holds a stored target or a persisted set: a transient set never replaces it",
                                   source, key=key)
            unconfirmed = self._entry_in_force(key, source)  # first: the checks below see the entry in force, not the one last read
            name, aid = _split(key)
            act = self.acts.get(name, {}).get(aid)
            if key not in self.claims and (key in GROUP or key not in self._managed()):
                raise self._refuse(f"{key} is not claimed by boardctl", source, key=key)
            if act is None:
                raise self._refuse(f"no actuator {key}", source, key=key)
            if self.state.get(name) != "running":
                raise self._refuse(f"plugin {name} is not running", source, key=key)
            if not (isinstance(value, int) and not isinstance(value, bool)) or not act.min <= value <= act.max:
                raise self._refuse(f"{value} is outside {act.min}-{act.max} for {key}", source, key=key)
            if key in GROUP:
                if not self.split:
                    raise self._refuse("the packet power budget is not in force: the config does not manage all four keys",
                                       source, key=key)
                self._budget_check(key, value, source)
            resend = not persist and key in self.transient and self.overrides.get(key, (None,))[0] == value
            reason = self._persist(key, value, source, unconfirmed) if persist else None
            self._clear_waits(key=key)  # an operator command acts now
            self.overrides[key] = (value, source)
            if persist:
                self.transient.discard(key)  # T3: a stored set is the operator's word and wins over a transient one
            else:
                self.transient.add(key)
            if not resend:  # a transient set repeating the transient value in force changes nothing: not journaled
                self._journal("set", key=key, new=value, source=source, **self._client(client_reason),
                              reason=reason or ("accepted" if persist else "transient: in memory only"))
            return reason  # None when stored (or no store), else why it was kept in memory only

    def clear(self, key, source, persist=True, client_reason=None):
        with self.lock:
            if not persist:  # T2, T4: a transient clear drops only a transient set and never touches the entry
                if key in GROUP:
                    raise self._refuse(f"{key} is a budget key: a transient clear is refused, the split stays in the vault", source, key=key)
                self._drop_transient(key, "transient override dropped", source, **self._client(client_reason))
                return None
            unconfirmed = self._entry_in_force(key, source)
            reason = self._persist(key, None, source, unconfirmed)
            self._clear_waits(key=key)
            self.transient.discard(key)  # T4: a persisted clear drops a transient set too
            if self.overrides.pop(key, None) is not None or reason is not None:
                self._journal("clear", key=key, reason=reason or "override dropped", source=source, **self._client(client_reason))
            self._release_unasked(key)
            return reason

    def plugin_enable(self, name, on, source, client_reason=None, persist=True):
        """persist: the switch is stored in plugins.<name>.enabled of the vault entry first (_persist_plugin), so it survives
        a config reload and a restart; a refused store write raises before anything switches. persist False is memory only.
        Returns None when stored (or no store, or persist False), else why it was kept in memory only."""
        with self.lock:
            if not isinstance(on, bool):
                raise self._refuse("enabled must be true or false", source, name=name)
            if name not in self.plugins:
                raise self._refuse(f"no plugin named {name} is loaded", source, name=name)
            reason = None
            if persist:
                unconfirmed = self._entry_in_force(f"plugins.{name}", source)  # before staging, as set does
                reason = self._persist_plugin(name, on, source, unconfirmed)
            self.state[name] = "off"
            self.errors.pop(name, None)
            self._clear_waits(name=name)
            self._journal("plugin", name=name, new=on, reason="runtime switch", source=source, **self._client(client_reason))
            if on and self._load_acts(name):  # turning on re-reads the table; failure leaves it faulted
                self.state[name] = "running"
            if self.state[name] != "running":  # off or faulted: give the keys back now, not next tick
                for key in sorted(k for k, owner in self.claims.items() if owner == name):
                    if key in self.claims:
                        self._release(key, "plugin off" if not on else "plugin faulted", force=True)  # operator command: acts now
            return reason

    def config_schema(self):
        """The schema rows of the core keys, the default document's plugin entry node, the section schema files (without
        their test cases), the section files that were skipped and why, the fault texts and the defaults."""
        with self.lock:
            found, skipped = config.sections(self.cfg["plugins_dir"])
            listed = sorted(found.values(), key=lambda f: f["section"])
            return {"core": config.SCHEMA, "plugin_entry": config.PLUGIN_ENTRY,
                    "sections": [{k: v for k, v in f.items() if k != "cases"} for f in listed], "skipped": skipped,
                    "fault_text": schema.FAULT_TEXT, "defaults": config.defaults()}

    def config_check(self, doc):
        """Every fault of a candidate document, and the ones a write would add to the stored config. Stores nothing."""
        with self.lock:
            found = config.sections(self.cfg["plugins_dir"])[0]
            return {"faults": config.faults(doc, found), "blocking": config.blocking(self.doc, doc, found)}

    def config_defaults(self):
        """The system default document (§5.3), with each section's own default."""
        with self.lock:
            return {"doc": config.default_document(config.sections(self.cfg["plugins_dir"])[0])}

    def config_versions(self):
        """The config version headers, newest first, and the error of the last version write that failed (§6)."""
        with self.lock:
            if self.store is None:
                return {"versions": [], "error": None}
            return {"versions": versions.listing(os.path.join(self.root, versions.DIR)), "error": self._versions_error}

    def config_version(self, version_id):
        """One stored config version, whole. A bad, unknown or unreadable id is refused."""
        with self.lock:
            shown = str(version_id)[:40]
            if self.store is None:
                raise Refused(f"refused: no config version {shown}")
            try:
                return versions.read(os.path.join(self.root, versions.DIR), version_id)
            except KeyError:
                raise Refused(f"refused: no config version {shown}")
            except ValueError:
                raise Refused(f"refused: config version {shown} is unreadable")

    def status(self):
        with self.lock:
            plugins = {n: {"state": "skipped", "error": e} for n, e in self.skipped.items()}
            plugins.update({n: {"state": s, "error": self.errors.get(n), "retry_in_s": self._retry_in(n, s)}
                            for n, s in self.state.items()})
            out = {"plugins": plugins, "tripped": self.tripped, "claims": dict(self.claims),
                   "config_error": self.config_error, "journal_error": self.journal_error,
                   "budget": self._budget_status(), "untaken": dict(self._untaken), "waits": self._waits(),
                   "tick_s": self.cfg["tick_s"], "budget_w": self.cfg["budget_w"], "commit": self.commit,
                   "serving": self.serving}
            if self.transient:  # T9: a client's in-memory value, told apart from a stored one
                out["transient"] = {k: {"value": self.overrides[k][0], "source": self.overrides[k][1]}
                                    for k in sorted(self.transient)}
            if self.unsaved:  # rule 5: the keys in memory only while the entry is bad
                out["unsaved"] = sorted(self.unsaved)
            out["clients"] = copy.deepcopy(self.cfg["clients"])  # K2: echoed here, never read by the core
            out["requests"] = {}
            for key in sorted(self._managed()):  # K3: what each managed key is asked for now, and why
                kind, value = self._request_view(key)
                out["requests"][key] = {"kind": kind, "value": value}
            return out

    def _waits(self):
        """Key (a release's with ' release') -> seconds until the next try of a write or release that was refused."""
        now = self.clock()
        return {(f"{slot[0]} release" if isinstance(slot, tuple) else slot): round(max(0.0, wait[2] - now), 3)
                for slot, wait in self._wait.items()}

    def listing(self):
        with self.lock:
            actuators = {}
            for name, table in self.acts.items():
                for aid, act in table.items():
                    key = f"{name}/{aid}"
                    actuators[key] = {"unit": act.unit, "min": act.min, "max": act.max, "safe": act.safe,
                                      "value": self.readings.get(key), "floor": self.floors.get(key),
                                      "owner": self.claims.get(key)}
            return {"readings": dict(self.readings), "actuators": actuators}

    def get(self, key):
        with self.lock:
            name, _, aid = key.partition("/")
            value, fresh = self.readings.get(key), False
            if self.state.get(name) == "running" and getattr(self.plugins[name], "fresh_read", False):
                try:
                    values = self.plugins[name].read()  # the hardware now, not the tick's reading
                except Exception as err:
                    log.debug("fresh read failed, the tick reading is shown key=%s error=%s", key, type(err).__name__)
                    values = None  # a read that raises is not a fault here: the tick's reading is shown, fresh false
                if isinstance(values, dict) and aid in values and (values[aid] is None or _is_num(values[aid])):
                    value, fresh = values[aid], True
            return {"key": key, "value": value, "floor": self.floors.get(key),
                    "owner": self.claims.get(key), "fresh": fresh}

    def shutdown(self):
        """Release every key, then let each plugin finish its queued work in stop(); a failing stop is journaled."""
        with self.lock:
            self._release_all("shutdown", force=True)  # shutdown: every release tried once, none waits
            for name in sorted(self.plugins):
                left = self._run(name, lambda: self.plugins[name].stop())
                if left is _FAIL:
                    self._journal("stop", reason=f"{name} stop failed: {self.errors.get(name)}", source="core")
                elif isinstance(left, (list, tuple, set)) and left:
                    self._journal("stop", reason=f"{name} stopped with sends unconfirmed: {sorted(map(str, left))}",
                                  source="core")
                elif left:
                    self._journal("stop", reason=f"{name} stop returned {type(left).__name__}, not a list", source="core")


def store_for(config_path):
    """The store a daemon runs on: the vault entry when no path is given or NVAULT_CONFIG is set, else the file at
    config_path. Building the vault store binds NVAULT_CONFIG (only when absent) before any plugin loads."""
    if config_path is None or os.environ.get("NVAULT_CONFIG"):
        return config.VaultStore()
    return None


def main(argv=None):
    from . import api  # imported here: api imports core for Refused

    parser = argparse.ArgumentParser(prog="boardctl")
    parser.add_argument("--config", default=None,
                        help="config file: the vault entry is imported from it once. Without it, or with NVAULT_CONFIG set, "
                             "the vault entry is the config")
    args = parser.parse_args(argv)
    # NVAULT_CONFIG (set by the unit) selects the vault entry even with a path; a path alone reads that file
    core = Core(args.config, store=store_for(args.config))
    server = api.serve(core)

    def stop(_signum, _frame):
        core.stop = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        while not core.stop:
            core.tick()
            time.sleep(core.cfg["tick_s"])
    finally:
        api.close(server)
        core.shutdown()


if __name__ == "__main__":
    # Run the package module, not this __main__ copy: api.py catches the package's Refused.
    from userspace.boardctl import logs
    from userspace.boardctl.core import main as package_main
    logs.start("core", daemon=True)
    package_main()
