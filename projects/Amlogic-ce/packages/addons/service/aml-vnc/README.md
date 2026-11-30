# Experimental decoded SDR video composition

**Include decoded video (experimental)** is disabled by default. On the
Amlogic-ng FBDEV backend it combines `/dev/amvideocap0` GE2D BGR readback with
Kodi's premultiplied linear GUI and sends the result through ordinary RFB.
Keyboard, pointer, authentication, port and GUI-only defaults are retained.
Existing addon settings-change handling restarts only the addon.

The existing `001`/`002` patches supply the same-UID Kodi GUI lease and desktop
resize handling. Composition waits for an established viewer and Kodi's
`R` readiness reply. An ordinary final disconnect releases capture resources
on the next loop. The existing bounded 10-second reconnect grace can retain
the GUI lease and capture resources after the final resize-disconnected
client, avoiding repeated GUI resizes while a legacy viewer reconnects.
Kodi must implement the `kodi.aml-vnc.fb0.v1` lease, including linear-GUI
readiness and restoration. The corrected p3i Kodi implementation already
provides this lifecycle; no additional Kodi backport belongs in this change.
Other backends are not qualified for composition.

GUI and decoded video are sampled independently, before HDMI. This is useful
for coarse SDR picture, subtitle, GUI and seek diagnostics, **not** AFBC-primary,
HDR/Dolby processing, exact colors/corruption, HDMI/HDCP, atomic scanout, frame
pacing or audio-sync validation. No decoder double-write setting is changed.

Capture does no tone mapping, so a decoded frame is composed only when
`/sys/class/video_poll/primary_src_fmt` reports `SDR` both before and after
the read, and frame format and video axis are also unchanged. HDR10, HDR10+,
HDR Prime, HLG, Dolby Vision and MVC are rejected, as is anything the kernel
cannot classify (`invaild`, which includes SDR BT.2020). This relies on the
kernel's classification of the displayed VD1 frame's signal type; it is not a
pixel-level check, and a mislabelled stream is captured as labelled.

The SDR check is only reliable with Dolby Vision disabled. While Dolby Vision
is enabled the kernel reports the Dolby Vision core's source format instead,
and `update_src_format()` in `amdolby_vision.c` labels every source that is not
Dolby Vision, HDR10, HDR10+, HLG or MVC as `SDR`. SDR BT.2020 (and HDR Prime)
can then be composed as if it were BT.709 SDR, with wrong colours.

Video that cannot be composed for the whole playback (compressed primary
video, rejected or unclassified dynamic range, unsupported crop/offset/aspect
transforms, a video axis outside the display, or another display-capture
owner) is drawn as black under a live GUI, so menus, OSD and subtitles stay
visible; the reason is logged once per change. Kodi still starting or
restarting, mode and refresh-rate transitions, a GUI above 1920x1080, and read
or ioctl failures skip updates: the viewer keeps the last composed frame and
stays connected. Each new skip reason is logged once, as is recovery. After 8
consecutive skips, retries back off from 50 ms to 1 s, timed from the end of
the failed capture. Without an acknowledged Kodi GUI lease, nothing is sent and
the lease is retried, every 1 s after the first 5 s. Only states that cannot
change without a configuration change (a missing `amvideocap0` or
`primary_src_fmt`, an unsupported GUI pixel format or a non-FBDEV backend) stop
the service with status 66, which prevents automatic restarts. Disable the
option to recover GUI-only operation.
The GUI limit is 1920x1080; higher-raster and 4K restoration/mapping cases have
unit coverage, not current hardware qualification.

`amvideocap` starts the GE2D conversion without waiting for it
(`stretchblt_noalpha_noblk`) and its read copies the shared buffer straight
away. A read can therefore contain part of the previous capture; userspace has
no way to wait for the conversion. This is a known limitation of the kernel
driver.

## Source and dependency pairing

`003-hardware-video-composition.patch` applies after the unchanged lease
patches to the checksum-pinned dtechsrv/aml-vnc-server 1.4.0 archive. Upstream
AUTHORS and LGPL-3.0-or-later source notices are retained; the new compositor
and server tests use that license. Only ioctl command identifiers and scalar
ABI types are used: no vendor implementation/header, private helper, generated
header, binary, credential or machine-specific configuration is bundled.

The LibVNCServer 0.9.15 patch is GPL-2.0-or-later, consistent with the patched
upstream `sockets.c`; its original copyright/license notices remain intact.
It uses a monotonic deadline only for positive Linux write timeouts below
5000 ms. Composition temporarily selects 1000 ms around framebuffer writes
and restores the prior timeout, leaving reads and ordinary 20-second viewers
unchanged. The deadline covers each `rfbWriteExact`, not a whole multi-write
framebuffer update, capture or encoding.

