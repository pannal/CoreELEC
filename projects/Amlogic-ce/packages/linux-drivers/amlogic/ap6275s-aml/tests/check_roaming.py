#!/usr/bin/env python3
"""Check AP6275S roaming ownership before wpa_supplicant opens the interface."""

from pathlib import Path
import sys

from check_source import function, run_c


source = Path(sys.argv[1]) / 'bcmdhd.101.10.591.x'
config = (source / 'dhd_config.c').read_text()
attach = function((source / 'dhd_linux.c').read_text(), 'dhd_attach')
assert (attach.index('dhd_conf_preinit') < attach.index('dhd_update_fw_nv_path')
        < attach.index('wl_cfg80211_attach'))
assert 'conf->roam_off = 1;' in function(config, 'dhd_conf_preinit')
setup = function((source / 'wl_cfg80211.c').read_text(), 'wl_setup_wiphy')
start = setup.index('if (fw_ap_select ||')
end = setup.index('#endif', start)
assert end < setup.index('wiphy_register(')
assert setup.count('WIPHY_FLAG_SUPPORTS_FW_ROAM') == 1

# Supply an in-memory board file. Stop if the early pass reaches any other
# configuration handlers, which run later during firmware initialization.
parser = function(config, 'dhd_conf_parse_config')
loop = parser[parser.index('while (start_pos < len)'):parser.index('if (dhd_conf_read_log_level')]
run_c('AP6275S host selection, board overrides and other chip defaults', r'''
#include <assert.h>
#include <stdbool.h>
#include <stdlib.h>
#include <string.h>
#define BCM43752_CHIP_ID 0xaae8
#define TRUE true
#define FALSE false
#define CONFIG_ERROR(...) ((void)0)
#define CONFIG_MSG(...) ((void)0)
#define MAXSZ_BUF 4096
#define simple_strtol strtol
#define bcmstrstr strstr
#define WIPHY_FLAG_SUPPORTS_FW_ROAM 1
struct dhd_conf {
    uint chip, chiprev, roam_off, roam_off_suspend;
    int roam_trigger[2], roam_scan_period, roam_delta[2], fullroamperiod, wbtext;
};
struct dhd_info { char *conf_path; };
typedef struct { struct dhd_conf *conf; struct dhd_info *info; } dhd_pub_t;
static bool wl_reassoc_support;
/* The vendor tokenizer compares uint pick_column with int picklen. */
#pragma GCC diagnostic push
#pragma GCC diagnostic ignored "-Wsign-compare"
static uint
''' + function(config, 'pick_config_vars') + r'''
#pragma GCC diagnostic pop
static bool
''' + function(config, 'dhd_conf_read_chiprev') + r'''
static bool
''' + function(config, 'dhd_conf_read_roam_params') + r'''
static int dhd_conf_parse_config(dhd_pub_t *dhd, char *bufp, bool roam_only) {
    char pick[MAXSZ_BUF], *pch;
    int chip_match = -1;
    uint len = strlen(bufp), start_pos = 0, end_pos, len_param;
''' + loop + r'''
        assert(false);
    }
    return 0;
}
static bool
''' + function(config, 'dhd_conf_advertise_fw_roam') + r'''
static bool advertised(uint chip, uint rev, bool fw_ap_select, char *board) {
    struct dhd_conf conf = {.chip = chip, .chiprev = rev, .roam_off = 1};
    struct dhd_info info = {.conf_path = board};
    dhd_pub_t pub = {&conf, &info}, *dhd = &pub;
    struct wiphy { unsigned flags; } phy = {0};
    struct wireless_dev { struct wiphy *wiphy; } dev = {&phy}, *wdev = &dev;
''' + setup[start:end] + r'''
    assert(conf.roam_scan_period == 0);
    return phy.flags & WIPHY_FLAG_SUPPORTS_FW_ROAM;
}
int main(void) {
    assert(!advertised(0xaae8, 2, false, ""));
    assert(!advertised(0xaae8, 2, false, "ccode=AU\nroam_scan_period=10\n#roam_off=0\n"));
    assert(advertised(0xaae8, 2, false, "roam_off=0\r\n"));
    assert(!advertised(0xaae8, 2, false, "roam_off=0\nroam_off=1\n"));
    assert(!advertised(0xaae8, 2, false, "chip=0xaae8, rev=4\nroam_off=0\n"));
    assert(advertised(0xaae8, 2, false, "chip=0xaae8, rev=2\nroam_off=0\n"));
    assert(advertised(0xaae8, 2, true, ""));
    assert(advertised(0xaae8, 4, false, ""));
    assert(advertised(0x4359, 2, false, ""));
}
''')
