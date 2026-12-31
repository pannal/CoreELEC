# Native Ethernet calibration

This package backs **Settings > CoreELEC > Network > Fix Ethernet**.
Initial support is the verified AM6B+ onboard G12B/RTL8211F combination.
Network shows Ethernet health, one compact Ethernet timing row, and the
Fix Ethernet action. Timing distinguishes factory (raw -1, effective index
0), applied versus saved indices, temporary settings, pending and failure.
Focused timing help describes saved evidence, including manual/unverified and
public/no-gigabit limits. Neither saved timing nor manual entry implies health.

**Set Ethernet timing manually** accepts indices 0–63 when the driver
advertises `max_index=63`. Older drivers retain the 0–31 range. It is available only inside the calibration
action menu. After explicit disruption/unverified consent,
the native service transactionally saves schema 3 and applies the selected timing
at startup, labeled **manually set - not verified**. It does not run a traffic
test or fabricate packet/speed evidence. Driver rejection or persistence failure
rolls back both raw profile slots and runtime timing; existing verified LAN
history is retained. Restore understands previous schema 1-5 profiles.
There is no universal recommended value or silent preset of index 30.

## Fix Ethernet automatically (internet)

The first menu choice checks the current timing with a 25 MB HTTPS download
from Cloudflare. The packet-error prompt opens the same menu after the
settings PIN check. Opening the menu, booting and checking status generate
no test traffic. Start requires confirmation that Cloudflare sees the public
IP address and that the job may request up to 256 MiB of test data. The
service accepts only a fixed source with explicit consent.

```json
{"version": 1, "action": "start", "backend": "cloudflare_https", "public": true, "consent": true}
```

The service resolves `speed.cloudflare.com` once per job, pins one public IPv4
address and binds each connection to the onboard interface and source address.
It verifies the TLS certificate and hostname, requests `/__down?bytes=N` and
rejects redirects, unexpected payloads and incomplete responses. A failed
lookup or unavailable endpoint leaves the network share and iPerf3 options
available. No other traffic source is contacted automatically.

The public repair policy below applies to HTTPS and public iPerf3. Only a
hardware CRC increase triggers a search. HTTPS requests 3.75 MB per short
screen and 25 MB per full check. Reads are paced at 10 Mbps. The service
also checks Linux TCP receive counters for sustained traffic, so draining
a local buffer alone cannot pass. The payload budget excludes network
overhead and retransmissions. The result does not certify gigabit speed.

## Test with a movie on your network

Choose a movie manually or let the settings add-on check recently played
network files and configured video sources. It accepts Kodi SMB/NFS URLs
and filesystem paths on kernel-mounted NFS, NFSv4 and CIFS shares.
The add-on matches the selected file's mount ID to the server IPv4 address
in `/proc/self/mountinfo`. It rejects local files and mounts without a usable
IPv4 address. Prefer a movie of at least 1 GB to limit the effect of cached reads.
The add-on reads through Kodi's VFS using the existing mount or Kodi's saved
credentials for a URL. It reports the running byte count
to the service with the `traffic` action. The service never sees the path or
credentials; it owns timing changes, the rollback lease and the onboard stmmac
counters, and starts with `{"action": "start", "backend": "share", "address":
"<share IPv4 or null>"}`. When an address is given, `ip route get` must use the
onboard adapter, otherwise nothing changes (`reason: not_onboard`).

