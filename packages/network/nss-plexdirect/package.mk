# SPDX-License-Identifier: GPL-2.0-or-later

PKG_NAME="nss-plexdirect"
PKG_VERSION="1"
PKG_LICENSE="GPL"
PKG_URL=""
PKG_DEPENDS_TARGET="toolchain"
PKG_LONGDESC="Resolve the address embedded in Plex server hostnames locally."
PKG_TOOLCHAIN="manual"

make_target() {
  ${CC} ${CFLAGS} -fPIC -shared ${LDFLAGS} -Wl,-soname,libnss_plexdirect.so.2 \
    -o libnss_plexdirect.so.2 plexdirect.c
}

makeinstall_target() {
  install -Dm755 libnss_plexdirect.so.2 "${INSTALL}/usr/lib/libnss_plexdirect.so.2"
}
