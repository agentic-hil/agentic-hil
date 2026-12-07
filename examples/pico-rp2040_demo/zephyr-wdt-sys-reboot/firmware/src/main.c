/*
 * HQ #741: does the RP2040 watchdog still reset the chip after sys_reboot()?
 * Target rpi_pico. The same source builds on the main tree and on the PR tree of #128135.
 *
 * The campaign runs by itself. Its state lives in .noinit, which survives sys_reboot() and
 * a watchdog reset, so every boot continues the campaign. Records on the UART console:
 *
 *   B  banner of every boot: variant code, the reset causes and watchdog registers that boot
 *      read; CTRL is read a second time 100 ms after the first read
 *   S  campaign start
 *   A  run k is armed: the watchdog counts 3000 ms with a SoC reset, then sys_reboot()
 *   D  result of wdt_disable() in the boot after the reboot (CONFIG_HQ741_DISABLE_IN_NEW_BOOT)
 *   O  the observation of run k ended without a reset
 *   E  run k is closed with its outcome and its run word (bit map: FLAG_NAMES in evaluate.py)
 *   Z  campaign done; the watchdog is stopped and the device idles
 *
 * The boot after the reboot of run k observes it: it reads CTRL.ENABLE, optionally calls
 * wdt_disable(), reads CTRL.TIME, reads it again 100 ms later, and then waits until 8 s
 * have passed. A reset inside that wait ends the boot, and the boot after it closes run k
 * as observed_reset.
 *
 * Variant code (evaluate.py VARIANTS): bit 0 is the PR tree (CONFIG_HAS_WDT_DISABLE_AT_BOOT),
 * bit 1 is CONFIG_WDT_DISABLE_AT_BOOT=y, bit 2 is CONFIG_HQ741_DISABLE_IN_NEW_BOOT=y.
 */

#include <zephyr/kernel.h>
#include <zephyr/device.h>
#include <zephyr/devicetree.h>
#include <zephyr/drivers/hwinfo.h>
#include <zephyr/drivers/watchdog.h>
#include <zephyr/sys/printk.h>
#include <zephyr/sys/reboot.h>
#include <zephyr/sys/util.h>
#include <zephyr/toolchain.h>

#include <hardware/regs/vreg_and_chip_reset.h>
#include <hardware/regs/watchdog.h>
#include <hardware/structs/vreg_and_chip_reset.h>
#include <hardware/structs/watchdog.h>

#include <stdbool.h>
#include <stdint.h>

#if !DT_HAS_COMPAT_STATUS_OKAY(raspberrypi_pico_watchdog)
#error "HQ #741 needs an enabled raspberrypi,pico-watchdog node"
#endif

#define HQ741_RUNS 10U
#define HQ741_WDT_TIMEOUT_MS 3000U
/* CTRL.TIME is read at the start and again after this window, in the banner and in the
 * observing boot. */
#define HQ741_WINDOW_MS 100U
#define HQ741_OBSERVE_MS 8000U
/* Pause before each A and Z record. The bench reader discards what it received after a
 * match, so the next record must not follow the matched one within the same read. */
#define HQ741_SETTLE_MS 2000U
#define HQ741_MAGIC 0x48513734U /* "HQ74" */
#define HQ741_SALT 0x5A17C0DEU

#define HQ741_VARIANT                                                                    \
	((IS_ENABLED(CONFIG_HAS_WDT_DISABLE_AT_BOOT) ? 1U : 0U) |                         \
	 (IS_ENABLED(CONFIG_WDT_DISABLE_AT_BOOT) ? 2U : 0U) |                             \
	 (IS_ENABLED(CONFIG_HQ741_DISABLE_IN_NEW_BOOT) ? 4U : 0U))

static const struct device *const wdt = DEVICE_DT_GET_ONE(raspberrypi_pico_watchdog);

/* The symbols the bench plans read (steps 9 to 24). They stay in .noinit: the values must
 * survive every reboot of the campaign. */
