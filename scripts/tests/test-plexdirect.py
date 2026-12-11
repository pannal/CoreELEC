#!/usr/bin/env python3
"""Exercise the Plex NSS package through host glibc without using upstream DNS."""
import ctypes
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = ROOT / 'packages/network/nss-plexdirect'


class PlexDirectTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Process-local NSS order. Put files last so localhost also checks fallthrough.
        configure = getattr(ctypes.CDLL(None), '__nss_configure_lookup')
        if configure(b'hosts', b'plexdirect [NOTFOUND=return] files') != 0:
            raise RuntimeError('Cannot configure test NSS lookup')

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


if __name__ == '__main__':
    if sys.argv[1:] == ['--child']:
        unittest.main(argv=sys.argv[:1])
    else:
        # glibc reads LD_LIBRARY_PATH at startup. Load the module only in the child.
        with tempfile.TemporaryDirectory() as tmp:
            shutil.copy(PACKAGE / 'sources/plexdirect.c', tmp)
            subprocess.run(['bash', '-ec', 'source "$1"; make_target; makeinstall_target',
                            'test', PACKAGE / 'package.mk'], cwd=tmp, check=True,
                           env=dict(os.environ, CC='cc', CFLAGS='-Wall -Wextra -Werror',
                                    LDFLAGS='', INSTALL=tmp))
            subprocess.run([sys.executable, __file__, '--child'], check=True,
                           env=dict(os.environ, LD_LIBRARY_PATH=tmp + '/usr/lib'))
