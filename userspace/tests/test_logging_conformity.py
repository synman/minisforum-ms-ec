"""The logging every boardctl program owes, proven on the real code. Fitted from the testing kit's template.

log_reader.py, log_checks.py and log_bounds.py beside this file are the kit's, byte for byte. Three real programs are
driven: the daemon's socket API on a Core with fake plugins, the web bridge over HTTP with a fake store, and the MCP
server over stdio. The daemon and the bridge are also run as child processes and flipped from outside.

A red here is fixed in the product. An exemption names its reason on the same line, and
`test_every_allowance_is_still_true` turns red when the exemption stops being true.
"""

from __future__ import annotations

import ast
import contextlib
import functools
import grp
import http.client
import json
import logging
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple
from unittest import mock
from urllib.parse import quote

import pytest

from userspace.boardctl import api, history, logs
from userspace.boardctl.mcp import server as mcp_server
from userspace.boardctl.test_core import Rig
from userspace.boardctl.web import bridge
from userspace.boardctl.web.test_bridge import FakeStore

from userspace.tests import log_checks, log_reader
from userspace.tests import log_bounds


ROOT = Path(__file__).resolve().parents[2]
PACKAGE = "boardctl"
LEVEL_SETTING = "BOARDCTL_LOG_LEVEL"
SWITCH_SETTING = "BOARDCTL_LOG_SWITCH"
ENTRY_DECORATORS: frozenset[str] = frozenset()
# The one decorator that logs every call, so a wrapped function owes no line of its own.
LOGGED_DECORATORS: frozenset[str] = frozenset()
# Libraries a switch line may move, as the product's own Switch(..., libraries=...) lists them.
LISTED_LIBRARIES: tuple[str, ...] = ()
# The calls that register an entry, such as "add_tool".
REGISTRARS: frozenset[str] = frozenset()
# The call that installs the logging wrapper, such as "add_middleware", and a name among its arguments.
# The argument, or the installing function, is one of LOGGING_WRAPPERS or the install covers nothing.
INSTALL = ""
INSTALL_ARGUMENT = ""
# The functions or classes that write the line of each call they wrap.
LOGGING_WRAPPERS: frozenset[str] = frozenset()
# The project's own helpers that write a line for their caller, such as "log_event".
LINE_WRITERS: frozenset[str] = frozenset({"logs.start"})
# The project's own helpers, functions or classes, that cap a log file, such as "BoundedFile".
BOUNDING_HELPERS: frozenset[str] = frozenset()
# "helper target" for a helper that is not handed its file, such as "bound LOG_PATH": the target as
# the code writes it, a module name, `self.x` or a call of the module's own.
CAPPED_BY_CALL: frozenset[str] = frozenset()

