# SPDX-License-Identifier: GPL-2.0-or-later

from pathlib import Path
import errno
import json
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'source'))
import calibration as cal
import service


def evidence():
    return {'bps': 940_000_000, 'bytes': 3_525_000_000, 'seconds': 30,
            'retransmits': 0, 'crc_delta': 0}


def profile(index=29, identity=None):
    return {'schema': 1, 'identity': identity or {'backend': cal.BACKEND},
            'index': index, 'verification': {'send': evidence(), 'receive': evidence()}}

def public_profile(index=29, identity=None):
    rounds = [{'bps': 10_000_000, 'bytes': 25_000_000, 'seconds': 20,
               'rx_bytes': 25_000_000, 'crc_delta': 0, 'interface': 'eth0',
               'source': '192.168.50.84', 'index': index, 'generation': generation}
              for generation in (1, 2)]
    return {'schema': 2, 'kind': 'public_error_checked',
            'identity': identity or {'backend': cal.BACKEND}, 'index': index,
            'verification': {'rounds': rounds}}


def https_evidence(payload=cal.PUBLIC_PAYLOAD, seconds=20):
    return {'backend': cal.LEGACY_HTTPS_BACKEND, 'endpoint': cal.HTTPS_ENDPOINT,
            'tls_verified': True, 'tls_version': 'TLSv1.3', 'certificate_sha256': 'a'*64,
            'http_status': 200, 'requested_bytes': payload, 'framing': 'content_length',
            'declared_bytes': payload, 'pacing': 'application_read', 'pacing_bps': cal.PUBLIC_RATE,
            'wire_rate_limited': False, 'wire_bytes_capped': False,
            'tcp_unique_received_bytes': payload, 'tcp_progress_seconds': seconds}


def https_profile(index=29, identity=None):
    saved = public_profile(index, identity)
    saved.update(schema=4, traffic_backend=cal.LEGACY_HTTPS_BACKEND, verified_at=1700000000)
    for item in saved['verification']['rounds']:
        item['application_bps'] = item.pop('bps')
        item.update(https_evidence())
    return saved

def slot_bytes(store):
    return {name: path.read_bytes() if path.exists() else None
            for name in ('active', 'previous')
            for path in (store.directory / (name + '.json'),)}


def iperf_result(seconds, bps=940_000_000, retransmits=27):
    """iperf3 -J summary like a Linux server sends: a healthy sender retransmits in slow start."""
    summary = {'bits_per_second': bps, 'bytes': int(bps * seconds / 8), 'seconds': seconds}
    return {'end': {'sum_sent': dict(summary, retransmits=retransmits),
                    'sum_received': dict(summary)}}


class IperfServer:
    """Stands in for run_command: answers routes and runs iperf3 per the adapter's timing."""

    def __init__(self, adapter, outcome):
        self.adapter, self.outcome = adapter, outcome
        self.calls = []
        self.handshakes = []
        self.handshake = {'end': {}}

    def __call__(self, arguments, *_, **__):
        if arguments[0] == 'ip':
            return '192.168.50.10 dev eth0'
        if '-n' in arguments:
            self.handshakes.append(list(arguments))
            if isinstance(self.handshake, Exception):
                raise self.handshake
            return json.dumps(self.handshake if isinstance(self.handshake, dict)
                              else {'error': self.handshake})
        seconds = int(arguments[arguments.index('-t') + 1])
        self.calls.append((self.adapter.index, seconds, list(self.adapter.commands)))
        result = self.outcome(self.adapter.index, seconds)
        if isinstance(result, Exception):
            raise result
        return json.dumps(result if isinstance(result, dict) else {'error': result})


class FakeAdapter:
    identity = {'backend': cal.BACKEND}
    name = 'eth0'

    def __init__(self):
        self.index = 30
        self.original = 30
        self.lease = False
        self.commands = []
        self.carrier = True
        self.speed = 1000

    def capabilities(self):
        return {'index': self.index, 'lease': self.lease, 'applied': True,
                'default_index': 0, 'error': 0, 'generation': 0}

    def link_state(self):
        return {'carrier': self.carrier, 'speed_mbps': self.speed if self.carrier else None}

    def write(self, command):
        self.commands.append(command)
        if command == 'begin':
            self.original = self.index
            self.lease = True
        elif command.startswith(('set ', 'profile ')):
            self.index = int(command.split()[1])
        elif command == 'restore':
            self.index = self.original
            self.lease = False
        elif command == 'accept':
            self.lease = False
        elif command == 'default':
            self.index = -1

    def address(self):
        return '192.168.50.84'

    def wait_ready(self, *_, **__):
        pass

    def link_ready(self):
        return True

    def link_problem(self):
        if not self.carrier:
            return 'no Ethernet link'
        return ('Ethernet is connected at %s Mb/s; calibration needs 1 Gb/s full duplex'
                % self.speed)

    def counters(self):
        return {'rx_bytes': 0, 'tx_bytes': 0, 'rx_packets': 0, 'crc:rx_crc': 0}


class PolicyTests(unittest.TestCase):
    def test_public_recovery_waits_for_ipv4_without_pinning_old_dhcp_address(self):
        adapter = object.__new__(cal.Adapter)
        cancel = mock.Mock()
        cancel.wait.return_value = False
        with mock.patch.object(adapter, 'link_ready', return_value=True), \
                mock.patch.object(adapter, 'address', side_effect=[
                    cal.CalibrationError('DHCP recovering'), '0.0.0.0', '192.168.50.48']) as address:
            adapter.wait_ready(cancel, require_address=True)
        self.assertEqual(address.call_count, 3)

    def test_missing_ipv4_is_actionable_and_transient_recovery_is_retried(self):
        adapter = object.__new__(cal.Adapter)
        adapter.name = 'eth0'
        with mock.patch('fcntl.ioctl', side_effect=OSError('no address')):
            with self.assertRaisesRegex(cal.CalibrationError, 'manual.*Network settings'):
                adapter.address()
        with mock.patch.object(adapter, 'link_ready', return_value=True), \
                mock.patch.object(adapter, 'address', side_effect=[
                    cal.CalibrationError('address recovering'), '192.168.50.84']) as address:
            cancel = mock.Mock()
            cancel.wait.return_value = False
            adapter.wait_ready(cancel, '192.168.50.84')
        self.assertEqual(address.call_count, 2)

    def test_link_not_ready_reports_what_was_seen_without_blaming_the_cable(self):
        cases = (({'carrier': '0'}, None, 'no Ethernet link'),
                 ({'speed': '100', 'duplex': 'full'}, None, 'connected at 100 Mb/s;'),
                 ({'speed': '1000', 'duplex': 'half'}, None, '1000 Mb/s half duplex'),
                 ({'speed': '-1', 'duplex': 'unknown'}, None, 'speed is not known'),
                 ({}, '0.0.0.0', 'no IPv4 address'))
        for files, address, expected in cases:
            with self.subTest(expected=expected), tempfile.TemporaryDirectory() as directory:
                adapter = object.__new__(cal.Adapter)
                adapter.root = Path(directory)
                for name, value in dict({'carrier': '1', 'speed': '1000', 'duplex': 'full'},
                                        **files).items():
                    (adapter.root / name).write_text(value + '\n')
                cancel = mock.Mock()
                cancel.wait.return_value = False
                with mock.patch.object(adapter, 'address', return_value=address or '192.168.50.84'), \
                        mock.patch.object(cal.time, 'monotonic', side_effect=[0, 0, 21]):
                    with self.assertRaises(cal.CandidateError) as raised:
                        adapter.wait_ready(cancel, require_address=True)
                self.assertIn(expected, str(raised.exception))
                self.assertNotIn('cable', str(raised.exception).lower())
                self.assertEqual(raised.exception.reason, 'link')

    def test_slow_server_with_crc_at_current_timing_reports_both(self):
        job = cal.Job(FakeAdapter(), mock.Mock(), '192.168.50.10', 5201, False, mock.Mock())
        job.reference = cal.CRCError('CRC errors detected')
        slow = cal.CandidateError('slow', reason='slow', bps=285_000_000)
        result = job.diagnose({5: slow, 4: cal.CRCError('CRC errors detected')}, 30)
        self.assertIsInstance(result, cal.Inconclusive)
        self.assertEqual(result.reason, 'too_slow')
        self.assertIn('Packet errors were seen at the current timing', str(result))
        self.assertIn('285 Mbit/s', str(result))
        self.assertNotIn('wired gigabit', str(result))
        self.assertNotIn('cable', str(result).lower())

    def test_endpoint_requires_public_consent_and_valid_port(self):
        self.assertEqual(cal.endpoint('192.168.50.10', 5201), ('192.168.50.10', 5201))
        for address, port in [('1.1.1.1', 5201), ('127.0.0.1', 5201),
                              ('239.0.0.1', 5201), ('192.168.50.10', True),
                              ('192.168.50.10', 65536)]:
            with self.subTest(address=address, port=port), self.assertRaises(cal.CalibrationError):
                cal.endpoint(address, port)
        self.assertEqual(cal.endpoint('1.1.1.1', 5201, True, True), ('1.1.1.1', 5201))

    def test_windows_do_not_cross_inversion_banks_or_wrap(self):
        self.assertEqual(cal.choose_window({14, 15, 16, 17}), (14, [14, 15]))
        self.assertEqual(cal.choose_window({0, 1, 30, 31}), (0, [0, 1]))
        self.assertEqual(cal.choose_window({28, 29, 30, 31}), (29, [28, 31]))
        self.assertEqual(cal.choose_window({1, 2, 3, 28, 29, 30}, 29), (29, [28, 30]))

    def test_new_rx_banks_are_independent(self):
        for edge in (15, 31, 47):
            clean = {edge - 1, edge, edge + 1, edge + 2}
            self.assertEqual(cal.choose_window(clean), (edge - 1, [edge - 1, edge]))
            self.assertEqual(cal.ShareJob.segment(dict.fromkeys(clean, True), edge + 1),
                             [edge + 1, edge + 2])
            saved = dict(profile(edge), window=[edge - 1, edge + 2])
            with self.assertRaises(cal.CalibrationError):
                cal.validate_profile(saved, saved['identity'])

    def test_only_explicit_capability_enables_new_banks(self):
        with tempfile.TemporaryDirectory() as path, mock.patch.object(cal, 'DT_ROOT', Path(path)):
            root = Path(path)
            for name, value in [('model', 'UGOOS AM6B'), ('amlogic-dt-id', 'g12b_AM6b_b4g'),
                                ('address', '00:00:00:00:00:00')]:
                (root / name).write_text(value)
            for value in (None, 31, 32, 63, 64, '63', True):
                cap = dict(backend=cal.BACKEND, abi=1)
                if value is not None:
                    cap['max_index'] = value
                (root / 'ce_calibration').write_text(json.dumps(cap))
                self.assertEqual(cal.timing_limit(cal.Adapter(root)), 63 if value == 63 else 31)

    def test_narrow_windows_prefer_current_but_wider_windows_win(self):
        self.assertEqual(cal.choose_window({31}), (31, [31, 31]))
        self.assertEqual(cal.choose_window({30, 31}, 31), (31, [30, 31]))
        self.assertEqual(cal.choose_window({30, 31}, 29), (30, [30, 31]))
        self.assertEqual(cal.choose_window({1, 2, 3, 30, 31}, 30), (2, [1, 3]))
        with self.assertRaises(cal.CalibrationError):
            cal.choose_window(set())

    def test_narrow_saved_profiles_require_every_repeated_round(self):
        saved = profile(30)
        saved['window'] = [30, 31]
        with self.assertRaises(cal.CalibrationError):
            cal.validate_profile(saved, saved['identity'])
        saved['verification']['rounds'] = [
            {'send': evidence(), 'receive': evidence()} for _ in range(2)]
        self.assertEqual(cal.validate_profile(saved, saved['identity']), 30)
        saved['verification']['rounds'][0]['receive']['crc_delta'] = 1
        with self.assertRaises(cal.CalibrationError):
            cal.validate_profile(saved, saved['identity'])
        saved['verification']['rounds'][0]['receive']['crc_delta'] = 0
        saved['window'] = [15, 30]
        with self.assertRaises(cal.CalibrationError):
            cal.validate_profile(saved, saved['identity'])

    def test_verification_rejects_errors_low_load_and_wrong_interface(self):
        before = {'rx_bytes': 0, 'tx_bytes': 0, 'rx_packets': 0, 'crc:rx_crc': 12}
        after = dict(before, rx_bytes=4_000_000_000, tx_bytes=4_000_000_000)
        result = {'end': {'sum_sent': evidence(),
                          'sum_received': evidence()}}
        for summary in result['end'].values():
            summary['bits_per_second'] = summary.pop('bps')
        cal.verify_measurement(result, before, after, True, 30)
        with self.assertRaises(cal.CandidateError):
            cal.verify_measurement(result, before, dict(after, **{'crc:rx_crc': 13}), True, 30)
        with self.assertRaises(cal.CalibrationError):
            cal.verify_measurement(result, before, dict(after, rx_bytes=1), True, 30)
        with self.assertRaises(cal.CalibrationError):
            cal.verify_measurement(result, before, dict(after, **{'crc:rx_crc': 0}), True, 30)
        result['end']['sum_received']['bits_per_second'] = 1_000_000
        with self.assertRaises(cal.CandidateError):
            cal.verify_measurement(result, before, after, True, 30)

    def test_reverse_test_accepts_server_without_retransmit_counter(self):
        before = {'rx_bytes': 0, 'tx_bytes': 0, 'rx_packets': 0, 'crc:rx_crc': 0}
        after = dict(before, rx_bytes=4_000_000_000, tx_bytes=4_000_000_000)
        result = {'end': {'sum_sent': evidence(), 'sum_received': evidence()}}
        for summary in result['end'].values():
            summary['bits_per_second'] = summary.pop('bps')
        del result['end']['sum_sent']['retransmits']
        self.assertEqual(cal.verify_measurement(result, before, after, True, 30)['retransmits'], 0)
        with self.assertRaises(cal.CalibrationError):
            cal.verify_measurement(result, before, after, False, 30)

    def test_sender_retransmits_are_recorded_not_rejected(self):
        before = {'rx_bytes': 0, 'tx_bytes': 0, 'rx_packets': 0, 'crc:rx_crc': 0}
        after = dict(before, rx_bytes=4_000_000_000, tx_bytes=4_000_000_000)
        for reverse in (True, False):
            result = iperf_result(30, retransmits=27)
            self.assertEqual(cal.verify_measurement(result, before, after, reverse, 30)
                             ['retransmits'], 27)
        with self.assertRaises(cal.CRCError):
            cal.verify_measurement(result, before, dict(after, **{'crc:rx_crc': 1}), True, 30)
        with self.assertRaises(cal.CandidateError) as slow:
            cal.verify_measurement(iperf_result(30, bps=285_000_000), before, after, True, 30)
        self.assertEqual((slow.exception.reason, slow.exception.bps), ('slow', 285_000_000))
        saved = profile()
        saved['verification']['receive']['retransmits'] = 27
        self.assertEqual(cal.validate_profile(saved, saved['identity']), 29)
        saved['verification']['receive']['retransmits'] = -1
        with self.assertRaises(cal.CalibrationError):
            cal.validate_profile(saved, saved['identity'])

    def test_malformed_or_missing_verification_is_not_a_pass(self):
        for result in ({}, {'end': {}}, {'end': {'sum_received': evidence()}}):
            with self.assertRaises(cal.CalibrationError):
                cal.verify_measurement(result, {}, {}, True, 30)
        saved = profile()
        saved['verification']['send']['bps'] = float('nan')
        with self.assertRaises(cal.CalibrationError):
            cal.validate_profile(saved, saved['identity'])

    def test_reopen_is_detected_even_when_crc_counters_were_zero(self):
        with self.assertRaises(cal.CalibrationError):
            cal.counter_delta({'generation': 1, 'crc:rx_crc': 0},
                              {'generation': 2, 'crc:rx_crc': 0})

    def test_profile_identity_and_range_are_revalidated(self):
        saved = profile()
        for changed in ({'backend': 'other'},):
            with self.assertRaises(cal.CalibrationError):
                cal.validate_profile(saved, changed)
        for index in (32, 39, 63):
            self.assertEqual(cal.validate_profile(profile(index), saved['identity']), index)
            with self.assertRaises(cal.CalibrationError):
                cal.validate_profile(profile(index), saved['identity'], 31)
        for index in (-1, 64, True):
            with self.assertRaises(cal.CalibrationError):
                cal.validate_profile(profile(index), saved['identity'])


class TransactionTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.store = cal.ProfileStore(self.temporary.name)
        self.adapter = FakeAdapter()

    def test_legacy_save_preserves_restorable_fallback_after_downgrade(self):
        self.store.replace('active', profile(39))
        self.store.replace('previous', profile(20))
        self.store.save(profile(7), self.adapter.identity, lambda: None, maximum=31)
        self.assertEqual(self.store.load('previous'), profile(20))
        with self.assertRaises(cal.CalibrationError):
            self.store.save(profile(39), self.adapter.identity, lambda: None, maximum=31)

    def test_failed_driver_accept_restores_previous_profile(self):
        previous = profile(30)
        self.store.replace('active', previous)
        with self.assertRaises(OSError):
            self.store.save(profile(), self.adapter.identity,
                            mock.Mock(side_effect=OSError('driver refused')))
        self.assertEqual(self.store.load(), previous)
        self.assertIsNone(self.store.load('previous'))

    def test_failed_first_save_does_not_create_active_profile(self):
        with mock.patch.object(self.store, 'replace', side_effect=OSError('full disk')):
            with self.assertRaises(OSError):
                self.store.save(profile(), self.adapter.identity, mock.Mock())
        self.assertIsNone(self.store.load())

    def test_failed_accept_restores_both_original_slot_bytes(self):
        for name, value in (('active', profile(30)), ('previous', profile(31))):
            (self.store.directory / (name + '.json')).write_text(
                json.dumps(value, indent=2) + '\n')
        before = slot_bytes(self.store)
        with self.assertRaises(OSError):
            self.store.save(profile(), self.adapter.identity,
                            mock.Mock(side_effect=OSError('accept failed')))
        self.assertEqual(slot_bytes(self.store), before)

    def test_status_with_admin_down_interface_and_rejected_timing_then_clear(self):
        self.store.replace('active', profile(4))
        self.store.replace('previous', profile(29))
        self.adapter.index = -1
        self.adapter.carrier = False
        capabilities = self.adapter.capabilities
        def rejected():
            return dict(capabilities(), rejected=4, applied=False)
        worker = service.Service(self.store)
        with mock.patch.object(self.adapter, 'link_ready', side_effect=OSError(22, 'Invalid argument')), \
                mock.patch.object(self.adapter, 'capabilities', side_effect=rejected), \
                mock.patch.object(service, 'adapters', return_value=[self.adapter]), \
                mock.patch.object(service, 'BOOT_STATUS', Path(self.temporary.name) / 'missing'):
            status = worker.status()
        self.assertFalse(status['adapter']['gigabit_full'])
        self.assertFalse(status['adapter']['carrier'])
        self.assertEqual(status['health'], {'state': 'link_down'})
        self.assertEqual(status['profile']['configured_index'], 4)
        self.assertIn('saved timing 4 was not used', status['application_error'])
        with mock.patch.object(service, 'boot_status'):
            worker.control('clear', self.adapter)
        self.assertIsNone(self.store.load())
        self.assertEqual(self.store.load('previous')['index'], 4)

    def test_clear_reports_success_when_only_boot_record_fails(self):
        self.store.replace('active', profile(30))
        with mock.patch.object(service, 'boot_status', side_effect=OSError('run full')):
            service.Service(self.store).control('clear', self.adapter)
        self.assertIsNone(self.store.load())
        self.assertEqual(self.adapter.index, -1)

    def test_repeat_calibration_at_same_timing_keeps_distinct_previous(self):
        self.store.replace('active', profile(30))
        self.store.replace('previous', profile(25))
        self.store.save(profile(30), self.adapter.identity, lambda: None)
        self.assertEqual(self.store.load()['index'], 30)
        self.assertEqual(self.store.load('previous')['index'], 25)

    def test_restore_over_invalid_active_keeps_valid_previous(self):
        self.store.replace('active', {'schema': 1, 'index': 29})
        self.store.replace('previous', profile(25))
        with mock.patch.object(service, 'boot_status'):
            service.Service(self.store).control('restore', self.adapter)
        self.assertEqual(self.store.load()['index'], 25)
        self.assertEqual(self.store.load('previous')['index'], 25)
        self.assertEqual(self.adapter.index, 25)

    def test_restore_lan_over_public_keeps_public_as_previous(self):
        self.store.replace('active', public_profile(21))
        self.store.replace('previous', profile(25))
        active = slot_bytes(self.store)['active']
        with mock.patch.object(service, 'boot_status'):
            service.Service(self.store).control('restore', self.adapter)
        self.assertEqual(self.store.load()['index'], 25)
        self.assertEqual(slot_bytes(self.store)['previous'], active)

    def test_restore_names_a_slow_link_instead_of_blaming_the_timing(self):
        self.store.replace('active', profile(30))
        self.store.replace('previous', profile(25))
        before = slot_bytes(self.store)
        self.adapter.speed = 100
        with mock.patch.object(self.adapter, 'wait_ready',
                               side_effect=cal.CalibrationError('No gigabit link')), \
                mock.patch.object(service, 'boot_status'):
            with self.assertRaisesRegex(cal.CalibrationError,
                                        r'100 Mb/s instead of 1 Gb/s.*earlier timing was put back$'):
                service.Service(self.store).control('restore', self.adapter)
        self.assertEqual(slot_bytes(self.store), before)
        self.assertEqual(self.adapter.index, 30)

    def test_restore_reports_a_refused_rollback_even_on_a_slow_link(self):
        self.store.replace('active', profile(30))
        self.store.replace('previous', profile(25))
        before = slot_bytes(self.store)
        self.adapter.speed = 100
        write = self.adapter.write

        def refuse_rollback(command):
            if command == 'profile 30':
                raise OSError(22, 'refused')
            write(command)
        with mock.patch.object(self.adapter, 'wait_ready',
                               side_effect=cal.CalibrationError('No gigabit link')), \
                mock.patch.object(self.adapter, 'write', side_effect=refuse_rollback), \
                mock.patch.object(service, 'boot_status'):
            with self.assertRaisesRegex(cal.CalibrationError, 'earlier timing could not be put back') as caught:
                service.Service(self.store).control('restore', self.adapter)
        self.assertNotIn('was put back', str(caught.exception))
        self.assertEqual(slot_bytes(self.store), before)
        self.assertEqual(self.adapter.index, 25)

    def test_clear_oversized_profile_fails_before_driver_or_slot_changes(self):
        self.store.directory.joinpath('active.json').write_bytes(b'x' * (64 * 1024 + 1))
        self.store.replace('previous', profile(30))
        before = slot_bytes(self.store)
        worker = service.Service(self.store)
        worker.run_control('clear', self.adapter)
        self.assertEqual(worker.result['phase'], 'failed')
        self.assertIn('too large', worker.result['error'])
        self.assertEqual(slot_bytes(self.store), before)
        self.assertEqual(self.adapter.commands, [])

    def test_clear_public_active_preserves_genuine_previous_lan_bytes(self):
        self.store.replace('active', public_profile(29))
        self.adapter.index = 29
        path = self.store.directory / 'previous.json'
        path.write_text(json.dumps(profile(30), indent=2) + '\n')
        before = path.read_bytes()
        with mock.patch.object(service, 'boot_status'):
            service.Service(self.store).control('clear', self.adapter)
        self.assertIsNone(self.store.load())
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(self.adapter.index, -1)

    def test_clear_invalid_active_does_not_replace_verified_previous(self):
        self.store.replace('active', {'schema': 1, 'index': 29})
        self.store.replace('previous', profile(30))
        previous = slot_bytes(self.store)['previous']
        with mock.patch.object(service, 'boot_status'):
            service.Service(self.store).control('clear', self.adapter)
        self.assertIsNone(self.store.load())
        self.assertEqual(slot_bytes(self.store)['previous'], previous)

    def test_failed_default_does_not_change_either_slot(self):
        self.store.replace('active', public_profile(29))
        self.store.replace('previous', profile(30))
        before = slot_bytes(self.store)
        with mock.patch.object(self.adapter, 'write', side_effect=OSError('default refused')):
            with self.assertRaises(OSError):
                service.Service(self.store).control('clear', self.adapter)
        self.assertEqual(slot_bytes(self.store), before)

    def test_clear_failure_after_unlink_restores_slots_and_runtime(self):
        self.store.replace('active', profile(30))
        self.store.replace('previous', profile(29))
        before = slot_bytes(self.store)
        remove = self.store.remove_active
        def failing_remove():
            remove()
            raise OSError('directory fsync failed')
        with mock.patch.object(self.store, 'remove_active', side_effect=failing_remove):
            with self.assertRaises(OSError):
                service.Service(self.store).control('clear', self.adapter)
        self.assertEqual(slot_bytes(self.store), before)
        self.assertEqual(self.adapter.index, 30)

    def test_clear_failure_after_previous_write_restores_both_bytes(self):
        self.store.replace('active', profile(30))
        self.store.replace('previous', profile(29))
        before = slot_bytes(self.store)
        replace = self.store.replace
        def failing_replace(name, value):
            replace(name, value)
            raise OSError('previous fsync failed')
        with mock.patch.object(self.store, 'replace', side_effect=failing_replace):
            with self.assertRaises(OSError):
                service.Service(self.store).control('clear', self.adapter)
        self.assertEqual(slot_bytes(self.store), before)
        self.assertEqual(self.adapter.index, 30)

    def test_restore_waits_for_link_before_completing_without_certifying_health(self):
        previous = profile()
        self.store.replace('previous', previous)
        worker = service.Service(self.store)
        worker.current_adapter = self.adapter
        worker.thread = mock.Mock()
        worker.thread.is_alive.return_value = True
        worker.update({'phase': 'restoring'})

        def recovering(cancel):
            self.assertEqual(self.adapter.index, previous['index'])
            status = worker.status()
            self.assertTrue(status['busy'])
            self.assertEqual(status['phase'], 'restoring')
            self.assertEqual(status['health']['state'], 'reconnecting')

        with mock.patch.object(self.adapter, 'wait_ready', side_effect=recovering), \
                mock.patch.object(service, 'boot_status') as receipt:
            worker.run_control('restore', self.adapter)
        self.assertEqual(worker.result['phase'], 'restored')
        self.assertEqual(worker.health.state['state'], 'unknown')
        receipt.assert_called_once_with({'state': 'applied', 'index': previous['index']})

    def test_restore_reports_failed_link_or_driver_application_not_success(self):
        for failed_link in (True, False):
            with self.subTest(failed_link=failed_link):
                self.store.replace('active', public_profile(28))
                self.store.replace('previous', profile())
                self.adapter.index = 28
                before = slot_bytes(self.store)
                worker = service.Service(self.store)
                writes = []
                write = self.adapter.write
                def recording(value):
                    writes.append(value)
                    write(value)
                with mock.patch.object(self.adapter, 'wait_ready',
                        side_effect=cal.CandidateError('Gigabit link did not recover')
                        if failed_link else None), \
                        mock.patch.object(self.adapter, 'capabilities',
                            side_effect=[{'index': 28, 'applied': True},
                                         {'index': 29, 'applied': False},
                                         {'index': 28, 'applied': True}]), \
                        mock.patch.object(self.adapter, 'write', side_effect=recording), \
                        mock.patch.object(service, 'boot_status') as receipt:
                    worker.run_control('restore', self.adapter)
                self.assertEqual(worker.result['phase'], 'failed')
                self.assertIn('did not recover' if failed_link else 'not applied',
                              worker.result['error'])
                receipt.assert_not_called()
                self.assertEqual(slot_bytes(self.store), before)
                self.assertEqual(writes, ['profile 29', 'profile 28'])

    def test_restore_saves_only_after_the_link_is_back(self):
        self.store.replace('active', public_profile(28))
        self.store.replace('previous', profile())
        self.adapter.index = 28
        saved_during_check = []
        def ready(*_):
            saved_during_check.append(self.store.load()['index'])
        worker = service.Service(self.store)
        with mock.patch.object(self.adapter, 'wait_ready', side_effect=ready), \
                mock.patch.object(service, 'boot_status'):
            worker.run_control('restore', self.adapter)
        self.assertEqual(worker.result['phase'], 'restored')
        self.assertEqual(saved_during_check, [28])
        self.assertEqual(self.store.load()['index'], 29)

    def test_restore_reports_when_the_rollback_does_not_reconnect_either(self):
        self.store.replace('active', public_profile(28))
        self.store.replace('previous', profile())
        self.adapter.index = 28
        worker = service.Service(self.store)
        with mock.patch.object(self.adapter, 'wait_ready',
                               side_effect=cal.CandidateError('Gigabit link did not recover')), \
                mock.patch.object(service, 'boot_status'):
            worker.run_control('restore', self.adapter)
        self.assertEqual(worker.result['phase'], 'failed')
        self.assertIn('did not reconnect', worker.result['error'])
        self.assertEqual(self.adapter.index, 28)
        self.assertEqual(self.store.load()['index'], 28)

    def test_failed_lease_restore_keeps_the_reason_the_test_stopped(self):
        job = cal.Job.__new__(cal.Job)
        job.adapter = self.adapter
        self.adapter.lease = True
        with mock.patch.object(self.adapter, 'write', side_effect=OSError('reopen failed')):
            with self.assertRaises(cal.CalibrationError) as caught:
                try:
                    raise cal.Cancelled('Calibration cancelled')
                finally:
                    job.release_lease()
        self.assertIn('Calibration cancelled', str(caught.exception))
        self.assertIn('reopen failed', str(caught.exception))

    def test_invalid_old_identity_does_not_prevent_verified_recalibration(self):
        self.store.replace('active', profile(identity={'backend': 'old'}))
        self.store.save(profile(), self.adapter.identity, mock.Mock())
        self.assertEqual(self.store.load()['identity'], self.adapter.identity)
        self.assertEqual(self.store.load('previous')['identity'], {'backend': 'old'})

    def job(self):
        job = cal.Job(self.adapter, self.store, '192.168.50.10', 5201, False, mock.Mock())
        self.addCleanup(mock.patch.stopall)
        mock.patch.object(cal, 'LINK_SETTLE_SECONDS', 0).start()
        mock.patch.object(cal, 'RECONNECT_SETTLE_SECONDS', 0).start()
        mock.patch.object(cal, 'adapters', return_value=[self.adapter]).start()
        mock.patch.object(cal, 'run_command', return_value='192.168.50.10 dev eth0').start()
        mock.patch.object(cal.Job, 'reachable').start()
        return job

    def test_unreachable_lan_server_fails_before_any_timing_change(self):
        job = cal.Job(self.adapter, self.store, '192.168.50.10', 5201, False, mock.Mock())
        with mock.patch.object(cal, 'adapters', return_value=[self.adapter]), \
                mock.patch.object(cal, 'run_command', return_value='192.168.50.10 dev eth0'), \
                mock.patch.object(job, 'measure', side_effect=cal.CandidateError(
                    'timed out', reason='timeout')), \
                mock.patch.object(cal.socket, 'socket', side_effect=AssertionError('bare connect')), \
                mock.patch.object(cal, 'run_command', return_value=json.dumps(
                    {'error': 'unable to connect to server: Connection refused'})) as command:
            command.side_effect = lambda arguments, *a, **k: (
                '192.168.50.10 dev eth0' if arguments[0] == 'ip' else command.return_value)
            with self.assertRaises(cal.Inconclusive) as raised:
                job.run()
        self.assertEqual(raised.exception.reason, 'unreachable')
        self.assertEqual(self.adapter.commands, [])

    def test_server_check_after_a_timeout_is_a_real_iperf3_exchange(self):
        # A bare TCP connect makes the iPerf3 server log "unable to receive cookie".
        def timed_out_with_crc(index, seconds):
            if seconds == 2 and not self.adapter.commands:
                return cal.CandidateError('Traffic timed out at this timing candidate',
                                          reason='timeout')
            return self.crc_at(lambda index, seconds, leased: index >= 26)(index, seconds)

        for handshake, reachable in (({'end': {}}, True),
                                     ('the server is busy running a test. try again later', True),
                                     ('unable to receive results from server', True),
                                     ('unable to connect stream: Connection refused', True),
                                     # Killed at the deadline, long after the connect timeout.
                                     (cal.CandidateError('Traffic timed out at this timing candidate',
                                                         reason='timeout'), True),
                                     ('unable to connect to server: Connection refused', False),
                                     ('unable to connect to server - server may have stopped '
                                      'running or use a different port, firewall issue, etc.: '
                                      'Connection timed out', False),
                                     ('unable to connect to server: No route to host', False)):
            with self.subTest(handshake=handshake):
                self.store = cal.ProfileStore(tempfile.mkdtemp())
                job, server = self.lan_job(timed_out_with_crc)
                job.recent_crc = True
                server.handshake = handshake
                with mock.patch.object(cal.socket, 'socket',
                                       side_effect=AssertionError('bare connect')):
                    if reachable:
                        job.run()
                    else:
                        with self.assertRaises(cal.Inconclusive) as raised:
                            job.run()
                        self.assertEqual(raised.exception.reason, 'unreachable')
                self.assertEqual(len(server.handshakes), 1)
                self.assertEqual(server.handshakes[0][server.handshakes[0].index('--bind-dev'):],
                                 ['--bind-dev', 'eth0', '-B', '192.168.50.84', '-J',
                                  '--connect-timeout', '3000', '-n', '1K', '-l', '1K'])
                if reachable:
                    self.assertLess(self.store.load()['index'], 26)
                else:
                    self.assertEqual((self.adapter.index, self.adapter.commands), (30, []))
                    self.assertIsNone(self.store.load())

    def test_a_clean_first_probe_needs_no_separate_server_check(self):
        job, server = self.lan_job(lambda index, seconds: iperf_result(seconds))
        with mock.patch.object(cal.socket, 'socket', side_effect=AssertionError('bare connect')):
            job.run()
        self.assertEqual(server.handshakes, [])

    def lan_job(self, outcome):
        self.adapter = TrafficAdapter()
        job = cal.Job(self.adapter, self.store, '192.168.50.10', 5201, False, mock.Mock())
        job.cancel = mock.Mock()
        job.cancel.is_set.return_value = False
        job.cancel.wait.return_value = False
        server = IperfServer(self.adapter, outcome)
        self.addCleanup(mock.patch.stopall)
        mock.patch.object(cal, 'LINK_SETTLE_SECONDS', 0).start()
        mock.patch.object(cal, 'RECONNECT_SETTLE_SECONDS', 0).start()
        mock.patch.object(cal, 'adapters', return_value=[self.adapter]).start()
        mock.patch.object(cal, 'run_command', side_effect=server).start()
        return job, server

    def test_healthy_nic_with_linux_server_retransmits_keeps_current_timing(self):
        job, server = self.lan_job(lambda index, seconds: iperf_result(seconds))
        job.run()
        self.assertIsNone(self.store.load())
        self.assertEqual((self.adapter.index, self.adapter.lease, self.adapter.commands),
                         (30, False, []))
        # Quick check, then full send and receive tests, all at the current timing.
        self.assertEqual(server.calls, [(30, 2, []), (30, 30, []), (30, 30, [])])
        last = job.notify.call_args[0][0]
        self.assertEqual({key: last[key] for key in ('phase', 'index', 'changed', 'kept')},
                         {'phase': 'complete', 'index': 30, 'changed': False, 'kept': True})
        self.assertIsNotNone(job.last_measurement)

    def reconnecting_lan_job(self, bounces, first=None, crc=5):
        """Saved timing 30; the listed current-timing checks (by call number) see a reconnect.

        A reconnect adds link-training CRC errors and moves the carrier count, as in
        pannal's review repro: the IP address, link speed and driver generation stay the same.
        """
        carrier = [4]

        def outcome(index, seconds):
            if len(server.calls) in bounces:
                carrier[0] += 2
                self.adapter.crc += crc
                if first is not None and len(server.calls) == 1:
                    return first
            return iperf_result(seconds)

        job, server = self.lan_job(outcome)
        self.adapter.carrier_changes = lambda: carrier[0]
        self.store.replace('active', profile(30, self.adapter.identity))
        self.store.replace('previous', profile(25, self.adapter.identity))
        return job, server, slot_bytes(self.store)

    def test_a_reconnect_during_the_current_check_is_measured_again_not_scanned(self):
        job, server, before = self.reconnecting_lan_job({2})
        job.run()
        self.assertEqual(slot_bytes(self.store), before)
        self.assertEqual((self.adapter.index, self.adapter.lease, self.adapter.commands),
                         (30, False, []))
        self.assertEqual(server.calls, [(30, 2, []), (30, 30, []), (30, 30, []), (30, 30, [])])
        last = job.notify.call_args[0][0]
        self.assertEqual({key: last[key] for key in ('phase', 'index', 'changed', 'kept')},
                         {'phase': 'complete', 'index': 30, 'changed': False, 'kept': True})

    def test_a_reconnect_during_the_first_probe_is_measured_again(self):
        for first in (None, cal.CandidateError('Traffic timed out at this timing candidate',
                                               reason='timeout')):
            with self.subTest(first=first):
                job, server, before = self.reconnecting_lan_job({1}, first)
                job.run()
                self.assertEqual(slot_bytes(self.store), before)
                self.assertEqual((self.adapter.index, self.adapter.commands), (30, []))
                self.assertEqual(server.calls, [(30, 2, []), (30, 2, []), (30, 30, []),
                                                (30, 30, [])])
                self.assertEqual(server.handshakes, [])

    def test_reconnects_during_both_current_checks_change_nothing(self):
        job, server, before = self.reconnecting_lan_job({2, 3})
        with self.assertRaises(cal.Inconclusive) as raised:
            job.run()
        self.assertEqual(raised.exception.reason, 'reconnected')
        self.assertNotIn('cable', str(raised.exception).lower())
        self.assertEqual(slot_bytes(self.store), before)
        self.assertEqual((self.adapter.index, self.adapter.commands), (30, []))
        self.assertEqual(len(server.calls), 3)

    def assert_nothing_changed(self, job, before):
        with self.assertRaises(cal.Inconclusive) as raised:
            job.run()
        self.assertEqual(raised.exception.reason, 'reconnected')
        self.assertEqual(slot_bytes(self.store), before)
        self.assertEqual((self.adapter.index, self.adapter.commands), (30, []))
        return raised.exception

    def test_another_reconnect_while_settling_changes_nothing(self):
        job, server, before = self.reconnecting_lan_job({2})
        settle = job.settle

        def bounce(*args):
            if self.adapter.carrier_changes() == 6:
                self.adapter.carrier_changes = lambda: 9
            return settle(*args)

        job.settle = bounce
        self.assert_nothing_changed(job, before)

    def test_crc_from_before_a_reconnect_does_not_force_the_scan(self):
        job, server, before = self.reconnecting_lan_job({1})
        job.recent_crc = True
        job.run()
        self.assertEqual(slot_bytes(self.store), before)
        self.assertEqual((self.adapter.index, self.adapter.commands), (30, []))
        self.assertEqual(server.calls, [(30, 2, []), (30, 2, []), (30, 30, []), (30, 30, [])])

    def test_a_link_that_does_not_come_back_after_a_reconnect_changes_nothing(self):
        job, server, before = self.reconnecting_lan_job({1})
        job.recent_crc = True
        ready = job.wait_ready

        def lost(*args, **kwargs):
            if self.adapter.carrier_changes() != 4:
                raise cal.CandidateError('Gigabit link did not recover', reason='link')
            return ready(*args, **kwargs)

        job.wait_ready = lost
        self.assert_nothing_changed(job, before)
        self.assertEqual(len(server.calls), 1)

    def test_a_new_address_after_a_reconnect_changes_nothing(self):
        job, server, before = self.reconnecting_lan_job({2})
        ready = job.wait_ready

        def renumbered(*args, **kwargs):
            ready(*args, **kwargs)
            if self.adapter.carrier_changes() != 4:
                self.adapter.address = lambda: '192.168.50.77'

        job.wait_ready = renumbered
        self.assert_nothing_changed(job, before)

    def test_an_inconclusive_check_during_a_reconnect_is_reported_as_the_reconnect(self):
        job, server, before = self.reconnecting_lan_job({1}, cal.Inconclusive('slow server',
                                                                              reason='unverified'))
        error = self.assert_nothing_changed(job, before)
        self.assertIn('reconnected', str(error))

    def test_reconnect_noise_does_not_retract_good_but_later_crc_does(self):
        job, server, before = self.reconnecting_lan_job({2})
        calls = []
        hook = lambda started: calls.append(started)
        hook.rebase = lambda carrier: calls.append(('rebase', carrier))
        job.on_current_crc = hook
        job.run()
        self.assertEqual(calls, [('rebase', 6)])

    def test_a_clean_check_with_a_reconnect_rebases_and_later_crc_still_counts(self):
        # A clean probe that contains a reconnect is retaken without the old-link CRC flag;
        # genuine CRC in the later receive check still retracts Good and starts the scan.
        job, server, before = self.reconnecting_lan_job({1}, crc=0)
        job.recent_crc = True
        outcome = server.outcome

        def crc_after_retry(index, seconds):
            if len(server.calls) == 4:
                self.adapter.crc += 5
            return outcome(index, seconds)

        server.outcome = crc_after_retry
        calls = []
        hook = lambda started: calls.append(started)
        hook.rebase = lambda carrier: calls.append(('rebase', carrier))
        job.on_current_crc = hook
        job.run()
        self.assertEqual(calls[0], ('rebase', 6))
        self.assertEqual(len(calls), 2)
        self.assertIsNotNone(calls[1])
        self.assertIn('set 0', self.adapter.commands)

    def test_current_timing_crc_without_a_reconnect_still_starts_the_scan(self):
        job, server, before = self.reconnecting_lan_job(set())
        outcome = server.outcome

        def crc_once(index, seconds):
            if len(server.calls) == 2:
                self.adapter.crc += 5
            return outcome(index, seconds)

        server.outcome = crc_once
        job.run()
        self.assertIn('set 0', self.adapter.commands)
        self.assertNotEqual(slot_bytes(self.store), before)

    def test_an_unreadable_carrier_count_after_crc_is_measured_again(self):
        job, server, before = self.reconnecting_lan_job(set())
        reads = iter([4, OSError(5, 'EIO')])

        def carrier():
            value = next(reads, 4)
            if isinstance(value, Exception):
                raise value
            return value

        outcome = server.outcome

        def crc_once(index, seconds):
            if len(server.calls) == 1:
                self.adapter.crc += 5
            return outcome(index, seconds)

        server.outcome = crc_once
        self.adapter.carrier_changes = carrier
        job.run()
        self.assertEqual(slot_bytes(self.store), before)
        self.assertEqual((self.adapter.index, self.adapter.commands), (30, []))

    def crc_at(self, bad):
        """Outcome that adds CRC errors whenever bad(index, seconds, leased) is true."""
        def outcome(index, seconds):
            if bad(index, seconds, bool(self.adapter.commands)):
                self.adapter.crc += 5
            return iperf_result(seconds)
        return outcome

    def test_slow_clean_current_timing_is_kept_not_searched(self):
        job, server = self.lan_job(
            lambda index, seconds: iperf_result(seconds, bps=500_000_000)
            if seconds == 30 else iperf_result(seconds))
        with self.assertRaises(cal.Inconclusive) as raised:
            job.run()
        self.assertEqual(raised.exception.reason, 'too_slow')
        self.assertNotIn('cable', str(raised.exception))
        self.assertIsNone(self.store.load())
        self.assertEqual((self.adapter.index, self.adapter.commands), (30, []))
        self.assertEqual(server.calls, [(30, 2, []), (30, 30, [])])

    def test_sustained_slow_reverse_test_logs_retransmits_without_starting_search(self):
        job, server = self.lan_job(lambda index, seconds: iperf_result(
            seconds, bps=284_000_000, retransmits=203))
        with self.assertLogs('ethernet-calibration', level='INFO') as records:
            with self.assertRaises(cal.Inconclusive) as raised:
                job.run()
        self.assertEqual(raised.exception.speed, ('probe', 284_000_000, 800_000_000))
        commands = [c.args[0] for c in cal.run_command.call_args_list if c.args[0][0] == 'iperf3']
        self.assertEqual([cmd[cmd.index('-t') + 1] for cmd in commands], ['2', '5'])
        self.assertTrue(all('-R' in cmd for cmd in commands))
        self.assertIn('5s download: 284 Mbit/s, TCP retransmits 203', records.output[-1])
        self.assertEqual(self.adapter.commands, [])
        self.assertIsNone(self.store.load())

    def test_lan_crc_allows_third_distinct_candidate_and_requires_both_narrow_rounds(self):
        # The midpoint fails under sustained download, then the lower neighbour fails.
        job, server = self.lan_job(self.crc_at(
            lambda index, seconds, leased: not leased or index not in (29, 30, 31)
            or (seconds == 30 and index != 31)))
        job.run()
        verified = [index for index, seconds, _ in server.calls if seconds == 30]
        self.assertEqual(verified, [30, 29, 31, 31, 31, 31])
        commands = [c.args[0] for c in cal.run_command.call_args_list
                    if c.args[0][0] == 'iperf3' and
                    c.args[0][c.args[0].index('-t') + 1] == '30']
        self.assertEqual(['-R' in cmd for cmd in commands], [True, True, True, False, True, False])
        self.assertEqual(self.adapter.commands.count('set 31'), 3)
        saved = self.store.load()
        self.assertEqual(cal.validate_profile(saved, self.adapter.identity), 31)
        self.assertEqual(len(saved['verification']['rounds']), 2)
        self.assertEqual(job.traffic_seconds, 2 + 64 + 6 * 30)
        self.assertLessEqual(job.traffic_bytes, cal.MAX_LAN_TRAFFIC_BYTES)

    def test_lan_repeated_crc_stops_after_three_distinct_timings(self):
        job, server = self.lan_job(self.crc_at(
            lambda index, seconds, leased: not leased or seconds == 30))
        with self.assertRaises(cal.Inconclusive) as raised:
            job.run()
        checks = [i for i, s, _ in server.calls if s == 30]
        self.assertEqual(len(checks), 3)
        self.assertEqual(len(set(checks)), 3)
        self.assertIn('Timing %d download detected new Ethernet CRC errors' % checks[-1],
                      str(raised.exception))
        self.assertEqual((self.adapter.index, self.adapter.lease), (30, False))
        self.assertIsNone(self.store.load())

    def test_lan_no_partial_third_attempt_when_budget_too_small(self):
        job, server = self.lan_job(self.crc_at(
            lambda index, seconds, leased: not leased or index not in (29, 30, 31)
            or seconds == 30))
        with mock.patch.object(cal, 'MAX_LAN_TRAFFIC_SECONDS', 245):
            with self.assertRaises(cal.Inconclusive) as raised:
                job.run()
        self.assertEqual(raised.exception.reason, 'unverified')
        self.assertIn('Timing 29', str(raised.exception))
        self.assertIn('CRC', str(raised.exception))
        self.assertIn('download', str(raised.exception))
        self.assertEqual([i for i, s, _ in server.calls if s == 30], [30, 29])
        self.assertEqual((self.adapter.index, self.adapter.lease), (30, False))
        self.assertIsNone(self.store.load())

    def test_lan_repeated_low_uploads_stop_after_two_and_explain_direction(self):
        def outcome(index, seconds):
            if not self.adapter.lease:
                self.adapter.crc += 1
            if seconds == 30:
                checks.append(index)
                if len(checks) % 2 == 0:
                    return iperf_result(seconds, bps=460_000_000)
            return iperf_result(seconds)
        checks = []
        job, server = self.lan_job(outcome)
        with self.assertRaises(cal.Inconclusive) as raised:
            job.run()
        self.assertEqual(raised.exception.reason, 'unverified')
        self.assertIn('upload', str(raised.exception))
        self.assertIn('460 Mbit/s', str(raised.exception))
        self.assertEqual(len(checks), 4)
        self.assertEqual(len(set(checks)), 2)
        self.assertEqual((self.adapter.index, self.adapter.lease), (30, False))
        self.assertIsNone(self.store.load())

    def test_slow_first_download_gets_one_longer_check_then_both_full_checks(self):
        job, server = self.lan_job(lambda index, seconds: iperf_result(
            seconds, bps=790_000_000 if seconds == 2 else 928_000_000))
        job.run()
        self.assertEqual(server.calls, [(30, n, []) for n in (2, 5, 30, 30)])
        commands = [c.args[0] for c in cal.run_command.call_args_list if c.args[0][0] == 'iperf3']
        self.assertEqual(['-R' in cmd for cmd in commands], [True, True, False, True])
        self.assertEqual(job.traffic_seconds, 67)
        self.assertEqual(self.adapter.commands, [])
        self.assertIsNone(self.store.load())

    def test_slow_retry_reports_last_rate_and_leaves_timing_alone(self):
        job, server = self.lan_job(lambda index, seconds: iperf_result(
            seconds, bps=285_000_000 if seconds == 2 else 799_999_999))
        with self.assertRaises(cal.Inconclusive) as raised:
            job.run()
        self.assertEqual(server.calls, [(30, 2, []), (30, 5, [])])
        self.assertEqual(raised.exception.reason, 'too_slow')
        self.assertEqual(raised.exception.speed, ('probe', 799_999_999, 800_000_000))
        self.assertEqual(self.adapter.commands, [])
        self.assertIsNone(self.store.load())

    def test_recent_crc_skips_slow_start_retry_and_new_crc_on_retry_is_evidence(self):
        for recent in (True, False):
            def slow(index, seconds):
                if seconds == 5:
                    self.adapter.crc += 1
                return iperf_result(seconds, bps=500_000_000)
            job, server = self.lan_job(slow)
            job.recent_crc = recent
            job.reachable(self.adapter.address())
            self.assertEqual([s for _, s, _ in server.calls], [2] if recent else [2, 5])
            self.assertEqual(isinstance(job.reference, cal.CRCError), not recent)

    def test_slow_full_check_reports_direction_and_never_retries(self):
        for direction, count in (('send', 2), ('receive', 3)):
            job, server = self.lan_job(lambda index, seconds: iperf_result(
                seconds, bps=528_000_000 if len(server.calls) == count else 900_000_000))
            with self.assertRaises(cal.Inconclusive) as raised:
                job.run()
            self.assertEqual(raised.exception.speed, (direction, 528_000_000, 800_000_000))
            self.assertEqual(len(server.calls), count)
            self.assertEqual(self.adapter.commands, [])

    def test_timeout_during_longer_retry_still_checks_server_and_stops(self):
        job, server = self.lan_job(lambda index, seconds: iperf_result(seconds, bps=410_000_000)
                                   if seconds == 2 else cal.CandidateError('timeout', reason='timeout'))
        with self.assertRaises(cal.Inconclusive) as raised:
            job.run()
        self.assertEqual(raised.exception.reason, 'unreachable')
        self.assertEqual([s for _, s, _ in server.calls], [2, 5])
        self.assertEqual(len(server.handshakes), 1)
        self.assertEqual(self.adapter.commands, [])

    def test_failed_first_probe_without_crc_never_changes_the_timing(self):
        # A NAS waking up, a slow server or a broken test is not timing evidence, even if
        # the server would be fast again by the time a scan ran.
        for first, reason in ((cal.CandidateError('Traffic timed out at this timing candidate',
                                                  reason='timeout'), 'unreachable'),
                              ('unable to receive parameters from server', 'unverified')):
            with self.subTest(reason=reason):
                calls = []

                def outcome(index, seconds):
                    calls.append(index)
                    return first if len(calls) == 1 else iperf_result(seconds)

                job, server = self.lan_job(outcome)
                with self.assertRaises(cal.Inconclusive) as raised:
                    job.run()
                self.assertEqual(raised.exception.reason, reason)
                self.assertNotIn('cable', str(raised.exception).lower())
                self.assertEqual((self.adapter.index, self.adapter.commands), (30, []))
                self.assertIsNone(self.store.load())
                self.assertEqual(server.calls, [(30, 2, [])])

    def test_crc_counted_before_a_traffic_timeout_starts_the_scan(self):
        def outcome(index, seconds):
            if index >= 26 and not self.adapter.commands or index >= 26 and seconds == 2:
                self.adapter.crc += 5
                return cal.CandidateError('Traffic timed out at this timing candidate',
                                          reason='timeout')
            return iperf_result(seconds)

        job, server = self.lan_job(outcome)
        job.run()
        saved = self.store.load()
        self.assertLess(saved['index'], 26)
        self.assertIsInstance(job.reference, cal.CRCError)

    def test_recent_crc_skips_keeping_a_briefly_clean_timing(self):
        job, server = self.lan_job(self.crc_at(lambda index, seconds, leased: index >= 26))
        job.recent_crc = True
        # The quick check at 30 is made to pass, as intermittent errors would let it.
        job.reachable = lambda source: setattr(job, 'reference', iperf_result(2))
        job.run()
        saved = self.store.load()
        self.assertLess(saved['index'], 26)
        self.assertNotIn((30, 30, []), server.calls)

    def test_lan_crc_at_the_running_timing_retracts_good_before_the_search(self):
        job, server = self.lan_job(self.crc_at(lambda index, seconds, leased: index >= 26))
        seen = []
        job.on_current_crc = lambda started: seen.append(list(server.calls))
        job.run()
        self.assertEqual(seen, [[(30, 2, [])]])
        self.assertLess(self.store.load()['index'], 26)

    def test_lan_crc_only_at_trial_timings_does_not_retract_good(self):
        job, server = self.lan_job(self.crc_at(lambda index, seconds, leased: index >= 26))
        job.recent_crc = True
        job.reachable = lambda source: setattr(job, 'reference', iperf_result(2))
        job.on_current_crc = mock.Mock()
        job.run()
        self.assertLess(self.store.load()['index'], 26)
        job.on_current_crc.assert_not_called()

    def test_crc_at_current_timing_is_searched_and_retransmits_do_not_block_saving(self):
        job, server = self.lan_job(self.crc_at(
            lambda index, seconds, leased: index >= 26 and (seconds == 30 or leased)))
        job.run()
        saved = self.store.load()
        self.assertEqual(saved['verification']['receive']['retransmits'], 27)
        self.assertEqual(cal.validate_profile(saved, self.adapter.identity), saved['index'])
        self.assertLess(saved['index'], 26)
        self.assertEqual(self.adapter.index, saved['index'])
        self.assertFalse(self.adapter.lease)
        self.assertEqual(server.calls[:2], [(30, 2, []), (30, 30, [])])

    def assert_worst_case_within_budget(self, outcome):
        job, server = self.lan_job(outcome)
        with self.assertRaises(cal.Inconclusive) as raised:
            job.run()
        self.assertEqual(raised.exception.reason, 'unverified')
        self.assertLessEqual(job.traffic_seconds, cal.MAX_LAN_TRAFFIC_SECONDS)
        self.assertLessEqual(job.traffic_bytes, cal.MAX_LAN_TRAFFIC_BYTES)
        self.assertEqual((self.adapter.index, self.adapter.lease), (30, False))
        self.assertIsNone(self.store.load())
        return server

    def test_worst_case_after_a_failed_keep_fits_the_budget(self):
        verifications = []
        kept = []

        def bad(index, seconds, leased):
            if not leased:
                # The quick check passes; the full check fails on its last test.
                kept.append(seconds)
                return len(kept) == 3
            if seconds == 2:
                return index not in (29, 30)
            verifications.append(index)
            return len(verifications) == 4

        server = self.assert_worst_case_within_budget(self.crc_at(bad))
        self.assertEqual((kept, len(verifications)), ([2, 30, 30], 4))
        self.assertEqual(len(server.calls), 3 + 32 + 4)

    def test_worst_case_without_a_keep_fits_the_budget(self):
        verifications = []

        def bad(index, seconds, leased):
            if not leased:
                return True
            if seconds == 2:
                return index not in (29, 30)
            verifications.append(index)
            return len(verifications) % 4 == 0

        self.assert_worst_case_within_budget(self.crc_at(bad))
        self.assertEqual(len(verifications), 8)

    def test_unverified_scan_message_is_neutral(self):
        job = self.job()

        def test(reverse, seconds, source):
            if seconds == 30:
                raise cal.CandidateError('Only 500 Mbit/s; check cable and switch',
                                         reason='slow', bps=500_000_000)
            return evidence()

        with mock.patch.object(job, 'test', side_effect=test):
            with self.assertRaises(cal.Inconclusive) as raised:
                job.run()
        self.assertEqual(raised.exception.reason, 'unverified')
        self.assertIn('500 Mbit/s', str(raised.exception))
        self.assertNotIn('cable', str(raised.exception))
        self.assertEqual((self.adapter.index, self.adapter.lease), (30, False))
        self.assertIsNone(self.store.load())

    def test_crc_in_the_full_check_verifies_a_neighbour_not_the_failing_timing(self):
        # Timing 30 passes 2-second probes but shows CRC over 30 seconds.
        job, server = self.lan_job(self.crc_at(
            lambda index, seconds, leased: (index == 30 and seconds == 30) or
            (leased and index not in (29, 30, 31))))
        job.run()
        saved = self.store.load()
        self.assertIn(saved['index'], (29, 31))
        self.assertEqual(self.adapter.index, saved['index'])
        verified = [call[0] for call in server.calls if call[1] == 30 and call[2]]
        self.assertTrue(verified)
        self.assertNotIn(30, verified)

    def test_no_window_after_crc_in_the_full_check_does_not_claim_a_clean_timing(self):
        job = cal.Job(self.adapter, self.store, '192.168.50.10', 5201, False, mock.Mock())
        job.reference = evidence()
        job.current_error = cal.CRCError('CRC')
        result = job.diagnose({index: cal.CandidateError('timed out', reason='timeout')
                               for index in range(32)})
        self.assertNotIn('no packet errors', str(result))
        result = job.diagnose({index: cal.CRCError('CRC') for index in range(32)})
        self.assertEqual(result.reason, 'no_timing')

    def test_no_window_with_recent_crc_does_not_claim_a_clean_timing(self):
        job = cal.Job(self.adapter, self.store, '192.168.50.10', 5201, False, mock.Mock())
        job.reference = evidence()
        job.recent_crc = True
        result = job.diagnose({index: cal.CRCError('CRC') for index in range(32)}, 30)
        self.assertEqual(result.reason, 'no_timing')
        result = job.diagnose({index: cal.CandidateError('timed out', reason='timeout')
                               for index in range(32)}, 30)
        self.assertNotIn('no packet errors', str(result))

    def test_clean_current_timing_is_never_blamed_on_the_cable(self):
        job = cal.Job(self.adapter, self.store, '192.168.50.10', 5201, False, mock.Mock())
        crc = {index: cal.CRCError('CRC') for index in range(32)}
        job.reference = evidence()
        result = job.diagnose(crc)
        self.assertIsInstance(result, cal.Inconclusive)
        self.assertNotIn('cable', str(result))
        job.reference = cal.CandidateError('slow', reason='slow', bps=300_000_000)
        result = job.diagnose(crc)
        self.assertEqual(result.reason, 'too_slow')
        self.assertIn('300 Mbit/s', str(result))
        job.reference = cal.CRCError('CRC')
        self.assertEqual(job.diagnose(crc).reason, 'no_timing')

    def test_slow_results_do_not_blame_a_server_this_job_measured_as_fast(self):
        job = cal.Job(self.adapter, self.store, '192.168.50.10', 5201, False, mock.Mock())
        job.reference = evidence()
        job.current_error = cal.CRCError('CRC')
        outcomes = {index: cal.CRCError('CRC') for index in range(32)}
        outcomes.update({index: cal.CandidateError('slow', reason='slow', bps=610_000_000)
                         for index in (5, 6, 7)})
        result = job.diagnose(outcomes, 30)
        self.assertEqual(result.reason, 'too_slow')
        self.assertIn('610 Mbit/s', str(result))
        self.assertNotIn(cal.SLOW_PATH, str(result))

    def test_only_the_current_timing_being_slow_is_not_reported_as_other_timings(self):
        job = cal.Job(self.adapter, self.store, '192.168.50.10', 5201, False, mock.Mock())
        job.reference = cal.CandidateError('slow', reason='slow', bps=300_000_000)
        outcomes = {index: cal.CRCError('CRC') for index in range(32)}
        outcomes[30] = cal.CandidateError('slow', reason='slow', bps=300_000_000)
        job.current_error = cal.CRCError('CRC')
        result = job.diagnose(outcomes, 30)
        self.assertNotIn('other timings reached', str(result))
        self.assertEqual(result.reason, 'no_timing')

    def test_the_current_timings_own_result_is_not_reported_as_other_timings(self):
        job = cal.Job(self.adapter, self.store, '192.168.50.10', 5201, False, mock.Mock())
        job.reference = evidence()
        job.recent_crc = True
        outcomes = {index: cal.CRCError('CRC') for index in range(32)}
        outcomes[30] = cal.CandidateError('slow', reason='slow', bps=285_000_000)
        result = job.diagnose(outcomes, 30)
        self.assertEqual(result.reason, 'no_timing')
        job.recent_crc = False
        job.reference = cal.CRCError('CRC')
        outcomes[30] = cal.CandidateError('not ready', reason='link')
        self.assertEqual(job.diagnose(outcomes, 30).reason, 'no_timing')

    def test_failed_probe_with_new_crc_counts_as_corruption(self):
        job, _ = self.lan_job(lambda index, seconds: 'unable to receive cookie at server')
        counters = self.adapter.counters
        crc = [0]

        def corrupt():
            crc[0] += 5
            return dict(counters(), **{'crc:rx_crc': crc[0]})

        with mock.patch.object(self.adapter, 'counters', side_effect=corrupt):
            with self.assertRaises(cal.CRCError):
                job.measure(True, 2, self.adapter.address())

    def test_slow_server_is_reported_as_slow_without_blaming_the_cable(self):
        job, _ = self.lan_job(lambda index, seconds: iperf_result(seconds, bps=285_000_000))
        with self.assertRaises(cal.Inconclusive) as raised:
            job.run()
        self.assertEqual(raised.exception.reason, 'too_slow')
        self.assertIn('285 Mbit/s', str(raised.exception))
        self.assertNotIn('cable', str(raised.exception))
        self.assertIsNone(self.store.load())
        self.assertEqual((self.adapter.index, self.adapter.lease), (30, False))

    def test_crc_at_every_timing_still_points_at_the_cable(self):
        job, _ = self.lan_job(lambda index, seconds: iperf_result(seconds))
        with mock.patch.object(cal, 'verify_measurement',
                               side_effect=cal.CRCError('New Ethernet CRC corruption')):
            with self.assertRaises(cal.CRCError) as raised:
                job.run()
        self.assertEqual(raised.exception.reason, 'no_timing')
        self.assertIn('cable', str(raised.exception))
        self.assertEqual(self.adapter.index, 30)

    def test_crc_with_silent_other_timings_is_not_blamed_on_the_cable(self):
        job = cal.Job(self.adapter, self.store, '192.168.50.10', 5201, False, mock.Mock())
        job.reference = cal.CRCError('CRC')
        outcomes = {index: cal.CandidateError('Traffic timed out at this timing candidate',
                                              reason='timeout') for index in range(32)}
        outcomes[3] = cal.CRCError('CRC')
        result = job.diagnose(outcomes, 30)
        self.assertIsInstance(result, cal.Inconclusive)
        self.assertEqual(result.reason, 'unreachable')
        self.assertNotIn('cable', str(result))
        self.assertIn('30 other timings', str(result))

    def test_address_lost_after_a_probe_timeout_rejects_only_that_timing(self):
        job, _ = self.lan_job(lambda index, seconds: cal.CandidateError(
            'Traffic timed out at this timing candidate', reason='timeout'))
        lost = cal.CalibrationError('Onboard IPv4 address is unavailable')
        with mock.patch.object(self.adapter, 'address',
                               side_effect=[self.adapter.address(), lost]):
            with self.assertRaises(cal.CandidateError) as raised:
                job.measure(True, 2, '192.168.50.84')
        self.assertEqual(raised.exception.reason, 'timeout')

    def test_crc_at_factory_registers_does_not_discard_explicit_default_index(self):
        job, _ = self.lan_job(self.crc_at(
            lambda index, seconds, leased: index > 0 or index == -1 and seconds == 30))
        self.adapter.index = -1
        self.store.replace('active', profile(0))
        job.run()
        self.assertEqual(self.store.load()['index'], 0)
        self.assertEqual((self.adapter.index, self.adapter.lease), (0, False))
        self.assertTrue(job.notify.call_args[0][0]['changed'])

    def test_timings_without_a_usable_link_are_not_blamed_on_the_cable(self):
        job = cal.Job(self.adapter, self.store, '192.168.50.10', 5201, False, mock.Mock())
        job.reference = cal.CRCError('CRC')
        outcomes = {index: cal.CandidateError('Ethernet was not ready within 20 seconds: '
                                              'Ethernet has no IPv4 address yet', reason='link')
                    for index in range(31)}
        outcomes[31] = cal.CRCError('CRC')
        result = job.diagnose(outcomes, 30)
        self.assertIsInstance(result, cal.Inconclusive)
        self.assertEqual(result.reason, 'link')
        self.assertNotIn('cable', str(result))
        self.assertIn('no IPv4 address', str(result))

    def test_first_probe_waits_out_link_training(self):
        job, _ = self.lan_job(lambda index, seconds: iperf_result(seconds))
        calls = []
        with mock.patch.object(job, 'settle', side_effect=lambda *a: calls.append('settle')), \
                mock.patch.object(job, 'reachable', side_effect=lambda s: calls.append('probe')
                                  or (_ for _ in ()).throw(cal.Cancelled('stop'))):
            with self.assertRaises(cal.Cancelled):
                job.run()
        self.assertEqual(calls[:2], ['settle', 'probe'])

    def test_no_route_at_bad_timings_is_a_candidate_failure(self):
        def outcome(index, seconds):
            if index < 28:
                return 'unable to connect to server: No route to host'
            if index == 30 and seconds == 30 and not self.adapter.commands:
                self.adapter.crc += 5
            return iperf_result(seconds)

        job, _ = self.lan_job(outcome)
        job.run()
        # 30 failed its full check on CRC, so the clean window is 28-29.
        self.assertIn(self.store.load()['index'], (28, 29))

    def test_refused_server_stops_before_any_timing_change(self):
        job, server = self.lan_job(lambda index, seconds: 'unable to connect to server - server '
                                   'may have stopped running: Connection refused')
        with self.assertRaises(cal.Inconclusive) as raised:
            job.run()
        self.assertEqual(raised.exception.reason, 'unreachable')
        self.assertEqual((self.adapter.commands, len(server.calls)), ([], 1))

    def test_busy_server_is_retried_without_using_the_budget(self):
        replies = ['the server is busy running a test. try again later']

        def outcome(index, seconds):
            return replies.pop() if replies else iperf_result(seconds)

        job, server = self.lan_job(outcome)
        self.assertEqual(job.test(True, 2, self.adapter.address())['retransmits'], 27)
        self.assertEqual((len(server.calls), job.traffic_seconds), (2, 2))
        job.cancel.wait.assert_called_once_with(cal.SERVER_BUSY_WAIT_SECONDS)
        replies = ['the server is busy running a test. try again later'] * 3
        with self.assertRaises(cal.Inconclusive) as raised:
            job.test(True, 2, self.adapter.address())
        self.assertEqual((raised.exception.reason, job.traffic_seconds), ('busy', 2))
        replies = ['unable to receive cookie at server: Bad file descriptor']
        with self.assertRaises(cal.CandidateError) as raised:
            job.test(True, 2, self.adapter.address())
        self.assertNotIsInstance(raised.exception, cal.Inconclusive)

    def test_no_window_rolls_back_without_saving(self):
        job = self.job()
        with mock.patch.object(job, 'test', side_effect=cal.CandidateError('CRC')):
            with self.assertRaises(cal.CalibrationError):
                job.run()
        self.assertEqual(self.adapter.index, 30)
        self.assertFalse(self.adapter.lease)
        self.assertIsNone(self.store.load())

    def test_lan_verifies_midpoint_of_upper_window_and_restores_on_failure(self):
        self.adapter.max_index = 63
        job = self.job()
        seen = []

        def test(reverse, seconds, source):
            if seconds == 2:
                seen.append(self.adapter.index)
                if self.adapter.index not in (38, 39, 40):
                    raise cal.CandidateError('CRC')
            return evidence()

        with mock.patch.object(job, 'test', side_effect=test):
            job.run()
        self.assertEqual(seen[-64:], list(range(64)))
        self.assertEqual(self.store.load()['index'], 39)
        self.assertEqual(self.adapter.index, 39)
        job = self.job()
        with mock.patch.object(job, 'test', side_effect=cal.CandidateError('CRC')):
            with self.assertRaises(cal.CalibrationError):
                job.run()
        self.assertEqual(self.adapter.index, 39)
        self.assertFalse(self.adapter.lease)
        self.assertEqual(self.store.load()['index'], 39)

    def test_clean_window_is_verified_and_saved_not_hardcoded(self):
        job = self.job()

        def test(reverse, seconds, source):
            if seconds == 2 and self.adapter.index not in (20, 21, 22, 23):
                raise cal.CandidateError('CRC')
            return evidence()

        with mock.patch.object(job, 'test', side_effect=test):
            job.run()
        self.assertEqual(self.adapter.index, 21)
        self.assertEqual(self.store.load()['index'], 21)
        self.assertFalse(self.adapter.lease)

    def test_lan_recalibration_at_saved_timing_reports_unchanged_and_keeps_previous(self):
        # Unchanged only when both the saved and the running timing stay the same.
        cases = ((profile(21), 21, False), (profile(21), 30, True), (public_profile(21), 21, True))
        for active, runtime, changed in cases:
            with self.subTest(kind=active.get('kind', 'lan'), runtime=runtime):
                self.store.replace('active', active)
                self.store.replace('previous', profile(25))
                self.adapter = FakeAdapter()
                self.adapter.index = runtime
                job = self.job()
                job.recent_crc = True
                updates = []
                original_update = job.update
                job.update = lambda value: (updates.append(value), original_update(value))

                def test(reverse, seconds, source):
                    if seconds == 2 and self.adapter.index not in (20, 21, 22, 23):
                        raise cal.CandidateError('CRC')
                    return evidence()

                with mock.patch.object(job, 'test', side_effect=test):
                    job.run()
                self.assertEqual(self.store.load()['index'], 21)
                self.assertEqual(self.store.load()['schema'], 1)
                self.assertEqual(self.store.load('previous')['index'], 25)
                self.assertEqual(updates[-1]['changed'], changed)

    def test_lan_link_training_crc_noise_does_not_reject_good_timings(self):
        job = self.job()
        crc = [0]
        counters = self.adapter.counters

        def ready(cancel, poll=None, require_address=False):
            crc[0] += 2  # every reopen retrains the PHY and counts a few bad frames
            if poll is not None:
                poll()

        def test(reverse, seconds, source):
            if seconds == 2 and self.adapter.index not in (20, 21, 22, 23):
                raise cal.CandidateError('CRC')
            return evidence()

        with mock.patch.object(self.adapter, 'counters',
                               side_effect=lambda: dict(counters(), **{'crc:rx_crc': crc[0]})), \
                mock.patch.object(self.adapter, 'wait_ready', side_effect=ready), \
                mock.patch.object(job, 'test', side_effect=test):
            job.run()
        self.assertEqual(self.store.load()['index'], 21)

    def test_lan_scan_uses_fresh_ipv4_after_reopen(self):
        job = self.job()
        address = ['192.168.50.84']
        write = self.adapter.write
        def reopen(command):
            write(command)
            if command.startswith('set '):
                address[0] = '192.168.50.99'
        def ready(cancel, expected=None, poll=None, require_address=False):
            if expected is not None and expected != address[0]:
                raise cal.CandidateError('Obsolete source address')
        sources = []
        def test(reverse, seconds, source):
            self.assertEqual(source, address[0])
            sources.append(source)
            if seconds == 2 and self.adapter.index not in (20, 21, 22, 23):
                raise cal.CandidateError('CRC')
            return evidence()
        with mock.patch.object(self.adapter, 'write', side_effect=reopen), \
                mock.patch.object(self.adapter, 'address', side_effect=lambda: address[0]), \
                mock.patch.object(self.adapter, 'wait_ready', side_effect=ready), \
                mock.patch.object(job, 'test', side_effect=test):
            job.run()
        self.assertEqual(self.store.load()['index'], 21)
        self.assertEqual(set(sources), {'192.168.50.99'})

    def test_lan_narrow_round_reopen_refreshes_ipv4(self):
        job = self.job()
        address = ['192.168.50.84']
        reopens = [0]
        write = self.adapter.write
        def reopen(command):
            write(command)
            if command == 'set 30':
                reopens[0] += 1
                if reopens[0] == 3:
                    address[0] = '192.168.50.99'
        def ready(cancel, expected=None, poll=None, require_address=False):
            if expected is not None and expected != address[0]:
                raise cal.CandidateError('Obsolete source address')
        verified_sources = []
        def test(reverse, seconds, source):
            self.assertEqual(source, address[0])
            if seconds == 2 and self.adapter.index not in (30, 31):
                raise cal.CandidateError('CRC')
            if seconds == 30:
                verified_sources.append(source)
            return evidence()
        with mock.patch.object(self.adapter, 'write', side_effect=reopen), \
                mock.patch.object(self.adapter, 'address', side_effect=lambda: address[0]), \
                mock.patch.object(self.adapter, 'wait_ready', side_effect=ready), \
                mock.patch.object(job, 'test', side_effect=test):
            job.run()
        self.assertEqual(verified_sources,
                         ['192.168.50.84'] * 2 + ['192.168.50.99'] * 2)
        self.assertEqual(len(self.store.load()['verification']['rounds']), 2)

    def test_singleton_and_pair_require_two_bidirectional_rounds(self):
        for clean, expected in (({20}, 20), ({30, 31}, 30)):
            with self.subTest(clean=clean):
                self.adapter.commands.clear()
                job = self.job()
                verification = []

                def test(reverse, seconds, source):
                    if seconds == 2 and self.adapter.index not in clean:
                        raise cal.CandidateError('CRC')
                    if seconds == 30:
                        verification.append(reverse)
                    return evidence()

                with mock.patch.object(job, 'test', side_effect=test):
                    job.run()
                saved = self.store.load()
                self.assertEqual(saved['index'], expected)
                self.assertEqual(verification, [True, False, True, False])
                self.assertEqual(len(saved['verification']['rounds']), 2)
                self.assertEqual(self.adapter.commands.count('set ' + str(expected)), 3)

    def test_failed_midpoint_falls_back_with_recomputed_narrow_margin(self):
        job = self.job()
        verified = []

        def test(reverse, seconds, source):
            if seconds == 2 and self.adapter.index not in (20, 21, 22):
                raise cal.CandidateError('CRC')
            if seconds == 30:
                verified.append(self.adapter.index)
                if self.adapter.index == 21:
                    raise cal.CandidateError('CRC during full verification')
            return evidence()

        with mock.patch.object(job, 'test', side_effect=test):
            job.run()
        saved = self.store.load()
        self.assertEqual(saved['index'], 20)
        self.assertEqual(saved['window'], [20, 20])
        self.assertEqual(verified, [21, 20, 20, 20, 20])
        self.assertEqual(len(saved['verification']['rounds']), 2)

    def test_narrow_last_round_failure_does_not_save_a_partial_pass(self):
        job = self.job()
        verification = []

        def test(reverse, seconds, source):
            if seconds == 2 and self.adapter.index != 30:
                raise cal.CandidateError('CRC')
            if seconds == 30:
                verification.append(reverse)
                if len(verification) == 4:
                    raise cal.CandidateError('CRC in final round')
            return evidence()

        with mock.patch.object(job, 'test', side_effect=test):
            with self.assertRaises(cal.CalibrationError):
                job.run()
        self.assertIsNone(self.store.load())
        self.assertEqual(self.adapter.index, 30)
        self.assertFalse(self.adapter.lease)

    def test_failed_pair_candidate_falls_back_to_repeatedly_verified_singleton(self):
        job = self.job()
        verified = []

        def test(reverse, seconds, source):
            if seconds == 2 and self.adapter.index not in (30, 31):
                raise cal.CandidateError('CRC')
            if seconds == 30:
                verified.append(self.adapter.index)
                if self.adapter.index == 30 and verified.count(30) == 4:
                    raise cal.CandidateError('CRC in second upload round')
            return evidence()

        with mock.patch.object(job, 'test', side_effect=test):
            job.run()
        self.assertEqual(verified, [30] * 4 + [31] * 4)
        self.assertEqual(self.store.load()['index'], 31)
        self.assertEqual(self.store.load()['window'], [31, 31])
        self.assertEqual(len(self.store.load()['verification']['rounds']), 2)

    def test_final_verification_failure_preserves_saved_and_runtime_profile(self):
        original = profile(30)
        self.store.replace('active', original)
        job = self.job()
        with mock.patch.object(job, 'test', side_effect=lambda reverse, seconds, source:
                               evidence() if seconds == 2 else
                               (_ for _ in ()).throw(cal.CandidateError('congestion'))) as test:
            with self.assertRaises(cal.Inconclusive) as raised:
                job.run()
        self.assertEqual(raised.exception.reason, 'unverified')
        self.assertNotIn('cable', str(raised.exception))
        self.assertEqual(self.store.load(), original)
        self.assertEqual(self.adapter.index, 30)
        self.assertEqual(sum(call.args[1] == 30 for call in test.call_args_list), 2)

    def test_server_refusal_aborts_instead_of_repeated_public_probes(self):
        job = self.job()
        with mock.patch.object(job, 'test', side_effect=cal.CalibrationError('server refused')) as test:
            with self.assertRaises(cal.CalibrationError):
                job.run()
        self.assertEqual(test.call_count, 1)
        self.assertEqual(self.adapter.index, 30)

    def test_traffic_budget_is_checked_before_start(self):
        job = self.job()
        job.traffic_seconds = cal.MAX_LAN_TRAFFIC_SECONDS
        with self.assertRaises(cal.CalibrationError):
            job.test(True, 2, self.adapter.address())
        job.traffic_seconds = 0
        job.traffic_bytes = cal.MAX_LAN_TRAFFIC_BYTES
        with self.assertRaises(cal.CalibrationError):
            job.test(True, 2, self.adapter.address())

    def test_public_mode_cannot_run_full_calibration_or_save(self):
        job = self.job()
        job.public = True
        with mock.patch.object(job, 'test') as probe:
            with self.assertRaisesRegex(cal.CalibrationError, 'require.*LAN'):
                job.run()
        probe.assert_not_called()
        self.assertEqual(job.traffic_seconds, 0)
        self.assertIsNone(self.store.load())
        self.assertEqual(self.adapter.index, 30)

    def test_lan_budget_fits_full_scan_and_two_narrow_attempts(self):
        job = self.job()
        job.traffic_seconds = 64 + 120
        job.traffic_bytes = 1_000_000_000 * (128 + 128) // 8
        job.check_budget(120, 4)
        job.deadline = 0
        with self.assertRaises(cal.Inconclusive) as raised:
            job.check_budget(120, 4)
        self.assertEqual(raised.exception.reason, 'budget')

    def test_route_device_must_match_exactly_not_a_name_prefix(self):
        job = self.job()
        with mock.patch.object(cal, 'run_command', return_value='192.168.50.10 dev eth01'):
            with self.assertRaisesRegex(cal.CalibrationError, 'route does not use'):
                job.test(True, 2, self.adapter.address())

    def test_boot_stages_profile_without_an_ip_address(self):
        self.store.replace('active', profile())
        status = Path(self.temporary.name) / 'boot.json'
        with mock.patch.object(service, 'ProfileStore', return_value=self.store), \
                mock.patch.object(service, 'adapters', return_value=[self.adapter]), \
                mock.patch.object(service, 'BOOT_STATUS', status):
            self.assertEqual(service.apply_profile(), 0)
        self.assertEqual(self.adapter.commands, ['profile 29'])

    def test_boot_requires_all_narrow_rounds_before_driver_application(self):
        saved = profile(30)
        saved['window'] = [30, 31]
        saved['verification']['rounds'] = [
            {'send': evidence(), 'receive': evidence()} for _ in range(2)]
        status = Path(self.temporary.name) / 'boot.json'
        for corrupted in (False, True):
            with self.subTest(corrupted=corrupted):
                saved['verification']['rounds'][0]['send']['crc_delta'] = int(corrupted)
                self.store.replace('active', saved)
                self.adapter.commands.clear()
                with mock.patch.object(service, 'ProfileStore', return_value=self.store), \
                        mock.patch.object(service, 'adapters', return_value=[self.adapter]), \
                        mock.patch.object(service, 'BOOT_STATUS', status), \
                        mock.patch.object(service, 'Job', side_effect=AssertionError('no boot traffic')), \
                        mock.patch.object(cal, 'run_command', side_effect=AssertionError('no boot commands')), \
                        mock.patch.object(self.adapter, 'address', side_effect=AssertionError('boot needs no IP')):
                    self.assertEqual(service.apply_profile(), int(corrupted))
                self.assertEqual(self.adapter.commands, [] if corrupted else ['profile 30'])

    def test_clear_storage_failure_restores_runtime(self):
        self.store.replace('active', profile(30))
        worker = service.Service(self.store)
        with mock.patch.object(service, 'adapters', return_value=[self.adapter]), \
                mock.patch.object(self.store, 'remove_active', side_effect=OSError('read only')):
            with self.assertRaises(OSError):
                worker.control('clear', self.adapter)
        self.assertEqual(self.adapter.index, 30)
        self.assertEqual(self.store.load()['index'], 30)

    def test_timeouts_at_bad_candidates_do_not_prevent_finding_clean_window(self):
        job = self.job()

        def test(reverse, seconds, source):
            if seconds == 2 and self.adapter.index < 28:
                raise cal.CandidateError('Traffic timed out')
            return evidence()

        with mock.patch.object(job, 'test', side_effect=test):
            job.run()
        self.assertEqual(self.adapter.index, 29)

    def test_cancel_before_driver_accept_rolls_back_both_profile_and_runtime(self):
        original = profile(30)
        self.store.replace('active', original)
        job = self.job()
        replace = self.store.replace

        def saving(name, saved):
            replace(name, saved)
            if name == 'active' and saved['index'] != 30:
                job.cancel.set()

        with mock.patch.object(job, 'test', return_value=evidence()), \
                mock.patch.object(self.store, 'replace', side_effect=saving):
            with self.assertRaises(cal.Cancelled):
                job.run()
        self.assertEqual(self.store.load(), original)
        self.assertEqual(self.adapter.index, 30)

    def test_unreadable_profile_has_visible_status_and_can_be_cleared(self):
        (self.store.directory / 'active.json').write_text('broken JSON')
        worker = service.Service(self.store)
        with mock.patch.object(service, 'adapters', return_value=[self.adapter]), \
                mock.patch.object(service, 'BOOT_STATUS', self.store.directory / 'boot.json'):
            status = worker.status()
            self.assertEqual(status['profile']['state'], 'inactive')
            self.assertTrue(status['application_error'])
            worker.control('clear', self.adapter)
        self.assertIsNone(self.store.load())

    def test_driver_open_failure_is_not_displayed_as_pending_success(self):
        self.store.replace('active', profile(30))
        worker = service.Service(self.store)
        capabilities = {'index': 30, 'lease': False, 'applied': False, 'error': -95}
        with mock.patch.object(service, 'adapters', return_value=[self.adapter]), \
                mock.patch.object(self.adapter, 'capabilities', return_value=capabilities):
            self.assertTrue(worker.status()['application_error'])

    def test_saved_narrow_margin_does_not_change_measured_health(self):
        saved = profile(30)
        saved['window'] = [30, 31]
        saved['verification']['rounds'] = [
            {'send': evidence(), 'receive': evidence()} for _ in range(2)]
        self.store.replace('active', saved)
        worker = service.Service(self.store)
        worker.health.state = {'state': 'healthy'}
        with mock.patch.object(service, 'adapters', return_value=[self.adapter]):
            status = worker.status()
        self.assertEqual(status['profile']['margin'], 'reduced')
        self.assertEqual(status['health']['state'], 'healthy')

    def test_busy_progress_and_cancel_do_not_wait_for_driver_reopen(self):
        worker = service.Service(self.store)
        worker.job = self.job()
        worker.thread = mock.Mock()
        worker.thread.is_alive.return_value = True
        worker.update({'phase': 'scanning', 'candidate': 0})
        with mock.patch.object(service, 'adapters', side_effect=AssertionError('driver locked')), \
                mock.patch.object(self.adapter, 'capabilities', side_effect=AssertionError('driver locked')):
            for saved in (False, True):
                if saved:
                    self.store.replace('active', profile(30))
                status = worker.request({'version': 1, 'action': 'status'})
                self.assertEqual(status['phase'], 'scanning')
                self.assertEqual(status['health']['state'], 'calibrating')
                self.assertEqual(status['profile']['state'], 'inactive' if saved else 'not_saved')
                self.assertTrue(status['busy'])
            self.assertTrue(worker.request({'version': 1, 'action': 'cancel'})['cancel_requested'])
        self.assertTrue(worker.job.cancel.is_set())

    def test_reset_returns_before_driver_reopen_and_reports_reconnecting(self):
        worker = service.Service(self.store)
        with mock.patch.object(service, 'adapters', return_value=[self.adapter]), \
                mock.patch.object(service.threading, 'Thread') as thread, \
                mock.patch.object(self.adapter, 'write') as write:
            response = worker.request({'version': 1, 'action': 'clear'})
            self.assertTrue(response['started'])
            write.assert_not_called()
            thread.return_value.start.assert_called_once()
        worker.thread.is_alive.return_value = True
        with mock.patch.object(service, 'adapters', side_effect=AssertionError('driver locked')):
            status = worker.status()
        self.assertEqual(status['phase'], 'clearing')
        self.assertEqual(status['health']['state'], 'reconnecting')

    def test_failed_reset_is_reported_without_clearing_saved_profile(self):
        self.store.replace('active', profile(30))
        worker = service.Service(self.store)
        with mock.patch.object(self.adapter, 'write', side_effect=OSError('driver refused')):
            worker.run_control('clear', self.adapter)
        self.assertEqual(worker.result['phase'], 'failed')
        self.assertEqual(self.store.load()['index'], 30)

    def test_status_samples_new_crc_errors_without_reopening_menu(self):
        worker = service.Service(self.store)
        before = dict(self.adapter.counters(), generation=1)
        corrupt = dict(before, **{'crc:rx_crc': 1})
        with mock.patch.object(service, 'adapters', return_value=[self.adapter]), \
                mock.patch.object(self.adapter, 'counters', side_effect=[before, before, corrupt]):
            with mock.patch.object(service.time, 'monotonic', return_value=100):
                worker.status()
            with mock.patch.object(service.time, 'monotonic',
                                   return_value=100 + cal.HEALTH_SETTLE_SECONDS):
                worker.status()
            # After the link-training settle window, new CRC errors are corruption.
            with mock.patch.object(service.time, 'monotonic',
                                   return_value=100 + 2 * cal.HEALTH_SETTLE_SECONDS):
                self.assertEqual(worker.status()['health']['state'], 'corruption')

    def test_last_saved_speeds_are_separate_from_live_health(self):
        self.store.replace('active', profile(30))
        worker = service.Service(self.store)
        with mock.patch.object(service, 'adapters', return_value=[self.adapter]), \
                mock.patch.object(self.adapter, 'link_ready', return_value=False):
            status = worker.status()
        self.assertEqual(status['health']['state'], 'link_down')
        self.assertEqual(status['last_verification']['send_bps'], 940_000_000)
        self.assertEqual(status['last_verification']['state'], 'saved')

    def test_scan_stops_child_on_first_hardware_crc_error(self):
        job = cal.Job(self.adapter, self.store, '192.168.50.10', 5201, False, mock.Mock())
        job.scan_probe = True
        process = mock.Mock()
        process.communicate.side_effect = [cal.subprocess.TimeoutExpired('iperf3', .2), (b'', b'')]
        process.poll.return_value = None
        before = dict(self.adapter.counters(), generation=1)
        corrupt = dict(before, **{'crc:rx_crc': 1})
        run = cal.run_command
        with mock.patch.object(cal.subprocess, 'Popen', return_value=process), \
                mock.patch.object(self.adapter, 'counters', side_effect=[before, corrupt]), \
                mock.patch.object(cal, 'run_command', side_effect=lambda arguments, *args, **kwargs:
                                  '192.168.50.10 dev eth0' if arguments[0] == 'ip' else
                                  run(arguments, *args, **kwargs)):
            with self.assertRaisesRegex(cal.CandidateError, 'CRC errors'):
                job.test(True, 2, self.adapter.address())
        process.terminate.assert_called_once()
        self.assertIsNone(self.store.load())

    def test_wait_ready_does_not_swallow_proven_corruption(self):
        adapter = object.__new__(cal.Adapter)
        cancel = mock.Mock()
        cancel.wait.return_value = False
        with mock.patch.object(adapter, 'link_ready', return_value=False):
            with self.assertRaises(cal.CandidateError):
                adapter.wait_ready(cancel, poll=mock.Mock(side_effect=cal.CandidateError('CRC')))

    def test_final_verification_does_not_use_early_scan_polling(self):
        job = self.job()
        with mock.patch.object(cal, 'run_command', side_effect=['192.168.50.10 dev eth0', '{}']) as command:
            with self.assertRaises(cal.CalibrationError):
                job.test(True, 30, self.adapter.address())
        with mock.patch.object(job, 'reject_corruption') as reject:
            command.call_args.kwargs['poll']()
        reject.assert_not_called()


