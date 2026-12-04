# SPDX-License-Identifier: GPL-2.0-or-later
"""Host regressions executing the patched driver functions with deterministic stubs."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

SOURCE = os.environ.get('CE_CALIBRATION_KERNEL_SOURCE')
REFERENCE = os.environ.get('CE_CALIBRATION_REFERENCE_SOURCE')


def function(text, signature):
    start = text.index(signature)
    opening = text.index('{', start)
    depth = 1
    end = opening + 1
    while depth:
        depth += (text[end] == '{') - (text[end] == '}')
        end += 1
    return text[start:end]


WATCHDOG = r'''
#include <assert.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <limits.h>
#include <sys/types.h>
#define HZ 100UL
#define EINVAL 22
#define EBUSY 16
#define time_before(a,b) ((long)((a)-(b)) < 0)
#define container_of(p,t,m) ((t *)((char *)(p)-offsetof(t,m)))
#define to_delayed_work(p) container_of(p,struct delayed_work,work)
#define dev_warn(d,f,...) printf(f,__VA_ARGS__)
struct work_struct { int unused; };
struct delayed_work { struct work_struct work; };
struct meson_dwmac {
    struct delayed_work calibration_timeout;
    bool calibration_lease, calibration_applied, calibration_suspending;
    unsigned long calibration_expires;
    int calibration_index, calibration_accepted;
    void *dev;
};
struct platform { void *bsp_priv; };
struct stmmac_priv { struct platform *plat; };
struct net_device { struct stmmac_priv *priv; };
struct device { struct net_device *ndev; };
struct device_attribute { int unused; };
static struct meson_dwmac dw;
static struct platform plat = { &dw };
static struct stmmac_priv priv = { &plat };
static struct net_device ndev = { &priv };
static struct device device = { &ndev };
static void *system_wq;
static unsigned long jiffies, remaining;
static int restores, rearmed, depth;
static void (*lock_hook)(void);
static void rtnl_lock(void) {
    if (lock_hook) {
        void (*hook)(void) = lock_hook;
        lock_hook = NULL;
        hook();
    }
    assert(depth++ == 0);
}
static void rtnl_unlock(void) { assert(--depth == 0); }
static struct net_device *to_net_dev(struct device *d) { return d->ndev; }
static struct stmmac_priv *netdev_priv(struct net_device *d) { return d->priv; }
static int sysfs_streq(const char *a, const char *b) { return !strcmp(a,b); }
static int kstrtoint(const char *s, int base, int *value) {
    char *end;
    *value = strtol(s, &end, base);
    return *end ? -EINVAL : 0;
}
static int netif_running(struct net_device *d) { return 1; }
/* Variadic so the stub serves both the two- and three-argument driver revisions. */
static int meson_calibration_switch(struct meson_dwmac *d, int index, ...) {
    assert(depth == 1);
    d->calibration_index = index;
    d->calibration_applied = true;
    return 0;
}
static int meson_calibration_restore(struct meson_dwmac *d) {
    restores++;
    return meson_calibration_switch(d, d->calibration_accepted, 0);
}
static void mod_delayed_work(void *w, struct delayed_work *d, unsigned long delay) {
    assert(d == &dw.calibration_timeout);
    rearmed++;
    remaining = delay;
}
static void cancel_delayed_work(struct delayed_work *d) {}
'''

WATCHDOG_CASES = r'''
static void command(const char *s) {
    assert(ce_calibration_store(&device, NULL, s, strlen(s)) == (ssize_t)strlen(s));
}
static void renewal(void) { jiffies++; command("keepalive"); }
static void rebegin(void) {
    command("restore");
    command("begin");
    command("set 7");
}
int main(int argc, char **argv) {
    assert(argc == 2);
    dw.calibration_index = dw.calibration_accepted = 30;
    dw.calibration_applied = true;
    jiffies = !strcmp(argv[1], "wrap") ? ULONG_MAX - 10 * HZ : 100;
    command("begin");
    command("set 3");
    jiffies += 10 * HZ;
    rearmed = 0;
    if (!strcmp(argv[1], "rebegin")) lock_hook = rebegin;
    else if (strcmp(argv[1], "expiry")) lock_hook = renewal;
    meson_calibration_expire(&dw.calibration_timeout.work);
    if (!strcmp(argv[1], "expiry")) {
        assert(restores == 1 && !dw.calibration_lease);
        assert(dw.calibration_index == 30);
    } else {
        assert(dw.calibration_lease && remaining == 10 * HZ);
        assert(dw.calibration_index == (!strcmp(argv[1], "rebegin") ? 7 : 3));
        assert(restores == (!strcmp(argv[1], "rebegin") ? 1 : 0));
        assert(rearmed > 0);
    }
    assert(depth == 0);
    return 0;
}
'''

RESUME = r'''
#include <assert.h>
#include <stdbool.h>
#include <stdio.h>
#include <string.h>
#define CONFIG_AMLOGIC_ETH_PRIVE 1
#define MAXIO_PHY_MAE0621A_ID 0x7b744411
#define spin_lock_irqsave(lock,flags) ((void)(flags = 0))
#define spin_unlock_irqrestore(lock,flags) ((void)flags)
struct device { int unused; };
struct phy_device;
struct phy_driver { int (*config_init)(struct phy_device *); };
struct phy_device { unsigned phy_id; struct phy_driver *drv; };
struct mac_ops { void (*pmt)(void *,int); };
struct dma_ops { void (*stop_tx)(void *); void (*stop_rx)(void *); };
struct hardware { struct mac_ops *mac; struct dma_ops *dma; };
struct platform { int (*calibration_init)(void *,struct phy_device *); void *bsp_priv; };
struct net_device { bool up, attached; int irq; struct phy_device *phydev; };
struct stmmac_priv {
    struct device *device;
    struct hardware *hw;
    struct platform *plat;
    struct net_device *dev;
    struct phy_device *phydev;
    void *ioaddr;
    int lock, irq_wake, stmmac_clk, pclk, mii, napi, txtimer, eee_ctrl_timer;
    int wol_irq, lpi_irq, eee_enabled, tx_path_in_lpi_mode;
    int oldlink, speed, oldduplex;
    int cur_rx, dirty_rx, dirty_tx, cur_tx, mss;
    bool calibration_open;
};
static struct net_device ndev;
static struct stmmac_priv priv;
static struct phy_device phy;
static int disabled, irq_held = 1, doubled, mode, in_open, depth, closes, opens;
static int apply(void *unused, struct phy_device *phy) {
    return mode == 1 || (mode == 2 && in_open) ? -5 : 0;
}
static void pmt(void *h,int v) {}
static void dma_stop(void *io) {}
static void *dev_get_drvdata(struct device *d) { return &ndev; }
static struct stmmac_priv *netdev_priv(struct net_device *d) { return &priv; }
static bool netif_running(struct net_device *d) { return d->up; }
static bool device_may_wakeup(struct device *d) { return true; }
static void pinctrl_pm_select_default_state(struct device *d) {}
static void pinctrl_pm_select_sleep_state(struct device *d) {}
static void clk_enable(int c) {}
static void clk_disable(int c) {}
static void stmmac_mdio_reset(int m) {}
static void stmmac_clear_descriptors(struct stmmac_priv *p) {}
static void netdev_reset_queue(struct net_device *d) {}
static void stmmac_hw_setup(struct net_device *d,bool v) {}
static void stmmac_init_tx_coalesce(struct stmmac_priv *p) {}
static void stmmac_set_rx_mode(struct net_device *d) {}
static void stmmac_set_mac(void *io, bool on) {}
static void netif_device_attach(struct net_device *d) { d->attached = true; }
static void netif_device_detach(struct net_device *d) { d->attached = false; }
static void netif_start_queue(struct net_device *d) {}
static void netif_stop_queue(struct net_device *d) {}
static void netif_carrier_off(struct net_device *d) {}
static void phy_start(struct phy_device *p) {}
static void phy_stop(struct phy_device *p) { assert(p == &phy); }
static void phy_disconnect(struct phy_device *p) { assert(p == &phy); }
static void del_timer_sync(int *t) {}
static void free_irq(int irq, struct net_device *d) {
    if (irq != d->irq) return;
    if (!irq_held) doubled++;
    irq_held = 0;
}
static void free_dma_desc_resources(struct stmmac_priv *p) {}
static void stmmac_release_ptp(struct stmmac_priv *p) {}
static void napi_enable(int *n) { assert(disabled); disabled = 0; }
static void napi_disable(int *n) { if (disabled) doubled++; disabled = 1; }
/* Mirrors stmmac_open(): a failed open releases the PHY and IRQs it took. */
static int stmmac_open(struct net_device *d) {
    opens++;
    priv.phydev = &phy;
    in_open = 1;
    int ret = priv.plat->calibration_init ?
        priv.plat->calibration_init(NULL, d->phydev) : 0;
    in_open = 0;
    if (ret) {
        if (priv.plat->calibration_init) priv.phydev = NULL;
        return ret;
    }
    irq_held = 1;
    napi_enable(&priv.napi);
    priv.calibration_open = true;
    return 0;
}
static void rtnl_lock(void) { assert(depth++ == 0); }
static void rtnl_unlock(void) { assert(--depth == 0); }
static int stmmac_release(struct net_device *dev);
static void dev_close(struct net_device *d) {
    closes++;
    if (d->up) { stmmac_release(d); d->up = false; }
}
static int dev_open(struct net_device *d) {
    if (d->up) return 0;
    int ret = stmmac_open(d);
    if (!ret) d->up = true;
    return ret;
}
'''

RESUME_CASES = r'''
int main(int argc,char **argv) {
    struct device device;
    struct phy_driver driver = { NULL };
    struct mac_ops mac = { pmt };
    struct dma_ops dma = { dma_stop, dma_stop };
    struct hardware hw = { &mac, &dma };
    struct platform plat = { apply, NULL };
    assert(argc == 2);
    mode = !strcmp(argv[1], "early") ? 1 : !strcmp(argv[1], "open") ? 2 :
           !strcmp(argv[1], "unsupported") ? 3 : 0;
    if (mode == 3) plat.calibration_init = NULL;
    phy.phy_id = 0x001cc916; phy.drv = &driver;
    ndev.up = true; ndev.phydev = &phy; ndev.irq = 40;
    priv.dev = &ndev; priv.device = &device; priv.hw = &hw;
    priv.plat = &plat; priv.phydev = &phy; priv.wol_irq = 40;
    priv.calibration_open = true;
    assert(!stmmac_suspend(&device) && disabled);
    int ret = stmmac_resume(&device);
    if (mode == 1 || mode == 2) {
        /* Failed quiet reopen: stays administratively up but stopped. */
        assert(ret == -5 && ndev.up && !priv.calibration_open && !priv.phydev);
        assert(disabled && !irq_held && !doubled && !closes);
        assert(!stmmac_suspend(&device) && !stmmac_resume(&device));
        assert(opens == 1 && !doubled);
        dev_close(&ndev);
        assert(!ndev.up && !doubled);
        mode = 0;
        assert(!dev_open(&ndev) && ndev.up && priv.calibration_open && !disabled);
    } else {
        assert(!ret && ndev.up && ndev.attached && !disabled && !doubled);
        assert(!closes && priv.calibration_open && irq_held);
    }
    assert(depth == 0);
    return 0;
}
'''


SWITCHING = r'''
#include <assert.h>
#include <stdarg.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/types.h>
#define __iomem
#define HZ 100UL
#define EINVAL 22
#define EBUSY 16
#define ENOMEM 12
#define ENODEV 19
#define EOPNOTSUPP 95
#define SPEED_1000 1000
#define BIT(n) (1U << (n))
#define REG_ETH_REG1_OFFSET 0x4
#define container_of(p,t,m) ((t *)((char *)(p)-offsetof(t,m)))
#define to_delayed_work(p) container_of(p,struct delayed_work,work)
#define dev_warn(d,...) ((void)0)
#define dev_err(d,...) (errors++)
typedef unsigned int u32;
struct work_struct { int unused; };
struct delayed_work { struct work_struct work; };
struct mutex { int held; };
struct phy_device { u32 phy_id; int interface, link, speed; struct mutex lock; };
struct meson_dwmac {
    struct net_device *calibration_dev;
    struct delayed_work calibration_timeout, calibration_reopen;
    bool calibration_lease, calibration_applied, calibration_suspending;
    bool calibration_reopen_pending;
    int calibration_reopen_attempts;
    unsigned long calibration_expires;
    int calibration_error, calibration_index, calibration_accepted, calibration_interface;
    u32 calibration_default_mc, calibration_default_delay, calibration_generation;
    void *dev;
    char *reg;
};
struct platform { void *bsp_priv; };
struct stmmac_priv { struct platform *plat; struct phy_device *phydev; bool calibration_open; };
struct net_device;
struct net_device_ops { int (*ndo_open)(struct net_device *); };
struct net_device { struct stmmac_priv *priv; bool up; const struct net_device_ops *netdev_ops; };
struct device { struct net_device *ndev; };
struct device_attribute { int unused; };
static struct meson_dwmac dw;
static struct platform plat = { &dw };
static struct phy_device phy = { 0x001cc916, 7, 1, SPEED_1000 };
static struct stmmac_priv priv = { &plat, &phy, true };
static int ndo_open(struct net_device *d);
static const struct net_device_ops ops = { ndo_open };
static struct net_device ndev = { &priv, true, &ops };
static struct device device = { &ndev };
static unsigned int external_invert_flag;
static void *system_wq;
static unsigned long jiffies = 1000;
static u32 regs[2], page, rx_delay, tx_delay;
static int depth, opens, open_failures, writes, errors, sleeps;
static int timeout_arms, timeout_cancels, reopen_arms, reopen_cancels;
static void rtnl_lock(void) { assert(depth++ == 0); }
static void rtnl_unlock(void) { assert(--depth == 0); }
static void mutex_lock(struct mutex *m) { assert(depth == 1 && !m->held++); }
static void mutex_unlock(struct mutex *m) { assert(m->held-- == 1); }
static int phy_read(struct phy_device *p, int reg) {
    assert(p->lock.held);
    if (reg == 0x1f) return page;
    if (page == 0xd08 && reg == 0x15) return rx_delay;
    if (page == 0xd08 && reg == 0x11) return tx_delay;
    return 0;
}
static int phy_write(struct phy_device *p, int reg, int value) {
    assert(p->lock.held && reg == 0x1f);
    page = value;
    return 0;
}
static void writel(u32 value, char *addr) {
    assert(phy.lock.held);
    regs[(addr - dw.reg) / 4] = value;
    writes++;
}
static struct net_device *to_net_dev(struct device *d) { return d->ndev; }
static struct stmmac_priv *netdev_priv(struct net_device *d) { return d->priv; }
static bool netif_running(struct net_device *d) { return d->up; }
static void msleep(unsigned int ms) { sleeps++; }
static int ndo_open(struct net_device *d) {
    assert(depth == 1 && !d->priv->calibration_open);
    opens++;
    if (open_failures) { open_failures--; return -ENOMEM; }
    d->priv->calibration_open = true;
    dw.calibration_applied = true;
    return 0;
}
static int dev_open(struct net_device *d) {
    if (d->up) return 0;
    int ret = ndo_open(d);
    if (!ret) d->up = true;
    return ret;
}
static void mod_delayed_work(void *w, struct delayed_work *d, unsigned long delay) {
    if (d == &dw.calibration_timeout) timeout_arms++; else reopen_arms++;
}
static void cancel_delayed_work(struct delayed_work *d) {
    if (d == &dw.calibration_timeout) timeout_cancels++; else reopen_cancels++;
}
static int sysfs_streq(const char *a, const char *b) { return !strcmp(a,b); }
static int kstrtoint(const char *s, int base, int *value) {
    char *end;
    *value = strtol(s, &end, base);
    return *end ? -EINVAL : 0;
}
'''

SWITCHING_CASES = r'''
static int command(const char *s) {
    ssize_t ret = ce_calibration_store(&device, NULL, s, strlen(s));
    return ret == (ssize_t)strlen(s) ? 0 : (int)ret;
}
int main(int argc, char **argv) {
    static char bank[8];
    const char *c = argv[1];
    assert(argc == 2);
    dw.calibration_dev = &ndev; dw.reg = bank; dw.calibration_interface = 7;
    dw.calibration_default_mc = 0x1621; dw.calibration_default_delay = 0;
    dw.calibration_index = dw.calibration_accepted = 30;
    dw.calibration_applied = true;
    if (!strcmp(c, "inplace")) {
        assert(!command("begin") && !command("set 5"));
        assert(regs[0] == 0x1621 && regs[1] == 5 << 16 && dw.calibration_generation == 1);
        assert(!command("set 20") && regs[0] == 0x1629 && regs[1] == 4 << 16);
        assert(dw.calibration_generation == 2 && dw.calibration_applied);
        assert(!command("restore") && regs[0] == 0x1629 && regs[1] == 14 << 16);
        assert(dw.calibration_index == 30 && !dw.calibration_lease && timeout_cancels);
        assert(!opens && ndev.up && page == 0);
    } else if (!strcmp(c, "slowlink")) {
        phy.speed = 100;
        assert(!command("profile 20") && regs[0] == 0x1621 && regs[1] == 4 << 16);
        assert(dw.calibration_accepted == 20);
        external_invert_flag = 1;
        assert(!command("default") && regs[0] == 0x1621 && dw.calibration_accepted == -1);
        phy.speed = SPEED_1000;
        assert(!command("profile 3") && !command("default") && regs[0] == 0x1629);
    } else if (!strcmp(c, "refused")) {
        rx_delay = BIT(3);
        assert(!command("begin"));
        timeout_arms = 0;
        assert(command("set 5") == -EOPNOTSUPP);
        assert(dw.calibration_index == 30 && !writes && dw.calibration_error == -EOPNOTSUPP);
        assert(dw.calibration_lease && timeout_arms == 1 && page == 0);
        assert(!command("restore") && dw.calibration_index == 30 && writes == 2);
        assert(command("profile 5") == -EOPNOTSUPP && dw.calibration_accepted == 30);
    } else if (!strcmp(c, "notrunning")) {
        ndev.up = false;
        assert(!command("profile 9") && dw.calibration_index == 9 && dw.calibration_accepted == 9);
        assert(!dw.calibration_applied && !writes && !opens);
        assert(!command("begin") && !command("set 4"));
        assert(command("accept") == -EINVAL && dw.calibration_lease);
    } else if (!strcmp(c, "reopen")) {
        priv.calibration_open = false; open_failures = 3;
        rtnl_lock();
        assert(meson_calibration_reopen(&dw) == -ENOMEM);
        rtnl_unlock();
        assert(opens == 3 && sleeps == 2 && dw.calibration_reopen_pending);
        assert(!dw.calibration_applied && dw.calibration_error == -ENOMEM && reopen_arms == 1);
        assert(command("profile 7") == 0 && opens == 4 && ndev.up && priv.calibration_open);
        assert(!dw.calibration_reopen_pending && dw.calibration_reopen_attempts == 0);
        assert(dw.calibration_index == 7 && dw.calibration_accepted == 7 && reopen_cancels);
    } else if (!strcmp(c, "retry")) {
        priv.calibration_open = false; open_failures = 1000;
        rtnl_lock();
        meson_calibration_reopen(&dw);
        rtnl_unlock();
        dw.calibration_index = 12;
        for (int i = 0; i < 20; i++)
            meson_calibration_retry(&dw.calibration_reopen.work);
        assert(reopen_arms == 12 && errors > 0 && dw.calibration_reopen_pending);
        assert(dw.calibration_index == 30);
        dw.calibration_suspending = true; open_failures = 0;
        meson_calibration_retry(&dw.calibration_reopen.work);
        assert(!priv.calibration_open && reopen_arms == 13);
        dw.calibration_suspending = false;
        meson_calibration_retry(&dw.calibration_reopen.work);
        assert(ndev.up && priv.calibration_open && !dw.calibration_reopen_pending);
        assert(dw.calibration_index == 30);
    } else if (!strcmp(c, "admindown")) {
        priv.calibration_open = false; open_failures = 3;
        rtnl_lock();
        assert(meson_calibration_reopen(&dw) == -ENOMEM);
        rtnl_unlock();
        ndev.up = false;
        meson_calibration_retry(&dw.calibration_reopen.work);
        assert(opens == 3 && !dw.calibration_reopen_pending && !priv.calibration_open);
    } else {
        return 2;
    }
    assert(depth == 0 && !phy.lock.held);
    return 0;
}
'''


@unittest.skipUnless(SOURCE and shutil.which('cc'), 'Requires prepared kernel source and host cc')
class DriverTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory()
        cls.directory = Path(cls.temporary.name)
        cls.binaries = {}
        cls.hashes = {}
        for label, source in (('candidate', SOURCE), ('reference', REFERENCE)):
            if source is None:
                continue
            root = Path(source) / 'drivers/net/ethernet/stmicro/stmmac'
            meson, main = (root / 'dwmac-meson.c').read_text(), (root / 'stmmac_main.c').read_text()
            programs = {
                'watchdog': WATCHDOG + function(meson, 'static void meson_calibration_expire(') +
                            function(meson, 'static ssize_t ce_calibration_store(') + WATCHDOG_CASES,
                'resume': RESUME + ''.join(function(main, signature) for signature in (
                    'static int stmmac_release(', 'int stmmac_suspend(', 'int stmmac_resume(')) +
                    RESUME_CASES,
            }
            if 'static int meson_calibration_reopen(' in meson:
                programs['switching'] = SWITCHING + ''.join(
                    line + '\n' for line in meson.splitlines() if line.startswith('#define CALIBRATION_')) + ''.join(function(meson, signature) for signature in (
                    'static int meson_calibration_check(', 'static void meson_calibration_write(',
                    'static int meson_calibration_reopen(', 'static int meson_calibration_switch(',
                    'static int meson_calibration_restore(', 'static void meson_calibration_retry(',
                    'static ssize_t ce_calibration_store(')) + SWITCHING_CASES
            for name, text in programs.items():
                path = cls.directory / (label + '-' + name + '.c')
                path.write_text(text)
                binary = path.with_suffix('')
                subprocess.run(['cc', '-std=gnu11', '-Werror=implicit-function-declaration',
                                str(path), '-o', str(binary)], check=True, capture_output=True)
                cls.binaries[label, name] = binary
                cls.hashes[label + '-' + name] = hashlib.sha256(text.encode()).hexdigest()

    @classmethod
    def tearDownClass(cls):
        output = os.environ.get('CE_CALIBRATION_DRIVER_RECEIPT')
        if output:
            Path(output).write_text(json.dumps({
                'source': SOURCE, 'reference': REFERENCE, 'program_sha256': cls.hashes,
                'scope': 'Actual C functions; host stubs simulate RTNL interleaving and NAPI/admin flags. Not hardware proof.',
            }, indent=2))
        cls.temporary.cleanup()

    def check(self, group, scenario, reference_passes=False):
        def no_core():
            import resource
            resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        result = subprocess.run([str(self.binaries['candidate', group]), scenario],
                                capture_output=True, preexec_fn=no_core)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        if REFERENCE and ('reference', group) in self.binaries:
            old = subprocess.run([str(self.binaries['reference', group]), scenario],
                                 capture_output=True, preexec_fn=no_core)
            self.assertEqual(old.returncode == 0, reference_passes,
                             'Negative control did not distinguish previous driver')

    def test_entered_watchdog_does_not_expire_renewed_lease(self):
        self.check('watchdog', 'renew')

    def test_entered_watchdog_does_not_expire_rebegun_lease(self):
        self.check('watchdog', 'rebegin')

    def test_watchdog_really_expired_lease_restores_original(self):
        self.check('watchdog', 'expiry', True)

    def test_watchdog_renewal_remains_valid_across_jiffies_wrap(self):
        self.check('watchdog', 'wrap')

    def test_resume_apply_failure_does_not_double_disable_napi(self):
        self.check('resume', 'early')

    def test_resume_reopen_failure_stays_up_and_later_close_or_suspend_is_safe(self):
        self.check('resume', 'open')

    def test_successful_resume_reopens_quietly_without_admin_bounce(self):
        self.check('resume', 'success')

    def test_unsupported_resume_preserves_vendor_reopen_path(self):
        self.check('resume', 'unsupported', True)


    def test_timing_switch_writes_registers_in_place_without_reopen(self):
        self.check('switching', 'inplace')

    def test_live_switch_keeps_fix_mac_speed_adjustment_for_slow_links(self):
        self.check('switching', 'slowlink')

    def test_refused_timing_keeps_registers_and_rearms_lease(self):
        self.check('switching', 'refused')

    def test_stopped_interface_defers_timing_and_refuses_accept(self):
        self.check('switching', 'notrunning')

    def test_failed_reopen_is_reported_and_next_command_recovers(self):
        self.check('switching', 'reopen')

    def test_reopen_retry_is_bounded_waits_for_resume_and_restores_accepted(self):
        self.check('switching', 'retry')

    def test_pending_reopen_is_dropped_when_interface_is_taken_down(self):
        self.check('switching', 'admindown')

if __name__ == '__main__':
    unittest.main()