__used __noinit uint32_t hq741_variant;
__used __noinit uint32_t hq741_runs_done;
__used __noinit uint32_t hq741_campaign_ok;
__used __noinit uint32_t hq741_run0;
__used __noinit uint32_t hq741_run1;
__used __noinit uint32_t hq741_run2;
__used __noinit uint32_t hq741_run3;
__used __noinit uint32_t hq741_run4;
__used __noinit uint32_t hq741_run5;
__used __noinit uint32_t hq741_run6;
__used __noinit uint32_t hq741_run7;
__used __noinit uint32_t hq741_run8;
__used __noinit uint32_t hq741_run9;
__used __noinit uint32_t hq741_time_delta_min;
__used __noinit uint32_t hq741_time_delta_max;
__used __noinit uint32_t hq741_end_ctrl;

static volatile uint32_t *const run_words[HQ741_RUNS] = {
	&hq741_run0, &hq741_run1, &hq741_run2, &hq741_run3, &hq741_run4,
	&hq741_run5, &hq741_run6, &hq741_run7, &hq741_run8, &hq741_run9,
};

enum hq741_phase {
	HQ741_PHASE_ARMED = 1,     /* sys_reboot() of run marker.run follows */
	HQ741_PHASE_OBSERVING = 2, /* the boot observing run marker.run has started */
	HQ741_PHASE_DONE = 3,
};

/* Campaign state across reboots. Valid only with the magic, the checksum and the variant. */
struct hq741_marker {
	uint32_t magic;
	uint32_t variant;
	uint32_t phase;
	uint32_t run;
	uint32_t pending; /* run word bits collected so far (bits 8 to 12 and 15) */
	uint32_t check;
};

static __noinit volatile struct hq741_marker marker;

static uint32_t marker_check(uint32_t variant, uint32_t phase, uint32_t run, uint32_t pending)
{
	return HQ741_MAGIC ^ HQ741_SALT ^ variant ^ (phase * 3U) ^ (run * 5U) ^ (pending * 7U);
}

static void marker_save(uint32_t phase, uint32_t run, uint32_t pending)
{
	marker.variant = HQ741_VARIANT;
	marker.phase = phase;
	marker.run = run;
	marker.pending = pending;
	marker.check = marker_check(HQ741_VARIANT, phase, run, pending);
	marker.magic = HQ741_MAGIC; /* last, so a torn write never looks valid */
}

static bool marker_valid(void)
{
	return marker.magic == HQ741_MAGIC &&
	       marker.check == marker_check(marker.variant, marker.phase, marker.run,
					    marker.pending);
}

/* Reset causes of this boot, in the bit map of FLAG_NAMES in evaluate.py (bits 1 to 7). */
static uint32_t read_cause(void)
{
	uint32_t hwinfo_cause = 0;
	uint32_t cause = 0;
	const uint32_t chip = vreg_and_chip_reset_hw->chip_reset;
	const uint32_t reason = watchdog_hw->reason;

	(void)hwinfo_get_reset_cause(&hwinfo_cause);
	if (hwinfo_cause & RESET_WATCHDOG) {
		cause |= BIT(1);
	}
	if (hwinfo_cause & RESET_SOFTWARE) {
		cause |= BIT(2);
	}
	if (reason & WATCHDOG_REASON_TIMER_BITS) {
		cause |= BIT(3);
	}
	if (reason & WATCHDOG_REASON_FORCE_BITS) {
		cause |= BIT(4);
	}
	if (chip & BIT(VREG_AND_CHIP_RESET_CHIP_RESET_HAD_POR_LSB)) {
		cause |= BIT(5);
	}
	if (chip & BIT(VREG_AND_CHIP_RESET_CHIP_RESET_HAD_RUN_LSB)) {
		cause |= BIT(6);
	}
	if (chip & BIT(VREG_AND_CHIP_RESET_CHIP_RESET_HAD_PSM_RESTART_LSB)) {
		cause |= BIT(7);
	}
	return cause;
}

