#!/usr/bin/env python3
"""Exercise the actual Java package stamp without building or changing the package cache."""
from pathlib import Path
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = r"""
source "$1/config/functions"
ROOT="$PWD"
BUILD="$ROOT/build"
PROJECT_DIR="$ROOT/projects"
PROJECT=Amlogic-ce
DEVICE=Amlogic-ng
MACHINE_HARDWARE_NAME=x86_64
get_pkg_directory() { echo "$ROOT/packages/$1"; }
source_package jre-libbluray
calculate_stamp
"""


def main():
    with tempfile.TemporaryDirectory() as work:
        packages = Path(work) / "packages"
        for package in ("multimedia/libbluray", "addons/addon-depends/jre-depends/jre-libbluray"):
            target = packages / Path(package).name
            target.mkdir(parents=True)
            shutil.copyfile(ROOT / "packages" / package / "package.mk", target / "package.mk")
        for name in ("apache-ant", "jdk-x86_64-zulu", "unrelated"):
            (packages / name).mkdir()
            (packages / name / "package.mk").write_text("PKG_VERSION=1\n")

        def stamp():
            value = subprocess.check_output(["bash", "-c", SCRIPT, "test", ROOT], cwd=work,
                                            text=True).strip()
            assert len(value) == 64, value
            return value

        for name in ("unrelated", "apache-ant", "jdk-x86_64-zulu", "libbluray"):
            before = stamp()
            with (packages / name / "package.mk").open("a") as package:
                package.write("# changed recipe\n")
            assert (stamp() != before) == (name != "unrelated"), name
    print("BD-J package stamp dependencies: PASS")


if __name__ == "__main__":
    main()
