"""The one logging setup of every boardctl program: lines on stderr, and a level that changes with no restart.

A program calls start() from its `__main__` guard, so importing or testing a module never sets logging up. Every module
logs under "boardctl", such as "boardctl.core" or "boardctl.amt". BOARDCTL_LOG_LEVEL is the level at start.
BOARDCTL_LOG_SWITCH names the switch file that changes it live; the units set /etc/boardctl/log-switch, so one file moves
every daemon. log_switch.py holds the file's rules, and is the testing kit's file byte for byte.
"""
import logging
import threading

from .log_switch import Switch

log = logging.getLogger("boardctl.logs")

CHECK_S = 2.0  # a daemon looks at the switch file this often: one stat
_switch = None


def start(program, daemon=False, stream=None):
    """Set logging up for this process. A daemon says it started at INFO and follows the switch file on its own thread.
    A command run by hand reads the file once, and stays quiet at INFO."""
    global _switch
    _switch = Switch("BOARDCTL", package="boardctl").start(stream)
    log.log(logging.INFO if daemon else logging.DEBUG, "start program=%s", program)
    if daemon:
        threading.Thread(target=_follow, name="log-switch", daemon=True).start()


def check():
    """Apply the switch file now, if logging was started."""
    if _switch is not None:
        _switch.check(force=True)


def _follow(wait=threading.Event().wait):
    while not wait(CHECK_S):
        check()
