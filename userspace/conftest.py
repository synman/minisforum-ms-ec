"""No test may touch the live board. The product's defaults are live: root "/", the daemon's socket and the web bridge's
port. A fixture that drops its temp root or socket would reach them on the board's own host, so any such touch fails the
test that made it. The guard sees this process only, not a daemon a test starts as a child. A test that leaves NVAULT_CONFIG
changed fails too: the product binds it once a process, so the next test in that worker would be refused its own vault."""
import os
import sys
from unittest import mock

import pytest

LIVE_WRITES = ("/sys/", "/proc/", "/dev/", "/etc/", "/run/", "/opt/boardctl", "/var/lib/boardctl")
HARMLESS = ("/dev/null", "/dev/tty", "/dev/fd/", "/dev/ptmx", "/dev/pts/")
BRIDGE_PORT = 8791
_touched = []


def live_address(address):
    """Why a connect to this address is live, or None. A temp Unix socket and a loopback test port are not."""
    if isinstance(address, bytes):
        address = os.fsdecode(address)
    if isinstance(address, str):
        return f"the live socket {address}" if address.startswith(("/run/", "/var/run/")) else None
    host, port = address[0], address[1]
    if host not in ("127.0.0.1", "::1", "localhost"):
        return f"the network address {host}:{port}"
    return f"the live bridge port {port}" if port == BRIDGE_PORT else None


def live_write(path, mode, flags):
    """Why this open writes to the live board, or None."""
    if not isinstance(path, (str, bytes)):
        return None  # a descriptor that is already open
    writes = any(c in mode for c in "wax+") if isinstance(mode, str) else flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT)
    path = os.fsdecode(path)
    if writes and path.startswith(LIVE_WRITES) and not path.startswith(HARMLESS):
        return f"a write to {path}"
    return None


def _hook(event, args):
    if event == "open":
        why = live_write(*args)
    elif event == "socket.connect":
        why = live_address(args[1])
    else:
        return
    if why:
        _touched.append(why)
        raise PermissionError(f"a test reached {why}")


sys.addaudithook(_hook)


@pytest.fixture(autouse=True)
def no_live_board():
    del _touched[:]
    vault = os.environ.get("NVAULT_CONFIG")
    with mock.patch.dict(os.environ):  # put back in any case, so only the test that left it fails
        yield
        left = os.environ.get("NVAULT_CONFIG")
    assert left == vault, f"this test left NVAULT_CONFIG as {left}"
    assert not _touched, f"this test reached the live board: {_touched[:3]}"  # also when the product swallowed the error
