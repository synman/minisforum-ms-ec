"""Boot stamps for saved priors, a frozen leaf: stdlib only, no state, no I/O at import.

RAPL, NVML, the xe GT window and cap, i915 RPS and cpufreq all reset at boot, so a saved prior written in another boot
names a gone state. An on-box setter stamps its saved file with the boot id and drops the entries of another boot."""
import logging
import os

log = logging.getLogger("boardctl.bootid")

BOOT_ID = os.path.join("proc", "sys", "kernel", "random", "boot_id")
BOOT_KEY = "_boot_id"


def boot_id(root):
    try:
        with open(os.path.join(root, BOOT_ID)) as f:
            return f.read().strip()
    except OSError as err:
        log.debug("boot id not read error=%s", type(err).__name__)
        return None


def stamped(root, saved):
    """The saved dict with this boot's id added; unchanged when the boot id cannot be read."""
    boot = boot_id(root)
    return saved if boot is None else {**saved, BOOT_KEY: boot}


def checked(root, doc):
    """(entries, stale): the entries without the stamp, or ({}, True) when the doc was written in another boot."""
    boot = boot_id(root)
    if boot is not None and doc.get(BOOT_KEY) != boot:
        return {}, True
    return {k: v for k, v in doc.items() if k != BOOT_KEY}, False
