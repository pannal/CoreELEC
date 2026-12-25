#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Check the real image naming block without starting a build."""

import subprocess
from pathlib import Path


script = (Path(__file__).resolve().parents[1] / "scripts/image").read_text()
start = script.index('case "${BUILD_PERIODIC}" in')
end = script.index('echo "${IMAGE_NAME}" >', start)
naming = script[start:end] + 'printf "%s\\n" "$LIBREELEC_VERSION" "$IMAGE_NAME" "$LIBREELEC_BUILD"\n'


def check(version, builder, filename=None, **options):
    env = dict(PATH="/usr/bin:/bin", DISTRONAME="CoreELEC", OS_VERSION="21.3",
               OS_CODENAME="Omega", DEVICE="Amlogic-ng", TARGET_ARCH="arm")
    env.update(options)
    output = subprocess.check_output(
        ["bash", "-ec", 'date() { command date -u -d "2026-12-25 02:18:14 UTC" "$@"; }\n' + naming],
        env=env, text=True, cwd=Path(__file__).resolve().parents[1])
    expected = [version, filename or "CoreELEC-Amlogic-ng.arm-" + version, builder]
    assert output.splitlines() == expected, (output, expected)


dev = "21.3-Omega_p3i_T5a_dev_20261225021814"
check(dev, "p3i_T5a_dev")
check(dev, "local", BUILDER_NAME="local")
check(dev, "p3i_T5a_dev", filename="custom", CUSTOM_IMAGE_NAME="custom")
check("explicit", "p3i_T5a_dev", CUSTOM_VERSION="explicit")
check("21.3-Omega", "official", OFFICIAL="yes")
check("21.3-Omega_nightly_20261225", "p3i_T5a_dev", BUILD_PERIODIC="nightly")
print("Image version, name, builder and override checks passed")
