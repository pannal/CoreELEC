# SPDX-License-Identifier: GPL-2.0-or-later
# Only for older images whose native libbluray still needs add-on JARs.
PKG_NAME="jre-legacy-bluray"
PKG_VERSION="1.3.4"
PKG_SHA256="478ffd68a0f5dde8ef6ca989b7f035b5a0a22c599142e5cd3ff7b03bbebe5f2b"
PKG_URL="https://download.videolan.org/pub/videolan/libbluray/${PKG_VERSION}/libbluray-${PKG_VERSION}.tar.bz2"
PKG_LICENSE="LGPL-2.1-or-later"
PKG_TOOLCHAIN="manual"
PKG_DEPENDS_TARGET="toolchain apache-ant:host"
PKG_DEPENDS_UNPACK="jdk-${MACHINE_HARDWARE_NAME}-zulu"
PKG_BUILD_FLAGS="-sysroot"

make_target() {
  export JAVA_HOME="$(get_build_dir jdk-${MACHINE_HARDWARE_NAME}-zulu)"
  ant -f "${PKG_BUILD}/src/libbluray/bdj/build.xml" \
      -Ddist="${PKG_BUILD}/jars" -Dsrc_awt=:java-j2se:java-build-support \
      -Dversion="j2se-${PKG_VERSION}"
}

makeinstall_target() {
  mkdir -p "${INSTALL}/usr/share/java"
  cp "${PKG_BUILD}/jars"/libbluray-{,awt-}j2se-"${PKG_VERSION}".jar "${INSTALL}/usr/share/java/"
}
