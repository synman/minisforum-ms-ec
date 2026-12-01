// SPDX-License-Identifier: GPL-2.0
/*
 * ms_ec -- hwmon driver for the embedded controller of Minisforum MS-series
 * mini PCs (MS-02 Ultra, MS-A1).
 *
 * Copyright (C) 2026 Shell M. Shrader (synman, Shellware)
 *
 * Credits:
 *   - Inspired by msa1_ec, the MS-A1 driver by germinii
 *     (github.com/Gitii/ms-a1-fan-controller), GPL-2.0, which this began as
 *     a fork of.
 *   - The 0x6C/0x68 command channel and its 0xDD/0xD5 map were reverse
 *     engineered by JaxJiang (AIDA64 forum thread 16404, 2025-10-15).
 *   - The ITE I2EC XRAM read method comes from crypt0nX's
 *     MS02UltraFanControl (github.com/crypt0nX/MS02UltraFanControl).
 *
 * Both boards answer a vendor command channel beside the ACPI EC:
 *
 *   command/status port 0x6C, data port 0x68
 *   status bit0 OBF (data ready), bit1 IBF (EC busy)
 *   cmd 0xDD + offset -> signed degC   (0x20 CPU, 0x21 board)
 *   cmd 0xD5 + offset -> fan tach byte (0x18/19 fan1, 0x16/17 fan2, 0x14/15 fan3, LE rpm)
 *
 * The MS-02 Ultra also exposes:
 *
 *   - ACPI EC RAM byte 0x13, read through the kernel's ACPI EC (ec_read).
 *     It is a slow board thermistor that neither the BIOS nor the DSDT names.
 *   - its ITE IT5571 XRAM, read through the Super I/O "I2EC" window at
 *     0x4E/0x4F.  Kernel lockdown blocks userspace ioperm under Secure Boot,
 *     so the read lives here.  Only the SIO index/address registers are
 *     written, never an XRAM byte.  The port pair is claimed with
 *     request_muxed_region, and the read is refused unless the SIO chip ID
 *     reads 0x55xx.
 *
 * Fan control (MS-02 Ultra only; writes need allow_write=1, settable at runtime): pwm1-pwm4
 * take a fan to Fixed PWM with the EC mode subcommands 0x20/0x30/0x40/0x50 and set its duty
 * with 0x21/0x31/0x41/0x51.  Policy such as a speed floor or a temperature limit lives in
 * userspace; README has the rules.
 *
 * Every board is DMI-gated through ms_ec_dmi[].  force=1 skips the gate and
 * uses the MS-A1 layout.  On other hardware that pokes unknown ports.
 */

#define pr_fmt(fmt) KBUILD_MODNAME ": " fmt

#include <linux/acpi.h>
#include <linux/debugfs.h>
#include <linux/delay.h>
#include <linux/dmi.h>
#include <linux/err.h>
#include <linux/hwmon.h>
#include <linux/init.h>
#include <linux/io.h>
#include <linux/jiffies.h>
#include <linux/ioport.h>
#include <linux/kernel.h>
#include <linux/module.h>
#include <linux/mutex.h>
#include <linux/platform_device.h>
#include <linux/pm.h>
#include <linux/seq_file.h>
#include <linux/types.h>
#include <linux/workqueue.h>

#if !defined(CONFIG_X86)
#error "ms_ec requires x86 port I/O"
#endif

/* ---- vendor command channel ---------------------------------------- */

#define MS_EC_CMD_PORT		0x6C
#define MS_EC_DATA_PORT		0x68
#define MS_EC_OBF		BIT(0)
#define MS_EC_IBF		BIT(1)
#define MS_EC_CMD_TEMP		0xDD
#define MS_EC_CMD_FAN		0xD5
#define MS_EC_TEMP_CPU		0x20
#define MS_EC_TEMP_BOARD	0x21
#define MS_EC_TIMEOUT_US	100000	/* per IBF/OBF wait in normal reads */
#define MS_EC_POLL_US		10
#define MS_EC_FANS		3

/* Fan control: pwm1 CPU, pwm2 SYS Fan 1, pwm3 SYS Fan 2, pwm4 PCIE. */
#define MS_EC_PWMS		4
#define MS_EC_DUTY_FULL		200	/* EC duty scale is 0-200, hwmon pwm is 0-255 */
#define MS_EC_MODE_FIXED	2	/* EC fan mode: 0 firmware Auto, 1 Manual Curve, 2 Fixed PWM */
#define MS_EC_TICK_MS		1000
#define MS_EC_RETRY_S		10	/* a pending restore is retried this often */
#define MS_EC_VERIFY_STEP_MS	100

static const u8 ms_ec_fan_lo[MS_EC_FANS] = { 0x18, 0x16, 0x14 };