# Each allowance table is keyed "path:line name" or "path name", where name is the function, so that
# a key outlives a moved line. A finding with no name is keyed "path:line" or "path function".
# A bare "path" covers a whole file in NO_LOGGER_NEEDED, PRINTS_TO_STDOUT and SETUPS only.
# Files that may hold no logger. path: reason.
NO_LOGGER_NEEDED: dict[str, str] = {
    "userspace/boardctl/private_core.py": "a test helper",
    "userspace/boardctl/seed_parts.py": "a test helper",
    "userspace/boardctl/tui_kit.py": "pure drawing: text in, text out",
}
# Writes to stdout. path, or "path function": reason. A CLI's own output and a stdio transport's
# protocol write are the usual ones.
PRINTS_TO_STDOUT: dict[str, str] = {
    "userspace/boardctl/cli.py": "the command line's own output",
    "userspace/boardctl/mcp/server.py main": "the stdio transport's protocol write",
    "userspace/ms_ec_ctl.py": "the command line's own output",
}
# Loggers cut off from the process's handlers, such as one with its own handler.
PROPAGATE_OFF: dict[str, str] = {}
# Entry points with no line. " #2" after the name for the second of that name in a file.
UNLOGGED_ENTRIES: dict[str, str] = {}
# Handlers that swallow an error with no line. " #2" for the second in one function.
SILENT_BY_DESIGN: dict[str, str] = {
    "userspace/boardctl/plugins/amt/__init__.py _run_sender": "an empty queue, looked at five times a second",
}
# Functions that leave the process with no line. " #2" for the second of that name.
QUIET_OUTSIDE_CALLS: dict[str, str] = {
    "userspace/boardctl/policy.py _retry_owed": "no call: `requests` is a dict of held requests",
    "userspace/boardctl/policy.py _drive": "no call: `requests` is a dict of held requests",
    "userspace/boardctl/policy.py _drop": "no call: `requests` is a dict of held requests",
    "userspace/boardctl/tui.py _browse": "no call: `requests` is a dict of held requests",
    "userspace/boardctl/tui.py _actuator_cells": "no call: `requests` is a dict of held requests",
}
# The places that set logging up, when the project has more than one program: the program each sets up.
SETUPS: dict[str, str] = {}
# Files appended to with no helper, and files opened in a write mode that a stream or a child process
# holds, keyed "path target", the target as the code writes it. The reason says what bounds the file,
# such as the shipped rotation config, or that the file is not a log. An entry also takes such an open
# out of the "no log file" block, never a handler or a logging setup.
APPENDS_ALLOWED: dict[str, str] = {
    "userspace/boardctl/core.py path": "the journal: two files of journal_max_bytes, the older kept 90 days. "
    "Size below, age in test_logs.py",
    "userspace/boardctl/history.py self.path(self.seg)": "the history ring, capped by --cap-mb. Proven below",
}
# A file the rotation of a shared log leaves beside it on purpose and never writes to, such as a lock
# file. exact name: reason. The shared-file check fails when one holds a byte or is never made.
BESIDE_THE_LOG: dict[str, str] = {}

FILES = log_reader.python_files(ROOT)
# The switch's own handler, wherever the product keeps its copy.
SILENT_BY_DESIGN.update(
    {f"{f} handleError": "its line could not be written, so its report is all there is"
     for f in FILES if f.endswith("log_switch.py")}
)


def _tree(name: str) -> ast.Module:
    return log_reader._tree(ROOT, name)


def _keys(item: str) -> tuple[str, str, str]:
    """The finding, its place and its "path name": the spellings an allowance may use, the whole file left out."""
    where, _, function = item.partition(" ")
    path, _, line = where.rpartition(":")
    if not line.isdigit():  # a whole file, such as a module with no logger: keyed by its path
        return item, where, where
    if not function:
        holders = [f for f in log_reader._functions(_tree(path)) if f.lineno <= int(line) <= f.end_lineno]
        function = max(holders, key=lambda f: f.lineno).name if holders else "<module>"
    return item, where, f"{path} {function}"


def _spellings(found: list[str], counted: bool) -> list[tuple[str, set[str]]]:
    """Each finding with its keys. With `counted`, the second finding of one name in a file is
    "path name #2", so one allowance never covers both."""
    out, seen = [], {}
    for item in found:
        item_, where, name = _keys(item)
        seen[name] = seen.get(name, 0) + 1
        if counted and seen[name] > 1:
            name = f"{name} #{seen[name]}"
        out.append((item, {item_, where, name}))
    return out


def _beyond(found: list[str], allowed: dict[str, str], counted: bool = False, whole_file: bool = False) -> list[str]:
    """The findings no key of `allowed` names. Only with `whole_file` does a bare path cover its file."""
    return [
        item
        for item, keys in _spellings(found, counted)
        if not (keys | ({item.split(":")[0]} if whole_file else set())) & set(allowed)
    ]


def _stale(allowed: dict[str, str], *found: list[str], whole_file: bool = False, counted: bool = False) -> list[str]:
    """The keys of `allowed` that name none of the findings. Each list is counted on its own."""
    keys = {key for one in found for _, spelled in _spellings(one, counted) for key in spelled}
    if whole_file:
        keys |= {item.split(":")[0] for one in found for item in one}
    return sorted(set(allowed) - keys)


