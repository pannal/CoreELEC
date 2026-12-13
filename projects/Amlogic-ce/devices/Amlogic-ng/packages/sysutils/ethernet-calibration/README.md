# Native Ethernet calibration

This package backs **Settings > CoreELEC > Network > Fix Ethernet**.
Initial support is the verified AM6B+ onboard G12B/RTL8211F combination.
Network shows Ethernet health, one compact Ethernet timing row, and the
Fix Ethernet action. Timing distinguishes factory (raw -1, effective index
0), applied versus saved indices, temporary settings, pending and failure.
Focused timing help describes saved evidence, including manual/unverified and
public/no-gigabit limits. Neither saved timing nor manual entry implies health.

**Set Ethernet timing manually** accepts indices 0-31, including 0, through the
visible-Cancel numeric dialog. It is available only inside the calibration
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

The settings add-on reads a large video from the user's own SMB/NFS share
through Kodi's VFS
(read-only, with Kodi's saved credentials) and reports the running byte count
to the service with the `traffic` action. The service never sees the path or
credentials; it owns timing changes, the rollback lease and the onboard stmmac
counters, and starts with `{"action": "start", "backend": "share", "address":
"<share IPv4 or null>"}`. When an address is given, `ip route get` must use the
onboard adapter, otherwise nothing changes (`reason: not_onboard`).

The search screens from 31 down to 0 and stops at the first bounded clean
window: two or more adjacent clean timings within one half (0-15 or 16-31) whose
edges are a rejected timing or the edge of the half. If the saved timing (else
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
`not_onboard` or `no_timing`; all of them restore the previous timing and keep
the saved profiles. The share is never written to.

On hardware a timing that breaks the link takes about 27 s to screen (link and
DHCP recovery time out) and a good one about 14 s. A window near the top or
around the saved timing is found in a few minutes; the worst case, a full
sweep, takes about 15 minutes and up to about 17 with a verification retry. Share jobs have a
25-minute limit, inside the add-on's 30-minute share-reader limit.

LAN iPerf3 calibration now opens a 3-second TCP connection to the server on the
onboard adapter before `begin`, so a stopped server fails immediately with
`reason: unreachable` and no timing change.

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

LAN calibration scans timing indices 0-31 in separate inversion banks, prefers the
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
a complete LAN scan can take several minutes. A coordinated AM6B+ trial took
about 12 minutes including both narrow-window verification rounds. The pre-test
dialog states that estimate and the 25-minute policy limit. No recovery
or verification gate is shortened merely to make the progress bar finish sooner.

Wide windows require 30 seconds in each direction. Narrow windows require two
complete 30-second bidirectional rounds, with the timing re-applied between rounds.
Every round must pass; narrower demonstrated timing margin is displayed
separately from measured Ethernet health, not as corruption or unverified health.
LAN readiness captures an available onboard IPv4 after each timing change,
including between narrow-window verification rounds. DHCP need not restore its
old address. Source/route/counter identity remains strict within each measurement;
an address change during traffic is still inconclusive, never a clean result.
Saving requires at least 800 Mbps both ways,
zero new CRC errors/retransmissions, and actual onboard interface byte growth.
Verification failure removes that candidate and recomputes the remaining clean
windows; at most one alternative is attempted, with the verification strength
required for its remaining window. No verified candidate or insufficient server
capacity means **no new saved profile**; previous timing/profile are retained.
Server refusal, identity/route/counter-reset errors and cancellation still abort
without trying to hide inconclusive measurements.

Public repair first checks the current setting at 10 Mbps for 20 seconds,
about 25 MB. If no CRC corruption is observed, it does not change or save timing.
Only measured hardware CRC triggers a temporary, guarded timing search over
supported indices 0-31. Candidates get three-second receive screens; corrupt
candidates terminate early. A promising candidate must then pass two complete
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
budget and 20-minute wall deadline. An initial check, all 32 short screens and one
two-round verification request about 195 MB; early corruption often uses less.
Reservations still count failed/short attempts, so late failures cannot bypass
the budget. Control messages are separately bounded.
TCP headers, retransmissions and unrelated interface traffic are not test
payload. A failed or cancelled repair restores the original runtime setting and
profile state. Passing an unchanged current setting does not authorize saving.
Public evidence cannot turn live health green by itself. Too little traffic, a server that
ignores the rate, unsupported protocol/authentication, and changed link/source
or generation are reported honestly.
LAN jobs allow 320 seconds / 48 GiB, sufficient for a full scan and two narrow
attempts. Full verification rounds must fit the remaining budget before starting
a candidate; otherwise the result is explicitly inconclusive (use a LAN peer).
Jobs have a 1500-second policy deadline as well as connection/command deadlines.
There are no scheduled public tests.
No alternate IP, port or server is silently tried on failure. Busy/refused,
unavailable and unsupported-protocol errors are explicit.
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
existence of a profile. A green "No recent packet errors" indication requires
64 MiB received in a 60-second window; it is not a throughput certification.
Successful LAN verification seeds that window with its actual receive
traffic, so the result is visible immediately. Idle traffic ages out normally.
Counter resets, driver generation, adapter identity and link changes invalidate
the window. The separate last-test row retains validated saved speed evidence,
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
sample; fresh traffic is still required to establish current health.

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
If the PHY reports its own receive delay when the interface opens, a saved timing
is not used: the factory timing is applied, the open still succeeds, and status
reports the refused index in `rejected` (-1 when nothing was refused). Settings
explains this and offers clearing the saved timing.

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
