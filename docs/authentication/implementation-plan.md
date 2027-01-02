---
plan_key: arbiter-authentication
slice_convention: hierarchical-v1
slice_inventory: {"executable": false, "path": "slices.json", "sha256": "8e5bb8fef9b904f13038f5cafc8e422a6b3465bf91a65c5302ec65599224f365"}
---

# Authentication: milestone 3 implementation design

## Scope and baseline

This plan covers milestone 3 only: native transport, live grants and denial.
The owner limited it to that scope on 2026-12-25 (D106). Milestones 4–11 are
listed in the [roadmap](roadmap.md). Each needs its own reviewed design before
work starts. Their detailed 2026-12-22 draft is archived and has no authority.

Use standard Uvicorn and asyncio, and keep end-to-end native encryption (D105).
There is no separate listener and no socket-read gate. This revision changes
R12, R16, B3, the plan and the inventory. No earlier review transfers to it.

The source baseline is main `fb2b2cc40a20383e1cb9042f1c1cea8734cca1a7`
(2026-12-21). The previous baseline was `b3d95554`. The later commits change
Python support, packaging metadata, CI, website tooling, SMTP reply references
and skill text. They change no authentication, carrier, HTTP or artifact module.
The plan paths they touch are `.github/workflows/ci.yml`, `README.md`,
`server/pyproject.toml`, `server/tests/unit/test_arbiter_suite_package.py`,
`skill/SKILL.md` and `website/docs/plugins/smtp/behavior.md`. Re-read those
files before editing them.

The fixed-control extraction `86554fc945fb6ecad821099a4faf3e71cddc8fa9` has not
landed. See the foundation gate below. Exclude the sibling streaming draft.
Repeat affected review if landed main drifts from this baseline.

The governing [requirements](requirements.md) SHA-256 is
`847e37367badbb7eed3075c1f6e955f5c5f184c026d06b0671cdd4556256e593`.
The governing [high-level design](high-level-design.md) SHA-256 is
`e008f169d133d1ae3330a95973e11be333df0d865d649d0c807c6c3249a75079`.
The owner accepted the access commands of the HLD on 2027-01-02. This plan makes no
claim of owner acceptance of other public commands, delivery authorization, security
approval or readiness.

## Order, accountability and foundation gate

[Overview](overview.md) renders the [ordered inventory](slices.json). It holds
104 records: the 82 issued records and 22 new milestone 3 children. Issued IDs,
parents, roles, display and intent are unchanged. Inventory state records
planning only. It never records delivery progress. A later reviewed amendment can
add a file to a planned child, as it did for 3.5.1.1.

- The 13 pending milestone 3 entries are replaced by 17 of the children below.
  3.5.3 and 3.5.4 were added later under 3.5. So were 3.5.5, 3.5.6 and 3.5.7, which
  build the access model that the owner accepted. Work them in the order of the table,
  before 3.5.3.
- The 38 issued milestone 4–11 leaves are removed. No campaign owned them.
  A later design uses fresh child IDs under the retained milestone parents.
- The 38 unissued milestone 4–11 children from the earlier draft are dropped.
- 2.10.1–2.10.4 are merged. They stay `planned` only because the inventory
  format requires planned work to depend on planned entries. Delivery evidence
  proves their completion, never this state.
- 3.1.1.1 stays `planned` for a different reason. The stopped campaign owns it
  and completed it at `3ec1874f`. Completed work cannot be retired, and
  admission refuses to select an ID that another campaign already owned.

**Foundation gate.** The code from 3.1.1.1 lands as a separate baseline change
that the owner must authorize. The structural preflight cannot check it, so
3.1.1.2.1 must. Its admission evidence records:

1. the exact landed revision and its changed paths and modes, compared with the
   path list of 3.1.1.1;
2. fresh general and security review results for those landed bytes;
3. test results, intervening changes and owner sign-off; and
4. proof that 2.10.4 is complete.

Check the record before admission and again before first work. Stop if it is
missing, stale or names other paths. 3.1.1.2.1 then verifies the landed code
independently and fixes accounting in the existing consumer.

A linked takeover must name all 13 pending original IDs in owning order. Keep
the original chain, findings, attempts, reservations and receipts. The proposal
selects the first 14 rows below, through 3.6.2.1, so that the selection ends
with the main denial behavior. Carry 2 of 36 work items, 1 of 46
reconciliations and 5 of 10 convergence attempts. The remaining rows need
separate selection. 3.5.1.1 and 3.5.3 to 3.5.7 change no production access, so they
can precede the cutover decision described below. 3.5.2.1 and 3.7.1 need that
decision.
Nothing here resets a budget, transfers a review or restarts work. Require
owner approval of the plan, one named delivery owner, a fresh runtime and
successful locked admission before work.

## Milestone 3 forecast

Each row shows authored additions plus deletions against its own predecessor.
The estimate assumes reuse of the pump, existing parsers, worker pools and
peer fixtures. It includes changed tests and handwritten CI. The widest
uncertainties are application flow control, migration and export closure.
The ranges include adapter instrumentation, real upgrade tests,
current discovery schemas, the fixed receipt barrier and both IMAP exports.

| Issued group | New ID | Deliverable | Code | Tests and CI | Total |
| --- | --- | --- | ---: | ---: | ---: |
| 3.1.1.2 | 3.1.1.2.1 | Shared byte accounting | 115–185 | 225–350 | 340–535 |
| 3.1.1.2 | 3.1.1.2.2 | Receive and upgrade handoff | 235–370 | 330–520 | 565–890 |
| 3.1.1.2 | 3.1.1.2.3 | Private streaming and shutdown | 180–300 | 420–625 | 600–925 |
| 3.1.2 | 3.1.2.1 | Strict ordinary server peer | 185–280 | 305–440 | 490–720 |
| 3.1.3 | 3.1.3.1 | Go client connection | 205–310 | 420–630 | 625–940 |
| 3.1.4.1 | 3.1.4.1.1 | Bounded one-request HTTP | 200–310 | 280–435 | 480–745 |
| 3.1.4.1 | 3.1.4.1.2 | Ordinary lifetime and receipt deadline | 115–200 | 250–390 | 365–590 |
| 3.2.1.1 | 3.2.1.1.1 | Live schema, startup and enrolled list | 250–400 | 345–555 | 595–955 |
| 3.2.1.1 | 3.2.1.1.2 | Live denial and fixed receipts | 230–370 | 380–580 | 610–950 |
| 3.2.2 | 3.2.2.1 | Grants, contact and dispatch | 255–385 | 365–545 | 620–930 |
| 3.3 | 3.3.1 | Discovery and direct access | 210–325 | 380–560 | 590–885 |
| 3.4 | 3.4.1 | Plugin context and artifact closure | 240–345 | 390–540 | 630–885 |
| 3.6.1 | 3.6.1.1 | Cross-connection denial | 180–285 | 345–495 | 525–780 |
| 3.6.2 | 3.6.2.1 | Final write barrier | 150–250 | 315–450 | 465–700 |
| 3.5.1 | 3.5.1.1 | Active enrollment in CLI | 150–235 | 435–675 | 585–910 |
| 3.5 | 3.5.5 | Policy on the grant | 280–400 | 400–650 | 680–1,050 |
| 3.5 | 3.5.6 | Client names and the clients commands | 420–640 | 700–1,000 | 1,120–1,640 |
| 3.5 | 3.5.7 | Setup and enroll commands | 230–370 | 420–680 | 650–1,050 |
| 3.5 | 3.5.3 | Closed files for every plugin | 60–130 | 160–270 | 220–400 |
| 3.5 | 3.5.4 | Permission and shutdown edges | 130–220 | 290–450 | 420–670 |
| 3.5.2 | 3.5.2.1 | Atomic cutover | 210–310 | 445–650 | 655–960 |
| 3.7 | 3.7.1 | Installed end-to-end evidence and public pages | 130–230 | 365–580 | 495–810 |

The 22 proposed PRs total **12,325–18,920** authored changed lines.
3.5.5 is measured on a working draft.
Re-estimate 3.1.1.2.1–3, 3.1.3.1, 3.1.4.1.1–2, 3.2.1.1.1–2, 3.2.2.1, 3.3.1,
3.5.1.1, 3.5.6, 3.5.7, 3.6.1.1 and cutover against the actual predecessor before selection.
Include client diagnostics and combined capacity tests. Keep the authorization test with the
first real token integration at 3.2.2.1. Exclude foundation landing, separate
CI repairs and later review fixes from the forecast. Count actual fixes against
the cap before submission.

The earlier 13-cut plan and native LLD are historical. Their exact text is in
version control at the baseline revision, in this file and
`milestone-3-lld.md`. Never combine their rows or approvals with this plan.

## Order, scope and size rules

Each leaf in `slices.json` names its complete ID, concrete title, consumed result,
scope, exact implementation/test/document paths, prerequisites and focused
completion check. Shared contracts and parent acceptance below also apply to
that leaf when first consumed. Public activation is deferred until its complete
boundary is safe; internal foundations always have an executable real consumer.
No empty framework, permissive placeholder, new policy engine or test-only
production authorization is permitted.