/* ---- MS-02 Ultra extras --------------------------------------------- */

#define MS_EC_SIO_IDX		0x4E
#define MS_EC_SIO_DAT		0x4F
#define MS_EC_ECRAM_BOARD2	0x13	/* ACPI EC RAM byte, read with ec_read() */

/* ---- boards --------------------------------------------------------- */

struct ms_ec_board {
	const char *name;
	const char *fan_label[MS_EC_FANS];
	bool ultra;		/* EC RAM 0x13 temperature and the XRAM window */
};

static const struct ms_ec_board ms_ec_ms_a1 = {
	.name = "MS-A1",
	.fan_label = { "Fan 1", "Fan 2", "Fan 3" },
};

/* Fan map checked against the BIOS Hardware Monitor (BIOS 1.04, EC 0.19). */
static const struct ms_ec_board ms_ec_ms02_ultra = {
	.name = "MS-02 Ultra",
	.fan_label = { "CPU Fan", "SYS Fan 1", "SYS Fan 2" },
	.ultra = true,
};

static const struct dmi_system_id ms_ec_dmi[] = {
	{
		.ident = "Minisforum MS-A1",
		.matches = {
			DMI_MATCH(DMI_SYS_VENDOR, "Micro Computer (HK) Tech Limited"),
			DMI_MATCH(DMI_PRODUCT_NAME, "MS-A1"),
		},
		.driver_data = (void *)&ms_ec_ms_a1,
	},
	{
		.ident = "Minisforum MS-02 Ultra",
		.matches = {
			DMI_MATCH(DMI_SYS_VENDOR, "Micro Computer (HK) Tech Limited"),
			DMI_MATCH(DMI_PRODUCT_NAME, "MS-02-Ultra"),
		},
		.driver_data = (void *)&ms_ec_ms02_ultra,
	},
	{ }
};
MODULE_DEVICE_TABLE(dmi, ms_ec_dmi);

/* ---- parameters ----------------------------------------------------- */

static bool force;
module_param(force, bool, 0444);
MODULE_PARM_DESC(force, "Load without a DMI match, using the MS-A1 layout (pokes ports 0x6C/0x68 on unknown hardware)");

static bool big_endian;
module_param(big_endian, bool, 0644);
MODULE_PARM_DESC(big_endian, "Fan rpm byte order: 0 little-endian (default), 1 big-endian");

static bool debug;
module_param(debug, bool, 0644);
MODULE_PARM_DESC(debug, "Log every EC transaction");

static ushort xram_base = 0x1900;
module_param(xram_base, ushort, 0644);
MODULE_PARM_DESC(xram_base, "MS-02 Ultra: start of the 256-byte XRAM window in debugfs xram (default 0x1900, the ADC block)");

static bool allow_write;	/* runtime; its setter is below, once ms_ec_release_all exists */

static int verify_ms = 3000;
module_param(verify_ms, int, 0644);
MODULE_PARM_DESC(verify_ms, "Milliseconds, 500-10000 (default 3000), a SYS/PCIE duty register gets to follow a write; clamped to range");

static int watchdog_s = 30;
module_param(watchdog_s, int, 0644);
MODULE_PARM_DESC(watchdog_s, "Seconds, 5-300 (default 30), without a pwm write after which a MANUAL fan returns to the firmware; clamped to range");

static int release_mode[MS_EC_PWMS] = { 0, 0, 0, 0 };
module_param_array(release_mode, int, NULL, 0644);
MODULE_PARM_DESC(release_mode, "MS-02 Ultra: EC mode written when pwm1-pwm4 return to the firmware: 0 Auto (default), 1 Manual Curve, 2 Fixed PWM; other values read as 0");

/* ---- state ---------------------------------------------------------- */

struct ms_ec_chan {
	bool manual;			/* false: FIRMWARE, true: MANUAL */
	bool pending;			/* MANUAL and a restore is owed: the last restore write failed */
	unsigned long retry_at;		/* jiffies: the watchdog retries a pending restore from here on */
	u8 orig;			/* the live duty at takeover: restored on release when release_mode is 2 */
	unsigned long last_write;	/* jiffies of the last successful write or MANUAL entry */
};

struct ms_ec {
	struct device *dev;
	struct device *hwmon;
	const struct ms_ec_board *board;
	struct mutex lock;	/* serialises every EC transaction */
	struct mutex fan_lock;	/* chan[] and down; taken before lock, never the other way */
	struct ms_ec_chan chan[MS_EC_PWMS];
	struct delayed_work watchdog;
	bool down;		/* shut down: no further fan writes */
	struct dentry *debugfs;
};

