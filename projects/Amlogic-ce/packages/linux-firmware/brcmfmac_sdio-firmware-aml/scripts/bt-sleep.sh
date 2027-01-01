#!/bin/sh
# SPDX-License-Identifier: GPL-2.0-or-later
# Cleanly tear down Broadcom UART Bluetooth before mem suspend and
# hardware-reset/re-attach on resume to prevent BCM43752/AP6275S UART lockups.

SERVICE="brcmfmac_sdio-firmware-aml.service"
MARKER="/run/brcmfmac-bt-was-active"
TAG="brcmfmac-bt-sleep"

log() {
    logger -t "$TAG" "$*"
}

uptime_cs() {
    awk '{printf "%d", $1 * 100}' /proc/uptime
}

find_uart_hci() {
    for dev in /sys/class/bluetooth/hci*; do
        [ -e "$dev" ] || continue
        case "$(readlink -f "$dev/device" 2>/dev/null)" in
            */tty/ttyS1|*/ttyS1)
                basename "$dev"
                return 0
                ;;
        esac
    done
    return 1
}

find_bt_rfkill() {
    for rf in /sys/class/rfkill/rfkill*; do
        [ -r "$rf/name" ] || continue
        if [ "$(cat "$rf/name" 2>/dev/null)" = "bt-dev" ]; then
            cat "$rf/index" 2>/dev/null
            return 0
        fi
    done
    return 1
}

rfkill_bt_dev() {
    action="$1"
    idx="$(find_bt_rfkill || true)"
    [ -n "$idx" ] || return 0
    /usr/sbin/rfkill "$action" "$idx" >/dev/null 2>&1 || true
}

disconnect_adapter_peers() {
    hci="$1"
    [ -n "$hci" ] || return 0
    systemctl is-active --quiet bluetooth.service || return 0

    # Disconnect active peers on the UART adapter in parallel so LE devices
    # (e.g. remotes) receive LL_TERMINATE_IND before HCI teardown.
    hcitool -i "$hci" con 2>/dev/null \
        | awk '/([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}/ {print $3}' \
        | {
            while read -r mac; do
                [ -n "$mac" ] || continue
                dev_path="/org/bluez/${hci}/dev_$(printf '%s' "$mac" | tr ':' '_')"
                log "pre: disconnecting $mac on $hci"
                (busctl --auto-start=no --timeout=3 call org.bluez "$dev_path" \
                    org.bluez.Device1 Disconnect >/dev/null 2>&1 || true) &
            done
            wait
        }
}

do_pre() {
    if ! systemctl is-active --quiet "$SERVICE"; then
        # Preserve an existing marker left by a failed prior resume so the next
        # wake can still retry recovery.
        log "pre: $SERVICE not active, skipping"
        exit 0
    fi

    : > "$MARKER"
    hci="$(find_uart_hci || true)"
    if [ -n "$hci" ]; then
        disconnect_adapter_peers "$hci"
        hciconfig "$hci" down >/dev/null 2>&1 || true
    fi
    systemctl stop "$SERVICE" >/dev/null 2>&1 || true
    log "pre: stopped $SERVICE (hci=${hci:-none})"
}

wait_hci_ready() {
    bt_active=0
    systemctl is-active --quiet bluetooth.service && bt_active=1

    start_cs="$(uptime_cs)"
    deadline_cs=$((start_cs + 1200))
    hci_seen_cs=""
    power_nudged=0

    while :; do
        now_cs="$(uptime_cs)"
        hci="$(find_uart_hci || true)"
        if [ -n "$hci" ]; then
            [ -z "$hci_seen_cs" ] && hci_seen_cs="$now_cs"
            if [ "$bt_active" -eq 0 ]; then
                log "post: $hci attached after $(((now_cs - start_cs) * 10)) ms (bluetooth.service inactive)"
                return 0
            fi
            # Use busctl call (Properties.Get/Set) because systemd 255.4
            # get-property ignores --timeout and --auto-start.
            state="$(busctl --auto-start=no --timeout=2 call org.bluez \
                "/org/bluez/${hci}" org.freedesktop.DBus.Properties Get ss \
                org.bluez.Adapter1 Powered 2>/dev/null || true)"
            if [ "$state" = "v b true" ]; then
                now_cs="$(uptime_cs)"
                log "post: $hci ready and powered after $(((now_cs - start_cs) * 10)) ms"
                return 0
            fi
            now_cs="$(uptime_cs)"
            if [ "$power_nudged" -eq 0 ] && [ $((now_cs - hci_seen_cs)) -ge 300 ]; then
                log "post: nudging adapter $hci power on"
                busctl --auto-start=no --timeout=3 call org.bluez \
                    "/org/bluez/${hci}" org.freedesktop.DBus.Properties Set ssv \
                    org.bluez.Adapter1 Powered b true >/dev/null 2>&1 || true
                power_nudged=1
            fi
        fi
        now_cs="$(uptime_cs)"
        [ "$now_cs" -ge "$deadline_cs" ] && return 1
        sleep 0.2
    done
}

do_post() {
    if [ ! -f "$MARKER" ]; then
        log "post: no pre-suspend marker, skipping"
        exit 0
    fi
    rm -f "$MARKER"

    # Ensure bt-dev rfkill transitions 1->0 so bt_device_on() pulses BT_REG_ON.
    rfkill_bt_dev block
    systemctl start "$SERVICE" >/dev/null 2>&1 || true

    if wait_hci_ready; then
        exit 0
    fi

    # One retry if hciattach failed to sync or exited.
    log "post: UART hci not ready after first start, retrying $SERVICE"
    systemctl stop "$SERVICE" >/dev/null 2>&1 || true
    rfkill_bt_dev block
    systemctl start "$SERVICE" >/dev/null 2>&1 || true

    if ! wait_hci_ready; then
        if ! systemctl is-active --quiet "$SERVICE"; then
            : > "$MARKER"
        fi
        log "post: WARNING UART hci not powered after retry"
    fi
}

case "$1" in
    pre)
        do_pre
        ;;
    post)
        do_post
        ;;
    rfkill-block)
        rfkill_bt_dev block
        ;;
    rfkill-unblock)
        rfkill_bt_dev unblock
        ;;
    *)
        echo "Usage: $0 {pre|post|rfkill-block|rfkill-unblock}" >&2
        exit 2
        ;;
esac
exit 0
