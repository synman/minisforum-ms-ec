#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0
"""ms_ec_ctl: a safe getter/setter for the four ms_ec fan channels (MS-02 Ultra); stdlib only, and the log setup in boardctl/.
Commands: get [--json] | set CH VALUE | auto CH|all | param NAME VALUE.  CH is 1-4 or cpu, sys1, sys2, pcie.
The stock value comes from /etc/ms-ec/fanctl.json, else from the stock pwm reading saved at takeover (README).
It is shown as "stock" in a set's result, never enforced: a set below it is written as asked."""
import argparse
import errno
import json
import logging
import os
import re
import sys
import time

log = logging.getLogger("boardctl.ms_ec_ctl")

NAMES = ("cpu", "sys1", "sys2", "pcie")
FAN_INPUT = {"cpu": 1, "sys1": 2, "sys2": 3}  # pcie has no tach
TEMPS = (("cpu", 1), ("board", 2), ("board2", 3))
PARAMS = {"allow_write": (0, 1), "watchdog_s": (5, 300), "verify_ms": (500, 10000)}
PENDING_MSG = "a firmware restore is owed on this fan and the module is retrying it; wait, or check dmesg"
STILL_OWED_MSG = "the firmware restore failed and is still owed; the module retries it every 10 s, check dmesg"
NO_RETRY_MSG = ("allow_write is 0, so this did not retry the restore; the module still retries it every 10 s, "
                "or write allow_write 0 again to retry now")
ERRNO_MSG = {
    errno.EPERM: "refused by the module: allow_write is 0",
    errno.EBUSY: "the channel is in firmware control; switch it to manual first",
    errno.EIO: "fan did not follow the fixed duty; back to the firmware",
    errno.EACCES: "permission denied; run as root",
    errno.ENODEV: "the module is shutting down",
    errno.EINVAL: "the module rejected the value",
}


class CtlError(Exception):
    pass


def parse_int(text, what, lo, hi):
    s = str(text).strip()
    if not re.fullmatch(r"[0-9]{1,6}", s) or not lo <= int(s) <= hi:
        raise CtlError(f"{what} must be an integer {lo}-{hi}, got {text!r}")
    return int(s)