Display estimates mean **incremental final delivered nonblank physical lines**:
production and tests are separate; comment-only lines are excluded; physical
multiline statements and docstrings count. Shipped configuration, package data
and instructions count as production by role, not extension. Test-only helpers,
generators and integration drivers count as tests. Development design documents,
static fixture data, generated files, locks and dependencies are separate.
The milestone 3 churn forecast includes handwritten CI in its test column. No hour/day conversion is used.

The original **1,000 authored changed code/test-line maximum per PR** remains,
counting additions plus deletions across both languages, code motion and
handwritten fixtures. For 3.5.1.1 and for 3.5.3 to 3.5.7 the owner replaced it by about
750 changed production lines, and tests do not count. Admission of these cuts uses that
measure. The approximate 600-line
target is flexible. Final-content
estimates are not this edit-churn measure. The milestone 3 forecast allows for motion, replacements and comments. Recheck against the
actual predecessor before work. If evidence invalidates a cut, revise its affected
design and admission before implementation; do not remove tests or hide a split.
Relevant release fragments/help belong to their owning cuts. Development-only
planning changes do not require a published-package news fragment.

## Shared engineering contracts

Reuse `authority.py`, the existing private instance lock, SQLite authority DB,
`agent_enrollments`, `enrollments.prepared`, private file primitives and local
OS control. Keep original prepared bytes and opaque approval revision immutable.
Live revisions are monotonic. Extend existing workers, carrier and HTTP
admission rather than add another executor, permission cache or operation engine.
Server source stays under `server/src/arbiter_server`; Go under its existing
`internal` packages. Proposed filenames identify ownership; do not create a
module solely because a slice has a name.

All new wire messages use version 1 with purpose, exact IDs, an expected
authority value and bounded payload. Live-state controls bind the live revision,
except the local commands described below.
Encode canonical UUIDv4 strings and unpadded canonical Base64url for binary
fields. Reject duplicate JSON fields, extra fields unless an explicit versioned
extension permits them, trailing input, wrong types, non-finite numbers and
oversize encodings before expensive work. Comparison and commit recheck occur
in the same live writer.

A mutation whose lost result must be recovered over the network, such as
enrollment activation, has a stable random operation ID and expected authority
value. Exact completed retries return the original bounded result after verifying
the request/key context; conflicting reuse fails. Retain one latest result per
purpose/enrollment. Supersession retains necessary history but cannot
resurrect authority. Bounded authenticated receipt
retrieval, rather than replaying the original operation, resolves a lost result.

The rules in the previous paragraph do not apply to local `deny`, `grant add` and
`grant remove`. Those commands are idempotent by their exact target, so repeating
one never has a second effect. A repeated `grant add` still needs a configured
account: if the account was removed from the configuration, it is refused and the
stored grant does not change. They need no operation ID, expected revision or retained result.
They read and advance the live revision inside their own reserved transaction, so
a concurrent grant change never makes a denial stale. A contact refresh uses its
own conditional update below.

Ordinary plugin mutations and consuming GETs are never automatically repeated.

Keep Python 3.11–3.15, Go 1.24 and the current Linux/macOS/Windows x64/arm64
support matrix. Existing pins are `pyOpenSSL==26.2.0`, `cryptography>=42,<49`
and Gorilla WebSocket 1.5.3. Milestone 3 adds no cryptographic dependency.

Reserve application work before native crypto or copying. Run blocking work
off-loop through bounded existing owners. A canceled waiter never releases
actual thread or crypto ownership. No unbounded background queue is allowed.

## Milestone 3 — native transport, live grants and denial