class PublicRepairAdapter(FakeAdapter):
    def __init__(self):
        super().__init__()
        self.generation = 1

    def capabilities(self):
        return dict(super().capabilities(), generation=self.generation, default_index=0, error=0)

    def write(self, command):
        super().write(command)
        if command.startswith('set ') or command == 'restore':
            self.generation += 1

    def counters(self):
        return dict(super().counters(), generation=self.generation)


class PublicRepairTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.store = cal.ProfileStore(self.directory.name)
        self.adapter = PublicRepairAdapter()
        self.original = profile(30, self.adapter.identity)
        self.older = profile(29, self.adapter.identity)
        self.store.replace('active', self.original)
        self.store.replace('previous', self.older)
        self.worker = service.Service(self.store)
        for name in ('LINK_SETTLE_SECONDS', 'RECONNECT_SETTLE_SECONDS'):
            settle = mock.patch.object(cal, name, 0)
            settle.start()
            self.addCleanup(settle.stop)
        self.job = cal.PublicRepairJob(self.adapter, self.store, '1.1.1.1', 5201, True,
                                      self.worker.update)
        self.job.source = self.adapter.address()
        self.initial = 'corruption'
        self.bad = set()
        self.failure = None

    def measurement(self, seconds=20):
        if self.adapter.lease and self.failure:
            raise self.failure
        state = self.initial if not self.adapter.lease else (
            'corruption' if self.adapter.index in self.bad else 'no_errors')
        before = dict(self.adapter.counters(), generation=self.adapter.generation)
        payload = cal.PUBLIC_RATE * seconds // 8
        after = dict(before, rx_bytes=payload)
        self.job.last_measurement = {'before': before, 'after': after, 'started': 0,
                                     'ended': 1, 'evidence': {'seconds': seconds}}
        if state == 'corruption' and self.job.incumbent:
            self.job.current_crc_seen()
        return {'state': state, 'bytes': payload, 'seconds': seconds,
                'rate_bps': cal.PUBLIC_RATE, 'crc_delta': int(state == 'corruption')}

    def run_job(self):
        with mock.patch.object(self.job, 'prepare'), \
                mock.patch.object(self.job, 'measure', side_effect=self.measurement), \
                mock.patch.object(cal, 'adapters', return_value=[self.adapter]):
            self.worker.run_job(self.job)

    def test_last_upper_index_fits_public_budget_and_gets_two_full_checks(self):
        self.adapter.max_index = 63
        self.bad = set(range(63))
        self.run_job()
        self.assertEqual(self.worker.result['phase'], 'public_complete')
        saved = self.store.load()
        self.assertEqual(saved['index'], 63)
        self.assertEqual([item['seconds'] for item in saved['verification']['rounds']], [20, 20])
        self.assertLessEqual(self.job.reserved_bytes, 256 * 1024 ** 2)

    def test_crc_search_saves_first_twice_verified_public_profile_not_gigabit(self):
        self.store.replace('previous', self.original)
        self.bad = {0, 1}
        self.run_job()
        saved = self.store.load()
        self.assertEqual(saved['index'], 2)
        self.assertEqual(saved['kind'], 'public_error_checked')
        self.assertEqual(len(saved['verification']['rounds']), 2)
        self.assertEqual(cal.validate_profile(saved, self.adapter.identity), 2)
        self.assertGreater(saved['verification']['rounds'][1]['generation'],
                           saved['verification']['rounds'][0]['generation'])
        self.assertEqual(self.store.load('previous'), self.original)
        self.assertEqual(self.worker.result['phase'], 'public_complete')
        self.assertFalse(self.worker.result['gigabit_verified'])
        self.assertEqual(self.worker.health.state['state'], 'insufficient_traffic')
        self.assertFalse(self.adapter.lease)

    def test_public_repair_remeasures_errors_from_a_reconnect(self):
        before = slot_bytes(self.store)
        carrier = [4]
        self.adapter.carrier_changes = lambda: carrier[0]
        measurement = self.measurement

        def reconnect_once(seconds=20):
            result = measurement(seconds)
            if result['state'] == 'corruption' and carrier[0] == 4:
                carrier[0] = 6
                self.initial = 'no_errors'
            return result

        self.measurement = reconnect_once
        self.run_job()
        self.assertEqual(slot_bytes(self.store), before)
        self.assertEqual(self.adapter.commands, [])
        self.assertEqual(self.worker.result['phase'], 'diagnostic_complete')
        self.assertEqual(self.worker.result['diagnostic']['state'], 'no_errors')

    def test_public_repair_reconnect_keeps_good_and_reserves_the_second_check(self):
        carrier = [4]
        self.adapter.carrier_changes = lambda: carrier[0]
        self.worker.health.invalidate = mock.Mock()
        self.job.on_current_crc = self.worker.current_crc_hook(self.adapter, True, 4)
        measurement = self.measurement

        def reconnect_once(seconds=20):
            if carrier[0] == 4:
                # CRC from link training is counted before the carrier count moves.
                result = measurement(seconds)
                carrier[0] = 6
                self.initial = 'no_errors'
                return result
            return measurement(seconds)

        self.measurement = reconnect_once
        self.run_job()
        self.worker.health.invalidate.assert_not_called()
        self.assertEqual(self.job.reserved_bytes, 2 * cal.PUBLIC_RATE * cal.PUBLIC_SECONDS // 8)
        self.assertEqual(self.worker.result['diagnostic']['state'], 'no_errors')

    def test_public_repair_retry_stops_at_the_traffic_limit(self):
        carrier = [4]
        self.adapter.carrier_changes = lambda: carrier[0]
        measurement = self.measurement

        def reconnect(seconds=20):
            carrier[0] += 2
            return measurement(seconds)

        self.measurement = reconnect
        self.job.reserved_bytes = cal.PUBLIC_REPAIR_MAX_BYTES - cal.PUBLIC_RATE * cal.PUBLIC_SECONDS // 8
        self.run_job()
        self.assertEqual(self.worker.result['phase'], 'inconclusive')
        # The limit stops the retry itself, not a second reconnect.
        self.assertEqual(carrier[0], 6)
        self.assertLessEqual(self.job.reserved_bytes, cal.PUBLIC_REPAIR_MAX_BYTES)
        self.assertEqual(self.adapter.commands, [])

    def test_public_repair_retracts_good_then_clears_the_old_crc_once_repaired(self):
        self.worker.health.state = {'state': 'healthy', 'crc_delta': 0, 'measured_at': 5}
        seen = []

        def retract(started):
            self.worker.health.invalidate()
            seen.append((list(self.adapter.commands), cal.Health(self.store).report()['state']))

        self.job.on_current_crc = retract
        self.bad = {0, 1}
        self.run_job()
        self.assertEqual(seen[0], ([], 'corruption'))
        self.assertEqual(self.worker.result['phase'], 'public_complete')
        self.assertEqual(self.worker.health.report()['state'], 'insufficient_traffic')
        self.assertEqual(cal.Health(self.store).report(), {'state': 'unknown'})

    def test_slow_link_before_a_public_test_reports_the_observed_speed(self):
        self.adapter.speed = 100
        with mock.patch.object(self.adapter, 'link_ready', return_value=False), \
                mock.patch.object(cal, 'adapters', return_value=[self.adapter]), \
                mock.patch.object(self.job, 'measure') as measure:
            self.worker.run_job(self.job)
        measure.assert_not_called()
        self.assertEqual(self.worker.result['phase'], 'failed')
        self.assertIn('100 Mb/s', self.worker.result['error'])
        self.assertNotIn('unavailable', self.worker.result['error'])
        self.assertEqual(self.store.load(), self.original)

    def test_raw_factory_default_does_not_skip_explicit_timing_zero(self):
        self.store.remove_active()
        (self.store.directory / 'previous.json').unlink()
        self.adapter.index = -1
        self.bad = set(range(1, 32))
        self.run_job()
        self.assertEqual(self.worker.result['phase'], 'public_complete')
        self.assertEqual(self.store.load()['index'], 0)
        self.assertEqual(len(self.store.load()['verification']['rounds']), 2)
    def test_recovery_crc_is_link_noise_but_dhcp_timeout_alone_restores_originals(self):
        self.store.replace('previous', self.original)
        crc = 0
        original_counters = self.adapter.counters

        def counters():
            return dict(original_counters(), **{'crc:rx_crc': crc})

        def recovery(cancel, poll=None, require_address=False):
            nonlocal crc
            self.assertTrue(require_address)
            if self.adapter.index == 0:
                crc += 1
            poll()

        with mock.patch.object(self.adapter, 'counters', side_effect=counters), \
                mock.patch.object(self.adapter, 'wait_ready', side_effect=recovery):
            self.run_job()
        # CRC while the link retrains is not evidence; the settled measurement decides.
        self.assertEqual(self.worker.result['phase'], 'public_complete')
        self.assertEqual(self.store.load()['index'], 0)
        self.store.replace('active', self.original)
        self.store.replace('previous', self.older)
        self.adapter.index = 30
        with mock.patch.object(self.adapter, 'wait_ready',
                               side_effect=cal.CandidateError('DHCP timeout')):
            self.run_job()
        self.assertEqual(self.worker.result['phase'], 'failed')
        self.assertEqual(self.adapter.index, 30)
        self.assertEqual(self.store.load(), self.original)
        self.assertEqual(self.store.load('previous'), self.older)

    def test_changed_timing_during_recovery_is_not_crc_rejection(self):
        def recovery(cancel, poll=None, require_address=False):
            self.adapter.index += 1
            poll()
        with mock.patch.object(self.adapter, 'wait_ready', side_effect=recovery):
            self.run_job()
        self.assertEqual(self.worker.result['phase'], 'failed')
        self.assertIn('timing changed', self.worker.result['error'])
        self.assertEqual(self.adapter.index, 30)
        self.assertEqual(self.store.load(), self.original)

    def test_no_hint_inconclusive_seven_recovers_original_then_verifies_eight(self):
        (self.store.directory / 'previous.json').unlink()
        self.bad = set(range(7))

        def recovery(cancel, poll=None, require_address=False):
            if self.adapter.lease and self.adapter.index == 7:
                raise cal.CandidateError('DHCP timeout')
            if poll is not None:
                poll()

        with mock.patch.object(self.adapter, 'wait_ready', side_effect=recovery), \
                mock.patch.object(cal, 'run_command', return_value='1.1.1.1 dev eth0'):
            self.run_job()
        self.assertEqual(self.worker.result['phase'], 'public_complete')
        self.assertEqual(self.store.load()['index'], 8)
        self.assertNotIn('window', self.store.load())
        self.assertEqual(len(self.store.load()['verification']['rounds']), 2)
        self.assertIn('restore', self.adapter.commands)
        self.assertEqual(self.adapter.commands.count('begin'), 2)

    def test_failed_starting_state_recovery_aborts_without_testing_next_candidate(self):
        (self.store.directory / 'previous.json').unlink()
        self.bad = set(range(7))

        def recovery(cancel, poll=None, require_address=False):
            if not self.adapter.lease or self.adapter.index == 7:
                raise cal.CandidateError('DHCP timeout')
            if poll is not None:
                poll()

        with mock.patch.object(self.adapter, 'wait_ready', side_effect=recovery):
            self.run_job()
        self.assertEqual(self.worker.result['phase'], 'failed')
        self.assertIn('Original Ethernet', self.worker.result['error'])
        self.assertNotIn('set 8', self.adapter.commands)
        self.assertEqual(self.adapter.index, 30)
        self.assertFalse(self.adapter.lease)
        self.assertEqual(self.store.load(), self.original)
        self.assertIsNone(self.store.load('previous'))

    def test_valid_previous_hint_is_freshly_verified_and_invalid_hint_is_not_used(self):
        self.run_job()
        self.assertEqual(self.store.load()['index'], self.older['index'])
        self.assertEqual(len(self.store.load()['verification']['rounds']), 2)
        self.store.replace('previous', profile(29, identity={'backend': 'other'}))
        with self.assertLogs('ethernet-calibration', level='WARNING'):
            candidates = self.job.candidates(30)
        self.assertEqual(candidates[0], 0)

    def test_clean_or_inconclusive_current_timing_never_changes_or_saves_profiles(self):
        for state in ('no_errors', 'inconclusive'):
            self.initial = state
            self.run_job()
            self.assertEqual(self.adapter.commands, [])
            self.assertEqual(self.store.load(), self.original)
            self.assertEqual(self.store.load('previous'), self.older)

    def test_non_crc_network_failures_and_cancellation_restore_without_rejection(self):
        for error in (cal.CalibrationError('busy'), cal.CandidateError('timeout'), cal.Cancelled('Back')):
            self.failure = error
            self.run_job()
            self.assertEqual(self.adapter.index, 30)
            self.assertFalse(self.adapter.lease)
            self.assertEqual(self.store.load(), self.original)
            self.assertEqual(self.store.load('previous'), self.older)
            self.adapter.commands.clear()

    def test_full_next_pair_is_reserved_before_starting_and_deadline_is_hard(self):
        self.job.reserved_bytes = cal.PUBLIC_REPAIR_MAX_BYTES - 40_000_000
        with self.assertRaises(cal.CalibrationError):
            self.job.reserve(40, 2)
        self.assertEqual(self.job.reserved_bytes, cal.PUBLIC_REPAIR_MAX_BYTES - 40_000_000)
        self.job.deadline = 0
        with self.assertRaises(cal.CalibrationError):
            self.job.reserve(3)
        with self.assertRaises(cal.CalibrationError):
            self.job.inspect()

    def test_public_profile_rejects_missing_traffic_reopen_and_gigabit_masquerading(self):
        import copy
        self.run_job()
        saved = self.store.load()
        for field, value in (('bytes', 0), ('crc_delta', 1), ('interface', 'eth1'),
                              ('source', '0.0.0.0'), ('bps', 940_000_000), ('index', True)):
            altered = copy.deepcopy(saved)
            altered['verification']['rounds'][0][field] = value
            with self.assertRaises(cal.CalibrationError):
                cal.validate_profile(altered, self.adapter.identity)
        altered = copy.deepcopy(saved)
        altered['verification']['rounds'][1]['generation'] = altered['verification']['rounds'][0]['generation']
        with self.assertRaises(cal.CalibrationError):
            cal.validate_profile(altered, self.adapter.identity)
        altered = copy.deepcopy(saved)
        altered['schema'] = 1
        with self.assertRaises(cal.CalibrationError):
            cal.validate_profile(altered, self.adapter.identity)

    def test_failed_accept_rolls_back_both_profile_slots(self):
        self.run_job()
        saved = self.store.load()
        self.store.replace('active', self.original)
        self.store.replace('previous', self.older)
        with self.assertRaises(cal.CalibrationError):
            self.store.save(saved, self.adapter.identity,
                            lambda: (_ for _ in ()).throw(cal.CalibrationError('accept failed')))
        self.assertEqual(self.store.load(), self.original)
        self.assertEqual(self.store.load('previous'), self.older)

    def test_repeated_public_repair_preserves_previous_lan_profile(self):
        self.run_job()
        saved = self.store.load()
        self.store.save(saved, self.adapter.identity, lambda: None)
        self.assertEqual(self.store.load('previous'), self.original)

    def test_public_profile_boot_application_is_offline(self):
        self.store.replace('previous', self.original)
        self.run_job()
        with mock.patch.object(service, 'ProfileStore', return_value=self.store), \
                mock.patch.object(service, 'adapters', return_value=[self.adapter]), \
                mock.patch.object(service, 'boot_status') as receipt, \
                mock.patch.object(cal, 'DiagnosticReceiver') as traffic:
            self.assertEqual(service.apply_profile(), 0)
        traffic.assert_not_called()
        self.assertEqual(self.adapter.commands[-1], 'profile 0')
        receipt.assert_called_with({'state': 'applied', 'index': 0})

    def test_crc_in_final_round_rejects_candidate_then_verifies_another(self):
        self.store.replace('previous', self.original)
        original = self.measurement
        def measurement(seconds=20):
            result = original(seconds)
            if self.adapter.lease and self.adapter.index == 0 and seconds == 20:
                result['state'] = 'corruption'
            return result
        with mock.patch.object(self.job, 'prepare'), \
                mock.patch.object(self.job, 'measure', side_effect=measurement), \
                mock.patch.object(cal, 'adapters', return_value=[self.adapter]):
            self.worker.run_job(self.job)
        self.assertEqual(self.store.load()['index'], 1)
        self.assertEqual(self.worker.result['phase'], 'public_complete')
        self.assertLessEqual(self.job.reserved_bytes, cal.PUBLIC_REPAIR_MAX_BYTES)


class PublicDiagnosticTests(unittest.TestCase):
    def setUp(self):
        self.adapter = FakeAdapter()
        self.store = mock.Mock()
        self.worker = service.Service(self.store)
        self.job = cal.DiagnosticJob(self.adapter, self.store, '1.1.1.1', 5201, True,
                                     self.worker.update)
        self.before = dict(self.adapter.counters(), generation=1)
        self.after = dict(self.before, rx_bytes=25_000_000)

    def run_diagnostic(self, error=None, received=25_000_000):
        receiver = mock.Mock(received=received, started=None)
        receiver.run.return_value = 20
        if error:
            receiver.run.side_effect = error
        with mock.patch.object(cal, 'adapters', return_value=[]), \
                mock.patch.object(cal, 'run_command', return_value='1.1.1.1 dev eth0'), \
                mock.patch.object(cal, 'DiagnosticReceiver', return_value=receiver), \
                mock.patch.object(self.adapter, 'counters', side_effect=[self.before, self.after, self.after]):
            self.worker.run_job(self.job)

    def test_incumbent_crc_retracts_good_even_if_the_link_then_drops(self):
        crc_after = dict(self.after, **{'crc:rx_crc': 3})
        for error, after in ((cal.CRCError('crc while receiving'), self.after), (None, crc_after)):
            with self.subTest(error=error):
                receiver = mock.Mock(received=25_000_000, started=None)
                receiver.run.return_value = 20
                receiver.run.side_effect = error
                self.job.on_current_crc = mock.Mock()
                self.job.incumbent = True
                with mock.patch.object(cal, 'run_command', return_value='1.1.1.1 dev eth0'), \
                        mock.patch.object(cal, 'DiagnosticReceiver', return_value=receiver), \
                        mock.patch.object(self.adapter, 'counters', side_effect=[self.before, after]), \
                        mock.patch.object(self.adapter, 'link_ready', return_value=False):
                    with self.assertRaises(cal.CalibrationError):
                        self.job.measure(3)
                self.job.on_current_crc.assert_called_once_with(self.job.measure_started)
                self.job.incumbent = False
                self.job.on_current_crc.reset_mock()
                with mock.patch.object(cal, 'run_command', return_value='1.1.1.1 dev eth0'), \
                        mock.patch.object(cal, 'DiagnosticReceiver', return_value=receiver), \
                        mock.patch.object(self.adapter, 'counters', side_effect=[self.before, after]):
                    if error:
                        self.job.measure(3)
                    else:
                        self.assertEqual(self.job.measure(3)['state'], 'corruption')
                self.job.on_current_crc.assert_not_called()

    def test_three_second_screen_requires_real_rate_payload_and_counter_generation(self):
        receiver = mock.Mock(received=3_750_000, started=None)
        receiver.run.return_value = 3
        after = dict(self.before, rx_bytes=3_750_000)
        with mock.patch.object(cal, 'run_command', return_value='1.1.1.1 dev eth0'), \
                mock.patch.object(cal, 'DiagnosticReceiver', return_value=receiver), \
                mock.patch.object(self.adapter, 'counters', side_effect=[self.before, after]):
            self.assertEqual(self.job.measure(3)['state'], 'no_errors')
        receiver.received = 1000
        with mock.patch.object(cal, 'run_command', return_value='1.1.1.1 dev eth0'), \
                mock.patch.object(cal, 'DiagnosticReceiver', return_value=receiver), \
                mock.patch.object(self.adapter, 'counters', side_effect=[self.before, after]):
            self.assertEqual(self.job.measure(3)['state'], 'inconclusive')
        after['generation'] = 2
        with mock.patch.object(cal, 'run_command', return_value='1.1.1.1 dev eth0'), \
                mock.patch.object(cal, 'DiagnosticReceiver', return_value=receiver), \
                mock.patch.object(self.adapter, 'counters', side_effect=[self.before, after]):
            with self.assertRaises(cal.CalibrationError):
                self.job.measure(3)

    def test_busy_server_is_reported_without_another_connection(self):
        receiver = cal.DiagnosticReceiver(self.job, self.adapter.address())
        with mock.patch.object(receiver, 'read', return_value=b'\xff') as read:
            with self.assertRaisesRegex(cal.CalibrationError, 'busy or refused'):
                receiver.expect(mock.Mock(), 9)
        read.assert_called_once()

    def test_clean_limited_rate_test_never_retunes_saves_or_certifies_gigabit(self):
        self.run_diagnostic()
        result = self.worker.result['diagnostic']
        self.assertEqual(result['state'], 'no_errors')
        self.assertFalse(result['saved'])
        self.assertFalse(result['gigabit_verified'])
        self.assertEqual(self.adapter.commands, [])
        self.store.save.assert_not_called()
        self.assertEqual(self.worker.health.state['state'], 'insufficient_traffic')

    def test_crc_is_reported_and_does_not_change_existing_calibration(self):
        self.after['crc:rx_crc'] = 1
        self.run_diagnostic(cal.CRCError('CRC'), received=100_000)
        self.assertEqual(self.worker.result['diagnostic']['state'], 'corruption')
        self.assertEqual(self.worker.health.state['state'], 'corruption')
        self.assertEqual(self.adapter.commands, [])
        self.store.save.assert_not_called()

    def test_low_payload_is_inconclusive_not_a_clean_calibration(self):
        self.run_diagnostic(received=100_000)
        self.assertEqual(self.worker.result['diagnostic']['state'], 'inconclusive')
        self.store.save.assert_not_called()

    def test_generation_change_aborts_diagnostic(self):
        self.after['generation'] = 2
        self.run_diagnostic()
        self.assertEqual(self.worker.result['phase'], 'failed')
        self.assertIn('reopened', self.worker.result['error'])
        self.store.save.assert_not_called()

    def test_connection_failure_does_not_hide_crc_observed_during_the_check(self):
        self.after['crc:rx_crc'] = 1
        self.run_diagnostic(OSError('connection timed out'), received=0)
        self.assertEqual(self.worker.result['phase'], 'failed')
        self.assertEqual(self.worker.health.state['state'], 'corruption')
        self.store.save.assert_not_called()

    def test_off_adapter_traffic_is_rejected(self):
        self.after['rx_bytes'] = 0
        self.run_diagnostic()
        self.assertEqual(self.worker.result['phase'], 'failed')
        self.assertIn('onboard', self.worker.result['error'])

    def test_control_lengths_are_bounded_before_receiving(self):
        receiver = cal.DiagnosticReceiver(self.job, self.adapter.address())
        stream = mock.Mock()
        with self.assertRaises(cal.CalibrationError):
            receiver.read(stream, 65_537, cal.time.monotonic() + 5)
        stream.recv.assert_not_called()

    def test_receive_cap_is_enforced_even_if_server_ignores_requested_rate(self):
        job = types.SimpleNamespace(cancel=cal.threading.Event(), inspect=mock.Mock(),
                                    attempt_seconds=20, attempt_payload=cal.PUBLIC_MAX_BYTES + 1_000_000)
        receiver = cal.DiagnosticReceiver(job, '127.0.0.1')
        control, data = mock.Mock(), mock.Mock()
        for stream in (control, data):
            stream.__enter__ = mock.Mock(return_value=stream)
            stream.__exit__ = mock.Mock()
        data.recv.side_effect = lambda size: b'x' * size
        response = cal.json.dumps({'streams': []}).encode()
        with mock.patch.object(receiver, 'connect', side_effect=[control, data]), \
                mock.patch.object(receiver, 'expect'), \
                mock.patch.object(receiver, 'read', side_effect=[
                    cal.struct.pack('!I', len(response)), response]), \
                mock.patch.object(cal.select, 'select', return_value=([data], [], [])):
            receiver.run()
        self.assertEqual(receiver.received, cal.PUBLIC_MAX_BYTES)
        self.assertTrue(all(call.args[0] <= 64 * 1024 for call in data.recv.call_args_list))

    def test_cancel_does_not_read_or_change_calibration(self):
        self.job.cancel.set()
        receiver = cal.DiagnosticReceiver(self.job, self.adapter.address())
        with self.assertRaises(cal.Cancelled):
            receiver.check()
        self.assertEqual(self.adapter.commands, [])

    def test_public_request_selects_diagnostic_instead_of_calibration_worker(self):
        with mock.patch.object(service, 'adapters', return_value=[self.adapter]), \
                mock.patch.object(service.threading, 'Thread'):
            self.worker.request({'version': 1, 'action': 'start', 'address': '1.1.1.1',
                                 'port': 5201, 'public': True, 'consent': True})
        self.assertIsInstance(self.worker.job, cal.DiagnosticJob)


class HTTPSPolicyTests(unittest.TestCase):
    run_job = PublicRepairTests.run_job

    def setUp(self):
        PublicRepairTests.setUp(self)
        self.job = cal.PublicRepairJob(self.adapter, self.store, None, None, True,
                                      self.worker.update, backend=cal.HTTPS_BACKEND)
        self.job.address = '1.1.1.1'
        self.job.source = self.adapter.address()

    def measurement(self, seconds=20):
        result = PublicRepairTests.measurement(self, seconds)
        transport = https_evidence(result['bytes'], seconds)
        transport['backend'] = cal.HTTPS_BACKEND
        self.job.last_measurement['transport'] = transport
        return result

    def test_shared_search_reapply_save_and_lan_history_for_https(self):
        self.store.replace('previous', self.original)
        self.bad = {0}
        self.run_job()
        saved = self.store.load()
        self.assertEqual(saved['schema'], 4)
        self.assertEqual(saved['traffic_backend'], cal.HTTPS_BACKEND)
        self.assertEqual(cal.validate_profile(saved, self.adapter.identity), 1)
        self.assertEqual(self.store.load('previous'), self.original)
        self.assertEqual(self.worker.result['phase'], 'public_complete')
        self.assertFalse(self.adapter.lease)
        self.assertFalse(self.worker.result['gigabit_verified'])
        self.assertEqual(self.worker.health.state['state'], 'insufficient_traffic')

    def test_service_failure_and_cancel_do_not_reject_timings_or_change_slots(self):
        for error in (cal.CalibrationError('HTTPS server refused/status 429'),
                      cal.CalibrationError('TLS certificate verification failed'), cal.Cancelled()):
            with self.subTest(error=error):
                self.setUp()
                before = slot_bytes(self.store)
                self.failure = error
                self.run_job()
                self.assertEqual(slot_bytes(self.store), before)
                self.assertEqual(self.adapter.index, 30)
                self.assertFalse(self.adapter.lease)
                self.assertNotIn('accept', self.adapter.commands)

    def test_https_accept_failure_rolls_back_both_slots_and_runtime(self):
        before = slot_bytes(self.store)
        original_write = self.adapter.write
        def write(command):
            if command == 'accept':
                raise cal.CalibrationError('accept refused')
            original_write(command)
        with mock.patch.object(self.adapter, 'write', side_effect=write):
            self.run_job()
        self.assertEqual(slot_bytes(self.store), before)
        self.assertEqual(self.adapter.index, 30)
        self.assertFalse(self.adapter.lease)

    def test_insufficient_or_buffered_only_transport_cannot_save(self):
        original = self.measurement
        def measure(seconds=20):
            result = original(seconds)
            if self.adapter.lease and seconds == 20:
                self.job.last_measurement['transport']['tcp_progress_seconds'] = 1
            return result
        before = slot_bytes(self.store)
        with mock.patch.object(self, 'measurement', side_effect=measure):
            self.run_job()
        self.assertEqual(slot_bytes(self.store), before)
        self.assertNotIn('accept', self.adapter.commands)

    def test_start_source_requires_consent_and_rejects_arbitrary_urls(self):
        for extra in ({'consent': False}, {'url': 'https://example.org/file'},
                      {'address': '1.1.1.1'}, {'port': 80}, {'preset': 'other'},
                      {'backend': 'librespeed'}, {'public': False}):
            request = {'version': 1, 'action': 'start', 'public': True,
                       'consent': True, 'backend': cal.HTTPS_BACKEND}
            request.update(extra)
            with self.subTest(extra=extra), \
                    mock.patch.object(service, 'adapters', return_value=[self.adapter]), \
                    mock.patch.object(service.threading, 'Thread') as thread:
                with self.assertRaises(cal.CalibrationError):
                    self.worker.request(request)
                thread.assert_not_called()
        with mock.patch.object(service, 'adapters', return_value=[self.adapter]), \
                mock.patch.object(service.threading, 'Thread'):
            self.worker.request({'version': 1, 'action': 'start', 'public': True,
                                 'consent': True, 'backend': cal.HTTPS_BACKEND})
        self.assertEqual(self.worker.job.backend, cal.HTTPS_BACKEND)
        self.assertIsNone(self.worker.job.address)

    def test_shared_aggregate_and_deadline_reservations_are_not_refunded(self):
        self.job.reserved_bytes = cal.PUBLIC_REPAIR_MAX_BYTES-cal.PUBLIC_PAYLOAD
        self.job.reserve(20)
        with self.assertRaises(cal.CalibrationError):
            self.job.reserve(3)
        self.job.reserved_bytes = 0
        self.job.deadline = cal.time.monotonic()+39
        with self.assertRaises(cal.CalibrationError):
            self.job.reserve(40, attempts=2)

    def test_dns_is_pinned_before_timing_changes_and_requires_a_public_route(self):
        with mock.patch('https_receive.run_command', return_value='1.1.1.1 8.8.8.8') as dns, \
                mock.patch.object(cal, 'adapters', return_value=[self.adapter]), \
                mock.patch.object(self.job, 'route', return_value='1.1.1.1 dev wlan0'):
            with self.assertRaisesRegex(cal.CalibrationError, 'onboard adapter'):
                self.job.prepare()
        dns.assert_called_once()
        self.assertEqual(dns.call_args.args[0][-1], 'speed.cloudflare.com')
        self.assertEqual((self.job.address, self.job.port), ('1.1.1.1', 443))
        self.assertEqual(self.adapter.commands, [])

    def test_invalid_dns_and_cancel_do_not_start_tests(self):
        from https_receive import resolve_server
        for result in ('', 'invalid', '127.0.0.1', '1.1.1.1 192.168.1.1', '224.0.0.1'):
            with self.subTest(result=result), mock.patch('https_receive.run_command', return_value=result):
                with self.assertRaises(cal.Inconclusive):
                    resolve_server(self.job.cancel, self.job.deadline)
        with mock.patch('https_receive.run_command') as lookup:
            with self.assertRaises(cal.Inconclusive):
                resolve_server(self.job.cancel, cal.time.monotonic() - 1)
            self.job.cancel.set()
            with self.assertRaises(cal.Cancelled):
                resolve_server(self.job.cancel, self.job.deadline)
        lookup.assert_not_called()

    def test_clean_or_buffered_initial_download_leaves_timing_untouched(self):
        original = slot_bytes(self.store)
        before = self.adapter.counters()
        after = dict(before, rx_bytes=cal.PUBLIC_PAYLOAD)
        for seconds, expected in ((20, 'no_errors'), (1, 'inconclusive')):
            receiver = mock.Mock(received=cal.PUBLIC_PAYLOAD, evidence=https_evidence(seconds=seconds))
            receiver.run.return_value = 20
            with self.subTest(seconds=seconds), \
                    mock.patch('https_receive.resolve_server', return_value='1.1.1.1'), \
                    mock.patch.object(cal, 'adapters', return_value=[self.adapter]), \
                    mock.patch.object(self.job, 'route', return_value='1.1.1.1 dev eth0'), \
                    mock.patch('https_receive.HTTPSReceiver', return_value=receiver), \
                    mock.patch.object(self.adapter, 'counters', side_effect=[before, after]):
                self.worker.run_job(self.job)
                self.assertEqual(self.worker.result['diagnostic']['state'], expected)
                receiver.run.assert_called_once()
                self.assertEqual(slot_bytes(self.store), original)
                self.assertEqual(self.adapter.commands, [])


class LegacyHTTPSProfileTests(unittest.TestCase):
    """Profiles saved by the experimental HTTPS backend must keep working."""

    def setUp(self):
        PublicRepairTests.setUp(self)

    def test_offline_https_and_old_profiles_need_no_network(self):
        with mock.patch.object(cal, 'run_command', side_effect=AssertionError('network forbidden')):
            for saved in (profile(), public_profile(), https_profile()):
                self.assertEqual(cal.validate_profile(saved, saved['identity']), 29)
        with mock.patch.object(service, 'adapters', return_value=[self.adapter]), \
                mock.patch.object(service, 'BOOT_STATUS', Path(self.directory.name)/'boot.json'):
            self.store.replace('active', https_profile(30, self.adapter.identity))
            state = self.worker.status()
        self.assertEqual(state['profile']['traffic_backend'], cal.LEGACY_HTTPS_BACKEND)
        self.assertNotIn('send_bps', state['last_verification'])

    def test_https_profile_rejects_forged_transport_source_tls_framing_and_claims(self):
        changes = [('tls_verified', False), ('certificate_sha256', ''), ('http_status', 503),
                   ('endpoint', 'https://example.org/file'), ('backend', 'librespeed'),
                   ('wire_rate_limited', True), ('wire_bytes_capped', True),
                   ('tcp_progress_seconds', 1), ('tcp_progress_seconds', float('nan')),
                   ('tcp_unique_received_bytes', 1), ('requested_bytes', 1),
                   ('declared_bytes', 1), ('interface', 'eth1'), ('source', '127.0.0.1'),
                   ('generation', 2), ('index', 30), ('application_bps', 100)]
        for key, value in changes:
            saved = https_profile()
            saved['verification']['rounds'][0][key] = value
            with self.subTest(key=key), self.assertRaises(cal.CalibrationError):
                cal.validate_profile(saved, saved['identity'])
        saved = https_profile()
        for item in saved['verification']['rounds']:
            item.update(framing='chunked', declared_bytes=None)
        self.assertEqual(cal.validate_profile(saved, saved['identity']), 29)

    def test_legacy_https_profile_is_applied_at_boot_without_network(self):
        self.store.replace('active', https_profile(30, self.adapter.identity))
        with mock.patch.object(service, 'ProfileStore', return_value=self.store), \
                mock.patch.object(service, 'adapters', return_value=[self.adapter]), \
                mock.patch.object(service, 'boot_status') as receipt, \
                mock.patch.object(cal, 'run_command', side_effect=AssertionError('network forbidden')):
            self.assertEqual(service.apply_profile(), 0)
        self.assertEqual(self.adapter.commands[-1], 'profile 30')
        receipt.assert_called_with({'state': 'applied', 'index': 30})

    def test_removed_https_backend_cannot_be_started(self):
        request = {'version': 1, 'action': 'start', 'public': True, 'consent': True,
                   'backend': cal.LEGACY_HTTPS_BACKEND}
        with mock.patch.object(service, 'adapters', return_value=[self.adapter]), \
                mock.patch.object(service.threading, 'Thread') as thread:
            with self.assertRaisesRegex(cal.CalibrationError, 'Unsupported traffic backend'):
                self.worker.request(request)
        thread.assert_not_called()
        self.assertIsNone(self.worker.job)


class ManualTimingTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.store = cal.ProfileStore(self.directory.name)
        self.adapter = FakeAdapter()
        self.worker = service.Service(self.store)
        self.boot = mock.patch.object(service, 'boot_status').start()
        self.addCleanup(mock.patch.stopall)

    def manual(self, index=30):
        return {'schema':3,'kind':'manual_unverified','identity':self.adapter.identity,
                'index':index,'manually_set_at':1_700_000_000}

    def test_manual_schema_rejects_verification_claims_and_invalid_indexes(self):
        for index in (0, 31, 32, 39, 63):
            self.assertEqual(cal.validate_profile(self.manual(index),self.adapter.identity),index)
        for change in ({'index':True},{'index':64},{'kind':'lan_gigabit'},
                       {'verification':{}},{'window':[28,31]},{'manually_set_at':True}):
            with self.subTest(change=change):
                value=dict(self.manual(),**change)
                with self.assertRaises(cal.CalibrationError):
                    cal.validate_profile(value,self.adapter.identity)

    def test_manual_save_preserves_absent_active_and_previous_lan_history(self):
        self.store.replace('previous',profile(29))
        before=slot_bytes(self.store)['previous']
        with mock.patch.object(cal,'run_command') as traffic:
            self.worker.control('manual',self.adapter,31)
            self.worker.control('manual',self.adapter,0)
        traffic.assert_not_called()
        self.assertEqual(slot_bytes(self.store)['previous'],before)
        value=self.store.load()
        self.assertEqual(value['kind'],'manual_unverified')
        self.assertNotIn('verification',value)
        self.assertEqual(self.adapter.index,0)

    def test_manual_over_public_and_clear_keep_verified_previous_bytes(self):
        self.store.replace('previous',profile(29))
        self.store.replace('active',public_profile(30))
        previous=slot_bytes(self.store)['previous']
        self.worker.control('manual',self.adapter,31)
        self.assertEqual(slot_bytes(self.store)['previous'],previous)
        self.worker.control('clear',self.adapter)
        self.assertIsNone(self.store.load())
        self.assertEqual(slot_bytes(self.store)['previous'],previous)
        self.assertEqual(self.adapter.index,-1)

    def test_manual_promotes_verified_active_and_retains_it_on_repeat(self):
        self.store.replace('active',profile(30))
        self.store.replace('previous',profile(29))
        active=slot_bytes(self.store)['active']
        self.worker.control('manual',self.adapter,31)
        self.worker.control('manual',self.adapter,0)
        self.assertEqual(slot_bytes(self.store)['previous'],active)
        self.store.save(profile(28),self.adapter.identity,lambda:None)
        self.assertEqual(slot_bytes(self.store)['previous'],active)

    def test_manual_invalid_existing_identity_is_not_silently_overwritten(self):
        self.store.replace('previous',profile(29,{'backend':'old'}))
        before=slot_bytes(self.store)
        with self.assertRaises(cal.CalibrationError):
            self.worker.control('manual',self.adapter,31)
        self.assertEqual(slot_bytes(self.store),before)
        self.assertEqual(self.adapter.commands,[])

    def test_manual_storage_failure_restores_runtime_and_slots(self):
        self.store.replace('previous',profile(29))
        before=slot_bytes(self.store)
        with mock.patch.object(self.store,'replace',side_effect=OSError('disk full')):
            with self.assertRaises(OSError):
                self.worker.control('manual',self.adapter,31)
        self.assertEqual(slot_bytes(self.store),before)
        # The driver is changed and checked first, then put back.
        self.assertEqual(self.adapter.commands,['profile 31','profile 30'])
        self.assertEqual(self.adapter.index,30)

    def test_interrupted_manual_save_never_leaves_unapplied_timing_for_boot(self):
        for point in ('driver','storage'):
            with self.subTest(point=point):
                self.store.replace('active',profile(30))
                self.store.replace('previous',profile(29))
                self.adapter=FakeAdapter()
                write=self.adapter.write
                def interrupted_write(command):
                    if point=='driver' and command=='profile 4':
                        raise KeyboardInterrupt
                    write(command)
                patches=[mock.patch.object(self.adapter,'write',side_effect=interrupted_write)]
                if point=='storage':
                    patches.append(mock.patch.object(self.store,'replace_bytes',
                                                     side_effect=KeyboardInterrupt))
                with patches[0], (patches[1] if len(patches)>1 else mock.MagicMock()):
                    with self.assertRaises(KeyboardInterrupt):
                        self.worker.control('manual',self.adapter,4)
                self.assertEqual(self.store.load()['index'],30)
                boot=FakeAdapter(); boot.index=-1
                with mock.patch.object(service,'ProfileStore',return_value=self.store), \
                        mock.patch.object(service,'adapters',return_value=[boot]):
                    self.assertEqual(service.apply_profile(),0)
                self.assertEqual(boot.index,30)

    def test_manual_ordinary_driver_failure_leaves_slots_untouched(self):
        self.store.replace('active',profile(30))
        self.store.replace('previous',profile(29))
        before=slot_bytes(self.store)
        with mock.patch.object(self.adapter,'write',side_effect=OSError('driver refused')):
            with self.assertRaises(OSError):
                self.worker.control('manual',self.adapter,4)
        self.assertEqual(slot_bytes(self.store),before)

    def test_manual_readback_failure_restores_both_slots_and_original_runtime(self):
        self.store.replace('active',profile(30))
        self.store.replace('previous',profile(29))
        before=slot_bytes(self.store)
        capabilities=self.adapter.capabilities
        def cap():
            result=capabilities()
            if result['index']==31:result['error']=-1
            return result
        with mock.patch.object(self.adapter,'capabilities',side_effect=cap):
            with self.assertRaises(cal.CalibrationError):
                self.worker.control('manual',self.adapter,31)
        self.assertEqual(slot_bytes(self.store),before)
        self.assertEqual(self.adapter.index,30)

    def test_upper_manual_round_trip_and_legacy_boot(self):
        self.adapter.max_index = 63
        self.worker.control('manual', self.adapter, 63)
        self.assertEqual(self.store.load()['index'], 63)
        self.adapter.write('default')
        with mock.patch.object(service, 'ProfileStore', return_value=self.store), \
                mock.patch.object(service, 'adapters', return_value=[self.adapter]):
            self.assertEqual(service.apply_profile(), 0)
            self.assertEqual(self.adapter.index, 63)
            self.assertEqual(self.worker.status()['max_index'], 63)
            self.adapter.write('default')
            self.adapter.max_index = 31
            self.adapter.commands.clear()
            service.apply_profile()
            self.assertNotIn('profile 63', self.adapter.commands)
            self.assertEqual(self.store.load()['index'], 63)

    def test_manual_boot_applies_offline_without_claiming_verified_status(self):
        self.store.replace('active',self.manual(31))
        with mock.patch.object(service,'ProfileStore',return_value=self.store), \
                mock.patch.object(service,'adapters',return_value=[self.adapter]), \
                mock.patch.object(self.adapter,'address') as address, \
                mock.patch.object(cal,'run_command') as traffic:
            self.assertEqual(service.apply_profile(),0)
        address.assert_not_called()
        traffic.assert_not_called()
        self.assertEqual(self.adapter.index,31)
        with mock.patch.object(service,'adapters',return_value=[self.adapter]), \
                mock.patch.object(service,'BOOT_STATUS',Path(self.directory.name)/'missing'):
            status=self.worker.status()
        self.assertEqual(status['profile']['kind'],'manual_unverified')
        self.assertFalse(status['manual_timing']['gigabit_verified'])
        self.assertNotIn('last_verification',status)
        self.assertNotEqual(status['health']['state'],'healthy')

    def test_manual_api_rejects_missing_consent_and_non_integer_index(self):
        with mock.patch.object(service,'adapters',return_value=[self.adapter]):
            for request in ({'index':True,'consent':True},{'index':32,'consent':True},
                            {'index':30},{'index':30,'consent':1}):
                with self.subTest(request=request):
                    with self.assertRaises(cal.CalibrationError):
                        self.worker.request(dict(request,version=1,action='manual'))
        self.assertEqual(self.adapter.commands,[])
        self.assertIsNone(self.worker.thread)

    def test_manual_boot_record_failure_restores_release_default_and_slots(self):
        self.adapter.index=-1
        self.store.replace('previous',profile(29))
        before=slot_bytes(self.store)
        self.boot.side_effect=OSError('boot record unavailable')
        with self.assertRaises(OSError):
            self.worker.control('manual',self.adapter,30)
        self.assertEqual(slot_bytes(self.store),before)
        self.assertEqual(self.adapter.index,-1)
        self.assertEqual(self.adapter.commands[-1],'default')

    def test_manual_pending_apply_and_foreign_lease_are_distinct(self):
        self.adapter.lease=True
        with self.assertRaises(cal.CalibrationError):
            self.worker.control('manual',self.adapter,31)
        self.assertEqual(self.adapter.commands,[])
        self.assertIsNone(self.store.load())
        self.adapter.lease=False
        capabilities=self.adapter.capabilities
        with mock.patch.object(self.adapter,'capabilities',
                               side_effect=lambda:dict(capabilities(),applied=False)):
            self.worker.control('manual',self.adapter,31)
        self.boot.assert_called_with({'state':'pending','index':31,'kind':'manual_unverified'})

    def test_manual_failed_runtime_rollback_is_reported_explicitly(self):
        before=slot_bytes(self.store)
        write=self.adapter.write
        def command(value):
            if value=='profile 30':raise OSError('rollback rejected')
            write(value)
        self.boot.side_effect=OSError('boot record unavailable')
        with mock.patch.object(self.adapter,'write',side_effect=command):
            with self.assertRaisesRegex(cal.CalibrationError,'restoration also failed'):
                self.worker.control('manual',self.adapter,31)
        self.assertEqual(slot_bytes(self.store),before)

    def test_rejected_manual_write_does_not_reopen_again(self):
        writes = []
        def command(value):
            writes.append(value)
            raise OSError('driver rejected timing')
        with mock.patch.object(self.adapter, 'write', side_effect=command):
            with self.assertRaises(OSError):
                self.worker.control('manual', self.adapter, 5)
        self.assertEqual(writes, ['profile 5'])
        self.assertIsNone(self.store.load())

    def test_manual_profile_cannot_apply_to_another_adapter(self):
        value=self.manual()
        value['identity']={'backend':'different'}
        self.store.replace('active',value)
        with mock.patch.object(service,'ProfileStore',return_value=self.store), \
                mock.patch.object(service,'adapters',return_value=[self.adapter]):
            self.assertEqual(service.apply_profile(),1)
        self.assertEqual(self.adapter.commands,[])


class TimingUXTests(unittest.TestCase):
    def setUp(self):
        ManualTimingTests.setUp(self)

    def status(self):
        with mock.patch.object(service, 'adapters', return_value=[self.adapter]), \
                mock.patch.object(service, 'BOOT_STATUS', Path(self.directory.name) / 'absent'):
            return self.worker.status()

    def test_all_four_profile_schemas_validate_offline_and_report_saved_index(self):
        manual = {'schema': 3, 'kind': 'manual_unverified', 'index': 0,
                  'identity': self.adapter.identity, 'manually_set_at': 1700000000}
        for saved in (profile(29), public_profile(30), manual, https_profile(31)):
            with self.subTest(schema=saved['schema']):
                self.store.replace('active', saved)
                self.assertEqual(cal.validate_profile(saved, self.adapter.identity), saved['index'])
                status = self.status()
                self.assertEqual(status['profile']['configured_index'], saved['index'])
                self.assertNotEqual(status['health']['state'], 'healthy')

    def test_factory_current_and_pending_failed_saved_timings_are_distinct(self):
        self.store.replace('active', https_profile(31))
        self.adapter.index = -1
        status = self.status()
        self.assertEqual(status['timing'], {'index': 0, 'factory': True, 'state': 'applied'})
        self.assertEqual(status['profile']['configured_index'], 31)
        self.assertEqual(status['profile']['state'], 'inactive')
        cap = dict(self.adapter.capabilities(), index=31, applied=False)
        with mock.patch.object(self.adapter, 'capabilities', return_value=cap):
            status = self.status()
            self.assertEqual(status['timing']['state'], 'pending')
            self.assertEqual(status['profile']['state'], 'pending')
            cap.update(applied=True, error=5)
            status = self.status()
            self.assertEqual(status['timing']['state'], 'failed')
            self.assertNotEqual(status['profile']['state'], 'applied')

    def test_https_to_manual_save_preserves_genuine_lan_history_and_restores_it(self):
        self.store.replace('previous', profile(29))
        before = slot_bytes(self.store)['previous']
        self.store.replace('active', https_profile(30))
        self.worker.control('manual', self.adapter, 0)
        self.assertEqual(self.store.load()['schema'], 3)
        self.assertEqual(slot_bytes(self.store)['previous'], before)
        self.worker.control('restore', self.adapter)
        self.assertEqual(cal.validate_profile(self.store.load(), self.adapter.identity), 29)
        self.assertEqual(self.adapter.index, 29)

    def test_manual_save_can_restore_previous_https_without_network_verification(self):
        self.store.replace('active', https_profile(31))
        self.worker.control('manual', self.adapter, 0)
        self.assertEqual(self.store.load('previous')['schema'], 4)
        with mock.patch.object(cal, 'run_command') as traffic:
            self.worker.control('restore', self.adapter)
        traffic.assert_not_called()
        self.assertEqual(self.store.load()['schema'], 4)
        self.assertEqual(self.adapter.index, 31)

    def test_recovery_status_counts_down_without_driver_reads_and_cancel_remains_available(self):
        job = cal.PublicRepairJob(self.adapter, self.store, '1.1.1.1', 5201, True, self.worker.update)
        self.worker.job = job
        self.worker.current_adapter = self.adapter
        self.worker.thread = mock.Mock()
        self.worker.thread.is_alive.return_value = True
        self.worker.operation_started = 10
        job.update({'phase': 'public_scanning', 'candidate': 7,
                    'candidate_number': 8, 'candidate_total': 32})
        job.update({'phase': 'public_recovering', 'candidate': 7})
        seen = []
        def recovery(cancel, **kwargs):
            with mock.patch.object(self.adapter, 'capabilities', side_effect=AssertionError('driver locked')), \
                    mock.patch.object(service, 'adapters', side_effect=AssertionError('driver locked')):
                for now in (21, 24):
                    with mock.patch.object(cal.time, 'monotonic', return_value=now):
                        seen.append(self.worker.status())
                self.worker.request({'version': 1, 'action': 'cancel'})
            self.assertTrue(cancel.is_set())
            raise cal.Cancelled('cancelled during address recovery')
        with mock.patch.object(cal.time, 'monotonic', return_value=20), \
                mock.patch.object(self.adapter, 'wait_ready', side_effect=recovery):
            with self.assertRaises(cal.Cancelled):
                job.wait_ready()
        self.assertEqual([s['recovery_remaining_seconds'] for s in seen], [19, 16])
        self.assertEqual([s['elapsed_seconds'] for s in seen], [11, 14])
        self.assertTrue(all(s['candidate'] == 7 and s['phase'] == 'public_recovering' for s in seen))
        self.assertTrue(all(s['candidate_number'] == 8 and s['candidate_total'] == 32 for s in seen))

    def test_receive_poll_publishes_real_payload_and_round_progress(self):
        job = cal.PublicRepairJob(self.adapter, self.store, '1.1.1.1', 5201, True, self.worker.update)
        job.source = self.adapter.address()
        job.before = self.adapter.counters()
        job.sampled = 0
        job.attempt_seconds, job.attempt_payload = 20, 25_000_000
        job.current_receiver = types.SimpleNamespace(received=1_250_000, started=10)
        job.update({'phase': 'public_verifying', 'candidate': 30,
                    'verification_round': 2, 'verification_rounds': 2})
        with mock.patch.object(cal.time, 'monotonic', return_value=11):
            job.inspect()
        first = dict(self.worker.result)
        job.current_receiver.received = 2_500_000
        with mock.patch.object(cal.time, 'monotonic', return_value=12):
            job.inspect()
        self.assertEqual(first['received_bytes'], 1_250_000)
        self.assertEqual(self.worker.result['received_bytes'], 2_500_000)
        self.assertEqual(self.worker.result['traffic_seconds'], 2)
        self.assertEqual(self.worker.result['verification_round'], 2)

    def test_inconclusive_corruption_and_persistence_failures_have_distinct_outcomes(self):
        for error, expected in ((cal.Inconclusive('server busy'), 'inconclusive'),
                                (cal.CRCError('packet errors'), 'corruption'),
                                (OSError('profile sync failed'), 'failed')):
            with self.subTest(outcome=expected):
                before = slot_bytes(self.store)
                job = cal.PublicRepairJob(self.adapter, self.store, '1.1.1.1', 5201,
                                          True, self.worker.update)
                with mock.patch.object(job, 'run', side_effect=error):
                    self.worker.run_job(job)
                self.assertEqual(self.worker.result['phase'], expected)
                self.assertEqual(slot_bytes(self.store), before)


class LinkReportTests(unittest.TestCase):
    def finished_share(self, address):
        adapter = FakeAdapter()
        worker = service.Service(mock.Mock())
        job = cal.ShareJob(adapter, mock.Mock(), address, worker.update)
        before = dict(adapter.counters(), generation=1)

        def run():
            job.last_measurement = {'before': before,
                                    'after': dict(before, rx_bytes=3_525_000_000),
                                    'ended': 30, 'evidence': evidence()}
            worker.update({'phase': 'complete'})

        with mock.patch.object(job, 'run', side_effect=run):
            worker.run_job(job)
        return worker

    def test_unresolved_share_completion_does_not_mark_onboard_healthy(self):
        self.assertEqual(self.finished_share('192.168.50.10').health.state['state'], 'healthy')
        self.assertEqual(self.finished_share(None).health.state['state'], 'insufficient_traffic')

    def test_status_reports_link_state_from_before_the_operation(self):
        adapter = FakeAdapter()
        worker = service.Service(mock.MagicMock())
        with mock.patch.object(adapter, 'link_state',
                               return_value={'carrier': True, 'speed_mbps': 100}), \
                mock.patch.object(adapter, 'link_ready', return_value=False):
            worker.link_before = service.link_summary(adapter)
        with mock.patch.object(service, 'adapters', return_value=[]):
            status = worker.status()
        self.assertEqual(status['link_before'],
                         {'carrier': True, 'speed_mbps': 100, 'gigabit_full': False})


class HealthTests(unittest.TestCase):
    def test_recovered_link_clears_stale_link_down_without_claiming_healthy(self):
        adapter = FakeAdapter()
        health = cal.Health()
        with mock.patch.object(adapter, 'link_ready', side_effect=[False, True, True]):
            health.sample(adapter, 0)
            self.assertEqual(health.state['state'], 'link_down')
            health.sample(adapter, 5)
            self.assertEqual(health.state['state'], 'unknown')
            health.sample(adapter, 6)
            self.assertEqual(health.state['state'], 'unknown')
        with mock.patch.object(adapter, 'link_ready', return_value=False):
            health.sample(adapter, 7)
        self.assertEqual(health.state['state'], 'link_down')

    def test_admin_down_interface_reads_as_link_down_without_logging_errors(self):
        adapter = FakeAdapter()
        worker = service.Service(mock.Mock())
        with mock.patch.object(adapter, 'link_ready', side_effect=OSError(22, 'Invalid argument')), \
                self.assertNoLogs(service.log, 'ERROR'):
            worker.sample_health(adapter)
            worker.sample_health(adapter)
        self.assertEqual(worker.health.state, {'state': 'link_down'})

    def test_unexpected_link_read_error_still_reports_unknown_with_cause(self):
        adapter = FakeAdapter()
        worker = service.Service(mock.Mock())
        with mock.patch.object(adapter, 'link_ready', side_effect=OSError(5, 'Input/output error')), \
                self.assertLogs(service.log, 'ERROR'):
            worker.sample_health(adapter)
        self.assertEqual(worker.health.state['state'], 'unknown')
        self.assertIn('Input/output error', worker.health.state['error'])

    def test_verified_traffic_seeds_recent_health_but_reopen_invalidates_it(self):
        adapter = FakeAdapter()
        before = dict(adapter.counters(), generation=1)
        after = dict(before, rx_bytes=3_525_000_000)
        health = cal.Health()
        health.verified(adapter, {'before': before, 'after': after, 'ended': 30,
                                  'evidence': evidence()})
        self.assertEqual(health.state['state'], 'healthy')
        with mock.patch.object(adapter, 'counters', return_value=after):
            health.sample(adapter, 31)
        self.assertEqual(health.state['state'], 'healthy')
        with mock.patch.object(adapter, 'counters', return_value=dict(after, generation=2)):
            health.sample(adapter, 32)
        self.assertEqual(health.state['state'], 'unknown')

    def test_replug_right_after_verified_traffic_is_link_training_not_corruption(self):
        adapter = FakeAdapter()
        before = dict(adapter.counters(), generation=1)
        after = dict(before, rx_bytes=3_525_000_000)
        crc = next(key for key in after if key.startswith('crc:'))
        health = cal.Health()
        with mock.patch.object(adapter, 'carrier_changes', create=True, return_value=4):
            health.verified(adapter, {'before': before, 'after': after, 'ended': 30,
                                      'evidence': evidence()})
        with mock.patch.object(adapter, 'carrier_changes', create=True, return_value=6), \
                mock.patch.object(adapter, 'counters', return_value=dict(after, **{crc: after[crc] + 4})):
            health.sample(adapter, 31)
        self.assertEqual(health.state['state'], 'unknown')

    def test_counters_seeded_without_a_carrier_count_ignore_the_first_window(self):
        adapter = FakeAdapter()
        before = dict(adapter.counters(), generation=1)
        after = dict(before, rx_bytes=3_525_000_000)
        crc = next(key for key in after if key.startswith('crc:'))
        health = cal.Health()
        with mock.patch.object(adapter, 'carrier_changes', create=True, side_effect=OSError(5, 'EIO')):
            health.verified(adapter, {'before': before, 'after': after, 'ended': 30,
                                      'evidence': evidence()})
        with mock.patch.object(adapter, 'carrier_changes', create=True, return_value=6), \
                mock.patch.object(adapter, 'counters', return_value=dict(after, **{crc: after[crc] + 4})):
            health.sample(adapter, 31)
        self.assertNotEqual(health.state['state'], 'corruption')

    def test_crc_counted_while_carrier_reads_fail_cannot_authorize_a_move(self):
        adapter = FakeAdapter()
        before = dict(adapter.counters(), generation=1)
        after = dict(before, rx_bytes=3_525_000_000)
        crc = next(key for key in after if key.startswith('crc:'))
        health = cal.Health()
        with mock.patch.object(adapter, 'carrier_changes', create=True, side_effect=OSError(5, 'EIO')):
            health.verified(adapter, {'before': before, 'after': after, 'ended': 30,
                                      'evidence': evidence()})
            with mock.patch.object(adapter, 'counters', return_value=dict(after, **{crc: after[crc] + 4})):
                health.sample(adapter, 31)
        self.assertEqual(health.state['state'], 'corruption')
        with mock.patch.object(adapter, 'carrier_changes', create=True, return_value=6), \
                mock.patch.object(adapter, 'counters', return_value=dict(after, **{crc: after[crc] + 4})):
            health.sample(adapter, 32)
        self.assertNotIn('generation', health.state)
        self.assertNotIn('measured_at', health.state)

    def test_intermittent_carrier_read_failures_still_reach_a_verdict(self):
        adapter = FakeAdapter()
        counters = dict(adapter.counters(), generation=1)
        health = cal.Health()
        reads = iter([6, OSError(5, 'EIO')] * 10)

        def carrier():
            value = next(reads)
            if isinstance(value, Exception):
                raise value
            return value
        with mock.patch.object(adapter, 'carrier_changes', create=True, side_effect=carrier):
            for now in range(0, 200, 10):
                rx = dict(counters, rx_bytes=counters['rx_bytes'] + now * 100_000_000)
                with mock.patch.object(adapter, 'counters', return_value=rx):
                    health.sample(adapter, now)
        self.assertEqual(health.state['state'], 'healthy')

    def test_old_verified_result_does_not_certify_idle_or_changed_adapter(self):
        adapter = FakeAdapter()
        before = dict(adapter.counters(), generation=1)
        after = dict(before, rx_bytes=3_525_000_000)
        health = cal.Health()
        health.verified(adapter, {'before': before, 'after': after, 'ended': 30,
                                  'evidence': evidence()})
        with mock.patch.object(adapter, 'counters', return_value=after):
            health.sample(adapter, 91)
        self.assertEqual(health.state['state'], 'insufficient_traffic')
        adapter.identity = {'backend': 'other'}
        with mock.patch.object(adapter, 'counters', return_value=after):
            health.sample(adapter, 92)
        self.assertEqual(health.state['state'], 'unknown')
    def test_new_errors_remove_green_status_before_window_finishes(self):
        adapter = FakeAdapter()
        health = cal.Health()
        before = adapter.counters()
        after = dict(before, rx_bytes=cal.MIN_HEALTH_BYTES)
        corrupted = dict(after, **{'crc:rx_crc': 1})
        with mock.patch.object(adapter, 'counters', side_effect=[before, before, after, corrupted]):
            health.sample(adapter, 0)
            health.sample(adapter, cal.HEALTH_SETTLE_SECONDS)
            health.sample(adapter, 65)
            self.assertEqual(health.state['state'], 'healthy')
            health.sample(adapter, 70)
        self.assertEqual(health.state['state'], 'corruption')

    def test_lifetime_errors_do_not_poison_new_health_window(self):
        adapter = FakeAdapter()
        health = cal.Health()
        baseline = adapter.counters()
        baseline['crc:rx_crc'] = 500
        after = dict(baseline, rx_bytes=cal.MIN_HEALTH_BYTES)
        with mock.patch.object(adapter, 'counters', side_effect=[baseline, baseline, after]):
            health.sample(adapter, 0)
            health.sample(adapter, cal.HEALTH_SETTLE_SECONDS)
            health.sample(adapter, 65)
        self.assertEqual(health.state['state'], 'healthy')

    def test_link_training_crc_after_link_up_or_replug_is_not_corruption(self):
        adapter = FakeAdapter()
        health = cal.Health()
        clean = adapter.counters()
        noisy = dict(clean, **{'crc:rx_crc': 3})
        later = dict(clean, **{'crc:rx_crc': 4})
        worse = dict(clean, **{'crc:rx_crc': 5})
        # Background sampling is about every 5 s, so one sample can land mid-training
        # and the training CRC is only seen by the first sample after the window.
        with mock.patch.object(adapter, 'link_ready', side_effect=[False, True, True, True, True]), \
                mock.patch.object(adapter, 'counters', side_effect=[clean, clean, noisy, later]):
            health.sample(adapter, 0)
            health.sample(adapter, 10)
            health.sample(adapter, 14)
            health.sample(adapter, 19)
            self.assertEqual(health.state['state'], 'unknown')
            health.sample(adapter, 24)
        self.assertEqual(health.state['state'], 'corruption')

        # A re-plug between two samples shows only as a carrier change.
        health = cal.Health()
        adapter.carrier_changes = mock.Mock(side_effect=[4, 4, 6, 6, 6])
        with mock.patch.object(adapter, 'counters',
                               side_effect=[clean, clean, noisy, later, worse]):
            health.sample(adapter, 0)
            health.sample(adapter, 30)
            health.sample(adapter, 35)
            health.sample(adapter, 40)
            self.assertEqual(health.state['state'], 'unknown')
            health.sample(adapter, 45)
        self.assertEqual(health.state['state'], 'corruption')

    def test_crc_from_before_a_replug_is_not_recent_evidence(self):
        adapter = FakeAdapter()
        health = cal.Health()
        clean = adapter.counters()
        bad = dict(clean, **{'crc:rx_crc': 9})
        adapter.carrier_changes = mock.Mock(side_effect=[4, 4, 4, 6])
        with mock.patch.object(adapter, 'counters', side_effect=[clean, clean, bad, bad]):
            health.sample(adapter, 0)
            health.sample(adapter, 10)
            health.sample(adapter, 15)
            self.assertEqual(health.state['state'], 'corruption')
            health.sample(adapter, 20)
        self.assertEqual(health.state['state'], 'unknown')

    def test_no_traffic_and_reset_are_not_healthy(self):
        adapter = FakeAdapter()
        health = cal.Health()
        health.sample(adapter, 0)
        health.sample(adapter, cal.HEALTH_SETTLE_SECONDS)
        health.sample(adapter, 65)
        self.assertEqual(health.state['state'], 'insufficient_traffic')
        baseline = dict(adapter.counters(), **{'crc:rx_crc': 5})
        with mock.patch.object(adapter, 'counters', side_effect=[baseline, adapter.counters()]):
            health.reset()
            health.sample(adapter, 0)
            health.sample(adapter, 60)
        self.assertEqual(health.state['state'], 'unknown')


class StickyHealthTests(unittest.TestCase):
    """Once Good, health stays Good until a sample window shows CRC errors."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.store = cal.ProfileStore(self.temporary.name)
        self.adapter = FakeAdapter()
        self.adapter.carrier_changes = mock.Mock(return_value=4)
        self.values = dict(self.adapter.counters(), generation=1)
        self.adapter.counters = lambda: dict(self.values)
        self.now = 0

    def step(self, health, seconds, received=0, crc=0):
        self.now += seconds
        self.values['rx_bytes'] += received
        self.values['crc:rx_crc'] += crc
        health.sample(self.adapter, self.now)

    def good_health(self):
        health = cal.Health(self.store)
        self.step(health, 0)
        self.step(health, cal.HEALTH_SETTLE_SECONDS)
        self.step(health, 61, received=cal.MIN_HEALTH_BYTES)
        self.assertEqual(health.report()['state'], 'healthy')
        return health

    def test_before_any_healthy_window_quiet_traffic_reports_insufficient(self):
        health = cal.Health(self.store)
        self.step(health, 0)
        self.step(health, cal.HEALTH_SETTLE_SECONDS)
        self.step(health, 61)
        self.assertEqual(health.report()['state'], 'insufficient_traffic')

    def test_quiet_windows_keep_the_last_good_verdict_and_its_time(self):
        health = self.good_health()
        measured = health.report()['measured_at']
        for _ in range(5):
            self.step(health, 61, received=1024)
        self.assertEqual(health.state['state'], 'insufficient_traffic')
        self.assertEqual(health.report()['state'], 'healthy')
        self.assertEqual(health.report()['measured_at'], measured)
        self.assertNotIn('persisted_at', health.report())

    def test_crc_in_a_window_replaces_good_until_a_later_healthy_window(self):
        health = self.good_health()
        self.step(health, 61, crc=3)
        self.assertEqual(health.report()['state'], 'corruption')
        self.assertNotIn('retained', health.report())
        self.assertEqual(self.store.load(cal.HEALTH_RECORD)['state'], 'corruption')
        # Quiet windows and a replug after the CRC keep showing it, not "not enough traffic".
        self.step(health, 61)
        self.adapter.carrier_changes.return_value = 6
        self.step(health, 5)
        self.assertEqual(health.state['state'], 'unknown')
        self.assertEqual((health.report()['state'], health.report()['retained']), ('corruption', True))
        restarted = cal.Health(self.store)
        self.assertIsNone(restarted.good)
        self.assertEqual(restarted.report()['state'], 'corruption')
        self.step(health, cal.HEALTH_SETTLE_SECONDS)
        self.step(health, 61, received=cal.MIN_HEALTH_BYTES)
        self.assertEqual(health.report()['state'], 'healthy')
        self.assertEqual(cal.Health(self.store).report()['state'], 'healthy')

    def test_a_failed_save_after_crc_is_retried_and_never_revives_good(self):
        health = self.good_health()
        with mock.patch.object(self.store, 'replace', side_effect=OSError(errno.EROFS, 'read-only')), \
                mock.patch.object(self.store, 'remove', side_effect=OSError(errno.EROFS, 'read-only')):
            with self.assertLogs('ethernet-calibration', 'DEBUG') as logs:
                self.step(health, 61, crc=3)
                health.failed = (health.failed[0] - cal.HEALTH_RETRY_SECONDS, health.failed[1])
                self.step(health, 61)
                # Within the retry back-off nothing is attempted.
                self.step(health, 61)
        self.assertEqual([record.levelname for record in logs.records
                          if 'Cannot save' in record.getMessage()], ['ERROR', 'DEBUG'])
        self.assertTrue(health.unsaved)
        self.assertEqual(self.store.load(cal.HEALTH_RECORD)['state'], 'healthy')
        self.step(health, 61)
        self.assertTrue(health.unsaved)
        health.failed = (health.failed[0] - cal.HEALTH_RETRY_SECONDS, health.failed[1])
        self.step(health, 61)
        self.assertFalse(health.unsaved)
        self.assertEqual(cal.Health(self.store).report()['state'], 'corruption')
        # When only the delete works, a restart finds no verdict rather than the old Good.
        health = self.good_health()
        with mock.patch.object(self.store, 'replace', side_effect=OSError(errno.ENOSPC, 'full')):
            self.step(health, 61, crc=3)
        self.assertIsNone(cal.Health(self.store).verdict)

    def test_crc_seen_again_by_a_job_refreshes_the_error_time(self):
        health = self.good_health()
        self.step(health, 61, crc=3)
        with mock.patch.object(cal.time, 'time', return_value=cal.time.time() + 3 * 86400):
            health.invalidate()
            self.assertEqual(cal.Health(self.store).report()['measured_at'], int(cal.time.time()))

    def test_replug_timing_and_adapter_changes_keep_good(self):
        health = self.good_health()
        self.adapter.carrier_changes.return_value = 6
        self.step(health, 5, crc=4)
        self.assertEqual(health.report()['state'], 'healthy')
        self.values['generation'] = 2
        self.step(health, 5)
        self.assertEqual(health.report()['state'], 'healthy')
        self.adapter.identity = {'backend': cal.BACKEND, 'mac': 'other'}
        self.step(health, 5)
        self.assertEqual(health.report()['state'], 'healthy')

    def test_link_training_crc_after_link_up_keeps_good(self):
        health = self.good_health()
        with mock.patch.object(self.adapter, 'link_ready', return_value=False):
            self.step(health, 5)
        self.assertEqual(health.report(), {'state': 'link_down'})
        self.step(health, 5)
        self.step(health, 2, crc=5)
        self.step(health, cal.HEALTH_SETTLE_SECONDS)
        self.assertEqual(health.report()['state'], 'healthy')
        self.step(health, 61, received=1024)
        self.assertEqual(health.report()['state'], 'healthy')

    def test_good_survives_a_restart_and_corrupt_records_are_ignored(self):
        measured = self.good_health().report()
        restarted = cal.Health(self.store)
        self.assertEqual(restarted.state, {'state': 'unknown'})
        self.assertEqual(restarted.report(), measured)
        for content in (b'{', b'[]', b'{"state": "healthy", "crc_delta": 2, "measured_at": 5}',
                        b'{"state": "corruption", "crc_delta": 0, "measured_at": 5}',
                        b'{"state": "healthy", "crc_delta": 0, "measured_at": "5"}'):
            with self.subTest(content=content):
                self.store.replace_bytes(cal.HEALTH_RECORD, content)
                self.assertEqual(cal.Health(self.store).report(), {'state': 'unknown'})

    def test_streaming_refreshes_rewrite_flash_only_every_few_minutes(self):
        clock = [1000.0]
        monotonic = mock.patch.object(cal.time, 'monotonic', side_effect=lambda: clock[0])
        monotonic.start()
        self.addCleanup(monotonic.stop)
        with mock.patch.object(cal.time, 'time', return_value=100_000):
            health = self.good_health()
        with mock.patch.object(self.store, 'replace', wraps=self.store.replace) as replace:
            # Wall-clock steps (either way) do not force writes; monotonic time decides.
            for wall, elapsed in ((99_000, 60), (200_000, 120), (100_000, cal.HEALTH_PERSIST_SECONDS + 1)):
                clock[0] = 1000.0 + elapsed
                with mock.patch.object(cal.time, 'time', return_value=wall):
                    self.step(health, 61, received=cal.MIN_HEALTH_BYTES)
            self.assertEqual(replace.call_count, 1)
            self.assertEqual(cal.Health(self.store).report()['measured_at'], 100_000)
            # A restart counts the loaded record as fresh, so it does not rewrite at once.
            restarted = cal.Health(self.store)
            for _ in range(3):
                restarted.sample(self.adapter, self.now)
                self.step(restarted, cal.HEALTH_SETTLE_SECONDS)
                self.step(restarted, 61, received=cal.MIN_HEALTH_BYTES)
            self.assertEqual(replace.call_count, 1)
            # A change of verdict is written at once.
            self.step(restarted, 61, crc=1)
            self.assertEqual(replace.call_count, 2)

    def test_jobs_retract_good_only_for_crc_at_the_running_timing_on_a_settled_link(self):
        worker = service.Service(self.store)
        worker.health = self.good_health()
        self.assertEqual(worker.current_crc(types.SimpleNamespace(reference={'bps': 1})), False)
        self.assertTrue(worker.current_crc(types.SimpleNamespace(incumbent_crc=True)))
        self.assertTrue(worker.current_crc(types.SimpleNamespace(initial_crc=True)))
        job = mock.Mock(spec=['run', 'adapter', 'last_measurement', 'reference', 'on_current_crc'],
                        adapter=self.adapter, last_measurement=None,
                        reference=cal.CRCError('crc at current timing'), on_current_crc=None)
        job.run.side_effect = cal.Inconclusive('nothing better', reason='unverified')
        worker.run_job(job)
        self.assertIsNotNone(worker.health.good)
        job.on_current_crc = lambda started: worker.health.invalidate()
        worker.run_job(job)
        self.assertIsNone(worker.health.good)
        self.assertEqual(worker.health.report()['state'], 'corruption')
        self.assertEqual(self.store.load(cal.HEALTH_RECORD)['state'], 'corruption')

    def test_job_crc_hook_counts_again_after_the_job_saw_the_link_settle(self):
        worker = service.Service(self.store)
        worker.health.invalidate = mock.Mock()
        self.adapter.carrier_changes.return_value = 6
        hook = worker.current_crc_hook(self.adapter, True, 4)
        hook(None)
        worker.health.invalidate.assert_not_called()
        hook.rebase(6)
        hook(None)
        worker.health.invalidate.assert_called_once_with()

    def test_job_crc_retracts_good_only_once_the_link_has_settled(self):
        worker = service.Service(self.store)
        worker.thread = None
        started = []
        with mock.patch.object(service, 'adapters', return_value=[self.adapter]), \
                mock.patch.object(service.threading, 'Thread') as thread:
            thread.return_value.start.side_effect = lambda: started.append(worker.job)
            # settled at start; not yet settled; settled but a replug the samples have not seen
            for settle_until, carrier in ((None, 4), (cal.time.monotonic() + 60, 4), (None, 5)):
                worker.health = self.good_health()
                worker.health.settle_until = settle_until
                worker.health.carrier_changes = 4
                self.adapter.carrier_changes.return_value = carrier
                worker.job = worker.thread = None
                worker.request({'version': 1, 'action': 'start', 'backend': 'iperf3',
                                'address': '192.168.50.10', 'port': 5201})
                hook = started[-1].on_current_crc
                now = cal.time.monotonic()
                with self.subTest(settle_until=settle_until, carrier=carrier):
                    if settle_until is None and carrier == 4:
                        hook(None)
                        self.assertIsNone(worker.health.good)
                        continue
                    hook(now)
                    hook(None)
                    self.assertIsNotNone(worker.health.good)
                    # A measurement that began a full settle window after the start counts...
                    later = max(now + cal.HEALTH_SETTLE_SECONDS, settle_until or 0) + 1
                    self.adapter.carrier_changes.return_value = carrier + 1
                    hook(later)
                    self.assertIsNotNone(worker.health.good)
                    # ...unless the link went down since the job began.
                    self.adapter.carrier_changes.return_value = carrier
                    hook(later)
                    self.assertIsNone(worker.health.good)


class TrafficAdapter(FakeAdapter):
    """Counters move with every read, as if each test carried full traffic."""

    def __init__(self):
        super().__init__()
        self.moved = 0
        self.crc = 0

    def counters(self):
        self.moved += 8_000_000_000
        return {'rx_bytes': self.moved, 'tx_bytes': self.moved, 'rx_packets': 0,
                'crc:rx_crc': self.crc}


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class ShareAdapter(FakeAdapter):
    """Receive counters follow the fake clock; bad timings add CRC errors on every read."""

    def __init__(self, clock, good=range(20, 24), rate=117_000_000):
        super().__init__()
        self.clock, self.good, self.rate = clock, set(good), rate
        self.crc = 0
        self.generation = 0
        self.link_noise = 0
        self.set_at = 0

    def capabilities(self):
        return dict(super().capabilities(), generation=self.generation)

    def write(self, command):
        super().write(command)
        if command.startswith('set '):
            self.generation += 1
            self.crc = 0
            self.set_at = self.clock.now

    def counters(self):
        if self.index not in self.good:
            self.crc += 1
        elif self.clock.now < self.set_at + 1:
            self.crc += self.link_noise
        return {'rx_bytes': int(self.clock.now * self.rate), 'tx_bytes': 0, 'rx_packets': 0,
                'crc:rx_crc': self.crc, 'generation': self.generation}


class ShareJobTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.store = cal.ProfileStore(self.temporary.name)
        self.clock = Clock()
        self.adapter = ShareAdapter(self.clock)
        self.addCleanup(mock.patch.stopall)
        mock.patch.object(cal.time, 'monotonic', self.clock).start()
        mock.patch.object(cal, 'adapters', return_value=[self.adapter]).start()
        self.route = mock.patch.object(cal, 'run_command', return_value='192.168.50.10 dev eth0').start()
        self.updates = []
        self.reading_until = float('inf')
        self.heartbeat = 1
        self.stalled_until_verify = False
        self.stalled_until = 0

    def job(self, address=None):
        job = cal.ShareJob(self.adapter, self.store, address, self.updates.append)
        job.cancel = mock.Mock()
        job.cancel.is_set.return_value = False

        def wait(seconds):
            self.clock.now += seconds
            if self.clock.now < self.reading_until:
                # The add-on reports every poll; bytes only grow when the link carries them.
                grown = int(seconds * self.adapter.rate) if self.adapter.index in self.adapter.good else 0
                if self.stalled_until_verify and not any(
                        update.get('phase') == 'share_verifying' for update in self.updates):
                    grown = 0
                if self.clock.now < self.stalled_until:
                    grown = 0
                job.traffic(job.client_bytes + max(grown, self.heartbeat))
            return False

        job.cancel.wait.side_effect = wait
        return job

    def test_share_search_saves_receive_verified_profile(self):
        self.job().run()
        saved = self.store.load()
        self.assertEqual((saved['schema'], saved['kind'], saved['index'], saved['window']),
                         (5, cal.SHARE_KIND, 21, [20, 23]))
        self.assertEqual(cal.validate_profile(saved, self.adapter.identity), 21)
        self.assertEqual(self.adapter.index, 21)
        self.assertFalse(self.adapter.lease)
        self.assertEqual(self.updates[-1]['phase'], 'complete')
        self.assertTrue(self.updates[-1]['changed'])
        self.assertGreater(self.updates[-1]['receive_bps'], cal.MIN_SHARE_BPS)

    def test_share_baseline_crc_retracts_good_before_any_timing_change(self):
        job = self.job()
        seen = []
        job.on_current_crc = lambda started: seen.append(self.sets())
        job.run()
        self.assertEqual(seen, [[]])
        self.assertEqual(self.store.load()['index'], 21)

    def test_share_baseline_crc_is_timed_from_the_wait_for_the_share(self):
        job = self.job()
        started = []
        job.on_current_crc = started.append
        job.measure_started = 0.0
        begun = self.clock.now
        job.run()
        self.assertEqual(len(started), 1)
        self.assertGreaterEqual(started[0], begun)

    def test_share_baseline_reconnect_is_measured_again_not_searched(self):
        self.adapter.good = {29, 30}
        self.store.replace('active', profile(30))
        before = self.store.snapshot()
        carrier = [4]
        counters = self.adapter.counters
        job = self.job()

        def bounced():
            started = getattr(job, 'measure_started', None)
            if carrier[0] == 4 and started is not None and self.clock.now > started + 1:
                carrier[0] = 6
                self.adapter.crc += 5
            return counters()

        self.adapter.counters = bounced
        self.adapter.carrier_changes = lambda: carrier[0]
        job.on_current_crc = mock.Mock()
        job.run()
        self.assertEqual(self.adapter.commands, [])
        self.assertEqual(self.store.snapshot(), before)
        self.assertEqual({key: self.updates[-1][key] for key in ('phase', 'changed', 'kept')},
                         {'phase': 'complete', 'changed': False, 'kept': True})
        job.on_current_crc.assert_not_called()

    def test_share_clean_baseline_with_a_reconnect_ignores_crc_from_the_old_link(self):
        self.adapter.good = {29, 30}
        self.store.replace('active', profile(30))
        before = self.store.snapshot()
        carrier = [4]
        counters = self.adapter.counters
        job = self.job()
        job.recent_crc = True

        def bounced():
            started = getattr(job, 'measure_started', None)
            if carrier[0] == 4 and started is not None and self.clock.now > started + 1:
                carrier[0] = 6
            return counters()

        self.adapter.counters = bounced
        self.adapter.carrier_changes = lambda: carrier[0]
        job.run()
        self.assertEqual(self.adapter.commands, [])
        self.assertEqual(self.store.snapshot(), before)
        self.assertEqual({key: self.updates[-1][key] for key in ('phase', 'changed', 'kept')},
                         {'phase': 'complete', 'changed': False, 'kept': True})

    def test_share_with_a_clean_running_timing_does_not_retract_good(self):
        self.adapter.good = {29, 30}
        self.store.replace('active', profile(30))
        job = self.job()
        job.on_current_crc = mock.Mock()
        job.run()
        job.on_current_crc.assert_not_called()

    def sets(self):
        return [int(command.split()[1]) for command in self.adapter.commands
                if command.startswith('set ')]

    def test_clean_saved_timing_seeds_window_and_both_edges_are_confirmed(self):
        self.adapter.good = {29, 30}
        self.store.replace('active', profile(30))
        self.store.replace('previous', profile(26))
        before = self.store.snapshot()
        self.adapter.write('set 7')
        self.adapter.commands.clear()
        self.job().run()
        self.assertEqual(self.sets(), [30, 31, 29, 28, 30, 30])
        self.assertEqual(self.store.snapshot(), before)
        self.assertEqual(self.adapter.index, 30)
        self.assertFalse(self.adapter.lease)
        self.assertEqual(self.updates[-1]['window'], [29, 30])
        # The files are untouched, but the running timing moved from 7 back to 30.
        self.assertTrue(self.updates[-1]['changed'])

    def test_clean_current_timing_is_kept_without_search_or_save(self):
        self.adapter.good = {29, 30}
        self.store.replace('active', {'schema': 3, 'kind': 'manual_unverified',
                                      'identity': self.adapter.identity, 'index': 30,
                                      'manually_set_at': 1_700_000_000})
        self.store.replace('previous', profile(26))
        before = self.store.snapshot()
        job = self.job()
        job.run()
        self.assertEqual(self.adapter.commands, [])
        self.assertEqual(self.store.snapshot(), before)
        self.assertEqual((self.adapter.index, self.adapter.lease), (30, False))
        self.assertEqual({key: self.updates[-1][key] for key in ('phase', 'index', 'changed', 'kept')},
                         {'phase': 'complete', 'index': 30, 'changed': False, 'kept': True})
        self.assertGreater(self.updates[-1]['receive_bps'], cal.MIN_SHARE_BPS)
        self.assertIsNotNone(job.last_measurement)

    def test_slow_chosen_timing_is_a_candidate_failure_when_the_share_was_fast(self):
        self.adapter.rate = 1_000_000
        self.adapter.good = set(range(32))
        for fastest, error in ((cal.MIN_SHARE_BPS * 2, cal.CandidateError), (0, cal.Inconclusive)):
            with self.subTest(fastest=fastest):
                job = self.job()
                job.traffic(0)
                job.fastest = fastest
                with self.assertRaises(error) as raised:
                    job.measure_share(30, leased=False)
                self.assertNotIsInstance(raised.exception, cal.CRCError)
                self.assertIn(raised.exception.reason, ('slow', 'too_slow'))
                self.assertNotIn('cable', str(raised.exception))

    def test_search_from_broken_timing_stops_at_first_bounded_window(self):
        self.adapter.good = {30, 31, 3, 4, 5, 6, 7}
        self.adapter.write('set 0')
        self.adapter.commands.clear()
        self.job().run()
        scanning = [update['candidate'] for update in self.updates
                    if update.get('phase') == 'share_scanning' and update.get('activity') == 'applying']
        self.assertEqual(scanning, [0, 31, 30, 29])
        saved = self.store.load()
        self.assertEqual((saved['index'], saved['window']), (30, [30, 31]))
        self.assertTrue(self.updates[-1]['changed'])

    def test_share_search_can_select_upper_window(self):
        self.adapter.max_index = 63
        self.adapter.good = {38, 39, 40}
        self.job().run()
        self.assertIn(63, self.sets())
        self.assertEqual(self.store.load()['window'], [38, 40])
        self.assertEqual(self.store.load()['index'], 39)

    def test_bank_edge_bounds_a_window_without_screening_the_other_bank(self):
        self.adapter.good = {16, 17, 18, 15, 14}
        self.job().run()
        self.assertEqual(self.sets()[:-1], [30, 31] + list(range(29, 15, -1)))
        self.assertEqual(self.store.load()['window'], [16, 18])

    def test_isolated_clean_timing_is_skipped_unless_nothing_better_exists(self):
        self.adapter.good = {25, 11, 10}
        self.job().run()
        self.assertEqual(self.store.load()['window'], [10, 11])
        self.assertEqual(min(self.sets()), 9)
        self.adapter.good = {25}
        self.adapter.write('set 30')
        self.store = cal.ProfileStore(tempfile.mkdtemp(dir=self.temporary.name))
        self.adapter.commands.clear()
        self.job().run()
        self.assertEqual(sorted(set(self.sets())), list(range(32)))
        saved = self.store.load()
        self.assertEqual((saved['index'], saved['window']), (25, [25, 25]))
        self.assertEqual(len(saved['verification']['rounds']), 2)

    def test_untested_gaps_never_join_clean_runs(self):
        tested = {31: True, 29: True, 28: True, 27: False, 30: None}
        tested.pop(30)
        self.assertEqual(list(cal.ShareJob.runs(tested)), [(16, [28, 29]), (16, [31])])
        self.assertIsNone(cal.ShareJob.bounded(tested, 30))
        tested[30] = False
        self.assertEqual(cal.ShareJob.bounded(tested, 30), [28, 29])

    def test_full_sweep_at_hardware_recovery_times_fits_the_time_limit(self):
        def ready(cancel, poll=None, require_address=False):
            if not self.adapter.lease:
                return
            good = self.adapter.index in self.adapter.good
            # Measured on hardware: bad timings ~27 s (link/DHCP never recovers), good ~14 s.
            end = self.clock.now + (12 if good else 27)
            while self.clock.now < end:
                cancel.wait(0.2)
                if poll is not None:
                    poll()
            if not good:
                raise cal.CandidateError('Gigabit link/address did not recover')

        self.adapter.good = {1, 2}
        started = self.clock.now
        with mock.patch.object(self.adapter, 'wait_ready', side_effect=ready):
            self.job().run()
        self.assertEqual(self.store.load()['window'], [1, 2])
        self.assertGreater(self.clock.now - started, 14 * 60)
        self.assertLess(self.clock.now - started, cal.SHARE_MAX_JOB_SECONDS)

    def test_no_clean_timing_restores_original_without_saving(self):
        self.adapter.good = set()
        with self.assertRaises(cal.CRCError) as raised:
            self.job().run()
        self.assertEqual(raised.exception.reason, 'no_timing')
        self.assertEqual(self.adapter.index, 30)
        self.assertEqual(self.adapter.commands[-1], 'restore')
        self.assertIsNone(self.store.load())

    def test_timings_without_a_usable_link_are_not_blamed_on_the_cable(self):
        def ready(cancel, poll=None, require_address=False):
            if self.adapter.lease and self.adapter.index != 5:
                raise cal.CandidateError('Ethernet was not ready within 20 seconds: Ethernet '
                                         'has no IPv4 address yet', reason='link')

        self.adapter.good = set()
        with mock.patch.object(self.adapter, 'wait_ready', side_effect=ready), \
                self.assertRaises(cal.Inconclusive) as raised:
            self.job().run()
        self.assertEqual(raised.exception.reason, 'no_clean')
        self.assertNotIn('cable', str(raised.exception))
        self.assertEqual(self.adapter.index, 30)
        self.assertIsNone(self.store.load())

    def test_broken_current_timing_with_no_bytes_yet_still_searches(self):
        self.heartbeat = 0
        self.adapter.write('set 7')
        self.adapter.commands.clear()
        self.job().run()
        self.assertEqual(self.store.load()['index'], 21)
        self.assertTrue(self.updates[-1]['changed'])

    def test_link_training_crc_noise_does_not_reject_good_timings(self):
        self.adapter.link_noise = 3
        self.job().run()
        self.assertEqual(self.store.load()['index'], 21)
        self.assertTrue(self.updates[-1]['changed'])

    def test_link_training_crc_before_the_baseline_keeps_a_good_current_timing(self):
        self.adapter.write('set 21')
        self.adapter.commands.clear()
        self.adapter.link_noise = 3
        self.adapter.set_at = self.clock.now
        self.job().run()
        self.assertEqual(self.adapter.commands, [])
        self.assertIsNone(self.store.load())
        self.assertEqual({key: self.updates[-1][key] for key in ('phase', 'changed', 'kept')},
                         {'phase': 'complete', 'changed': False, 'kept': True})

    def test_lost_echoes_without_crc_are_not_blamed_on_the_cable(self):
        self.adapter.good = set(range(30))
        mock.patch.object(cal, 'icmp_burst', side_effect=lambda *_: 1).start()
        with self.assertRaises(cal.Inconclusive) as raised:
            self.job('192.168.50.10').run()
        self.assertEqual(raised.exception.reason, 'no_clean')
        self.assertNotIn('cable', str(raised.exception))
        self.assertEqual((self.adapter.index, self.adapter.lease), (30, False))
        self.assertIsNone(self.store.load())

    def test_echoes_screen_timings_while_backed_off_share_reads_are_stalled(self):
        self.stalled_until_verify = True
        self.adapter.write('set 7')
        self.adapter.commands.clear()
        echo = mock.patch.object(cal, 'icmp_burst', side_effect=lambda *_: 100).start()
        self.job('192.168.50.10').run()
        saved = self.store.load()
        self.assertEqual((saved['index'], saved['window']), (21, [20, 23]))
        self.assertTrue(echo.called)
        self.assertTrue(self.updates[-1]['changed'])

    def test_reader_stopping_restores_and_reports_no_traffic(self):
        self.reading_until = self.clock.now + 8
        with self.assertRaises(cal.Inconclusive) as raised:
            self.job().run()
        self.assertEqual(raised.exception.reason, 'no_traffic')
        self.assertEqual(self.adapter.index, 30)
        self.assertFalse(self.adapter.lease)
        self.assertIsNone(self.store.load())

    def test_share_on_another_interface_changes_nothing(self):
        self.route.return_value = '192.168.50.10 dev eth1'
        with self.assertRaises(cal.CalibrationError) as raised:
            self.job('192.168.50.10').run()
        self.assertEqual(raised.exception.reason, 'not_onboard')
        self.assertEqual(self.adapter.commands, [])

    def test_slow_share_is_inconclusive_not_saved(self):
        self.adapter.rate = 10_000_000
        with self.assertRaises(cal.Inconclusive) as raised:
            self.job().run()
        self.assertEqual(raised.exception.reason, 'too_slow')
        self.assertEqual(self.adapter.index, 30)
        self.assertIsNone(self.store.load())

    def test_slow_clean_current_timing_is_not_blamed_on_the_cable(self):
        self.adapter.rate = 10_000_000
        self.adapter.good = {30}
        with self.assertRaises(cal.Inconclusive) as raised:
            self.job().run()
        self.assertEqual(raised.exception.reason, 'too_slow')
        self.assertEqual(raised.exception.speed, ('share', 80_000_000, 200_000_000))
        self.assertNotIn('cable', str(raised.exception))
        self.assertEqual((self.adapter.index, self.adapter.lease), (30, False))
        self.assertIsNone(self.store.load())

    def test_timing_change_during_share_baseline_is_not_kept(self):
        self.adapter.good = {29, 30}
        job = self.job()
        measure = job.measure_share

        def changed(index, leased=True):
            result = measure(index, leased)
            self.adapter.generation += 1
            return result

        with mock.patch.object(job, 'measure_share', side_effect=changed):
            with self.assertRaisesRegex(cal.CalibrationError, 'timing changed'):
                job.run()
        self.assertIsNone(self.store.load())

    def test_slow_share_start_on_a_healthy_nic_keeps_the_timing_and_profile(self):
        # A NAS spinning up its disks: heartbeats but no data for the first 20 seconds.
        self.adapter.good = set(range(32))
        self.stalled_until = self.clock.now + 20
        self.store.replace('active', profile(30))
        before = self.store.snapshot()
        self.job().run()
        self.assertEqual(self.adapter.commands, [])
        self.assertEqual(self.store.snapshot(), before)
        self.assertTrue(self.updates[-1]['kept'])

    def test_stalled_or_slow_share_without_errors_never_starts_a_search(self):
        self.adapter.good = set(range(32))
        for name, setup, reason in (
                ('stalled', lambda: setattr(self, 'stalled_until', float('inf')), 'no_traffic'),
                ('slow', lambda: (setattr(self, 'stalled_until', 0),
                                  setattr(self.adapter, 'rate', 10_000_000)), 'too_slow')):
            with self.subTest(name):
                setup()
                with self.assertRaises(cal.Inconclusive) as raised:
                    self.job().run()
                self.assertEqual(raised.exception.reason, reason)
                self.assertNotIn('cable', str(raised.exception))
                self.assertEqual(self.adapter.commands, [])
                self.assertIsNone(self.store.load())

    def test_share_that_stops_delivering_during_search_is_not_blamed_on_the_cable(self):
        # No ping, CRC at the current timing, and the share then delivers nothing while
        # the add-on keeps reporting the same byte count.
        self.stalled_until_verify = True
        self.heartbeat = 0
        with self.assertRaises(cal.Inconclusive) as raised:
            self.job().run()
        self.assertNotIn('cable', str(raised.exception))
        self.assertEqual((self.adapter.index, self.adapter.lease), (30, False))
        self.assertIsNone(self.store.load())

    def test_slow_verifications_after_clean_screens_are_not_blamed_on_the_cable(self):
        job = self.job()
        with mock.patch.object(job, 'verify', side_effect=cal.CandidateError(
                'Only 50 Mbit/s at this setting', reason='slow', bps=50_000_000)):
            with self.assertRaises(cal.Inconclusive) as raised:
                job.run()
        self.assertEqual(raised.exception.reason, 'slow_timings')
        self.assertEqual(raised.exception.speed, ('share', 50_000_000, 200_000_000))
        self.assertNotIn('cable', str(raised.exception))
        self.assertEqual((self.adapter.index, self.adapter.lease), (30, False))
        self.assertIsNone(self.store.load())

    def test_recent_crc_searches_when_the_share_baseline_is_slow(self):
        job = self.job()
        job.recent_crc = True
        real = job.measure_share

        def measure(index, leased=True):
            if not leased:
                raise cal.Inconclusive('The share is too slow to test Ethernet; nothing was changed',
                                       reason='too_slow')
            return real(index, leased)

        with mock.patch.object(job, 'measure_share', side_effect=measure):
            job.run()
        self.assertEqual(self.store.load()['index'], 21)
        self.assertEqual(self.updates[-1]['phase'], 'complete')

    def test_recent_crc_searches_even_when_the_share_baseline_is_clean(self):
        self.adapter.good = {20, 21, 22, 23, 30}
        job = self.job()
        job.recent_crc = True
        job.run()
        self.assertIn('begin', self.adapter.commands)
        self.assertEqual(self.updates[-1]['phase'], 'complete')
        self.assertNotIn('kept', self.updates[-1])

    def test_share_profile_validator_rejects_weak_evidence(self):
        self.job().run()
        saved = self.store.load()
        for change in (lambda item: item['verification']['rounds'][0].update(crc_delta=1),
                       lambda item: item['verification']['rounds'][0].update(seconds=5),
                       lambda item: item['verification']['rounds'][0].update(client_bytes=1),
                       lambda item: item.update(window=[20, 21]),
                       lambda item: item.update(window=[14, 21])):
            broken = json.loads(json.dumps(saved))
            change(broken)
            with self.subTest(broken=broken), self.assertRaises(cal.CalibrationError):
                cal.validate_profile(broken, self.adapter.identity)

    def test_repeated_share_fix_keeps_verified_lan_history(self):
        self.job().run()
        lan = profile(29)
        self.store.replace('previous', lan)
        self.job().run()
        self.assertEqual(self.store.load()['kind'], cal.SHARE_KIND)
        self.assertEqual(self.store.load('previous'), lan)

    def test_service_routes_traffic_and_share_start(self):
        worker = service.Service(self.store)
        with mock.patch.object(service, 'adapters', return_value=[self.adapter]):
            with self.assertRaises(cal.CalibrationError):
                worker.request({'version': 1, 'action': 'traffic', 'bytes': 1})
            for extra in ({'port': 445}, {'public': True}, {'address': '127.0.0.1'},
                          {'address': 'nas; reboot'}, {'address': 7}):
                with self.subTest(extra=extra), self.assertRaises(cal.CalibrationError):
                    worker.request(dict({'version': 1, 'action': 'start', 'backend': 'share'}, **extra))
            with mock.patch.object(service.threading, 'Thread') as thread:
                thread.return_value.is_alive.return_value = False
                worker.health.identity = self.adapter.identity
                generation = self.adapter.capabilities()['generation']
                fresh = {'state': 'corruption', 'crc_delta': 3, 'generation': generation,
                         'measured_at': int(time.time())}
                mock.patch.object(self.adapter, 'carrier_changes', create=True,
                                  return_value=4).start()
                for state, carrier, expected in (
                        (fresh, 4, True),
                        (dict(fresh, generation=generation + 1), 4, False),
                        (dict(fresh, measured_at=int(time.time()) - 600), 4, False),
                        ({'state': 'corruption', 'crc_delta': 3}, 4, False),
                        # Replugged after the last health sample: its CRC is stale.
                        (fresh, 3, False)):
                    with self.subTest(state=state, carrier=carrier):
                        worker.health.identity = self.adapter.identity
                        worker.health.state = state
                        worker.health.carrier_changes = carrier
                        worker.request({'version': 1, 'action': 'start', 'backend': 'share'})
                        self.assertIs(worker.job.recent_crc, expected)
                worker.request({'version': 1, 'action': 'start', 'backend': 'share'})
                self.assertFalse(worker.job.recent_crc)
            with mock.patch.object(service.threading, 'Thread') as thread:
                thread.return_value.is_alive.return_value = True
                worker.request({'version': 1, 'action': 'start', 'backend': 'share',
                                'address': '192.168.50.10'})
                self.assertIsInstance(worker.job, cal.ShareJob)
                self.assertEqual(worker.request({'version': 1, 'action': 'traffic', 'bytes': 5})['accepted'], True)
                self.assertEqual(worker.job.client_bytes, 5)
                with self.assertRaises(cal.CalibrationError):
                    worker.request({'version': 1, 'action': 'traffic', 'bytes': 4})

    def test_service_reports_reason_and_saved_share_status(self):
        worker = service.Service(self.store)
        failing = mock.Mock()
        failing.run.side_effect = cal.Inconclusive('slow', reason='too_slow',
                                                  speed=('probe', 700_000_000, 800_000_000))
        worker.run_job(failing)
        self.assertEqual((worker.result['speed_check'], worker.result['measured_bps'],
                          worker.result['required_bps']), ('probe', 700_000_000, 800_000_000))
        self.assertEqual((worker.result['phase'], worker.result['reason']), ('inconclusive', 'too_slow'))
        self.job().run()
        with mock.patch.object(service, 'adapters', return_value=[self.adapter]), \
                mock.patch.object(worker, 'sample_health'):
            status = worker.status()
        self.assertEqual(status['last_verification']['kind'], cal.SHARE_KIND)
        self.assertEqual(status['profile']['kind'], cal.SHARE_KIND)
        self.assertEqual(status['profile']['state'], 'applied')


if __name__ == '__main__':
    unittest.main()