Build the addon against the headers (including generated `rfbconfig.h`) and
library produced by the **same patched dependency recipe**. The existing
`libvncserver` target dependency and addon copy from its target build directory
preserve this pairing. Do not substitute a library from an installed addon or
copy a donor generated header. The `666` version prefix follows this Pannal
branch's existing addon convention; it is not an upstream release number.

## Validation and remaining qualification

The reviewed prototype passed three Linux ASan/UBSan suites for pixel/axis
composition, idle/resize lease gating and real blocked/trickling/fast socket
writes. Native 720x480 SDR playback covered GUI/video, subtitles, seek, input,
reconnect and option Off/On. A native nonreader disconnected in 1.133 seconds
while an ordinary 20-second viewer completed. These results belong to the
reviewed prototype, not a newly compiled SYSTEM or this addon revision.
Delivered video was only a few updates per second; this is not a smooth
20-FPS streaming service.

For a host-only replay, unpack the pinned archives into `source` and
`deps/source`, apply the addon patches in lexical order with `patch --fuzz=0
-p1`, and apply the dependency patch to `deps/source`. Configure LibVNCServer
for the host to generate its headers, then compile `source/tests/test_video.c`,
`test_server.c` and `test_write.c` with those headers, the dependency common
include directory, ASan/UBSan, function/data sections and linker
`--gc-sections`. The socket test intentionally includes the sibling
`deps/source/src/libvncserver/sockets.c` to exercise the actual patched code.
No target compiler or device is needed for these tests.

A fresh target addon build and hardware check against the current p3i Kodi
and SYSTEM are required before release, especially above the retained 480p
cohort. The server core is a candidate for dtechsrv/aml-vnc-server after that
qualification; the standalone short-write fix belongs with LibVNCServer and
can then be dropped from CoreELEC. Kodi already supplies the lease, and this
RFB addon does not require Jellyfin changes.

# FBDEV page-flip guard

Kodi's Mali FBDEV surface is double-buffered by panning: it renders into the
hidden page, pans to it at vsync, and then starts re-rendering the page that
was just hidden. The original capture copied the visible page from the live
mapping without rechecking the pan offset, so a flip during the copy produced a
frame with old and newer rows mixed together.

`004-fbdev-page-flip-guard.patch` accepts a GUI or video-composition capture
only if the pan offset was unchanged for the whole copy. Four threads copy row
chunks (128-byte NEON bursts on arm32, otherwise memcpy) while the caller polls
`FBIOGET_VSCREENINFO`. Polls must be less than 0.75 of the refresh period
(from `/sys/class/display/mode`) apart. Pans are vsync-locked, so a
flip-and-back cannot hide between polls. A raced copy is abandoned within one
poll and retried.

To keep the retries off the viewer's critical path, GUI mode keeps a guarded
copy ready in a helper thread while no update request is pending. It uses two
buffers and refreshes when the ready frame is half the update interval old.
Failed background batches back off like synchronous captures, and background
copying stops when the viewer has not taken a frame for 1 s; the next request
restarts it. Video-composition captures and misses use the synchronous guarded
copy. A raced copy is never published: the update is skipped and the viewer
keeps the last verified frame. After 8 consecutive skipped updates, retries
back off from 50 ms to 1 s, timed from the end of the failed copies; while
backing off, updates neither sample nor copy the page, so a persistent race
cannot become a tight loop. A verified frame ends the backoff. The refresh
period is read from `/sys/class/display/mode` before and after every copy, and
the copy must satisfy the shorter of the two bounds, so a refresh-rate change
during a copy cannot hide a flip. A stats line every 60 s logs
stable, raced and skipped captures, copy time and the poll gap.

The guard also applies with composition off. It only drops torn frames, and
an idle GUI is still detected from a sample before copying. During a copy the
extra cost is the `FBIOGET_VSCREENINFO` polls plus two sysfs mode reads.

On an AM6B+ with the FFV1 numbered fixture, stock produced 0–27 mixed frames
per 60–90 s run at 720p60 and 1080p60. The guard produced none across 720p60,
1080p60, 1080p24 and 2160p24 GUI, video and seek/menu soak runs, at equal or
better frame rates. At 1080p60 the copy takes 12–14 ms of the 16.7 ms
window. Heavier memory load can still force skipped updates. These results
predate the removal of the unguarded fallback and have not been repeated. The
effect of the background copies on playback has not been measured.