class Ctl:
    def __init__(self, hwmon_root="/sys/class/hwmon", params="/sys/module/ms_ec/parameters",
                 conf="/etc/ms-ec/fanctl.json", takeover="/run/ms-ec/takeover.json",
                 live_floor="/run/ms-ec/floor.json"):
        self.hwmon_root, self.params, self.conf, self.takeover = hwmon_root, params, conf, takeover
        self.live_path = live_floor

    # ---- sysfs access: the only writes go through _put ----
    def hwmon(self):
        try:
            names = sorted(os.listdir(self.hwmon_root))
        except OSError as e:
            log.debug("hwmon folder not listed error=%s", type(e).__name__)
            names = []
        for d in names:
            try:
                with open(os.path.join(self.hwmon_root, d, "name")) as f:
                    if f.read().strip() == "ms_ec":
                        return os.path.join(self.hwmon_root, d)
            except OSError as e:
                log.debug("hwmon name not read error=%s", type(e).__name__)
                continue
        raise CtlError("no ms_ec hwmon device found; is the module loaded?")

    def _num(self, path):
        try:
            with open(path) as f:
                return int(f.read().strip())
        except (OSError, ValueError) as e:
            log.debug("file holds no number path=%s error=%s", path, type(e).__name__)
            return None

    def _put_raw(self, path, text):
        with open(path, "w") as f:
            f.write(text)

    def _put(self, path, text):
        try:
            self._put_raw(path, text)
        except OSError as e:
            base = os.path.basename(path)
            owed = base.startswith("pwm") and self._num(re.sub(r"(pwm\d)(_enable)?$", r"\1_enable", path)) == 1
            if owed and base.endswith("_enable") and text == "2":  # a restore ran, or allow_write 0 stopped it
                why = NO_RETRY_MSG if e.errno == errno.EPERM else STILL_OWED_MSG
            elif owed and e.errno == errno.EBUSY:
                why = PENDING_MSG
            else:
                why = ERRNO_MSG.get(e.errno) or (os.strerror(e.errno) if e.errno else str(e))
            raise CtlError(f"writing {os.path.basename(path)}: {why}") from e

    def param(self, name):
        try:
            with open(os.path.join(self.params, name)) as f:
                raw = f.read().strip()
        except OSError as e:
            log.debug("module parameter not read name=%s error=%s", name, type(e).__name__)
            return None
        if name == "allow_write":  # a kernel bool reads back as Y or N
            return {"Y": 1, "N": 0, "1": 1, "0": 0}.get(raw)
        return int(raw) if raw.isdigit() else None

    # ---- channels and values ----
    @staticmethod
    def channel(arg):
        a = str(arg).strip().lower()
        if a in NAMES:
            return NAMES.index(a) + 1
        if a in ("1", "2", "3", "4"):
            return int(a)
        raise CtlError(f"unknown channel {arg!r}; use 1-4 or {', '.join(NAMES)}")

    # ---- floor ----
    def conf_floor(self, name):
        try:
            with open(self.conf) as f:
                data = json.load(f)
        except FileNotFoundError:
            log.debug("no stock conf path=%s", self.conf)
            return None
        except (OSError, ValueError) as e:
            raise CtlError(f"cannot read {self.conf}: {e}")
        floors = data.get("floor") if isinstance(data, dict) else None
        if floors is None:
            return None
        v = floors.get(name) if isinstance(floors, dict) else False
        if v is None:
            return None
        if v is False or isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= 255:
            raise CtlError(f"{self.conf}: floor for {name} must be an integer 0-255")
        return v

    def live_floor(self, i):
        """The floor boardctl's ec plugin published for channel i, if the file is readable and at most 10 s old."""
        try:
            with open(self.live_path) as f:
                d = json.load(f)
        except FileNotFoundError:
            log.debug("no live floor path=%s", self.live_path)
            return None
        except (OSError, ValueError) as e:
            log.debug("live floor not read error=%s", type(e).__name__)
            print(f"ms_ec_ctl: ignoring unreadable {self.live_path}: {e}", file=sys.stderr)
            return None
        ts = d.get("ts") if isinstance(d, dict) else None
        if isinstance(ts, bool) or not isinstance(ts, (int, float)):
            print(f"ms_ec_ctl: ignoring {self.live_path}: no usable ts", file=sys.stderr)
            return None
        if time.time() - ts > 10:
            return None
        v = d.get(f"pwm{i}")
        if v is None:
            return None
        if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= 255:
            print(f"ms_ec_ctl: ignoring {self.live_path}: pwm{i} is not an integer 0-255", file=sys.stderr)
            return None
        return v

    def saved_stock(self):
        try:
            with open(self.takeover) as f:
                d = json.load(f)
        except (OSError, ValueError) as e:
            log.debug("no saved stock error=%s", type(e).__name__)
            return {}
        return {k: v for k, v in d.items() if k in NAMES and isinstance(v, int)} if isinstance(d, dict) else {}

    def save_stock(self, d):
        try:
            os.makedirs(os.path.dirname(self.takeover), exist_ok=True)
            with open(self.takeover + ".tmp", "w") as f:
                json.dump(d, f)
            os.replace(self.takeover + ".tmp", self.takeover)
        except OSError as e:
            raise CtlError(f"cannot save {self.takeover}: {e}")

    # ---- commands ----
    def get(self):
        d = self.hwmon()
        chans = []
        for i, name in enumerate(NAMES, 1):
            en = self._num(f"{d}/pwm{i}_enable")
            rpm = self._num(f"{d}/fan{FAN_INPUT[name]}_input") if name in FAN_INPUT else None
            chans.append({"channel": i, "name": name, "enable": {1: "manual", 2: "firmware"}.get(en),
                          "pwm": self._num(f"{d}/pwm{i}"), "rpm": rpm})
        mc = {label: self._num(f"{d}/temp{n}_input") for label, n in TEMPS}
        temps = {label: v if v is None else v / 1000 for label, v in mc.items()}
        return {"channels": chans, "temps_c": temps, "params": {n: self.param(n) for n in PARAMS}}

    def set(self, ch, value):
        i, v = self.channel(ch), parse_int(value, "VALUE", 0, 255)
        name = NAMES[i - 1]
        if self.param("allow_write") != 1:
            raise CtlError("allow_write is 0, refusing to write; enable it with: ms_ec_ctl.py param allow_write 1")
        d = self.hwmon()
        en = self._num(f"{d}/pwm{i}_enable")
        if en not in (1, 2):
            raise CtlError(f"cannot read pwm{i}_enable")
        stock = self._num(f"{d}/pwm{i}") if en == 2 else None
        if en == 2 and stock is None:
            raise CtlError(f"cannot read pwm{i}")
        floor = self.conf_floor(name)
        if floor is None:
            floor = stock if en == 2 else self.saved_stock().get(name)
        live = self.live_floor(i)
        if live is not None:
            floor = live if floor is None else max(floor, live)
        if en == 2:
            self.save_stock({**self.saved_stock(), name: stock})
            self._put(f"{d}/pwm{i}_enable", "1")
        self._put(f"{d}/pwm{i}", str(v))
        return {"channel": i, "name": name, "requested": v, "stock": floor, "pwm": self._num(f"{d}/pwm{i}")}

    def auto(self, which):
        idx = range(1, 5) if str(which).strip().lower() == "all" else [self.channel(which)]
        d, errs, done = self.hwmon(), [], []
        for i in idx:
            if self._num(f"{d}/pwm{i}_enable") != 2:  # already firmware: nothing to write
                try:
                    self._put(f"{d}/pwm{i}_enable", "2")
                except CtlError as e:
                    log.debug("fan not handed back channel=%s", NAMES[i - 1])
                    errs.append(f"{NAMES[i - 1]}: {e}")
                    continue
            done.append(NAMES[i - 1])
        old = self.saved_stock()
        if any(k in old for k in done):
            self.save_stock({k: v for k, v in old.items() if k not in done})
        if errs:
            raise CtlError("; ".join(errs))
        return done

    def set_param(self, name, value):
        if name not in PARAMS:
            raise CtlError(f"unknown parameter {name!r}; settable: {', '.join(PARAMS)}")
        n = parse_int(value, name, *PARAMS[name])
        self._put(os.path.join(self.params, name), str(n))
        return n


