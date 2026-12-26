#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Check an image build launched from a private shell without starting a build."""
from pathlib import Path
import subprocess
import tempfile

root = Path(__file__).resolve().parents[1]
script = root / 'scripts/image'
text = script.read_text()
start = text.index('check_image_access() {')
end = text.index('# Copy kernel to target dir', start)
assert end < text.index('/bin/mksquashfs')
checks = text[start:end]
functions = (root / 'config/functions').read_text()
die = functions[functions.index('die() {'):].split('\n}', 1)[0] + '\n}\n'

with tempfile.TemporaryDirectory() as name:
    work = Path(name)
    (work / 'config').mkdir()
    # Invoke the real entry point, stopping at its first configuration import.
    (work / 'config/options').write_text('umask\nexit 0\n')
    for mask in (0o077, 0o022, 0o002):
        output = subprocess.check_output(['bash', script], cwd=work, umask=mask, text=True)
        assert int(output.strip(), 8) == 0o022, output

    package = work / 'package'
    daemon = package / 'usr/bin/dbus-daemon'
    config = package / 'usr/share/dbus-1/system.conf'
    for folder in (package / 'etc/dbus-1/system.d', package / 'usr/lib', daemon.parent,
                   config.parent / 'system.d', config.parent / 'system-services'):
        folder.mkdir(parents=True, exist_ok=True)
    for folder in [package, *package.rglob('*')]:
        folder.chmod(0o755)
    daemon.touch()
    daemon.chmod(0o755)
    config.touch()
    config.chmod(0o644)
    local_config = package / 'etc/dbus-1/system.conf'
    local_config.touch()
    local_config.chmod(0o644)

    def verify(path, rejected=None):
        proc = subprocess.run(['bash', '-ec', die + 'INSTALL=$1 PROJECT=Amlogic-ce DEVICE=Amlogic-ng\n' + checks, 'test', path],
                              text=True, capture_output=True)
        if rejected is None:
            assert proc.returncode == 0, proc.stderr
        else:
            assert proc.returncode != 0 and rejected in proc.stderr, proc.stderr

    # scripts/install extracts package tar streams as a non-root build user.
    subprocess.run(['tar', '-cf', work / 'files.tar', '-C', package, '.'], check=True)
    for mask in (0o077, 0o022):
        stage = work / str(mask)
        stage.mkdir()
        stage.chmod(0o755)
        subprocess.run(['tar', '--no-same-permissions', '-xf', work / 'files.tar', '-C', stage],
                       check=True, umask=mask)
        verify(stage, 'inaccessible' if mask == 0o077 else None)

    for path in (package, package / 'usr', daemon.parent, daemon, config.parent, config,
                 local_config, local_config.parent / 'system.d'):
        previous = path.stat().st_mode & 0o777
        path.chmod(previous & 0o770)
        verify(package, 'inaccessible')
        path.chmod(previous)
    verify(package)
    daemon.unlink()
    verify(package, 'Missing or unexpected image path')
    daemon.symlink_to(config)
    verify(package, 'Missing or unexpected image path')
    daemon.unlink()
    daemon.mkdir()
    daemon.chmod(0o755)
    verify(package, 'Missing or unexpected image path')
print('PASS image umask, restricted tar extraction, missing files and service access')