static const struct ms_ec_board *ms_ec_board_found;
static struct platform_device *ms_ec_pdev;
static DEFINE_MUTEX(ms_ec_plock);	/* ms_ec_pdev and its drvdata, against the allow_write setter */

/* ---- vendor channel I/O --------------------------------------------- */

static int ms_ec_wait(u8 mask, u8 want, unsigned int timeout_us)
{
	unsigned int i;

	for (i = 0; i < timeout_us / MS_EC_POLL_US; i++) {
		if ((inb(MS_EC_CMD_PORT) & mask) == want)
			return 0;
		udelay(MS_EC_POLL_US);
	}
	return -ETIMEDOUT;
}

/* One command/offset/byte transaction.  Caller holds ec->lock. */
static int __ms_ec_cmd(struct ms_ec *ec, u8 cmd, u8 off, u8 *val, unsigned int timeout_us)
{
	int ret;

	lockdep_assert_held(&ec->lock);

	if (inb(MS_EC_CMD_PORT) & MS_EC_OBF)	/* drop a stale byte from a timed-out read */
		inb(MS_EC_DATA_PORT);

	ret = ms_ec_wait(MS_EC_IBF, 0, timeout_us);
	if (ret)
		return ret;
	outb(cmd, MS_EC_CMD_PORT);
	ret = ms_ec_wait(MS_EC_IBF, 0, timeout_us);
	if (ret)
		return ret;
	outb(off, MS_EC_DATA_PORT);
	ret = ms_ec_wait(MS_EC_OBF, MS_EC_OBF, timeout_us);
	if (ret)
		return ret;
	*val = inb(MS_EC_DATA_PORT);

	if (debug)
		dev_info(ec->dev, "cmd %02x off %02x -> %02x\n", cmd, off, *val);
	return 0;
}

static int ms_ec_temp(struct ms_ec *ec, u8 off, long *mc)
{
	u8 v;
	int ret;

	mutex_lock(&ec->lock);
	ret = __ms_ec_cmd(ec, MS_EC_CMD_TEMP, off, &v, MS_EC_TIMEOUT_US);
	mutex_unlock(&ec->lock);
	if (!ret)
		*mc = (long)(s8)v * 1000;
	return ret;
}

static int ms_ec_fan(struct ms_ec *ec, int ch, long *rpm)
{
	bool be = READ_ONCE(big_endian);
	u8 lo, hi;
	int ret;

	mutex_lock(&ec->lock);	/* both bytes under one lock so they belong together */
	ret = __ms_ec_cmd(ec, MS_EC_CMD_FAN, ms_ec_fan_lo[ch], &lo, MS_EC_TIMEOUT_US);
	if (!ret)
		ret = __ms_ec_cmd(ec, MS_EC_CMD_FAN, ms_ec_fan_lo[ch] + 1, &hi, MS_EC_TIMEOUT_US);
	mutex_unlock(&ec->lock);
	if (!ret)
		*rpm = be ? (lo << 8 | hi) : (hi << 8 | lo);
	return ret;
}

/* ---- MS-02 Ultra extras ---------------------------------------------- */

static int ms_ec_board2(long *mc)
{
	u8 v;
	int ret = ec_read(MS_EC_ECRAM_BOARD2, &v);

	if (!ret)
		*mc = (long)v * 1000;
	return ret;
}

static void ms_ec_sio_w(u8 reg, u8 val)
{
	outb(reg, MS_EC_SIO_IDX);
	outb(val, MS_EC_SIO_DAT);
}

static u8 ms_ec_sio_r(u8 reg)
{
	outb(reg, MS_EC_SIO_IDX);
	return inb(MS_EC_SIO_DAT);
}

static u8 ms_ec_i2ec_r(u16 addr)
{
	ms_ec_sio_w(0x2E, 0x10);	/* depth-2 I2EC address low */
	ms_ec_sio_w(0x2F, addr & 0xFF);
	ms_ec_sio_w(0x2E, 0x11);	/* address high */
	ms_ec_sio_w(0x2F, addr >> 8);
	ms_ec_sio_w(0x2E, 0x12);	/* data */
	return ms_ec_sio_r(0x2F);
}

/* Reads 256 XRAM bytes from base into buf and reports the SIO chip ID. */
static int ms_ec_xram(struct ms_ec *ec, u16 base, u8 *buf, u16 *chip)
{
	int i;

	if (!request_muxed_region(MS_EC_SIO_IDX, 2, KBUILD_MODNAME))
		return -EBUSY;
	mutex_lock(&ec->lock);
	outb(0x87, MS_EC_SIO_IDX);	/* enter Super I/O config mode */
	outb(0x87, MS_EC_SIO_IDX);
	*chip = ms_ec_sio_r(0x20) << 8 | ms_ec_sio_r(0x21);
	if ((*chip >> 8) == 0x55)
		for (i = 0; i < 256; i++)
			buf[i] = ms_ec_i2ec_r(base + i);
	outb(0xAA, MS_EC_SIO_IDX);	/* leave config mode */
	mutex_unlock(&ec->lock);
	release_region(MS_EC_SIO_IDX, 2);
	return (*chip >> 8) == 0x55 ? 0 : -ENODEV;
}

