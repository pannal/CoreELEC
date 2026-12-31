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
    bool calibration_phy_pending;
    int calibration_error, calibration_index, calibration_accepted;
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
#define EIO 5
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
    bool calibration_phy_pending;
    int calibration_phy_page, calibration_reopen_attempts;
    unsigned long calibration_expires;
    int calibration_error, calibration_index, calibration_accepted, calibration_interface;
    int calibration_rejected;
    bool calibration_reopening;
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
#define time_before(a,b) ((long)((a)-(b)) < 0)
static int mdio_error, rx_fail, page_fail;
static bool ignore_write;
static int depth, opens, open_failures, writes, errors, sleeps;
static int timeout_arms, timeout_cancels, reopen_arms, reopen_cancels;
static void rtnl_lock(void) { assert(depth++ == 0); }
static void rtnl_unlock(void) { assert(--depth == 0); }
static void mutex_lock(struct mutex *m) { assert(depth == 1 && !m->held++); }
static void mutex_unlock(struct mutex *m) { assert(m->held-- == 1); }
static int phy_read(struct phy_device *p, int reg) {
    assert(p->lock.held);
    if (reg == 0x1f) return page;
    if (page == 0xd08 && reg == 0x15) return mdio_error ? mdio_error : (int)rx_delay;
    if (page == 0xd08 && reg == 0x11) return tx_delay;
    return 0;
}
static int phy_write(struct phy_device *p, int reg, int value) {
    assert(p->lock.held);
    if (reg == 0x15) {
        assert(page == 0xd08);
        if (!ignore_write) rx_delay = value;
        if (rx_fail) { rx_fail--; return -EIO; }
        return 0;
    }
    assert(reg == 0x1f);
    if (value != 0xd08 && page_fail) { page_fail--; return -EIO; }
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
static int ndo_open(struct net_device *d);
static bool resume_reopens;
/* Like stmmac_resume(): reopen the running interface under RTNL. */
static int stmmac_pltfr_resume(struct device *d) {
    if (!resume_reopens) return 0;
    rtnl_lock();
    d->ndev->priv->calibration_open = false;
    ndo_open(d->ndev);
    rtnl_unlock();
    return 0;
}
static struct net_device *dev_get_drvdata(struct device *d) { return d->ndev; }
static int (*open_hook)(void *, struct phy_device *);
static int ndo_open(struct net_device *d) {
    assert(depth == 1 && !d->priv->calibration_open);
    opens++;
    if (open_failures) { open_failures--; return -ENOMEM; }
    d->priv->calibration_open = true;
    if (open_hook) {
        int ret = open_hook(&dw, d->priv->phydev);
        if (ret) d->priv->calibration_open = false;
        return ret;
    }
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
    dw.calibration_rejected = -1;
    dw.calibration_applied = true;
    if (!strcmp(c, "allbanks")) {
        char buf[PAGE_SIZE];
        ce_calibration_show(&device, NULL, buf);
        assert(strstr(buf, "\"max_index\":63"));
        page = 7; rx_delay = 0xa051;
        assert(!command("begin"));
        for (int i = 0; i < 64; ++i) {
            snprintf(buf, sizeof(buf), "set %d", i);
            assert(!command(buf));
            assert(regs[0] == ((i / 16 == 1 || i / 16 == 2) ? 0x1629 : 0x1621));
            assert(regs[1] == (i % 16) << 16);
            assert(rx_delay == (i < 32 ? 0xa051 : 0xa059) && page == 7);
        }
        assert(command("set 64") == -EINVAL && dw.calibration_index == 63);
        assert(!command("restore") && dw.calibration_index == 30);
        assert(page == 7 && rx_delay == 0xa051 && !dw.calibration_lease && !opens);
        assert(!command("profile 39") && !command("default") && rx_delay == 0xa051);
        dw.calibration_default_index = 39;
        rx_delay |= BIT(3);
        assert(!command("profile 23") && rx_delay == 0xa051);
        assert(!command("default") && rx_delay == 0xa059);
    } else if (!strcmp(c, "rxerrors")) {
        page = 4;
        assert(!command("begin"));
        tx_delay = BIT(8);
        assert(command("set 39") == -EOPNOTSUPP && !writes && !rx_delay);
        tx_delay = 0; ignore_write = true;
        assert(command("set 39") == -EIO && !rx_delay && page == 4 && !writes);
        ignore_write = false; rx_fail = 1;
        assert(command("set 39") == -EIO && !rx_delay && page == 4 && !writes);
        assert(command("accept") == -EINVAL && dw.calibration_accepted == 30);
        page_fail = 2;
        assert(command("set 39") == -EIO && !rx_delay && !writes);
        assert(dw.calibration_phy_pending && command("set 5") == -EBUSY);
        assert(!command("restore") && page == 4 && !dw.calibration_phy_pending);
        rx_fail = 2;
        assert(command("profile 39") == -EIO && dw.calibration_lease);
        assert(!command("restore") && !dw.calibration_lease && !rx_delay);
    } else if (!strcmp(c, "rxwatchdog")) {
        assert(!command("begin") && !command("set 39") && rx_delay == BIT(3));
        mdio_error = -EIO;
        assert(command("restore") == -EIO && dw.calibration_lease);
        jiffies = dw.calibration_expires;
        meson_calibration_expire(&dw.calibration_timeout.work);
        assert(dw.calibration_lease && rx_delay == BIT(3) && dw.calibration_expires > jiffies);
        mdio_error = 0; rx_fail = 2;
        jiffies = dw.calibration_expires;
        meson_calibration_expire(&dw.calibration_timeout.work);
        assert(dw.calibration_lease && !dw.calibration_applied && dw.calibration_phy_pending);
        jiffies = dw.calibration_expires;
        meson_calibration_expire(&dw.calibration_timeout.work);
        assert(!dw.calibration_lease && !rx_delay && dw.calibration_index == 30);
    } else if (!strcmp(c, "rxopen")) {
        dw.calibration_supported = true;
        ndev.up = false; priv.calibration_open = false;
        assert(!command("profile 39") && !rx_delay);
        open_hook = meson_calibration_init;
        rtnl_lock();
        assert(!dev_open(&ndev));
        rtnl_unlock();
        assert(dw.calibration_applied && rx_delay == BIT(3));
        assert(regs[0] == 0x1629 && regs[1] == 7 << 16);
        rx_delay = 0; page_fail = 2;
        rtnl_lock();
        assert(!meson_calibration_init(&dw, &phy));
        rtnl_unlock();
        assert(dw.calibration_phy_pending && dw.calibration_lease);
        jiffies = dw.calibration_expires;
        meson_calibration_expire(&dw.calibration_timeout.work);
        assert(!dw.calibration_phy_pending && !dw.calibration_lease && !page);
        assert(dw.calibration_index == 39 && rx_delay == BIT(3));
    } else if (!strcmp(c, "firstopen")) {
        char buf[PAGE_SIZE];
        /* Boot stages the saved timing while down; the PHY then adds its own delay. */
        ndev.up = false; priv.calibration_open = false; dw.calibration_supported = true;
        assert(!command("profile 30") && dw.calibration_accepted == 30);
        rx_delay = BIT(3); open_hook = meson_calibration_init;
        regs[0] = 0x1629; regs[1] = 14 << 16;
        rtnl_lock();
        assert(!dev_open(&ndev));
        rtnl_unlock();
        assert(ndev.up && priv.calibration_open && opens == 1);
        assert(dw.calibration_index == -1 && dw.calibration_accepted == -1);
        assert(dw.calibration_rejected == 30 && dw.calibration_error == -EOPNOTSUPP);
        assert(!dw.calibration_applied && regs[0] == 0x1621 && regs[1] == 0);
        ce_calibration_show(&device, NULL, buf);
        assert(strstr(buf, "\"index\":-1") && strstr(buf, "\"rejected\":30"));
        /* Later opens keep vendor timing and still explain the rejection. */
        ndev.up = false; priv.calibration_open = false;
        rtnl_lock();
        assert(!dev_open(&ndev));
        rtnl_unlock();
        assert(ndev.up && opens == 2 && dw.calibration_index == -1);
        assert(dw.calibration_rejected == 30 && regs[0] == 0x1621 && regs[1] == 0);
        /* The vendor timing needs no check, so it is not reported as a failure. */
        assert(!dw.calibration_error && dw.calibration_applied);
        assert(command("profile 30") == -EOPNOTSUPP && dw.calibration_rejected == 30);
        rx_delay = 0;
        assert(!command("profile 30") && dw.calibration_index == 30);
        assert(dw.calibration_rejected == -1 && !dw.calibration_error && regs[1] == 14 << 16);
        ndev.up = false; priv.calibration_open = false;
        rtnl_lock();
        assert(!dev_open(&ndev));
        rtnl_unlock();
        assert(dw.calibration_index == 30 && dw.calibration_applied && regs[0] == 0x1629);
    } else if (!strcmp(c, "mdio")) {
        /* A transient MDIO error is not a PHY delay: keep the accepted timing. */
        ndev.up = false; priv.calibration_open = false; dw.calibration_supported = true;
        open_hook = meson_calibration_init; mdio_error = -EIO;
        rtnl_lock();
        assert(!dev_open(&ndev));
        rtnl_unlock();
        assert(ndev.up && dw.calibration_index == -1 && dw.calibration_accepted == 30);
        assert(dw.calibration_rejected == -1 && dw.calibration_error == -EIO);
        assert(!dw.calibration_applied && regs[0] == 0x1621 && regs[1] == 0);
        /* During a quiet reopen the error fails the open so the retry keeps the timing. */
        dw.calibration_index = 30; priv.calibration_open = false;
        rtnl_lock();
        assert(meson_calibration_reopen(&dw) == -EIO);
        rtnl_unlock();
        assert(dw.calibration_reopen_pending && !dw.calibration_reopening);
        assert(dw.calibration_index == 30 && dw.calibration_accepted == 30);
        assert(dw.calibration_rejected == -1);
        mdio_error = 0;
        rtnl_lock();
        assert(!meson_calibration_reopen(&dw));
        rtnl_unlock();
        assert(priv.calibration_open && dw.calibration_index == 30 && dw.calibration_applied);
        assert(!dw.calibration_reopen_pending && regs[0] == 0x1629 && regs[1] == 14 << 16);
    } else if (!strcmp(c, "resumemdio")) {
        /* The first reopen inside stmmac_resume() must also keep the timing. */
        dw.calibration_supported = true; dw.calibration_suspending = true;
        open_hook = meson_calibration_init; mdio_error = -EIO; resume_reopens = true;
        assert(meson6_dwmac_resume(&device) == -EIO);
        assert(!dw.calibration_reopening && !priv.calibration_open && dw.calibration_reopen_pending);
        assert(opens == 1 + CALIBRATION_REOPEN_TRIES && dw.calibration_rejected == -1);
        assert(dw.calibration_index == 30 && dw.calibration_accepted == 30);
        mdio_error = 0;
        meson_calibration_retry(&dw.calibration_reopen.work);
        assert(priv.calibration_open && dw.calibration_index == 30 && dw.calibration_applied);
        assert(!dw.calibration_reopen_pending && regs[0] == 0x1629 && regs[1] == 14 << 16);
    } else if (!strcmp(c, "stalecount")) {
        /* Exhausted allocation retries, then a normal down/up, then resume with one MDIO error. */
        dw.calibration_supported = true; priv.calibration_open = false; open_failures = 1000;
        rtnl_lock();
        meson_calibration_reopen(&dw);
        rtnl_unlock();
        for (int i = 0; i < CALIBRATION_REOPEN_RETRIES; i++)
            meson_calibration_retry(&dw.calibration_reopen.work);
        assert(dw.calibration_reopen_attempts > CALIBRATION_REOPEN_RETRIES);
        open_failures = 0; open_hook = meson_calibration_init;
        ndev.up = false; priv.calibration_open = false;
        rtnl_lock();
        assert(!dev_open(&ndev));
        rtnl_unlock();
        assert(priv.calibration_open && dw.calibration_reopen_attempts == 0);
        mdio_error = -EIO; resume_reopens = true; dw.calibration_suspending = true;
        assert(meson6_dwmac_resume(&device) == -EIO);
        assert(dw.calibration_index == 30 && dw.calibration_reopen_pending);
        mdio_error = 0;
        meson_calibration_retry(&dw.calibration_reopen.work);
        assert(priv.calibration_open && dw.calibration_index == 30 && dw.calibration_applied);
    } else if (!strcmp(c, "resumebudget")) {
        /* Still stopped at suspend after the fast retries: resume gets a fresh budget. */
        dw.calibration_supported = true; priv.calibration_open = false; open_failures = 1000;
        rtnl_lock();
        meson_calibration_reopen(&dw);
        rtnl_unlock();
        for (int i = 0; i < CALIBRATION_REOPEN_RETRIES; i++)
            meson_calibration_retry(&dw.calibration_reopen.work);
        assert(dw.calibration_reopen_attempts > CALIBRATION_REOPEN_RETRIES);
        open_failures = 0; open_hook = meson_calibration_init; mdio_error = -EIO;
        dw.calibration_suspending = true;
        assert(meson6_dwmac_resume(&device) == -EIO);
        assert(!priv.calibration_open && dw.calibration_index == 30 && dw.calibration_reopen_pending);
        mdio_error = 0;
        meson_calibration_retry(&dw.calibration_reopen.work);
        assert(priv.calibration_open && dw.calibration_index == 30 && dw.calibration_applied);
    } else if (!strcmp(c, "mdiofallback")) {
        /* A PHY error that never clears opens with the vendor timing after the fast retries. */
        dw.calibration_supported = true; priv.calibration_open = false;
        open_hook = meson_calibration_init; mdio_error = -EIO;
        rtnl_lock();
        assert(meson_calibration_reopen(&dw) == -EIO);
        rtnl_unlock();
        for (int i = 0; i < CALIBRATION_REOPEN_RETRIES && !priv.calibration_open; i++)
            meson_calibration_retry(&dw.calibration_reopen.work);
        assert(priv.calibration_open && !dw.calibration_reopen_pending);
        assert(dw.calibration_index == -1 && dw.calibration_accepted == 30);
        assert(dw.calibration_rejected == -1 && dw.calibration_error == -EIO);
    } else if (!strcmp(c, "pendingrefused")) {
        /* A quiet reopen pending when the PHY starts refusing reports failure, not success. */
        priv.calibration_open = false; open_failures = 3; dw.calibration_supported = true;
        rtnl_lock();
        assert(meson_calibration_reopen(&dw) == -ENOMEM);
        rtnl_unlock();
        rx_delay = BIT(3); open_hook = meson_calibration_init;
        assert(command("profile 5") == -EOPNOTSUPP && ndev.up && priv.calibration_open);
        assert(dw.calibration_index == -1 && dw.calibration_rejected == 5);
        assert(dw.calibration_accepted == 30 && !dw.calibration_reopen_pending);
    } else if (!strcmp(c, "pendingfail")) {
        /* A profile refused because the reopen still fails must not stay staged. */
        priv.calibration_open = false; open_failures = 6; dw.calibration_supported = true;
        rtnl_lock();
        assert(meson_calibration_reopen(&dw) == -ENOMEM);
        rtnl_unlock();
        assert(command("profile 5") == -ENOMEM && dw.calibration_reopen_pending);
        assert(dw.calibration_index == 30 && dw.calibration_accepted == 30);
        ndev.up = false; priv.calibration_open = false; open_hook = meson_calibration_init;
        rtnl_lock();
        assert(!dev_open(&ndev));
        rtnl_unlock();
        assert(dw.calibration_index == 30 && dw.calibration_applied && regs[1] == 14 << 16);
    } else if (!strcmp(c, "inplace")) {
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


ETHTOOL = r'''
#define CONFIG_AMLOGIC_ETH_PRIVE 1
#include <assert.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdio.h>
#include <string.h>
#define ENODEV 19
#define EINVAL 22
#define EBUSY 16
#define EOPNOTSUPP 95
#define STMMAC_PCS_RGMII (1 << 0)
#define STMMAC_PCS_SGMII (1 << 1)
#define STMMAC_PCS_PAUSE 1
#define STMMAC_PCS_ASYM_PAUSE 2
#define SUPPORTED_Pause (1 << 13)
#define SUPPORTED_Asym_Pause (1 << 14)
#define SUPPORTED_Autoneg (1 << 6)
#define SUPPORTED_10baseT_Half 1
#define SUPPORTED_10baseT_Full 2
#define SUPPORTED_100baseT_Half 4
#define SUPPORTED_100baseT_Full 8
#define SUPPORTED_1000baseT_Half 16
#define SUPPORTED_1000baseT_Full 32
#define ADVERTISED_10baseT_Half 1
#define ADVERTISED_10baseT_Full 2
#define ADVERTISED_100baseT_Half 4
#define ADVERTISED_100baseT_Full 8
#define ADVERTISED_1000baseT_Half 16
#define ADVERTISED_1000baseT_Full 32
#define ADVERTISED_Autoneg (1 << 6)
#define ADVERTISED_Pause (1 << 13)
#define ADVERTISED_Asym_Pause (1 << 14)
#define AUTONEG_ENABLE 1
#define SPEED_UNKNOWN -1
#define DUPLEX_UNKNOWN 0xff
#define PORT_OTHER 0xff
#define XCVR_INTERNAL 0
#define FLOW_OFF 0
#define FLOW_RX 1
#define FLOW_TX 2
#define DWMAC_CORE_3_50 0x35
#define STMMAC_STATS_LEN 1
#define STMMAC_MMC_STATS_LEN 0
#define pr_err(...) ((void)0)
#define spin_lock(l) ((void)0)
#define spin_unlock(l) ((void)0)
#define ethtool_cmd_speed_set(c, s) ((c)->speed = (s))
typedef unsigned int u32;
typedef unsigned long long u64;
struct ethtool_cmd { u32 supported, advertising, lp_advertising, autoneg, duplex, port, transceiver; int speed; };
struct ethtool_pauseparam { u32 autoneg, rx_pause, tx_pause; };
struct ethtool_eee { u32 eee_enabled, eee_active, tx_lpi_timer; };
struct ethtool_stats { int unused; };
struct rgmii_adv { unsigned int pause, duplex, lp_pause, lp_duplex; };
struct phy_device { u32 supported; int autoneg, duplex; };
struct mac_ops {
    void (*pcs_get_adv_lp)(void *, struct rgmii_adv *);
    void (*pcs_ctrl_ane)(void *, int, int, int);
    void (*flow_ctrl)(void *, int, u32, u32);
    void (*debug)(void *, void *);
};
struct dma_ops { void (*dma_diagnostic_fr)(void *, void *, void *); };
struct mac_device_info { int pcs, ps; const struct mac_ops *mac; const struct dma_ops *dma; };
struct stmmac_priv {
    struct mac_device_info *hw; struct phy_device *phydev; void *ioaddr, *mmcaddr;
    int lock, flow_ctrl, pause, eee_enabled, eee_active, synopsys_id;
    u32 tx_lpi_timer;
    struct { int eee, rmon; } dma_cap;
    struct { u32 pcs_link, pcs_duplex, pcs_speed, phy_eee_wakeup_error_n; } xstats;
    int mmc;
    struct { int (*calibration_init)(void *, struct phy_device *); } *plat;
#ifdef CONFIG_AMLOGIC_ETH_PRIVE
    bool calibration_open;
#endif
};
#ifdef CONFIG_AMLOGIC_ETH_PRIVE
#define SET_CALIBRATION_OPEN(v) (priv.calibration_open = (v))
#else
#define SET_CALIBRATION_OPEN(v) ((void)0)
#endif
struct net_device { struct stmmac_priv *priv; struct phy_device *phydev; bool up; const char *name; int stats; };
static struct { int stat_offset, sizeof_stat; } stmmac_gstrings_stats[1] = {
    { offsetof(struct stmmac_priv, tx_lpi_timer), sizeof(u32) } };
static struct { int stat_offset, sizeof_stat; } stmmac_mmc[1];
static void flow_ctrl(void *hw, int duplex, u32 fc, u32 pause) {}
static const struct mac_ops mac_ops = { NULL, NULL, flow_ctrl, NULL };
static const struct dma_ops dma_ops = { NULL };
static struct mac_device_info hw = { 0, 0, &mac_ops, &dma_ops };
static struct phy_device phy = { SUPPORTED_Pause | SUPPORTED_Asym_Pause, 1, 1 };
static int calibration_init(void *p, struct phy_device *d) { return 0; }
static struct { int (*calibration_init)(void *, struct phy_device *); } plat = { calibration_init };
static struct stmmac_priv priv = { &hw, &phy };
static struct net_device ndev = { &priv, &phy, true, "eth0" };
static int phy_calls;
static struct stmmac_priv *netdev_priv(struct net_device *d) { return d->priv; }
static bool netif_running(struct net_device *d) { return d->up; }
static void dwmac_mmc_read(void *a, int *m) {}
static int phy_ethtool_gset(struct phy_device *p, struct ethtool_cmd *c) { assert(p); phy_calls++; return 0; }
static int phy_ethtool_sset(struct phy_device *p, struct ethtool_cmd *c) { assert(p); phy_calls++; return 0; }
static int phy_start_aneg(struct phy_device *p) { assert(p); phy_calls++; return 0; }
static int phy_get_eee_err(struct phy_device *p) { assert(p); phy_calls++; return 0; }
static int phy_ethtool_get_eee(struct phy_device *p, struct ethtool_eee *e) { assert(p); phy_calls++; return 0; }
static int phy_ethtool_set_eee(struct phy_device *p, struct ethtool_eee *e) { assert(p); phy_calls++; return 0; }
static void stmmac_disable_eee_mode(struct stmmac_priv *p) {}
'''

ETHTOOL_CASES = r'''
int main(int argc, char **argv) {
    struct ethtool_cmd cmd = {0};
    struct ethtool_pauseparam pause = {0};
    struct ethtool_eee eee = {1};
    u64 data[4];
    assert(argc == 2);
    priv.dma_cap.eee = 1; priv.eee_enabled = 1;
    priv.plat = (void *)&plat; SET_CALIBRATION_OPEN(true);
    if (!strcmp(argv[1], "nophy")) {
        assert(!stmmac_check_if_running(&ndev));
        SET_CALIBRATION_OPEN(false);
        assert(stmmac_check_if_running(&ndev) == -EBUSY);
        /* A failed quiet reopen: running, so ethtool .begin allows the call, but no PHY. */
        priv.phydev = NULL; ndev.phydev = NULL;
        assert(stmmac_ethtool_getsettings(&ndev, &cmd) == -ENODEV);
        assert(stmmac_ethtool_setsettings(&ndev, &cmd) == -ENODEV);
        stmmac_get_pauseparam(&ndev, &pause);
        assert(!pause.rx_pause && !pause.tx_pause);
        pause.rx_pause = 1;
        assert(stmmac_set_pauseparam(&ndev, &pause) == -ENODEV && priv.flow_ctrl == FLOW_OFF);
        stmmac_get_ethtool_stats(&ndev, NULL, data);
        assert(stmmac_ethtool_op_get_eee(&ndev, &eee) == -ENODEV);
        assert(stmmac_ethtool_op_set_eee(&ndev, &eee) == -ENODEV);
        assert(!phy_calls);
    } else if (!strcmp(argv[1], "phy")) {
        assert(!stmmac_ethtool_getsettings(&ndev, &cmd) && !stmmac_ethtool_setsettings(&ndev, &cmd));
        priv.flow_ctrl = FLOW_RX | FLOW_TX;
        stmmac_get_pauseparam(&ndev, &pause);
        assert(pause.autoneg == 1 && pause.rx_pause && pause.tx_pause);
        assert(!stmmac_set_pauseparam(&ndev, &pause));
        stmmac_get_ethtool_stats(&ndev, NULL, data);
        assert(!stmmac_ethtool_op_get_eee(&ndev, &eee) && !stmmac_ethtool_op_set_eee(&ndev, &eee));
        assert(phy_calls == 6);
    } else if (!strcmp(argv[1], "noprive")) {
        /* Built without CONFIG_AMLOGIC_ETH_PRIVE: only the upstream running check applies. */
        SET_CALIBRATION_OPEN(false);
        assert(!stmmac_check_if_running(&ndev));
        ndev.up = false;
        assert(stmmac_check_if_running(&ndev) == -EBUSY);
    } else {
        return 2;
    }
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
                    'static u32 meson_calibration_mc(', 'static int meson_calibration_check(',
                    'static void meson_calibration_write(',
                    'static int meson_calibration_init(',
                    'static bool meson_calibration_stopped(', 'static void meson_calibration_reopen_done(',
                    'static int meson_calibration_reopen(', 'static int meson_calibration_switch(',
                    'static int meson_calibration_restore(', 'static void meson_calibration_retry(',
                    'static void meson_calibration_expire(', 'static ssize_t ce_calibration_show(',
                    'static ssize_t ce_calibration_store(',
                    'static int meson6_dwmac_resume(') if signature in meson) + SWITCHING_CASES
            ethtool = (root / 'stmmac_ethtool.c').read_text()
            programs['ethtool'] = ETHTOOL + ''.join(function(ethtool, signature) for signature in (
                'static int stmmac_check_if_running(',
                'static int stmmac_ethtool_getsettings(', 'static int stmmac_ethtool_setsettings(',
                'stmmac_get_pauseparam(struct', 'stmmac_set_pauseparam(struct',
                'static void stmmac_get_ethtool_stats(', 'static int stmmac_ethtool_op_get_eee(',
                'static int stmmac_ethtool_op_set_eee(')).replace(
                'stmmac_get_pauseparam(struct', 'static void stmmac_get_pauseparam(struct').replace(
                'stmmac_set_pauseparam(struct', 'static int stmmac_set_pauseparam(struct') + ETHTOOL_CASES
            programs['ethtool-noprive'] = programs['ethtool'].replace('#define CONFIG_AMLOGIC_ETH_PRIVE 1\n', '', 1)
            for name, text in programs.items():
                path = cls.directory / (label + '-' + name + '.c')
                path.write_text(text)
                binary = path.with_suffix('')
                # The no-PRIVE build must stay warning-free, like the W=1 kernel build.
                strict = ['-Wall', '-Werror=unused-variable'] if name == 'ethtool-noprive' else []
                built = subprocess.run(['cc', '-std=gnu11', '-Werror=implicit-function-declaration', *strict,
                                        str(path), '-o', str(binary)], capture_output=True, text=True)
                if built.returncode:
                    raise RuntimeError(f'{label}-{name} did not compile:\n{built.stderr}')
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

    def test_vendor_rx_banks_and_recovery(self):
        for case in ('allbanks', 'rxerrors', 'rxwatchdog', 'rxopen'):
            with self.subTest(case=case):
                self.check('switching', case)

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

    def test_first_open_with_phy_delay_falls_back_to_vendor_timing_on_every_open(self):
        self.check('switching', 'firstopen')

    def test_transient_mdio_error_keeps_accepted_timing_and_retries_reopen(self):
        self.check('switching', 'mdio')

    def test_transient_mdio_error_in_first_resume_reopen_keeps_accepted_timing(self):
        self.check('switching', 'resumemdio')

    def test_persistent_mdio_error_on_reopen_falls_back_to_vendor_timing(self):
        self.check('switching', 'mdiofallback')

    def test_normal_open_resets_reopen_retry_count_before_a_later_resume(self):
        self.check('switching', 'stalecount')

    def test_resume_of_a_stopped_interface_gets_a_fresh_retry_budget(self):
        self.check('switching', 'resumebudget')

    def test_pending_reopen_reports_phy_refused_timing(self):
        self.check('switching', 'pendingrefused')

    def test_pending_reopen_failure_does_not_stage_refused_timing(self):
        self.check('switching', 'pendingfail')

    def test_ethtool_queries_without_phy_during_pending_reopen_are_safe(self):
        self.check('ethtool', 'nophy')

    def test_ethtool_queries_with_phy_still_reach_phy(self):
        self.check('ethtool', 'phy', True)

    def test_ethtool_running_check_builds_without_amlogic_private_config(self):
        self.check('ethtool-noprive', 'noprive', True)

if __name__ == '__main__':
    unittest.main()
