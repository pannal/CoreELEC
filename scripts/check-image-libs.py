#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Check the staged CoreELEC filesystem for missing ELF dependencies.

Run on image/system or an extracted SYSTEM. Never execute target code or
resolve symlinks against the host. This checks DT_NEEDED and PT_INTERP,
not symbols, dlopen calls or optional add-ons installed under /storage.
"""

import argparse
import os
from pathlib import Path
import posixpath
import re
import stat
import subprocess
import sys
from typing import NamedTuple


class Object(NamedTuple):
    abi: bytes
    shared: bool
    needed: list
    interpreter: str
    rpath: list
    runpath: list


def inspect(path, name, readelf):
    with path.open('rb') as src:
        header = src.read(20)
    if header[:4] != b'\x7fELF':
        return None
    kind = int.from_bytes(header[16:18], 'little' if header[5] == 1 else 'big')
    if kind not in (2, 3):  # ET_EXEC and ET_DYN, excluding kernel modules
        return None

    output = subprocess.check_output([readelf, '-Wld', path], text=True,
                                     env={**os.environ, 'LC_ALL': 'C'})
    needed = re.findall(r'\(NEEDED\).*?\[(.*?)\]', output)
    interp = re.search(r'Requesting program interpreter: (.*?)\]', output)

    def paths(tag):
        match = re.search(r'\(' + tag + r'\).*?\[(.*?)\]', output)
        if not match:
            return []
        origin = posixpath.dirname(name)
        return [p.replace('${ORIGIN}', origin).replace('$ORIGIN', origin)
                for p in match[1].split(':')]

    # Match ELF class, byte order and machine. Amlogic-ng ships ARM and AArch64.
    return Object(header[4:6] + header[18:20], kind == 3, needed,
                  interp[1] if interp else '', paths('RPATH'), paths('RUNPATH'))


def resolve(path, links):
    """Follow absolute and relative links within the image, including /lib."""
    pending = path.split('/')[::-1]
    current = '/'
    count = 0
    while pending:
        part = pending.pop()
        if part in ('', '.'):
            continue
        if part == '..':
            current = posixpath.dirname(current)
            continue
        candidate = posixpath.join(current, part)
        if candidate not in links:
            current = candidate
            continue
        count += 1
        if count > 40:
            return None
        target = links[candidate]
        if target.startswith('/'):
            current = '/'
        pending.extend(reversed(target.split('/')))
    return current


def raise_error(error):
    raise error


def audit(root, readelf):
    links = {}
    objects = {}
    # Kodi and the GPU setup script create these links in tmpfs on boot.
    # Require every selectable target to be present and ABI-compatible.
    boot = {}
    scripts = {'/usr/lib/kodi/kodi-config', '/usr/sbin/libmali-overlay-setup'}
    for directory, dirs, files in os.walk(root, onerror=raise_error):
        for entry in dirs + files:
            path = Path(directory) / entry
            name = '/' + str(path.relative_to(root))
            mode = path.lstat().st_mode
            if stat.S_ISLNK(mode):
                links[name] = os.readlink(path)
            elif stat.S_ISREG(mode) and mode & 0o444:
                if name in scripts:
                    for line in path.read_text().splitlines():
                        match = re.fullmatch(r'\s*ln -sf (/usr/lib/\S+) (/var/lib/\S+)\s*', line)
                        if match:
                            boot.setdefault(match[2], []).append(match[1])
                obj = inspect(path, name, readelf)
                if obj:
                    objects[name] = obj
    if not objects:
        raise ValueError(f'No ELF executables or shared objects in {root}')

    def find(obj, lib, extra=()):
        if '/' in lib:
            candidates = [lib]
        else:
            paths = obj.runpath or [*obj.rpath, *extra]
            candidates = [posixpath.join(p, lib) for p in (*paths, '/lib', '/usr/lib')]
        for candidate in candidates:
            if not candidate.startswith('/'):
                continue
            name = resolve(candidate, links)
            targets = boot.get(name, [name])
            providers = [objects.get(resolve(t, links)) if t else None for t in targets]
            if all(p and p.shared and p.abi == obj.abi for p in providers):
                return name
        return None

    # A private library can inherit its loader's DT_RPATH (not DT_RUNPATH).
    # Omniphony uses this for the 64-bit libraries under $ORIGIN/lib.
    inherited = {}
    pending = [name for name, obj in objects.items() if obj.rpath and not obj.runpath]
    while pending:
        name = pending.pop()
        obj = objects[name]
        paths = set(obj.rpath).union(inherited.get(name, ()))
        for lib in obj.needed:
            child = find(obj, lib, paths)
            if child in objects and not objects[child].runpath:
                previous = inherited.setdefault(child, set())
                if not paths.issubset(previous):
                    previous.update(paths)
                    pending.append(child)

    errors = []
    for name, obj in sorted(objects.items()):
        if obj.interpreter and not find(obj, obj.interpreter):
            errors.append((name, obj.interpreter))
        # These modules use libraries already loaded directly by their host.
        host = None
        if name.startswith('/usr/lib/pulse/'):
            host = objects.get('/usr/bin/pulseaudio')
        elif name.startswith('/usr/lib/systemd/libsystemd-core-'):
            host = objects.get('/usr/lib/systemd/systemd')
        for lib in obj.needed:
            if find(obj, lib, inherited.get(name, ())):
                continue
            if host and host.abi == obj.abi and lib in host.needed and find(host, lib):
                continue
            errors.append((name, lib))
    print(f'Checked {len(objects)} ELF files, {sum(len(o.needed) for o in objects.values())} '
          f'shared library references, {len(errors)} unresolved')
    for name, lib in errors:
        print(f'{name}: missing or incompatible {lib}', file=sys.stderr)
    return errors


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path)
    parser.add_argument('--readelf', default='readelf')
    args = parser.parse_args()
    sys.exit(bool(audit(args.root, args.readelf)))