def _install_is_named() -> bool:
    return log_reader.install_names_wrapper(ROOT, FILES, INSTALL, INSTALL_ARGUMENT, LOGGING_WRAPPERS)


def _covered() -> list[str]:
    """The entries the wrapper installed by a call logs for."""
    if not INSTALL or not _install_is_named():
        return []
    return log_reader.covered_by_install(ROOT, FILES, ENTRY_DECORATORS, INSTALL, INSTALL_ARGUMENT)


def _unlogged_decorated() -> list[str]:
    found = log_reader.unlogged_entries(ROOT, FILES, ENTRY_DECORATORS, LOGGED_DECORATORS, line_writers=LINE_WRITERS)
    return [item for item in found if item not in _covered()]


def _unlogged_registered() -> list[str]:
    return log_reader.unlogged_registered(ROOT, FILES, REGISTRARS, LOGGING_WRAPPERS, line_writers=LINE_WRITERS)


def _unlogged_entries() -> list[list[str]]:
    """Every entry with no line, one list for each form, as its own test reads it."""
    return [
        _unlogged_decorated(),
        log_reader.unlogged_mains(ROOT, FILES, line_writers=LINE_WRITERS),
        _unlogged_registered(),
        log_reader.unlogged_http_handlers(ROOT, FILES, LOGGED_DECORATORS, line_writers=LINE_WRITERS),
    ]


@functools.cache
def _outside_calls() -> list[str]:
    return log_reader.unlogged_outside_calls(ROOT, FILES, LOGGED_DECORATORS, line_writers=LINE_WRITERS)


def _quiet_named() -> list[str]:
    """The named line writers, wrappers and logged decorators that write no line, or are not in the project.

    A line writer writes on every call that succeeds. A wrapper or a logged decorator writes on every
    call of what it wraps, not only while it wraps. Every definition of a name must do so.
    """
    # The switch's own `start` is another function of that name: logs.start calls it, then writes the line.
    ours = [f for f in FILES if not f.endswith("log_switch.py")]
    return log_reader.quiet_named(ROOT, ours, LINE_WRITERS, LOGGING_WRAPPERS | LOGGED_DECORATORS)


@functools.cache  # a scan of every file, and the allowance test asks several times
def _sinks(allowed: frozenset[str]) -> list[str]:
    return log_reader.unbounded_sinks(ROOT, FILES, bounded_by=BOUNDING_HELPERS, allowed=allowed,
                                      capped_by_call=CAPPED_BY_CALL)  # fmt: skip


# --- static: read from disk ---------------------------------------------------------------------


def test_the_reader_saw_the_project():
    """A scan that read nothing passes everything."""
    assert FILES, "no product file was read"
    assert any(log_reader._functions(_tree(f)) for f in FILES), "no function was read in any product file"


def test_the_product_logs_at_all():
    assert any(log_reader.log_calls(_tree(f), LINE_WRITERS) for f in FILES), "no log call in the project"


def test_every_module_has_a_logger():
    found = log_reader.modules_without_logger(ROOT, FILES, line_writers=LINE_WRITERS)
    assert _beyond(found, NO_LOGGER_NEEDED, whole_file=True) == []


def test_no_log_call_builds_its_message_early():
    """An f-string, `%`, `+` or `.format` in a log call is paid even when the level is off."""
    assert log_reader.eager_log_calls(ROOT, FILES) == []


def test_nothing_prints_to_stdout():
    assert _beyond(log_reader.prints(ROOT, FILES), PRINTS_TO_STDOUT, whole_file=True) == []


def test_nothing_turns_logging_off():
    assert log_reader.disable_calls(ROOT, FILES) == []
    assert _beyond(log_reader.propagate_off(ROOT, FILES), PROPAGATE_OFF) == []


# No decorator marks an entry point here.


# A program entry: an `if __name__ == "__main__":` guard.
def test_every_program_writes_a_line():
    assert log_reader.main_programs(ROOT, FILES), "no __main__ guard was found"
    found = log_reader.unlogged_mains(ROOT, FILES, line_writers=LINE_WRITERS)
    assert _beyond(found, UNLOGGED_ENTRIES, counted=True) == []


