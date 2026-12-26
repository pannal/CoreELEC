# SPDX-License-Identifier: GPL-2.0-or-later
"""Inspect the installation without starting another JVM inside Kodi."""

import os
from pathlib import Path
from zipfile import BadZipFile, ZipFile

import xbmcaddon
import xbmcgui
import xbmcvfs


def java_version(root):
    try:
        with ZipFile(root / 'jre/lib/rt.jar') as jar:
            manifest = jar.read('META-INF/MANIFEST.MF').decode('utf-8')
        for line in manifest.splitlines():
            if line.startswith('Implementation-Version: '):
                return line.split(': ', 1)[1]
    except (OSError, BadZipFile, KeyError, UnicodeError):
        pass
    return None


def jar_version(folder):
    for jar in folder.glob('libbluray-j2se-*.jar'):
        version = jar.name[len('libbluray-j2se-'):-4]
        awt = folder / ('libbluray-awt-j2se-' + version + '.jar')
        try:
            with ZipFile(jar) as main, ZipFile(awt) as graphics:
                main.getinfo('org/videolan/Libbluray.class')
                graphics.getinfo('java/awt/BDToolkit.class')
            return version
        except (OSError, BadZipFile, KeyError):
            continue
    return None


def diagnostics(root, text, system=Path('/')):
    try:
        release = (system / 'etc/release').read_text()
    except OSError:
        release = ''
    if not release.startswith('Amlogic-ng.arm-'):
        return text(32009)

    image = (system / 'usr/lib/coreelec/bdj-runtime.sh').is_file()
    folder = system / 'usr/share/java' if image else root
    java = java_version(root)
    jars = jar_version(folder)
    lines = [f'{text(32000)}  {java or text(32004)}',
             f'{text(32001)}  {jars or text(32004)} ({text(32002 if image else 32003)})']
    required = ['jre/lib/arm/server/libjvm.so', 'jre/lib/arm/libjava.so',
                'jre/lib/aarch32/client/libjvm.so', 'jre/lib/aarch32/jli/libjli.so',
                'profile.d/jre.profile', 'lib/libX11.so.6', 'lib/libXtst.so.6',
                'lib/libXext.so.6', 'lib/libXrender.so.1', 'lib/libXinerama.so.1',
                'lib/libXi.so.6', 'lib/libxcb.so.1']
    missing = [name for name in required if not os.access(root / name, os.R_OK)]
    if missing:
        lines.append(text(32004) + '  ' + ', '.join(missing))
    if missing or not java or (not image and not jars):
        status = 32006
    elif not jars:
        status = 32007
    elif (os.environ.get('JAVA_HOME') != str(root) or
          os.environ.get('LIBBLURAY_CP', '').rstrip('/') != str(folder)):
        status = 32005
    else:
        status = 32008
    return '\n'.join(lines) + '\n\n' + text(status)


if __name__ == '__main__':
    addon = xbmcaddon.Addon()
    root = Path(xbmcvfs.translatePath(addon.getAddonInfo('path')))
    xbmcgui.Dialog().ok(addon.getAddonInfo('name'), diagnostics(root, addon.getLocalizedString))