def render(data):
    lines = ["ch  name  enable    pwm  rpm"]
    for c in data["channels"]:
        lines.append(f"{c['channel']}   {c['name']:<5} {c['enable'] or '?':<9} {str(c['pwm']):>3}  {c['rpm'] or '-'}")
    lines.append("temps: " + ", ".join(f"{k} {'?' if v is None else v} C" for k, v in data["temps_c"].items()))
    lines.append("params: " + " ".join(f"{k}={v}" for k, v in data["params"].items()))
    return "\n".join(lines)


def main(argv=None, ctl=None):
    ap = argparse.ArgumentParser(description="Safe getter/setter for the ms_ec fans")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("get").add_argument("--json", action="store_true")
    p = sub.add_parser("set")
    p.add_argument("ch")
    p.add_argument("value")
    sub.add_parser("auto").add_argument("ch")
    p = sub.add_parser("param")
    p.add_argument("name")
    p.add_argument("value")
    a = ap.parse_args(argv)
    ctl = ctl or Ctl()
    try:
        if a.cmd == "get":
            data = ctl.get()
            print(json.dumps(data, indent=2) if a.json else render(data))
        elif a.cmd == "set":
            r = ctl.set(a.ch, a.value)
            print(f"pwm{r['channel']} ({r['name']}): requested {r['requested']}, reads back {r['pwm']} (stock {r['stock']})")
            print(f"the value holds for {ctl.param('watchdog_s')} s unless written again")
        elif a.cmd == "auto":
            print("firmware control: " + ", ".join(ctl.auto(a.ch)))
        else:
            print(f"{a.name} = {ctl.set_param(a.name, a.value)}")
    except CtlError as e:
        log.debug("command failed cmd=%s", a.cmd)
        print(f"ms_ec_ctl: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    from boardctl import logs  # the shared log setup, in the folder beside this file
    logs.start("ms_ec_ctl")
    sys.exit(main())