# A server class with `do_GET` and like methods.
def test_every_http_handler_writes_a_line():
    assert log_reader.http_handlers(ROOT, FILES), "no HTTP handler method was found"
    found = log_reader.unlogged_http_handlers(ROOT, FILES, LOGGED_DECORATORS, line_writers=LINE_WRITERS)
    assert _beyond(found, UNLOGGED_ENTRIES, counted=True) == []


def test_each_named_line_writer_and_wrapper_writes_a_line():
    assert _quiet_named() == []


def test_no_error_is_swallowed_without_a_line():
    found = log_reader.unlogged_handlers(ROOT, FILES, line_writers=LINE_WRITERS)
    assert _beyond(found, SILENT_BY_DESIGN, counted=True) == []


def test_every_call_out_of_the_process_writes_a_line():
    assert _beyond(_outside_calls(), QUIET_OUTSIDE_CALLS, counted=True) == []


def test_logging_is_set_up_once_in_each_program():
    """One setup needs no allowance. With more, SETUPS names the program of each, one setup apiece."""
    found = log_reader.program_setups(ROOT, FILES)
    assert len(set(SETUPS.values())) == len(SETUPS), "SETUPS names one setup per program: two name the same one"
    if len(found) > 1:
        assert _beyond(found, SETUPS, whole_file=True) == [], "name in SETUPS the program each setup belongs to"
    for key in SETUPS:
        assert len([item for item in found if key in (*_keys(item), item.split(":")[0])]) <= 1, (key, found)


def test_no_log_file_grows_without_a_bound():
    assert _sinks(frozenset(APPENDS_ALLOWED)) == []


def test_the_level_and_switch_settings_are_named_in_code():
    named = log_reader.level_settings(ROOT, FILES)
    missing = [s for s in (LEVEL_SETTING, SWITCH_SETTING) if not log_reader.names_setting(named, s)]
    assert missing == [], named


def test_the_level_and_switch_settings_are_named_in_the_readme():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert LEVEL_SETTING in readme and SWITCH_SETTING in readme, "the README must say how to flip the level"


def test_every_allowance_is_still_true():
    modules = log_reader.modules_without_logger(ROOT, FILES, line_writers=LINE_WRITERS)
    handlers = log_reader.unlogged_handlers(ROOT, FILES, line_writers=LINE_WRITERS)
    assert _stale(NO_LOGGER_NEEDED, modules, whole_file=True) == []
    assert _stale(PRINTS_TO_STDOUT, log_reader.prints(ROOT, FILES), whole_file=True) == []
    assert _stale(PROPAGATE_OFF, log_reader.propagate_off(ROOT, FILES)) == []
    assert _stale(UNLOGGED_ENTRIES, *_unlogged_entries(), counted=True) == []
    assert _stale(SILENT_BY_DESIGN, handlers, counted=True) == []
    assert _stale(QUIET_OUTSIDE_CALLS, _outside_calls(), counted=True) == []
    assert _stale(SETUPS, log_reader.program_setups(ROOT, FILES), whole_file=True) == []
    allowed = frozenset(APPENDS_ALLOWED)
    assert [key for key in sorted(allowed) if _sinks(allowed - {key}) == _sinks(allowed)] == []
    reasons = [*NO_LOGGER_NEEDED.values(), *PRINTS_TO_STDOUT.values(), *PROPAGATE_OFF.values()]
    reasons += [*UNLOGGED_ENTRIES.values(), *SILENT_BY_DESIGN.values(), *QUIET_OUTSIDE_CALLS.values()]
    reasons += [*SETUPS.values(), *APPENDS_ALLOWED.values(), *BESIDE_THE_LOG.values()]
    assert all(reasons), "each allowance names its reason"


# --- content: one real operation, no switch -------------------------------------------------------


