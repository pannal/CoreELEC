# SPDX-License-Identifier: GPL-2.0-or-later

PKG_NAME="libtasn1"
PKG_VERSION="4.21.0"
PKG_SHA256="1d8a444a223cc5464240777346e125de51d8e6abf0b8bac742ac84609167dc87"
PKG_LICENSE="LGPL-2.1-or-later"
PKG_SITE="https://www.gnu.org/software/libtasn1/"
PKG_URL="https://ftp.gnu.org/gnu/libtasn1/${PKG_NAME}-${PKG_VERSION}.tar.gz"
PKG_DEPENDS_HOST="toolchain:host"
PKG_DEPENDS_TARGET="toolchain"
PKG_LONGDESC="ASN.1 parsing and encoding library for GnuTLS."

PKG_CONFIGURE_OPTS_HOST="--disable-doc"
PKG_CONFIGURE_OPTS_TARGET="--disable-doc"

post_makeinstall_target() {
  safe_remove ${INSTALL}/usr/bin
}
