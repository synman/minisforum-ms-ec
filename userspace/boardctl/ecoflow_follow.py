"""Give a second EcoFlow station the same storm rule as the one boardctl drives.

Every POLL_S it reads boardctl's upsplan/want_full (1 for a storm or a calibration) and holds the station to it:
charge limit 100 or 60, and the battery feeding its loads while its charge is above the limit. With want_full
unreadable, or on stop, the station is put back on wall power and its limit is left alone.

usage: python3 -m userspace.boardctl.ecoflow_follow <station serial>
"""
import logging
import signal
import subprocess
import sys
import threading

from userspace.boardctl import logs
from userspace.boardctl.plugins.ecoflow.appapi import AppApi, AppApiError, device_readings, vault_credentials
from userspace.boardctl.plugin import OwnerActive

log = logging.getLogger("boardctl.ecoflow_follow")
NORMAL, FULL, POLL_S = 60, 100, 60


def want_full():
    """1 or 0 from boardctl, or None when it cannot be read."""
    try:
        out = subprocess.run([sys.executable, "-m", "userspace.boardctl.cli", "get", "upsplan/want_full"],
                             capture_output=True, text=True, timeout=20, check=True).stdout.split()
        value = {"0": 0, "1": 1}.get(out[1])
    except (subprocess.SubprocessError, OSError, IndexError) as err:
        log.warning("could not read upsplan/want_full: %s", err)
        return None
    log.debug("read upsplan/want_full=%s", value)
    return value


def plan(want, dev):
    """The (setting, value) sends that bring the station to the rule. The limit goes first."""
    cap, soc, bypass = dev.get("max_charge_soc"), dev.get("soc_percent"), dev.get("grid_bypass_disabled")
    if want is None:
        return [("grid_bypass_disabled", 0)] if bypass != 0 else []
    target = FULL if want else NORMAL
    out = [("max_charge_soc", target)] if cap != target else []
    drain = 1 if soc is not None and soc > target else 0
    if bypass != drain:
        out.append(("grid_bypass_disabled", drain))
    return out


def tick(api, sn, want):
    online, quotas = api.read_quotas(sn)
    if not online:
        log.warning("station offline")
        return
    for setting, value in plan(want, device_readings(online, quotas)):
        result = api.set_setting(sn, setting, value)
        log.info("set %s=%s confirmed=%s want_full=%s", setting, value, result["confirmed"], want)


def main(argv):
    sn, stop = argv[1], threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    api = AppApi(vault_credentials)
    log.info("following upsplan/want_full")
    while not stop.is_set():
        try:
            tick(api, sn, want_full())
        except (AppApiError, OwnerActive) as err:
            log.warning("tick failed: %s", err)
        stop.wait(POLL_S)
    try:
        tick(api, sn, None)
    except (AppApiError, OwnerActive) as err:
        log.warning("could not restore wall power: %s", err)
    api.close()


if __name__ == "__main__":
    logs.start("ecoflow_follow", daemon=True)
    main(sys.argv)
