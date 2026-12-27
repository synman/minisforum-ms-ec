# minisforum-ms-ec: Minisforum MS-02 Ultra and MS-A1 EC hwmon driver

A signed Linux kernel module (`ms_ec`, DKMS package `ms-ec`) that reads the fan tachs and temperatures of
the **Minisforum MS-02 Ultra** and **MS-A1** embedded controllers through the standard `hwmon` ABI. It runs
under Secure Boot with kernel lockdown.

Maintained by [synman](https://github.com/synman) (Shell M. Shrader, Shellware). GPL-2.0.

## Credits

- **Inspiration:** [msa1_ec](https://github.com/Gitii/ms-a1-fan-controller), the MS-A1 driver by germinii.
  This project began as a fork of it. The MS-A1 sections below and `docs/FINDINGS.md` are germinii's work. Its `scan_cmds` sweep lives only in the original driver.
- **EC command map:** JaxJiang reverse engineered the `0x6C`/`0x68` channel and its `0xDD`/`0xD5` reads
  ([AIDA64 forum thread 16404][aida-thread], 2025-10-15).
- **XRAM read method:** [crypt0nX/MS02UltraFanControl](https://github.com/crypt0nX/MS02UltraFanControl),
  whose ITE I2EC path the driver performs in kernel space.

## MS-02 Ultra

Tested 2026-11-28 on an MS-02 Ultra 285HX (BIOS 1.04, EC 0.19, Debian 13, kernel 7.2.11, Secure Boot on,
module signed with the DKMS MOK). The EC answers on the same second channel as the MS-A1: command port
`0x6C`, data port `0x68`. The board's own DSDT declares it (`\_SB.PC00.LPCB.H_EC`, SystemIO region at
0x60: `DT2R` 0x68 / `CM2R` 0x6C) but never uses it, and Linux has no other path to the fans: no Super I/O
chip, and the ACPI EC RAM window holds no tach bytes.

| hwmon | EC read | MS-02 Ultra meaning |
|---|---|---|
| `temp1` CPU | `0xDD` @ `0x20` | CPU temperature the EC's fan loop uses |
| `temp2` Board | `0xDD` @ `0x21` | equals BIOS "System Temperature" (also ACPI EC RAM byte `0x12`) |
| `temp3` Board 2 | ACPI EC RAM `0x13` (`ec_read`) | slow board thermistor, unnamed by BIOS and DSDT |
| `fan1` CPU Fan | `0xD5` @ `0x18/0x19` | CPU fan tach, rpm |
| `fan2` SYS Fan 1 | `0xD5` @ `0x16/0x17` | SYS Fan 1 tach, rpm |
| `fan3` SYS Fan 2 | `0xD5` @ `0x14/0x15` | SYS Fan 2 tach, rpm |

`0xD5` answers only offsets `0x14`-`0x19`; `0xDD` answers `0x20`-`0x22` (`0x22` reads 100, meaning
unknown). The fan labels were matched against the BIOS Hardware Monitor. The PCIE fan header has no
tach. The driver's fan control is off by default (`allow_write` 0); `install.sh` turns `allow_write` on at boot (see Fan control (1.2.0)). BIOS may stay on Auto: the driver takes each fan
with the EC mode command, so no BIOS setting is needed for a fan to follow a write.

### XRAM window (MS-02 Ultra only, read-only)

The MS-02 Ultra's EC is an ITE **IT5571** (Super I/O chip ID 0x5571 at port 0x4E). The driver
reads any 256-byte window of the EC's XRAM through the ITE I2EC path (SIO 0x4E/0x4F, depth-2 registers
0x10-0x12), the method from [crypt0nX/MS02UltraFanControl](https://github.com/crypt0nX/MS02UltraFanControl),
done in kernel space because kernel lockdown blocks userspace `ioperm` under Secure Boot. It writes only the
Super I/O index/address registers, never an XRAM byte, and refuses unless the chip ID reads 0x55xx.

```bash
echo 0x1800 | sudo tee /sys/module/ms_ec/parameters/xram_base   # window start (default 0x1900)
sudo cat /sys/kernel/debug/ms_ec/xram
```

What we have seen on BIOS 1.04 / EC 0.19:

| XRAM | Contents |
|---|---|
| `0x1803`-`0x1806` | PWM duty per fan channel, 0-200 scale (matches the BIOS PWM 0-200); cycle `0x1841` = 200 |
| `0x181E`, `0x1820`, `0x1845` | tach counts (rpm = 9.2 MHz / 128 / count x 30) |
| `0x1918`/`0x1919` ... `0x1938`-`0x1943` | ADC channel data (10-bit); ch0 and ch4-ch7 live, ch1 reads 1021 (open) |
| `0x0428`-`0x042B` | firmware temperatures: CPU, board, CPU again, and one more (~42 C) |
| `0x0590`-`0x05BF` | firmware fan-curve tables (temperature points and duty steps) |

Which ADC channel feeds which temperature is not known yet. ACPI EC RAM byte `0x13` (`temp3`) is a slow
board thermistor: about 39 C idle and 47 C under load. The DSDT declares only `MSST` (`0x53`) and `CMDR`,
`DBG0`-`DBG3` (`0x60`-`0x64`) in EC RAM, and no SSDT has an EC region, so ACPI gives it no name.

## Fan control (1.2.0)

MS-02 Ultra only. `pwm1`-`pwm4` use the vendor command `0xD5`; the live duty is read through the XRAM window.
EC duty is 0-200, hwmon pwm is 0-255. The MS-A1 has no pwm attributes.

| hwmon | fan | mode (subcommand) | fixed duty (subcommand) | live duty (XRAM) |
|---|---|---|---|---|
| `pwm1` | CPU | `0x20` | `0x21` | `0x1803` |
| `pwm2` | SYS Fan 1 | `0x30` | `0x31` | `0x1804` |
| `pwm3` | SYS Fan 2 | `0x40` | `0x41` | `0x1805` |
| `pwm4` | PCIE | `0x50` | `0x51` | `0x1806` |

The mode byte takes `0` firmware Auto, `1` Manual Curve or `2` Fixed PWM. The EC runs the fixed duty (0-200) only
in mode 2. The mode byte cannot be read back.

`pwmN_enable`: `1` is MANUAL, `2` is FIRMWARE (the start state). Writing `1` writes fixed duty 200
and mode 2, then checks the live duty reads 200 within `verify_ms`. Writing `pwmN` in MANUAL writes only the fixed duty
and checks the live duty follows it. If a write or check fails, the channel goes back to firmware and the write fails
with EIO. Going back to firmware writes one mode byte: the `release_mode` entry for that fan (default 0, firmware Auto).
A release never writes a duty, because the EC's fixed duty byte cannot be read back. So a fan that the BIOS holds in
Fixed PWM returns to Auto on release until the next boot. If that release write itself fails, the channel stays MANUAL and
pending: `pwmN` and `pwmN_enable` 1 return EBUSY, `pwmN_enable` 2 retries the restore, and the watchdog retries it every 10 s (`pwmN_enable` 2 retries at once while `allow_write` is 1; writing `allow_write` 0 retries every pending restore at once). The failure is warned once when
the channel enters this state, and logged once more when the restore finally succeeds, not on every retry. `pwmN` then takes 0-255. The module is lean on purpose: it keeps
no speed floor and no temperature limit. Those are policy and live in userspace (`ms_ec_ctl.py` below, or your own
daemon). The PCIE channel has no speed reading; on the MS-02 Ultra we tested, nothing audible was attached to it.

Every parameter is tunable at runtime through `/sys/module/ms_ec/parameters/` (mode 0644). The pwm attributes are
always 0644; a write with `allow_write` 0 returns EPERM. `allow_write` is off by default; the installed
`/etc/modprobe.d/ms_ec.conf` turns it on at boot, and removing that file boots with it off.

| Parameter | Default | Effect |
|---|---|---|
| `allow_write` | 0 | 0 refuses every pwm write with EPERM. Setting it to 0 first returns every MANUAL channel to firmware, then stores 0 |
| `watchdog_s` | 30 | 5-300; a MANUAL channel with no `pwmN` write (or `pwmN_enable` 1) for this long returns to firmware |
| `verify_ms` | 3000 | 500-10000; how long a fan's live duty register gets to follow a write before EIO |
| `release_mode` | 0 0 0 0 | per pwm1-pwm4: the EC mode a fan gets when it returns to firmware: 0 Auto, 1 Manual Curve; other values, 2 included, read as 0 |

Set a `release_mode` entry to 1 when BIOS holds that fan in Manual Curve and it should return there. Fixed PWM is not a
release target: its duty byte cannot be read back, so a fan BIOS holds in Fixed PWM returns to Auto on release until the next boot.

The watchdog runs every second while any channel is MANUAL, so a curve daemon that dies or hangs never leaves a fan
low. Module unload, shutdown and suspend return every channel to firmware through `release_mode`; after resume every
channel is FIRMWARE.

```bash
sudo modprobe ms_ec   # then:
echo 1 | sudo tee /sys/module/ms_ec/parameters/allow_write
echo 1 | sudo tee pwm2_enable    # in the ms_ec hwmon directory
echo 180 | sudo tee pwm2
echo 2 | sudo tee pwm2_enable
```

### `userspace/ms_ec_ctl.py` (stdlib only, importable and a CLI; as a CLI it needs `boardctl/` beside it for its logs)

- `get [--json]`: per channel (`cpu`, `sys1`, `sys2`, `pcie`) enable, pwm, rpm; temps; the three parameters. Never writes.
- `set CH VALUE`: CH is 1-4 or a name, VALUE 0-255. Refuses only if `allow_write` is 0. A VALUE under the stock floor is written as asked; the result shows the floor as `stock`.
- `auto CH|all`: back to firmware control.
- `param NAME VALUE`: the only way it touches module parameters (`allow_write` 0-1, `watchdog_s` 5-300, `verify_ms` 500-10000).

Stock (shown, never enforced): re-read on every call from `/etc/ms-ec/fanctl.json`, `{"floor": {"cpu": N, "sys1": N, "sys2": N, "pcie": N}}`
in hwmon units. A channel with no entry uses its pwm reading taken while it was still in firmware control (the stock
curve), saved at takeover in `/run/ms-ec/takeover.json` and reused while it stays manual. The stock never refuses a set.

---

# Minisforum MS-A1 EC fan / temperature driver

Signed Linux kernel module (`ms_ec`) exposing the proprietary Minisforum MS-A1
embedded controller via the standard `hwmon` sysfs ABI. Runs under UEFI Secure
Boot with kernel lockdown, no `iopl()`, no `/dev/port`, no userspace I/O hacks.

> ### Scope: read-only sensors
>
> This driver **reads** fan RPM and temperatures. It does **not** control the
> fans. We reverse engineered the EC exhaustively and confirmed the MS-A1's fan
> controller is **firmware-locked** — there is no fan-write path available to any
> OS (Linux *or* Windows). The full investigation, including the command-byte
> sweep, DSDT/WMI/SMI analysis, and why writes are impossible, is documented in
> **[docs/FINDINGS.md](docs/FINDINGS.md)**.
>
> If you need actual fan control, see the
> [workarounds](docs/FINDINGS.md#5-what-is-possible) (CPU power shaping via
> `amd-pstate`, or an external microcontroller).

## Why this exists

The MS-A1 BIOS does **not** expose its fan/temperature EC through ACPI - there
is no `ECDT` table, no `PNP0C09` device, and `/sys/kernel/debug/ec/ec0/io`
never appears. The EC is reachable only by direct I/O at the non-standard
ports `0x6C / 0x68` using vendor commands `0xDD` (temps) and `0xD5` (fans).

Under Secure Boot the kernel runs in `integrity` lockdown, which blocks every
userspace path to those ports (`iopl`, `/dev/port`, `/dev/mem`). The only way
to talk to the EC is from inside the kernel - hence this driver. Loading it
under Secure Boot requires signing with a MOK (Machine Owner Key) and
enrolling that key once.

## What you get

```
/sys/class/hwmon/hwmonN/   (where the ms_ec device lands)
    name           = ms_ec
    temp1_input    CPU DTS temperature   (millidegrees C)
    temp1_label    "CPU"
    temp2_input    Motherboard temperature
    temp2_label    "Board"
    fan1_input     Fan 1 RPM
    fan1_label     "Fan 1"
    fan2_input     Fan 2 RPM
    fan2_label     "Fan 2"
    fan3_input     Fan 3 RPM
    fan3_label     "Fan 3"

/sys/kernel/debug/ms_ec/
    xram           MS-02 Ultra: 256 bytes of EC XRAM, read-only
```

Everything is read-only. Fan/PWM writes are **not possible** on this hardware —
the EC is firmware-locked and exposes no write path to any OS. See
[docs/FINDINGS.md](docs/FINDINGS.md) for the complete reverse-engineering writeup.

## Quick start

```bash
# 0. one-time prerequisites
sudo apt install -y dkms build-essential mokutil openssl \
                    linux-headers-$(uname -r) lm-sensors

# 1. one-time: generate + enroll the MOK signing key
sudo make setup-mok
sudo reboot                 # complete enrollment in the blue MOK Manager screen

# 2. after the reboot, verify enrollment
mokutil --list-enrolled | grep -A1 'ms-ec'

# 3. build, sign, install via DKMS, and load
sudo make dkms-install
# (it also installs /etc/modprobe.d/ms_ec.conf, which sets allow_write=Y at boot for boardctl)

# 4. confirm
sensors | sed -n '/ms_ec/,/^$/p'
make status
```

To uninstall:

```bash
sudo modprobe -r ms_ec
sudo make dkms-uninstall
sudo mokutil --delete /var/lib/shim-signed/mok/ms-ec.der   # optional
```

## Build & sign matrix

| Command              | What it does                                                      |
|----------------------|-------------------------------------------------------------------|
| `make`               | kbuild against the running kernel (no install, no sign)           |
| `sudo make sign`     | sign the built `.ko` with `/var/lib/shim-signed/mok/ms-ec.{priv,der}` |
| `sudo make install`  | place signed `.ko` in `/lib/modules/$(uname -r)/extra/` + depmod  |
| `sudo make load`     | reload module, tail dmesg                                         |
| `sudo make reload`   | install + load                                                    |
| `sudo make setup-mok`| generate MOK keypair + request enrollment                          |
| `sudo make dkms-install`   | full DKMS workflow (kernel-update-resilient)                 |
| `sudo make dkms-uninstall` | remove DKMS package + framework config                       |
| `make status`        | one-page health summary                                           |
| `make user`          | build the userspace CLI reader (`ms_ec_read`)                  |
| `make dsdt`          | extract + decompile DSDT/SSDTs and grep for fan/WMI/SMI symbols   |
| `make clean`         | kbuild clean                                                      |

## Layout

```
.
├── src/
│   ├── ms_ec.c           kernel module (~470 LoC, single file)
│   ├── Kbuild              obj-m := ms_ec.o
│   └── Makefile            kbuild wrapper for out-of-tree builds
├── userspace/
│   └── ms_ec_read.c     dependency-free CLI reader (reads /sys/class/hwmon)
├── packaging/
│   ├── setup-mok.sh        one-time MOK keypair generation + enrollment
│   └── install.sh          one-shot DKMS install with sign config
├── docs/
│   └── FINDINGS.md         full reverse-engineering writeup (why writes are impossible)
├── dkms.conf               DKMS module manifest
├── Makefile                top-level convenience targets
├── devbox.json             devbox environment (gcc, make, openssl, lm_sensors)
└── LICENSE                 GPL-2.0
```

## Module parameters

```bash
sudo modprobe ms_ec big_endian=1    # try if fan RPMs look wrong (~16k bogus)
sudo modprobe ms_ec debug=1         # log every EC transaction (very noisy)
sudo modprobe ms_ec force=1         # skip DMI check - DANGEROUS, see below
```

| Param         | Default | Effect                                                                                 |
|---------------|---------|----------------------------------------------------------------------------------------|
| `big_endian`  | 0 (LE)  | RPM byte order (LSB-at-low-offset vs MSB-at-low-offset). Toggle if RPM looks wrong.    |
| `debug`       | 0       | Verbose per-transaction `dev_info` logging.                                            |
| `force`       | 0       | Bypass DMI gate. **Will write to 0x6C/0x68 on any system** - keep off on non-MS-A1.   |
| `xram_base`   | 0x1900  | MS-02 Ultra only: start of the 256-byte window in debugfs `xram`. Writable in sysfs. |

## Discovery aids

| File      | Boards        | What it does |
|-----------|---------------|--------------|
| `xram`    | MS-02 Ultra   | 256 bytes of EC XRAM from `xram_base`, read-only. |

```bash
sudo cat /sys/kernel/debug/ms_ec/xram
```

## Verification

After `modprobe ms_ec`:

```bash
# 1. module loaded, signature accepted (kernel must NOT be tainted)
cat /proc/sys/kernel/tainted        # -> 0
lsmod | grep ms_ec
dmesg | grep ms_ec                # -> "EC probe OK, CPU = X.YYY °C", "loaded"

# 2. hwmon device present
ls /sys/class/hwmon/ | while read h; do
    [ "$(cat /sys/class/hwmon/$h/name 2>/dev/null)" = "ms_ec" ] && echo $h
done

# 3. live readings
sensors | sed -n '/ms_ec/,/^$/p'

# 4. RPM tracks load (run in a second terminal):
sudo apt install -y stress
stress --cpu 8 --timeout 60 &
watch -n1 'sensors | grep -A6 ms_ec'
```

If `tainted` is non-zero or you see `Loading of unsigned module is rejected`
in dmesg, the signing chain broke - see [Troubleshooting](#troubleshooting).

## EC protocol reference

Reverse engineered from the [AIDA64 forum thread][aida-thread], post by
JaxJiang on 2025-10-15.

```
Transport (x86 port I/O)
────────────────────────
  CMD  port = 0x6C        (write command byte)
  DATA port = 0x68        (write offset / read result)

  status @ 0x6C, bit 0  OBF: data available
  status @ 0x6C, bit 1  IBF: EC busy

Sequence (1-byte read)
──────────────────────
  wait IBF=0
  outb(cmd, 0x6C)            cmd = 0xDD or 0xD5
  wait IBF=0
  outb(offset, 0x68)
  wait OBF=1
  val = inb(0x68)

Temperatures via cmd 0xDD (signed °C)
─────────────────────────────────────
  0x20 -> CPU DTS temperature
  0x21 -> motherboard temperature

Fan RPM via cmd 0xD5 (2 bytes per fan)
──────────────────────────────────────
  0x14 / 0x15 -> fan3 (low / high byte)
  0x16 / 0x17 -> fan2
  0x18 / 0x19 -> fan1
```

[aida-thread]: https://forums.aida64.com/topic/16404-aida64-doesnt-detect-any-fans-of-minisforum-ms-a1-barebone/

## Why userspace I/O doesn't work

The obvious approaches — `iopl(3)` + `inb`/`outb`, or `/dev/port` — are all
blocked by the kernel's **integrity lockdown** mode that ships with Secure Boot:

- `iopl(3)` / `ioperm()` -> blocked
- `/dev/port` read & write -> blocked
- `/dev/mem`, `/dev/kmem` -> blocked
- the `ec_sys` debugfs fallback would have worked, but MS-A1 doesn't expose an
  ACPI EC at all, so `/sys/kernel/debug/ec/ec0/io` is never created

Enrolling a MOK key does **not** lift lockdown - that's a common
misconception. MOK only lets the kernel trust modules you sign.
The only viable path is to do the port I/O from kernel space, which
is exactly what `ms_ec` does.

## Troubleshooting

### `modprobe: ERROR: could not insert 'ms_ec': Required key not available`
The kernel refused the module signature.
- Check the MOK is actually enrolled: `mokutil --list-enrolled | grep -A1 ms-ec`
- Re-sign: `sudo make sign && sudo make install && sudo make load`

### `not running on a Minisforum MS-A1; not loading`
DMI didn't match. Verify with:
```bash
cat /sys/class/dmi/id/sys_vendor    # expect: Micro Computer (HK) Tech Limited
cat /sys/class/dmi/id/product_name  # expect: MS-A1
```
If you're sure this is an MS-A1 with a different DMI string, add a match
in `src/ms_ec.c` -> `ms_ec_dmi_table` and rebuild.

### Fans report ~16000 RPM or nonsense values
The endianness might be wrong. Toggle the byte order:
```bash
sudo modprobe -r ms_ec
sudo modprobe ms_ec big_endian=1
```

### `implausible CPU temp -128 m°C — refusing to register`
The EC didn't actually respond. Likely causes:
- Loaded with `force=1` on non-MS-A1 hardware
- BIOS update changed the EC protocol (check BIOS revision)
- EC is in an odd state - try `sudo make unload && sudo make load`

### Module disappears after kernel update
Without DKMS, the `.ko` is tied to one kernel version.
Use the DKMS install path (`sudo make dkms-install`) and DKMS will rebuild
+ re-sign the module on every kernel upgrade.

## Why there is no fan control

We tried — exhaustively. A 308-probe command-byte sweep, full DSDT/SSDT
decompilation, WMI namespace inspection, and SMI/SMM analysis all confirm the
MS-A1's fan controller is **firmware-locked**: the EC exposes only two read
commands, the firmware has no ACPI fan methods, the AMD OverDrive WMI namespace
is a stub, and the only write path is through proprietary, undocumented SMI
handlers. No OS — Linux or Windows — can control these fans.

The complete investigation is in **[docs/FINDINGS.md](docs/FINDINGS.md)**.

For indirect control (CPU power shaping via `amd-pstate`) or hardware-level
control (external microcontroller), see the
[workarounds section](docs/FINDINGS.md#5-what-is-possible).

## Safety

- The DMI gate prevents accidental loading on other systems. Do not
  disable it (`force=1`) unless you're prepared to glitch that system's
  keyboard controller (the EC ports overlap the i8042 window).
- Reads only, except the MS-02 Ultra fan writes (off unless `allow_write=1`). The XRAM reader writes only the Super I/O index and
  address registers, never an EC data byte.

## Board management center (boardctl)

`userspace/boardctl` is one daemon that reads every sensor and is the only writer of the fans, power and clock controls it manages. The core holds no device knowledge, curves or floors; plugins supply all of that. It installs with nothing claimed: the plugins on by default are `ec`, `cpu`, `nic`, `hwmon-ro`, `nvml-fan`, `watchdog`, `storage` and `xe-b70` (their `default_enabled` is True), every other plugin is off by default, and `manage` is empty at install, so it claims nothing until the operator sets `manage`.

**Firmware-owned fans.** A managed EC fan with no target stays on the EC firmware's Auto curve: boardctl does not claim it, and the core journals `no target: firmware owns it` once and shows it in status. `set` gives the fan a fixed duty, `clear` hands it back to the firmware (the plugin's `release` runs on the next tick), and `set` may be sent right after `manage` changes: a key not yet claimed stores its value and the next tick claims it and drives that value. `get` returns the hardware reading with `"fresh": true` only from a plugin whose class sets `fresh_read = True` (its `read()` keeps no state between calls, so a `get` cannot shift the next tick's window); any other plugin, and any plugin that is not running or whose read fails, gets the last tick reading with `"fresh": false`. The `ec` plugin sets it: its `read()` takes the hwmon files and XRAM now, and its only kept state is the PCIE table cache, which a `get` may refresh early. A managed firmware key with `safe = "full"` is claimed and written to `max` while a trip holds or an input is missing, with source `safe fallback`, and it is released to firmware on the tick the fallback ends if it has no target or override (reason `no target: firmware`); with a target it goes back to that target. A `handback` firmware key is never claimed by a trip. A `set` or `clear` loads a changed vault entry before any check, so a value is checked against the entry in force, and a value that no longer fits is refused with nothing written.

Run it from the repo root: `python3 -m userspace.boardctl.core --config /etc/boardctl/config.json`. Tests, from the repo root: `python3 -m unittest discover -s userspace/boardctl -t . -p 'test_*.py'` (this runs the core and every plugin's tests) and `python3 -m unittest userspace.test_ms_ec_logic`. Or run both with pytest from the repo root: `python3 -m pytest -q`. `pytest.ini` runs it in parallel (`-n auto --dist worksteal`, needs `pytest-xdist`) and stops a test after 120 s (needs `pytest-timeout`); add `-n 0` for one process. Under pytest, `userspace/conftest.py` fails any test that writes to a live board path or connects to the live socket, the bridge port or the network. It also fails a test that leaves `NVAULT_CONFIG` changed. The long seeded fuzz tests run as several tests each (`userspace/boardctl/seed_parts.py`), so the workers share the seeds. `userspace/__init__.py` makes the tests import as `userspace.boardctl.*`, the same path the plugins use. Without it pytest loaded a second copy as `boardctl.*`, and `Refused` from one copy was not caught as `Refused` from the other.

**Plugin contract** (`plugin.py`). A plugin is a directory `<plugins_dir>/<name>/` whose `__init__.py` defines `PLUGIN`, a `Plugin` subclass with `name`, `default_enabled` and overridable `actuators()`, `read()`, `floor()`, `claim()`, `write()`, `release()`, `prior()`, `restored()`, `absent()`, `stop()` and `enabled()`. `stop()` is called once at shutdown, after every key is released; a plugin with queued work may wait there within its own bound and return the keys still unconfirmed, which the core journals. `absent()` returns the ids of the actuators whose device is positively not present now, and a read that fails is not absent. The core calls it once a tick and only for the packet budget's keys: an absent key counts as 0 W in every sum and its claim is dropped without a release, and an exception from `absent()` reports nothing absent and is journaled, not a fault. A directory whose import raises is skipped, with the error text shown in `status`. Adding a plugin needs no change to any core file.

**Saved priors and pairs.** Each plugin keeps its saved priors in `var/lib/boardctl/<plugin>-saved.json` under root (`ecoflow` in one file per station, `ecoflow-saved-<serial>.json`), the path the unit's `StateDirectory=boardctl` provides. `/run` is cleared on every stop and crash, so it cannot hold them: a restart keeps the first prior. A pair plugin (`ecoflow`, `xe-b70-power`, `igpu`, `cpu-freq`, `cpu-power`) moves a partner only when the core has claimed it. An unclaimed partner is never moved; the written key yields to it. Release restores each prior the same way, moving a claimed partner up or down when the prior needs it, and that partner's own release restores its prior after. The `ecoflow` plugin refreshes on its own daemon thread, so `read()` never waits on the cloud.

**Config** (`config.py`). The config is one JSON object held in the board-center vault entry `boardctl-config`. The core validates the entry as a whole and reads it under the vault-read rule below. An invalid entry keeps the previous config and is journaled. Keys:
- `tick_s`, `refresh_s`: tick period, which may not exceed `tick_cap_s` (a larger `tick_s` is refused by name), and the maximum time between repeated writes of an unchanged value. A budget key that drifts from its last write is put back within one tick, so at most `tick_s` s.
- `tick_cap_s`: the largest allowed `tick_s`, default 5 s, above 0.
- `budget_w`: the packet power budget in W, default 285 (the stock 350 W supply), above 0. `B + A + P2` must stay within it.
- `budget_min_w`: the lowest `budget_w` the config accepts in W, default 180 (Blackwell 60 + Ada 30 + CPU 90 on this board), above 0. A `budget_w` under it is refused and the last good config stays.
- `pl1_w`: package PL1 in W, default 90, above 0.
- `pl2_min_w`: the lowest PL2 the budget accepts in W, default 90, above 0.
- `pl2_max_w`: the highest PL2 in W, default 110, above 0 and at least `pl2_min_w`.
- `split_w`: default `null`. Otherwise an object with exactly the keys `nvml-gpu/blackwell_power_limit_w` and `nvml-gpu/ada_power_limit_w`, both above 0. `null` (or absent) means the GPU watts come from `/etc/rtx-power.conf` and `/etc/rtx-power-ada.conf`.
- `vault_check_s`: the longest time between full vault checks in s, default 60, above 0.
- `plugins_dir`, `plugins`: the plugin directory, and per-plugin dicts; `plugins.<name>.enabled` is that plugin's own switch.
- `manage`: the actuator keys (`<plugin>/<id>`) the core may claim.
- `targets`: requested value per key. `inputs`: reading keys that must be present, else the key goes to its safe action.
- `trips`: reading key to trip value. `trip_hysteresis`, `trip_clear_ticks`: the clear rule.
- `socket`, `journal`, `write_group`.

**Config schema** (`schema.py`, `config.SCHEMA`). Every core key has one schema row: its type, range, unit, default, help text and panel. The load checks (`config.CHECKS`) are built from those rows, so a row and its check cannot disagree. `config.faults(doc)` lists every fault of a document as `{path, code, message}`, where `path` is a list of segments. The read op `config_schema` serves the rows, and `status.serving` reports the `socket` and `write_group` the running daemon started with.

**Section schemas** (`*.schema.json`). The settings of a client module or a plugin are described by a data file that sits beside it: `policy.schema.json`, `alerts.schema.json`, `drift.schema.json`, `ui.schema.json`, and `config.schema.json` in a plugin's folder. The core finds them by file name and names no module. A file that cannot be read is skipped and named by the `config_schema` op; a section with no file is stored unchecked. Each file carries test cases that both the core's test and the module's own test read.

**Config check and defaults.** The read op `config_check` takes a document and answers every fault in it and which of them are new against the stored config; it stores nothing. `config_put` and the CLI's direct write refuse a document that adds a fault, and leave a fault that was already stored alone. The read op `config_defaults` answers the system default document: `manage` empty, no target, no trip, one empty policy profile, no drift check, no alerts. Under it boardctl drives nothing, so every fan, limit and clock stays with its BIOS, firmware or driver. `boardctl config check FILE` lists a file's faults without writing.

**Config versions** (`versions.py`). Each time the stored config changes, the daemon keeps the new document under `var/lib/boardctl/config-versions/`, newest 50, with the time, who changed it, and whether it changed outside the daemon. The read ops `config_versions` and `config_version` list them and return one. A restore is an ordinary `config_put` of an old document. A version file holds no secret: a document that names one is never recorded. If a version cannot be written the config change still stands and the fault is journaled.

**Web bridge ops.** The web bridge forwards thirteen ops: the eight it had and the five config read ops. The web app serves them at `/api/board/config/schema`, `/check`, `/defaults` and `/versions`, each behind a session.

**Web config controls.** The web app draws every config field from the served schema: one control per schema type, the unit and allowed range under it, a `default` mark when the field holds its default, and a reset beside it when it does not.

**Web config draft.** Edits are kept in the browser as a list of changes over the stored config. The browser checks them against the served schema as you type, and asks the daemon's `config_check` before any preview. Faults the stored config already has are shown but do not block.

**Web config page.** The Config page edits the whole stored config. Nothing is sent while you edit. `Review changes` lists every change as before and after, with what it will release or stop; `Confirm` sends one `config_put`. If the config changed since it was read, the page reloads it and keeps your changes for another review.

**Web config: board control.** One tab holds what boardctl drives: the managed keys with their stored targets, the power budget and its shares, the over-temperature trips, the daemon's timings, and its paths. `socket` and `write_group` can be edited; the page says they apply when the daemon next starts and shows the value still in use until then.

**Web config: policy profiles.** One tab manages the policy: its loop timings, which profile is active, and every profile's curves. Profiles can be added, copied, renamed and deleted; the active one cannot be deleted. A curve is drawn with the same editor as the dashboards and can be set for any profile, not only the active one.

**Web config: modules.** One tab holds the settings of everything beside the core: alerts, firmware drift checks, the display settings of both UIs, and each plugin's switch and own settings. A section with no schema file is edited as JSON. The Signal bearer and the EcoFlow login stay in the vault and are never shown.

**Web config: versions and defaults.** One tab lists the past configs the daemon kept, compares any of them with the stored config, and restores one. It resets a section, a group or the whole config to the system default, and exports or imports the config as a JSON file. Restore, reset and import only load your changes; nothing is stored until `Confirm`.

**Vault reads.** The daemon keeps the last good config in RAM and checks the vault data file's stat each tick. It decrypts and reloads the entry only when that stat changes or `vault_check_s` has passed since the last full check, and then only if the entry's digest differs from the loaded one. The entry is checked in full on the first tick after start. The daemon's own writes do not trigger a re-read: after one, the written file's stat is the one recorded. The store refuses every vault call when its named vault config is missing or unreadable, names no `vault_path` or `master_key_file`, names a `vault_path` whose file does not exist (`~` expanded), or when `NVAULT_VAULT_PATH` or `NVAULT_MASTER_KEY_FILE` overrides it; such a call raises a config error before the vault library is imported, the daemon treats it as an unreadable vault, and at boot it starts from the last good config.

**Config vault.** `boardctl config show` prints the entry. `boardctl config edit` opens it in `$EDITOR` (default `vi`) as a 0600 temp file and writes it back only if it passes the same check; a refused edit writes nothing. `boardctl config set <key.path> <json>` changes one value, and `boardctl config import <file>` validates a JSON file and writes it as the entry. On an entry that is not valid JSON, `show` prints its raw text, `edit` opens that text and `import` replaces it (each keeps the signature check, taken before the text), and `set` is refused naming `edit` and `import`. Every write is refused when the entry changed since the CLI read it (a stale edit writes nothing). While a daemon runs, a CLI write goes to it over the socket as `config_put` and the daemon writes the entry; with no daemon the CLI writes the entry directly. The entry never holds a secret: a key named like a password, token, secret or key is refused by name, and the writer takes the JSON on stdin, never on argv. Budget keys set through the API are stored under `overrides`, the rest under `targets`. A `set` or `clear` loads a changed entry before it checks anything. On start with no entry, `/etc/boardctl/config.json` is imported once into it and renamed `config.json.imported-<UTC stamp>`; a failed import is journaled and retried on the next start. The vault entry is the config when no path is given or when `NVAULT_CONFIG` is set; the unit sets it to `/etc/boardctl/vault/config.json`. Before the first start, provision that vault with `NVAULT_CONFIG=/etc/boardctl/vault/config.json secrets.py init`, which writes the master key and an empty vault file. Until that file exists, every vault call is refused and nothing is imported. Every vault call addresses that vault: an `NVAULT_CONFIG` that names another path refuses the call, and the variable is set only when it is absent. A path alone reads that file, as before. A vault that cannot be read never ends the daemon: a read that fails at boot starts from the last good config (below), and `status` shows the reason as `config_error` until a good entry loads. A read or write that waits on the vault lock is bounded (0.5 s for a read, 10 s for a write, killed when it expires), and a write that cannot be confirmed is refused with nothing stored.

- **Bad or unreadable config.** The entry-read state table is the `_reload` docstring in `userspace/boardctl/core.py`, shared by file mode and store mode. Each config the daemon applies is saved to `var/lib/boardctl/last-good-config.json` under root (written atomically, mode 0600, only when it changed). At boot, if the first read fails or finds no config, the daemon starts from that saved config when it is still valid, otherwise from the budget defaults (the four budget keys managed, `nvml-gpu` and `cpu-power` enabled), journaled once with source `boot`; the defaults are never saved. The states, one sentence each: **Good**, the config is applied and a set or clear is saved; **Check-fail**, the text read fails its check (or is not JSON), and in store mode a set or clear acts in memory only, the reply, journal and CLI carrying `not saved: ... last read as invalid (now: <the latest error>); in memory only until a good entry loads`; **Read-fail**, the read fails after a good signature (both read the entry text, so this is a failure between the two calls; a lock wait at the start of a check is a Signature-fail; in file mode, an OS error), with the same not-saved rule, and the failed read leaves its check unrecorded so the next tick reads again; **Signature-fail**, the vault cannot be read (from Check-fail or Read-fail the state stays that one, so a set or clear stays in memory, and the text is read again at the next good signature), so a set or clear is refused while the entry has never been read in this run, and once it has been read a set or clear made while the signature cannot be read (also when it cannot be read to confirm the entry is unchanged) takes the not-saved path: it becomes the config in force, nothing is written over the entry, and its key stays in `unsaved` until a good load or write; **Absent**, no entry after a config was applied, so the config in force stays, `config_error` says the entry is absent, and a set or clear writes the config in force plus the change; changes that were unsaved when the entry was deleted stay in force and unsaved, and the next saved set or clear writes them with its own change. A set or clear first compares the entry's signature with the loaded one whenever the entry has been read in this run, whatever the last load found (Good, Absent or Signature-fail), so an entry re-created after it was absent, or edited since, is loaded before anything is written over it; in Check-fail and Read-fail a set or clear is never written, so no comparison is needed there, and an entry the comparison finds failing its check or unreadable sends the set or clear down the not-saved path. A write that stands whose signature cannot then be read is recorded as the config error, and the next due check reads the entry again. The transitions, one sentence each: (1) a text that failed its check is not read again while its signature (or file stat) holds, and a read-fail is retried at the next tick (its check is left unrecorded); (2) a check that reaches Good, Absent or the loaded text again is a load, which re-reads what is there and re-applies it only when it differs from the config of the last good load, so a load equal to it takes the config back without re-deciding plugin switches, errors or waits (a return to the loaded text after an unsaved change drops that change and nothing else), journals nothing new when the config is unchanged, and sets `config_error` from that load; (3) a good load, a `config_put` and our own write make the in-memory overrides, targets and unsaved set the entry's; (4) in store mode a not-saved set or clear builds the document from the config in force, checks it, makes it the config in force, writes nothing, and adds its key to `unsaved`, so a cleared non-budget key held in targets stops driving at once (a clear of a key the entry does not hold changes nothing, in every state, and is not listed); (5) `status` carries `unsaved` while it is non-empty, and `cli status` prints an `unsaved:` line as it prints `waits:`; (6) our own write is a good load and empties `unsaved`; (7) the `kept previous config` journal row is written once per distinct error, in both modes; (8) file mode: set and clear are unchanged from before the entry was stored (an in-memory override, no not-saved reason, nothing staged into cfg); (9) a failed read leaves its check unrecorded, so the next tick reads the entry again.

**Safety rules.**
- Floor: shown, never enforced. A set, target, override or hold is written as asked, even below the floor. Only a request that falls back to the floor (no override, target, hold or budget split) needs a known floor: a floor of `None` (or one above `max`) releases that key, and it is not claimed.
- Trip: a trip reading at or above its value, or missing, trips the state. It clears only after every trip reading is below its value minus `trip_hysteresis` for `trip_clear_ticks` consecutive ticks.
- Fallback: while tripped, or when an `inputs` reading is missing, a `full` actuator goes to `max` and a `handback` actuator is released to firmware. A managed firmware key with no target is in that fallback too: a `full` one is claimed and written to `max`, and the tick the fallback ends it is released to firmware (`no target: firmware`), or returned to its target when it has one.
- Faults: a plugin that raises in any method is `faulted`, its keys are released (when a release fails, a `safe = "full"` key such as a fan is written to `max`; a `handback` key writes nothing, its claim is dropped, the failure is journaled once with the key and the error, and the plugin stays faulted), and the other plugins keep running. A faulted or switched-off plugin stays so until a config reload or a `plugin` request turns it back on.
- Shutdown: SIGTERM, SIGINT and a normal exit release every claim. SIGKILL cannot run that step. Each plugin's own failsafe, such as the EC driver watchdog, is the backstop and is named in that plugin's section.
- Contract: `read()` returns a dict of numbers or `None` (bool is not a number), and `floor()` returns an int or `None`. Any other shape faults that plugin. `floor()` is called every tick for every actuator of every running plugin, managed or not, so `list` and `get` show each floor; only managed keys are ever claimed. Every plugin call must return quickly: the core gives no time bound, so a hung call stalls every plugin and the API.
- Trips: a reading of a switched-off plugin is left out of trip evaluation. A trip key of a faulted or skipped plugin, or of no plugin at all, still trips.
- Failed release: if the release and the max write both fail, the key is dropped and the plugin stays faulted until a config reload or an API `plugin` request.

**Packet power budget** (`budget.py`). Four keys, `nvml-gpu/blackwell_power_limit_w` (B), `nvml-gpu/ada_power_limit_w` (A), `cpu-power/pl1_w` (P1) and `cpu-power/pl2_w` (P2), keep `B + A + P2 <= budget_w` (285 W by default) and P1 <= P2 at every step. The CPU gives first: when the budget falls, PL2 comes down to its floor (`pl2_min_w`, or its card minimum if higher) before B and A give up any watts, and only then do the GPUs give. It replaces `ultra-powerguard.service`. It has no off switch: no pref, config key or flag disables the rule while the group is managed. It is inactive only when the plugins are disabled, when `manage` lacks one of the four keys, when a missing input of a budget key hands the group back, and while a failed release freezes it. A budget release the plugin refuses (`Refused`, a readback mismatch) is a failed release: the group freezes with its keys still claimed. A budget write it refuses in the down pass is a failed write, so the increases of that tick are skipped. A global trip does not release budget keys: while tripped they never raise above their reading and keep following the split. `status` carries a `budget` entry with `state` (`enforcing`, `active`, `inactive`, `frozen`, `infeasible`, `release held`, `waiting` or `handed back`), the reason and the current split; `cli status` prints it on its own line.
- One group: the config manages all four keys or none. A partial set is journaled once (`budget needs all four keys`) and manages none. The group claims all four or none, once each key is claimable (running, actuated, read and safe). No budget check gates the claim: a claim over the budget is driven down by the tick, decreases first.
- A card out of the chassis is absent only when its plugin's `absent()` names its key. A card counts 0 W only when its plugin reports the device gone. A key whose plugin lists no actuator for it and does not report it absent (unlisted) is present but cannot be written: the split is still refreshed every tick and every lowering is still written to the keys that can be written, but the unlisted key holds its last hardware reading in every sum that judges the budget (the split, the release judgement, the held lowering), and the drive raises no key of the group above its reading (a key may still rise to its card's own minimum) until no key is unlisted; a release still raises keys to their priors, judged against the unlisted key's reading. An unlisted key that was never read counts at the most its actuator ever allowed. A claimed group keeps its claims, and a group that is not yet claimed is not claimed while a key lacks its actuator. Status names it (`waiting: <key> has no actuator and is not reported absent`) and reads `waiting` while keys are claimed, `inactive` otherwise. A card NVML lists on a probe is never absent, whatever a saved address says; each time NVML lists a card its address is read again, and a changed address replaces the saved one in `var/lib/boardctl/nvml-gpu-bus-ids.json` (only a well-formed `dddd:bb:dd.f` address is kept). R5: while a present NVIDIA display device under root (`sys/bus/pci/devices/*` with `vendor` 0x10de and `class` 0x03xxxx) sits at an address no card has saved, or the devices directory or a `vendor`/`class` file cannot be read, no card is absent and the guard waits. R6: otherwise a card NVML does not list on the probe (every card when the enumeration raises) is absent when its saved address's `sys/bus/pci/devices/<address>` is missing and present when it exists, and a card with no saved address is never absent. S1: a listed card that takes another card's saved address removes that address from the other card's entry, which marks the other card gone (absent) until NVML lists it again. S2: a saved address whose directory holds a device that is not an NVIDIA display device counts as missing, and an unreadable `vendor` or `class` file there counts as present. Status shows the waiting text first and any split refusal after it, joined by `; `. The guard runs over the keys present, so an absent key is never claimed, written or released. With one card absent the group claims three keys, and with both PL2 is `min(pl2_max_w, budget_w)` and PL1 is `min(pl1_w, PL2)`. A claimed key that goes absent is dropped from the claims, with its frozen or release-held mark and waits, without a plugin release, and journaled once; a key that returns is claimed on the next tick, together with any other missing key. With both CPU keys absent the guard does nothing, and `status` says so. While the present keys are claimed `status` reads `active`, with a reason ending `absent: <key>`. A plugin that is not running is not absent: the group waits for it as before. A budget plugin's actuator table is re-read every tick, so a card's change shows on the tick it happens.
- The split is the request. When `split_w` is `null` (the default), B and A come from `/etc/rtx-power.conf` and `/etc/rtx-power-ada.conf` (a `POWER_LIMIT_W=<int>` line); when it is set, B and A are its two values and the confs are not read. Each is clamped to its live max. P1 is `min(pl1_w, P2)`, never below PL1's card minimum (the card forces it up), and P2 is `min(pl2_max_w, budget_w - B - A)`, never below PL1 and never below `max(pl2_min_w, PL2's card minimum, PL1's card minimum)`. When a card forces PL1's minimum above the PL2 the budget would pick, PL2 is raised to it, because PL2 never sits under PL1. A split that leaves P2 under `pl2_min_w`, or an unreadable conf, is refused: the last good split is the candidate, clamped to the current card minimums and maximums and lowered to fit the current limits (see Lowering below); before any good split the fallback is 70, 70, 90, 110 W. With no split ever passed (a start or a restart), a split that does not fit is lowered from the candidate, capped at each key's reading (a card minimum may still raise a key to it), so a start under a low `budget_w` is driven down, never refused. `targets` for these keys are ignored (journaled once).
- Lowering a limit never releases the group and never raises a key. A split that no longer fits is lowered from the split in force, first clamped to the card minimums and maximums the device takes now (a key under its minimum is driven at it): B and A give up the excess, B the rounded-up half, each down to its card minimum, then P2 is `min(the split's P2, pl2_max_w, budget_w - B - A)`, and P1 follows, never below its card minimum; P2 never sits under P1. When even that does not fit, B and A are driven to their card minimums and PL2 holds `pl2_min_w` (or its card minimum if higher, never below PL1's): the 90 W floor holds when nothing fits, the split may exceed `budget_w`, the overrun is reported in the `budget` reason, and `budget` reads `infeasible`. Each key is capped at its reading, so the floor does not raise a key above its reading; PL2 alone is raised to PL1's card minimum when its reading is under it, since PL2 never sits under PL1. A release (shutdown, plugin off, a `manage` edit, a fault) lowers keys first, then raises each to its prior only if the budget in force still holds. That judgement reads each key's hardware reading, and never less than the value written or restored since that reading (a conservative view: a raise it wrongly withholds is retried next tick). A release that raises a `below` partner (PL1 over PL2) leaves that partner at least its released prior, so later raises in the same pass see it. While a release is held, the keys still claimed on running plugins are lowered toward their floors (PL2 first, then B and A, decreases only) whenever the hardware breaks the budget in force, and `budget` reads `infeasible` when they cannot reach it; PL2's floor there is never under PL1's reading while PL1 is not claimed, since the plugin yields PL2 to a free PL1. A raise that would break it is withheld: the key stays claimed at its value, `budget` reads `release held`, the hold is journaled once, and the release is retried each tick. At shutdown a withheld key is left claimed at its value.
- `set` on a budget key is refused unless the new value keeps the budget against the other keys' requests. An override that stops fitting the split is dropped.
- Each tick writes every decrease before any increase, across all keys. A failed budget decrease skips the budget increases of that tick.
- Releasing any budget key releases the group in one pass, decreases first. A failed budget release stops that pass and freezes the group: the failed key stays claimed and is retried each tick, and nothing else moves until it releases. A budget key never falls back to `max` on a failed release.
- An owning service that is still active (`ultra-powerguard.service` for the power limits) is not a fault. The claim raises `OwnerActive`, nothing is claimed, the reason is journaled once, and the claim retries each tick. A plugin's optional `prior(aid)` gives the prior it will restore across restarts; the budget uses it when it is not None.
- Drift: a budget key that reads more than 1 W away from its last write is put back in the next tick whatever `refresh_s` says, and the decrease or increase is judged from the reading. A held or frozen release still puts a drifted key back down, to the larger of its last write and the reading of a free (unclaimed) key whose `below` names it: a key is never asked below what that free partner forces. A split that no longer passes the budget once the card minimums are applied is lowered from the split in force, as under Lowering above; when no split fits, B and A are driven to their card minimums, PL2 holds its floor (never raised above its reading) and `budget` reads `infeasible` with the overrun reported. With no split ever passed, a missing reading is the only case that claims nothing.

**Boot readiness.** A precondition that can come true later is a retry, not a fault: a claim that raises `OwnerActive` (an active owner service, or `ms_ec` `allow_write` off) claims nothing this tick and is retried, while the plugin keeps being read, so its temps still feed trips and floors. A running plugin whose actuator table is empty, or lacks a key the config manages, is re-read at most once every 30 s. A budget plugin's table is re-read every tick, and each re-read table is used as read, bounds included. While the group waits on an unlisted key (a card whose actuator is gone but not reported absent), the split in force is stale and no budget key rises on it. A change in the set of keys is journaled once. `packaging/boardctl.service` orders after `nvidia-persistenced.service` and `systemd-modules-load.service`, wants `nvidia-persistenced.service`, and restarts on failure after 5 s. It is still installed disabled.

**API** (`api.py`). Newline-delimited JSON over the Unix socket `/run/boardctl/boardctl.sock`. The socket is mode 0660 and, when `write_group` exists, owned by that group. Replies are `{"ok": true, ...}` or `{"ok": false, "error": "..."}`.
- Read, open to any peer: `{"op":"status"}` (also carries `tick_s`, `budget_w` and `commit`, the first line of `COMMIT` in the package root as hex or `null`), `{"op":"list"}`, `{"op":"get","key":"<plugin>/<id>"}`, `{"op":"journal","n":<1..500, default 100>}`.
- Write, gated by `may_write(uid, gid)`: uid 0 or a member of `write_group` (default `boardctl`), judged by `SO_PEERCRED`. Peers without credentials are refused. `{"op":"set","key":...,"value":N}`, `{"op":"clear","key":...}`, `{"op":"plugin","name":...,"enabled":true|false}` (a plugin switch is saved in `plugins.<name>.enabled` of the vault entry unless `"persist": false`, so it survives a config reload and a restart), and `{"op":"config_put","doc":{...},"expect":[...]}`, which writes the whole config entry and is refused when the entry's signature is no longer `expect`.
- Transient writes: `set`, `clear` and `plugin` take `"persist": false` to change the value or the switch in memory only, and `set`, `clear` and `plugin` take an optional `"reason"`, a string of at most 200 characters. `persist` defaults to true and must be a boolean; a malformed `persist` or `reason` is refused and changes nothing; `persist` on `config_put`, and `reason` on `config_put`, are refused the same way. Transient rules: (T1) a transient set runs every check a set runs, never writes the vault entry, and the actuator takes the value on the next tick. (T2) a budget key refuses a transient set or clear, so its split stays in the vault. (T3) a later persisted set replaces a transient value; a transient set never replaces a stored target or a persisted set, it is refused, and a transient set may replace another transient one. (T4) a transient clear drops the in-memory value only when the key holds a transient set, and otherwise changes nothing; a persisted clear also drops a transient set. (T5) a config load keeps a transient value while its key is still managed, and drops it, journaled once with source `reload`, when the key leaves `manage`. (T6) a release drops the transient value with its key; a plugin switched off or faulted releases its keys, so their transient values go too. A clear that leaves a claimed key with no request releases it at once, by the rule a tick applies (a firmware key goes back to the firmware, a key with no floor is released). (T7) transient values live in memory only, so a restart starts with none. (T8) a `reason` is journaled as `client_reason` in that operation's journal entry; an operation without one journals exactly as before. (T9) `status` lists the transient keys under `transient`, with each value and source. A client that stops cleanly clears its own transient sets; that is the client's duty, not the core's.

**Terminal dashboard** (`tui.py`, class Feature). Run by hand: `python3 -m userspace.boardctl.tui [--socket PATH] [--period SECONDS] [--no-color]`, as the write-group user; `--period` takes at most 86400 s, and without it the refresh time starts at `clients.ui.tui_period_s` (1.0 s by default, capped at 30 s); it reads the boardctl config entry read-only and imports only `config` and `tui_kit` from boardctl. `tui_kit.py` holds the pure drawing helpers the main screen uses: braille graphs, the `■□` meters, rounded boxes and the gradient color pass, with no curses import. The main screen follows the approved wireframe (`captures/boardctl-ui/ui-wireframes-approved-20261202.html`). At 120 columns by 36 rows or larger it is btop-style, with rounded frames and seven numbered panes: ¹cpu, ²power | ³gpus, ⁴fans | ⁵thermals, ⁶actuators and ⁷journal. When the terminal is wide enough, a process list sits beside the actuators: pid, program, threads, user, memory, a five-cell cpu graph and cpu, sorted by cpu and read from /proc on each refresh. Cpu is per core, as btop shows it with `proc_per_core = true`: 100 is one whole core, so a process pegging one core reads 100, and the top is 100 times the core count. It is colored like btop: the name, graph and cpu take a heat color from the process's cpu, capped at 100, memory and threads take their own, every heat fades row by row down the list, and pid and user darken from top to bottom. The cpu pane is a busy-percent braille graph beside a per-CPU grid (up to four columns of `C<n>` cells with a busy meter and GHz; past the grid, the last cell reads `+k more`), and its title carries the busy percent, the 1, 5 and 15-minute load averages, the package temperature, the CPU draw and host RAM in use (`mem` with a six-cell meter and used over total GiB). Meters and braille graphs use gradient colors (256-color codes when the terminal has them, else the basic palette). The power pane has five budget rows with meters by default (`tui_power`), and one graph of board draw after its sum line. The gpus pane gives each card, Blackwell, Ada and B70 by default (`tui_gpus`, `tui_b70`), a stats row and, under it, a VRAM cell in the stats row's columns (percent under util or busy, an eight-cell meter under its meter, then used over total GiB right-aligned so every card's graph starts in one column) followed by a one-row utilization graph, 0 to 100 percent. Each fan row ends in a graph of its duty in percent, 0 to 100, and each thermal cell in a graph on a fixed 20 to 100 °C scale. The cpu graph is colored by row height, and every one-row graph by its own level. Below 120 columns or 36 rows it draws the compact layout described here: a two-line header, then power budget, thermals, fans, GPUs, actuators and journal panes. The power pane's last row is B70, its cap and measured draw, outside the sum line. By default (the `tui_*` settings below change each of these) thermals shows six named sensors in two columns of three, each with a whole-degree value and a 12-cell sparkline of its history (up to 600 samples), at fixed columns. The btop layout shows eight sensors, adding NVMe1 and the hottest spd5118 DIMM temperature. Fans shows seven fans by default (`tui_fans`): the four board fans (CPU Fan, SYS Fan 1, SYS Fan 2, PCIE), B70, and the Blackwell and Ada GPU fans, whose duty is a percent and whose rpm comes from NVML; each row ends in a 12-cell sparkline of its rpm history, or of its duty history for a row with no rpm (PCIE). A fan whose duty key is listed in `clients.ui.hide_fans` is not drawn, and the pane pads with blank rows so it keeps its height; a malformed list or entry hides nothing. The header shows commit (first 7 characters), tick, budget watts and drift from `status`; a value `status` lacks shows a dash, and drift reads `configured` when `status.clients` has a `drift` entry, else `absent`. Policy reads `on` when `status.clients` has a `policy` entry. Three tabs: main (1), plugins (2) and journal (3); Tab cycles them. On the btop main screen 1 to 8 hide or show the numbered pane, as btop does: a pane whose partner is hidden spans the whole width, and with the actuators hidden, the shown panes of 2 to 5 stack down the left column beside a full-height process list when they fit; when they do not, or the process list is hidden, the pairs stay and the process list takes the actuators' place. Keys: s set, c clear, v curve, p plugin (on the plugins tab), / filter, a toggles all keys (actuators show only claimed keys by default), up and down select, Tab cycles the tabs, 1 to 8 toggle a pane on the main tab and 1 2 3 pick a tab on the others, ? help, q quit, + and - step the refresh time (0.5, 1, 2, 3, 5, 10 or 30 s, shown in the header as refresh). A write is sent only after Enter in the confirm view, and the set dialog previews the exact request as it is typed. A TUI Set on a key outside `manage` first adds it to `manage` through `config_put` (a budget key takes the whole group of four), as the web does, and the dialog says so. Each request waits up to 10 s for a busy daemon, retrying while its socket queue is full, before the screen reads stale. A failed send shows an error overlay until Enter or Esc; nothing is resent. The journal pane shows the two newest daemon journal entries, newest first; the journal tab shows the daemon journal newest first, then this session's sends. Each fan's word says what drives it: a claimed fan reads `policy` when the active profile has a curve for its duty key, else `boardctl`; an unclaimed fan reads its idle word, `bios` for the four board fans, `factory` for B70, and `service` for Blackwell and Ada. `v` on a selected actuator opens its curve view: the active policy profile's curve for that key (input, hysteresis, `hold_s`, points as `x:y`), or why there is none, and `not driven` with the reason when the key has no request (`not managed`) or a request kind a curve cannot drive. `e` in that view edits the curve (input, hysteresis with blank for none, `hold_s` with blank for none or 0 to 3600, points as `x:y x:y ...`); Enter reviews the one `config_put` the edit makes, and Confirm sends it. The config is read when the view opens, so a stale write is refused and the curve must be read again with `v`. Offsets carry a sign (`+180`, `0`, `-300`). Color: borders cyan, healthy green, warning amber, fault red, missing or idle grey, selection amber; by default temperatures turn amber at 80 °C and red at 90 °C, and bars turn amber at 70 percent and red at 90 percent (`tui_temp_warn_c`, `tui_temp_hot_c`, `tui_bar_warn`, `tui_bar_hot`); `--no-color` or `NO_COLOR` gives the plain screen.

**Fan display settings** (`clients.ui`, read by both UIs, never by the core). `hide_fans` lists duty keys whose fan is not shown, for example `["ec/pwm4"]` for the PCIE header, which has no fan on the MS-02 Ultra; the web app also drops that fan's history series. `fan_rpm` maps a duty key to `{"min": rpm, "max": rpm}`, the fan's known speed range (the RTX cards' VBIOS `fan_1_min_rpm` and `fan_1_max_rpm`); the web fan tiles show it beside the duty, and the B70 falls back to its `fan_rpm_max` reading. Set it with `boardctl config set clients.ui '<json>'`. A malformed part is ignored. The Fans page's driver labels read `BIOS` for an EC fan with no request, `boardctl: factory table` for the B70 (claimed by boardctl, which with no request drives its factory table), and `outside boardctl: <service>` for an RTX fan driven by its systemd service.

**Terminal dashboard launcher** (`packaging/boardctl-tui`, `packaging/boardctl-tui.sudoers`). Signed in as `shell`, run `boardctl-tui` with any of the dashboard flags. The script lives at `/usr/local/bin/boardctl-tui`, owned by root. When run as a normal user it reruns itself through sudo, then starts `python3 -m userspace.boardctl.tui` from `/opt/boardctl` as root. The sudoers rule at `/etc/sudoers.d/boardctl-tui` lets user `shell` run only that script as root with no password. Install both with the `install` lines at the top of each file, then check with `sudo visudo -c`.

**Terminal display settings** (`clients.ui`, `tui_*`). The terminal dashboard takes its sensor, power, fan and GPU rows, its colour bands and its starting refresh time from thirteen `tui_*` settings, edited on the web Config page. A setting that is absent or malformed falls back to the built-in table, so a bad value never blanks a pane. The terminal dashboard has no config editor.

**Web Set takes control.** A web Set on a key outside `manage` first sends `config_put` with the key appended to `manage`, then the set; its dialog says so. A budget key takes the whole group of four, since the daemon manages none of them while the group is partial, and the dialog names all four. A refused `config_put` sends no set and shows why, and a stale one reloads the config. While the config is unread the set goes alone and the daemon judges it. Every web write result shows in a bottom-right notice; a success hides after 6 s, an error stays until closed. The terminal dashboard takes control the same way (see Terminal dashboard). Every actuator row offers Set, Clear and a curve button, labelled `Edit curve` when the active profile has a curve for the key and `View curve` when it does not; it views, adds or edits that key's curve (input, hysteresis, `hold_s`, points) in the active policy profile through one `config_put`. The curve dialog and each page's curve list show `not driven` with the reason when the key is not managed or its request kind is not `none`, `transient` or `hold`. A take-control from a Set also reloads the page's own config read, so a curve saved next is not refused as stale. Each page lists the curves of the keys it owns, every profile shown and the active one editable; the Fans page no longer shows non-fan curves. The CPU page opens with a CPU load card (`cpu/util.total_pct`, captioned with the `cpu/load.1m`, `5m` and `15m` averages and the `cpu/load.cpus` count) and a full-width Per-CPU load panel with one meter per `cpu/util.cpu<N>_pct` reading, or a note when none is reported. The Overview shows the same CPU load card right after CPU package. Both pages also carry a Memory card (`cpu/mem.used_pct` with a gauge and history, and used of total GiB as its caption), so each page's card row holds six. Each GPU card on the GPUs page, and each card in the Overview's GPUs panel, has a VRAM meter: used of total GiB from the `vram_used_mib` and `vram_total_mib` readings, or a dash while either is missing. The CPU page carries every `cpu-freq` control grouped by pattern, and the Plugins page carries the `thermal`, `igpu` and `amt` controls, each with Set, Clear and Curve.

**Policy module** (`policy.py`, class Feature). A separate program, `python3 -m userspace.boardctl.policy [--socket PATH] [--clear]`, and an API client of the daemon: it turns readings into fan values with curves and sends them as transient sets. Its one switch is its own unit, `packaging/boardctl-policy.service`, installed disabled; the core does not know it exists, and the module and its unit can be removed alone. Its config is read every loop from the config's `clients.policy` slot, so a dashboard edits it like any other setting:

```json
{"profile": "balanced", "period_s": 2, "dwell_s": 10,
 "profiles": {
   "quiet":    {"ec/pwm1": {"input": "ec/temp_cpu", "points": [[40, 64], [48, 80], [60, 102], [75, 166], [88, 255]], "hysteresis": 4}},
   "balanced": {"ec/pwm1": {"input": "ec/temp_cpu", "points": [[45, 77], [60, 128], [72, 191], [82, 255]], "hysteresis": 4}},
   "max":      {"ec/pwm1": {"input": "ec/temp_cpu", "points": [[0, 255], [1, 255]], "hysteresis": 0}}}}
```

Rules, in plain sentences. **P1:** `profile` must name a profile; `period_s` is 0.5 to 60 (default 2); `dwell_s` is 0 to 600 (default 10); each curve has an input and 2 to 16 points with strictly increasing x and integer y, an optional `hysteresis` of 0 or more; and an optional `hold_s` of 0 to 3600 (default 0); anything else is refused, the last good config keeps driving, and each distinct error is logged once; with no good config, or with `clients.policy` absent, the program drives nothing and clears the keys it set. **C1 to C4:** a fan value is the line between the points of its curve, rounded up, clamped to the actuator's min and max; a rise in the input is followed at once and a fall only once it reaches the hysteresis; a higher value is sent at once and a lower one only after `dwell_s` since the last change and, when the curve has `hold_s`, only once its target has stayed lower for `hold_s` without a break (absent means 0); a key is driven only while its request kind is `none`, `transient` or `hold`, the core's own claim at the reading it found (so after a daemon restart the curve takes the key back), and any `override`, `target` or `budget` request is left alone and never cleared. **R1 to R5:** a missing or non-numeric input clears the key the program set, and no value is guessed; nothing is sent while the daemon is tripped; a set the core dropped is sent again; a profile switch or a curve edit takes effect on the next loop, and a key that leaves the active profile is cleared; a refused set is logged once per key and reason and retried next loop; a refused or lost clear is owed and retried every loop until it lands, and nothing new is driven on that key meanwhile; an unreachable socket is logged once and retried after `period_s`. **P7:** on SIGTERM or SIGINT, and with `--clear` (the unit runs it as `ExecStopPost`), the program sends a transient clear for every key whose request kind is transient, then exits 0, or 1 when a clear was refused or the daemon could not be reached.

**Stray values and bad input.** Every loop the program also clears any transient on a key outside the active profile that this run does not track (a value left by an earlier run whose stop clear failed), and does so with no config too, since only the policy makes transient sets today; a key whose drive raises is logged, handed back and the other keys still run; the stop clear (P7) tries each key three times, 1 s apart. A curve whose input comes from another plugin (for example `ec/pwm3` on `nvml-fan/ada_temp`) needs that reading listed for the fan in the core config's `inputs` (`"inputs": {"ec/pwm3": ["nvml-fan/ada_temp"]}`): then a lost reading holds the fan at full when its actuator is `safe = "full"` (`ec/pwm1` to `ec/pwm3`; `ec/pwm4` is `handback` and goes to the firmware either way), and the policy logs the lost input once per distinct message; without it the fan goes back to the EC's own Auto table, which follows CPU and board temperatures, not the GPU's. A curve on a GPU temperature also replaces the firmware's own response to CPU and board heat for that fan, so keep its lowest point at or above the firmware's idle duty, and rely on a core `trips` entry for a hot CPU.

A profile whose points sit below the firmware's Auto table makes the fan quieter than stock, at the cost of more heat; the `quiet` example keeps every point at or above the Auto table, so it never sits below the firmware curve: checked against the CPU high table's falling edge at every whole degree from 20 to 100 C.

To switch profile at runtime: `boardctl config set clients.policy.profile '"max"'`, or `boardctl config edit`. A hand `boardctl set` on a fan wins until `boardctl clear`: its request kind is `override`, which the program never drives, so it leaves that key alone (C4).

**Journal** (`journal.jsonl`, append-only JSON lines): `ts`, `event`, `key` or `name`, `old`, `new`, `reason`, `source`. Events: `write`, `release`, `claim`, `refused`, `config`, `plugin`, `trip`, plus `set` and `clear` for accepted override changes. Every release and every failed write is journaled. A landed write is journaled when it changes the value boardctl last wrote, or when it puts back a budget key whose reading drifted more than 1 W off that value. A landed re-assert of an unchanged value is not journaled; `quiet_writes` in the core counts it. A transient `set` that repeats the transient value already in force is not journaled either. A journal write failure never interrupts a write, release or shutdown: it is printed to stderr and shown as `journal_error` in `status`. At `journal_max_bytes` (default 10 MiB) the journal is renamed `journal.jsonl.1`, replacing an older one, so at most two files exist; a failed rotation is shown as `journal_error`. `journal.jsonl.1` is deleted once its last line is 90 days old (`JOURNAL_KEEP_S`), looked at once an hour. The read op `{"op":"journal","n":<1..500, default 100>}` returns the newest entries, oldest first, falling back to `journal.jsonl.1` when the current file holds fewer than `n` good entries, and it counts each line that is not a JSON object in `skipped` rather than returning it.

**Logs** (`logs.py`, `log_switch.py`). Every boardctl program logs to stderr, one line each with time, level, logger and pid; under a unit that is the systemd journal. Loggers sit under `boardctl`, such as `boardctl.core` or `boardctl.amt`. The level is INFO unless `BOARDCTL_LOG_LEVEL` says DEBUG or WARNING at start. To change it with no restart, write the switch file, which each daemon looks at every 2 s:

```
echo DEBUG | sudo tee /etc/boardctl/log-switch                  # every unit, for 60 minutes
echo 'DEBUG boardctl.policy' | sudo tee /etc/boardctl/log-switch   # one logger
echo 'DEBUG until=2027-01-05T18:00' | sudo tee /etc/boardctl/log-switch   # until a time, UTC
sudo rm /etc/boardctl/log-switch                                # back to the start level
```

`BOARDCTL_LOG_SWITCH` names that file and every unit sets it; without it a program uses `~/.config/log-switch/boardctl`. A raised level always ends, and no switch can hide a WARNING. The command line, the MCP server, the terminal dashboard and `ms_ec_ctl.py` say nothing at INFO, and read the file once, at start. The dashboard logs only when its stderr is sent to a file, such as `2>tui.log`, since a line would spoil the screen. At INFO a tick that changes nothing writes no line, and the `write`, `set` and `clear` events of a temperature curve are DEBUG. A caught error logs its type, never its text, and no line holds a token, a credential, an account, a location or a request body. `log_switch.py` is the shared testing kit's file, copied byte for byte: change it there.

The web app (`web/app/lib/log.ts`) follows the same rules with its own two settings, `BOARDCTL_WEB_LOG_LEVEL` and `BOARDCTL_WEB_LOG_SWITCH`. Its file is `/run/boardctl-web/log-switch`, in the folder the container already mounts, and is looked at once a second at most, when a line is due. It takes one line, a level and an optional `until=`, for the whole server, and a restart of the host clears it:

```bash
echo DEBUG | sudo tee /run/boardctl-web/log-switch   # for 60 minutes
sudo rm /run/boardctl-web/log-switch                 # back to the start level
```

Its lines go to stderr under `boardctl_web`, so `docker logs boardctl-web` shows them. Each API request is one DEBUG line with the route's own name, status and time. A failure the browser polls into is said once at INFO or WARNING, then at DEBUG until the answer changes. Sign-in, enrollment, lockout and each board write are INFO or above. The code that runs in the browser logs nothing.

What bounds each log: the daemon's journal is at most two files of `journal_max_bytes`, the older kept 90 days; the history ring is capped by `--cap-mb`; the systemd journal is capped for the whole host by `packaging/journald-boardctl.conf` at 1 GiB and 90 days, once it is installed as `/etc/systemd/journald.conf.d/boardctl.conf`; the web app's container log is at most three files of 10 MB, the older two compressed, set in its `compose.yaml`. That log has no age limit, since Docker's `json-file` driver has none.

**Fixed graphics card numbers.** The kernel numbers `/dev/dri/cardN` and `renderD128+N` in the order the graphics drivers start, and at boot they start side by side, so the numbers can differ at each boot. `packaging/gpu-order-modprobe.conf`, installed as `/etc/modprobe.d/gpu-order.conf`, makes them start in one order: `i915`, `nvidia-drm`, then `xe`. The card in the Thunderbolt dock comes last, so a missing or late dock moves no other card. It takes effect at the next boot. With it the CPU's graphics are `card0` and `renderD128`, the two NVIDIA cards are 1 and 2, and the dock's card is `card3` and `renderD131`. `modprobe --show-depends xe` shows the order. Unload with `rmmod xe`, never `modprobe -r xe`, which would try to unload `nvidia-drm` too. `install.sh` does not install this file.

**Fault retry.** A plugin faulted by an exception in `read`, `floor`, `write`, `release` or `claim` is no longer dead until a config edit: it is set back to `running` once its backoff has passed, with its actuator table re-read. The backoff is 5 s after the first fault in a row, doubled after each further fault, capped at 300 s; a tick with no fault from that plugin resets it. The fault, each retry and each change are journaled once, and `status` shows a faulted plugin's `retry_in_s`. A plugin switched off by config or by `plugin` is never retried. A budget group whose plugin heals is claimed again through the normal claim gate.

**nvml-gpu offsets plugin** (`plugins/nvml_gpu/__init__.py`, class plugin). Drives each RTX card's power limit, locked graphics clock and clock offsets through NVML (ctypes, no pynvml). Its one switch is `boardctl plugin nvml-gpu on|off`, default off. It runs inside the daemon, with no separate program. Its actuators are `blackwell_` and `ada_` prefixed keys: `power_limit_w`, `locked_gfx_max_mhz`, `gfx_offset_mhz` and `mem_offset_mhz`. Each actuator is listed only when NVML states its bounds, and its floor is that minimum. An offset is written on every P-state the card answers (P0 and P2; the deprecated pair alone when the versioned API is missing). Its readings, per card prefix, are `power_draw_w`, `gfx_clock_mhz`, `mem_clock_mhz`, `vram_used_mib` and `vram_total_mib` (from `nvmlDeviceGetMemoryInfo_v2`, whose used leaves out the driver's reserved memory, as `nvidia-smi` does), the four actuator keys, and `offset_states_covered` and `offset_states_differ`. Saved priors live in `var/lib/boardctl/nvml-gpu-saved.json`, and each card's PCI address in `var/lib/boardctl/nvml-gpu-bus-ids.json`, both under root. It has no secrets. It never claims `power_limit_w` while `ultra-powerguard.service` is active, and NVML has no getter for a locked clock, so `locked_gfx_max_mhz` reads the last lock written, else the unlocked max.

**MCP server** (`userspace/boardctl/mcp/server.py`, class Feature). Serves six boardctl tools over stdio to an MCP client, as a client of the daemon socket. Its one switch is its client registration: an MCP client that lists it starts it, and removing the entry turns it off. No registration ships yet. Run it with `python3 -m userspace.boardctl.mcp.server [--socket PATH]`; it has no config keys. Its tools are `boardctl_status`, `boardctl_list`, `boardctl_get`, `boardctl_set`, `boardctl_clear` and `boardctl_plugin`. It returns daemon replies and has no readings of its own. It has no secrets. A write tool called without `confirmed` true sends nothing and returns the request it would send. The daemon client accepts only strict JSON (no NaN or Infinity, nothing nested past the parser's limit, a reply line capped in size), and only a reply whose `ok` is `true` counts as success; anything else is an error result, never a crash.

**Firmware drift guard** (`userspace/boardctl/drift.py`, class Feature). Reads a firmware string from a file, compares it with the recorded value, and turns off the plugins a mismatching check names. Its switch would be its own unit. No unit ships yet, so it runs only when started by hand. Run it with `python3 -m userspace.boardctl.drift [--socket PATH] [--once]`. Its config is `clients.drift`: `period_s` (an integer from 10 to 86400, default 60) and `checks`, a list of objects with exactly the fields `name`, `path`, `regex`, `expect` and `plugins`. It writes no readings; it sends each mismatching plugin an op with `enabled` false and a reason beginning `drift:`. It has no secrets. It never turns a plugin on: the operator turns it back on. A plugin already `off` gets nothing, and a `skipped` plugin is spared. A repeated check name makes the config invalid, and a loop with no valid config forgets every check's last result. An `ok: false` reply to one plugin's op is logged, and the loop goes on to the next plugin.

**AMT plugin** (`plugins/amt/__init__.py`, plugin). Reads the Intel AMT power state of `ms-02-ultra` from amt-mcp over MCP streamable HTTP, polling every 60 s, backing off after a failed poll; its amt_status call waits up to 30 s, since amt_status took 9 s live. Its one switch is `boardctl plugin amt on|off`, default off, and it runs inside the daemon. It has no config keys: the endpoint and device are fixed in the module. Its readings are `amt.reachable`, `amt.power_state`, `amt.age_s`, `power_cmd`, `next_boot_cmd`, `power_cmd_ok` and `next_boot_cmd_ok`. Its secret is the vault entry `amt-mcp-bearer`, read in-process. The vault entry `amt-mcp-bearer` is not yet in the board-center vault, so until it is added `amt.reachable`, `amt.power_state` and `amt.age_s` read None and every setter write is refused with nothing recorded. If `NVAULT_CONFIG` names another store, the bearer reads as missing. Its two setters send one amt-mcp action each: `power_cmd` calls `amt_power` (restart, shutdown, power_cycle, shutdown_hard_graceful, power_cycle_hard_graceful, power_on, sleep_light, sleep_deep, hibernate, immediate_power_cycle, immediate_shutdown, hard_power_off, hard_power_cycle, hard_reset, nmi) and `next_boot_cmd` calls `amt_set_next_boot` (bios_setup, pxe, hard_disk, cd_ider, floppy_ider, diagnostic, clear), each with `confirmed` true. A value is a command, `seq * 100 + index` in that list, for example `boardctl set amt/power_cmd 113` for `hard_reset`. Each command fires at most once: the write checks the value, then reads the bearer before it records anything, and with no bearer it is refused and nothing is recorded, so the same value sends once the bearer is there; otherwise it is saved in `var/lib/boardctl/amt-fired.json` before it is sent, the same value again sends nothing (the core re-writes a target every `refresh_s`, and a set survives a reboot), and a sequence number at or below the last one is refused, so send `213` to repeat it. A sender thread sends each command off the core tick, its tools/call waiting up to 60 s, so a write waits only on the bounded vault read (at most 0.5 s) and on saving the local fired record (an fsync'd write). A release or a trip drops that setter's queued commands unsent, and the daemon's shutdown drops every queued command; a command the sender has already taken cannot be recalled and is still sent. `power_cmd_ok` and `next_boot_cmd_ok` report the newest command queued for that setter, None until its outcome is known: 1 when amt-mcp's reply says it was applied (`amt_power`: `applied` exactly true; `amt_set_next_boot`: the reply echoes the target); 2 when it was sent and its outcome is unknown (`applied` anything but true, which amt-mcp reports when AMT sends no ReturnValue; a next-boot reply naming no target or another target; any failure once the tools/call was sent, except a 401 or 403 or a named refusal below; or any error reply but a named refusal, including a lost reply while AMT was being called and a definite AMT refusal such as a non-zero ReturnValue, which the plugin cannot tell apart), so check the host before resending, since a resend can repeat the action; 0 for an error reply naming one of amt-mcp's refusals raised before the action request goes to AMT, though a read may have gone first (`confirmation_required`, `power_state_not_available`, `unknown_device`, `unknown_power_action`, `unknown_boot_option`, `boot_option_needs_`, `boot_target_not_allowed`, or the bearer gate's "nothing ran"), a failure before the send, or a dropped command; None when no outcome is known in this run. A refused write (bad value, used sequence, no bearer, unreadable record) is not a command: it changes no reading, and the core journals the refusal. The core journals a write as ok when its command is queued; the readings report what happened after. Commands dropped by a release within 30 s before the daemon's stop or during it, a command still in flight, and one whose outcome turned unknown while stopping are returned from `stop()` and journaled as "stopped with sends unconfirmed"; older drops were logged when they happened. An unreadable record refuses every command. A 401 or 403 stops polling until restart; a setter write is still queued and sent, and a refused one reads 0. It never follows a redirect. It never uses a proxy from the environment.

**Powerwatch plugin** (`plugins/powerwatch/__init__.py`, plugin). Reads the newest row of the local power log from the tail of its file. Its one switch is `boardctl plugin powerwatch on|off`, default off, and it runs inside the daemon. It reads only the newest `power-*.csv` under root `var/log/ultra-power` by mtime. Its readings are one `powerwatch.<column>` per column of that file's header except `time`, which gives `powerwatch.age_s` instead. It has no config keys and no secrets. It is read-only and threadless: it writes nothing and opens no network or vault. The row's date comes from the file name (`power-YYYYMMDD-HHMM.csv` or `power-YYYYMMDD.csv`) and its time from the `HH:MM:SS` `time` column, in local time. A row whose time falls before the name's `HHMM` start, compared as instants, is taken as past midnight; the logger can stamp one such row in the instant midnight passes. A row more than 30 s old, or more than 30 s in the future, reads as None for every key except `powerwatch.age_s`. When the age cannot be computed (a name without a date, or a bad time), every key reads None, `powerwatch.age_s` included. No file, a read error, no complete data row, or a row shorter than the header gives no readings at all, since the keys come from the file's header. In the repeated hour at the autumn clock change, a row's time is read as the instant nearer the file's last write, and a second-pass row in a file started in the first pass stays on the file's date. A value that is not a finite number (NaN, an infinity, or an overflowing number such as `1e999`) reads as None.

**Lanes plugin** (`plugins/lanes/__init__.py`, plugin). Reports the health and load of the local LLM lanes (llama.cpp servers). Its one switch is `boardctl plugin lanes on|off`, default off, and it runs inside the daemon. Its config is `plugins.lanes.lanes`, a dict of lane name to a spec. A spec is an int port (127.0.0.1, no key) or an object `{"host", "port", "auth_file"}`: host `localhost`, a loopback address (127.0.0.0/8) or an address in 172.16.0.0/12, the Docker private range the live lanes use, port 1 to 65535, `auth_file` an optional absolute path. Any other shape gives no lanes. With `auth_file`, the file's first line is sent as `Authorization: Bearer <key>` on both GETs, re-read each poll, and only while the host is loopback or its most specific route in `/proc/net/route` (longest prefix, then lowest metric) has no gateway and is on a Docker bridge (`docker0` or `br-` and 12 hex digits); otherwise that lane reads `up` 0 and the key is not sent, so the main routing table never sends it through a router, a tunnel or a NIC (policy rules from `ip rule` are not read). A missing or empty auth file reads that lane `up` 0. Its readings are `lanes.<name>.up`, `slots_total`, `slots_busy`, `tokens_per_s` and `requests_processing` for each lane. A lane whose poll fails reads `up` 0 with every other value None. A `/slots` body that is not a JSON list, or a metric value that is not a number, fails the poll the same way. Its secret is the auth file, which it never logs or reports. It has no actuator. Its polling thread reads each lane's `/slots` and `/metrics`, and `read()` never does network itself. It never follows a redirect and never uses a proxy from the environment. A value older than 15 s reads None. A value that is not a finite number (NaN, an infinity, or an overflowing number such as `1e999`) reads as None.

**NVBIOS plugin** (`plugins/nvbios/__init__.py`, plugin). Swaps each RTX card's VBIOS image through the NVIDIA module override in `/etc/modprobe.d/nvidia-vbios-override.conf`. Its one switch is `boardctl plugin nvbios on|off`, default off, and it runs inside the daemon. Its actuators are `blackwell_vbios_image` and `ada_vbios_image`, each an integer index into that card's image list: the sorted files in the library dir matching `gpu0-*.bin` (Blackwell) or `gpu1-*.bin` (Ada), read live. Its readings are `<card>.target_index`, `loaded_index`, `pending`, `faulted` and `power_max_limit_w`, the last from NVML. A set refuses before any write when the index is out of range, the file is missing or unreadable, a process holds a card, the CPU is at or over 75 C or its reading fails, the other card is pending, a swap is running, or the rewritten Size would not equal its image's size. Otherwise it backs the override file up to `<backup dir>/nvidia-vbios-override.conf.pre-nvbios-<UTC stamp>`, rewrites only that card's Size and Image atomically, writes a swap conf that stops no container and adds `boardctl-policy.service` then `boardctl.service` to STOP_SERVICES, the policy first so the swap starts it again, starts `swap-live.sh` as the transient unit `nvbios-swap` bounded to 180 s, and returns at once. A pending swap resolves on the next read or set, not only at start: the last `<ISO time> swap: SWAP-*` line after the swap's recorded start decides as soon as it is logged, so an aborted swap resolves without a restart. A swap with no result line counts as failed once 210 s (the 180 s bound plus 30 s) have passed since its start; until then it stays pending and refuses other sets. SWAP-OK completes it. Any other result, or no line, restores the backup, reloads the previous image once, and faults the key with that line as its reason. The swap unit runs with `--collect`, so a failed unit does not stay loaded under the name the reload reuses. Its state is `var/lib/boardctl/nvbios/state.json`. The image names are shown in `var/lib/boardctl/nvbios/listing.json`, written beside it. Nothing is written at boot. `release` writes nothing (no file, no card, no state) and never clears a fault. A card faulted on image X refuses a set to X, naming the fault and the loaded image. The fault clears only when a set to another image of that card is accepted, and an accepted set to the loaded image counts (it is a no-op that clears the fault). To retry X, set the loaded image first, then set X. Paths come from `plugins.nvbios.paths`, and `swap_script` must be set there, or every set is refused.

**ec plugin** (`plugins/ec/__init__.py`, plugin). Drives the MS-02 Ultra EC fans through the `ms_ec` driver's hwmon files. Its switch is `boardctl plugin ec on|off`, default on. Its readings are `temp_cpu`, `temp_board` and `temp_board2` (degrees C), `fan_cpu`, `fan_sys1` and `fan_sys2`, `pwm1` to `pwm4` with each `pwmN_enable`, and the raw EC bytes `ec_<addr>` read from XRAM. Its actuators are `pwm1` (CPU), `pwm2` (SYS Fan 1), `pwm3` (SYS Fan 2) and `pwm4` (PCIE header), each 0 to 255, the 8-bit width of the hwmon `pwmN` ABI. A claim is refused with OwnerActive while `allow_write` under `sys/module/ms_ec/parameters` is not `Y`. With no target a fan stays on the EC firmware's Auto curve. On fallback `pwm1` to `pwm3` are written to full and `pwm4` is handed back to firmware. A set writes the `pwmN` file, and a missing `ms_ec` device raises RuntimeError. A release writes `2` to `pwmN_enable`, which returns the fan to firmware. It keeps no saved prior file. Its floors come from the EC 0.19 tables and are published to `run/ms-ec/floor.json`, and only when `sys/class/dmi/id/ec_firmware_release` reads `0.19`.

**cpu plugin** (`plugins/cpu/__init__.py`, plugin). Read-only RAPL energy and power, cpufreq, throttle counters and intel_pstate limits. Its switch is `boardctl plugin cpu on|off`, default on. Its readings are `rapl.<domain>.energy_j` and `rapl.<domain>.power_w` for each `intel-rapl` zone under `sys/class/powercap` (keyed by its `name` file), `freq.<policy>.cur_mhz`, `throttle.core_count`, `throttle.package_count`, and `pstate.max_perf_pct`, `pstate.min_perf_pct` and `pstate.no_turbo`. It also reads `util.total_pct` and `util.cpu<N>_pct`, the percent of CPU time busy since the previous read from `/proc/stat`, `load.1m`, `load.5m` and `load.15m` from `/proc/loadavg`, `load.cpus`, the count of `cpuN` lines, and host RAM from `/proc/meminfo`: `mem.total_gib`, `mem.used_gib` (MemTotal less MemAvailable) and `mem.used_pct`, all three None while the file is unreadable or its MemTotal and MemAvailable are missing or out of range. A `power_w` reads None on the first read after start, on a non-positive time step, while the energy file is unreadable, above 1000 W, and when a counter reset would read as a wrap. It has no actuators, so nothing is set, released or saved.

**hwmon-ro plugin** (`plugins/hwmon_ro/__init__.py`, plugin). Read-only sensors from `sys/class/hwmon` and `sys/class/thermal`. Its switch is `boardctl plugin hwmon-ro on|off`, default on. Its readings are `<hwmon name>.<device>.<attribute>` for each `temp`, `fan`, `in`, `curr`, `power`, `energy` and `freq` `N_input` file, where the device is the basename of the resolved `device` link (or `virtual`), and `thermal.<type>.<zone>` for each thermal zone. Readings are scaled to base units (degrees C, V, A, W, J and Hz), and fan speeds are not scaled. It has no actuators and writes nothing, so nothing is set, released or saved.

**nic plugin** (`plugins/nic/__init__.py`, plugin). Read-only NIC link state and byte counters from sysfs. Its switch is `boardctl plugin nic on|off`, default on. Only interfaces with a `device` link are read, so `lo`, bridges, veth and docker are skipped. Its readings for each such interface are `nic.<iface>.speed_mbps` (None while the link is down), `nic.<iface>.carrier`, `nic.<iface>.up`, `nic.<iface>.rx_bytes` and `nic.<iface>.tx_bytes`. It has no actuators, so nothing is set, released or saved.

**storage plugin** (`plugins/storage/__init__.py`, plugin). Read-only NVMe SMART health from `nvme smart-log /dev/<nvmeN> -o json`, run at most once per controller every 60 s on a plugin thread. Its switch is `boardctl plugin storage on|off`, default on. Its readings are `nvme.<model>_<last four serial characters, or none>.<field>` for `temp_c`, `temp_sensor1_c`, `temp_sensor2_c`, `critical_warning`, `media_errors`, `percent_used`, `warning_temp_time`, `critical_comp_time`, `thm_temp1_trans_count`, `thm_temp2_trans_count`, `thm_temp1_total_time` and `thm_temp2_total_time`; the serial itself is never exposed. A SMART key reads None before the first refresh, after a failed refresh, and once its last good data is more than 120 s old. It has no actuators, so nothing is set, released or saved.

**watchdog plugin** (`plugins/watchdog/__init__.py`, plugin). Read-only watchdog timeout, time left and active state from `sys/class/watchdog/watchdog<N>`. It never opens anything under `/dev`, so it cannot arm a watchdog. Its switch is `boardctl plugin watchdog on|off`, default on. Its readings are `watchdog.<identity>.timeout_s`, `watchdog.<identity>.timeleft_s` (absent when the `timeleft` file does not exist) and `watchdog.<identity>.active` (1 when `state` reads `active`), where the identity is the `identity` file with spaces as underscores, or the directory name. It has no actuators, so nothing is set, released or saved.

**igpu plugin** (`plugins/igpu/__init__.py`, plugin). Drives the Intel iGPU's GT frequency window through the `gt/gt0` files of the i915 card whose device is not `0000:89:00.0` (the B70). Its switch is `boardctl plugin igpu on|off`, default off. Its actuators are `rps_min_mhz`, `rps_max_mhz` and `rps_boost_mhz` (MHz), each bounded by `rps_RPn_freq_mhz` and `rps_RP0_freq_mhz` read live, with min never above max. Its floor is RPn, and on fallback it is handed back. Its readings are those three keys and `act_freq_mhz`. No owner refuses a claim, and an unreadable prior raises RuntimeError. A claim saves the first prior of each key in `var/lib/boardctl/igpu-saved.json`, which survives a restart. A set whose readback is more than 50 MHz from the value written is refused with Refused, and the prior is written back when the readback calls for it. A min or max that would cross its partner moves the partner only when the partner is claimed; otherwise the written key yields to it. A release writes the saved prior back.

**thermal plugin** (`plugins/thermal/__init__.py`, plugin). Drives cooling-device states and writable trip points read from sysfs. Its switch is `boardctl plugin thermal on|off`, default off. Its actuators are `cdev_<type>_<ordinal>_state` (a cooling device's `cur_state`, 0 to its `max_state`) and `<zone type>_trip<k>_mc` (a writable `trip_point_<k>_temp` in millidegrees C, bounded by the int32 range). Its readings are the same keys with the file values. A claim of a cooling device is refused with OwnerActive when a zone bound to it has a mode other than `disabled`, or when a zone's binding or mode cannot be read; the same check runs at every write and release. A trip point has no owner. A write outside the bounds raises RuntimeError. A device refusal, or a readback that differs from the value written, raises Refused, and the prior is written back when the readback calls for it. A release writes the saved prior back from `var/lib/boardctl/thermal-saved.json`, which keeps the first prior across restarts.

**cpu-freq plugin** (`plugins/cpu_freq/__init__.py`, plugin). Drives the Intel pstate percentages, the turbo and dynamic-boost switches, and each cpufreq policy's MHz limits, governor and energy performance preference. Its switch is `boardctl plugin cpu-freq on|off`, default off. Its actuators are `max_perf_pct` and `min_perf_pct` (percent, 0 to 100), `no_turbo` and `hwp_dynamic_boost` (flags, 0 to 1; the boost is listed only when its file exists), and per policy `policy<N>_max_mhz` and `policy<N>_min_mhz` (bounded by that policy's `cpuinfo_min_freq` and `cpuinfo_max_freq`, and listed only when both read), `policy<N>_governor` and `policy<N>_epp` (an index into the device's own available list, with the saved prior as the name), and `policy<N>_epp_raw` (0 to 255). Its readings are those keys and `policy<N>_cur_mhz`. A claim of `policy<N>_epp` or `policy<N>_epp_raw` is refused with OwnerActive while the other key on the same EPP file is claimed. A device refusal raises Refused, and so does a readback that differs from the value written; the prior is written back when the readback calls for it. A min or max moves its partner only when the partner is claimed. A release writes the saved prior back from `var/lib/boardctl/cpu-freq-saved.json`, which keeps the first prior across restarts. On fallback every key is handed back.

**cpu-power plugin** (`plugins/cpu_power/__init__.py`, plugin). Drives the package power limits PL1 and PL2 through the RAPL sysfs zone `intel-rapl:0`. Its switch is `boardctl plugin cpu-power on|off`, default off. Its actuators are `pl1_w` and `pl2_w` (watts, handed back on fallback). The min bound is `constraint_N_min_power_uw` read on every call (0 when absent), and the max bound is `UNBOUNDED_W`, 10000 W, because no powercap file states the range of the limit. Its readings are `pl1_w`, `pl2_w`, `pl1_w_constraint_max_w` and `pl2_w_constraint_max_w` (shown only, never enforced), and `pl1_window_s` and `pl2_window_s`. A claim is refused with OwnerActive while `ultra-powerguard.service` is active. A write outside the bounds raises RuntimeError. A readback more than 1 W from the value written raises Refused, and the prior is written back when the readback calls for it. Raising PL1 above PL2 moves PL2 only when PL2 is claimed. A release restores the saved prior from `var/lib/boardctl/cpu-power-saved.json`, which `prior()` also returns.

**cpu-power-mmio plugin** (`plugins/cpu_power_mmio/__init__.py`, plugin). Drives the package power limits through the MMIO mirror of RAPL, zone `intel-rapl-mmio:0`. Its switch is `boardctl plugin cpu-power-mmio on|off`, default off. Its actuators are `mmio_pl1_w`, `mmio_pl2_w` and `mmio_pl4_w` (watts, handed back on fallback), each listed only when its `constraint_N_power_limit_uw` file exists. The min bound is `constraint_N_min_power_uw` read on every call (0 when absent), and the max bound is 10000 W. Its readings are those keys and `<key>_constraint_max_w` (shown only, never enforced). Its keys join no budget group. A claim is refused with OwnerActive while `ultra-powerguard.service` is active, and a claim that cannot read its prior raises Refused. A write equal to the current reading sends nothing. A device OSError, or a readback that differs from the value written, raises Refused, and the prior is written back when the readback calls for it. A release restores the prior, saved in `var/lib/boardctl/cpu-power-mmio-saved.json`.

**xe-b70 plugin** (`plugins/xe_b70/__init__.py`, plugin). Drives the Arc B70 fan (PWM) through the patched `xe` driver's hwmon files on `0000:89:00.0`. Its switch is `boardctl plugin xe-b70 on|off`, default on. Its one actuator is `fan` (`pwm1`, 0 to 255, written to full on fallback). Its readings are `temp_pkg` and `temp_vram` (degrees C, from `temp2_input` and `temp3_input`), `fan_rpm`, `fan_rpm_zero_reads`, `fan_rpm_max` (the fan's top speed in rpm, from `fan1_max`), `pwm1_enable`, `pwm1`, `fan`, which repeats `pwm1` as the actuator's own reading, and `vram_used_mib` and `vram_total_mib`, the `usage` and `size` lines of the `xe` debugfs `tile0/vram_mm` of the DRM minor whose `name` file names `0000:89:00.0` (root only; both None when no such minor or no good lines are found). `fan_rpm` is the peak of the `fan1_input` reads of the last 30 seconds, one read per poll (about five polls on the Ultra, which polls about every 6 s), because the tach counter updates in bursts: at a held duty, one-second reads swing from 0 to the true speed, and an average undercounts. `fan_rpm_zero_reads` counts how many of those reads were exactly 0 (both None when none read a number). The patched xe on the Ultra caches `fan1_input` for 1 s and shares it across readers (toolkit patch 0003). A claim writes `1` to `pwm1_enable`, switching to manual. A set writes the smallest `pwm1` value whose driver truncation still reaches the requested percent, so the fan never runs below the value requested. A release runs the operator's `/data/b70-tune/fanapply.sh` through `/bin/bash` in its own process group with a 5 s bound; a non-zero exit raises RuntimeError, and an expired run raises TimeoutExpired after its group is killed. Its floor is interpolated from the factory table at the hotter of `temp_pkg` and `temp_vram`. It keeps no saved prior file.

**xe-b70-oc plugin** (`plugins/xe_b70_oc/__init__.py`, plugin). Drives the Arc B70 overclock files of the patched `xe` driver under `tile0/gt0/oc`. Its switch is `boardctl plugin xe-b70-oc on|off`, default off. Its actuators, each listed only when its file exists and its bounds are known, are `mem_speed_mbps` (Mbps, 14000 to 21500), `temp_limit_c` (C, 60 to 100) and `vf<idx>_mv` (mV, 400 to 1200, one per line of `vf_curve`). These bounds are constants in the plugin, cited there from the driver source as built on the board. Its readings are the same keys with cached values, which are read from the device only at first use, at claim, after each write and at release. A write that is not an integer within the bounds raises ValueError. A value equal to the cache writes nothing. A device OSError, or a readback that differs from the value written, raises Refused, and a bad readback is never written back. A claim whose current value cannot be read raises Refused. A release reads the device and writes the saved prior back only when it differs, from `var/lib/boardctl/xe-b70-oc-saved.json`.

**xe-b70-power plugin** (`plugins/xe_b70_power/__init__.py`, plugin). Drives the Arc B70 GT clock window, the power cap and the GT power profiles through the patched `xe` driver's sysfs and hwmon files. Its switch is `boardctl plugin xe-b70-power on|off`, default off. Its actuators are `gt_min_mhz` and `gt_max_mhz` (MHz, bounded by `rpn_freq` and `rp0_freq` read live), `power_cap_w` (W, from the device's minimum cap, which is `power1_cap_min`, else `power1_min`, else 0, up to `power1_crit`, read live; 0 disables the cap), and `gt<N>_power_profile` (an enum over the names in `tile0/gt<N>/freq0/power_profile`, where the value is the index and the saved prior is the name). Its readings are `gt_min_mhz`, `gt_max_mhz`, `power_cap_w`, `gt_act_mhz`, `gt_cur_mhz`, `busy`, `busy_pct`, `power_draw_w` and each profile key. `power_draw_w` is the card's measured draw in W, from the energy file labelled `card` as delta energy over delta clock between two reads; it is None on the first read, when the energy is unreadable, on a non-positive time step, on a decreasing counter, and above 1000 W (`MAX_DRAW_W`), and the B70 is outside the budget, never a budget sum. `busy` is 1 when any B70 client's busy cycles moved since the last read; the first read and an unclear read (a client seen in only one of two reads, or a counter that went backwards) also count as busy, and no clients is 0. A client that prints no `drm-cycles-` lines also counts as busy, since it cannot be judged idle. The window is the time between two `read()` calls, which the core makes once per tick (`tick_s`); any extra `read()` caller would shorten it. `busy_pct` is the busy share over the window for display only, and the policy does not use it. Its floor is the lowest limit, except that `power_cap_w` has no floor when its minimum is 0. No owner refuses a claim, and a claim whose prior is unreadable raises Refused. A write whose readback differs by more than 1 W (cap) or 50 MHz (clock) raises Refused, and the prior is written back when the readback calls for it. A profile the device refuses, or shows a name other than the one written, raises Refused. A min or max moves its partner only when the partner is claimed. A release restores the saved prior from `var/lib/boardctl/xe-b70-power-saved.json`.

**Storm follower** (`userspace/boardctl/ecoflow_follow.py`). Applies the `upsplan` storm rule to a second EcoFlow station that the daemon does not drive. Every 60 s it reads `upsplan/want_full` and sets that station's charge limit to 100 while it is 1, else 60, and drains it on the outlets while it sits above the limit. It puts the station back on wall power when the value cannot be read and when it stops. A limit set by hand is reverted. Its switch is its own unit, `packaging/boardctl-ecoflow-follow.service`, which takes the serial from `ECOFLOW_FOLLOW_SERIAL` in `/etc/boardctl/ecoflow-follow.env`.

**History** (`userspace/boardctl/history.py`, class Feature). Records the daemon's readings in a bounded on-disk ring of JSON-lines segments. Its switch is its own unit, `packaging/boardctl-history.service`, which runs it with `--period 10 --cap-mb 1024`, about four days of readings at 22 KB a row; the core does not know it exists. By hand, run it with `python3 -m userspace.boardctl.history [--socket PATH] [--dir PATH] [--period 10] [--cap-mb 1024]`. Its only config is those flags, with `--dir` defaulting to `/var/lib/boardctl/history`; `--period` takes seconds, 0 to 86400 (0 means no pause between polls), and `--cap-mb` whole megabytes, 1 to 4096, and any other value is refused at start. Each line is `{"t": unix seconds, "r": readings}`, in segments named `seg-<12-digit number>.jsonl`; a segment closes at an eighth of the cap or 16 MiB, whichever is smaller. The total is kept at or under `--cap-mb` plus one line, and the oldest segments are deleted first. It has no secrets. It never deletes the current segment, and a torn line is skipped on read. A malformed, too-deep, or not-`ok: true` daemon reply skips that loop and is logged; the process goes on. A daemon reply whose content is longer than 1 MiB, not counting its newline, skips that loop and is logged. A reply holding NaN, Infinity or a number too large for a float is malformed, and a reading that is not strict JSON is never written.

**Alerts** (`userspace/boardctl/alerts.py`, class Alerts). Sends the daemon's edge events to the operator's Signal group through node-signal-mcp. Its switch would be its own unit. No unit ships yet, so it runs only when started by hand. Run it with `python3 -m userspace.boardctl.alerts [--socket PATH] [--once]`. `--once` reads status twice, `period_s` apart, sends what that pair queues, and exits 0 after a sent batch or with nothing queued, and 1 when the send failed, the bearer was missing, events stayed queued unsent (not due, or sends stopped), the config is missing at either status read, or a status read fails (a lost socket or a malformed daemon reply). Its config is `clients.alerts`: `period_s` (an integer from 5 to 86400, default 15), `min_gap_s` (a non-negative integer, default 300), `account_id` and `group_id`, both non-empty strings, and `session`, a `name@host` string: the session name sent as `X-Isaac-Session`, which must hold a Signal subscription for the group. It writes no readings. Its secret is the vault entry `signal-mcp-bearer`. The vault entry `signal-mcp-bearer` is not yet in the board-center vault, so until it is added nothing is sent. If `NVAULT_CONFIG` names another store, the bearer reads as missing and nothing is sent. It never follows a redirect and never uses a proxy from the environment. The edges it sends are a plugin going to `faulted`, the tripped flag going from false to true, and the budget state going to `handed back` or `frozen`. It never sends two attempts closer than `min_gap_s`, holds at most 20 queued events, and stops sending until restart after a 401 or 403. Its status loop never waits on a send. A malformed, too-deep, or not-`ok: true` daemon reply skips that loop and is logged; the process goes on. A daemon reply holding NaN, Infinity or a number too large for a float is malformed, and its 1 MiB cap does not count its newline. The Signal send reply is checked only for an error and for being a JSON object; its numbers are not checked.

**nvml-fan plugin.** Drives each RTX card's fan through NVML (ctypes). Each card's actuator range is the one the card states, read with `nvmlDeviceGetMinMaxFanSpeed` (source: the device's own NVML bounds, not a fixed 30-100). A card whose bounds call fails is listed with no actuator. It also reads `blackwell_fan_rpm` and `ada_fan_rpm`, each fan's measured speed from `nvmlDeviceGetFanSpeedRPM` (struct version `sizeof | 1 << 24`; `nvidia-smi` shows only percent); a failed read is null.

**Setter bounds (No Cages).** No setter refuses or narrows a value the device takes. Each bound is read from the device or cited beside it in the plugin's source: `cpu-power` holds the MSR limits (`pl1_w`, `pl2_w`) and `cpu-power-mmio` the MMIO mirror (`mmio_pl1_w`, `mmio_pl2_w`, `mmio_pl4_w`, outside the budget group), each with the zone's own minimum and no upper bound (the max is unbounded, since no powercap file states the range of the limit field: `max_power_range_uw` ranges the zone's power reading, not a limit), with `constraint_N_max_power_uw` shown as a reading only (it reads 55 W on a board that runs PL1 at 90 W); `cpu-freq` takes intel_pstate's 0-100 percents, the `hwp_dynamic_boost` switch, each policy's governor and EPP, and raw EPP 0-255 (EPP and raw EPP share one file, so only one of them is claimed at a time); `xe-b70-power` takes the GT window, the hwmon cap and each GT's power profile; `xe-b70-oc`, off by default, takes the patched xe driver's own limits for `mem_speed_mbps`, `temp_limit_c` and each `vf<idx>_mv` point; the `thermal` plugin, off by default, sets cooling-device states (0 to `max_state`) and writable trip points. A refusal is only for range, ownership, access or state: a cooling device bound to an enabled thermal zone, or one whose binding cannot be read, is owned by the kernel governor, checked at every claim, write and release. A device that answers busy, nothing staged, or a changed value raises `Refused`: journaled once and retried, never a plugin fault, so the plugin's other keys keep running. A refused write or release is not repeated every tick: the key is tried again after 5 s, doubled for each further refusal in a row and capped at 300 s; a new target ends the wait at once, so a moving target is tried each time it moves, a write that lands resets it, a release that lands or a plugin going off clears the key's waits so a new claim starts clean, and a budget key's write or release is retried every tick, since its put-back never waits, and a budget key's write and its release each journal a run of refusals once (a call of that kind that lands, or a new reason, ends its run); the pass that retries releases of unrunnable, unmanaged, frozen or held keys runs a budget release at most once per tick, so in that pass a key refused on both its write and its release is tried twice a tick, once each. A trip's safe fallback, a safe handback, a failed release's `act.max` write and the release when a plugin is turned off never wait and never start or extend a wait. Shutdown and a `plugins_dir` change try every release once whatever its wait says, an operator `set` or `clear` ends that key's waits at once, and `status` and `cli status` carry `waits` (key to seconds until its next try, a release's key suffixed ` release`); a `min_perf_pct` or `max_perf_pct` set outside the kernel's clamp is accepted, never lands, and shows in `waits`. After a bad readback a setter writes the prior back only on a raise, or when the device reads above the prior; a lowering is never raised, and `xe-b70-oc` never restores. On `cpu-freq` and the `xe-b70-power` cap and GT window, which clamp, a raise clamped toward the request is left in place and still raised as `Refused`. Every readback that differs from the value written raises `Refused`, including on `igpu`, `nvml-gpu`, `xe-b70-power` and `cpu-power`, so the core journals it once and retries it, never as a plugin fault. An `ecoflow` write that would move a partner nobody has claimed, or that no order of moves can satisfy while the device's current limits and claims stand, is `Refused` the same way. This holds for every setter that reads back: the thermal cooling states and trips, the NVML power limit and clock offsets, the iGPU window, and the RAPL, pstate and xe cap writers. An enum or a name (governor, EPP, power profile) goes back to its prior when the device reads back a name outside its own list or reads nothing, and a raw EPP number goes back only when it reads nothing. When a key's own write fails after a claimed partner was pushed up (PL2 for PL1, max for min, the iGPU and B70 max for min), the partner is put back to the value it held, but only while the key still reads its prior: a key left part way keeps its pushed partner so the pair never crosses; a key whose write lands after that check can still meet an undone partner. A partner pushed down is left down, and the original error is still the one raised. A `cpu-freq` release reads back twice, one 0.01 s wait apart, so a limit that lands within that wait is seen, and no readback loop sleeps after its last read; the shutdown pass sleeps at most 3.72 s across the Ultra's 124 keys against `TimeoutStopSec=20`, and a limit that lands later is the next tick's. The `xe-b70` restore script runs in its own process group under a 5 s bound; an expired run kills the whole group, waits at most 1 s more for it, and fails the release, which falls back as any failed release does, so no command the script started is left running. The `ecoflow` `stop()` waits at most 9 s for its restore passes, so the bounded shutdown terms (3.72 s, 5 s, 1 s and 9.05 s) sum to 18.77 s of the 20 s; a restore still unconfirmed then is reported and left saved for the next start. NVML calls on the `nvml-gpu` and `nvml-fan` release paths carry no time bound: a driver call cannot be abandoned safely. The `ecoflow` plugin never writes a failed send back: its sets are queued and the device's own confirmation is the readback. RAPL masks and never clamps, so any RAPL readback other than the request is a third value. `power_cap_w` has no floor (`None`) while its minimum is 0, which means cap off. A failed or empty curve read is retried at most once per 30 s. An enum setter (`unit` `enum:<names>`) takes an index into the device's own list and saves its prior by name. A new setter writes nothing when the device already holds the value, and the B70 OC files are read only at start, claim, write and release, since each read is a PCODE transaction on a card that may be serving inference.

## EcoFlow plugin

The `ecoflow` plugin drives one EcoFlow power station over EcoFlow's app API, the route the EcoFlow app and ecoflow-mcp use, with no NAS hop. The station is a DELTA 3 1500 or a DELTA 3 Classic. The config names it by serial, in `plugins.ecoflow.serial` (schema in `plugins/ecoflow/config.schema.json`, so the web config page has a field for it). With no serial the plugin reads and claims nothing. A changed serial takes effect at the next start of `boardctl`. Take the plugin's keys out of `manage` first, so the old station gets its values back: each station has its own file of saved values, `var/lib/boardctl/ecoflow-saved-<serial>.json`, and one station's values are never put on another.

A serial that starts with `P321` is a DELTA 3 Classic, which speaks protobuf on the same MQTT topics where a DELTA 3 1500 speaks JSON (`classic.py`). It has no `car_input_current_ma` and no `solar_charge_priority`: both read None and cannot be claimed. An offline Classic sends no reply, so its readings go stale after 120 s and then read None.

`appapi.py` signs in with the app account read from the board-center vault entry `ecoflow-app` (JSON with `email` and `password`). `NVAULT_CONFIG` must be absent or name `/etc/boardctl/vault/config.json`; any other path makes the plugin refuse with OwnerActive and leaves the variable alone. A vault read is bounded at 0.5 s in a worker thread, so a tick never waits on the vault: a blocked read is OwnerActive, and no second read starts while one is blocked. Every HTTPS request is paced at one a second in bursts of three; a 429 or 503 gets one bounded Retry-After wait (default 2 s, at most 30 s); a refused or failed sign-in backs off 60 s, doubling to 1 h. Reads and sets share one held MQTT session (`mqtt.py`), rebuilt only after a backoff of 5 s doubling to 300 s. The MQTT client id has the ecoflow-mcp form `ANDROID_<random hex>_<uid>` (`hub.go:385`). Get replies are matched by operateType, as `hub.go:552-553` does; a Classic's by holding a full status, and its set replies by the request's own sequence number.

`ecoflow/soc_over_cap` is a derived reading: `soc_percent` minus `max_charge_soc`, None unless both read. A charge limit lowered below the charge stops charging but does not drain the pack while wall power passes through (seen live 2026-12-17), so a policy curve on this reading drives `grid_bypass_disabled`, which drains the pack down to whatever limit the config holds: `"ecoflow/grid_bypass_disabled": {"input": "ecoflow/soc_over_cap", "points": [[0, 0], [1, 1]]}`. Above the limit the battery feeds the load. At or below it wall power passes through again. A lost reading clears the policy's set, so bypass goes back to the value saved at claim.

**UPS plan plugin** (`plugins/upsplan/__init__.py`, plugin). Says when the UPS battery should be full: during a storm alert, and for a monthly calibration charge that lets the battery recalibrate its gauge and balance its cells. Its one switch is `boardctl plugin upsplan on|off`, default off. It has no actuator and names no other plugin. Its readings are `want_full` (1 while `storm` or `calibrating` is 1), `storm`, `calibrating`, `feed_age_s` (seconds since the last good alert poll, None with no location or no good poll yet) and `next_calibration_h`. Its settings are `plugins.upsplan`, schema in `plugins/upsplan/config.schema.json`: `point` (the home as `lat,lon`; not set means no storm check), `events` (NWS alert names that count as a storm), `exit_hold_h` (12), `poll_s` (300), `calibrate_every_days` (30; 0 turns calibration off), `calibrate_hours` (6) and `calibrate_start_hour` (2, local; not set means start as soon as due). A thread polls `api.weather.gov/alerts/active?point=<lat,lon>` with a generic User-Agent, no proxy and no redirect. A poll that lists a matching alert saves its time; storm stays 1 for `exit_hold_h` after the last such poll. A failed or malformed poll moves nothing, so a dead feed never starts a storm and ends one after the hold. The calibration clock starts at the first read (no charge at install) and a window always ends after `calibrate_hours`, whatever the battery reads. Both clocks are kept in `var/lib/boardctl/upsplan.json`, so a restart keeps them. The full state model is in the module's docstring. The charge limit follows it through one policy curve, which keeps the idle and full limits in the config: `"ecoflow/max_charge_soc": {"input": "upsplan/want_full", "points": [[0, 60], [1, 100]]}`, with no stored target on that key (a transient policy set never replaces a stored target). When `want_full` drops, the `soc_over_cap` drain curve takes the pack back down to the idle limit.

Holds: the core holds a key at an in-range reading, and takes a key whose reading is outside its range only when a target or an override names it. A managed key that is not taken is listed under `untaken` in status, with a journal line. A claim sends nothing, and a release whose prior is outside the range sends nothing and reports it. Reads report the device's real value, even outside the range.

The five keys `grid_bypass_disabled`, `ac_always_on`, `ac_output`, `ac_timeout_minutes` and `unit_timeout_minutes` take the device's full range: the three switches 0 or 1, and the two timeouts the device's values `0, 30, 60, 120, 240, 360, 720 and 1440` minutes. A value outside those lists is refused as not an allowed value.

Release and shutdown: each key is FREE, CLAIMED or DUE. `release()` makes a claimed key DUE, queues its sends and returns at once with the keys not yet restored. One restore pass is the only place a restore is planned. It runs after each release and again from the plugin's retry thread, backing off 5 s doubling to 300 s, while any key is DUE. A restore never moves a partner unless that partner is DUE too. A restore bounded by a FREE partner finishes at that bound and counts as restored; one bounded by a CLAIMED partner stays DUE until that partner is released. A claim voids sends queued under an earlier claim, and a newer send for the same key replaces an older one not yet sent. A restart treats a saved entry that no claim holds as DUE and restores it; those DUE entries found at restart are reported by `restored()` too, once their restore finishes. A key released as not yet restored is journaled `restored after release` by the core once its restore finishes, whichever pass finished it.

`stop()` reads nothing. It runs restore passes for up to 9 s (`RELEASE_WAIT_S`), waits on the queue, and returns the keys still DUE, so this plugin never takes more than that from the core's 20 s shutdown. The source is ecoflow-mcp (Go); each ported rule cites its file and line in `appapi.py`.

## License

GPL-2.0. See SPDX headers in each source file.
