#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Exercise the image check with host-built, freestanding ELF fixtures."""

from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


CHECK = Path(__file__).resolve().parents[1] / 'check-image-libs.py'


class ImageLibraries(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / 'image'
        self.lib = self.root / 'usr/lib'
        self.lib.mkdir(parents=True)
        (self.root / 'lib').symlink_to('/usr/lib')
        self.provider = self.lib / 'libexample.so.1'
        self.module = self.lib / 'python3.13/site-packages/PIL/_imaging.so'
        self.build(self.provider)

    def build(self, path, *args):
        path.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(['cc', '-shared', '-nostdlib', '-fPIC', '-Wl,--no-as-needed',
                        '-Wl,-soname,' + path.name, '-o', path, *args, '-x', 'c', '-'],
                       input='int foo(void) { return 0; }', text=True, check=True)

    def check_image(self, missing=None):
        result = subprocess.run([sys.executable, CHECK, self.root],
                                text=True, capture_output=True)
        self.assertEqual(result.returncode, 1 if missing else 0, result.stderr)
        if missing:
            self.assertIn(missing, result.stderr)

    def test_python_extension_and_wrong_architecture(self):
        self.build(self.module, self.provider)
        self.check_image()
        data = bytearray(self.provider.read_bytes())
        self.provider.unlink()
        self.check_image('_imaging.so: missing or incompatible libexample.so.1')
        data[18] ^= 1  # e_machine
        self.provider.write_bytes(data)
        self.check_image('libexample.so.1')

    def test_links_are_rooted_in_image(self):
        self.build(self.module, self.provider)
        actual = self.lib / 'libreal.so'
        self.provider.rename(actual)
        self.provider.symlink_to('/lib/libreal.so')
        self.check_image()
        self.provider.unlink()
        self.provider.symlink_to(actual)  # absolute host path must never resolve
        self.check_image('libexample.so.1')
        self.provider.unlink()
        self.provider.symlink_to(self.provider.name)
        self.check_image('libexample.so.1')

    def test_rpath_inheritance_and_runpath_isolation(self):
        private = self.lib / 'helper/private'
        self.build(private / 'libmiddle.so', self.provider)
        self.provider.rename(private / self.provider.name)
        for option in ('--disable-new-dtags', '--enable-new-dtags'):
            self.build(self.lib / 'helper/main.so', private / 'libmiddle.so',
                       '-Wl,' + option + ',-rpath,$ORIGIN/private')
            self.check_image(None if option == '--disable-new-dtags' else 'libexample.so.1')

    def test_boot_providers(self):
        self.build(self.module, self.provider)
        script = self.root / 'usr/sbin/libmali-overlay-setup'
        script.parent.mkdir(parents=True)
        self.provider.rename(self.lib / 'libMali.a.so')
        self.provider.symlink_to('/var/lib/libMali.so')
        script.write_text('ln -sf /usr/lib/libMali.a.so /var/lib/libMali.so\n'
                          'ln -sf /usr/lib/libMali.b.so /var/lib/libMali.so\n')
        self.check_image('libexample.so.1')
        self.build(self.lib / 'libMali.b.so')
        self.check_image()


if __name__ == '__main__':
    unittest.main()