@pytest.fixture
def logging_set_up(tmp_path, monkeypatch):
    """The project's own setup on a fresh root logger, so lines are read as its handlers render them."""
    monkeypatch.setenv(SWITCH_SETTING, str(tmp_path / "switch"))  # no test reads a live switch
    with log_checks.fresh_root():
        _set_up_logging()
        yield


def test_no_secret_or_message_text_reaches_a_line_at_debug(logging_set_up, surface):
    log_checks.no_canary(surface.operation, PACKAGE)


def test_no_single_argument_reaches_a_line_at_debug(logging_set_up, surface):
    log_checks.no_argument_reaches_a_line(surface.run, surface.names, PACKAGE, others=surface.others)


def test_no_secret_reaches_stderr_when_a_line_cannot_be_written(logging_set_up, surface):
    log_checks.no_canary_on_sink_failure(surface.operation, logger_name=PACKAGE)


def test_an_input_cannot_forge_a_log_line(logging_set_up, surface):
    log_checks.one_record_per_input(lambda text: surface.operation((text,) * 4), PACKAGE)


def test_a_key_cannot_forge_a_log_line(logging_set_up, tmp_path):
    """A board key is a name, not a secret: a refused one is logged, quoted and cut short."""
    surface = _daemon(tmp_path)
    log_checks.one_record_per_input(lambda text: surface.run(key=text, reason="r", source="s"), PACKAGE)


def test_a_refused_reply_cannot_forge_a_line_or_leak_in_the_history_log(logging_set_up, tmp_path):
    """The recorder logs that a poll failed, never the daemon's own words."""
    def poll(inputs):
        for text in inputs:
            client = mock.Mock()
            client.call.side_effect = history.ClientError(text)
            history.Feature(client, str(tmp_path / "ring"), 1 << 20).poll_once()

    log_checks.no_canary(poll, PACKAGE)
    log_checks.one_record_per_input(lambda text: poll((text,)), PACKAGE)


@pytest.mark.parametrize("fault", ["request crashes", "plugin will not load", "plugin faults", "config is not JSON"])
def test_a_real_fault_is_a_warning_with_the_level_left_alone(logging_set_up, fault, tmp_path):
    """An operator who never touched the switch must see these. A line at DEBUG alone hides them."""
    broken = tmp_path / "plugins" / "broken"
    broken.mkdir(parents=True)
    rig = Rig(str(tmp_path), manage=["fan/pwm1"], targets={"fan/pwm1": 90})
    rig.core.tick()
    with log_checks.rendered(PACKAGE, "%(levelname)s %(message)s", logging.WARNING) as seen:
        if fault == "request crashes":
            with mock.patch.object(rig.core, "status", side_effect=RuntimeError("bug")):
                api.Api(rig.core).reply('{"op": "status"}', 0, 0)
        elif fault == "plugin will not load":
            (broken / "__init__.py").write_text("raise RuntimeError('bug')\n", encoding="utf-8")
            Rig(str(tmp_path))
        elif fault == "plugin faults":
            rig.fan().faults.add("read")
            rig.core.tick()
        else:
            Path(rig.path).write_text("{", encoding="utf-8")
            rig.core.tick()
    assert seen.getvalue(), f"{fault}: no line at WARNING or above"


def test_a_full_disk_does_not_fail_the_operation(logging_set_up, surface):
    log_checks.survives_broken_sink(lambda: surface.operation(("a", "b", "c", "d")), PACKAGE)


# A stdio server only.
def test_stdout_holds_only_protocol_messages_at_debug(tmp_path):
    argv, stdin, env = _stdio(tmp_path / "switch")
    log_checks.stdout_is_protocol_only(argv, stdin, env, canaries=log_checks.CANARIES)


# The MCP server is hand written, with no protocol library whose lines could reach stderr.


# --- switch: the level flip on the real switch ----------------------------------------------------


@pytest.fixture
def switch(tmp_path, monkeypatch):
    """The project's own switch, pointed at a file in tmp_path. Returns (re-read call, file, advance, clock)."""
    path = tmp_path / "switch"
    monkeypatch.setenv(SWITCH_SETTING, str(path))
    with log_checks.fresh_root():
        check, advance, clock = _fit_switch(path)
        yield check, path, advance, clock