/* Reads n XRAM bytes, one I2EC read each; only the SIO index/address registers are written. */
static int ms_ec_xram_rd(struct ms_ec *ec, const u16 *addr, u8 *val, int n)
{
	int i, ret = 0;

	if (!request_muxed_region(MS_EC_SIO_IDX, 2, KBUILD_MODNAME))
		return -EBUSY;
	mutex_lock(&ec->lock);
	outb(0x87, MS_EC_SIO_IDX);
	outb(0x87, MS_EC_SIO_IDX);
	if ((ms_ec_sio_r(0x20) << 8 | ms_ec_sio_r(0x21)) >> 8 != 0x55)
		ret = -ENODEV;
	else
		for (i = 0; i < n; i++)
			val[i] = ms_ec_i2ec_r(addr[i]);
	outb(0xAA, MS_EC_SIO_IDX);
	mutex_unlock(&ec->lock);
	release_region(MS_EC_SIO_IDX, 2);
	return ret;
}

/* ---- MS-02 Ultra fan control ------------------------------------------ */

/* Per channel: the EC fan mode subcommand, the fixed duty subcommand, and the live duty register (XRAM, read only). */
static const u8 ms_ec_mode_sub[MS_EC_PWMS] = { 0x20, 0x30, 0x40, 0x50 };
static const u8 ms_ec_fan_sub[MS_EC_PWMS] = { 0x21, 0x31, 0x41, 0x51 };
static const u16 ms_ec_duty_reg[MS_EC_PWMS] = { 0x1803, 0x1804, 0x1805, 0x1806 };

static u8 ms_ec_to_ec(int pwm) { return clamp(DIV_ROUND_CLOSEST(pwm * MS_EC_DUTY_FULL, 255), 0, MS_EC_DUTY_FULL); }
static long ms_ec_to_hw(int duty) { return clamp(DIV_ROUND_CLOSEST(duty * 255, MS_EC_DUTY_FULL), 0, 255); }

/* The mode a release writes: release_mode for the channel when it is 0, 1 or 2, else 0. */
static u8 ms_ec_release_mode(int ch)
{
	int m = READ_ONCE(release_mode[ch]);

	return m == 0 || m == 1 || m == MS_EC_MODE_FIXED ? m : 0;
}

/* Caller holds ec->lock.  Sends 0xD5, sub, value, each after IBF clears. */
static int ms_ec_pmc2_set(u8 sub, u8 value)
{
	const u8 seq[3] = { MS_EC_CMD_FAN, sub, value };
	int i, ret;

	if (inb(MS_EC_CMD_PORT) & MS_EC_OBF)	/* drop a stale byte, as __ms_ec_cmd does */
		inb(MS_EC_DATA_PORT);
	for (i = 0; i < 3; i++) {
		ret = ms_ec_wait(MS_EC_IBF, 0, MS_EC_TIMEOUT_US);
		if (ret)
			return ret;
		outb(seq[i], i ? MS_EC_DATA_PORT : MS_EC_CMD_PORT);
	}
	return ms_ec_wait(MS_EC_IBF, 0, MS_EC_TIMEOUT_US);
}

/* The only EC write path.  Writes one value to sub, at most max.  restore (ms_ec_release only) writes
 * even while allow_write is being turned off. */
static int ms_ec_put(struct ms_ec *ec, u8 sub, u8 value, u8 max, bool restore)
{
	int ret;

	if (!restore && !READ_ONCE(allow_write))
		return -EPERM;
	if (value > max)
		return -EINVAL;
	mutex_lock(&ec->lock);
	ret = ms_ec_pmc2_set(sub, value);
	mutex_unlock(&ec->lock);
	return ret;
}

/* Caller holds fan_lock, not ec->lock.  Confirms the live duty reads v within verify_ms: -EIO if not. */
static int ms_ec_verify(struct ms_ec *ec, int ch, u8 v)
{
	u8 d;
	int t, limit = clamp(READ_ONCE(verify_ms), 500, 10000);

	for (t = 0; ; t += MS_EC_VERIFY_STEP_MS) {
		if (!ms_ec_xram_rd(ec, &ms_ec_duty_reg[ch], &d, 1) && d == v)
			return 0;
		if (t >= limit)
			return -EIO;
		msleep(MS_EC_VERIFY_STEP_MS);
	}
}

