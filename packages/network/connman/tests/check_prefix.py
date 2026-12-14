#!/usr/bin/env python3
"""Exercise ConnMan's patched address requests on an isolated Linux network.

Run with the patched ConnMan source directory. Requires a host C compiler,
iproute2, unprivileged user namespaces and a kernel with IFA_RT_PRIORITY.
"""

from pathlib import Path
import subprocess
import sys
import tempfile


source = Path(sys.argv[1]) / 'src'
inet = (source / 'inet.c').read_text()
config = (source / 'ipconfig.c').read_text()
service = (source.parent / 'include/service.h').read_text()


def block(text, start, end):
    pos = text.index(start)
    return text[pos:text.index(end, pos)]


# Use real ConnMan preference and netlink code. Only service discovery and
# settings are simulated. No target binary or running ConnMan is needed.
code = r'''
#include <arpa/inet.h>
#include <assert.h>
#include <errno.h>
#include <linux/rtnetlink.h>
#include <net/if.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <unistd.h>
#define DBG(...) ((void)0)
#define connman_error(...) ((void)0)
''' + block(service, 'enum connman_service_type {', '#define') + r'''
static unsigned int preferred[] = {
    CONNMAN_SERVICE_TYPE_ETHERNET, CONNMAN_SERVICE_TYPE_WIFI, 0
};
static int ethernet, wifi;
#define connman_setting_get_uint_list(k) preferred
#define __connman_service_lookup_from_index(i) (i)
static enum connman_service_type connman_service_get_type(int index) {
    if (index == ethernet) return CONNMAN_SERVICE_TYPE_ETHERNET;
    if (index == wifi) return CONNMAN_SERVICE_TYPE_WIFI;
    return CONNMAN_SERVICE_TYPE_VPN;
}
''' + block(config, 'static uint32_t ipv4_prefix_metric(',
            'int __connman_ipconfig_address_add(') + block(
                inet, '#define NLMSG_TAIL', 'int __connman_inet_modify_address(') + r'''
int main(int argc, char **argv) {
    assert(argc == 3);
    ethernet = if_nametoindex("wired");
    wifi = if_nametoindex("radio");
    assert(ethernet && wifi);
    if (!strcmp(argv[1], "wifi")) {
        preferred[0] = CONNMAN_SERVICE_TYPE_WIFI;
        preferred[1] = CONNMAN_SERVICE_TYPE_ETHERNET;
    } else if (!strcmp(argv[1], "none")) {
        preferred[0] = 0;
    }
    assert(ipv4_prefix_metric(0) == 0);
    int index = if_nametoindex(argv[2]);
    assert(index == ethernet || index == wifi);
    const char *addr = index == ethernet ? "192.0.2.6" : "192.0.2.7";
    return modify_address(RTM_NEWADDR, NLM_F_REPLACE | NLM_F_ACK,
                          index, AF_INET, addr, NULL, 24, NULL,
                          false, ipv4_prefix_metric(index)) != 0;
}
'''

cases = r'''
set -eu
for dev in wired radio; do
    ip link add "$dev" type dummy
    ip link set "$dev" up
done
check_route() {
    route=$(ip -4 route get 192.0.2.205)
    echo "$route"
    echo "$route" | grep -Fq "dev $1 src 192.0.2.$2"
}
# Reproduce the original tie without a preference.
"$1" none radio
"$1" none wired
check_route radio 7
# Updating an existing address also updates the connected route.
"$1" ethernet radio
check_route wired 6
for first in wired radio; do
    ip -4 addr flush dev radio
    ip -4 addr flush dev wired
    "$1" ethernet "$first"
    if [ "$first" = radio ]; then
        check_route radio 7
        "$1" ethernet wired
    else
        check_route wired 6
        "$1" ethernet radio
    fi
    check_route wired 6
    ip -4 route show dev radio | grep -q 'metric 1'
    ip -4 addr del 192.0.2.6/24 dev wired
    check_route radio 7
    "$1" ethernet wired
    check_route wired 6
done
"$1" wifi wired
"$1" wifi radio
check_route radio 7
test "$(ip -4 route show | wc -l)" = 2
'''

with tempfile.TemporaryDirectory() as temp:
    binary = Path(temp) / 'address'
    subprocess.run(['cc', '-std=gnu11', '-Wall', '-Werror', '-x', 'c', '-',
                    '-o', binary], input=code, text=True, check=True)
    subprocess.run(['unshare', '--user', '--map-root-user', '--net', 'sh',
                    '-ec', cases, 'prefix-route-test', binary], check=True)
print('IPv4 connected route preference and fallback: PASS')
