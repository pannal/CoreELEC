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
#define CONFIG_DEBUG_FS 1
#define MAXIO_PHY_MAE0621A_ID 0x7b744411
#define STMMAC_PCS_RGMII (1 << 0)
#define STMMAC_PCS_SGMII (1 << 1)
#define STMMAC_PCS_TBI (1 << 2)
#define STMMAC_PCS_RTBI (1 << 3)
#define STMMAC_ALIGN(x) (x)
#define STMMAC_RX_COPYBREAK 256
#define GFP_KERNEL 0
#define IRQF_SHARED 0
#define unlikely(x) (x)
#define pr_err(...) ((void)0)
#define spin_lock_irqsave(lock,flags) ((void)(flags = 0))
#define spin_unlock_irqrestore(lock,flags) ((void)flags)
struct device { int unused; };
struct phy_device;
struct phy_driver { int (*config_init)(struct phy_device *); };
struct phy_device { unsigned phy_id; struct phy_driver *drv; };
struct mac_ops { void (*pmt)(void *,int); };
struct dma_ops { void (*stop_tx)(void *); void (*stop_rx)(void *); };
struct hardware { int pcs; struct mac_ops *mac; struct dma_ops *dma; };
struct platform { int (*calibration_init)(void *,struct phy_device *); void *bsp_priv; };
struct net_device { bool up, attached; int irq; char name[16]; struct phy_device *phydev; };
struct stmmac_extra_stats { int threshold; };
struct stmmac_priv {
    struct device *device;
    struct hardware *hw;
    struct platform *plat;
    struct net_device *dev;
    struct phy_device *phydev;
    void *ioaddr;
    struct stmmac_extra_stats xstats;
    int lock, irq_wake, stmmac_clk, pclk, mii, napi, txtimer, eee_ctrl_timer;
    int wol_irq, lpi_irq, eee_enabled, tx_path_in_lpi_mode;
    int oldlink, speed, oldduplex, dma_buf_sz, rx_copybreak;
    int cur_rx, dirty_rx, dirty_tx, cur_tx, mss;
    bool calibration_open;
};
static struct net_device ndev;
static struct stmmac_priv priv;
static struct phy_device phy;
static int tc = 64, buf_sz = 1536;
/* Hardware/resource state the real stmmac_open()/stmmac_release() must balance. */
static int fail_at, disabled, doubled, depth, closes;
static int irq_main, irq_wol, rings, dma_running, ptp_live, fs_live, timer_armed;
static int queue_on, tx_synced, filters_valid, addr_locked;
static int apply(void *unused, struct phy_device *phy) { return fail_at == 1 ? -5 : 0; }
static void pmt(void *h,int v) {}
static void dma_stop(void *io) { dma_running = 0; }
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
static int stmmac_init_phy(struct net_device *d) { priv.phydev = d->phydev = &phy; return 0; }
static int alloc_dma_desc_resources(struct stmmac_priv *p) {
    if (fail_at == 2) return -12;
    rings = 1;
    return 0;
}
static int init_dma_desc_rings(struct net_device *d, int flags) { return 0; }
/* Like the real one: resets the MAC (dropping RX filters) and starts DMA. */
static int stmmac_hw_setup(struct net_device *d, bool init_ptp) {
    dma_running = fs_live = 1;
    if (init_ptp) ptp_live = 1;
    filters_valid = 0;
    return 0;
}
static void stmmac_init_tx_coalesce(struct stmmac_priv *p) { timer_armed = 1; }
static void stmmac_set_rx_mode(struct net_device *d) { filters_valid = 1; }
static void netif_addr_lock_bh(struct net_device *d) { assert(!addr_locked++); }
static void netif_addr_unlock_bh(struct net_device *d) { assert(addr_locked-- == 1); }
static void stmmac_set_mac(void *io, bool on) {}
static void stmmac_exit_fs(struct net_device *d) { fs_live = 0; }
static void stmmac_release_ptp(struct stmmac_priv *p) { ptp_live = 0; }
static void netif_device_attach(struct net_device *d) { d->attached = true; }
static void netif_device_detach(struct net_device *d) { d->attached = false; }
static void netif_start_queue(struct net_device *d) { queue_on = 1; tx_synced = 0; }
static void netif_stop_queue(struct net_device *d) { queue_on = 0; }
/* Unlike netif_stop_queue(), waits for a transmit already in progress. */
static void netif_tx_disable(struct net_device *d) { queue_on = 0; tx_synced = 1; }
static void netif_carrier_off(struct net_device *d) {}
static void phy_start(struct phy_device *p) { assert(p == &phy); }
static void phy_stop(struct phy_device *p) { assert(p == &phy); }
static void phy_disconnect(struct phy_device *p) { assert(p == &phy); ndev.phydev = NULL; }
static void del_timer_sync(int *t) { if (t == &priv.txtimer) timer_armed = 0; }
static int stmmac_interrupt(int irq, void *d) { return 0; }
static int request_irq(int irq, int (*handler)(int, void *), int flags,
                       const char *name, struct net_device *d) {
    if (irq == d->irq) {
        if (fail_at == 3) return -16;
        irq_main = 1;
    } else if (irq == priv.wol_irq) {
        if (fail_at == 4) return -16;
        irq_wol = 1;
    }
    return 0;
}
static void free_irq(int irq, struct net_device *d) {
    int *held = irq == d->irq ? &irq_main : irq == priv.wol_irq ? &irq_wol : NULL;
    if (!held) return;
    if (!*held) doubled++;
    *held = 0;
}
static void free_dma_desc_resources(struct stmmac_priv *p) {
    /* RTNL does not serialize transmit: rings may only go once TX is drained. */
    if (p->plat->calibration_init) assert(tx_synced && !queue_on);
    rings = 0;
}
static void napi_enable(int *n) { assert(disabled); disabled = 0; }
static void napi_disable(int *n) { if (disabled) doubled++; disabled = 1; }
static void rtnl_lock(void) { assert(depth++ == 0); }
static void rtnl_unlock(void) { assert(--depth == 0); }
static int stmmac_open(struct net_device *dev);
static int stmmac_release(struct net_device *dev);
static void dev_close(struct net_device *d) {
    closes++;
    if (d->up) { queue_on = 0; tx_synced = 1; stmmac_release(d); d->up = false; }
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
    struct hardware hw = { 0, &mac, &dma };
    struct platform plat = { apply, NULL };
    const char *c = argv[1];
    assert(argc == 2);
    fail_at = !strcmp(c, "early") ? 1 : !strcmp(c, "alloc") ? 2 :
              !strcmp(c, "irq") ? 3 : !strcmp(c, "wol") ? 4 : 0;
    if (!strcmp(c, "unsupported")) plat.calibration_init = NULL;
    phy.phy_id = 0x001cc916; phy.drv = &driver;
    ndev.up = true; ndev.phydev = &phy; ndev.irq = 40;
    priv.dev = &ndev; priv.device = &device; priv.hw = &hw;
    priv.plat = &plat; priv.phydev = &phy;
    priv.wol_irq = fail_at == 4 ? 41 : 40;
    /* Running before suspend. */
    priv.calibration_open = true;
    irq_main = rings = dma_running = ptp_live = fs_live = timer_armed = 1;
    irq_wol = priv.wol_irq != ndev.irq;
    queue_on = filters_valid = 1;
    assert(!stmmac_suspend(&device) && disabled && !dma_running && !timer_armed);
    int ret = stmmac_resume(&device);
    if (fail_at) {
        /* Failed quiet reopen: stays administratively up, everything released. */
        assert(ret < 0 && ndev.up && !priv.calibration_open && !priv.phydev);
        assert(disabled && !irq_main && !irq_wol && !doubled && !closes);
        assert(!rings && !dma_running && !timer_armed && !queue_on);
        assert(!ptp_live && !fs_live);
        assert(!stmmac_suspend(&device) && !stmmac_resume(&device) && !doubled);
        dev_close(&ndev);
        assert(!ndev.up && !doubled);
        fail_at = 0;
        assert(!dev_open(&ndev) && ndev.up && priv.calibration_open && !disabled);
        assert(rings && irq_main && dma_running && timer_armed && queue_on && filters_valid);
    } else {
        assert(!ret && ndev.up && ndev.attached && !disabled && !doubled && !closes);
        assert(priv.calibration_open && irq_main && rings && dma_running && queue_on);
        if (plat.calibration_init) assert(filters_valid && ptp_live && fs_live);
    }
    assert(depth == 0 && !addr_locked);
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
#define pr_info(...) ((void)0)
#define PAGE_SIZE 4096
#define scnprintf snprintf
#define IS_ERR_OR_NULL(p) (!(p))
typedef unsigned int u32;
struct work_struct { int unused; };
struct delayed_work { struct work_struct work; };
struct mutex { int held; };
struct phy_device { u32 phy_id; int interface, link, speed; struct mutex lock; };
struct meson_dwmac {
    struct net_device *calibration_dev;
    struct delayed_work calibration_timeout, calibration_reopen;
    bool calibration_lease, calibration_applied, calibration_suspending;
    bool calibration_reopen_pending, calibration_supported;
    int calibration_reopen_attempts;
    unsigned long calibration_expires;
    int calibration_error, calibration_index, calibration_accepted, calibration_interface;
    u32 calibration_default_mc, calibration_default_delay, calibration_generation;
    u32 calibration_default_index;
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
struct pinctrl; struct pinctrl_state;
static struct pinctrl *devm_pinctrl_get(struct device *d) { return NULL; }
static struct pinctrl_state *pinctrl_lookup_state(struct pinctrl *p, const char *n) { return NULL; }
static int pinctrl_select_state(struct pinctrl *p, struct pinctrl_state *s) { return 0; }
static void devm_pinctrl_put(struct pinctrl *p) {}
static void *ee_reset_base, *ppdev, *phy_analog_config_addr;
static unsigned int support_mac_wol, rst_mask, enet_type, is_internal_phy;
static u32 mc_val, cali_val;
static char *REG_ETH_reg0_addr;
static int dwmac_meson_recover_analog(struct device *d) { return 0; }
static int dwmac_meson_cfg_pll(void *a, void *p) { return 0; }
static int dwmac_meson_cfg_analog(void *a, void *p) { return 0; }
static int dwmac_meson_cfg_ctrl(void *a, void *p) { return 0; }
static int stmmac_pltfr_resume(struct device *d) { return 0; }
static struct net_device *dev_get_drvdata(struct device *d) { return d->ndev; }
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
        /* 12 retries every 5 s, then it keeps retrying slowly; reported once. */
        assert(reopen_arms == 21 && errors == 1 && dw.calibration_reopen_pending);
        assert(dw.calibration_index == 30);
        dw.calibration_suspending = true; open_failures = 0;
        meson_calibration_retry(&dw.calibration_reopen.work);
        assert(!priv.calibration_open && reopen_arms == 22);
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
    } else if (!strcmp(c, "stale")) {
        priv.calibration_open = false; open_failures = 3;
        rtnl_lock();
        assert(meson_calibration_reopen(&dw) == -ENOMEM);
        rtnl_unlock();
        /* Down/up before the retry: a normal open reapplies index 30. */
        priv.calibration_open = true; dw.calibration_applied = true;
        u32 generation = dw.calibration_generation;
        assert(!command("profile 5") && opens == 3);
        assert(writes && regs[1] == 5 << 16 && dw.calibration_generation == generation + 1);
        assert(dw.calibration_accepted == 5 && !dw.calibration_reopen_pending && reopen_cancels);
    } else if (!strcmp(c, "show")) {
        char buf[PAGE_SIZE];
        priv.calibration_open = false; dw.calibration_reopen_pending = true;
        ce_calibration_show(&device, NULL, buf);
        assert(strstr(buf, "\"running\":false") && strstr(buf, "\"reopen_pending\":true"));
        priv.calibration_open = true;
        ce_calibration_show(&device, NULL, buf);
        assert(strstr(buf, "\"running\":true") && strstr(buf, "\"reopen_pending\":false"));
        ndev.up = false;
        ce_calibration_show(&device, NULL, buf);
        assert(strstr(buf, "\"running\":false") && strstr(buf, "\"reopen_pending\":false"));
    } else if (!strcmp(c, "pmresume")) {
        dw.calibration_supported = true;
        priv.calibration_open = false; dw.calibration_suspending = true;
        assert(!meson6_dwmac_resume(&device) && opens == 1 && priv.calibration_open);
        assert(!dw.calibration_suspending);
        assert(!meson6_dwmac_resume(&device) && opens == 1);
        priv.calibration_open = false; ndev.up = false;
        assert(!meson6_dwmac_resume(&device) && opens == 1);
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
                    'static int stmmac_open(', 'static int stmmac_release(', 'int stmmac_suspend(',
                    'int stmmac_resume(')) +
                    RESUME_CASES,
            }
            if 'static int meson_calibration_reopen(' in meson:
                programs['switching'] = SWITCHING + ''.join(
                    line + '\n' for line in meson.splitlines() if line.startswith('#define CALIBRATION_')) + ''.join(function(meson, signature) for signature in (
                    'static int meson_calibration_check(', 'static void meson_calibration_write(',
                    'static bool meson_calibration_stopped(', 'static void meson_calibration_reopen_done(',
                    'static int meson_calibration_reopen(', 'static int meson_calibration_switch(',
                    'static int meson_calibration_restore(', 'static void meson_calibration_retry(',
                    'static ssize_t ce_calibration_show(', 'static ssize_t ce_calibration_store(',
                    'static int meson6_dwmac_resume(') if signature in meson) + SWITCHING_CASES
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

    def test_resume_allocation_failure_stays_up_and_later_close_or_suspend_is_safe(self):
        self.check('resume', 'alloc')

    def test_resume_irq_failure_after_hw_setup_stops_dma_and_releases_ptp(self):
        self.check('resume', 'irq')

    def test_resume_wake_irq_failure_releases_main_irq_and_hardware(self):
        self.check('resume', 'wol')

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

    def test_stale_pending_reopen_after_down_up_still_writes_new_timing(self):
        self.check('switching', 'stale')

    def test_status_reports_running_and_pending_from_open_state(self):
        self.check('switching', 'show')

    def test_platform_resume_reopens_only_a_stopped_running_interface(self):
        self.check('switching', 'pmresume', True)

if __name__ == '__main__':
    unittest.main()
