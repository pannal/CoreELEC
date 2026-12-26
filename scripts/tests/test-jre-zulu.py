#!/usr/bin/env python3
"""Check a built Amlogic-ng JRE ZIP against a staged p3i image directory."""

import argparse
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET
from zipfile import ZipFile


class JrePackage(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.system = Path(temp.name)
        self.root = self.system / 'tools.jre.zulu'
        with ZipFile(args.archive) as package:
            package.extractall(self.system)
        (self.system / 'etc').mkdir()
        self.release = self.system / 'etc/release'
        shutil.copyfile(args.image / 'etc/release', self.release)
        self.marker = self.system / 'usr/lib/coreelec/bdj-runtime.sh'
        self.jars = self.system / 'usr/share/java'
        with patch.dict(sys.modules, xbmcaddon=object(), xbmcgui=object(), xbmcvfs=object()):
            self.inspect = runpy.run_path(str(self.root / 'default.py'))['diagnostics']

    def image_runtime(self):
        self.marker.parent.mkdir(parents=True)
        shutil.copyfile(args.image / 'usr/lib/coreelec/bdj-runtime.sh', self.marker)
        shutil.copytree(args.image / 'usr/share/java', self.jars)

    def profile(self):
        # Redirect the release check and profile paths into the fixture.
        body = (self.root / 'profile.d/jre.profile').read_text()
        self.assertNotIn('rm ', body)
        body = body.replace('/etc/release', str(self.release)).replace(
            '/usr/lib/coreelec/bdj-runtime.sh', str(self.marker)).replace(
            '/storage/.kodi/addons/tools.jre.zulu', str(self.root))
        if self.marker.exists():
            body += '\n' + self.marker.read_text().replace('/usr/share/java', str(self.jars))
        body += '\nprintf "%s\\n%s\\n" "$JAVA_HOME" "$LIBBLURAY_CP"'
        output = subprocess.check_output(['sh', '-ec', body], env={'PATH': os.defpath}, text=True)
        return output.splitlines()

    def status(self, folder):
        env = {'JAVA_HOME': str(self.root), 'LIBBLURAY_CP': str(folder) + '/'}
        with patch.dict(os.environ, env):
            return self.inspect(self.root, str, self.system).splitlines()[-1]

    def test_native_layout(self):
        info = ET.parse(self.root / 'addon.xml').getroot()
        self.assertEqual(info.get('id'), self.root.name)
        self.assertEqual(args.archive.name, self.root.name + '-' + info.get('version') + '.zip')
        native = self.root / 'jre/lib'
        for file in (native / 'aarch32').rglob('*.so'):
            relative = str(file.relative_to(native / 'aarch32')).replace('client/', 'server/')
            self.assertEqual(file.read_bytes(), (native / 'arm' / relative).read_bytes(), relative)
        jvm = (native / 'arm/server/libjvm.so').read_bytes()
        self.assertEqual(jvm[:6], b'\x7fELF\x01\x01')
        self.assertEqual(jvm[18:20], b'\x28\x00')  # EM_ARM

    def test_legacy_and_image_classpaths(self):
        self.assertEqual(self.profile(), [str(self.root), str(self.root) + '/'])
        self.assertEqual(self.status(self.root), '32008')
        self.image_runtime()
        self.assertEqual(self.profile(), [str(self.root), str(self.jars) + '/'])
        self.assertEqual(self.status(self.root), '32005')
        self.assertEqual(self.status(self.jars), '32008')
        next(self.jars.glob('libbluray-awt-j2se-*.jar')).unlink()
        self.assertEqual(self.status(self.jars), '32007')

    def test_incomplete_or_incompatible_install(self):
        (self.root / 'jre/lib/arm/libjava.so').unlink()
        self.assertEqual(self.status(self.root), '32006')
        self.release.write_text('Amlogic-ne.aarch64-21.3')
        self.assertEqual(self.profile(), ['', ''])
        self.assertEqual(self.status(self.root), '32009')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('archive', type=Path)
    parser.add_argument('image', type=Path)
    args = parser.parse_args()
    unittest.main(argv=[__file__])