/* Caller holds fan_lock.  Back to the firmware: the mode release_mode names, after orig when that is Fixed PWM.
 * If a write fails the channel stays MANUAL and pending, orig untouched, and the watchdog retries every second. */
static int ms_ec_release(struct ms_ec *ec, int ch)
{
	struct ms_ec_chan *c = &ec->chan[ch];
	u8 m = ms_ec_release_mode(ch);
	int ret = 0;

	if (!c->manual)
		return 0;
	if (m == MS_EC_MODE_FIXED)
		ret = ms_ec_put(ec, ms_ec_fan_sub[ch], c->orig, MS_EC_DUTY_FULL, true);
	if (!ret)
		ret = ms_ec_put(ec, ms_ec_mode_sub[ch], m, MS_EC_MODE_FIXED, true);
	if (ret) {
		if (!c->pending)	/* one warning per entry into pending, not one per retry */
			dev_warn(ec->dev, "pwm%d: restoring the firmware value failed (%d), retrying every %d s\n",
				 ch + 1, ret, MS_EC_RETRY_S);
		c->pending = true;
		c->retry_at = jiffies + MS_EC_RETRY_S * HZ;	/* a dead EC holds ec->lock for seconds per try */
		queue_delayed_work(system_dfl_wq, &ec->watchdog, msecs_to_jiffies(MS_EC_TICK_MS));
		return ret;
	}
	if (c->pending)
		dev_info(ec->dev, "pwm%d: the firmware value is restored\n", ch + 1);
	c->manual = false;
	c->pending = false;
	return 0;
}

static void ms_ec_release_all(struct ms_ec *ec)
{
	int i;

	for (i = 0; i < MS_EC_PWMS; i++)
		ms_ec_release(ec, i);
}

/* Caller holds fan_lock, channel MANUAL.  Writes the fixed duty v and confirms it; on failure back to the firmware. */
static int ms_ec_drive(struct ms_ec *ec, int ch, u8 v)
{
	int ret = ms_ec_put(ec, ms_ec_fan_sub[ch], v, MS_EC_DUTY_FULL, false);

	if (!ret)
		ret = ms_ec_verify(ec, ch, v);
	if (ret) {
		ms_ec_release(ec, ch);
		dev_warn(ec->dev, "pwm%d: fan did not follow the fixed duty; back to firmware\n", ch + 1);
		return ret;
	}
	ec->chan[ch].last_write = jiffies;
	return 0;
}

/* Caller holds fan_lock.  FIRMWARE -> MANUAL: the fixed duty at full, then Fixed PWM mode, confirmed; or stay FIRMWARE. */
static int ms_ec_manual(struct ms_ec *ec, int ch)
{
	struct ms_ec_chan *c = &ec->chan[ch];
	int ret;

	c->pending = false;
	ret = ms_ec_xram_rd(ec, &ms_ec_duty_reg[ch], &c->orig, 1);
	if (!ret && c->orig > MS_EC_DUTY_FULL)
		ret = -EIO;
	if (ret)
		return ret;
	c->manual = true;	/* so a failed write is undone through ms_ec_release */
	ret = ms_ec_put(ec, ms_ec_fan_sub[ch], MS_EC_DUTY_FULL, MS_EC_DUTY_FULL, false);
	if (!ret)
		ret = ms_ec_put(ec, ms_ec_mode_sub[ch], MS_EC_MODE_FIXED, MS_EC_MODE_FIXED, false);
	if (!ret)
		ret = ms_ec_verify(ec, ch, MS_EC_DUTY_FULL);
	if (ret) {
		ms_ec_release(ec, ch);
		dev_warn(ec->dev, "pwm%d: fan did not follow the fixed duty; back to firmware\n", ch + 1);
		return ret;
	}
	c->last_write = jiffies;
	queue_delayed_work(system_dfl_wq, &ec->watchdog, msecs_to_jiffies(MS_EC_TICK_MS));
	return 0;
}

/* Every second while a channel is MANUAL: one with a restore owed, or no write for watchdog_s seconds, goes back to the firmware. */
static void ms_ec_watchdog_fn(struct work_struct *work)
{
	struct ms_ec *ec = container_of(to_delayed_work(work), struct ms_ec, watchdog);
	int wd = clamp(READ_ONCE(watchdog_s), 5, 300), i;
	bool any = false;

	mutex_lock(&ec->fan_lock);
	for (i = 0; i < MS_EC_PWMS; i++) {	/* a dead curve daemon must not leave a fan low */
		if (ec->chan[i].manual && (ec->chan[i].pending ? time_after_eq(jiffies, ec->chan[i].retry_at) :
						  time_after(jiffies, ec->chan[i].last_write + wd * HZ))) {
			if (!ec->chan[i].pending)
				dev_warn(ec->dev, "pwm%d: no write for %d s, back to firmware\n", i + 1, wd);
			ms_ec_release(ec, i);
		}
		any |= ec->chan[i].manual;
	}
	if (any)
		queue_delayed_work(system_dfl_wq, &ec->watchdog, msecs_to_jiffies(MS_EC_TICK_MS));
	mutex_unlock(&ec->fan_lock);
}

