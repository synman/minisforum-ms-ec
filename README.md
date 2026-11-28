# minisforum-ms-ec: Minisforum MS-A1 and MS-02 Ultra EC hwmon driver

Fork of [Gitii/ms-a1-fan-controller](https://github.com/Gitii/ms-a1-fan-controller), extended to the
**Minisforum MS-02 Ultra** (Intel Core Ultra 9 285HX). The module is renamed `ms_ec` (DKMS package `ms-ec`,
hwmon name `ms_ec`) because it now serves more than one board. Everything below the MS-02 Ultra section is
the upstream MS-A1 documentation with the new names; `docs/FINDINGS.md` is upstream's MS-A1 research, kept as is.

Maintainer of this fork: [synman](https://github.com/synman). Original MS-A1 driver: germinii
([Gitii/ms-a1-fan-controller](https://github.com/Gitii/ms-a1-fan-controller)), GPL-2.0.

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
| `fan1` | `0xD5` @ `0x18/0x19` | fan tach, rpm |
| `fan2` | `0xD5` @ `0x16/0x17` | fan tach, rpm |
| `fan3` | `0xD5` @ `0x14/0x15` | fan tach, rpm |

`0xD5` answers only offsets `0x14`-`0x19`; `0xDD` answers `0x20`-`0x22` (`0x22` reads 100, meaning
unknown). Which physical fan (CPU, SYS1, SYS2 or PCIE header in BIOS) each tach belongs to is not mapped
yet. As on the MS-A1 this driver only reads; fan curves are set in BIOS (Advanced > Hardware Monitor:
FAN Mode, then per fan User Mode Auto / Manual Curve with 4 temperature and 4 PWM points, PWM 0-200 /
Fixed PWM 0-200).

Fan map on the MS-02 Ultra (matched against the BIOS Hardware Monitor): `fan1` = CPU fan, `fan2` = SYS Fan 1,
`fan3` = SYS Fan 2. The PCIE fan header has no tach.

### XRAM window (MS-02 Ultra only, read-only)

The MS-02 Ultra's EC is an ITE **IT5571** (Super I/O chip ID 0x5571 at port 0x4E). Since 0.3.0 the driver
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

Which ADC channel feeds which temperature, and the physical place of ACPI EC RAM byte 0x13 (a slow board
thermistor), are not known yet.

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
    dump_d5        Full 256-byte EC dump via cmd 0xD5 (discovery aid)
    dump_dd        Full 256-byte EC dump via cmd 0xDD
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
sudo modprobe ms_ec allow_scan=1    # expose the scan_cmds discovery debugfs file
```

| Param         | Default | Effect                                                                                 |
|---------------|---------|----------------------------------------------------------------------------------------|
| `big_endian`  | 0 (LE)  | RPM byte order (LSB-at-low-offset vs MSB-at-low-offset). Toggle if RPM looks wrong.    |
| `debug`       | 0       | Verbose per-transaction `dev_info` logging.                                            |
| `force`       | 0       | Bypass DMI gate. **Will write to 0x6C/0x68 on any system** - keep off on non-MS-A1.   |
| `allow_scan`  | 0       | Expose `/sys/kernel/debug/ms_ec/scan_cmds`. See *Discovery aids* below.              |

## Discovery aids

The module ships three debugfs files for reverse engineering the EC's command
set (mainly useful while building out fan-control / Phase 6):

| File         | Always present? | What it does                                                                 |
|--------------|-----------------|------------------------------------------------------------------------------|
| `dump_d5`    | yes             | 256-byte offset sweep using cmd `0xD5` (known fan-read).  Shows which offsets the fan command answers for. |
| `dump_dd`    | yes             | 256-byte offset sweep using cmd `0xDD` (known temp-read).                    |
| `scan_cmds`  | only when `allow_scan=1` | Sweeps ~45 candidate command bytes at a handful of known + exploratory offsets. Identifies which command bytes the EC ACKs.  |

```bash
# Always-on dumps:
sudo cat /sys/kernel/debug/ms_ec/dump_d5
sudo cat /sys/kernel/debug/ms_ec/dump_dd

# Command-byte sweep (requires opt-in, see safety notes below):
sudo modprobe -r ms_ec
sudo modprobe ms_ec allow_scan=1
sudo cat /sys/kernel/debug/ms_ec/scan_cmds
```

### `scan_cmds` safety

The scanner only **reads** (cmd, offset, wait OBF, read data) — it never
issues writes of unknown semantics. It additionally **hard-skips** these
known-write/state-change ACPI EC opcodes:

| Skipped | Why |
|---------|-----|
| `0x81`  | ACPI WR_EC — writes value byte to EC RAM |
| `0x82`  | ACPI Burst Enable — changes EC mode |
| `0x83`  | ACPI Burst Disable — changes EC mode |

Even so, a "read" probe on an unknown firmware can have side effects if the
EC interprets our `offset` byte differently. The scanner is therefore
**off by default**.  Treat its output as a one-shot diagnostic, then unload
and reload without `allow_scan=1` for normal operation.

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

# 5. raw EC dump - useful for discovering the write registers
sudo cat /sys/kernel/debug/ms_ec/dump_d5
sudo cat /sys/kernel/debug/ms_ec/dump_dd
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
- `scan_cmds` (opt-in via `allow_scan=1`) probes unknown EC command bytes.
  It only reads and hard-skips known-write ACPI commands, but treat it as a
  diagnostic and reload without `allow_scan` for normal use.

## License

GPL-2.0. See SPDX headers in each source file.
