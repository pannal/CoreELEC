#!/usr/bin/env python3
"""Exercise the CE NSS package through host glibc with loopback-only DNS servers."""
import ctypes
import os
from pathlib import Path
import shutil
import socket
import socketserver
import struct
import threading
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = ROOT / 'packages/network/nss-plexdirect'


CONFIG = Path('dns-exceptions.conf')


class DNSHandler(socketserver.BaseRequestHandler):
    def handle(self):
        query, sock = self.request
        end = query.index(b'\0', 12) + 1
        question = query[12:end + 4]
        qtype = struct.unpack_from('!H', query, end)[0]
        self.server.queries.append((question, qtype))
        answers = []
        flags = 0x8180
        owner = b'\xc0\x0c'
        if question.startswith((b'\x04fail', b'\x09localhost')):
            flags |= 2  # SERVFAIL
        elif question.startswith(b'\x07missing'):
            flags |= 3  # NXDOMAIN
        elif not question.startswith(b'\x05empty'):
            if question.startswith(b'\x05alias'):
                target = b'\x06target\x04test\0'
                answers.append(owner + struct.pack('!HHIH', 5, 1, 60, len(target)) + target)
                owner = target
            if question.startswith(b'\x05other'):
                owner = b'\x05wrong\x04test\0'
            ips = [self.server.answer] if qtype == 1 else ['fd00::42']
            if qtype == 1 and question.startswith(b'\x05multi'):
                ips.append('192.168.1.43')
            for ip in ips:
                data = socket.inet_pton(socket.AF_INET if qtype == 1 else socket.AF_INET6, ip)
                answers.append(owner + struct.pack('!HHIH', qtype, 1, 60, len(data)) + data)
        header = query[:2] + struct.pack('!HHHHH', flags, 1, len(answers), 0, 0)
        sock.sendto(header + question + b''.join(answers), self.client_address)


class PlexDirectTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if 'TEST_DNS_PORT' not in os.environ:
            raise unittest.SkipTest('Run this script directly to build the test module')
        # Process-local NSS order. Put files last so localhost also checks fallthrough.
        configure = getattr(ctypes.CDLL(None), '__nss_configure_lookup')
        if configure(b'hosts', b'plexdirect [NOTFOUND=return TRYAGAIN=return] files') != 0:
            raise RuntimeError('Cannot configure test NSS lookup')

    def setUp(self):
        self.addCleanup(CONFIG.unlink, missing_ok=True)

    def test_embedded_addresses(self):
        for name, address, family in (
            ('192-168-1-7.abc123.plex.direct', '192.168.1.7', socket.AF_INET),
            ('203-0-113-42.ABC-123.PLEX.DIRECT.', '203.0.113.42', socket.AF_INET),
            ('fd00--1.abc.plex.direct', 'fd00::1', socket.AF_INET6),
            ('2001-db8-0-0-0-0-0-2.abc.plex.direct', '2001:db8::2', socket.AF_INET6),
        ):
            with self.subTest(name=name):
                for af in (socket.AF_UNSPEC, family):
                    result = socket.getaddrinfo(name, 32400, af, socket.SOCK_STREAM, 0, socket.AI_CANONNAME)
                    self.assertEqual(len(result), 1)
                    self.assertEqual(result[0][0], family)
                    self.assertEqual(result[0][3], name)
                    self.assertEqual(result[0][4][:2], (address, 32400))
                other = socket.AF_INET6 if family == socket.AF_INET else socket.AF_INET
                with self.assertRaises(socket.gaierror):
                    socket.getaddrinfo(name, 32400, other)
        self.assertEqual(socket.gethostbyname('10-0-0-5.abc.plex.direct'), '10.0.0.5')

    def test_fallthrough(self):
        self.assertTrue(socket.getaddrinfo('localhost', None))
        for name in ('plex.direct', 'relay.plex.direct', '10-0-0-1.plex.direct',
                     '10-0-0-1..plex.direct', '10-0-0-1.a.b.plex.direct',
                     '10-0-0-1.a.plex.direct.invalid', '10-0-0-1.a.notplex.direct',
                     '999-0-0-1.a.plex.direct', 'fd00---1.a.plex.direct',
                     '10-0-0-1.' + 'a' * 64 + '.plex.direct'):
            with self.subTest(name=name), self.assertRaises(socket.gaierror):
                # Pass bytes so even invalid DNS labels reach glibc before IDNA validation.
                socket.getaddrinfo(name.encode("ascii"), 32400)

    def server(self, ip='127.0.0.1', answer='192.168.1.42'):
        class Server(socketserver.UDPServer):
            address_family = socket.AF_INET6 if ':' in ip else socket.AF_INET

        server = Server((ip, int(os.environ['TEST_DNS_PORT'])), DNSHandler)
        server.queries = []
        server.answer = answer
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(server.shutdown)
        return server

    def test_domain_rules(self):
        primary = self.server()
        self.server('127.0.0.2', '10.1.2.3')
        CONFIG.write_text('# ignored\n  ExAmPlE.TEST.  127.0.0.1 # default\r\n'
                          'private.example.test 127.0.0.2\nexample.test 127.0.0.2\n'
                          'bad.test 127.0.0.1 extra\n*.test 127.0.0.1\n'
                          'bad.test invalid\n' + 'x' * 511 + 'bad.test 127.0.0.1\n'
                          'direct 127.0.0.1\nplex.direct 127.0.0.1\n')
        self.assertEqual(socket.gethostbyname('example.test'), '192.168.1.42')
        self.assertEqual(socket.gethostbyname('a.Example.test.'), '192.168.1.42')
        self.assertEqual(socket.gethostbyname('a.private.example.test'), '10.1.2.3')
        self.assertEqual(socket.gethostbyname('10-0-0-5.abc.plex.direct'), '10.0.0.5')
        for name in ('notexample.test', 'example.test.invalid', 'bad.test', 'relay.plex.direct'):
            with self.subTest(name=name), self.assertRaises(socket.gaierror):
                socket.gethostbyname(name)
        self.assertEqual(len(primary.queries), 2)
        CONFIG.write_text('example.test 127.0.0.2')
        self.assertEqual(socket.gethostbyname('example.test'), '10.1.2.3')
        CONFIG.unlink()
        with self.assertRaises(socket.gaierror):
            socket.gethostbyname('example.test')

    def test_dns_answers(self):
        self.server()
        CONFIG.write_text('example.test 127.0.0.1\n')
        self.assertEqual(socket.gethostbyname('alias.example.test'), '192.168.1.42')
        for family, expected in ((socket.AF_INET, {'192.168.1.42', '192.168.1.43'}),
                                 (socket.AF_INET6, {'fd00::42'})):
            result = socket.getaddrinfo('multi.example.test', 443, family, socket.SOCK_STREAM)
            self.assertEqual({row[4][0] for row in result}, expected)
        for label in ('missing', 'empty', 'fail', 'other'):
            with self.subTest(label=label), self.assertRaises(socket.gaierror):
                socket.getaddrinfo(label + '.example.test', 443)

    def test_no_fallback_on_resolver_failure(self):
        # The files backend would answer localhost if NSS continued after failure.
        self.server()
        CONFIG.write_text('localhost 127.0.0.1\n')
        with self.assertRaises(socket.gaierror):
            socket.gethostbyname('localhost')

    def test_ipv6_server(self):
        if not socket.has_ipv6:
            self.skipTest('No IPv6 support')
        self.server('::1')
        CONFIG.write_text('example.test ::1\n')
        self.assertEqual(socket.gethostbyname('example.test'), '192.168.1.42')


if __name__ == '__main__':
    if sys.argv[1:] == ['--child']:
        with tempfile.TemporaryDirectory() as config_dir:
            os.chdir(config_dir)
            unittest.main(argv=sys.argv[:1])
    else:
        # glibc reads LD_LIBRARY_PATH at startup. Load the module only in the child.
        with tempfile.TemporaryDirectory() as tmp:
            shutil.copytree(PACKAGE / 'sources', tmp, dirs_exist_ok=True)
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.bind(('127.0.0.1', 0))
                port = str(sock.getsockname()[1])
            flags = ('-Wall -Wextra -Werror -DDNS_EXCEPTIONS_CONF="dns-exceptions.conf" '
                     '-DDNS_EXCEPTIONS_PORT=' + port)
            subprocess.run(['bash', '-ec', 'source "$1"; make_target; makeinstall_target',
                            'test', PACKAGE / 'package.mk'], cwd=tmp, check=True,
                           env=dict(os.environ, CC='cc', CFLAGS=flags, PKG_DIR=str(PACKAGE),
                                    LDFLAGS='', INSTALL=tmp))
            sample = Path(tmp) / 'usr/config/dns-exceptions.conf.sample'
            if any(line.strip() and not line.startswith('#') for line in sample.read_text().splitlines()):
                raise AssertionError('DNS exceptions must be opt-in')
            subprocess.run([sys.executable, str(Path(__file__).resolve()), '--child'], check=True,
                           cwd=tmp, env=dict(os.environ, TEST_DNS_PORT=port, LD_LIBRARY_PATH=tmp + '/usr/lib'))