/* Restore-all for remove, shutdown (down) and suspend: no channel is MANUAL afterwards.  A restore that
 * keeps failing is tried three times, then given up with an error; a failed release re-queues the watchdog,
 * so it is cancelled again once nothing is MANUAL. */
static void ms_ec_restore_all(struct ms_ec *ec, bool down)
{
	int i, t;

	cancel_delayed_work_sync(&ec->watchdog);
	mutex_lock(&ec->fan_lock);
	ec->down |= down;
	for (i = 0; i < MS_EC_PWMS; i++) {
		for (t = 0; ec->chan[i].manual; t++) {
			if (!ms_ec_release(ec, i))
				break;
			if (t == 2) {
				ec->chan[i].manual = false;
				ec->chan[i].pending = false;
				dev_err(ec->dev, "pwm%d: left at its manual value, the firmware restore failed\n", i + 1);
				break;
			}
			msleep(100);
		}
	}
	mutex_unlock(&ec->fan_lock);
	cancel_delayed_work_sync(&ec->watchdog);
}

/* Turning allow_write off first hands every MANUAL channel back to the firmware, under fan_lock. */
static int ms_ec_allow_write_set(const char *val, const struct kernel_param *kp)
{
	struct ms_ec *ec = NULL;
	bool on;
	int ret = kstrtobool(val, &on);

	if (ret)
		return ret;
	mutex_lock(&ms_ec_plock);
	if (!IS_ERR_OR_NULL(ms_ec_pdev))
		ec = dev_get_drvdata(&ms_ec_pdev->dev);
	if (ec)
		mutex_lock(&ec->fan_lock);
	if (!on && ec)
		ms_ec_release_all(ec);
	WRITE_ONCE(allow_write, on);
	if (ec)
		mutex_unlock(&ec->fan_lock);
	mutex_unlock(&ms_ec_plock);
	return 0;
}

static const struct kernel_param_ops ms_ec_allow_write_ops = { .set = ms_ec_allow_write_set, .get = param_get_bool };
module_param_cb(allow_write, &ms_ec_allow_write_ops, &allow_write, 0644);
MODULE_PARM_DESC(allow_write, "MS-02 Ultra: allow pwm1-pwm4 and pwm1_enable-pwm4_enable writes (default 0); setting 0 returns every fan to the firmware first");

/* ---- hwmon ---------------------------------------------------------- */

static const char * const ms_ec_temp_label[] = { "CPU", "Board", "Board 2" };

static umode_t ms_ec_visible(const void *data, enum hwmon_sensor_types type, u32 attr, int ch)
{
	const struct ms_ec *ec = data;

	if (type == hwmon_pwm) {
		if (!ec->board->ultra)
			return 0;
		return 0644;	/* always writable; a write with allow_write 0 returns -EPERM */
	}
	if (type == hwmon_temp && ch == 2 && !ec->board->ultra)
		return 0;
	return 0444;
}

static int ms_ec_pwm_read(struct ms_ec *ec, u32 attr, int ch, long *val)
{
	u8 duty;
	int ret;

	if (attr == hwmon_pwm_enable) {
		mutex_lock(&ec->fan_lock);
		*val = ec->chan[ch].manual ? 1 : 2;
		mutex_unlock(&ec->fan_lock);
		return 0;
	}
	ret = ms_ec_xram_rd(ec, &ms_ec_duty_reg[ch], &duty, 1);
	if (!ret)
		*val = ms_ec_to_hw(duty);
	return ret;
}

/* Caller holds fan_lock.  pwmN_enable: 1 MANUAL, 2 FIRMWARE. */
static int ms_ec_enable_write(struct ms_ec *ec, int ch, long val)
{
	if (val != 1 && val != 2)
		return -EINVAL;
	if (val == 1 && ec->chan[ch].pending)	/* a restore is owed: no new takeover over it */
		return -EBUSY;
	if ((val == 1) == ec->chan[ch].manual)
		return 0;
	return val == 1 ? ms_ec_manual(ec, ch) : ms_ec_release(ec, ch);
}

