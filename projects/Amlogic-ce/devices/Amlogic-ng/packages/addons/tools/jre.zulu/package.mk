# SPDX-License-Identifier: GPL-2.0-or-later
# Based on Team CoreELEC's tools.jre.zulu by Peter Vicman.

PKG_NAME="jre.zulu"
PKG_VERSION="8.98.0.201-8.0.514"
PKG_SHA256="3035c5b3f12cd942ccabc4ec8ab45e34f327a520ef81999254f9e74380e8a0ea"
PKG_URL="https://cdn.azul.com/zulu/bin/zulu${PKG_VERSION%%-*}-ca-jdk${PKG_VERSION##*-}-linux_aarch32hf.tar.gz"
PKG_LICENSE="GPL-2.0-only WITH Classpath-exception-2.0"
PKG_ARCH="arm"
PKG_TOOLCHAIN="manual"
PKG_DEPENDS_TARGET="toolchain jre-legacy-bluray libXext libXi libXrender chrome-libXtst jre-libXinerama"
PKG_SECTION="tools"
PKG_IS_ADDON="yes"
PKG_ADDON_VERSION="666.21.3.2-p3i.1"
PKG_ADDON_NAME="JRE for BD-J menus"
PKG_ADDON_TYPE="xbmc.python.script"
PKG_MAINTAINER="p3i, Team CoreELEC"
PKG_SHORTDESC="Zulu Java 8 for Blu-ray menus on p3i Amlogic-ng (ARM)."
PKG_LONGDESC="Restart Kodi after installing or updating Java. Run this add-on to check the runtime and Blu-ray menu files."

addon() {
  local dest="${ADDON_BUILD}/${PKG_ADDON_ID}"
  local lib pkg
  mkdir -p "${dest}/lib" "${dest}/resources" "${dest}/licenses"
  cp -aL "${PKG_BUILD}/jre" "${dest}/"
  cp "${PKG_BUILD}"/{release,readme.txt,DISCLAIMER} "${dest}/jre/"
  for pkg in jre-legacy-bluray libX11 libXau libXext libXi libXrender libxcb chrome-libXtst jre-libXinerama; do
    cp "$(get_build_dir "${pkg}")/COPYING" "${dest}/licenses/${pkg}.txt"
  done
  cp "$(get_build_dir jre-legacy-bluray)/contrib/asm/LICENSE.txt" "${dest}/licenses/asm.txt"
  cp "${ROOT}/packages/addons/tools/jre.zulu/icon/icon.png" "${dest}/resources/"

  # The launcher needs aarch32/client, while libbluray probes arm/server.
  # Kodi extracts regular files from ZIPs, so don't rely on directory links.
  # HotSpot resolves libjava.so and its peers relative to the loaded JVM.
  cp -a "${dest}/jre/lib/aarch32" "${dest}/jre/lib/arm"
  mv "${dest}/jre/lib/arm/client" "${dest}/jre/lib/arm/server"

  # Older images load the 1.3.4 pair from the add-on. New images select
  # their own pair in kodi.sh after the add-on profiles have run.
  cp "$(get_install_dir jre-legacy-bluray)"/usr/share/java/libbluray-{,awt-}j2se-1.3.4.jar "${dest}/"

  for lib in libX11.so.6 libXext.so.6 libXi.so.6 libXrender.so.1 libxcb.so.1; do
    cp -L "$(get_install_dir "${lib%%.*}")/usr/lib/${lib}" "${dest}/lib/"
  done
  cp -L "$(get_install_dir chrome-libXtst)/usr/lib/libXtst.so.6" \
        "$(get_install_dir jre-libXinerama)/usr/lib/libXinerama.so.1" "${dest}/lib/"
}

post_install_addon() {
  xmlstarlet ed -L -u '/addon/extension/platform' -v linux "${INSTALL}/addon.xml"
}