Before any timing change the current timing is measured for 30 s on the share,
after waiting for the link to settle (so link-training CRC from a recent re-plug
or timing change is not counted) and up to 60 s for the share to start
delivering (a NAS may need to spin up its disks). If it shows no CRC errors and passes the rate and onboard
checks, it is kept: the job completes with `changed: false` and `kept: true`, no
search runs and the saved profiles are untouched. A working Ethernet port is
therefore never moved to another timing. Only CRC on the current timing (now, or
in the service's health window just before the job started) starts the search
below. A share that stalls or is too slow at a current timing without CRC ends
as `no_traffic` or `too_slow` with nothing changed, because that says nothing
about the timing. The one exception is a slow share right after recent CRC on
the same timing (within 180 seconds): the search then runs.

The search works down from the highest supported index to 0. It stops at
the first run of at least two adjacent clean timings in one bank of 16,
bounded on both sides by a rejected timing or the edge of the bank. If the saved timing (else
the current one) screens clean it is tried first and its neighbours are screened
outwards until both edges are confirmed. A single isolated clean timing is too
marginal to stop for; it is chosen only if the whole range finds nothing wider.
The saved, previous and current timings otherwise only break ties and choose
which timing to verify. A candidate is rejected on any CRC increase and passes
after at least 64 MiB onboard receive in 2-15 s. The middle of the window is then
verified for 30 s with zero CRC errors, at least 200 Mbit/s onboard receive and
at least 90% of the add-on's reported bytes on the onboard counters. Windows
narrower than three indices are verified twice, with the timing re-applied in
between (the driver generation must advance), and
prefer the saved timing. The result is saved as schema 5,
`kind: share_receive_checked` (receive direction only). Errors carry a `reason`:
`no_traffic` (the add-on stopped reporting or no bytes arrived), `too_slow`,
`not_onboard`, `no_timing` (every failed timing failed on CRC while the share
kept delivering data, no timing ever screened clean and no ping echoes were lost:
the only result that suggests checking the cable) or `no_clean` (also used when
some timings only lacked share data, lost ping echoes or never got a usable link,
since that cannot be blamed on the cable); all of them restore the previous timing and keep
the saved profiles. If every timing that passed its quick screen then failed the
full share check only on speed, the result is `slow_timings`, not a cable warning.
The kept current timing must
also keep the same driver index, generation and lease state during its check. A chosen
timing that is slow after the share was fast elsewhere is treated as a failed
candidate, not as a slow share. The share is never written to.

On hardware a timing that breaks the link takes about 27 s to screen (link and
DHCP recovery time out) and a good one about 14 s. A window near the top or
around the saved timing is found in a few minutes; the worst case, a full
sweep, takes about 15 minutes and up to about 17 with a verification retry. Share jobs have a
25-minute limit, inside the add-on's 30-minute share-reader limit.

LAN iPerf3 calibration first runs a 2-second download at the current timing.
If the rate is below 800 Mbit/s and there are no new or recent CRC errors,
it retries once with a 5-second download to allow for a slow start. Both
measurements count toward the traffic budget. A second slow result without
CRC errors stops the job without changing the timing. A successful retry
still requires the full 30-second upload and download checks. The retry
does not apply to the scan or to full verification.

To compare the retry with a shell test, run `iperf3 -c SERVER -p PORT -R -t 5`
on the box using the same server and port. The server sends data to the box.
Omitting `-R` tests upload instead. The service logs slow measurements with
their direction, duration, rate and sender TCP retransmissions when available.
TCP retransmissions alone do not trigger a timing change.

These initial checks run before `begin`, so a stopped server fails immediately with
`reason: unreachable` and no timing change. If that test times out, a 1 KB
iPerf3 test checks that the server still answers. A bare TCP connect is never
used, because it makes the server log "unable to receive cookie". A refused connection is `unreachable`; "server is busy"
is retried twice after 2 s without counting against the traffic budget, then
reported as `reason: busy`. A timeout or lost route at a candidate timing only
rejects that timing.

## LAN and public calibration
Use a known-good cable and gigabit switch, and preferably a wired LAN machine
running `iperf3 -s` (TCP port 5201 by default). Enter that machine's IPv4 address
and port in the dialog. LAN calibration verifies gigabit upload and download.
Entering a public iPerf3 server's IPv4 address and port requires consent
and uses the same packet checks as the automatic option. There is no built-in
server list. A LAN address always runs the full LAN calibration.
Internet congestion can make public verification inconclusive.

HTTPS repairs save schema 4 `public_error_checked` profiles with
`traffic_backend: cloudflare_https`. Existing `cloudflare_https_experimental`
profiles remain valid offline. Only the current backend can start a new job.
Schemas 1 through 5 remain offline-compatible.

Live progress reports phase, the actual zero-based timing index and candidate
position/total, verification round, elapsed time, reconnect countdown and received
payload/traffic time. Busy status never queries a driver locked during a
timing change. Cancel remains responsive and shows restoration in progress; committed
manual/factory/profile operations are not advertised as cancellable. No completion
ETA or sender/wire rate is inferred from these counters. The progress modal closes
before the result modal opens. An unchanged-current public pass leads with
**Test passed**, explicitly says no new calibration was saved, then states
**Gigabit speed not measured**. An actual accepted repair leads with
**Calibration saved**. Cancelled, inconclusive, corruption and failed outcomes
cannot use either success heading.

Calibration interrupts onboard networking and may disrupt playback/transfers.
The onboard port needs an IPv4 address; if bad timing prevents DHCP, first
configure a suitable manual address in the existing Network connection dialog.
Custom LAN/public addresses use a dedicated CoreELEC numeric modal, since the
stock Kodi IP dialog does not expose a visible Cancel button. IP octets have
Previous/Next controls; digits, Delete, OK and **Cancel** are visible. Port entry
uses the same modal with a fresh 5201 default; IP entry starts at 0.0.0.0.
Cancel and remote Back both discard entry without starting a job.
Factory-setting and previous-calibration operations acknowledge immediately
and report progress while the driver changes the timing and the link
renegotiates, rather than timing out
the UI's control socket. A successful factory reset does not promise that the
factory timing is healthy; recent corruption is reported independently.
Restoring a previous profile reports reconnecting until the gigabit link
recovers (up to 20 seconds after the timing change) and driver application is
confirmed. Failure is explicit, not a successful restore notification.
This manual restore wait does not require DHCP or run traffic tests.

LAN calibration checks the current timing with the initial download and any
slow-start retry described above. A clean pass leads to full 30-second
send and receive tests. When those pass (at least
800 Mbps, zero new CRC errors) the current timing is kept unchanged and nothing
is saved, so a working NIC is never moved to a slower setting. Only CRC errors
start the scan: in the probe, in the full tests, or in the service's health
window just before the job (then the short clean probe is not trusted and the
full tests are skipped). That health evidence only counts when it was measured
at the same timing (same driver generation and carrier-change count, so a cable
re-plug just before Start discards it) within the last 180 seconds. If the
probe or the full tests fail without CRC (too slow, timed out, or the server
stopped answering) the current timing is kept and the result is inconclusive
(`too_slow`, `unreachable` or `unverified`). CRC counters are still checked when
iperf3 times out or prints malformed output, so a probe that fails with new CRC
errors counts as corruption whatever iperf3 reports, and the scan goes ahead.
The scan covers all supported indices in separate banks of 16, prefers the
widest clean window and selects its lower midpoint when at least three indices
are clean. A one- or two-index window is also usable: prefer the current timing
if it is clean, otherwise its lower midpoint. Wider windows always win; ties
prefer the window containing the current setting.
During short scan probes, new hardware CRC errors reject the candidate without
waiting for the remaining traffic duration. Polling also covers link recovery.
The owned traffic process is terminated before proceeding. Clean-candidate
final verification still runs for its full required duration.
Early rejection saves unnecessary traffic, not link or address-recovery
time. Each setting can still require up to 20 seconds for link/address recovery;
a link that is not ready in time is reported as observed (no link, the actual
speed and duplex, or no IPv4 address yet), not as a cable fault. Status reports
`link_before`, the link at the start of the last job or control action, so the
add-on only warns about a slower link after an action that started at gigabit.
A share job without a resolved share address cannot check the share's route, so
its traffic leaves onboard health at `insufficient_traffic` rather than healthy.
A complete LAN scan can take several minutes. A coordinated AM6B+ trial took
about 12 minutes including both narrow-window verification rounds. The pre-test
dialog states that estimate and the 25-minute policy limit. No recovery
or verification gate is shortened merely to make the progress bar finish sooner.

After a CRC-triggered scan, each candidate is checked for download first.
A failed download skips the 30-second upload at that timing. The initial
full check of the unchanged timing still runs upload first.
Wide windows require 30 seconds in each direction. Narrow windows require two
complete 30-second bidirectional rounds, with the timing re-applied between rounds.
Every round must pass; narrower demonstrated timing margin is displayed
separately from measured Ethernet health, not as corruption or unverified health.
LAN readiness captures an available onboard IPv4 after each timing change,
including between narrow-window verification rounds. DHCP need not restore its
old address. Source/route/counter identity remains strict within each measurement;
an address change during traffic is still inconclusive, never a clean result.
Saving requires at least 800 Mbps both ways,
zero new CRC errors and actual onboard interface byte growth. TCP
retransmissions are recorded but not rejected: in the receive direction they
are counted by the server's sender, and a healthy Linux sender retransmits
during slow start. Older daemons reject saved profiles with nonzero
retransmissions, so after a downgrade such a profile is ignored until
recalibrated.
If no timing passes the scan the result says why: `too_slow` when the server
(or the current timing) was below 800 Mbps; the message says the server or the
network path may be slower than gigabit unless this job already measured a
gigabit reference, and also says when the current timing
showed packet errors (then only other timings' speeds count; nothing can be
chosen without a fast enough timing), `link` when the current timing showed
packet errors but some other timings never got a usable link,
`no_timing` (check the cable) only when the current timing and every other
scanned timing that got a usable link failed on CRC (if CRC was seen but other
timings got no usable reply from the server, the result is `unreachable`), `no_window` (current timing kept) only when the current
timing was clean in every test, otherwise `unreachable`. A link that is not
1 Gb/s full duplex before an internet test starts is reported as observed.
Failed 30-second verification is `unverified` with neutral
wording; a reached time/traffic limit is inconclusive (`budget`).
A current timing that failed its full tests on CRC is excluded from verification
even if its 2-second scan probe was clean. When the current timing is factory
(raw -1), the explicit DT default index is still scanned and can be chosen: the
factory registers captured at boot need not equal that index. If iperf3 times out
and the link or address is lost while checking for CRC, only that timing is
rejected; the job continues.
Verification failure removes that candidate and recomputes the remaining clean
windows. Up to two verification attempts run while the budget allows.
If a full traffic check detects new hardware CRC errors, one additional
distinct candidate may be tried. The entire verification for the new window
must fit the remaining budget, including both rounds for a narrow window.
If the budget runs out after a failed attempt, the result is `unverified`
and identifies the last timing tested, the failed check and its cause. No verified candidate or insufficient server
capacity means **no new saved profile**; previous timing/profile are retained.
Server refusal, identity/route/counter-reset errors and cancellation still abort
without trying to hide inconclusive measurements.

Public repair first checks the current setting at 10 Mbps for 20 seconds,
about 25 MB. If no CRC corruption is observed, it does not change or save timing.
Only measured hardware CRC triggers a temporary, guarded timing search over
the supported indices. Receive screens last two seconds on drivers with 64 timings
and three seconds on older drivers. Corruption ends a screen early. A promising candidate must then pass two complete
20-second receive checks, with the timing re-applied between them. Each full check needs
at least 20 MB, 18-21 seconds, an actual 8-12 Mbps receive rate, zero CRC, and matching
onboard interface/source/index/generation evidence. Public congestion, busy
servers, timeout, low traffic and link/identity changes are
inconclusive: they do not reject timing and cause restoration rather than retries.
The first repeatedly verified candidate is automatically saved, with an explicit
reduced-evidence profile type; this does not certify gigabit throughput.
After each timing change, recovery waits for both gigabit carrier and an available
onboard IPv4 address, allowing DHCP to recover without forcing its old address.
The service waits for the link to settle before taking a fresh CRC baseline
so that link training does not reject a candidate. A candidate's
DHCP/link timeout is inconclusive, not corruption or a clean result. The job
restores the original timing, positively rechecks its carrier, IPv4, identity,
driver generation/application and onboard route, then leases that proven
starting state again before trying the next untested candidate. Failed original
recovery aborts; server, route, identity, counter and lease failures remain fatal.
Recovery consumes the existing wall budget and does not refund payload reservations.
A valid same-device previous profile can prioritize a candidate, but it still
requires fresh screening and both full verification rounds. First-time users
without that hint use the same bounded search and recovery path.
Release-default runtime state is distinct from an explicitly selected timing.
In particular, the vendor's default index 0 can retain a DT/inherited delay;
explicit index 0 sets delay 0. A fresh-device search therefore still tests explicit 0
when the original runtime state is release-default rather than a selected index.

The bounded receiver stops at each duration or requested payload and independently
enforces 32 MiB per attempt. The whole job reserves full next-attempt payloads
before starting, including both final rounds together, with a 256 MiB hard payload
budget and 20-minute wall deadline. An initial check, up to 64 short screens and one
two-round verification request at most 235 MB. Early corruption often uses less.
Reservations still count failed/short attempts, so late failures cannot bypass
the budget. Control messages are separately bounded.
TCP headers, retransmissions and unrelated interface traffic are not test
payload. A failed or cancelled repair restores the original runtime setting and
profile state. Passing an unchanged current setting does not authorize saving.
Public evidence cannot turn live health green by itself. Too little traffic, a server that
ignores the rate, unsupported protocol/authentication, and changed link/source
or generation are reported honestly.
LAN jobs allow 320 seconds of traffic and 48 GiB including the initial probe and any retry.
With all 64 timings available, the extra 32 probes add 64 seconds and 16 GB
to those limits. The wall deadline stays the same.
This covers the probe, a full scan and two narrow
attempts, or the probe, the full current-timing tests, a full scan and
verification attempts while the budget allows. Full verification rounds must fit the remaining budget before starting
a candidate; otherwise the result is explicitly inconclusive (use a LAN peer).
Jobs have a 1500-second policy deadline as well as connection/command deadlines.
There are no scheduled public tests.
No alternate IP, port or server is silently tried on failure. Refused,
unavailable and unsupported-protocol errors are explicit; a busy LAN server
("the server is busy running a test") is retried twice before being reported.
Scan progress and cancellation stay responsive during timing changes; traffic
probes wait for an available onboard link/IPv4 after each change.
Factory-setting/profile transactions already in progress are not cancellable;
closing their progress UI does not undo an acknowledged driver/storage change.

Profiles live in `/storage/.config/ethernet-calibration/active.json` and
`previous.json`, covered by the existing user-configuration backup. They contain
hardware/backend identity and verification evidence, not server addresses.
Existing schema 1 LAN profiles retain their full bidirectional acceptance policy.
Schema 2 and 4 `public_error_checked` profiles require two measured receive rounds and
distinct driver generations (timing re-applied between rounds); they cannot masquerade as LAN gigabit profiles.
All types apply offline at boot through the same guarded driver interface.
Public saves keep a previous LAN profile when replacing a public profile (unless
the new timing equals the LAN timing, which then is no distinct fallback), and
clearing a public active profile also retains validated previous LAN history.
An invalid active document is not promoted over verified previous history.
Clear does not modify either slot before the driver accepts release-default
timing. Later storage failure restores both original slot bytes and runtime.
Failed save acceptance restores both profile slots byte-for-byte, including
original serialization rather than reconstructed JSON.
The boot service validates and stages a compatible profile before ConnMan.
Boot validation checks stored evidence/schema and adapter compatibility only;
it does not run traffic tests, contact a server or require an IPv4 address.
Server availability and speed-test throughput never gate normal startup.
The driver applies it after PHY initialization and before traffic, on every
open and resume. Profiles survive ordinary upgrades without modifying DTBs.
An incompatible profile stays inactive and requires recalibration; an unreadable
profile within the 64KiB profile limit is reported and can be explicitly cleared
in the UI. An oversized file is refused before any driver/slot change; it requires
an independent backup and manual removal rather than an unbounded rollback read.

Recent health uses traffic/error deltas, not lifetime CRC totals or the mere
existence of a profile. A health window that began within 5 seconds of link-up,
a timing change or a cable re-plug is discarded as link training, not corruption,
so the first result after link-up takes one extra sample (about 5 seconds).
A green "No recent packet errors" indication requires
64 MiB received in a 60-second window; it is not a throughput certification.
Successful LAN verification seeds that window with its actual receive
traffic, so the result is visible immediately. Once measured, the green verdict
stays, with the time it was last measured, until a health window actually shows
CRC errors. Quiet or low-bitrate periods, counter resets, driver generation,
adapter identity and link changes restart the window but do not clear it, and it
is kept in `health.json` beside the profiles so it survives restarts and reboots
(rewritten at most every 10 minutes while traffic keeps refreshing it). CRC in a
health window, or at the running timing during a calibration job (only in a
measurement taken after the link settled and without a link drop since the job
began), replaces it with a retained "packet errors" verdict, also with its time, that likewise survives quiet periods and restarts
until a later window is green again. A completed public repair, or a share job
that could not route to the share, clears that error verdict because the job
already re-measured the link. CRC seen only at trial timings during a scan
changes neither verdict. A failed write is retried about once a minute (logged
once) and never leaves an older green verdict on disk. While the cable is unplugged the row
shows no link, then returns to the retained verdict. "Not enough traffic"
appears only while there is no retained verdict. Calibration
decisions use only the live window, never the retained verdict. The separate last-test row retains validated saved speed evidence,
not a certification of the current link. Public profiles instead show their
error-checked type and "Gigabit speed not verified", without invented upload/
download speeds or immediately green health. Status is sampled on request and
refreshed in place while the Network settings page is visible, without requiring
navigation away and back or rebuilding the selected row.
The refresher retains Python-owned status items created with the menu; page
rebuilds invalidate that registry. It never borrows native list/selection items
from the polling thread, avoiding invalid item pointers during navigation.
Each settings lifecycle owns a separate stop event and worker; rapid reopening
does not reuse a worker already committed to exiting. A stopped worker discards
a delayed status response rather than overwriting the new lifecycle's rows.
Pressing OK on these informational rows is a no-op: it preserves focus and
selection rather than navigating or opening another dialog.
A recovered link clears a stale "No gigabit link" indication on the next
sample; fresh traffic is still required to establish health for the first time.

The service uses a root-only local Unix socket, not a network listener. The
kernel's root-only `ce_calibration` ABI guards board/PHY/mode identity and
rejects unsupported indices. Temporary scan settings have a renewable
10-second driver rollback lease. Cancellation, worker death and unsuccessful
verification restore accepted timing. Power loss uses only atomically written,
fully verified profiles at the next boot.
An entered watchdog callback rechecks the current expiry after acquiring RTNL,
so it cannot roll back a renewed or newly begun lease. While the interface is
running, timing changes are written in place (as on a link-speed change), without
tearing down the DMA rings; while it is down, the timing is staged for the next
open. Resume reopens through the checked path after NAPI/device attachment is
balanced. If that reopen fails (for example a transient allocation failure), the
driver quietly retries a few times, then every 5 seconds and finally every
minute; the interface is not left administratively down, and ethtool queries
return busy until it reopens. A timing command during that wait is applied by
the retry; if the retry fails, the command is refused and not left staged.
This checked resume path is gated on the registered calibration callback;
other adapters retain their vendor resume path.
The vendor index selects the MAC delay tap modulo 16. Indices 16–47
invert the gigabit clock. Indices 32–63 also enable the RTL8211F's 2 ns
receive delay. For example, 39 uses the same MAC timing as 23 with the PHY
delay enabled. The factory index remains the default.

The driver checks the expected PHY delay before applying a candidate.
Unexpected RX or TX delay on open causes a fallback to factory timing and
the status reports the refused index in `rejected`. When changing RX banks,
the driver reads back the new delay before programming the MAC. Rollback
restores the original delay and register page. If that fails, the watchdog
keeps the lease and retries. Register readback alone cannot establish
that a timing is reliable under traffic.

The initial backend recognizes only `g12b_AM6b_b4g`. Its vendor DT omits
`phy-mode`; the driver preserves that known legacy interface representation
instead of changing unrelated platform behavior, while validating the actual
PHY delay bits. Explicit unsupported modes and other board variants are rejected.

For focused policy/controller tests on Linux:

```sh
python3 -m unittest discover -s projects/Amlogic-ce/devices/Amlogic-ng/packages/sysutils/ethernet-calibration/tests
```

The HTTPS tests use the `openssl` command and a loopback TLS server. Two
full downloads take about 40 seconds. No public test server is contacted.

The actual-C host regressions additionally require `cc` and
`CE_CALIBRATION_KERNEL_SOURCE` pointing to a kernel tree with the calibration patch.
`CE_CALIBRATION_REFERENCE_SOURCE` can point to the previous native tree for
negative controls. These tests simulate RTNL interleaving and NAPI/admin state;
they do not replace coordinated driver or suspend/resume hardware validation.

The NG package patches apply to the `pannal/service.coreelec.settings` and
`pannal/linux-amlogic` sources that the build fetches. The addon patch includes focused Kodi-client
tests runnable with its existing unittest harness. Before release, coordinate
on-box validation of the local UI, all cancellation/lease paths, cold boot DHCP,
suspend/resume, and an ordinary update that replaces the DTB. Do not install or
reboot a shared device without coordination.