/* Caller holds fan_lock.  pwmN: a duty in MANUAL; any floor is userspace policy. */
static int ms_ec_pwm_write(struct ms_ec *ec, int ch, long val)
{
	if (!ec->chan[ch].manual || ec->chan[ch].pending)
		return -EBUSY;
	if (val < 0 || val > 255)
		return -EINVAL;
	return ms_ec_drive(ec, ch, ms_ec_to_ec(val));
}

static int ms_ec_write(struct device *dev, enum hwmon_sensor_types type, u32 attr, int ch, long val)
{
	struct ms_ec *ec = dev_get_drvdata(dev);
	int ret;

	if (type != hwmon_pwm || (attr != hwmon_pwm_input && attr != hwmon_pwm_enable))
		return -EOPNOTSUPP;
	mutex_lock(&ec->fan_lock);
	if (!READ_ONCE(allow_write))
		ret = -EPERM;
	else if (ec->down)
		ret = -ENODEV;
	else if (attr == hwmon_pwm_enable)
		ret = ms_ec_enable_write(ec, ch, val);
	else
		ret = ms_ec_pwm_write(ec, ch, val);
	mutex_unlock(&ec->fan_lock);
	return ret;
}

static int ms_ec_read(struct device *dev, enum hwmon_sensor_types type, u32 attr, int ch, long *val)
{
	struct ms_ec *ec = dev_get_drvdata(dev);

	if (type == hwmon_fan)
		return ms_ec_fan(ec, ch, val);
	if (type == hwmon_pwm)
		return ms_ec_pwm_read(ec, attr, ch, val);
	if (type != hwmon_temp)
		return -EOPNOTSUPP;
	if (ch == 0)
		return ms_ec_temp(ec, MS_EC_TEMP_CPU, val);
	if (ch == 1)
		return ms_ec_temp(ec, MS_EC_TEMP_BOARD, val);
	return ms_ec_board2(val);
}

static int ms_ec_read_string(struct device *dev, enum hwmon_sensor_types type, u32 attr, int ch,
			     const char **str)
{
	struct ms_ec *ec = dev_get_drvdata(dev);

	*str = type == hwmon_fan ? ec->board->fan_label[ch] : ms_ec_temp_label[ch];
	return 0;
}

static const struct hwmon_ops ms_ec_hwmon_ops = {
	.is_visible = ms_ec_visible,
	.read = ms_ec_read,
	.read_string = ms_ec_read_string,
	.write = ms_ec_write,
};

static const struct hwmon_channel_info * const ms_ec_hwmon_info[] = {
	HWMON_CHANNEL_INFO(temp,
			   HWMON_T_INPUT | HWMON_T_LABEL,
			   HWMON_T_INPUT | HWMON_T_LABEL,
			   HWMON_T_INPUT | HWMON_T_LABEL),
	HWMON_CHANNEL_INFO(fan,
			   HWMON_F_INPUT | HWMON_F_LABEL,
			   HWMON_F_INPUT | HWMON_F_LABEL,
			   HWMON_F_INPUT | HWMON_F_LABEL),
	HWMON_CHANNEL_INFO(pwm,	/* MS-02 Ultra only: ms_ec_visible hides it elsewhere */
			   HWMON_PWM_INPUT | HWMON_PWM_ENABLE,
			   HWMON_PWM_INPUT | HWMON_PWM_ENABLE,
			   HWMON_PWM_INPUT | HWMON_PWM_ENABLE,
			   HWMON_PWM_INPUT | HWMON_PWM_ENABLE),
	NULL
};

static const struct hwmon_chip_info ms_ec_chip = {
	.ops = &ms_ec_hwmon_ops,
	.info = ms_ec_hwmon_info,
};

/* ---- debugfs ---------------------------------------------------------- */

static int ms_ec_xram_show(struct seq_file *s, void *unused)
{
	struct ms_ec *ec = s->private;
	u16 base = READ_ONCE(xram_base) & 0xFFF0, chip = 0;
	u8 buf[256];
	int i, ret = ms_ec_xram(ec, base, buf, &chip);

	if (ret == -EBUSY)
		return ret;
	seq_printf(s, "SIO chip ID 0x%04X\n", chip);
	if (ret) {
		seq_puts(s, "not an ITE IT55xx EC, XRAM not read\n");
		return 0;
	}
	seq_printf(s, "XRAM 0x%04X-0x%04X\n", base, base + 0xFF);
	for (i = 0; i < 256; i += 16)
		seq_printf(s, "%04X: %*ph\n", base + i, 16, &buf[i]);
	return 0;
}
DEFINE_SHOW_ATTRIBUTE(ms_ec_xram);

