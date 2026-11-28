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
#include <linux/ioport.h>
#include <linux/kernel.h>
#include <linux/module.h>
#include <linux/mutex.h>
#include <linux/platform_device.h>
#include <linux/seq_file.h>
#include <linux/types.h>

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
#define MS_EC_PROBE_US		2000	/* per wait in debugfs sweeps */
#define MS_EC_POLL_US		10
#define MS_EC_FANS		3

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

/* ---- state ---------------------------------------------------------- */

struct ms_ec {
	struct device *dev;
	const struct ms_ec_board *board;
	struct mutex lock;	/* serialises every EC transaction */
	struct dentry *debugfs;
};

static const struct ms_ec_board *ms_ec_board_found;
static struct platform_device *ms_ec_pdev;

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

/* ---- hwmon ---------------------------------------------------------- */

static const char * const ms_ec_temp_label[] = { "CPU", "Board", "Board 2" };

static umode_t ms_ec_visible(const void *data, enum hwmon_sensor_types type, u32 attr, int ch)
{
	const struct ms_ec *ec = data;

	if (type == hwmon_temp && ch == 2 && !ec->board->ultra)
		return 0;
	return 0444;
}

static int ms_ec_read(struct device *dev, enum hwmon_sensor_types type, u32 attr, int ch, long *val)
{
	struct ms_ec *ec = dev_get_drvdata(dev);

	if (type == hwmon_fan)
		return ms_ec_fan(ec, ch, val);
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
	NULL
};

static const struct hwmon_chip_info ms_ec_chip = {
	.ops = &ms_ec_hwmon_ops,
	.info = ms_ec_hwmon_info,
};

/* ---- debugfs ---------------------------------------------------------- */

/* Sweeps all 256 offsets of one vendor command (discovery aid). */
static int ms_ec_sweep(struct seq_file *s, u8 cmd)
{
	struct ms_ec *ec = s->private;
	int i, ok = 0;
	u8 v;

	seq_printf(s, "cmd 0x%02X, -- = no answer in %u us\n", cmd, MS_EC_PROBE_US);
	for (i = 0; i < 256; i++) {
		int ret;

		if (signal_pending(current))
			return -EINTR;
		mutex_lock(&ec->lock);
		ret = __ms_ec_cmd(ec, cmd, i, &v, MS_EC_PROBE_US);
		mutex_unlock(&ec->lock);
		if ((i & 15) == 0)
			seq_printf(s, "%02X:", i);
		if (ret) {
			seq_puts(s, " --");
		} else {
			seq_printf(s, " %02X", v);
			ok++;
		}
		if ((i & 15) == 15) {
			seq_putc(s, '\n');
			cond_resched();
		}
	}
	seq_printf(s, "%d of 256 offsets answered\n", ok);
	return 0;
}

static int ms_ec_dump_d5_show(struct seq_file *s, void *unused) { return ms_ec_sweep(s, MS_EC_CMD_FAN); }
DEFINE_SHOW_ATTRIBUTE(ms_ec_dump_d5);
static int ms_ec_dump_dd_show(struct seq_file *s, void *unused) { return ms_ec_sweep(s, MS_EC_CMD_TEMP); }
DEFINE_SHOW_ATTRIBUTE(ms_ec_dump_dd);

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
	debugfs_create_file("dump_d5", 0400, ec->debugfs, ec, &ms_ec_dump_d5_fops);
	debugfs_create_file("dump_dd", 0400, ec->debugfs, ec, &ms_ec_dump_dd_fops);
	if (ec->board->ultra)
		debugfs_create_file("xram", 0400, ec->debugfs, ec, &ms_ec_xram_fops);
}

/* ---- platform driver ---------------------------------------------------- */

static int ms_ec_probe(struct platform_device *pdev)
{
	struct device *dev = &pdev->dev;
	struct device *hwmon;
	struct ms_ec *ec;
	long t;
	int ret;

	ec = devm_kzalloc(dev, sizeof(*ec), GFP_KERNEL);
	if (!ec)
		return -ENOMEM;
	ec->dev = dev;
	ec->board = ms_ec_board_found;
	mutex_init(&ec->lock);
	dev_set_drvdata(dev, ec);

	/* Refuse to register unless the EC answers with a sane CPU temperature. */
	ret = ms_ec_temp(ec, MS_EC_TEMP_CPU, &t);
	if (ret)
		return dev_err_probe(dev, ret, "EC did not answer\n");
	if (t < -20000 || t > 125000)
		return dev_err_probe(dev, -EIO, "implausible CPU temperature %ld mC\n", t);

	hwmon = devm_hwmon_device_register_with_info(dev, KBUILD_MODNAME, ec, &ms_ec_chip, NULL);
	if (IS_ERR(hwmon))
		return PTR_ERR(hwmon);

	ms_ec_debugfs(ec);
	dev_info(dev, "%s EC ready, CPU %ld C\n", ec->board->name, t / 1000);
	return 0;
}

static void ms_ec_remove(struct platform_device *pdev)
{
	struct ms_ec *ec = dev_get_drvdata(&pdev->dev);

	debugfs_remove_recursive(ec->debugfs);
}

static struct platform_driver ms_ec_driver = {
	.probe = ms_ec_probe,
	.remove = ms_ec_remove,
	.driver = { .name = KBUILD_MODNAME },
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
	platform_device_unregister(ms_ec_pdev);
	platform_driver_unregister(&ms_ec_driver);
}

module_init(ms_ec_init);
module_exit(ms_ec_exit);

MODULE_AUTHOR("Shell M. Shrader (synman)");
MODULE_AUTHOR("germinii (msa1_ec, the original MS-A1 driver)");
MODULE_DESCRIPTION("Minisforum MS-02 Ultra / MS-A1 embedded controller hwmon driver");
MODULE_LICENSE("GPL");
MODULE_VERSION("1.0.0");
