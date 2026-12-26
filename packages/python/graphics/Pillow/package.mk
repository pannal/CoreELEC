# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (C) 2009-2016 Stephan Raue (stephan@openelec.tv)
# Copyright (C) 2019-present Team LibreELEC (https://libreelec.tv)

PKG_NAME="Pillow"
PKG_VERSION="13.0.0"
PKG_SHA256="edf59ba26a21ea6d7e6a3755fe139a57297704591c4113ad470dac9ac2ccaf5e"
PKG_LICENSE="MIT-CMU"
PKG_SITE="https://python-pillow.org/"
PKG_URL="https://github.com/python-pillow/${PKG_NAME}/archive/${PKG_VERSION}.tar.gz"
PKG_DEPENDS_TARGET="toolchain Python3 zlib freetype libjpeg-turbo tiff libwebp"
PKG_LONGDESC="The Python Imaging Library adds image processing capabilities to your Python interpreter."
PKG_TOOLCHAIN="python"

# XCB may be present in the build sysroot but is not shipped on CoreELEC.
PKG_PYTHON_OPTS_TARGET="-Cplatform-guessing=disable -Cwebp=enable -Cxcb=disable"

post_makeinstall_target() {
  python_remove_source

  rm -rf ${INSTALL}/usr/bin
}