static void ms_ec_debugfs(struct ms_ec *ec)
{
	ec->debugfs = debugfs_create_dir(KBUILD_MODNAME, NULL);
	if (ec->board->ultra)
		debugfs_create_file("xram", 0400, ec->debugfs, ec, &ms_ec_xram_fops);
}

/* ---- platform driver ---------------------------------------------------- */

static int ms_ec_probe(struct platform_device *pdev)
{
	struct device *dev = &pdev->dev;
	struct ms_ec *ec;
	long t;
	int ret;

	ec = devm_kzalloc(dev, sizeof(*ec), GFP_KERNEL);
	if (!ec)
		return -ENOMEM;
	ec->dev = dev;
	ec->board = ms_ec_board_found;
	mutex_init(&ec->lock);
	mutex_init(&ec->fan_lock);
	INIT_DELAYED_WORK(&ec->watchdog, ms_ec_watchdog_fn);	/* every channel starts FIRMWARE */
	dev_set_drvdata(dev, ec);

	/* Refuse to register unless the EC answers with a sane CPU temperature. */
	ret = ms_ec_temp(ec, MS_EC_TEMP_CPU, &t);
	if (ret)
		return dev_err_probe(dev, ret, "EC did not answer\n");
	if (t < -20000 || t > 125000)
		return dev_err_probe(dev, -EIO, "implausible CPU temperature %ld mC\n", t);

	/* Not devm: remove unregisters it first, so no write can start a channel after the restore. */
	ec->hwmon = hwmon_device_register_with_info(dev, KBUILD_MODNAME, ec, &ms_ec_chip, NULL);
	if (IS_ERR(ec->hwmon))
		return PTR_ERR(ec->hwmon);

	ms_ec_debugfs(ec);
	dev_info(dev, "%s EC ready, CPU %ld C\n", ec->board->name, t / 1000);
	return 0;
}

static void ms_ec_remove(struct platform_device *pdev)
{
	struct ms_ec *ec = dev_get_drvdata(&pdev->dev);

	mutex_lock(&ms_ec_plock);	/* the allow_write setter must not reach ec from here on */
	dev_set_drvdata(&pdev->dev, NULL);
	mutex_unlock(&ms_ec_plock);
	hwmon_device_unregister(ec->hwmon);	/* waits for sysfs writes in flight */
	ms_ec_restore_all(ec, true);
	debugfs_remove_recursive(ec->debugfs);
}

static void ms_ec_shutdown(struct platform_device *pdev)
{
	ms_ec_restore_all(dev_get_drvdata(&pdev->dev), true);
}

static int ms_ec_suspend(struct device *dev)
{
	ms_ec_restore_all(dev_get_drvdata(dev), false);	/* resume does nothing: channels stay FIRMWARE */
	return 0;
}

static DEFINE_SIMPLE_DEV_PM_OPS(ms_ec_pm, ms_ec_suspend, NULL);

static struct platform_driver ms_ec_driver = {
	.probe = ms_ec_probe,
	.remove = ms_ec_remove,
	.shutdown = ms_ec_shutdown,
	.driver = { .name = KBUILD_MODNAME, .pm = pm_sleep_ptr(&ms_ec_pm) },
};

static int __init ms_ec_init(void)
{
	const struct dmi_system_id *id = dmi_first_match(ms_ec_dmi);
	int ret;

	if (id) {
		ms_ec_board_found = id->driver_data;
	} else if (force) {
		ms_ec_board_found = &ms_ec_ms_a1;
		pr_warn("force=1: no supported board found, using the MS-A1 layout\n");
	} else {
		pr_info("not a supported Minisforum board\n");
		return -ENODEV;
	}

	ret = platform_driver_register(&ms_ec_driver);
	if (ret)
		return ret;
	ms_ec_pdev = platform_device_register_simple(KBUILD_MODNAME, -1, NULL, 0);
	if (IS_ERR(ms_ec_pdev)) {
		platform_driver_unregister(&ms_ec_driver);
		return PTR_ERR(ms_ec_pdev);
	}
	return 0;
}

static void __exit ms_ec_exit(void)
{
	struct platform_device *pdev;

	mutex_lock(&ms_ec_plock);
	pdev = ms_ec_pdev;
	ms_ec_pdev = NULL;
	mutex_unlock(&ms_ec_plock);
	platform_device_unregister(pdev);
	platform_driver_unregister(&ms_ec_driver);
}

module_init(ms_ec_init);
module_exit(ms_ec_exit);

MODULE_AUTHOR("Shell M. Shrader (synman)");
MODULE_AUTHOR("germinii (msa1_ec, the original MS-A1 driver)");
MODULE_DESCRIPTION("Minisforum MS-02 Ultra / MS-A1 embedded controller hwmon driver");
MODULE_LICENSE("GPL");
MODULE_VERSION("1.2.0");