# The level flip, form one. A program that lives under a second leaves this out.
def test_debug_flips_on_and_off_with_no_restart(switch):
    check, path, _advance, _clock = switch
    log_checks.flips_without_restart(check, path, PACKAGE, poke=lambda: _mcp().operation(("a", "b", "c", "d")))


@pytest.mark.parametrize("child", ["daemon", "bridge"])
def test_a_running_process_flips_from_outside(child, short_folder):
    path = short_folder / "switch"
    start, poke = {"daemon": _daemon_child, "bridge": _bridge_child}[child](short_folder, path)
    log_checks.flips_in_a_child(start, poke, path)


# The level flip, form two: a hook or CLI, where each start reads the switch. A long-running service
# with no such program leaves this out.
def test_the_next_start_reads_the_switch(tmp_path):
    path = tmp_path / "switch"
    argv, env, stdin = _program(path)
    log_checks.next_start_reads_the_switch(argv, env, path, stdin=stdin)


def test_each_start_writes_one_audit_line(tmp_path):
    path = tmp_path / "switch"
    argv, env, stdin = _program(path)
    log_checks.each_start_writes_one_audit_line(argv, env, path, stdin=stdin)


def test_no_switch_value_silences_a_warning_or_an_error(switch):
    check, path, _advance, _clock = switch
    log_checks.never_silences_errors(check, path, PACKAGE)


def test_a_bare_switch_line_stays_in_the_package(switch):
    check, path, _advance, _clock = switch
    log_checks.bare_debug_stays_in_the_package(check, path, PACKAGE)


def test_a_switch_line_cannot_move_a_library_the_product_did_not_list(switch):
    check, path, _advance, _clock = switch
    log_checks.refuses_an_unlisted_logger(check, path, PACKAGE, LISTED_LIBRARIES)


def test_a_raised_level_reverts_by_itself(switch):
    check, path, advance, clock = switch
    log_checks.reverts_by_itself(check, path, advance, PACKAGE, clock=clock)


# --- bounded: no log grows for ever ---------------------------------------------------------------
# One inner block for each way a log is bounded. Delete the ones this product does not have, their
# constants and fit functions included.
#
# A product with no log file of its own, such as a library or a stdio server whose client holds its
# stderr, deletes the other inner blocks and KEEPS "bounded: no log file". Its README then holds
# this sentence: This program writes no log file of its own.
# A product that has a log file deletes the "bounded: no log file" block.


# The daemon and the history recorder append to files of their own: APPENDS_ALLOWED names what caps each.


def test_the_journal_stays_bounded(tmp_path):
    folder = tmp_path / "logs"
    cap, line = 4096, 700  # a journal is moved aside at the first line past its cap, so a file may hold one line more
    core = _core(tmp_path, journal=str(folder / "journal.jsonl"), journal_max_bytes=cap)

    def write(lines):
        for text in lines:
            core._journal("refused", key="fan/pwm1", reason=text[:500], source="test")

    log_bounds.stays_bounded(write, folder, cap + line, keep=1)


