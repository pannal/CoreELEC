#!/usr/bin/env python3
"""Exercise the Amlogic launcher with systemd jobs and a recording TERM target."""
import os
from pathlib import Path
import subprocess
import tempfile

package = Path(__file__).resolve().parents[1] / 'projects/Amlogic-ce/packages/mediacenter/kodi'
unit = (package / 'system.d/kodi.service').read_text()
assert 'ExecStop=/usr/lib/kodi/kodi.sh --service-stop $MAINPID' in unit
assert unit.index('ExecStartPre=-/usr/lib/kodi/kodi.sh --service-start') < unit.index('ExecStart=')
script = (package / 'scripts/kodi.sh').read_text()
prefix = script[:script.index('. /etc/profile')]
assert 'exec /bin/kill -TERM "$2"' in prefix
assert 'RestartPreventExitStatus=67 68' in unit
with tempfile.TemporaryDirectory() as name:
    root = Path(name)
    marker = root / 'marker'
    launcher = root / 'kodi.sh'
    launcher.write_text(prefix.replace('/run/kodi-cec-restart', str(marker))
                        .replace('exec /bin/kill', 'echo'))
    ctl = root / 'systemctl'
    ctl.write_text('#!/bin/sh\n[ "$SYSTEMD_BUS_TIMEOUT" = 2s ] || exit 1\necho "$JOBS"\nexit "$STATUS"\n')
    ctl.chmod(0o700)

    def invoke(phase, owner, jobs, status=0, pid='1234'):
        env = dict(os.environ, PATH=name + ':' + os.environ['PATH'],
                   INVOCATION_ID=owner, JOBS=jobs, STATUS=str(status))
        args = ['sh', str(launcher), '--service-' + phase]
        if phase == 'stop' and pid:
            args.append(pid)
        result = subprocess.run(args, check=True, env=env, text=True, capture_output=True)
        assert result.stdout.strip() == ('-TERM ' + pid if phase == 'stop' and pid else '')
        return marker.read_text().strip() if marker.exists() else None

    restart = '12 kodi.service restart running'
    start = '12 kodi.service start running'
    for jobs, code in [('12 kodi.service stop running', 0), ('', 0), (restart, 1),
                       ('12 other.service restart running', 0), ('12 kodi.service start running', 0)]:
        marker.write_text('stop old 12')
        assert invoke('stop', 'current', jobs, code) is None
    assert invoke('stop', '', restart) is None
    assert invoke('stop', 'current', restart, pid='') is None
    for jobs, owner, code in [('13 kodi.service start running', 'new', 0),
                              (start, 'current', 0), (start, 'new', 1), ('', 'new', 0)]:
        assert invoke('stop', 'current', restart) == 'stop current 12'
        assert invoke('start', owner, jobs, code) is None
    assert invoke('stop', 'current', restart) == 'stop current 12'
    assert invoke('start', 'new', start) == 'start new 12'
    assert invoke('start', 'next', start) is None
    print('PASS restart handoff, ordinary stop, cancellation, self-exit and query failures')
