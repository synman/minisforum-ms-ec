"""The guard in conftest.py: each live touch is refused, and what tests need still works."""
import os
import socket

import pytest

from . import conftest as guard


def refused(call):
    with pytest.raises(PermissionError, match="a test reached"):
        call()
    assert guard._touched, "the guard kept no record, so a product that swallows the error would hide it"
    del guard._touched[:]


@pytest.mark.parametrize("path", ["/sys/class/hwmon/hwmon0/pwm1", "/run/boardctl/state.json", "/etc/boardctl/config.json",
                                  "/var/lib/boardctl/last-good.json", "/dev/ms_ec"])
def test_a_write_to_the_live_board_is_refused(path):
    refused(lambda: open(path, "w"))
    refused(lambda: os.open(path, os.O_WRONLY))


def test_the_live_socket_the_bridge_port_and_the_network_are_refused():
    for family, address in ((socket.AF_UNIX, "/run/boardctl/boardctl.sock"), (socket.AF_INET, ("127.0.0.1", 8791)),
                            (socket.AF_INET, ("192.0.2.1", 80))):
        with socket.socket(family) as sock:
            sock.settimeout(1)
            refused(lambda: sock.connect(address))


def test_a_temp_file_a_loopback_port_and_a_read_still_work(tmp_path):
    (tmp_path / "x").write_text("1")
    with open(os.devnull, "w") as null:
        null.write("x")
    with socket.create_server(("127.0.0.1", 0)) as server, socket.create_connection(server.getsockname()):
        pass
    assert guard.live_write("/proc/stat", "r", 0) is None
    assert guard._touched == []
