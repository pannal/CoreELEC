# SPDX-License-Identifier: GPL-2.0-or-later

from pathlib import Path
import json
import sys
import tempfile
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
        for index in (-1, 32, True):
            with self.assertRaises(cal.CalibrationError):
                cal.validate_profile(profile(index), saved['identity'])


class TransactionTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.store = cal.ProfileStore(self.temporary.name)
        self.adapter = FakeAdapter()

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
        mock.patch.object(cal, 'adapters', return_value=[self.adapter]).start()
        mock.patch.object(cal, 'run_command', return_value='192.168.50.10 dev eth0').start()
        mock.patch.object(cal.Job, 'reachable').start()
        return job

    def test_unreachable_lan_server_fails_before_any_timing_change(self):
        job = cal.Job(self.adapter, self.store, '192.168.50.10', 5201, False, mock.Mock())
        with mock.patch.object(cal, 'adapters', return_value=[self.adapter]), \
                mock.patch.object(cal, 'run_command', return_value='192.168.50.10 dev eth0'), \
                mock.patch.object(cal.socket, 'socket') as factory:
            factory.return_value.__enter__.return_value.connect.side_effect = ConnectionRefusedError()
            with self.assertRaises(cal.Inconclusive) as raised:
                job.run()
        self.assertEqual(raised.exception.reason, 'unreachable')
        self.assertEqual(self.adapter.commands, [])

    def test_no_window_rolls_back_without_saving(self):
        job = self.job()
        with mock.patch.object(job, 'test', side_effect=cal.CandidateError('CRC')):
            with self.assertRaises(cal.CalibrationError):
                job.run()
        self.assertEqual(self.adapter.index, 30)
        self.assertFalse(self.adapter.lease)
        self.assertIsNone(self.store.load())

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
        for active, changed in ((profile(21), False), (public_profile(21), True)):
            with self.subTest(kind=active.get('kind', 'lan')):
                self.store.replace('active', active)
                self.store.replace('previous', profile(25))
                self.adapter = FakeAdapter()
                job = self.job()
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
                self.assertEqual(verification, [False, True, False, True])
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
                    raise cal.CandidateError('CRC in second receive round')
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
            with self.assertRaises(cal.CalibrationError):
                job.run()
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
        with self.assertRaisesRegex(cal.CalibrationError, 'time limits'):
            job.check_budget(120, 4)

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
                mock.patch.object(self.adapter, 'counters', side_effect=[before, corrupt]):
            worker.status()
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
        settle = mock.patch.object(cal, 'LINK_SETTLE_SECONDS', 0)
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
        return {'state': state, 'bytes': payload, 'seconds': seconds,
                'rate_bps': cal.PUBLIC_RATE, 'crc_delta': int(state == 'corruption')}

    def run_job(self):
        with mock.patch.object(self.job, 'prepare'), \
                mock.patch.object(self.job, 'measure', side_effect=self.measurement), \
                mock.patch.object(cal, 'adapters', return_value=[self.adapter]):
            self.worker.run_job(self.job)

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
        for index in (0,31):
            self.assertEqual(cal.validate_profile(self.manual(index),self.adapter.identity),index)
        for change in ({'index':True},{'index':32},{'kind':'lan_gigabit'},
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
        with mock.patch.object(adapter, 'counters', side_effect=[before, after, corrupted]):
            health.sample(adapter, 0)
            health.sample(adapter, 60)
            self.assertEqual(health.state['state'], 'healthy')
            health.sample(adapter, 65)
        self.assertEqual(health.state['state'], 'corruption')

    def test_lifetime_errors_do_not_poison_new_health_window(self):
        adapter = FakeAdapter()
        health = cal.Health()
        baseline = adapter.counters()
        baseline['crc:rx_crc'] = 500
        after = dict(baseline, rx_bytes=cal.MIN_HEALTH_BYTES)
        with mock.patch.object(adapter, 'counters', side_effect=[baseline, after]):
            health.sample(adapter, 0)
            health.sample(adapter, 60)
        self.assertEqual(health.state['state'], 'healthy')

    def test_no_traffic_and_reset_are_not_healthy(self):
        adapter = FakeAdapter()
        health = cal.Health()
        health.sample(adapter, 0)
        health.sample(adapter, 60)
        self.assertEqual(health.state['state'], 'insufficient_traffic')
        baseline = dict(adapter.counters(), **{'crc:rx_crc': 5})
        with mock.patch.object(adapter, 'counters', side_effect=[baseline, adapter.counters()]):
            health.reset()
            health.sample(adapter, 0)
            health.sample(adapter, 60)
        self.assertEqual(health.state['state'], 'unknown')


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
        self.assertFalse(self.updates[-1]['changed'])

    def test_share_result_upgrades_manual_profile_at_the_same_timing(self):
        self.adapter.good = {29, 30}
        self.store.replace('active', {'schema': 3, 'kind': 'manual_unverified',
                                      'identity': self.adapter.identity, 'index': 30,
                                      'manually_set_at': 1_700_000_000})
        self.store.replace('previous', profile(26))
        previous = slot_bytes(self.store)['previous']
        self.job().run()
        self.assertEqual(self.store.load()['kind'], cal.SHARE_KIND)
        self.assertEqual(slot_bytes(self.store)['previous'], previous)
        self.assertTrue(self.updates[-1]['changed'])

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
        failing.run.side_effect = cal.Inconclusive('slow', reason='too_slow')
        worker.run_job(failing)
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
