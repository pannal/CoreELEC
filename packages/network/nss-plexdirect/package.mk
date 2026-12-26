# SPDX-License-Identifier: GPL-2.0-or-later

PKG_NAME="nss-plexdirect"
PKG_VERSION="2"
PKG_LICENSE="GPL"
PKG_URL=""
PKG_DEPENDS_TARGET="toolchain"
PKG_LONGDESC="Resolve Plex server names locally and route configured domains to specific DNS servers."
PKG_TOOLCHAIN="manual"

make_target() {
  ${CC} ${CFLAGS} -fPIC -shared ${LDFLAGS} -Wl,-soname,libnss_plexdirect.so.2 \
    -o libnss_plexdirect.so.2 plexdirect.c dns-exceptions.c -lresolv
}

makeinstall_target() {
  install -Dm755 libnss_plexdirect.so.2 "${INSTALL}/usr/lib/libnss_plexdirect.so.2"
  install -Dm644 "${PKG_DIR}/config/dns-exceptions.conf.sample" "${INSTALL}/usr/config/dns-exceptions.conf.sample"
}