static bool watchdog_reset_in(uint32_t cause)
{
	return (cause & (BIT(1) | BIT(3))) != 0U;
}

__attribute__((noreturn)) static void idle_forever(void)
{
	for (;;) {
		k_sleep(K_SECONDS(10));
	}
}

static void settle(void)
{
	k_msleep(HQ741_SETTLE_MS);
}

/* Stop the watchdog by its registers, so the campaign leaves nothing armed. */
static void disarm_watchdog(void)
{
	const uint32_t ctrl = watchdog_hw->ctrl;

	if (ctrl & WATCHDOG_CTRL_ENABLE_BITS) {
		watchdog_hw->ctrl = ctrl & ~WATCHDOG_CTRL_ENABLE_BITS;
	}
	hq741_end_ctrl = watchdog_hw->ctrl;
}

__attribute__((noreturn)) static void finish_campaign(void)
{
	disarm_watchdog();
	marker_save(HQ741_PHASE_DONE, marker.run, 0);
	settle();
	printk("HQ741 Z done runs=%u ok=%u\n", hq741_runs_done, hq741_campaign_ok);
	idle_forever();
}

__attribute__((noreturn)) static void fail_campaign(const char *step, int rc)
{
	hq741_campaign_ok = 0;
	printk("HQ741 F %s rc=%d\n", step, rc);
	finish_campaign();
}

static void arm_run(uint32_t run)
{
	const struct wdt_timeout_cfg timeout = {
		.window = {.min = 0U, .max = HQ741_WDT_TIMEOUT_MS},
		.callback = NULL,
		.flags = WDT_FLAG_RESET_SOC,
	};
	int rc;

	marker_save(HQ741_PHASE_ARMED, run, 0);
	settle();
	rc = wdt_install_timeout(wdt, &timeout);
	if (rc < 0) {
		fail_campaign("wdt_install_timeout", rc);
	}
	printk("HQ741 A run=%u\n", run);
	k_msleep(20); /* the record leaves the UART before the counter starts */
	rc = wdt_setup(wdt, 0U);
	if (rc != 0) {
		fail_campaign("wdt_setup", rc);
	}
	sys_reboot(SYS_REBOOT_COLD);
}

__attribute__((noreturn)) static void start_campaign(void)
{
	/* A watchdog left counting by an earlier campaign must not reset the new one. */
	disarm_watchdog();
	hq741_runs_done = 0;
	hq741_campaign_ok = 1;
	hq741_time_delta_min = 0xFFFFFFFFU;
	hq741_time_delta_max = 0;
	hq741_end_ctrl = 0;
	for (uint32_t run = 0; run < HQ741_RUNS; run++) {
		*run_words[run] = 0;
	}
	printk("HQ741 S variant=%u runs=%u\n", HQ741_VARIANT, HQ741_RUNS);
	arm_run(0);
	idle_forever();
}

static void next_run(uint32_t run)
{
	if (run + 1U < HQ741_RUNS) {
		arm_run(run + 1U);
	}
	finish_campaign();
}

static void close_run(uint32_t run, uint32_t cause, uint32_t bits)
{
	const uint32_t word = BIT(0) | cause | bits;
	const char *outcome = "no_reset";

	if (bits & BIT(13)) {
		outcome = (bits & BIT(14)) ? "watchdog_reset" : "other_reset";
	}
	*run_words[run] = word;
	hq741_runs_done = run + 1U;
	printk("HQ741 E run=%u outcome=%s word=0x%08x\n", run, outcome, word);
}

static void record_delta(uint32_t delta)
{
	if (delta < hq741_time_delta_min) {
		hq741_time_delta_min = delta;
	}
	if (delta > hq741_time_delta_max) {
		hq741_time_delta_max = delta;
	}
}

