# SPDX-License-Identifier: GPL-2.0-or-later
"""Native calibration policy; hardware writes use the versioned driver ABI."""

import errno
import ipaddress
import json
import logging
import math
import os
from pathlib import Path
import re
import secrets
import select
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time

BACKEND = 'am6b-rtl8211f-v1'
PROFILE_DIR = Path('/storage/.config/ethernet-calibration')
NET_ROOT = Path('/sys/class/net')
DT_ROOT = Path('/sys/firmware/devicetree/base')
MIN_BPS = 800_000_000
MAX_LAN_TRAFFIC_SECONDS = 320
MAX_LAN_TRAFFIC_BYTES = 48 * 1024 ** 3
MAX_VERIFICATION_ATTEMPTS = 2
# iperf3 serves one test at a time; wait briefly for another client to finish.
SERVER_BUSY_RETRIES = 2
SERVER_BUSY_WAIT_SECONDS = 2
MAX_JOB_SECONDS = 1500
MIN_HEALTH_BYTES = 64 * 1024 ** 2
PUBLIC_RATE = 10_000_000
PUBLIC_SECONDS = 20
PUBLIC_PAYLOAD = 25_000_000
PUBLIC_MAX_BYTES = 32 * 1024 ** 2
PUBLIC_REPAIR_MAX_BYTES = 256 * 1024 ** 2
PUBLIC_REPAIR_MAX_SECONDS = 1200
HTTPS_BACKEND = 'cloudflare_https'
HTTPS_HOST = 'speed.cloudflare.com'
LEGACY_HTTPS_BACKEND = 'cloudflare_https_experimental'
HTTPS_ENDPOINT = f'https://{HTTPS_HOST}/__down'
SHARE_BACKEND = 'share'
SHARE_KIND = 'share_receive_checked'
MIN_SHARE_BPS = 200_000_000
SHARE_SCREEN_BYTES = 64 * 1024 ** 2
SHARE_SCREEN_SECONDS = 15
SHARE_VERIFY_SECONDS = 30
SHARE_CLIENT_TIMEOUT = 5
# Slow results without packet errors describe the server or its network path, not this device.
SLOW_PATH = 'The server, or the network between it and this device, may be slower than gigabit'
# The PHY reports a few CRC errors while the link trains, even at good timings.
LINK_SETTLE_SECONDS = 1.5
# Health ignores CRC in any sample window that began within this time after link-up.
HEALTH_SETTLE_SECONDS = 5
# After a reconnect during a check of the current timing, wait as long as health sampling does.
RECONNECT_SETTLE_SECONDS = HEALTH_SETTLE_SECONDS
# The last healthy verdict survives restarts in the profile directory as health.json.
HEALTH_RECORD = 'health'
HEALTH_PERSIST_SECONDS = 600
HEALTH_RETRY_SECONDS = 60
HEALTH_VERDICT_KEYS = ('state', 'window_seconds', 'crc_delta', 'rx_bytes', 'measured_at')
# Large echoes give every candidate receive traffic even while the share's TCP is backed off.
SHARE_PING_COUNT = 100
SHARE_PING_BYTES = 1400
SHARE_PING_INTERVAL = 0.02
SHARE_PING_MIN_REPLIES = 90
SHARE_RESUME_SECONDS = 60
SHARE_RESUME_BYTES = 4 * 1024 ** 2
SHARE_BASELINE_WAIT_SECONDS = 60
# Screen every timing, highest first.
TIMING_BANKS = (0, 16, 32, 48)
# A full sweep takes ~15 min on hardware (bad timings ~27 s each for failed link/DHCP
# recovery, good ~14 s) plus ~45 s per verification and a retry; ~17 min worst seen.
# Stay under the settings add-on's 30 min share-reader limit.
SHARE_MAX_JOB_SECONDS = 25 * 60


class CalibrationError(Exception):
    reason = None

    def __init__(self, message='', reason=None):
        super().__init__(message)
        if reason is not None:
            self.reason = reason


class Cancelled(CalibrationError):
    pass


class Inconclusive(CalibrationError):
    def __init__(self, message='', reason=None, *, speed=None):
        super().__init__(message, reason)
        self.speed = speed


class CandidateError(CalibrationError):
    """One timing failed; reason is 'timeout', 'slow', 'link' or None, bps is set when slow."""
    bps = None

    def __init__(self, message='', reason=None, bps=None, direction=None):
        super().__init__(message, reason)
        self.direction = direction
        if bps is not None:
            self.bps = bps


class CRCError(CandidateError):
    pass


class RecoveryTimeout(CalibrationError):
    pass


class ServerBusy(Exception):
    pass


def endpoint(address, port, public=False, consent=False):
    try:
        parsed = ipaddress.IPv4Address(address)
    except (ipaddress.AddressValueError, TypeError) as error:
        raise CalibrationError('Enter a valid IPv4 server address') from error
    if type(port) is not int or not 1 <= port <= 65535:
        raise CalibrationError('Server port must be between 1 and 65535')
    if parsed.is_loopback or parsed.is_multicast or parsed.is_unspecified or parsed.is_link_local:
        raise CalibrationError('This address is not a traffic test server')
    if parsed.is_global and not (public and consent):
        raise CalibrationError('Public traffic requires explicit permission and cost acknowledgement')
    if public and not consent:
        raise CalibrationError('Public traffic requires explicit permission and cost acknowledgement')
    return str(parsed), port


def onboard_route(route, name):
    fields = route.split()
    return (bool(fields) and fields[0] != 'local' and 'dev' in fields and
            fields.index('dev') + 1 < len(fields) and
            fields[fields.index('dev') + 1] == name)