def test_the_history_ring_stays_bounded(tmp_path):
    folder, cap = tmp_path / "ring", 65536
    ring = history.Feature(None, str(folder), cap)

    def write(lines):
        for text in lines:
            ring.append((text + "\n").encode())

    log_bounds.stays_bounded(write, folder, cap // 8 + 1024, keep=8)


# The bounds are config fields and flags, not environment settings.


# No logging handler owns a file: every line goes to stderr.


# Every program writes stderr, and under its unit that is the systemd journal.
# The web server writes stderr too, and there the container's log driver holds it.
UNITS = {
    "packaging/journald-boardctl.conf": "journald",
    "userspace/boardctl/web/app/compose.yaml": "compose",
}  # each path from the root


@pytest.mark.parametrize("unit", UNITS)
def test_the_supervisor_bounds_the_log(unit):
    found = log_bounds.config_bounds((ROOT / unit).read_text(encoding="utf-8"), UNITS[unit])
    assert [(one.paths, one.missing) for one in found if one.missing] == []


# --- the real programs, on fakes ------------------------------------------------------------------


class Surface(NamedTuple):
    """One program's way in. `operation(inputs)` drives it with four texts, `run(**arguments)` with named ones."""

    operation: Callable
    run: Callable
    names: tuple
    others: dict


def _set_up_logging():
    logs.start("test")


@pytest.fixture
def short_folder():
    """A unix socket's path must stay under 104 bytes, which tmp_path does not promise."""
    with tempfile.TemporaryDirectory(prefix="bl", dir="/tmp") as folder:
        yield Path(folder)


@pytest.fixture(params=["daemon", "bridge", "mcp"])
def surface(request, tmp_path):
    if request.param == "bridge":
        with _bridge() as served:
            yield served
    else:
        yield {"daemon": lambda: _daemon(tmp_path), "mcp": _mcp}[request.param]()


def _core(folder, **config):
    return Rig(str(folder), **config).core


def _daemon(folder):
    """The daemon's socket API: a set, a clear, a plugin call and a line that is not JSON."""
    core = _core(folder, manage=["fan/pwm1"], targets={"fan/pwm1": 90})
    core.tick()
    socket_api = api.Api(core, may_write=lambda uid, gid: True)

    def ask(**request):
        return socket_api.reply(json.dumps(request), 1000, 1000)

    def run(key="fan/pwm1", reason="plain", source="plain"):
        ask(op="set", key=key, value=100, reason=reason)
        ask(op="clear", key="fan/pwm1", reason=reason)
        ask(op="plugin", name="fan", enabled=True, reason=reason)
        ask(op=source, extra=source)
        socket_api.reply("{" + source, 1000, 1000)
        core.tick()

    def operation(inputs):
        for text in inputs:
            run(reason=text, source=text)

    return Surface(operation, run, ("reason", "source"), {})


@contextlib.contextmanager
def _bridge():
    """The web bridge on a loopback port, with a fake vault and no daemon behind it."""
    bearer = "test-bearer-0123456789"
    store = FakeStore({bridge.PASSKEY_ENTRY: {"credentials": []}})
    server = bridge.Server(bridge.Bridge(bearer, "/tmp/boardctl-no-such.sock", store), (bridge.HOST, 0))
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    port = server.server_address[1]

    def ask(method, path, body, auth=f"Bearer {bearer}"):
        client = http.client.HTTPConnection(bridge.HOST, port, timeout=10)
        try:
            client.request(method, path, json.dumps(body), {"Authorization": auth})
            client.getresponse().read()
        finally:
            client.close()

    def run(token="plain", credential="plain", field="plain", path="plain", auth="plain"):
        ask("POST", "/auth/enroll-check", {"enroll_token": token})
        ask("POST", "/auth/credentials", {"enroll_token": token, "credential": {
            "id": credential, "publicKey": credential, "counter": 1, "transports": [credential]}})
        ask("POST", "/auth/counter", {"id": credential, "counter": 2})
        ask("POST", "/api", {"op": "set", "key": field, "value": 1, "reason": field})
        ask("POST", "/api", {"op": field})
        ask("POST", "/history", {"keys": [field], "since": field})
        ask("GET", "/enroll?t=" + quote(path), {})
        ask("GET", "/config", {}, auth=f"Bearer {quote(auth)}")

    def operation(inputs):
        for text in inputs:
            run(text, text, text, text, text)

    try:
        yield Surface(operation, run, ("token", "credential", "field", "path", "auth"), {})
    finally:
        server.shutdown()
        server.server_close()
        thread.join(10)


def _mcp_lines(text):
    """The MCP requests that carry a text: in a tool's name, its arguments, a method and a line that is not JSON."""
    def call(**params):
        return json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params})

    return [
        call(name=text, arguments={text: text}),
        call(name="boardctl_get", arguments={"key": text}),
        call(name="boardctl_set", arguments={"key": text, "value": 1, "reason": text, "confirmed": True}),
        call(name="boardctl_set", arguments={"key": text, "value": text}),
        json.dumps({"jsonrpc": "2.0", "id": text, "method": text}),
        "{" + json.dumps(text),
    ]