/* The boot after sys_reboot() of run marker.run: observe the run for 8 s. */
static void observe_after_reboot(uint32_t cause)
{
	const uint32_t run = marker.run;
	uint32_t pending = 0;
	uint32_t time_before;
	uint32_t time_after;
	int64_t started;
	int rc = 0;

	if (watchdog_hw->ctrl & WATCHDOG_CTRL_ENABLE_BITS) {
		pending |= BIT(8); /* ctrl_enable_first */
	}
	marker_save(HQ741_PHASE_OBSERVING, run, pending);

	if (IS_ENABLED(CONFIG_HQ741_DISABLE_IN_NEW_BOOT)) {
		rc = wdt_disable(wdt);
		pending |= BIT(11); /* disable_called */
		if (rc != 0) {
			pending |= BIT(12); /* disable_failed */
		}
		printk("HQ741 D run=%u rc=%d\n", run, rc);
	}
	if (watchdog_hw->ctrl & WATCHDOG_CTRL_ENABLE_BITS) {
		pending |= BIT(9); /* ctrl_enable_second: enabled after the optional disable */
	}
	marker_save(HQ741_PHASE_OBSERVING, run, pending);

	time_before = watchdog_hw->ctrl & WATCHDOG_CTRL_TIME_BITS;
	started = k_uptime_get();
	k_msleep(HQ741_WINDOW_MS);
	record_delta((uint32_t)(k_uptime_get() - started));
	time_after = watchdog_hw->ctrl & WATCHDOG_CTRL_TIME_BITS;
	if (time_after < time_before) {
		pending |= BIT(10); /* time_decreased: CTRL.TIME lower after the 100 ms window */
	}
	marker_save(HQ741_PHASE_OBSERVING, run, pending);

	k_msleep(HQ741_OBSERVE_MS - HQ741_WINDOW_MS);
	printk("HQ741 O run=%u\n", run);
	close_run(run, cause, pending | BIT(15));
	next_run(run);
}

/* The boot after a reset that ended the observation of run marker.run. */
static void close_after_reset(uint32_t cause)
{
	const uint32_t run = marker.run;
	uint32_t bits = marker.pending | BIT(13); /* observed_reset */

	/* REASON.TIMER stays set after the first watchdog reset of a campaign, so it alone
	 * does not tell this reset apart. The reset is the watchdog's when the watchdog was
	 * still counting in the observing boot (bit 9). */
	if (watchdog_reset_in(cause) && (marker.pending & BIT(9))) {
		bits |= BIT(14); /* observed_reset_watchdog */
	}
	close_run(run, cause, bits);
	next_run(run);
}

int main(void)
{
	const uint32_t cause = read_cause();
	const uint32_t reason = watchdog_hw->reason;
	const uint32_t chip_reset = vreg_and_chip_reset_hw->chip_reset;
	const uint32_t ctrl0 = watchdog_hw->ctrl;
	uint32_t ctrl1;

	(void)hwinfo_clear_reset_cause();
	k_msleep(HQ741_WINDOW_MS);
	ctrl1 = watchdog_hw->ctrl;
	hq741_variant = HQ741_VARIANT;
	printk("HQ741 B variant=%u cause=0x%08x reason=0x%08x chip_reset=0x%08x "
	       "ctrl0=0x%08x ctrl1=0x%08x\n",
	       HQ741_VARIANT, cause, reason, chip_reset, ctrl0, ctrl1);

	if (!device_is_ready(wdt)) {
		hq741_runs_done = 0;
		hq741_campaign_ok = 0;
		printk("HQ741 F watchdog device not ready\n");
		finish_campaign();
	}

	if (!marker_valid() || marker.variant != HQ741_VARIANT ||
	    marker.phase == HQ741_PHASE_DONE) {
		start_campaign();
	}
	if (marker.phase == HQ741_PHASE_ARMED) {
		observe_after_reboot(cause);
	}
	if (marker.phase == HQ741_PHASE_OBSERVING) {
		close_after_reset(cause);
	}
	start_campaign();
}