The following contracts refine R10–R14 and R26. The access commands have the form that
the owner accepted in the HLD. [Clients and grants](#clients-and-grants) says how they
are built. It governs where other text about 3.1.1.2.1 to 3.6.2.1 describes the
commands, the grants, the policies or the Sent copy that those cuts delivered. Ordinary
native requests retain existing HTTP shapes. Their anonymous predecessors close at the complete cutover.

### One ordinary channel and one active enrollment

The outer carrier is a binary WebSocket at `/api/v1/native/api`. Ordinary inner
TLS is exactly TLS 1.3 with ALPN `arbiter-native-v1`; the existing fixed control
endpoint keeps `arbiter-control-v1` and never reaches ASGI. Pairing remains Noise.
Disable compression, TLS tickets/resumption, early data, HTTP/2, pipelining and
redirects. Use one HTTP/1.1 request per inner connection, then close. This is a
simple subset of the HLD's one-in-flight rule and needs no connection pool or
operation replay protocol.

Every command uses the active enrollment of its client configuration directory. A
private file, `enrolled/active`, holds its selector. Enrollment replaces that file
atomically, and only after its durable promotion. No option, configuration key or
environment variable of an ordinary command names an enrollment. Without an active enrollment it fails
before it dials and says what to run. Never scan for a first identity or derive
authority from a URL. Changing `url=...` changes location only. Loading the active record fixes the
expected server ID, remembered server authority and exact access key for this
logical request. Another server's record cannot authenticate a redirected URL.

Reuse the strict stored-record decoder from portable enrollment with a distinct
`LoadNativeIdentity` validator. Accept only final `enrolled/` native-owned state,
validate current server authority, exact access profile/IDs/key correspondence and
complete receipt/promotion. The portable leaf is historical enrollment evidence;
its later expiry is not ordinary access authority. Never accept portable proof,
prepared-only state or a lifecycle time exception as ordinary authentication.
Rotation and owner recovery are later milestones, not an authentication retry
added here.

Go's existing WebSocket `net.Conn` adapter carries `crypto/tls`. Verify the exact
remembered server authority, server-role SAN/ID, validity, key usage, EKU and
critical extensions before returning the stream. `GetClientCertificate` requires
the per-connection expected-server-verified marker before it supplies access
credentials. Do not put enrollment IDs, account names, application headers,
cookies, proxy authorization or nonces in the outer request. The dedicated native
outer dial may tolerate unverified carrier HTTPS; general/browser constructors
do not inherit that exception. Reject outer redirects and inherited proxy auth.

Return the verified inner connection from standard `http.Transport.DialTLSContext`.
Set `DisableKeepAlives`, disable HTTP/2 and proxy use, and reject all redirects in
the owning `http.Client`. Retain existing `TimeoutTransport` around that standard
transport; do not build a custom HTTP RoundTripper or duplicate phase timers.
The original connect budget covers outer TCP/HTTPS, upgrade and inner handshake.
`GotConn` means inner verification completed. API response time, plugin overrides
and download header/idle-progress time keep their current semantics. No phase,
reconnect, ping or wrapper restarts a logical deadline. No automatic retry after
request submission, uncertain result or consuming artifact GET.

### Shared bounded carrier and TLS stream

The isolated foundation extracts fixed-control ownership and the pump.
It retains cumulative fixed-control limits and does not implement ordinary
streaming. 3.1.1.2.1 must charge the held input, pending worker chunks,
fragments, coalescing and live copies at both WebSocket admission checks
before allocation. Trace instance-held buffers in the test oracle. Block a
partial BIO write while admitting the next frame. Check exact boundaries,
one byte over, cancellation and the real bounded Go peer. A closed carrier
leaves the connection registry immediately. Its lease and capacity slot wait
for the actual worker. Correct that distinction in the extraction notes.
Ordinary TLS uses bounded queues on the existing owner. Serialize every
memory-BIO operation in the existing bounded crypto pool, including handshake,
read, write, outgoing BIO drain and teardown. Handle partial writes, `WantRead`
and `WantWrite`; do not assume one send consumes one buffer. No OpenSSL private
API, TLS-record parser or new cryptographic dependency is needed.

Python ordinary TLS requires a client certificate. Verify its exact server-issued
access profile and remembered server IDs in the crypto worker. The resulting
immutable candidate identity is not yet an authorized caller: live enrollment,
accepted key, denial, inactivity and grants are checked through the coordinator
before ASGI admission. Portable and cross-server certificates fail even with a
generic valid clientAuth chain. No caller is reconstructed from HTTP headers,
outer TLS or WebSocket metadata. Expose only the server's selected ordinary leaf.
Load and check that leaf for each connection, as fixed control does today, never
once at startup. Keep owner issuer and lifecycle-control trust selection separate.

Use the existing `arbiter.limits.native_transport` settings for native work.
Apply the following limits at the application boundary.

| Owner/resource | Limit and release condition |
| --- | --- |
| Native carrier | 16 shared by pairing, fixed control and ordinary; reserve before upgrade, no wait queue. Release after stream cleanup and every actual crypto/plugin owner ends. |
| Handshake/crypto | Four concurrent bounded crypto workers for every native carrier; refuse only a new handshake when they are busy, as defined under *Crypto worker admission*; 10-second handshake deadline, 256-KiB cumulative ciphertext each direction, 32-KiB chain cap. |
| Native application queues | Apply `max_buffered_bytes` (256 KiB per direction by default) to data staged by Arbiter. Stop producing when full and resume after drainage. |
| WebSocket | Binary only, no compression, at most 64 KiB per message including fragmentation; existing byte/time control-frame limiter. |
| HTTP | 32-KiB header section, one request, 1-MiB configured operation-body ceiling; reserve actual operation work before pulling body data. |
| Request receipt | Server-owned absolute 30-second default from inner TLS completion through complete headers/body; configurable positive `arbiter.limits.native_transport.request_receive_timeout`. Fragments/pings never restart it. |
| Operation work | Existing configured eight actual blocking workers. A canceled waiter does not release a running worker or its carrier. |
| Client transfer | No limit exists today and milestone 3 adds none, because the native client refuses every artifact download. Milestones 7–8 add the four-per-process limit with the encrypted downloads. |

**Crypto worker admission.** Today a full pool refuses every step and closes
the carrier, so new handshakes could end an established stream. 3.1.1.2.3
changes that rule for pairing, fixed control and ordinary carriers:

- Refuse a new handshake at once when four handshakes are active, all four
  workers are busy or another carrier's step is waiting. A handshake is new
  until its first crypto step starts.
- After that first step, a carrier's next step waits for a free worker in
  arrival order. Each carrier has at most one waiting step, so at most 16 wait.
  The step belongs to admitted work, so this is not the queue for new work that
  R12 forbids.
- The wait counts against the carrier's existing deadlines. If one expires, abort
  that carrier as today. Cancellation and shutdown remove the waiting step.
- Recheck the lease, and for output the token, after the wait.

Use Uvicorn’s existing asyncio transport and guarded HTTP protocol. Keep
the cumulative native handshake and fixed-control limits. A long ordinary
stream can transfer more than 256 KiB. Apply backpressure to the bytes
waiting for a consumer, independent of the total transferred.

Bound header assembly, fragmented messages and queued chunks.
Account for Arbiter-owned copies, including a chunk held
by a worker after cancellation. Process one WebSocket message at a time
and feed the inner TLS pump in chunks up to 16 KiB. Drain output before
feeding more input. Keep post-handshake client authentication and
renegotiation disabled. The admitted operation body has its own 1 MiB limit.

For ordinary streams let Q be `max_buffered_bytes`. Reserve space before
copying. Staged data, including simultaneous copies and worker-held chunks,
must fit Q per direction. Pause production at Q and resume as space returns.
Respect `pause_writing` and `resume_writing` before the next output chunk.

On input keep at most one original framework delivery of size D alongside
that queue. A view retains its full backing allocation. Count that allocation
once, even across callback return. At Q or if input cannot drain synchronously,
call `pause_reading`, retain the original and an offset, then drain in order
as the worker makes space. Call `resume_reading` only after releasing the
delivery and regaining queue space. Pass upgrade leftovers exactly once.
Do not concatenate a header with the whole delivery. Abort on a second
undrainable delivery or an impossible reservation. Never dispatch a partial
body. An oversized callback alone is no reason to reject a valid stream.

The ordinary per-carrier bounds are Q + D on input and Q on output. For N
carriers, staged bytes plus deliveries are at most 2NQ plus the sum of live
D values. D is observed, not configured. This excludes framework buffers,
opaque TLS state, kernel queues and separately limited admitted bodies.
Do not accumulate callbacks or inspect private runtime buffers. Handshake
totals, chain, header, message, body and fixed-control caps stay hard.

Keep the guarded timer through the first complete header, even if a request
line already identifies ordinary HTTP. Cancel it for ordinary HTTP at that
boundary or transfer the original deadline to native handling. On expiry
abort. Reject missing or invalid upgrades on native paths before ordinary
ASGI routing. On capacity refusal before upgrade, attempt at most one small
generic 503 if HTTP framing is safe and output is writable. Close immediately
if drained. Otherwise abort without waiting for a flush. Never start a second
response or send outer HTTP after upgrade.

For an operation, reserve the worker before body delivery. If the pool is
full before any live token exists, close immediately. Also close without a
reply when a database read is busy or stale before a token exists. A certificate
alone cannot authorize a reply. A caller that is denied, past its cutoff or not
using the accepted key is therefore closed without a reply, also when workers
are free. If the enrollment is live but has no grant for the
requested plugin, issue an enrollment-scoped output token before reading the
body. It permits only one bounded generic not-found reply, with no body read,
dispatch or account lookup. Only send the existing HTTP 503
`resource_exhausted` if an existing live token permits that output, the
final write check from 3.2.1.1.2 passes and no response has started. That reply
is one bounded write. 3.6.2.1 extends the same check to streamed output. Never
queue for a token or worker to explain refusal. Busy conveys no grant decision.

For a non-101 outer reply, accept at most 32 KiB of status and headers within
the original connect budget. Enforce this with the existing byte-counting
connection that fixed control puts under the WebSocket client
(`pairingConn` with `headers` set). Close without consuming or displaying the body.
Ignore cookies, redirects and retry hints. Report an outer 503 locally as
an unverified refusal by the server or an intermediary. A disconnect alone
means unverified unavailability. Keep both distinct from certificate errors
and authenticated rejections. Never retry automatically or change trust.

After inner verification, a connection can still end without an HTTP reply.
Only a TLS close notification inside the verified channel shows that the server
closed it. Any other end can come from the server, a proxy or the network, so do
not attribute it to the server. In both cases the server identity is verified, but
the cause is unknown: the server can be busy, or the client may not be permitted.
If the request was sent, its result is uncertain. Report exactly that and do not
retry. The generic not-found reply is the only authenticated
access rejection in milestone 3.

#### Uvicorn integration and overload checks

3.1.1.2.2 owns the existing guarded upgrade and flow control. Test
header and frame coalescing, partial headers, timeout, oversized input,
refusal, cancellation and exact lease transfer. Preserve ordinary HTTP,
pairing and fixed control. These are implementation checks. No separate
socket-read experiment gates admission.

3.1.1.2.3 owns private streaming with the following real-peer coverage.

Use the production Uvicorn path on Python 3.11–3.15, including Windows
Proactor, Linux and macOS. Verify split and coalesced upgrades, a slow
consumer, a competing request, valid 1 MiB transfers in both directions,
cancellation, EOF and shutdown. Compare byte counts, order and digests.
Check the application queue threshold, including input held across callbacks.
Separately inject a deterministic 480 KiB callback of valid frames while
the worker is busy. Real sockets need not reproduce that batching.
Verify the measured bound, pause, complete ordered drain and recovery.
Check actual worker release. Protocol and transfer tests must pass on the
existing listener.
Experimental transports cannot establish that result.

On success, drain the inner TLS shutdown and verify that the peer receives
all bytes and the close notification before WebSocket close. Abort on
failure or cancellation. Reject concurrent and post-close calls. With
all four workers busy, check that a new handshake is refused, that steps of
admitted streams wait and finish in order, and that no lease leaks. Only
register the new peer in CI. Keep the Python 3.14 cancellation and Linux capacity failures open
until repeated on required jobs. Local passes after the recovery-loop
scheduling change do not establish cause. On recurrence capture worker exit,
slot release and retry timing. Stop for separate repair if outside scope.
Do not relax assertions, deadlines or the platform matrix.

3.1.4.1.1 owns a private single-request adapter under the shorter existing
lifetime. 3.1.4.1.2 changes both ordinary lease and carrier deadlines and
must demonstrate full 1 MiB HTTP progress under the same transport conditions.
Keep the 10-second handshake limit. 3.1.1.2.3 owns the main race of
unauthenticated handshakes against established streams. The activation owner
3.5.2.1 repeats it once through the production route and reviews terminal
resource exhaustion before public cutover. New carriers and new handshakes still fail
fast when full.

The five-minute authenticated idle timer runs only with no admitted application
work or transfer progress. A long operation remains subject to its existing
operation timeout, not this idle timer. Control pings extend no deadline. Every
timeout/abort wakes blocked readers/writers; nothing retries an operation.
The independent request-receipt timer still runs while a worker waits for a body;
admission does not exempt that wait. Stop it only on complete bounded body receipt
or request termination. One absolute timer, rather than a second sliding idle
mechanism, bounds silent and drip-fed bodies. A smaller client budget may fail
first; raising a client budget does not extend the server's configured deadline.
After body completion this timer does not cut off an admitted long plugin call.

### HTTP/1.1 to the existing ASGI application

3.1.4.1.1 and 3.1.4.1.2 exercise real peers, framing and worker admission
with an isolated ASGI test sink. The sink cannot reach production dispatch.
Do not synthesize grant tokens. 3.2.2.1 first connects real provisional and
dispatch tokens to the private application. Until then omit that connection
entirely. The following token rules apply from that integration forward.

Reuse the installed HTTP parser (`h11` through the existing Uvicorn dependency)
for framing, not a new HTTP grammar. The private stream adapter builds one ASGI
scope with immutable `arbiter.caller`, verified server/agent/enrollment/key IDs and
the coordinator token. Only the server transport can construct that value. Reject
Upgrade, CONNECT, absolute-form targets, unsupported transfer encodings, ambiguous
Content-Length/Transfer-Encoding, trailers that change routing/authority, and a
second request. Preserve ordinary route paths, JSON envelopes and error codes.
The outer URL's Host and identity headers have no authorization role.

Parse a bounded complete header before choosing a route. Reserve the existing
worker and a provisional coordinator token before ASGI `receive` can supply body
data. Bound early bytes that arrive with headers. Pause when space runs
low and drain valid input after admission. Reject framing and size
violations before plugin invocation. Enforce declared Content-Length and cumulative
decoded/chunked bytes; a missing length does not bypass the 1-MiB ceiling. Do not
emit `100 Continue` before reservation. Streaming responses use the same bounded
send/backpressure path; never concatenate an unbounded response.
If the receipt timer expires, stop ASGI body delivery, wake the existing bridge
with timeout and abort the carrier. The underlying worker remains reserved until
its actual completion callback. It must not reach schema/plugin dispatch after
timeout, even if a delayed final body fragment arrives. Missing body bytes never
receive a fresh deadline through another request or connection wrapper.

An operation ID selects a plugin before the body identifies its account. Before
body admission require a live enrollment with at least one grant for that plugin;
after bounded JSON decode require an explicit string `account`, check that exact
configured `(plugin, account)` grant, then use the existing schema validation and
account policy. There is no default first account or new operation allowlist.
Do not call plugin validation, account lookup or upstream work for a hidden
account. The existing IMAP/SMTP operations use this account argument; a synthetic
test plugin must use the same contract.

**Operations that use a second plugin.** The SMTP reply and draft operations read
and write the IMAP account with the same name. Today every plugin call receives
the runtimes of all plugins, so an SMTP grant alone would reach that mailbox. The
server therefore builds the plugin context for each call and for each discovery
request:

- The context contains the runtime of the invoked plugin. It contains another
  plugin's runtime only if the caller also holds that plugin's grant for the
  same account name. Discovery includes it if this is true for at least one
  visible account. The exact account decides each call.
- Without the second grant, the plugin behaves as if the other plugin were not
  configured. Its reply and draft operations are hidden, and a direct call fails
  before any IMAP access. This needs no plugin change.
- The token depends on every grant whose runtime the context contains. The final
  dispatch and output checks cover all of them. Removing any of them cancels the
  token.
- A plain preview or send needs only the SMTP grant. The owner configures its Sent
  copy, and the server performs that append itself. The result reports the copy
  status, the account name, the folder and, on failure, a reason and error type.
  This is the only IMAP detail that such a caller sees.

3.2.2.1 allows a token to depend on several grants, and gives a call only its own
plugin's runtime. 3.3.1 adds the second runtime under this rule.

Catalog-only requests use bounded work with a token scoped to their returned
visible accounts.

### Live authority and local administration

Keep exact `enrollments.prepared` bytes as immutable receipt history. Extend that
existing enrollment row, not a second denial/contact table, with `server_id`,
`access_sha256`, `last_contact` and a positive monotonic integer `live_revision`.
`access_sha256` is the lowercase hexadecimal SHA-256 of the canonical DER of the
accepted access certificate, with exactly 64 characters. Activation and migration
compute it from the access certificate in the prepared result. Admission hashes the
presented certificate DER and compares it exactly. A new certificate for the same
key does not match. Retain existing `denied` and
`inactive_after` as the single authoritative fields read by both ordinary access
and the fixed enrollment-receipt path. Existing opaque `revision` is immutable
approval provenance bound in the prepared result; never reinterpret it as a
monotonic live revision. Below, live token/revision checks mean `live_revision`.
Grant rows have unique `(enrollment_id, plugin, account)` and reference that same
enrollment. Do not add independently authoritative caches, mirror denial/cutoff
columns or mutate grants inside historical results.
Use portable enrollment's existing indexed `agent_enrollments` relation as the
sole agent-to-enrollment mapping; do not copy `agent_id` into `enrollments`.
Admission resolves the certificate's exact agent/enrollment pair through that
relation and the same enrollment row. Missing, conflicting or corrupt bindings
fail closed before ASGI admission. Migration validates the already backfilled
relation; fresh activation and exact replay retain its existing atomic writer.
No future key-version/rotation framework is implemented in this milestone.

The live columns and grants are authority schema version 5. Today's version is 4.
Startup runs two atomic steps in order: the existing step from version 3 to 4, then
the new step from 4 to 5. An interruption leaves version 3, 4 or 5 complete, and the
next startup continues from there. Serving requires version 5. Fresh setup creates
version 5. Reject every other version. An older server refuses version 5, so the
upgrade is one-way.

The step from 4 to 5 fills `server_id`, `access_sha256` and the grants of each
enrollment only from its stored prepared result. The grants are exactly the
plugin/account pairs that the owner approved there, also when an account is no longer
configured or the enrollment is denied. An enrollment that was approved without
grants gets none. The configuration is never a source of grants: that every client
can use every account through today's anonymous API is not an approval. A malformed
list rejects the upgrade. The step preserves each
existing denial, deadline and exact prepared/result. Today the first activation
creates the `enrollments` table. If it does not exist yet, this step creates it with
the new columns. Initial `last_contact` is
`inactive_after` minus 180 days (15,552,000 seconds), which is the activation time
that today's only writer used. Migration never uses the startup time and never
changes `inactive_after`. Reject the upgrade if `inactive_after` is not an integer
or the result is negative. Fresh activation stores one time in `last_contact` and
that time plus 180 days in `inactive_after`.

`last_contact` and `inactive_after` are non-null SQLite integers in whole Unix
seconds. Round the server clock down, as activation does today, so that the cutoff
is never late. `live_revision` is a non-null integer of at least 1. It starts at 1
in every migrated and fresh row. Only an effective deny or grant change adds 1.

Bound each parsed result, iterate rather than load all enrollments, reject
duplicate/malformed relationships and unknown future versions, and reuse the
existing stopped-instance/publication reconciliation rules. No serving mixed
old/new authority schemas. Fresh portable-enrollment activation populates these
columns and grants in its existing commit transaction; no interim activated row
lacks live authority. Existing receipt reads continue using the same row's exact
prepared result and live denied/inactive_after. Deny atomically blocks both paths;
authenticated ordinary contact refreshes their shared cutoff without changing
historical approval/result bytes. Receipt retrieval itself keeps its existing
contact semantics; incomplete retrieval never advances the cutoff.

The live-schema owner is `3.2.1.1.1`. It owns the
existing `authority.py` and `owner_issuers.py` schema/version/startup gates plus
their actual unit tests, while retaining the original live enrollment and
receipt paths. Its acceptance covers valid schema3/schema4 and fresh setup,
atomic one-way upgrade/restart, interruption/rollback, malformed or conflicting
rows and unknown future-version rejection through the existing stopped-instance
reconciliation path. No parallel schema mechanism or mixed-layout serving is
allowed. Grant work in `3.2.2.1` follows coordinated denial in `3.2.1.1.2`; product implementation remains a
later separately authorized step.

Extend trusted `arbiter-server enrollment` controls with `grant add`, `grant remove`
and `deny`, as proposed in the HLD. Inputs are one exact enrollment ID and, for grant actions,
one exact plugin/account pair. Use bounded existing local-control messages
and peer credentials/Windows caller token. Add validates configured account and
does not clear enrollment denial/inactivity. Remove does not check the
configuration. A stored grant can name an account that is no longer configured, and
it would become effective again if that name is configured later. The owner must be
able to see it in the list and remove it. `deny`, `grant add` and `grant remove`
fail for an enrollment ID that does not exist. `grant remove` says whether it removed
a stored grant or found none, so that a mistyped account name is visible. Existing add/remove/deny is
idempotent; only an effective change advances live revision. There is no remote
grant endpoint, automatic regrant on password change, or implicit different
account when a configured name is repointed.

`enrollment list --enrolled` gives the operator the enrollment ID that these
commands need. 3.2.1.1.1 delivers it, before the first of them. It reads 32-row
keyset pages by enrollment ID through existing local control. A page ends early
if the existing message limit is reached. If the grants of one enrollment do not fit
in one message, the next page continues with the same enrollment after the last grant
sent, and the command joins the parts into one row. Each
row shows:

- the enrollment ID, the agent ID and the selector that the client prints;
- the denied state, the saved cutoff and the last contact;
- the end date of the access certificate; and
- the granted plugin/account pairs.

It shows no key material. Without `--enrolled` the command still lists pending
requests.

Permanent denial is intended. No command reverses it, and the denied agent
identity cannot enroll again at that server. State both facts in the `deny`
help text and docs, together with the exact enrollment that is affected.

Until cutover the existing anonymous API ignores enrollments. The help and the
output of `deny`, `grant add` and `grant remove` must therefore say that they do
not restrict that API yet. 3.5.2.1 removes this text when it becomes untrue.

#### Contact refresh

The owner accepted hourly recording on 2026-12-25 (D107). The hourly limit in D107
and R16 applies to the stored contact times, not to the moment of the write. Count contact only after strict
mTLS and a successful live check of the key, denial and cutoff. Every
authenticated ordinary request counts, including discovery and requests from an
enrollment without grants. Malformed or unauthenticated traffic and incomplete controls
never count.

- **Interval.** Write only when the stored `last_contact` is more than one hour
  older than the contact time of this request. The stored contact times of one enrollment are therefore more than one hour
  apart, no matter how many requests it sends. A retried write happens later than the
  time that it stores, so two writes can be less than one hour apart. The interval is a fixed internal constant.
- **Owner.** The existing pool worker that serves the request performs the write
  under the writer reservation. For discovery and catalog requests, this is the
  worker that reads the live snapshot. It adds no worker, queue or timer.
- **Update.** One conditional statement sets `last_contact` and the 180-day
  cutoff. It requires an active row whose cutoff has not passed and whose
  `last_contact` is still more than one hour older than the contact time that the
  statement stores. The cutoff is compared with the time of the write. Simultaneous
  requests therefore write once, and a late retry never replaces a newer contact. It cannot renew a denied or inactive enrollment.
- **Time.** Take the contact time once, at the successful live check of that
  request. Both attempts store this time, never the time of the write.
- **Epoch.** It advances neither the write epoch nor `live_revision`. It only
  extends the cutoff of an active row, so an older snapshot stays conservative
  and concurrent admissions stay valid.
- **Busy writer.** The request continues. The worker tries once more when the
  request finishes, then skips the refresh. The next contact tries again.

The recorded contact can be up to one hour older than the real one, or older
after a skipped refresh. The cutoff can then fall early but never late.

### Coordinator, dispatch and denial linearization

Use one event-loop-owned coordinator with at most one fail-fast authority writer
reservation and live tokens bounded by the carrier/worker caps. Reuse the existing
local-control worker for its SQLite writes and existing crypto worker for
activation. A writer acquires its loop reservation, performs DB work off-loop,
then publishes commit or rollback on the loop. No event-loop SQLite, waiting
thread lock, new executor, unbounded writer queue or per-request global policy
snapshot. In a running server, every writer of the authority database file uses
this reservation. That includes activation, contact refresh, grant changes and
owner-issuer `register` and `remove`. No writer holds it across a plugin call, a
network wait, key generation or a wait for a worker. Activation therefore takes it
from inside the crypto step that already runs, as contact refresh does from its
operation worker.

**Denial goes first.** Local `deny` and `grant remove` share one waiting place.
If the writer is busy or another local command is running, the command takes
that place. It waits for at most five seconds in total. While the place is
taken, no other writer or local command can start, so only the work already
running is ahead. The command then runs next. Existing local control refuses
every second command, so 3.2.1.1.2 changes that check for these two commands.
Any other local command that finds local control busy or the place taken still
fails busy. On timeout
the command commits nothing, releases the place and says that access was not
changed. All other writers fail or skip immediately when busy. An enrolled
client cannot repeatedly delay its own denial, because its requests can only
start a writer when no denial is waiting.

**Database readers.** The database uses SQLite's rollback journal, so a commit
must wait until open reads end. Existing connections use `timeout=0`, which
makes that commit fail at once. It also makes a read fail at once while another
connection commits. Change both as follows:

- `deny` and `grant remove` set the SQLite busy timeout to what remains of their
  five seconds. They take the writer reservation before their first database
  read, so no other writer can block their reads. While their commit waits, new
  reads wait behind it and hold no lock, so requests cannot delay it.
- Every other writer uses a busy timeout of at most one second. It then fails
  or skips as defined above.
- Every read in a running server waits at most one second, then fails retryably
  before dispatch. It is recorded as busy, not as invalid. A request without a
  live token still gets no reply. Reads stay short. A read transaction never
  spans a plugin call or a network wait.
- Journal recovery runs only at startup and in stopped-instance commands, such
  as `authority status`. Local commands in a running server use the read-only
  record check, because a journal they see can belong to another
  connection's normal commit.
- Do not switch to WAL, because startup rejects it.

3.2.1.1.1 changes the reads and the recovery check. 3.2.1.1.2 changes the
writers.

**Barrier and timeout.** The command places its token barrier only after it
holds the writer reservation. A timeout before that point leaves no barrier. A
timeout during commit rolls back, removes the barrier and reports no change.

Read one bounded enrollment/grant snapshot in an existing worker, carrying the
coordinator's observed write epoch. Before issuing a token or accepting a new
account-specific read, the loop requires that epoch and exact live revision still
match and no writer barrier blocks the token. Stale/busy reads fail retryably
before dispatch, never retry an upstream operation. Already live tokens use the
coordinator's explicit validity/barrier state. On a committed unrelated change,
carry those bounded tokens forward to the new revision without widening their
account scope; affected tokens are invalidated. Do not reject unrelated running
output merely because a global epoch advanced. A read-only snapshot never
independently authorizes a request.

| Token transition | Owner and required check |
| --- | --- |
| Reserved | Real worker has started; live enrollment and plugin grant permit bounded body reads. It is not yet upstream dispatch. |
| Body complete | Parse only bounded JSON; choose the exact account and live revision, validate input through the existing schema. |
| Dispatched | At the already executing worker's plugin-entry boundary, bridge to the loop for the final exact enrollment/account/revision check. That successful handoff is the dispatch linearization point. The worker's next action calls the existing plugin; no queue, task spawning, await or alternative-account selection follows it. |
| Output | Before every response chunk and final ciphertext write, recheck the token after any wait/backpressure. |
| Canceled/waiter ended | Stop body/output and abort carrier; retain real worker, bridge, token and carrier ownership until actual work ends. |
| Actual worker finished | Existing pool `on_finished` callback retires worker ownership from the worker thread, before the result is published. The coordinator lock guards the removal of the token. Release the carrier only after all crypto/stream owners also finish. |

A deny/remove writer first places an affected-token barrier on admission, final
dispatch and output. It then performs the conditional SQLite transaction in the
existing admin worker. On commit, publish revision, invalidate affected tokens
on all connections, wake waiters and abort their carriers before reporting local
success. On rollback, remove the provisional barrier and permit old authority
again without replaying canceled or uncertain operations. A grant removal cancels
every token that depends on it, including catalog tokens; enrollment
denial cancels all enrollment tokens. An unrelated grant does not widen or revoke
another token. Temporarily pausing admission for one authority writer is allowed;
unaffected in-flight plugin work is not canceled merely for a global epoch change.

The final plugin-entry handoff, not TLS acceptance or early body reservation,
orders dispatch against denial. Denial's barrier first means no later dispatch.
Handoff first means already dispatched work: OS scheduling or upstream completion
may occur after denial and cannot be undone. Report that boundary honestly; never
promise to undo mail effects. Waiting for eight blocked workers is not a condition
of committing denial or suppressing their output.

At output, drain TLS into bounded unsent buffers, await write readiness, then
check permission immediately before synchronous `transport.write`, with no await
between check and write. Do the same at plaintext/ASGI boundaries. Denial drops
unsent BIO/WS data and aborts raw transport without flushing close-notify or queued
application bytes. Bytes already handed to transport before the barrier cannot
be recalled. A late worker result cannot recreate caller authority or send a new
error after response/cancellation. `HTTPWork` waiter cleanup stops delivery but
does not discard its bridge/token until the pool's actual completion callback.

Fixed enrollment-receipt control uses this same coordinator. After its existing
proof and exact enrollment/result verification, return the observed write epoch
with the bounded result. Acquire an enrollment-scoped receipt token on the loop
only if the epoch and current denial/inactivity state still permit it. This token
does not grant ordinary account authority or change historical result bytes.
Retain token and carrier ownership through actual crypto/send completion.

The enrollment-deny barrier blocks new receipt admission and unsent receipt
output. Commit invalidates affected receipt tokens and aborts their carriers
without flushing queued application data. Rollback removes the provisional
barrier; unrelated enrollment or grant changes do not revoke receipt permission.
After every output wait/backpressure, check permission immediately before the
final synchronous raw ciphertext write through the same shared carrier owner,
with no await between check and write. The receipt's database snapshot alone is
not delivery permission. Bytes already handed to transport cannot be recalled.
Inactivity also blocks fresh receipt admission under the shared live state;
existing receipt contact semantics remain unchanged.

Ship the fixed-receipt guard with the first live enrollment-deny control in
`3.2.1.1.2`. That cut introduces the minimal shared coordinator with the real fixed
receipt as its consumer, including its final-write barrier and actual-owner
cleanup. `3.2.2` extends this same coordinator to ordinary grant/body/dispatch
work and owns ordinary grant add/remove controls. Do not expose live denial and
defer receipt output integration to `3.6` or public ordinary cutover. No second
coordinator, authority table, executor, protocol or production bypass is needed.

### Clients and grants

3.5.5, 3.5.6 and 3.5.7 change what 3.2.1.1.1 to 3.6.2.1 delivered to the model that the
HLD defines. None of this was released, and no production client uses it, so nothing
keeps an old form beside the new one.

**Store.** Schema version 5 exists only in the unmerged stack. It changes in place: a
grant row gets its policy, and an enrollment row gets the name of its client, with a
unique index without regard to case over the rows that are not denied. The upgrade
from version 3 or 4 denies every earlier enrollment and gives it neither a grant nor a
name. Denial and block are one state. The stack merges as a whole, so no release and no
main revision ever writes an intermediate version 5. Such a database of a test is thrown
away. The server checks the tables of a version 5 database at its start and refuses any
other layout, so it never guesses.

**One path for each change of access.** Grant, revoke and block use the urgent local
path and the one barrier of 3.2.1.1.2. The names in a grant are checked first, in
memory, against the configuration of the start. Nothing else is added to that path. One
command can wait there. A second one is told at once that another change is waiting.

A replacement does not enter that path. The activation takes the writer once, as every
activation does, and fails at once if it is taken or if a command waits. Under that one
reservation it sets the barrier for the old client on the event loop, before the
transaction. The transaction compares the old client and its grants with what the owner
saw, moves the grants and denies the old row. After the commit the event loop ends the
tokens of the old client and then returns the barrier and the writer. After a rollback it
only returns them. A busy or failed replacement changes nothing, and the old client keeps
its access.

**One view for plugins.** The server wraps each private plugin call, discovery included,
in the grants of that request. The account mapping that a plugin got at its start then
contains only these accounts, each with the policy of its grant. A plugin does not ask
for a policy and needs no change for it. The few places that keep state between calls
take the client into their key. The checks at the start run outside this view. The cut
that removes the existing API also makes a call without a view see no account.

**Sent copy.** This replaces the rule of 3.3.1 for a private client. The policy of the
SMTP grant decides whether a copy is made. The server then appends the submitted message
to the folder that the owner configured, through a path that can do nothing else. No
policy of the mailbox applies to it, and it needs no grant for it. The client learns the
status and, if the copy was not saved, a general reason. It never learns the mailbox, the
folder or the type of error, in a preview, a send or a repeated send. The existing API
keeps its behavior until the cutover.

**Interrupted enrollment.** The server gives two certain answers: this enrollment is
blocked, or the server does not have it and no activation can still commit it. Both need
the same proof. The caller sends the access certificate of its saved result, which this
server issued for exactly this enrollment, and proves its key. The server can check that
without a stored row. Without this proof, and after every other failure, the answer is the
one general answer. So a caller without the key learns nothing about an enrollment ID. The client accepts the two only
from the server that it verified with its saved trust. Only then it drops the record. No
start of an enrollment, restart or cleanup drops another record.

**Requests.** The registry of pending requests stays in memory with its limits. The
short ID is the start of the public selector. The server stores the decision to replace
with the approval, so a restart drops both.

**Left to a later amendment.** A grant also replaces `config activate`, and the `policy`
field of an account loses its effect. That cut needs the commands that connect a
WhatsApp account, give it another token and disconnect it. The owner accepts these as
concrete examples first. The amendment then adds the cut before 3.5.2.1. That cut also
shows, at the start and in `clients list`, the command that grants each account which was
active, with its former policy.

### Discovery, policy and artifact closure

Use the same token/grant projection for overview, plugin/accounts, operation/schema,
policy summaries, previews, test/info routes and direct invocation. Show a plugin
only with visible granted accounts; filter counts/examples/guidance as well as
names. Direct hidden/unknown account and policy lookup returns the same generic
not-found response before account-specific validation or upstream work. A policy
is visible only through a granted account using it; this does not create a policy
grant. The policy of the grant is the only operation policy of a private call. Preserve grants
for deliberate repointing; password changes require no grant edit.

3.3.1 must exercise the current per-account IMAP and SMTP catalogs, schema
alternatives including `anyOf`, preview formats, folder rules and error
projection. Preserve literal `from_input` values. Keep local administration
and scoped live checks separate from remote discovery. A Sent-copy dependency
must never grant visibility into another account. The one exception is the
Sent-copy result of a plain preview or send, as defined above. Build the scoped
plugin context here, and state in the grant help that replies and drafts need
both grants.

3.4.1 exercises the closed dependency only in a private integration
application with a separate runtime and disposable managed store. Test
route closure and restart cleanup there. Production uses a single shared
plugin runtime. Leave its dependency, catalog, routes and files intact
until 3.5.2.1. Never toggle availability per caller on a shared runtime. Use the
existing plugin dependency and `for_plugin` wrapper with inert schema limits
and an explicit unavailable state. Have IMAP's `artifact_delivery_available`
test effective availability, including an installed closed store. Hide
`get_attachment` and `get_raw_message` when unavailable. For direct calls
apply account hiding and policy first, then reject with `artifact_unavailable`
before upstream retrieval. Test both exports and the shared
`PluginArtifactStore.deliver` and `create` entry points, including a plugin
that calls them directly. Reject before payload staging or returning any
handling instruction. Never invoke the legacy constructor, create, inspect,
open, read or nonce path from the closed dependency.

Caller identity is fixed in ASGI scope and set through a scoped `ContextVar` in
the actual synchronous plugin worker, reset in `finally`; shared runtime context
is never mutated. The later encrypted store consumes this same caller boundary.

Also close descriptor projection and inline extraction before legacy lookup:
`_operation_artifacts`, `_native_artifact_from_descriptor` and
`_inline_artifact_payload` cannot turn a plugin-supplied old URL/path/nonce into
usable bytes or a descriptor. Close old metadata/HEAD/GET and raw artifact routes,
including guessed paths. A synthetic artifact-producing operation must fail
before any legacy-store entry, payload, metadata or nonce; inspect both a legacy
spy and actual filesystem. Report prior upstream effects without retrying them.

Only 3.5.2.1 changes production wiring. On startup install the closed
dependency and disable legacy routes before accepting requests. Under
exclusive startup ownership, invalidate and incrementally remove
only server-managed ownerless legacy artifact index entries and their validated
files in the configured managed store. Do not instantiate its serving store,
follow links, scan mail or touch client files. Unknown/corrupt managed metadata
fails closed with operator guidance; no guessed ownership. Cleanup is bounded
per entry and repeatable across restart; deletion failure never re-enables serving.

### Fit with later milestones

Milestone 3 builds nothing for later milestones. It must also not block them.
These rules come from comparing it with the [roadmap](roadmap.md) and the
archived draft.

| Milestone 3 choice | Later need | Rule now |
| --- | --- | --- |
| Hourly contact refresh | Milestone 4 starts a due rotation on any authenticated contact. | The hourly limit covers only the stored contact times. It is not a general "contact happened" signal, and nothing else may depend on it. |
| One accepted key per enrollment | Milestone 4 adds a predecessor and a pending key. | Check the accepted key in one function. Callers never compare fingerprints themselves. |
| Verification against the server authority | Milestone 6 replaces that authority while old access keys stay valid for a time. | Select the issuing authority in one function. Compare the exact accepted certificate, not only its issuer. |
| `live_revision` | Milestone 5 adds a separate recovery epoch that only the owner can advance. | Use `live_revision` for live state only. Never present it as an owner approval value. |
| Denial waits at most five seconds for the writer | Milestones 4–6 and 9–11 add writers, including a backup snapshot. | A later writer must release the writer well within that limit, or let a waiting denial go first. |
| All live state in the authority database | Milestones 9–10 back it up and restore it. | Keep no authority state in another file. Process memory holds only tokens and reservations, which a restart may drop. |
| One coordinator for admission and dispatch | Milestone 11 stops all work for maintenance. | Add no second admission path. |
| Caller context with enrollment and account | Milestone 7 binds each artifact to its creator. | Keep server, agent, enrollment and account available to the plugin worker. |
| Closed artifact exports | Milestones 7–8 return them in encrypted form. | The native client supports no artifact format and refuses every artifact download before the consuming GET. Old clients then fail safely against a newer server. Milestone 7 defines the format marker. |
| Strict certificate validity on every request | Milestone 4 renews access certificates. Milestone 6 renews the server certificate. | Both end after 365 days and nothing renews them in milestone 3. Keep the validity check strict. Deliver each renewal before its deadline. |
| Saved client record | Milestone 4 changes its format. | Milestone 3 does not change that format or use a new version number. |

### Cutover and acceptance

Private real peers exercise ordinary TLS/ASGI/coordinator paths before public
activation. No public bypass flag or test fixture creates product authority.
Build and exercise every Go discovery/schema/error/invocation/artifact constructor
with the selected native factory through private real peers first. Keep production
constructor selection on the existing path until the same cut switches it to the
native factory, closes ordinary anonymous API and legacy artifact routes, and
enables the complete reviewed ordinary channel. That cut is `3.5.2`; `3.5.1`
does not switch the product to an unavailable server route. After cutover there
is no anonymous fallback or bypass flag.

**Owner decision before cutover.** 3.5.2.1 needs the owner's explicit decision
on development releases, because cutover has four visible effects:

- Both IMAP artifact exports stop working until milestones 7 and 8 deliver
  encrypted replacements. Upload and download of WhatsApp media stop too, and no
  milestone owns their replacement yet.
- The cleanup removes the stored legacy files. Nothing restores them.
- An enrollment whose saved cutoff has already passed cannot use ordinary
  access. Existing-enrollment repair arrives with milestone 5. Until then the
  operator must enroll that client as a new agent and grant it again. Nothing
  refreshes contact before cutover, so this affects enrollments that are more
  than 180 days old at that time.
- Access depends on two certificates that nothing renews yet. The server
  certificate ends 365 days after setup. Setup happens before cutover, so less
  than a year remains at cutover. All network access and enrollment then stop. The server still starts, and
  local control still works. The only remedy without milestone 6 is a new server
  setup and new enrollment of every client. Each access certificate ends 365
  days after its enrollment. Without milestone 4, that client must enroll as a
  new agent and get its grants again. Both failures refuse access and expose
  nothing. The decision record must state the actual setup date and the earliest
  enrollment date.

**Artifact downloads in the client.** The refusal in 3.5.1.1 applies only to the
native client path. That path refuses every artifact download before the
consuming GET, with guidance to update the client. It needs no format field.
The existing path keeps working downloads until 3.5.2.1 selects the native path.

**Existing tests and public pages.** Many current tests use the anonymous API or
plain HTTP servers. Do not delete their coverage at cutover. Move it first:

- 3.4.1 builds its private integration application with the artifact store and
  artifact routes as explicit internal arguments. No configuration or command
  option can set them.
- 3.1.3.1 replaces the 16 installed error-format cases, which use a plain HTTP
  server, by a Go test. That test runs
  the command entry point against an in-process test server. It keeps every
  message and detail value, in JSON and YAML, and compares the exact error text,
  the empty standard output and the exit code. 3.5.1.1 later moves it to the client
  factory with the other Go tests.
- 3.5.1.1 converts the Go command tests and the server route tests. The Go tests
  pass an explicit client factory through a package-internal test hook. The
  server tests use one shared helper that enrolls a test client in a temporary
  authority and calls the private application. Neither adds a production flag.
- Converted tests keep their assertions, except where this plan defines a different
  native result. The test then expects the planned result. Never change the server
  to satisfy an old assertion. The known differences are:
  - When a test fills the operation pool, a new native request is closed without a
    reply, body read or dispatch. This replaces the old 503, 413 or 400 reply.
  - Each operation request names an explicit account, and synthetic test plugins
    accept that argument.
  - A hidden or unknown account, policy or plugin gets the generic not-found reply.

  Tests of the legacy artifact routes keep their present replies.
- Tests that need a working legacy download stay valid after cutover. The Go tests
  use the same factory. The server tests pass the legacy store and routes to the
  private application. After cutover production always passes the closed ones, so
  the legacy code is unreachable there until milestones 7 and 8 reuse or remove it.
- 3.5.1.1 also makes the installed server fixture enroll a client. The production
  path does not use that enrollment before cutover.
- 3.5.2.1 changes only tests that observe the switch in production. These are the
  installed command-line tests, the access-log test and the package test that
  compares the installation message. The six installed download tests then expect
  a refusal before the consuming GET, and no written file. The Go tests keep the
  download coverage. The access-log test expects closed artifact
  routes and still checks that no token reaches the log.
- 3.7.1 updates the public pages before the milestone 3 stack merges. They cover
  enrollment, clients and grants, the closed downloads and the need for both grants
  for replies and drafts. They include the main README, quickstart, installation
  and deployment pages. 3.5.2.1 updates the client command that a successful
  installation prints. It names `arbiter enroll --name NAME`.

**Work before the cutover.** Reviews of 3.4.1 to 3.6.2.1 recorded defects of the
private channel and the closed store. No production caller reaches these yet.
Two cuts close them before 3.5.2.1 starts:

- 3.5.3 makes the closed store consistent: an ordinary result with a similar URL
  passes, and WhatsApp hides and refuses upload and download before it asks the
  provider.
- 3.5.4 closes the edges of permission and shutdown: a grant removed during the
  check before the body, a change that is rolled back while output waits for a
  crypto worker, and a worker that meets the closing event loop. The operation
  workers and their bridge to the event loop also serve the existing HTTP routes.
  Fixed receipts use the same pool code through the separate crypto pool. Their
  behavior must not change, except that a worker can no longer be lost during
  shutdown.

Neither cut changes production access, a limit or a route.

**Evidence before 3.5.2.1.** Its issued entry depends on 3.5.1.1 and cannot
change. Its admission record must therefore also show:

- 3.5.3 to 3.5.7 are complete.
- The cut in which a grant replaces `config activate` is complete, with the WhatsApp
  account commands that the owner accepted.
- The owner accepts explicitly how long a very slow reader can hold a worker, or
  the limit that the owner chose is implemented and verified. Such a limit needs
  its own reviewed amendment.
- 3.7.1 gets the four public WhatsApp pages through a reviewed amendment before it
  starts. They still promise upload and download.
- The owner decided how the stored legacy files are removed. A separate reviewed
  amendment then adds a cut before 3.5.2.1 that implements the decision and
  verifies it on test stores. 3.5.2.1 only calls it. The reviews of 3.4.1 found
  defects in the present cleanup code, so nothing may call that. The decision also
  says which other servers that use the same directory must stop first.

Stop if one of these is missing.

**The active enrollment.** The issued entry of 3.5.1.1 cannot change, but the owner
rejected one part of it on 2027-01-02, before delivery: a configuration key and an
override that select an enrollment. That part is void. 3.5.1.1 instead delivers the
active enrollment that the HLD defines. Its acceptance reads as follows:

- Enrollment records the new enrollment as the active one only after its durable
  promotion. The file is private, is replaced atomically and holds the selector only.
  Each configuration directory has its own.
- Every client constructor uses the active enrollment and the verified native factory.
  Nothing is inferred from a URL or from a first record.
- Without an active enrollment, or with a damaged one, a command on the private path
  fails before it opens a connection and says what to run.
- No operand or option of an ordinary command, no configuration key and no environment
  variable names an enrollment. An argument that looks like one is an ordinary operand
  of the plugin. The enrollment command itself keeps `resume=` and `identity=` until the
  cut that replaces it also replaces what they do.

The other acceptance items of the entry stay as they are. In the issued entry of
3.5.2.1, an enrollment selection means the active enrollment.

**Client errors.** The native errors carry their own exact text, so
the command prints them unchanged and adds no guess about the outcome. Existing
errors keep their text. A redirect is reported without its target.

Re-estimate 3.5.1.1, 3.5.6, 3.5.7 and 3.5.2.1 before each starts. If 3.5.2.1 would exceed the
cap, move test conversion into an earlier cut. If one of the others would
exceed its measure, split its production change. Do not drop tests.

Only minimal health and bounded enrollment bootstrap remain anonymous. Missing
authority or projection fails closed. Fixed controls stay distinct. The first
installed ordinary prefix includes denial and closed-artifact acceptance; these
are not deferred to a final release checklist.

| ID | Required real acceptance |
| --- | --- |
| N01 | Python/Go strict mutual TLS; wrong server/ALPN/role/issuer/key/time, portable/cross-server/prepared-only state and forged proxy headers never dispatch. |
| N02 | Real outer relay observes no access identity, account, operation, body or secret; changed outer cert/URL and TCP passthrough preserve expected inner trust; wrong server fails before client credentials. |
| N03 | Below Q allow progress. At Q pause. Above Q retain only the single delivery and drain it without loss. Test unpaced 1 MiB each way, slow peers, fragmentation, coalesced upgrades and hard limits. Stall before classification and during first headers. Reject absent or malformed native upgrades with zero ordinary ASGI entries, at most one reply and no leaked lease. Check ordinary HTTP still routes. Fill native and handshake slots, test safe 503, a nonreading peer and immediate abort if blocked. Verify untrusted outer replies cannot trigger a retry or expose body text. With all four crypto workers busy, refuse a new handshake while steps of admitted streams wait and finish. Check their order, expiry, cancellation and shutdown. At cutover, race handshakes against active streams and check no eviction. |
| N04 | Before body or 100 Continue reserve work. Check declared and chunked limits, absolute timeout, late fragments, cancellation, shutdown and actual release. Pings, fragments and reconnects cannot extend a deadline. Fill all eight workers with slow bodies. Without a live token close even for a denied enrollment, with no body, dispatch or grant signal. Verify health with only workers full. With native slots, handshakes, crypto and operation workers full together, commit local denial and grant removal, check N07 and verify recovery. Host exhaustion need not return a health reply. |
| N05 | Existing rows, exact receipts, opaque approval revision, denies, and original inactivity survive one-way upgrade/restart. The upgrade from version 3 or 4 denies every earlier enrollment, and a grant with its policy and a name survive every later restart. Admission uses the existing canonical agent binding after old-row backfill, fresh activation and exact replay; missing/conflicting/corrupt relations fail closed without a second agent-ID copy. Ordinary access and receipt read one denial/cutoff authority; denial blocks both, and active contact refresh changes their shared cutoff without changing historical bytes. Continuous valid requests from one enrollment store contact times that are more than one hour apart and make no concurrent admission stale. Simultaneous requests with an old contact time write once, and all of them succeed while that write commits. Discovery alone counts as contact. A busy writer skips the refresh without failing the request. After a long call, a retried refresh stores the time of the live check. A denied or expired row is never renewed. |
| N06 | Discovery/count/schema/policy/error/preview/direct paths reveal only granted accounts and use the policy of each grant; two clients can have different policies for one account; account repoint and password renewal preserve grants. A live enrollment without a matching grant gets the generic not-found reply before its body is read. With both IMAP and SMTP configured under one account name, an enrollment that holds only the SMTP grant sees no reply or draft operation, gets no IMAP content or folder and writes no draft. The only exception is the Sent-copy result of a plain preview or send. |
| N07 | Controlled real-socket deny/remove races at queued read, body, final dispatch and cross-connection output. Fixed receipts also race snapshot return, token admission, blocked output and final raw write against deny commit; remove the IMAP grant during an SMTP reply and check that the call is canceled; cover rollback, unrelated enrollment/grant changes, disconnect and actual-owner cleanup. Commit a denial and a grant removal while the same enrollment sends continuous valid requests and while an activation holds the writer. Commit a denial while an activation step waits behind four busy crypto workers. Race the commit against continuous snapshot and receipt reads, and against an owner-issuer change. Send a denial while another local command runs. Check the waiting place, its five-second total limit, a timeout before and during commit that leaves no change and no barrier, and a second waiting command. No post-barrier dispatch or unsent delivery; already handed-off bytes cannot be recalled. Receipt cases run with the first live deny control in 3.2.1.1.2. |
| N08 | Denial/disconnect with blocked upstream calls retains all eight workers and carrier owners until actual exit; no automatic retry or false promise to recall prior effects. |
| N09 | Both IMAP raw-message and attachment exports disappear from discovery. A direct authorized export or synthetic plugin/Go request rejects before legacy store entry or filesystem/nonce/descriptor/inline publication; old routes fail, restart cleanup is confined and failure stays closed. |
| N10 | Every real CLI constructor, including error/tool/artifact paths, uses the active enrollment and the verified native factory after atomic client/server cutover; the preceding product prefix keeps its working route while private peers exercise the new factory. No general outer TLS exception, URL identity inference, redirect or uncertain-operation replay. |
| N11 | Existing connect/API/plugin/download idle budgets through real peers: slow connect, no early headers, long active call, ping-only traffic, slow progressing stream and cancellation. The installed client has no downloads in milestone 3, so private peers prove the download budget and installed builds repeat the others. |
| N12 | Installed supported Python/Go/native OS/CPU prefix actually executes N01/N04/N07/N09/N10 plus focused relay/timeouts; CI required variables are present and tests do not silently skip. |

Each case has one first owner. Later cuts extend it and never postpone it.

| Case | First owner | Extended by |
| --- | --- | --- |
| N01 | 3.1.2.1 server checks | 3.1.3.1 client checks, 3.7.1 installed |
| N02 | 3.1.3.1 | 3.7.1 installed relay and passthrough |
| N03 | 3.1.1.2.2 handoff and refusal | 3.1.1.2.3 streaming, 3.1.3.1 client refusal, 3.5.2.1 saturation |
| N04 | 3.1.4.1.1 admission | 3.1.4.1.2 deadlines, 3.2.2.1 live tokens, 3.6.1.1 full pools |
| N05 | 3.2.1.1.1 migration | 3.2.1.1.2 shared denial, 3.2.2.1 contact refresh |
| N06 | 3.3.1 | 3.5.5 policy of the grant, 3.7.1 installed |
| N07 | 3.2.1.1.2 receipts and waiting denial | 3.2.2.1 grant removal and contact, 3.6.1.1 body and dispatch, 3.6.2.1 output, 3.5.5 change of policy, 3.5.6 replacement of a client, 3.5.4 rolled back changes |
| N08 | 3.6.1.1 | 3.6.2.1 late results, 3.5.4 closing event loop |
| N09 | 3.4.1 private | 3.5.3 every plugin, 3.5.2.1 production |
| N10 | 3.5.1.1 private | 3.5.2.1 production |
| N11 | 3.1.3.1 client budgets, including download | 3.1.4.1.2 server deadlines, 3.7.1 installed budgets except download |
| N12 | 3.7.1 | None |

3.6.1.1 proves admission, body and dispatch. It makes no claim that queued
ordinary output is withheld after denial. That claim starts with 3.6.2.1.

**Host saturation procedure.** 3.7.1 documents and tests the case where local
control cannot run. The operator stops the service, isolates public ingress,
restarts with a loopback-only bind, commits and verifies the denial, then
restores ingress. The test uses an installed server and checks that the denied
client stays refused after ingress returns.

**Accepted limits.** Anonymous peers and enrolled clients share the native
slots and workers, without a reserved share or a per-client cap. One peer can
therefore make the service busy. D105 accepts this for a self-hosted server.
Local denial still works in that state and is the remedy for an enrolled
client. To find that client, the server writes one line to its existing log for
each native request that passes inner verification. The line has the enrollment ID
and the outcome. It never has a key, token, account secret or body. 3.2.2.1 owns
it. Milestone 4 must revisit this, because it adds fixed deadlines.

D105 also closes the open input-window decision recorded in 3.1.1.2 (R1-2,
MYTHOS01). The owner chose bounded application queues and framework
backpressure. 3.1.1.2.3 proves that behavior. D105 is the human decision record
that the replaced record 3.1.1.2 requires. That gate is met and blocks nothing.

Reuse `test_native_http_protocol`, `test_artifact_http_admission` real-socket
fixtures and the existing Python/Go peer, installed-CLI and terminal drivers.
Own shared harness additions once; add targeted later cases. No live mail account,
full duplicated installed adversarial matrix or production prototype is authorized
by this design. Dependency/source inspection establishes API feasibility only;
native execution is implementation acceptance, not evidence already obtained.

## Integrated acceptance, reviews and delivery boundary

| Requirements | Owner in this plan |
| --- | --- |
| R01–R03, R07–R09 | Merged. 3.2.1.1.1, 3.2.1.1.2 and 3.7.1 run regressions. |
| R10–R12 | 3.1.1.2.1–3.1.4.1.2 transport and admission, 3.5.2.1 cutover, 3.7.1 proxy and platform evidence. |
| R13–R14 | 3.2.1.1.2–3.6.2.1 grants, admission, denial and output, 3.5.5 policy of the grant, 3.5.2.1 installed cutover. |
| R26 | 3.5.1.1 no identity among the operands, 3.5.6 and 3.5.7 commands, 3.5.6 replacement of a client, 3.5.7 interrupted enrollment. The WhatsApp account commands follow in their own amendment. |
| R16 | 3.2.1.1.1 preserves the saved cutoff. 3.2.2.1 refreshes it. Completion and rotation are milestone 4. Repair of an inactive enrollment is milestone 5. |
| R20, legacy cleanup only | 3.5.2.1 removes server-managed legacy artifacts. This cannot be undone. |
| R04–R06, R15, R17–R19, the rest of R20, R21–R25 | Later milestones in the [roadmap](roadmap.md). This plan does not satisfy them. |

Each cut owns focused positive/negative/failure tests and real Python/Go prefix
integration before submission. Reuse `test_native_http_protocol`,
`test_artifact_http_admission`, installed enrollment/terminal drivers and custody
fixtures; add each shared harness once in its first consumer. Later closure cuts
extend cross-area scenarios; they do not postpone an earlier boundary's first test.
Use mock upstream SMTP/IMAP accounts only. New CLI/config/format/platform behavior
gets help, applicable package fragment and skill guidance in its owning cut.

During later authorized delivery, run applicable Python/Go tests, lint/type checks,
Go vet and required native CI. Use repository-local runners and Black with one
worker. Every final candidate needs current general review, Mythos security review
(D108), fresh independent history-aware review and the applicable remote PR cycle/checks; retain immutable
original findings/responses/reports and cumulative limits. A correction/restack
invalidates affected evidence rather than inheriting the earlier head's approval.
No design review or synthetic probe here claims those implementation checks ran.

Retain the combined publication gate on main. All eleven milestones and the
combined checks remain necessary for releasable authentication support.
Keep activation on hold until the owner makes the cutover decision above. Do
not infer permission to ship the artifact regression or freeze unrelated
releases.

Deliver one connected stack per milestone. Complete each child review cycle in
order, then require full parent and completed-prefix integration on every final
head before presenting the stack for operator merge. No automatic merge. Verify
main after an authorized merge before starting the next milestone. A typed
checkpoint must separate planning authority from product ownership; no plan file
or sidecar is silently added to a product slice. Current design migration requires
fresh affected review/admission before any future delivery uses it.