def _mcp():
    """The MCP server's own line handler, with no daemon behind it."""
    def run(text="plain"):
        for line in _mcp_lines(text):
            mcp_server.serve_line(line.encode(), "/tmp/boardctl-no-such.sock")

    def operation(inputs):
        for text in inputs:
            run(text)

    return Surface(operation, run, ("text",), {})


def _stdio(switch_file: Path):
    argv = [sys.executable, "-m", "userspace.boardctl.mcp.server", "--socket", "/tmp/boardctl-no-such.sock"]
    texts = (*log_checks.CANARIES, f"x\n{log_checks.FORGED}")
    stdin = "\n".join(line for text in texts for line in _mcp_lines(text)) + "\n"
    env = {LEVEL_SETTING: "DEBUG", SWITCH_SETTING: str(switch_file), "PYTHONPATH": str(ROOT)}
    return argv, stdin, env


def _program(switch_file: Path):
    """A program that ends with its input, such as the MCP server or the command line, reads the switch at start."""
    argv, _stdin, env = _stdio(switch_file)
    return argv, {**env, LEVEL_SETTING: "INFO"}, json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}) + "\n"


def _fit_switch(switch_file: Path):
    logs.start("test")
    own, now = logs._switch, [time.time()]
    own.clock = lambda: now[0]
    return logs.check, lambda seconds: now.__setitem__(0, now[0] + seconds), lambda: now[0]


def _child_env(switch_file: Path):
    """No vault: a daemon told of none reads its own config file."""
    env = {k: v for k, v in os.environ.items() if k not in ("NVAULT_CONFIG", LEVEL_SETTING)}
    return {**env, SWITCH_SETTING: str(switch_file)}


def _popen(argv, switch_file: Path):
    return subprocess.Popen([sys.executable, *argv], cwd=ROOT, env=_child_env(switch_file), text=True,
                            start_new_session=True, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                            stderr=subprocess.PIPE)  # fmt: skip


def _until_it_answers(ask):
    end = time.monotonic() + 20
    while True:
        try:
            return ask()
        except OSError:
            assert time.monotonic() < end, "the program never answered"
            time.sleep(0.02)


def _daemon_child(folder: Path, switch_file: Path):
    """The daemon's own entry point on fake plugins. A plugin switched on writes its journal line at INFO."""
    rig = Rig(str(folder), write_group=grp.getgrgid(os.getgid()).gr_name)

    def ask():
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
            peer.settimeout(10)
            peer.connect(rig.doc["socket"])
            peer.sendall(b'{"op": "plugin", "name": "fan", "enabled": true, "persist": false}\n')
            assert json.loads(peer.makefile().readline())["ok"]

    argv = ["-m", "userspace.boardctl.core", "--config", rig.path]
    return lambda: _popen(argv, switch_file), lambda: _until_it_answers(ask)


# The bridge as its guard starts it, but for the vault: it never serves without one it can read.
_BRIDGE = """
import sys
from userspace.boardctl import logs
from userspace.boardctl.web import bridge
from userspace.boardctl.web.test_bridge import FakeStore
logs.start("web-bridge", daemon=True)
bridge.run_serve("/tmp/boardctl-no-such.sock", sys.argv[1], int(sys.argv[2]), FakeStore())
"""


def _bridge_child(folder: Path, switch_file: Path):
    """The bridge as a process. A request with no bearer is refused with a line at INFO."""
    with socket.socket() as free:
        free.bind((bridge.HOST, 0))
        port = free.getsockname()[1]

    def ask():
        client = http.client.HTTPConnection(bridge.HOST, port, timeout=10)
        try:
            client.request("GET", "/config")
            assert client.getresponse().status == 401
        finally:
            client.close()

    argv = ["-c", _BRIDGE, str(folder / "token"), str(port)]
    return lambda: _popen(argv, switch_file), lambda: _until_it_answers(ask)
