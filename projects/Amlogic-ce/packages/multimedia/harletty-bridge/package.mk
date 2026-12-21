# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (C) 2026-present Team CoreELEC (https://coreelec.org)

PKG_NAME="harletty-bridge"
PKG_VERSION="b31278b0d3f0ba17e712802a428557db907cfe22"
PKG_SHA256="47b543d463a788a8d6c6d892648836c2ed4bf95783357a6f06302c06549f4551"
# The repository and the built plugins are GPL-3.0-or-later. Code from
# truehdd and other contributors keeps its Apache-2.0 licence, and the DTS
# decoder (dca), which ports FFmpeg's, stays LGPL-2.1-or-later.
PKG_LICENSE="GPL-3.0-or-later"
PKG_SITE="https://github.com/harletty/harletty-bridge"
# The fork rather than PKG_SITE. Its parent is the updated main branch, which
# now supplies the former fork fixes, source labels/families, Auro layouts,
# corrected DTS side positions and DTS-HD HRA decoding (including the examined
# lossy-carrier DTS:X 7.1.4 form), recomputes the bed fold of a DTS:X object
# the encoder panned into the bed from its position, inspects each E-AC-3
# access unit at most once, and builds releases with thin LTO and its TrueHD
# decoder from its own truehd fork, a git dependency cargo fetches with the
# rest. It also ships one plugin per codec family rather than one combined
# library - this package builds the Dolby and DTS plugins, and IAMF stays
# off - catches a decoder panic rather than letting it end the helper, and
# sends its own diagnostics to the host at the host's log level, so they reach
# kodi.log. Two fork commits are retained. One drains a held E-AC-3 core,
# the frames the Auro-3D stage held back and the last complete DTS core at
# the end of a stream. Upstream now emits complete frames when switching
# codecs, before the new codec's audio. The fork also hands the decoded core
# back from object reconstruction rather than cloning it for every object
# frame. The other commit reports a DTS:X extension that never decodes.
# DTS keeps upstream's room default for speakers. On headphones the renderer
# places every family on the sphere.
#
# It compiles against the matching Omniphony pin's bridge_api 0.7, the fork's,
# one minor past upstream's 0.6 for the drain. FFmpeg patches
# 0005/0008 identify lossless DTS:X forms and 0010 identifies DTS:X carried in
# DTS-HD HRA before Kodi chooses a decoder; plain HRA remains on FFmpeg.
PKG_URL="https://github.com/v-lix/harletty-bridge/archive/${PKG_VERSION}.tar.gz"
# GitHub commit tarballs extract to <repo>-<githash>/, which scripts/unpack
# cannot auto-detect against ${PKG_NAME}-${PKG_VERSION}.
PKG_SOURCE_DIR="harletty-bridge-${PKG_VERSION}"
PKG_DEPENDS_TARGET="toolchain cargo:host"
# Not for what it links - the bridge is a plugin the engine dlopens, and links
# nothing of Omniphony's - but for what it compiles against: three of its
# crates are path dependencies on the Omniphony checkout. Sources, not objects,
# so this is an unpack dependency and not a build one.
PKG_DEPENDS_UNPACK="omniphony"
PKG_LONGDESC="harletty-bridge: the Dolby and DTS/DTS:X/Auro-3D decoder plugins for the Omniphony renderer. Turn encoded bitstreams into audio plus the source declarations the renderer places in space."
PKG_TOOLCHAIN="manual"

# 64-bit only, and deliberately so. Kodi's binaural codec runs the decode and
# the render in a helper process precisely because this image's userspace is
# 32-bit, where the same work costs roughly twice as much. omniphony-bundle
# packs what this produces for the 32-bit image.
PKG_ARCH="aarch64"

# Where the codec expects to find the bridge - see omniphony/package.mk.
PKG_OMNIPHONY_DIR="/usr/lib/kodi/omniphony"

pre_make_target() {
  # The plugins and the bridge crates under them reach out of the workspace
  # for bridge_api as `../../Omniphony/omniphony-renderer/bridge_api`.
  # Relative to a crate in ${PKG_BUILD} that lands in ${BUILD}/build, where
  # both packages are unpacked, so the symlink is all that is missing.
  ln -sfn "$(get_build_dir omniphony)" "${BUILD}/build/Omniphony"
}

make_target() {
  export RUSTC_LINKER="${CC}"
  # The bridge logs the Omniphony commit it was built against; from a tarball
  # its build.rs finds no checkout to ask, so name the pin.
  export HARLETTY_OMNIPHONY_COMMIT="$(get_pkg_version omniphony)"

  # Nothing to enable for the vector code: the E-AC-3 QMF and IMDCT choose
  # their NEON kernels by target_arch, so every aarch64 build takes them, and
  # the AVX2 and AVX-512 paths are x86-64 only.
  # One plugin per family: the codec names the one for its stream.
  cargo build --manifest-path ${PKG_BUILD}/Cargo.toml \
              --target ${TARGET_NAME} \
              --release \
              --package harletty-dolby-bridge \
              --package harletty-dts-bridge
}

makeinstall_target() {
  # This pass builds no image; it installs so omniphony-bundle has somewhere to
  # pack from. Strip here, where ${STRIP} is the aarch64 one.
  mkdir -p ${INSTALL}${PKG_OMNIPHONY_DIR}
  local _lib
  for _lib in libharletty_dolby_bridge.so libharletty_dts_bridge.so; do
    cp ${PKG_BUILD}/.${TARGET_NAME}/target/${TARGET_NAME}/release/${_lib} \
       ${INSTALL}${PKG_OMNIPHONY_DIR}/
    debug_strip ${INSTALL}${PKG_OMNIPHONY_DIR}/${_lib}
  done
}