def icmp_checksum(data):
    if len(data) % 2:
        data += b'\0'
    total = sum(struct.unpack('!%dH' % (len(data) // 2), data))
    total = (total >> 16) + (total & 0xffff)
    total += total >> 16
    return ~total & 0xffff


def icmp_burst(address, device, cancel, count=SHARE_PING_COUNT, size=SHARE_PING_BYTES,
               interval=SHARE_PING_INTERVAL):
    """Send large echo requests through one device; return how many intact replies came back."""
    ident = secrets.randbelow(0xffff) + 1
    payload = secrets.token_bytes(size)
    replies = set()
    with socket.socket(socket.AF_INET, socket.SOCK_RAW, socket.IPPROTO_ICMP) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, device.encode() + b'\0')
        sock.setblocking(False)
        sent = 0
        next_send = time.monotonic()
        deadline = next_send + count * interval + 1
        while True:
            if cancel.is_set():
                raise Cancelled('Calibration cancelled')
            now = time.monotonic()
            if now >= deadline:
                return len(replies)
            if sent < count and now >= next_send:
                header = struct.pack('!BBHHH', 8, 0, 0, ident, sent)
                header = struct.pack('!BBHHH', 8, 0, icmp_checksum(header + payload), ident, sent)
                try:
                    sock.sendto(header + payload, (address, 0))
                except OSError:
                    pass
                sent += 1
                next_send = now + interval
            wake = next_send if sent < count else deadline
            readable, _, _ = select.select([sock], [], [], max(0, min(wake, deadline) - now))
            while readable:
                try:
                    packet = sock.recv(65535)
                except (BlockingIOError, InterruptedError):
                    break
                icmp = packet[(packet[0] & 15) * 4:]
                if len(icmp) >= 8:
                    kind, _, _, echo_ident, sequence = struct.unpack('!BBHHH', icmp[:8])
                    if kind == 0 and echo_ident == ident and icmp[8:] == payload:
                        replies.add(sequence)


def choose_window(clean, previous=None):
    windows = []
    for base in TIMING_BANKS:
        start = None
        for index in range(base, base + 17):
            if index < base + 16 and index in clean:
                if start is None:
                    start = index
            elif start is not None:
                windows.append((start, index - 1))
                start = None
    if not windows:
        raise Inconclusive('No timing passed the traffic test; nothing was changed',
                           reason='no_window')
    windows.sort(key=lambda pair: (
        -(pair[1] - pair[0] + 1),
        not (previous is not None and pair[0] <= previous <= pair[1]),
        pair[0]))
    start, end = windows[0]
    chosen = previous if end - start < 2 and previous in range(start, end + 1) else (start + end) // 2
    return chosen, [start, end]


def counter_delta(before, after):
    if before.get('generation') != after.get('generation'):
        raise CalibrationError('Ethernet was reopened/reset during measurement')
    if (before.keys() != after.keys() or
            any(value < 0 or after[key] < value for key, value in before.items())):
        raise CalibrationError('Network counters reset; measurement is inconclusive')
    return {key: after[key] - value for key, value in before.items()}


def verify_measurement(result, before, after, reverse, seconds):
    try:
        if not isinstance(result, dict):
            raise ValueError('Invalid iperf3 document')
        if result.get('error'):
            raise CalibrationError('Traffic server did not complete the test')
        end = result['end']
        received = end['sum_received']
        sent = end['sum_sent']
        bps = received['bits_per_second']
        payload = received['bytes'] if reverse else sent['bytes']
        duration = received['seconds']
        # In reverse mode the sender is the server; Windows iperf3 omits its retransmits.
        # Retransmits are recorded only: healthy Linux senders retransmit during slow start.
        retransmits = sent.get('retransmits', 0) if reverse else sent['retransmits']
        numbers = (bps, payload, duration, retransmits)
        if any(type(value) not in (int, float) or not math.isfinite(value) or value < 0
               for value in numbers):
            raise ValueError('Invalid measurement values')
    except (KeyError, TypeError, ValueError) as error:
        raise CalibrationError('Malformed or incomplete iperf3 measurement') from error
    delta = counter_delta(before, after)
    if any(value for key, value in delta.items() if key.startswith('crc:')):
        raise CRCError('New Ethernet CRC corruption during traffic')
    if duration < seconds * 0.9:
        raise CandidateError('Traffic stopped after %.1f of %d seconds' % (duration, seconds),
                             reason='timeout')
    if bps < MIN_BPS:
        logging.getLogger('ethernet-calibration').info(
            'iPerf3 %ds %s: %d Mbit/s, TCP retransmits %s, no new Ethernet CRC errors',
            seconds, 'download' if reverse else 'upload', bps // 1_000_000,
            sent.get('retransmits', 'unavailable'))
        raise CandidateError('%s reached %d Mbit/s without new CRC errors. Calibration needs %d Mbit/s'
                             % ('Download' if reverse else 'Upload', bps // 1_000_000,
                                MIN_BPS // 1_000_000), reason='slow', bps=bps,
                             direction='receive' if reverse else 'send')
    if payload < MIN_BPS * seconds * 0.9 / 8:
        raise CalibrationError('Insufficient traffic payload; measurement is inconclusive')
    if delta['rx_bytes' if reverse else 'tx_bytes'] < payload * 0.9:
        raise CalibrationError('Traffic did not traverse the selected onboard adapter')
    return {'bps': bps, 'bytes': payload, 'seconds': duration,
            'retransmits': retransmits, 'crc_delta': 0}


def read_json(path):
    if path.stat().st_size > 64 * 1024:
        raise CalibrationError('Profile is too large')
    with path.open() as stream:
        result = json.load(stream)
    if not isinstance(result, dict):
        raise CalibrationError('Invalid calibration profile document')
    return result


def validate_profile(profile, identity, maximum=63):
    if (not isinstance(profile, dict) or type(profile.get('schema')) is not int or
            profile.get('schema') not in (1, 2, 3, 4, 5)):
        raise CalibrationError('Unsupported calibration profile schema')
    if profile.get('identity') != identity:
        raise CalibrationError('Saved profile no longer matches the adapter/backend; recalibrate')
    index = profile.get('index')
    if type(index) is not int or not 0 <= index <= maximum:
        raise CalibrationError('Invalid saved timing index')
    if profile['schema'] == 5:
        validate_share_profile(profile)
        return index
    if profile['schema'] == 3:
        stamp = profile.get('manually_set_at')
        if (profile.get('kind') != 'manual_unverified' or
                type(stamp) not in (int, float) or not math.isfinite(stamp) or stamp <= 0 or
                any(key in profile for key in ('verification', 'verified_at', 'window'))):
            raise CalibrationError('Invalid manually configured profile; no verification may be claimed')
        return index
    if profile['schema'] in (2, 4):
        validate_public_profile(profile)
        return index
    if profile.get('kind') not in (None, 'lan_gigabit'):
        raise CalibrationError('Unsupported gigabit profile type')
    tests = profile.get('verification')
    if not isinstance(tests, dict):
        raise CalibrationError('Saved profile has no verification evidence')
    window = profile.get('window')
    narrow = False
    if window is not None:
        if (not isinstance(window, list) or len(window) != 2 or
                any(type(value) is not int for value in window) or
                not 0 <= window[0] <= index <= window[1] <= 63 or
                window[0] // 16 != window[1] // 16):
            raise CalibrationError('Invalid saved timing window')
        narrow = window[1] - window[0] < 2
    rounds = tests.get('rounds')
    if narrow or rounds is not None:
        if (not isinstance(rounds, list) or len(rounds) != (2 if narrow else 1) or
                any(not isinstance(item, dict) for item in rounds) or
                any(tests.get(direction) != rounds[-1].get(direction)
                    for direction in ('send', 'receive'))):
            raise CalibrationError('Saved profile lacks required repeated verification')
    for measurement in [tests] + (rounds or []):
        for direction in ('send', 'receive'):
            evidence = measurement.get(direction)
            if not isinstance(evidence, dict):
                raise CalibrationError('Saved profile has incomplete verification evidence')
            try:
                values = [evidence[key] for key in ('bps', 'bytes', 'seconds', 'retransmits', 'crc_delta')]
                if any(type(value) not in (int, float) or not math.isfinite(value) or value < 0
                       for value in values):
                    raise ValueError('Invalid evidence')
                # Retransmits are recorded evidence, not a criterion (see verify_measurement).
                if (evidence['bps'] < MIN_BPS or evidence['seconds'] < 27 or
                        evidence['bytes'] < MIN_BPS * 27 / 8 or evidence['crc_delta'] != 0):
                    raise ValueError('Unverified profile')
            except (KeyError, TypeError, ValueError) as error:
                raise CalibrationError('Saved profile failed verification criteria') from error
    return index


def validate_share_profile(profile):
    """Receive-only evidence from reading the user's own network share."""
    try:
        if profile.get('kind') != SHARE_KIND:
            raise ValueError('Unsupported share profile type')
        index, window = profile['index'], profile['window']
        if (not isinstance(window, list) or len(window) != 2 or
                any(type(value) is not int for value in window) or
                not 0 <= window[0] <= index <= window[1] <= 63 or
                window[0] // 16 != window[1] // 16):
            raise ValueError('Invalid share timing window')
        stamp = profile.get('verified_at')
        if type(stamp) not in (int, float) or not math.isfinite(stamp) or stamp <= 0:
            raise ValueError('Invalid share verification timestamp')
        rounds = profile['verification']['rounds']
        narrow = window[1] - window[0] < 2
        if not isinstance(rounds, list) or len(rounds) != (2 if narrow else 1):
            raise ValueError('Share profile lacks required repeated verification')
        generations = []
        for evidence in rounds:
            values = [evidence[key] for key in ('bps', 'seconds', 'rx_bytes', 'client_bytes', 'crc_delta')]
            if any(type(value) not in (int, float) or not math.isfinite(value) for value in values):
                raise ValueError('Invalid share evidence')
            if any(type(evidence[key]) is not int for key in
                   ('rx_bytes', 'client_bytes', 'crc_delta', 'index', 'generation')):
                raise ValueError('Invalid share counter provenance')
            if (not SHARE_VERIFY_SECONDS * .9 <= evidence['seconds'] <= SHARE_VERIFY_SECONDS * 1.2 or
                    evidence['crc_delta'] != 0 or evidence['index'] != index or
                    evidence['generation'] < 0 or evidence['bps'] < MIN_SHARE_BPS or
                    abs(evidence['bps'] - evidence['rx_bytes'] * 8 / evidence['seconds']) > 1 or
                    evidence['client_bytes'] < MIN_SHARE_BPS * evidence['seconds'] / 8 * .9 or
                    evidence['rx_bytes'] < evidence['client_bytes'] * .9 or
                    not isinstance(evidence.get('interface'), str)):
                raise ValueError('Share verification criteria were not met')
            generations.append(evidence['generation'])
        if narrow and generations[1] <= generations[0]:
            raise ValueError('Share verification did not re-apply the timing')
    except (KeyError, TypeError, ValueError) as error:
        raise CalibrationError('Saved share profile failed verification criteria') from error


def validate_public_profile(profile):
    if profile.get('kind') != 'public_error_checked':
        raise CalibrationError('Unsupported reduced-evidence profile type')
    try:
        rounds = profile['verification']['rounds']
        if not isinstance(rounds, list) or len(rounds) != 2:
            raise ValueError('Two public verification rounds are required')
        https = profile['schema'] == 4
        if https and profile.get('traffic_backend') not in (HTTPS_BACKEND, LEGACY_HTTPS_BACKEND):
            raise ValueError('Unsupported HTTPS profile backend')
        if https and (type(profile.get('verified_at')) not in (int, float) or
                      not math.isfinite(profile['verified_at']) or profile['verified_at'] <= 0):
            raise ValueError('Invalid HTTPS verification timestamp')
        generations = []
        for evidence in rounds:
            rate_key = 'application_bps' if https else 'bps'
            values = [evidence[key] for key in (rate_key, 'bytes', 'seconds', 'rx_bytes', 'crc_delta')]
            if any(type(value) not in (int, float) or not math.isfinite(value) for value in values):
                raise ValueError('Invalid public evidence')
            if any(type(evidence[key]) is not int for key in
                   ('bytes', 'rx_bytes', 'crc_delta', 'index', 'generation')):
                raise ValueError('Invalid public counter provenance')
            if (not 18 <= evidence['seconds'] <= 21 or
                    not 20_000_000 <= evidence['bytes'] <= PUBLIC_MAX_BYTES or
                    not PUBLIC_RATE * .8 <= evidence[rate_key] <= PUBLIC_RATE * 1.2 or
                    abs(evidence[rate_key] - evidence['bytes'] * 8 / evidence['seconds']) > 1 or
                    evidence['rx_bytes'] < evidence['bytes'] * .9 or evidence['crc_delta'] != 0 or
                    evidence['interface'] != 'eth0' or evidence['index'] != profile['index'] or
                    type(evidence['generation']) is not int or evidence['generation'] < 0):
                raise ValueError('Public verification criteria were not met')
            if https:
                if (evidence.get('backend') != profile['traffic_backend'] or
                        evidence.get('endpoint') != HTTPS_ENDPOINT or
                        evidence.get('tls_verified') is not True or
                        evidence.get('tls_version') not in ('TLSv1.2', 'TLSv1.3') or
                        not isinstance(evidence.get('certificate_sha256'), str) or
                        re.fullmatch('[0-9a-f]{64}', evidence['certificate_sha256']) is None or
                        type(evidence.get('http_status')) is not int or evidence['http_status'] != 200 or
                        type(evidence.get('requested_bytes')) is not int or
                        evidence['requested_bytes'] != PUBLIC_PAYLOAD or evidence['bytes'] != PUBLIC_PAYLOAD or
                        evidence.get('pacing') != 'application_read' or
                        evidence.get('pacing_bps') != PUBLIC_RATE or
                        evidence.get('wire_rate_limited') is not False or
                        evidence.get('wire_bytes_capped') is not False or 'bps' in evidence):
                    raise ValueError('Invalid HTTPS evidence or rate-cap claim')
                framing = evidence.get('framing')
                if (framing not in ('content_length', 'chunked') or
                        (framing == 'content_length' and (
                            type(evidence.get('declared_bytes')) is not int or
                            evidence['declared_bytes'] != PUBLIC_PAYLOAD)) or
                        (framing == 'chunked' and evidence.get('declared_bytes') is not None)):
                    raise ValueError('Invalid exact HTTPS payload framing')
                tcp_bytes, tcp_seconds = evidence.get('tcp_unique_received_bytes'), evidence.get('tcp_progress_seconds')
                if (type(tcp_bytes) is not int or not PUBLIC_PAYLOAD * .9 <= tcp_bytes <= PUBLIC_MAX_BYTES + 512*1024 or
                        type(tcp_seconds) not in (int, float) or not math.isfinite(tcp_seconds) or
                        not 18 <= tcp_seconds <= 21):
                    raise ValueError('HTTPS lacks sustained fresh transport evidence')
            source = ipaddress.IPv4Address(evidence['source'])
            if source.is_loopback or source.is_unspecified or source.is_multicast or source.is_link_local:
                raise ValueError('Invalid onboard source address')
            generations.append(evidence['generation'])
        if generations[1] <= generations[0]:
            raise ValueError('Public verification did not re-apply the timing')
    except (KeyError, TypeError, ValueError) as error:
        raise CalibrationError('Saved public profile failed repeated error-check criteria') from error


class ProfileStore:
    def __init__(self, directory=PROFILE_DIR):
        self.directory = Path(directory)

    def load(self, name='active'):
        path = self.directory / (name + '.json')
        if not path.exists():
            return None
        try:
            return read_json(path)
        except (OSError, ValueError) as error:
            raise CalibrationError('Cannot read saved calibration profile') from error

    def replace(self, name, profile):
        self.replace_bytes(name, json.dumps(profile, allow_nan=False).encode())

    def replace_bytes(self, name, content):
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.directory, 0o700)
        fd, temporary = tempfile.mkstemp(prefix='.profile-', dir=self.directory)
        try:
            with os.fdopen(fd, 'wb') as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.directory / (name + '.json'))
            self.sync()
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def sync(self):
        fd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def remove_active(self):
        self.remove('active')

    def remove(self, name):
        path = self.directory / (name + '.json')
        if path.exists():
            path.unlink()
            self.sync()

    def snapshot(self):
        result = {}
        for name in ('active', 'previous'):
            path = self.directory / (name + '.json')
            content = None
            if path.exists():
                with path.open('rb') as stream:
                    content = stream.read(64 * 1024 + 1)
                if len(content) > 64 * 1024:
                    raise CalibrationError('Profile is too large for safe rollback; '
                                           'back up and remove the oversized file manually')
            result[name] = content
        return result

    def restore(self, snapshot):
        for name, content in snapshot.items():
            path = self.directory / (name + '.json')
            if content is None:
                if path.exists():
                    path.unlink()
                    self.sync()
            else:
                current = None
                if path.exists():
                    with path.open('rb') as stream:
                        current = stream.read(len(content) + 1)
                if current != content:
                    self.replace_bytes(name, content)

    def save(self, profile, identity, accept, apply_first=False, commit=None, maximum=63):
        """Save profile, keeping the last distinct valid timing as the rollback slot.

        With apply_first the driver change is made and checked before any file is
        replaced, so an interrupted save never leaves an unconfirmed timing for boot.
        """
        index = validate_profile(profile, identity, maximum)
        snapshot = self.snapshot()
        previous = self.load()
        older = self.load('previous')
        if profile['schema'] == 3:
            for existing in (previous, older):
                if existing is not None:
                    validate_profile(existing, identity)

        def valid_index(value):
            if value is None:
                return None
            try:
                return validate_profile(value, identity, maximum)
            except CalibrationError:
                return None

        active_index = valid_index(previous)
        older_index = valid_index(older)
        if previous is None or active_index == index:
            # Reconfirming the same timing: the active file is not a distinct fallback.
            rotate = False
        elif active_index is None:
            rotate = older_index is None
        else:
            rotate = not (previous.get('kind') in ('public_error_checked', 'manual_unverified', SHARE_KIND) and
                          older is not None and older.get('schema') == 1 and
                          older_index is not None and older_index != index)
        try:
            if apply_first:
                accept()
            if rotate:
                self.replace_bytes('previous', snapshot['active'])
            self.replace('active', profile)
            if not apply_first:
                accept()
            if commit is not None:
                commit()
        except (OSError, CalibrationError):
            self.restore(snapshot)
            raise


def run_command(arguments, timeout=5, cancel=None, allow_failure=False, poll=None):
    process = subprocess.Popen(arguments, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               start_new_session=True)
    deadline = time.monotonic() + timeout
    try:
        while True:
            if cancel is not None and cancel.is_set():
                raise Cancelled('Calibration cancelled')
            if time.monotonic() >= deadline:
                if arguments[0] == 'iperf3':
                    raise CandidateError('Traffic timed out at this timing candidate',
                                         reason='timeout')
                raise CalibrationError('Network diagnostic command timed out')
            try:
                out, err = process.communicate(timeout=min(0.2, max(0.01, deadline - time.monotonic())))
                break
            except subprocess.TimeoutExpired:
                if poll is not None:
                    poll()
                continue
        if len(out) > 1024 * 1024 or len(err) > 64 * 1024:
            raise CalibrationError('Traffic command returned excessive output')
        if process.returncode and not allow_failure:
            raise CalibrationError('Network command failed: ' + arguments[0])
        return out.decode('utf-8', errors='strict')
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.communicate(timeout=1)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate()


def timing_limit(adapter):
    # ABI 1 originally supported only the two banks without PHY RX delay.
    value = getattr(adapter, 'max_index', 31)
    return 63 if type(value) is int and value == 63 else 31


class Adapter:
    def __init__(self, root):
        self.root = Path(root)
        self.name = self.root.name
        self.control = self.root / 'ce_calibration'
        self.identity = self.read_identity()

    def capabilities(self):
        result = json.loads(self.control.read_text())
        if not isinstance(result, dict) or result.get('abi') != 1 or result.get('backend') != BACKEND:
            raise CalibrationError('Unsupported Ethernet calibration backend')
        return result

    def read_identity(self):
        self.max_index = self.capabilities().get('max_index', 31)
        model = (DT_ROOT / 'model').read_bytes().rstrip(b'\0').decode()
        dt_id = (DT_ROOT / 'amlogic-dt-id').read_bytes().rstrip(b'\0').decode()
        if model != 'UGOOS AM6B' or dt_id != 'g12b_AM6b_b4g':
            raise CalibrationError('Unsupported board identity')
        return {'backend': BACKEND, 'abi': 1, 'model': model, 'dt_id': dt_id,
                'mac': (self.root / 'address').read_text().strip(),
                'phy_id': '0x001cc916'}

    def write(self, command):
        with self.control.open('w') as stream:
            stream.write(command + '\n')

    def link_ready(self):
        return ((self.root / 'carrier').read_text().strip() == '1' and
                (self.root / 'speed').read_text().strip() == '1000' and
                (self.root / 'duplex').read_text().strip() == 'full')

    def carrier_changes(self):
        return int((self.root / 'carrier_changes').read_text())

    def link_state(self):
        """Carrier and speed for status; an admin-down interface reads as no link."""
        try:
            if (self.root / 'carrier').read_text().strip() != '1':
                return {'carrier': False, 'speed_mbps': None}
            speed = int((self.root / 'speed').read_text().strip())
        except (OSError, ValueError):
            return {'carrier': False, 'speed_mbps': None}
        return {'carrier': True, 'speed_mbps': speed if speed > 0 else None}

    def address(self):
        import fcntl
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
                result = fcntl.ioctl(probe.fileno(), 0x8915,
                                     struct.pack('256s', self.name.encode('ascii')))
        except OSError as error:
            raise CalibrationError('Onboard IPv4 address is unavailable; configure a manual '
                                   'address in Network settings if DHCP cannot complete') from error
        return socket.inet_ntoa(result[20:24])

    def link_problem(self):
        """Describe a link that is not 1 Gb/s full duplex, as observed."""
        try:
            if (self.root / 'carrier').read_text().strip() != '1':
                return 'no Ethernet link'
            speed = (self.root / 'speed').read_text().strip()
            duplex = (self.root / 'duplex').read_text().strip()
        except OSError:
            return 'Ethernet link status could not be read'
        if not speed.isdigit() or int(speed) <= 0:
            return 'Ethernet link speed is not known yet'
        return ('Ethernet is connected at %s Mb/s%s; calibration needs 1 Gb/s full duplex'
                % (speed, ' half duplex' if duplex == 'half' else ''))

    def not_ready(self, address=None, require_address=False):
        """Why the link cannot carry a test yet, as observed; None when it is ready."""
        try:
            ready = self.link_ready()
        except OSError:
            return 'Ethernet link status could not be read'
        if not ready:
            return self.link_problem()
        if address is None and not require_address:
            return None
        try:
            current = self.address()
        except CalibrationError:
            current = '0.0.0.0'
        if current == '0.0.0.0':
            return ('Ethernet has no IPv4 address yet; if DHCP cannot complete, set a manual '
                    'address in Network settings')
        if address is not None and current != address:
            return 'the Ethernet IPv4 address changed from %s to %s' % (address, current)
        return None

    def wait_ready(self, cancel, address=None, poll=None, require_address=False):
        deadline = time.monotonic() + 20
        problem = 'Ethernet link status could not be read'
        while time.monotonic() < deadline:
            if cancel.wait(0.2):
                raise Cancelled('Calibration cancelled')
            if poll is not None:
                poll()
            try:
                problem = self.not_ready(address, require_address)
            except (OSError, CalibrationError) as error:
                problem = str(error)
                continue
            if problem is None:
                return
        # Report what was observed; a slow or address-less link is not a cable fault.
        raise CandidateError('Ethernet was not ready within 20 seconds: %s' % problem,
                             reason='link')

    def counters(self):
        result = {key: int((self.root / 'statistics' / key).read_text())
                  for key in ('rx_bytes', 'tx_bytes', 'rx_packets')}
        result['generation'] = self.capabilities()['generation']
        stats = run_command(['ethtool', '-S', self.name])
        for line in stats.splitlines():
            key, separator, value = line.strip().partition(':')
            if separator and key in ('rx_crc', 'mmc_rx_crc_error'):
                result['crc:' + key] = int(value)
        if 'crc:rx_crc' not in result:
            raise CalibrationError('Required Ethernet CRC counter is unavailable')
        return result


def adapters():
    if Path('/dev/.kernel_ipconfig').exists():
        return []
    return [Adapter(root) for root in sorted(NET_ROOT.iterdir())
            if (root / 'ce_calibration').exists()]


class Job:
    # Set by the service when recent health showed CRC errors at the current timing; a
    # short clean check then cannot prove the timing is good.
    recent_crc = False

    def __init__(self, adapter, store, address, port, public, update, backend='iperf3'):
        self.adapter = adapter
        self.store = store
        self.backend = backend
        if backend == HTTPS_BACKEND:
            if not public or address is not None or port is not None:
                raise CalibrationError('Automatic calibration uses a fixed public endpoint')
            self.address, self.port = None, 443
        elif backend == 'iperf3':
            self.address, self.port = endpoint(address, port, public, public)
        else:
            raise CalibrationError('Unsupported traffic backend')
        self.public = public
        self.notify = update
        self.progress = {'phase': 'starting'}
        self.operation_started = time.monotonic()
        self.update = self.report
        self.cancel = threading.Event()
        self.lease_stop = threading.Event()
        self.lease_error = None
        self.traffic_seconds = 0
        self.traffic_bytes = 0
        self.deadline = time.monotonic() + MAX_JOB_SECONDS
        self.scan_probe = False
        self.last_measurement = None
        self.reference = None
        self.current_error = None

    def report(self, result):
        if 'phase' in result:
            candidate = {key: self.progress[key] for key in ('candidate_number', 'candidate_total')
                         if key in self.progress and result.get('candidate') is not None and
                         result['candidate'] == self.progress.get('candidate')}
            self.progress = dict(candidate, **result)
        else:
            self.progress.update(result)
        self.progress['elapsed_seconds'] = time.monotonic() - self.operation_started
        self.progress['server'] = HTTPS_HOST if self.backend == HTTPS_BACKEND else self.address
        self.notify(dict(self.progress))

    def wait_ready(self, poll=None, require_address=True):
        self.update({'activity': 'reconnecting', 'recovery_deadline': time.monotonic() + 20})
        try:
            self.adapter.wait_ready(self.cancel, poll=poll, require_address=require_address)
        finally:
            self.update({'activity': None, 'recovery_deadline': None})

    def current_crc_seen(self):
        """CRC at the timing that was running before the job; the service may retract Good."""
        started = getattr(self, 'measure_started', None)
        if getattr(self, 'deferred_crc', None) is not None:
            # Inside steady(): reconnect noise must not retract Good, so decide afterwards.
            if not self.deferred_crc:
                self.deferred_crc.append(started)
            return
        hook = getattr(self, 'on_current_crc', None)
        if hook is not None:
            hook(started)

    def carrier_count(self):
        try:
            return self.adapter.carrier_changes()
        except (OSError, ValueError, AttributeError):
            return None

    def reconnected(self, carrier):
        """Whether the link dropped and came back since carrier was read."""
        if carrier is None:
            return False
        # An unreadable count cannot rule out a reconnect, so it may not justify a scan.
        return self.carrier_count() != carrier

    def steady(self, measure, poll=None, before_retry=None):
        """Measure the timing that was running before the job, without reconnect noise.

        A cable bump or switch-port reset during the measurement adds link-training CRC
        errors, timeouts or a lost address that say nothing about the timing. Such a result
        is measured again once the link has settled; a second reconnect, a link that does not
        come back or a new address stops the job with nothing changed.
        """
        unsettled = 'Ethernet reconnected during the check of the current timing'
        carrier = self.carrier_count()
        address = self.current_address() if carrier is not None else None
        for attempt in range(2):
            self.deferred_crc = []
            try:
                try:
                    result = measure()
                except Cancelled:
                    raise
                except Inconclusive as error:
                    if error.reason == 'budget' or not self.reconnected(carrier):
                        raise
                    self.deferred_crc = []
                    raise Inconclusive(unsettled + ' (%s); nothing was changed' % error,
                                       reason='reconnected') from error
                except CalibrationError as error:
                    if not self.reconnected(carrier):
                        raise
                    failure = error
                else:
                    # Even a clean result is retaken: evidence from before the reconnect
                    # and the service's carrier anchor belong to the link that went away.
                    if not self.reconnected(carrier):
                        return result
                    failure = None
                # Errors from a reconnect are link training, not evidence against the timing.
                self.deferred_crc = []
            finally:
                crc, self.deferred_crc = self.deferred_crc, None
                if crc:
                    saved, self.measure_started = getattr(self, 'measure_started', None), crc[0]
                    try:
                        self.current_crc_seen()
                    finally:
                        self.measure_started = saved
            if attempt:
                raise Inconclusive('Ethernet reconnected during both checks of the current '
                                   'timing; nothing was changed', reason='reconnected') from failure
            logging.getLogger('ethernet-calibration').warning(
                'Ethernet reconnected during the check of the current timing; checking again')
            # CRC seen just before the job belongs to the link that went away.
            self.recent_crc = False
            try:
                self.wait_ready(poll=poll)
            except CandidateError as error:
                raise Inconclusive(unsettled + ' and did not come back; nothing was changed',
                                   reason='reconnected') from error
            carrier = self.carrier_count()
            self.settle(poll, RECONNECT_SETTLE_SECONDS)
            if carrier is None or self.reconnected(carrier) or self.current_address() != address:
                raise Inconclusive(unsettled + ' and did not settle on the same address; '
                                   'nothing was changed', reason='reconnected') from failure
            rebase = getattr(getattr(self, 'on_current_crc', None), 'rebase', None)
            if rebase is not None:
                rebase(carrier)
            if before_retry is not None:
                before_retry()

    def current_address(self):
        try:
            return self.adapter.address()
        except (OSError, CalibrationError):
            return None

    def settle(self, poll=None, seconds=None):
        """Skip link-training CRC noise before taking the baseline."""
        deadline = time.monotonic() + (LINK_SETTLE_SECONDS if seconds is None else seconds)
        while time.monotonic() < deadline:
            if self.cancel.wait(0.2):
                raise Cancelled('Calibration cancelled')
            if poll is not None:
                poll()

    def check_budget(self, seconds, tests=1):
        max_seconds = MAX_LAN_TRAFFIC_SECONDS
        max_bytes = MAX_LAN_TRAFFIC_BYTES
        if timing_limit(self.adapter) == 63:
            # Reserve another 32 two-second probes with the per-test overhead.
            max_seconds += 64
            max_bytes += 32 * 4 * 1_000_000_000 // 8
        reserved = 1_000_000_000 * (seconds + 2 * tests) // 8
        if (self.traffic_seconds + seconds > max_seconds or
                self.traffic_bytes + reserved > max_bytes or
                time.monotonic() + seconds + 8 * tests + 20 > self.deadline):
            raise Inconclusive('Calibration time or traffic limit reached; nothing was changed',
                               reason='budget')
        return reserved

    def keepalive(self):
        while not self.lease_stop.wait(1):
            try:
                self.adapter.write('keepalive')
            except (OSError, CalibrationError) as error:
                self.lease_error = error
                self.cancel.set()
                return

    def test(self, reverse, seconds, source):
        for attempt in range(SERVER_BUSY_RETRIES + 1):
            try:
                return self.measure(reverse, seconds, source)
            except ServerBusy as error:
                if attempt == SERVER_BUSY_RETRIES:
                    raise Inconclusive('The iPerf3 server stayed busy with another test; '
                                       'nothing was changed', reason='busy') from error
                if self.cancel.wait(SERVER_BUSY_WAIT_SECONDS):
                    raise Cancelled('Calibration cancelled')

    def measure(self, reverse, seconds, source):
        # Reserve at gigabit line rate before starting, not after exceeding the cap.
        reserved = self.check_budget(seconds)
        self.traffic_seconds += seconds
        self.traffic_bytes += reserved
        if not self.adapter.link_ready() or self.adapter.address() != source:
            raise CalibrationError('Selected onboard link/address changed')
        route = run_command(['ip', 'route', 'get', self.address, 'from', source,
                             'oif', self.adapter.name])
        if not onboard_route(route, self.adapter.name):
            raise CalibrationError('Server route does not use the onboard adapter')
        before = self.adapter.counters()
        self.measure_started = time.monotonic()
        arguments = ['iperf3', '-c', self.address, '-p', str(self.port),
                     '--bind-dev', self.adapter.name, '-B', source, '-J',
                     '--connect-timeout', '3000', '-t', str(seconds)]
        if reverse:
            arguments.append('-R')
        started = time.monotonic()
        def poll():
            self.update({'activity': 'traffic', 'traffic_seconds': time.monotonic() - started,
                         'traffic_target_seconds': seconds})
            if self.scan_probe:
                self.reject_corruption(before)
        try:
            output = run_command(arguments, seconds + 8, self.cancel, allow_failure=True, poll=poll)
        except CRCError:
            raise
        except CandidateError:
            # A test that timed out with new CRC errors is timing evidence too. A link or
            # address lost at this timing must still reject only this timing.
            try:
                same_link = self.adapter.link_ready() and self.adapter.address() == source
            except (OSError, CalibrationError):
                same_link = False
            if same_link:
                self.reject_corruption(before)
            raise
        finally:
            self.update({'activity': None})
        after = self.adapter.counters()
        if not self.adapter.link_ready() or self.adapter.address() != source:
            raise CalibrationError('Selected onboard link/address changed')
        try:
            result = json.loads(output)
        except ValueError as error:
            self.reject_corruption(before)
            raise CalibrationError('Malformed iperf3 output') from error
        if isinstance(result, dict) and result.get('error'):
            # A test that died with new CRC errors is timing evidence, whatever iperf3 says.
            self.reject_corruption(before)
            detail = str(result['error'])
            message = detail.lower()
            if 'server is busy' in message:
                # The server sent nothing; a busy reply must not use up the traffic budget.
                self.traffic_seconds -= seconds
                self.traffic_bytes -= reserved
                raise ServerBusy(detail)
            if 'refused' in message:
                raise Inconclusive('The iPerf3 server refused the connection; nothing was '
                                   'changed. Check that iperf3 -s is running on port %d'
                                   % self.port, reason='unreachable')
            if any(text in message for text in ('timed out', 'timeout', 'no route to host',
                                                'host is unreachable', 'network is unreachable')):
                raise CandidateError('No reply from the server at this timing (%s)' % detail,
                                     reason='timeout')
            # A link that drops mid-test at a bad timing ends the test in many ways.
            raise CandidateError('The test did not complete at this timing (%s)' % detail)
        evidence = verify_measurement(result, before, after, reverse, seconds)
        self.last_measurement = {'before': before, 'after': after,
                                 'ended': time.monotonic(), 'evidence': evidence}
        return evidence

    def initial_download(self, source):
        """Allow one longer measurement for a slow start on a CRC-clean link."""
        try:
            return self.steady(lambda: self.test(True, 2, source))
        except CandidateError as error:
            if error.reason != 'slow' or self.recent_crc:
                raise
        return self.steady(lambda: self.test(True, 5, source))

    def reachable(self, source):
        """Measure the current timing before any change; fail in seconds if no server answers.

        A real iperf3 probe instead of a bare TCP connect, so the server logs no protocol
        error. Packet errors (now or just before the job) mean the current timing may be at
        fault, so the scan goes ahead. A slow or failed probe without them points at the
        server or network, so nothing is changed.
        """
        self.update({'phase': 'checking_server'})
        try:
            self.reference = self.initial_download(source)
        except CRCError as error:
            self.reference = error
            self.current_crc_seen()
        except CandidateError as error:
            self.reference = error
            if error.reason == 'timeout':
                # A dead current timing can time out too; a tiny exchange tells them apart.
                self.handshake(source)
            if self.recent_crc:
                return
            if error.reason == 'slow':
                raise Inconclusive('Initial iPerf3 check failed after a retry. %s. Nothing was '
                                   'changed. %s' % (error, SLOW_PATH), reason='too_slow',
                                   speed=('probe', int(error.bps), MIN_BPS)) from error
            if error.reason == 'timeout':
                raise Inconclusive('The iPerf3 server did not answer a test at the current '
                                   'timing, which showed no packet errors; nothing was changed',
                                   reason='unreachable') from error
            raise Inconclusive('The iPerf3 test at the current timing did not complete (%s) '
                               'and showed no packet errors; nothing was changed' % error,
                               reason='unverified') from error

    def keep_current(self, source, index):
        """Fully verify a current timing whose quick check was clean; return the evidence.

        A working setting is kept rather than swapped for the middle of a window, which
        could carry traffic more slowly. Only a failing current timing starts the scan.
        """
        if not isinstance(self.reference, dict) or self.recent_crc:
            return None
        measurements = {}
        try:
            for direction, reverse in (('send', False), ('receive', True)):
                self.update({'phase': 'verifying_' + direction, 'candidate': index,
                             'verification_round': 1, 'verification_rounds': 1})
                measurements[direction] = self.steady(lambda: self.test(reverse, 30, source))
        except CandidateError as error:
            self.current_error = error
            if isinstance(error, CRCError):
                self.current_crc_seen()
            self.update({'phase': 'verification_failed', 'candidate': index,
                         'candidate_error': str(error)})
            if not isinstance(error, CRCError):
                # Only packet errors show a timing problem; a slow or interrupted test at a
                # clean timing points at the server or network, so nothing is moved.
                speed = (direction, int(error.bps), MIN_BPS) if error.reason == 'slow' else None
                raise Inconclusive('The current timing showed no new CRC errors but did not pass '
                                   'the 30-second check (%s); it was kept' % error,
                                   speed=speed,
                                   reason={'slow': 'too_slow',
                                           'timeout': 'unreachable'}.get(error.reason,
                                                                         'unverified'))
            return None
        return measurements

    def handshake(self, source):
        """Check that the server accepts a connection, with a 1 KB iPerf3 test.

        A bare TCP connect sends no iPerf3 cookie, so the server logs "unable to receive
        cookie" as if something were wrong. Only a failed connection means the server is
        unreachable: like the connect it replaces, an accepted connection, a busy reply or
        a test that then stalls at a poor timing shows that the server is up.
        """
        arguments = ['iperf3', '-c', self.address, '-p', str(self.port),
                     '--bind-dev', self.adapter.name, '-B', source, '-J',
                     '--connect-timeout', '3000', '-n', '1K', '-l', '1K']
        try:
            output = run_command(arguments, 8, self.cancel, allow_failure=True)
        except CandidateError:
            # Still running after the 3-second connect timeout, so it connected.
            return
        try:
            result = json.loads(output)
        except ValueError:
            return
        error = str(result.get('error') or '') if isinstance(result, dict) else ''
        # Not "unable to connect stream": that data connection follows an accepted one.
        if 'unable to connect to server' in error.lower():
            raise Inconclusive('Cannot reach the iPerf3 server (%s); nothing was changed'
                               % error, reason='unreachable')

    @staticmethod
    def verification_detail(error, index, direction):
        check = {'send': 'upload', 'receive': 'download'}.get(direction, 'link check')
        if isinstance(error, CRCError):
            detail = 'detected new Ethernet CRC errors'
        elif error.reason == 'slow':
            detail = 'reached %d Mbit/s (minimum %d Mbit/s)' % (
                error.bps // 1_000_000, MIN_BPS // 1_000_000)
        elif error.reason == 'timeout':
            detail = 'timed out'
        elif error.reason == 'link':
            detail = 'failed to establish a usable link'
        else:
            detail = 'did not complete'
        return 'Timing %d %s %s.' % (index, check, detail)

    @staticmethod
    def unverified(detail):
        return Inconclusive('No timing passed the 30-second checks. %s '
                            'The previous setting was kept.' % detail, reason='unverified')

    def diagnose(self, outcomes, original=None):
        """Explain an empty scan; blame the cable only if the current timing also failed on CRC."""
        evidence = list(outcomes.values()) + [error for error in (self.reference, self.current_error)
                                              if isinstance(error, CandidateError)]
        others = [error for index, error in outcomes.items() if index != original]
        current_crc = self.recent_crc or any(isinstance(error, CRCError)
                                             for error in (self.reference, self.current_error,
                                                           outcomes.get(original)))
        fast_reference = isinstance(self.reference, dict)
        # A gigabit reference in this job proves the server is fast enough, and then only
        # the other timings can explain a slow result.
        path = '' if fast_reference else ' ' + SLOW_PATH
        slow = [error.bps for error in (others if current_crc or fast_reference else evidence)
                if error.reason == 'slow']
        if current_crc and slow:
            # Both facts matter: the current timing is faulty, but no other timing
            # was fast enough to prove it better, so nothing can be chosen.
            return Inconclusive('Packet errors were seen at the current timing, but the other '
                                'timings reached at most %d Mbit/s download. Calibration needs %d '
                                'Mbit/s to choose one. Nothing was changed.%s'
                                % (max(slow) // 1_000_000, MIN_BPS // 1_000_000, path),
                                reason='too_slow')
        if slow:
            subject = 'The other timings' if fast_reference else 'The iPerf3 test'
            return Inconclusive('%s reached at most %d Mbit/s download without packet errors. '
                                'Calibration needs %d Mbit/s. Nothing was changed.%s'
                                % (subject, max(slow) // 1_000_000, MIN_BPS // 1_000_000, path),
                                reason='too_slow')
        not_ready = [error for error in others if error.reason == 'link']
        if current_crc and not_ready:
            # Timings that never got a usable link are untested, not evidence against the cable.
            return Inconclusive('Packet errors were seen at the current timing, but %d other '
                                'timings could not be tested (%s). Nothing was changed'
                                % (len(not_ready), not_ready[-1]), reason='link')
        failed = [error for index, error in outcomes.items()
                  if index != original and error.reason != 'link']
        if current_crc and failed and all(isinstance(error, CRCError) for error in failed):
            return CRCError('Packet errors at every timing that carried traffic; nothing was '
                            'changed. Check the cable or try another switch port',
                            reason='no_timing')
        if current_crc and any(isinstance(error, CRCError) for error in failed):
            # Timings without a reply prove nothing about the cable; the server may have stopped.
            silent = sum(1 for error in failed if not isinstance(error, CRCError))
            return Inconclusive('Packet errors were seen at the current timing, but %d other '
                                'timings got no usable reply from the iPerf3 server, so they '
                                'could not be compared. Nothing was changed' % silent,
                                reason='unreachable')
        if isinstance(self.reference, dict) and not current_crc and not self.recent_crc:
            return Inconclusive('No timing passed every test with the iPerf3 server; the current '
                                'timing showed no packet errors and was kept', reason='no_window')
        return Inconclusive('No timing completed a test with the iPerf3 server; nothing was '
                            'changed', reason='unreachable')

    def reject_corruption(self, before):
        delta = counter_delta(before, self.adapter.counters())
        if any(value for key, value in delta.items() if key.startswith('crc:')):
            raise CRCError('CRC errors detected; skipping this setting')

    def release_lease(self):
        """Put the pre-test timing back without hiding why the test stopped."""
        reason = sys.exc_info()[1]
        try:
            if self.adapter.capabilities()['lease']:
                self.adapter.write('restore')
        except (OSError, CalibrationError) as error:
            logging.getLogger('ethernet-calibration').error(
                'Restoring the previous Ethernet timing failed: %s', error)
            if reason is None:
                raise
            raise CalibrationError('%s; putting the previous Ethernet timing back also failed '
                                   '(%s). Restart the device if Ethernet stays disconnected'
                                   % (reason, error)) from reason

    def run(self):
        if self.public:
            raise CalibrationError('Full calibration and saving require a wired LAN server')
        lease = None
        accepted = False
        try:
            self.wait_ready()
            source = self.adapter.address()
            self.store.load()
            if self.address in [item.address() for item in adapters()]:
                raise CalibrationError('The test server must be another machine')
            route = run_command(['ip', 'route', 'get', self.address, 'from', source,
                                 'oif', self.adapter.name])
            if not onboard_route(route, self.adapter.name):
                raise CalibrationError('Server route does not leave the onboard adapter')
            self.reference = self.current_error = None
            # A link that has only just come up can count training CRC in the first probe.
            self.settle()
            self.reachable(source)
            capabilities = self.adapter.capabilities()
            original = capabilities['index']
            # The timing actually running: None for factory registers, which no index matches.
            current = original if original >= 0 else None
            if original < 0:
                original = capabilities['default_index']
            kept = self.keep_current(source, original)
            if kept is not None:
                now = self.adapter.capabilities()
                if any(now.get(key) != capabilities.get(key) for key in ('index', 'generation')):
                    raise CalibrationError('Ethernet timing changed during verification')
                self.update({'phase': 'complete', 'index': original, 'changed': False,
                             'kept': True, 'send_bps': kept['send']['bps'],
                             'receive_bps': kept['receive']['bps']})
                return
            self.adapter.write('begin')
            lease = threading.Thread(target=self.keepalive, daemon=True)
            lease.start()
            clean = set()
            outcomes = {}
            self.scan_probe = True
            count = timing_limit(self.adapter) + 1
            for index in range(count):
                if self.cancel.is_set():
                    raise Cancelled('Calibration cancelled')
                self.update({'phase': 'scanning', 'candidate': index,
                             'candidate_number': index + 1, 'candidate_total': count,
                             'activity': 'applying'})
                self.adapter.write('set ' + str(index))
                try:
                    # CRC counted while the link retrains is noise, not timing evidence.
                    self.wait_ready()
                    self.settle()
                    source = self.adapter.address()
                    self.test(True, 2, source)
                    clean.add(index)
                except Cancelled:
                    raise
                except CandidateError as error:
                    outcomes[index] = error
                    self.update({'phase': 'scanning', 'candidate': index,
                                 'candidate_error': str(error)})
                    # Measurement failures are candidate evidence, never saved health.
            self.scan_probe = False
            if isinstance(self.current_error, CRCError) and current is not None:
                # The current timing failed its 30-second check on CRC; a clean 2-second
                # probe does not clear it, so the verification tries other timings. Factory
                # registers are not the same as an explicit set of the default index.
                clean.discard(current)
            if not clean:
                raise self.diagnose(outcomes, current)
            last_failure = None
            # A short screen can miss marginal timings. Allow one more distinct
            # candidate only when full verification actually detected corruption.
            attempts_left = MAX_VERIFICATION_ATTEMPTS
            extra_crc_attempt = True
            while attempts_left:
                attempts_left -= 1
                chosen, window = choose_window(clean, original)
                repetitions = 2 if window[1] - window[0] < 2 else 1
                try:
                    self.check_budget(60 * repetitions, 2 * repetitions)
                except Inconclusive:
                    if last_failure is None:
                        raise
                    # Describe the last measured candidate, not the untried one.
                    raise self.unverified(last_failure)
                self.adapter.write('set ' + str(chosen))
                rounds = []
                direction = None
                try:
                    self.wait_ready()
                    self.settle()
                    source = self.adapter.address()
                    for repetition in range(repetitions):
                        # Re-apply between narrow-window rounds (new driver generation) so the
                        # timing is shown to apply again, not only once.
                        if repetition:
                            direction = None
                            self.adapter.write('set ' + str(chosen))
                            self.wait_ready()
                            self.settle()
                            source = self.adapter.address()
                        measurements = {}
                        # Exercise the receive path first after a CRC-triggered
                        # scan. A failed download saves a full upload at this timing.
                        for direction, reverse in (('receive', True), ('send', False)):
                            self.update({'phase': 'verifying_' + direction, 'candidate': chosen,
                                         'verification_round': repetition + 1,
                                         'verification_rounds': repetitions})
                            measurements[direction] = self.test(reverse, 30, source)
                        rounds.append(measurements)
                    break
                except Cancelled:
                    raise
                except CandidateError as error:
                    clean.remove(chosen)
                    last_failure = self.verification_detail(error, chosen, direction)
                    self.update({'phase': 'verification_failed', 'candidate': chosen,
                                 'candidate_error': '%s (%s)' % (last_failure, error)})
                    if direction and isinstance(error, CRCError) and extra_crc_attempt:
                        attempts_left += 1
                        extra_crc_attempt = False
                    if not attempts_left or not clean:
                        raise self.unverified(last_failure) from error
            if self.lease_error is not None:
                raise CalibrationError('Driver rollback lease failed')
            profile = {'schema': 1, 'identity': self.adapter.identity, 'index': chosen,
                       'window': window, 'verified_at': int(time.time()),
                       'verification': dict(rounds[-1], rounds=rounds)}
            self.update({'phase': 'saving', 'candidate': chosen})
            # Stop renewal before accept so a final keepalive cannot race acceptance.
            self.lease_stop.set()
            lease.join()

            def accept():
                if self.cancel.is_set():
                    raise Cancelled('Calibration cancelled before saving')
                self.adapter.write('accept')

            try:
                active = self.store.load()
            except CalibrationError:
                active = None
            changed = True
            if active is not None and active.get('schema') == 1:
                try:
                    changed = validate_profile(active, self.adapter.identity, timing_limit(self.adapter)) != chosen
                except CalibrationError:
                    pass
            # Refresh the evidence; the save keeps the distinct previous timing.
            self.store.save(profile, self.adapter.identity, accept, maximum=timing_limit(self.adapter))
            accepted = True
            # The saved timing may match while the running one moved (e.g. after Use factory).
            changed = changed or chosen != current
            self.update({'phase': 'complete', 'index': chosen, 'window': window,
                         'changed': changed})
        finally:
            self.scan_probe = False
            self.lease_stop.set()
            if lease is not None:
                lease.join()
                if not accepted:
                    self.release_lease()


class ShareJob(Job):
    """Calibrate from receive traffic the settings add-on generates by reading a share file.

    The add-on owns the file (Kodi's VFS and stored credentials); this job owns timing,
    counters and the rollback lease, and only trusts the onboard stmmac counters.
    """

    def __init__(self, adapter, store, address, update):
        if address is not None:
            try:
                parsed = ipaddress.IPv4Address(address)
            except (ipaddress.AddressValueError, TypeError) as error:
                raise CalibrationError('Invalid share server address') from error
            if parsed.is_loopback or parsed.is_multicast or parsed.is_unspecified:
                raise CalibrationError('This address is not a network share server')
            address = str(parsed)
        self.adapter = adapter
        self.store = store
        self.backend = SHARE_BACKEND
        self.address, self.port = address, None
        self.public = False
        self.notify = update
        self.progress = {'phase': 'starting'}
        self.operation_started = time.monotonic()
        self.update = self.report
        self.cancel = threading.Event()
        self.lease_stop = threading.Event()
        self.lease_error = None
        self.traffic_seconds = 0
        self.traffic_bytes = 0
        self.deadline = time.monotonic() + SHARE_MAX_JOB_SECONDS
        self.scan_probe = False
        self.last_measurement = None
        self.client_bytes = 0
        self.client_seen = None
        self.starved = 0
        self.fastest = 0
        self.incumbent_crc = False
        self.quiet = 0
        self.not_ready = 0
        self.lossy = 0
        self.screened_clean = False
        self.crc_seen = False
        self.clean_seen = False

    def traffic(self, total):
        if type(total) is not int or total < self.client_bytes:
            raise CalibrationError('Invalid share traffic report')
        self.client_bytes = total
        self.client_seen = time.monotonic()

    def check(self):
        if self.cancel.is_set():
            raise Cancelled('Calibration cancelled')
        if self.lease_error is not None:
            raise CalibrationError('Driver rollback lease failed')
        if time.monotonic() >= self.deadline:
            raise CalibrationError('Calibration time limit reached; previous setting kept')
        if self.client_seen is None or time.monotonic() - self.client_seen > SHARE_CLIENT_TIMEOUT:
            raise Inconclusive('Kodi stopped reading the share; nothing was changed',
                               reason='no_traffic')

    def wait_for_client(self):
        # Only require that the add-on is reporting; a broken current timing can leave it
        # with no bytes yet, and trying other timings is what makes the reads flow.
        deadline = time.monotonic() + 10
        while self.client_seen is None:
            if self.cancel.wait(0.2):
                raise Cancelled('Calibration cancelled')
            if time.monotonic() >= deadline:
                raise Inconclusive('Kodi could not read the share; nothing was changed',
                                   reason='no_traffic')

    def hints(self, original):
        result = []
        for name in ('active', 'previous'):
            try:
                saved = self.store.load(name)
                if saved is not None:
                    index = validate_profile(saved, self.adapter.identity, timing_limit(self.adapter))
                    if index not in result:
                        result.append(index)
            except CalibrationError as error:
                logging.getLogger('ethernet-calibration').warning(
                    'Saved %s calibration cannot provide a timing hint: %s', name, error)
        if original not in result:
            result.append(original)
        return result

    def echo_clean(self, index):
        """True when echoes came back intact, False on loss/CRC, None without replies."""
        if self.address is None:
            return None
        before = self.adapter.counters()
        replies = icmp_burst(self.address, self.adapter.name, self.cancel)
        self.check()
        delta = counter_delta(before, self.adapter.counters())
        if any(value for key, value in delta.items() if key.startswith('crc:')):
            self.crc_seen = True
            self.update({'candidate': index, 'activity': None,
                         'candidate_error': 'CRC errors detected; skipping this setting'})
            return False
        if replies == 0:
            return None
        if replies < SHARE_PING_MIN_REPLIES:
            self.lossy += 1
            self.update({'candidate': index, 'activity': None,
                         'candidate_error': 'Packets were lost at this setting'})
            return False
        return True

    def screen(self, index):
        """Apply one candidate; clean means intact echoes or share traffic without CRC errors."""
        self.adapter.write('set ' + str(index))
        try:
            self.wait_ready(poll=self.check)
        except CandidateError as error:
            self.not_ready += 1
            self.update({'candidate': index, 'candidate_error': str(error)})
            return False
        self.settle(self.check)
        echoed = self.echo_clean(index)
        if echoed is False:
            return False
        before = self.adapter.counters()
        client = self.client_bytes
        started = time.monotonic()
        while True:
            if self.cancel.wait(0.2):
                raise Cancelled('Calibration cancelled')
            self.check()
            delta = counter_delta(before, self.adapter.counters())
            if any(value for key, value in delta.items() if key.startswith('crc:')):
                self.crc_seen = True
                self.update({'candidate': index, 'activity': None,
                             'candidate_error': 'CRC errors detected; skipping this setting'})
                return False
            elapsed = time.monotonic() - started
            received = self.client_bytes - client
            self.update({'activity': 'traffic', 'traffic_seconds': elapsed,
                         'traffic_target_seconds': SHARE_SCREEN_SECONDS})
            if delta['rx_bytes'] >= SHARE_SCREEN_BYTES and received >= SHARE_SCREEN_BYTES // 2 and elapsed >= 2:
                self.fastest = max(self.fastest, delta['rx_bytes'] * 8 / elapsed)
                self.clean_seen = self.screened_clean = True
                self.update({'activity': None})
                return True
            if elapsed >= SHARE_SCREEN_SECONDS:
                if echoed:
                    # The share's TCP may still be backed off; verification waits for it.
                    self.clean_seen = self.screened_clean = True
                    self.update({'activity': None})
                    return True
                if received == 0:
                    self.starved += 1
                # No packet errors here, just no data: the share, not this timing, may be stuck.
                self.quiet += 1
                self.update({'candidate': index, 'activity': None,
                             'candidate_error': 'Too little share traffic at this setting'})
                return False

    def wait_for_share(self, limit=SHARE_RESUME_SECONDS):
        """Let a backed-off share connection resume before measuring it."""
        before = self.adapter.counters()
        # CRC caught while waiting belongs to this measurement, not an earlier one.
        self.measure_started = time.monotonic()
        client = self.client_bytes
        deadline = time.monotonic() + limit
        self.update({'activity': 'connecting'})
        try:
            while self.client_bytes - client < SHARE_RESUME_BYTES:
                if self.cancel.wait(0.2):
                    raise Cancelled('Calibration cancelled')
                self.check()
                self.reject_corruption(before)
                if time.monotonic() >= deadline:
                    raise Inconclusive('Kodi could not read the share; nothing was changed',
                                       reason='no_traffic')
        finally:
            self.update({'activity': None})

    def baseline(self, index):
        """Measure the current timing before any change; return its evidence when clean and fast.

        A working setting is kept as it is rather than moved to the middle of a window that
        the search finds; only CRC errors at the current timing start the search. A share that
        stalls or runs slowly without packet errors says nothing about the timing.
        """
        before = self.adapter.capabilities()

        def measure():
            self.wait_for_share(SHARE_BASELINE_WAIT_SECONDS)
            return self.measure_share(index, leased=False)

        try:
            result = self.steady(measure, poll=self.check)
        except CRCError:
            self.crc_seen = self.incumbent_crc = True
            self.current_crc_seen()
            return None
        except Inconclusive as error:
            # Fresh CRC at this timing plus a slow share can be the same fault; search.
            if self.recent_crc and error.reason == 'too_slow':
                return None
            raise
        after = self.adapter.capabilities()
        if any(after.get(key) != before.get(key) for key in ('index', 'generation', 'lease')):
            raise CalibrationError('Ethernet timing changed during share verification')
        self.clean_seen = True
        self.fastest = max(self.fastest, result['bps'])
        return result

    def verify(self, index):
        self.adapter.write('set ' + str(index))
        self.wait_ready(poll=self.check)
        self.settle(self.check)
        self.wait_for_share()
        return self.measure_share(index)

    def measure_share(self, index, leased=True):
        source = self.adapter.address()
        before = self.adapter.counters()
        client = self.client_bytes
        started = self.measure_started = time.monotonic()
        while time.monotonic() - started < SHARE_VERIFY_SECONDS:
            if self.cancel.wait(0.2):
                raise Cancelled('Calibration cancelled')
            self.check()
            self.reject_corruption(before)
            self.update({'activity': 'traffic', 'traffic_seconds': time.monotonic() - started,
                         'traffic_target_seconds': SHARE_VERIFY_SECONDS})
        after = self.adapter.counters()
        seconds = time.monotonic() - started
        self.update({'activity': None})
        delta = counter_delta(before, after)
        if any(value for key, value in delta.items() if key.startswith('crc:')):
            raise CRCError('CRC errors during share verification')
        if not self.adapter.link_ready() or self.adapter.address() != source:
            raise CalibrationError('Selected onboard link/address changed')
        received = self.client_bytes - client
        bps = delta['rx_bytes'] * 8 / seconds
        if received < MIN_SHARE_BPS * seconds / 8 * .9 or bps < MIN_SHARE_BPS:
            # Background traffic can inflate RX, while cached reads can inflate Kodi's count.
            rate = min(round(bps), round(received * 8 / seconds), MIN_SHARE_BPS - 1)
            if self.fastest >= MIN_SHARE_BPS:
                # The share was fast at another timing, so this timing is the limit.
                raise CandidateError('Share download reached %d Mbit/s at this setting'
                                     % (rate // 1_000_000), reason='slow', bps=rate)
            raise Inconclusive('Share download reached %d Mbit/s. Calibration needs %d Mbit/s. '
                               'Nothing was changed' % (rate // 1_000_000, MIN_SHARE_BPS // 1_000_000),
                               reason='too_slow', speed=('share', rate, MIN_SHARE_BPS))
        if delta['rx_bytes'] < received * .9:
            raise CalibrationError('Share traffic did not use the onboard adapter',
                                   reason='not_onboard')
        cap = self.adapter.capabilities()
        if leased and (cap['index'] != index or not cap['lease']):
            raise CalibrationError('Ethernet timing changed during share verification')
        self.last_measurement = {'before': before, 'after': after, 'ended': time.monotonic(),
                                 'evidence': {'seconds': seconds}}
        return {'bps': bps, 'seconds': seconds, 'rx_bytes': delta['rx_bytes'],
                'client_bytes': received, 'crc_delta': 0, 'index': index,
                'generation': cap['generation'], 'interface': self.adapter.name}

    @staticmethod
    def runs(tested):
        """Contiguous clean runs inside one inversion bank; untested timings break a run."""
        for base in TIMING_BANKS:
            run = []
            for index in range(base, base + 16):
                if tested.get(index):
                    run.append(index)
                    continue
                if run:
                    yield base, run
                run = []
            if run:
                yield base, run

    @classmethod
    def segment(cls, tested, original):
        """Widest clean run of any width, used once every timing has been screened."""
        best, best_key = None, None
        for _, run in cls.runs(tested):
            key = (len(run), run[0] <= original <= run[-1])
            if best_key is None or key > best_key:
                best, best_key = run, key
        return best

    @classmethod
    def bounded(cls, tested, original):
        """Widest clean run of two or more whose edges are confirmed by a failure or the bank edge."""
        best, best_key = None, None
        for base, run in cls.runs(tested):
            if len(run) < 2:
                continue
            if run[0] > base and tested.get(run[0] - 1) is not False:
                continue
            if run[-1] < base + 15 and tested.get(run[-1] + 1) is not False:
                continue
            key = (len(run), run[0] <= original <= run[-1])
            if best_key is None or key > best_key:
                best, best_key = run, key
        return best

    def probe(self, tested, index):
        self.update({'phase': 'share_scanning', 'candidate': index,
                     'candidate_number': len(tested) + 1, 'candidate_total': timing_limit(self.adapter) + 1,
                     'activity': 'applying'})
        tested[index] = self.screen(index)
        return tested[index]

    def search(self, tested, seed):
        """Screen highest first and stop at the first bounded clean window of two or more.

        A clean saved timing seeds the search: its neighbours are screened outwards until
        each edge fails or reaches the bank edge. Isolated clean timings are too marginal to
        stop for, so they are chosen only after every timing has been screened.
        """
        if 0 <= seed <= timing_limit(self.adapter) and seed not in tested and self.probe(tested, seed):
            bank = seed // 16 * 16
            for step in (1, -1):
                index = seed + step
                while bank <= index < bank + 16:
                    clean = tested[index] if index in tested else self.probe(tested, index)
                    if not clean:
                        break
                    index += step
        for index in range(timing_limit(self.adapter), -1, -1):
            if self.bounded(tested, seed):
                return
            if index not in tested:
                self.probe(tested, index)

    def run(self):
        lease = None
        accepted = False
        try:
            self.update({'phase': 'share_checking'})
            self.wait_ready()
            active = self.store.load()
            if self.address is not None:
                if self.address in [item.address() for item in adapters()]:
                    raise CalibrationError('The share must be on another machine')
                route = run_command(['ip', 'route', 'get', self.address])
                if not onboard_route(route, self.adapter.name):
                    raise CalibrationError("This share isn't reached through onboard Ethernet; "
                                           'nothing was changed', reason='not_onboard')
            self.wait_for_client()
            capabilities = self.adapter.capabilities()
            original = capabilities['index']
            # The timing actually running: None for factory registers, which no index matches.
            current = original if original >= 0 else None
            if original < 0:
                original = capabilities['default_index']
            hints = self.hints(original)
            preferred = hints[0]
            self.update({'phase': 'share_checking', 'activity': 'traffic'})
            # A link that has only just come up can count training CRC in the baseline.
            self.settle(self.check)
            kept = self.baseline(original)
            if kept is not None and not self.recent_crc:
                self.update({'phase': 'complete', 'kind': SHARE_KIND, 'index': original,
                             'changed': False, 'kept': True, 'receive_bps': kept['bps']})
                return
            self.adapter.write('begin')
            lease = threading.Thread(target=self.keepalive, daemon=True)
            lease.start()
            tested = {}
            rounds = []
            failures = []
            for _ in range(MAX_VERIFICATION_ATTEMPTS):
                self.search(tested, preferred)
                run = self.bounded(tested, preferred) or self.segment(tested, preferred)
                if not run:
                    break
                window = [run[0], run[-1]]
                repetitions = 2 if window[1] - window[0] < 2 else 1
                chosen = (preferred if repetitions == 2 and window[0] <= preferred <= window[1]
                          else (window[0] + window[1]) // 2)
                try:
                    for repetition in range(repetitions):
                        self.update({'phase': 'share_verifying', 'candidate': chosen,
                                     'verification_round': repetition + 1,
                                     'verification_rounds': repetitions})
                        rounds.append(self.verify(chosen))
                    break
                except CandidateError as error:
                    rounds = []
                    tested[chosen] = False
                    failures.append(error)
                    if isinstance(error, CRCError):
                        self.crc_seen = True
                    self.update({'phase': 'verification_failed', 'candidate': chosen,
                                 'candidate_error': str(error)})
            if not rounds:
                if tested and self.starved == len(tested):
                    raise Inconclusive('Kodi could not read the share at any setting; '
                                       'nothing was changed', reason='no_traffic')
                if failures and all(error.reason == 'slow' for error in failures):
                    # The screens were clean and only the share's speed failed the 30-second
                    # checks, so the cable is not the explanation.
                    best = max(error.bps for error in failures)
                    raise Inconclusive('Share downloads reached at most %d Mbit/s during verification. '
                                       'Calibration needs %d Mbit/s. Nothing was changed'
                                       % (best // 1_000_000, MIN_SHARE_BPS // 1_000_000),
                                       reason='slow_timings', speed=('share', best, MIN_SHARE_BPS))
                if (self.crc_seen and not self.quiet and not self.not_ready and not self.lossy and
                        not self.screened_clean and
                        all(isinstance(error, CRCError) for error in failures) and
                        (self.incumbent_crc or not self.clean_seen)):
                    # Every timing failed on packet errors, so the errors are the problem rather
                    # than a stalled share, lost echoes or a timing that was never verified.
                    raise CRCError('No timing worked; check the cable or try another switch port',
                                   reason='no_timing')
                raise Inconclusive('No setting carried the share without problems; nothing '
                                   'was changed', reason='no_clean')
            profile = {'schema': 5, 'kind': SHARE_KIND, 'identity': self.adapter.identity,
                       'index': chosen, 'window': window, 'verified_at': int(time.time()),
                       'verification': {'rounds': rounds}}
            changed = True
            if active is not None and (active.get('kind') == SHARE_KIND or
                                       active.get('schema') == 1):
                # Same timing with equal or stronger evidence: nothing to save. A manual or
                # public profile at the same timing is upgraded to share evidence.
                try:
                    changed = validate_profile(active, self.adapter.identity, timing_limit(self.adapter)) != chosen
                except CalibrationError:
                    pass
            self.update({'phase': 'saving', 'candidate': chosen})
            self.lease_stop.set()
            lease.join()
            if self.lease_error is not None:
                raise CalibrationError('Driver rollback lease failed')

            def accept():
                if self.cancel.is_set():
                    raise Cancelled('Calibration cancelled before saving')
                self.adapter.write('accept')

            if changed:
                self.store.save(profile, self.adapter.identity, accept, maximum=timing_limit(self.adapter))
            else:
                # Same timing as the saved profile: keep both files byte-for-byte.
                accept()
            accepted = True
            self.update({'phase': 'complete', 'kind': SHARE_KIND, 'index': chosen,
                         'window': window, 'changed': changed or chosen != current, 'receive_bps': rounds[-1]['bps'],
                         'profile': {'margin': 'reduced' if repetitions == 2 else 'normal'}})
        finally:
            self.lease_stop.set()
            if lease is not None:
                lease.join()
                if not accepted:
                    self.release_lease()


class DiagnosticReceiver:
    """One bounded iperf3 TCP receive stream; no server-controlled read sizes."""

    def __init__(self, job, source):
        self.job = job
        self.source = source
        self.received = 0
        self.started = None
        self.control_bytes = 0

    def connect(self):
        stream = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            stream.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE,
                              self.job.adapter.name.encode() + b'\0')
            stream.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 64 * 1024)
            stream.settimeout(3)
            stream.bind((self.source, 0))
            stream.connect((self.job.address, self.job.port))
            return stream
        except OSError as error:
            stream.close()
            raise Inconclusive('Cannot reach the traffic server; it may be unavailable') from error

    def check(self):
        if getattr(self.job, 'lease_error', None) is not None:
            raise CalibrationError('Driver rollback lease failed')
        if self.job.cancel.is_set():
            raise Cancelled('Ethernet error check cancelled')
        self.job.inspect()

    def read(self, stream, size, deadline):
        if size > 64 * 1024 or self.control_bytes + size > 512 * 1024:
            raise Inconclusive('Traffic server returned excessive control data')
        data = bytearray()
        while len(data) < size:
            self.check()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise Inconclusive('Traffic server timed out')
            stream.settimeout(min(.2, remaining))
            try:
                chunk = stream.recv(size - len(data))
            except socket.timeout:
                continue
            if not chunk:
                raise Inconclusive('Traffic server closed the connection')
            data.extend(chunk)
        self.control_bytes += len(data)
        return bytes(data)

    def expect(self, control, state):
        actual = struct.unpack('b', self.read(control, 1, time.monotonic() + 5))[0]
        if actual == -1:
            raise Inconclusive('Server is busy or refused the test; try later or choose another server')
        if actual != state:
            raise Inconclusive('Traffic server refused or uses an unsupported protocol')

    @staticmethod
    def send_json(control, value):
        encoded = json.dumps(value).encode()
        control.sendall(struct.pack('!I', len(encoded)) + encoded)

    def run(self):
        cookie = secrets.token_hex(18).encode() + b'\0'
        with self.connect() as control:
            control.sendall(cookie)
            self.expect(control, 9)  # PARAM_EXCHANGE
            self.send_json(control, {'tcp': True, 'parallel': 1, 'reverse': True,
                                     'time': self.job.attempt_seconds, 'num': self.job.attempt_payload,
                                     'len': 64 * 1024, 'bandwidth': PUBLIC_RATE, 'omit': 0,
                                     'client_version': 'CoreELEC error check'})
            self.expect(control, 10)  # CREATE_STREAMS
            with self.connect() as data:
                data.sendall(cookie)
                self.expect(control, 1)  # TEST_START
                self.expect(control, 2)  # TEST_RUNNING
                self.started = time.monotonic()
                deadline = self.started + self.job.attempt_seconds
                exchanged = False
                while self.received < min(self.job.attempt_payload, PUBLIC_MAX_BYTES):
                    self.check()
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    ready, _, _ = select.select([control, data], [], [], min(.2, remaining))
                    if control in ready:
                        self.expect(control, 13)  # EXCHANGE_RESULTS
                        exchanged = True
                        break
                    if data in ready:
                        chunk = data.recv(min(64 * 1024, self.job.attempt_payload - self.received,
                                              PUBLIC_MAX_BYTES - self.received))
                        if not chunk:
                            break
                        self.received += len(chunk)
                duration = time.monotonic() - self.started
                if not exchanged:
                    control.sendall(b'\x04')  # TEST_END
                    self.expect(control, 13)
                self.send_json(control, {
                    'cpu_util_total': 0, 'cpu_util_user': 0, 'cpu_util_system': 0,
                    'sender_has_retransmits': -1,
                    'streams': [{'id': 1, 'bytes': self.received, 'retransmits': -1,
                                 'jitter': 0, 'errors': 0, 'packets': 0,
                                 'start_time': 0, 'end_time': duration}]})
                size = struct.unpack('!I', self.read(control, 4, time.monotonic() + 5))[0]
                response = json.loads(self.read(control, size, time.monotonic() + 5))
                if not isinstance(response, dict) or not isinstance(response.get('streams'), list):
                    raise CalibrationError('Error-check server returned invalid results')
                self.expect(control, 14)  # DISPLAY_RESULTS
                control.sendall(b'\x10')  # IPERF_DONE
                return duration


class DiagnosticJob(Job):
    attempt_seconds = PUBLIC_SECONDS
    attempt_payload = PUBLIC_PAYLOAD
    # Set while measuring the timing that was running before the job.
    incumbent = False

    def receiver(self, source):
        if self.backend == HTTPS_BACKEND:
            from https_receive import HTTPSReceiver
            return HTTPSReceiver(self, source)
        return DiagnosticReceiver(self, source)

    def route(self):
        remaining = self.deadline-time.monotonic()
        if remaining <= 0:
            raise CalibrationError('Public traffic deadline reached before route check')
        return run_command(['ip', 'route', 'get', self.address, 'from', self.source,
                            'oif', self.adapter.name], timeout=min(5, remaining), cancel=self.cancel)

    def inspect(self):
        now = time.monotonic()
        if now >= self.deadline:
            raise CalibrationError('Public traffic deadline reached; original setting retained')
        if now - self.sampled < .2:
            return
        self.sampled = now
        receiver = getattr(self, 'current_receiver', None)
        if receiver is not None:
            self.update({'activity': 'receiving' if receiver.started is not None else 'connecting',
                         'received_bytes': receiver.received, 'target_bytes': self.attempt_payload,
                         'traffic_seconds': now - receiver.started if receiver.started is not None else 0,
                         'traffic_target_seconds': self.attempt_seconds})
        if self.lease_error is not None:
            raise CalibrationError('Driver rollback lease failed')
        self.reject_corruption(self.before)
        if not self.adapter.link_ready() or self.adapter.address() != self.source:
            raise CalibrationError('Selected onboard link/address changed')

    def prepare(self):
        if self.backend == HTTPS_BACKEND:
            from https_receive import resolve_server
            self.update({'phase': 'resolving'})
            self.address = resolve_server(self.cancel, self.deadline)
        self.source = self.adapter.address()
        if self.address in [item.address() for item in adapters()]:
            raise CalibrationError('The test server must be another machine')
        if not self.adapter.link_ready():
            raise CalibrationError(self.adapter.link_problem(), reason='link')
        route = self.route()
        if not onboard_route(route, self.adapter.name):
            raise CalibrationError('Server route does not use the onboard adapter')

    def measure(self, seconds=PUBLIC_SECONDS):
        self.attempt_seconds = seconds
        self.attempt_payload = PUBLIC_RATE * seconds // 8
        self.source = self.adapter.address()
        route = self.route()
        if not onboard_route(route, self.adapter.name):
            raise CalibrationError('Server route does not use the onboard adapter')
        self.before = self.adapter.counters()
        self.sampled = time.monotonic()
        started = self.sampled
        self.started = self.measure_started = started
        receiver = self.receiver(self.source)
        self.current_receiver = receiver
        try:
            duration = receiver.run()
        except CRCError:
            duration = time.monotonic() - (receiver.started or started)
            if self.incumbent:
                # Before any later link or counter check can fail and lose the evidence.
                self.current_crc_seen()
        finally:
            self.traffic_bytes += receiver.received
            self.current_receiver = None
            self.update({'activity': None})
        after = self.adapter.counters()
        delta = counter_delta(self.before, after)
        errors = max((value for key, value in delta.items() if key.startswith('crc:')), default=0)
        if errors and self.incumbent:
            self.current_crc_seen()
        if not self.adapter.link_ready() or self.adapter.address() != self.source:
            raise CalibrationError('Selected onboard link/address changed')
        if delta['rx_bytes'] < receiver.received * .9:
            raise CalibrationError('Error-check traffic did not use the onboard adapter')
        rate = receiver.received * 8 / max(duration, .001)
        state = ('corruption' if errors else 'no_errors' if (
            seconds * .9 <= duration <= seconds * 1.05 and
            receiver.received >= self.attempt_payload * .8 and
            PUBLIC_RATE * .8 <= rate <= PUBLIC_RATE * 1.2) else 'inconclusive')
        self.last_measurement = {'before': self.before, 'after': after, 'started': started,
                                 'ended': time.monotonic(), 'evidence': {'seconds': duration}}
        if self.backend == HTTPS_BACKEND and state == 'no_errors':
            # Paced reads alone could drain data buffered earlier in the test.
            transport = receiver.evidence
            if (not transport or receiver.received != self.attempt_payload or
                    not seconds * .9 <= transport['tcp_progress_seconds'] <= seconds * 1.05 or
                    transport['tcp_unique_received_bytes'] < receiver.received * .9):
                state = 'inconclusive'
            else:
                self.last_measurement['transport'] = transport
        return {
            'state': state, 'bytes': receiver.received, 'seconds': duration,
            'rate_bps': rate, 'crc_delta': errors, 'gigabit_verified': False, 'saved': False,
            'address': self.address, 'port': self.port}

    def run(self):
        self.prepare()
        self.update({'phase': 'diagnosing'})
        result = self.measure()
        self.update({'phase': 'diagnostic_complete', 'diagnostic': result})


class PublicRepairJob(DiagnosticJob):
    """CRC-driven low-rate repair; network failures never reject a timing."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.deadline = time.monotonic() + PUBLIC_REPAIR_MAX_SECONDS
        self.reserved_bytes = 0

    def reserve(self, seconds, attempts=1):
        payload = PUBLIC_RATE * seconds // 8
        if (self.reserved_bytes + payload > PUBLIC_REPAIR_MAX_BYTES or
                time.monotonic() + seconds + 30 * attempts > self.deadline):
            raise Inconclusive('Public repair limit reached; original Ethernet setting retained')
        self.reserved_bytes += payload

    def ready(self, index):
        before = self.adapter.counters()

        def poll():
            if time.monotonic() >= self.deadline:
                raise CalibrationError('Public traffic deadline reached; original setting retained')
            if self.lease_error is not None:
                raise CalibrationError('Driver rollback lease failed')
            cap = self.adapter.capabilities()
            if (cap['index'] != index or not cap['lease'] or not cap['applied'] or
                    cap['error'] or cap['generation'] != before['generation']):
                raise CalibrationError('Ethernet timing changed during public recovery')

        # CRC while the link retrains is noise; measure() baselines after the settle.
        try:
            self.wait_ready(poll=poll)
        except CandidateError as error:
            raise RecoveryTimeout('Ethernet did not recover at this timing') from error
        self.settle(poll)
        found = adapters()
        cap = self.adapter.capabilities()
        if (len(found) != 1 or found[0].identity != self.adapter.identity or
                cap['index'] != index or not cap['lease'] or not cap['applied'] or cap['error']):
            raise CalibrationError('Ethernet timing/identity changed during public repair')

    def candidates(self, original):
        preferred = []
        previous = self.store.load('previous')
        if previous is not None:
            try:
                index = validate_profile(previous, self.adapter.identity, timing_limit(self.adapter))
            except CalibrationError as error:
                logging.getLogger('ethernet-calibration').warning(
                    'Previous calibration cannot provide a timing hint: %s', error)
            else:
                if index != original:
                    preferred.append(index)
        return preferred + [index for index in range(timing_limit(self.adapter) + 1)
                            if index != original and index not in preferred]

    def recover_start(self, lease, initial_cap, index, error):
        self.update({'phase': 'public_recovering', 'candidate': index,
                     'candidate_inconclusive': str(error)})
        self.lease_stop.set()
        lease.join()
        if self.lease_error is not None:
            raise CalibrationError('Driver rollback lease failed')
        self.adapter.write('restore')
        self.reserve(0)
        restored = self.adapter.capabilities()

        def poll():
            if time.monotonic() >= self.deadline:
                raise CalibrationError('Public traffic deadline reached; original setting retained')
            cap = self.adapter.capabilities()
            if (cap['index'] != initial_cap['index'] or cap['lease'] or not cap['applied'] or
                    cap['error'] or cap['generation'] != restored['generation']):
                raise CalibrationError('Original Ethernet state changed during recovery')

        try:
            self.wait_ready(poll=poll)
        except CandidateError as recovery_error:
            raise CalibrationError('Original Ethernet link/address did not recover; repair stopped') from recovery_error
        poll()
        found = adapters()
        if len(found) != 1 or found[0].identity != self.adapter.identity:
            raise CalibrationError('Ethernet identity changed during recovery')
        self.source = self.adapter.address()
        route = self.route()
        if not onboard_route(route, self.adapter.name):
            raise CalibrationError('Original onboard route did not recover')
        self.adapter.write('begin')
        cap = self.adapter.capabilities()
        if (cap['index'] != initial_cap['index'] or not cap['lease'] or not cap['applied'] or
                cap['error'] or cap['generation'] != restored['generation']):
            raise CalibrationError('Original Ethernet state could not be leased again')
        self.lease_stop.clear()
        lease = threading.Thread(target=self.keepalive, daemon=True)
        lease.start()
        return lease

    def verified_receive(self, index):
        result = self.measure()
        if result['state'] == 'corruption':
            raise CRCError('CRC errors during public verification')
        if result['state'] != 'no_errors':
            raise Inconclusive('Too little clean public traffic; repair is inconclusive')
        cap = self.adapter.capabilities()
        observation = self.last_measurement
        if cap['index'] != index or cap['generation'] != observation['after']['generation']:
            raise CalibrationError('Ethernet timing changed during public verification')
        evidence = {'bps': result['rate_bps'], 'bytes': result['bytes'], 'seconds': result['seconds'],
                'crc_delta': 0, 'rx_bytes': observation['after']['rx_bytes'] - observation['before']['rx_bytes'],
                'source': self.source, 'interface': self.adapter.name, 'index': index,
                'generation': cap['generation']}
        if self.backend == HTTPS_BACKEND:
            evidence['application_bps'] = evidence.pop('bps')
            evidence.update(observation['transport'])
        return evidence

    def run(self):
        lease = None
        accepted = False
        try:
            self.store.load()
            self.store.load('previous')
            self.prepare()
            self.reserve(PUBLIC_SECONDS)
            initial_cap = self.adapter.capabilities()
            self.update({'phase': 'diagnosing'})
            self.incumbent = True
            try:
                initial = self.steady(self.measure,
                                      before_retry=lambda: self.reserve(PUBLIC_SECONDS))
            finally:
                self.incumbent = False
            if initial['state'] != 'corruption':
                self.update({'phase': 'diagnostic_complete', 'diagnostic': initial})
                return
            self.initial_crc = True
            cap = self.adapter.capabilities()
            if (cap['index'] != initial_cap['index'] or cap['lease'] or
                    cap['generation'] != self.last_measurement['after']['generation'] or
                    initial_cap['generation'] != self.last_measurement['before']['generation']):
                raise CalibrationError('Ethernet changed since the observed CRC errors')
            self.adapter.write('begin')
            lease = threading.Thread(target=self.keepalive, daemon=True)
            lease.start()
            original = self.adapter.capabilities()['index']
            candidates = self.candidates(original)
            # Fit all four banks and both full verification runs in the same
            # 256 MiB public download allowance. Keep legacy screens unchanged.
            screen_seconds = 2 if timing_limit(self.adapter) == 63 else 3
            for position, index in enumerate(candidates, 1):
                if self.cancel.is_set():
                    raise Cancelled('Public repair cancelled')
                self.reserve(screen_seconds)
                self.update({'phase': 'public_scanning', 'candidate': index,
                             'candidate_number': position, 'candidate_total': len(candidates),
                             'activity': 'applying',
                             'reserved_bytes': self.reserved_bytes,
                             'payload_limit': PUBLIC_REPAIR_MAX_BYTES})
                self.adapter.write('set ' + str(index))
                try:
                    self.ready(index)
                except CRCError:
                    continue
                except RecoveryTimeout as error:
                    lease = self.recover_start(lease, initial_cap, index, error)
                    continue
                screen = self.measure(screen_seconds)
                if screen['state'] == 'corruption':
                    continue
                if screen['state'] != 'no_errors':
                    raise Inconclusive('Public server traffic is inconclusive; original setting retained')
                self.reserve(2 * PUBLIC_SECONDS, 2)
                rounds = []
                try:
                    for repetition in range(2):
                        self.update({'phase': 'public_verifying', 'candidate': index,
                                     'verification_round': repetition + 1, 'verification_rounds': 2,
                                     'activity': 'applying'})
                        self.adapter.write('set ' + str(index))
                        self.ready(index)
                        rounds.append(self.verified_receive(index))
                except CRCError:
                    continue
                except RecoveryTimeout as error:
                    lease = self.recover_start(lease, initial_cap, index, error)
                    continue
                if self.lease_error is not None:
                    raise CalibrationError('Driver rollback lease failed')
                if self.cancel.is_set():
                    raise Cancelled('Public repair cancelled before saving')
                cap = self.adapter.capabilities()
                if (not cap['lease'] or not cap['applied'] or cap['error'] or
                        cap['index'] != index or cap['generation'] != rounds[-1]['generation'] or
                        not self.adapter.link_ready() or self.adapter.address() != rounds[-1]['source']):
                    raise CalibrationError('Ethernet changed before saving public repair')
                profile = {'schema': 2, 'kind': 'public_error_checked',
                           'identity': self.adapter.identity, 'index': index,
                           'verified_at': int(time.time()), 'verification': {'rounds': rounds}}
                if self.backend == HTTPS_BACKEND:
                    profile.update(schema=4, traffic_backend=HTTPS_BACKEND)
                self.update({'phase': 'saving', 'candidate': index})
                self.lease_stop.set()
                lease.join()

                def accept():
                    if self.cancel.is_set():
                        raise Cancelled('Public repair cancelled before saving')
                    self.adapter.write('accept')

                self.store.save(profile, self.adapter.identity, accept, maximum=timing_limit(self.adapter))
                accepted = True
                self.update({'phase': 'public_complete', 'index': index,
                             'kind': 'public_error_checked', 'gigabit_verified': False,
                             'traffic_backend': self.backend,
                             'received_bytes': self.traffic_bytes, 'reserved_bytes': self.reserved_bytes})
                return
            raise CRCError('No timing passed repeated packet checks; original setting retained')
        finally:
            self.lease_stop.set()
            if lease is not None:
                lease.join()
                if not accepted:
                    self.release_lease()


class Health:
    """Recent onboard receive evidence, plus the last verdict that outlives it.

    ``state`` is the current window's evidence; jobs and recent-CRC checks use only that.
    ``verdict`` keeps the last healthy or corrupt window until a later window shows the
    other. Quiet periods, replugs, timing changes and restarts do not clear it, and
    ``report()`` shows it to the user.
    """

    def __init__(self, store=None):
        self.store = store
        self.verdict = self.load_verdict()
        # A loaded record counts as just written, so a restart does not rewrite flash at once.
        self.persisted = (time.monotonic(), self.verdict['state']) if self.verdict else None
        self.unsaved = False
        self.failed = None
        self.reset()

    @property
    def good(self):
        return self.verdict if self.verdict is not None and self.verdict['state'] == 'healthy' else None

    @property
    def state(self):
        return self._state

    @state.setter
    def state(self, value):
        self._state = value
        if value.get('state') in ('healthy', 'corruption'):
            self.retain(value)

    def load_verdict(self):
        if self.store is None:
            return None
        try:
            record = self.store.load(HEALTH_RECORD)
        except CalibrationError as error:
            logging.getLogger('ethernet-calibration').warning('Ignoring unreadable Ethernet health record: %s', error)
            return None
        if not isinstance(record, dict) or type(record.get('measured_at')) is not int:
            return None
        crc = record.get('crc_delta')
        if not ((record.get('state') == 'healthy' and crc == 0) or
                (record.get('state') == 'corruption' and (crc is None or type(crc) is int and crc > 0))):
            return None
        return {key: record[key] for key in HEALTH_VERDICT_KEYS if key in record}

    def retain(self, value):
        if value['state'] == 'healthy' and (value.get('crc_delta', 0) != 0 or
                                            type(value.get('measured_at')) is not int):
            return
        verdict = {key: value[key] for key in HEALTH_VERDICT_KEYS if key in value}
        if type(verdict.get('measured_at')) is not int:
            verdict['measured_at'] = int(time.time())
        if verdict['state'] == 'corruption' and not (type(verdict.get('crc_delta')) is int and
                                                     verdict['crc_delta'] > 0):
            verdict.pop('crc_delta', None)
        self.verdict = verdict
        self.save()

    def invalidate(self):
        """A job saw CRC at the timing that was running before it: Good no longer holds."""
        if self.verdict is None or self.verdict['state'] == 'healthy':
            self.verdict = {'state': 'corruption', 'measured_at': int(time.time())}
        else:
            # Errors seen again: show their new time, written now rather than after the throttle.
            self.verdict = dict(self.verdict, measured_at=int(time.time()))
            self.unsaved = True
        self.save()

    def clear_corruption(self):
        """A calibration finished at a verified timing, so CRC seen before it is out of date."""
        if self.verdict is not None and self.verdict['state'] == 'corruption':
            self.verdict = None
            self.save()

    def save(self):
        if self.store is None or (self.verdict is None and self.persisted is None):
            self.unsaved = False
            return
        now = time.monotonic()
        # 'none' is never loaded, but overwrites a stale verdict where a delete could fail.
        record = self.verdict or {'state': 'none'}
        state = record['state']
        # Streaming refreshes the verdict every minute; only rewrite flash every few minutes.
        if (not self.unsaved and self.persisted is not None and self.persisted[1] == state and
                now - self.persisted[0] < HEALTH_PERSIST_SECONDS):
            return
        if (self.unsaved and self.failed is not None and self.failed[1] == state and
                now - self.failed[0] < HEALTH_RETRY_SECONDS):
            return
        try:
            self.store.replace(HEALTH_RECORD, record)
        except OSError as error:
            # Retried from later samples until it is written; reported once per failure run.
            self.unsaved = True
            logger = logging.getLogger('ethernet-calibration')
            (logger.debug if self.failed is not None else logger.error)(
                'Cannot save Ethernet health record: %s', error)
            self.failed = now, state
            if state != 'healthy':
                try:
                    # An older healthy record must not bring Good back after a restart.
                    self.store.remove(HEALTH_RECORD)
                except OSError:
                    pass
            return
        self.unsaved = False
        self.failed = None
        self.persisted = now, state

    def report(self):
        """What the user sees: corruption or no link now, else the retained verdict."""
        if self.state.get('state') in ('corruption', 'link_down') or self.verdict is None:
            return dict(self.state)
        return dict(self.verdict, retained=True)

    def reset(self):
        self.baseline = None
        self.state = {'state': 'unknown'}
        self.identity = None
        self.settle_until = None
        self.carrier_changes = None

    def rebaseline(self, now, counters):
        """Start a window that ignores link-training CRC (as the jobs' settle() does)."""
        self.baseline = now, counters
        self.settle_until = now + HEALTH_SETTLE_SECONDS

    def verified(self, adapter, observation):
        """Seed recent health from the just-completed, verified receive leg."""
        self.reset()
        self.identity = adapter.identity
        try:
            # Without it, a replug before the next sample would look like fresh corruption.
            self.carrier_changes = adapter.carrier_changes()
        except (AttributeError, OSError, ValueError):
            pass
        self.baseline = observation['ended'], observation['after']
        delta = counter_delta(observation['before'], observation['after'])
        self.state = {'state': 'healthy', 'window_seconds': observation['evidence']['seconds'],
                      'crc_delta': 0, 'rx_bytes': delta['rx_bytes'],
                      'measured_at': int(time.time())}

    def sample(self, adapter, now):
        if self.unsaved:
            self.save()
        if self.identity is not None and self.identity != adapter.identity:
            self.reset()
        self.identity = adapter.identity
        try:
            ready = adapter.link_ready()
        except OSError as error:
            # Carrier reads fail with EINVAL while the interface is administratively down.
            if error.errno != errno.EINVAL:
                raise
            ready = False
        if not ready:
            self.reset()
            self.state = {'state': 'link_down'}
            return
        counters = adapter.counters()
        try:
            carrier_changes = adapter.carrier_changes()
        except (AttributeError, OSError, ValueError):
            carrier_changes = None
        replugged = (carrier_changes is not None and self.carrier_changes is not None and
                     carrier_changes != self.carrier_changes)
        # Counters seeded by a job without a carrier count could span an unseen replug.
        unanchored = (carrier_changes is not None and self.carrier_changes is None and
                      self.baseline is not None)
        if carrier_changes is not None:
            # Keep the last good count through a failed read so a replug is still noticed.
            self.carrier_changes = carrier_changes
        if self.baseline is None:
            self.rebaseline(now, counters)
            if self.state['state'] == 'link_down':
                self.state = {'state': 'unknown'}
            return
        started, previous = self.baseline
        try:
            delta = counter_delta(previous, counters)
        except CalibrationError:
            self.reset()
            self.carrier_changes = carrier_changes
            self.rebaseline(now, counters)
            return
        if replugged:
            # CRC from before the link dropped says nothing about the new link.
            self.state = {'state': 'unknown'}
            self.rebaseline(now, counters)
            return
        if unanchored:
            if self.state.get('state') == 'corruption':
                # CRC counted since then may be link training, so it can't authorize a move.
                self.state = {key: value for key, value in self.state.items()
                              if key not in ('generation', 'measured_at')}
            self.rebaseline(now, counters)
            return
        if self.settle_until is not None:
            if started < self.settle_until:
                # The window began while the link was still training (or re-plugged), so its
                # CRC is noise: start counting again from this sample, keeping the state.
                self.baseline = now, counters
                if now >= self.settle_until:
                    self.settle_until = None
                return
            self.settle_until = None
        errors = max((value for key, value in delta.items() if key.startswith('crc:')), default=0)
        if errors:
            self.state = {'state': 'corruption', 'window_seconds': now - started,
                          'crc_delta': errors, 'rx_bytes': delta['rx_bytes'],
                          'measured_at': int(time.time()),
                          'generation': counters.get('generation')}
        if now - started >= 60:
            state = 'corruption' if errors else (
                'healthy' if delta['rx_bytes'] >= MIN_HEALTH_BYTES else 'insufficient_traffic')
            self.state = {'state': state, 'window_seconds': now - started,
                          'crc_delta': errors, 'rx_bytes': delta['rx_bytes'],
                          'measured_at': int(time.time()),
                          'generation': counters.get('generation')}
            self.baseline = now, counters
