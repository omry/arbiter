# Milestones 4–11: unreviewed detailed draft, 2026-12-22

Historical input only. This text was cut from the implementation plan on
2026-12-25, when the plan was limited to milestone 3. It has no authority,
its reviews were not clean, and its slice IDs are retired. Do not implement
from it. The [roadmap](../../authentication/roadmap.md) lists the open
findings that the next design for each milestone must resolve.

## Encryption backend candidates and file handling

Add binary X25519 age only; do not enable passphrase,
SSH, plugin or armored parsing through untrusted application data. Candidate
streaming backends are pyrage 1.3.0 and Go age 1.2.1 with existing compatible
transitive versions. Age 1.3.2 requires Go 1.25 and is not selected under the
current floor. Candidate versions are not a clean advisory/install verdict:
the owning first-use cut must verify reachable advisories, exact locks, supported
wheels/source builds and native execution. Failure blocks that cut; it does not
permit a platform drop, whole-file API or custom cipher format. See
the backend inspection below.

Reserve application work and storage before native crypto, copying or consuming GET.
Run blocking work off-loop through bounded existing owners. A canceled waiter
never releases actual thread/file/crypto ownership. For pyrage, use caller-owned
read/write adapters that bound every chunk, retain a sticky error even when the
binding swallows a final flush error, and record actual bytes/hashes. Check that
state, library result, finalization, flush/fsync and expected content before
publishing. The synthetic probe demonstrates why a return value alone is not
sufficient. Native progress/cancellation tests must demonstrate event-loop
responsiveness while the binding runs; no unbounded background queue is allowed.

## Backend feasibility and limits

This is planning evidence, not product validation or dependency-security approval.
The source baseline is `d52f8bc0acadc1de0dcb53fb1a96eb3e822e174a`.
Existing server dependencies are pyOpenSSL26.2.0/cryptography>=42,<49; the current
Go client uses Gorilla WebSocket1.5.3 and Go1.24. No dependency was installed or
changed for this design.

The existing historical synthetic probe establishes binary age interoperability,
not bounded product I/O or platform approval. For this revision, a small isolated
probe used the already-existing pyrage1.3.0 probe environment with synthetic keys
and a writer that raises on every write. `encrypt_io` returned normally despite
the failing final write; a caller-owned sticky failure recorded the error.
`decrypt_io` propagated OSError in the exercised case. Both paths therefore
require sticky I/O state and measured integrity/finalization checks; do not infer
successful publication from return status. No source or live service was changed.

The probe source and JSON result are retained in the redesign evidence under
`lld-probes/age_io_failure.py` and `lld-probes/age_io_failure.json`. Their immutable
content digests are recorded below by the authoring validator. This check does
not measure all-platform GIL scheduling, cancellation, disk durability, package
installation or release advisories. Those remain the concrete first-use/native
acceptance checks. Dependency adoption, compatible resolution, reachable advisory
checks and a supported-matrix native recipient-challenge round-trip belong to
first consumer 7.1.1. Streaming GIL/progress/cancellation and sticky I/O checks
belong to 7.2; 7.6 extends installed composition and packaging. Backup consumers
retain their own later acceptance. The historical probe does not satisfy these gates.

Primary source inspection supports the selected engineering boundary:

- [pyrage1.3.0 streaming source](https://github.com/woodruffw/pyrage/blob/v1.3.0/src/lib.rs): use file-like streaming callbacks, not whole-buffer convenience APIs.
- [pyrage1.3.0 package requirements](https://github.com/woodruffw/pyrage/blob/v1.3.0/pyproject.toml): Python>=3.9 is compatible with the project floor; this alone proves no wheel/OS matrix.
- [age1.2.1 module](https://github.com/FiloSottile/age/blob/v1.2.1/go.mod): Go1.19 minimum; evaluate with this project's newer transitive dependencies.
- [age1.3.2 module](https://github.com/FiloSottile/age/blob/v1.3.2/go.mod): Go1.25 minimum, so it is not selected under the current Go1.24 floor.

The plan keeps binary age/X25519, bounded headers and callback-owned work. It adds
no custom format to fix library I/O and does not claim old versions are indefinitely
safe. A failed current advisory/install/native check blocks the affected first-use
cut and requires supported dependency/design correction, not a platform reduction.

Retained probe identities:

- `age_io_failure.json` SHA256 `92504539724dd6fde9b267519ddfcd4887c2add9f6947fb0f533107d59af0b1c`.
- `age_io_failure.py` SHA256 `bbc9bb6db11270ecb98933e0bcb00d648897c642f1839d15fb55f148d74b4d3c`.

## Milestone 4 — rotation, late completion and fallback

Extend the same live enrollment row with current credential version/DER/SPKI,
one predecessor version/DER and one pending rotation reference. A separate
`pending_rotation` row, keyed by enrollment, contains operation UUID, expected
live revision, current-key fingerprint, `prepared_at`, fixed `grace_until`,
candidate SPKI/certificate or null and phase. One conditional transaction creates
it on due authenticated contact **before** requesting the candidate. Contact
updates last-contact/inactivity only for a currently accepted, active key; it
never moves an existing grace. A candidate is bound once. Preparation, retries,
invalid candidates and partial controls cannot extend its deadlines.

The Go enrolled record becomes one private version-2 lifecycle record, atomically
replaced under its existing per-selector lock. It retains immutable enrollment
provenance separately from current/predecessor/pending keys and trusted-server
state. Migrate an exact valid version-1 record once; do not overwrite an unknown
version or delete the only durable recovery source on ambiguous publication.
Use existing POSIX custody checks/flush and Windows ACL/handle/WRITE_THROUGH
primitives. Save the candidate private key and exact certificate/result before
sending confirmation. After server activation, a lost receipt is recovered with
candidate possession and the recorded operation ID; the client never needs the
old certificate to remain unexpired merely to retrieve its completed result.

The fresh focused correction retains original 4.2 as replaced history and assigns the first mutable-record consumer to 4.2.1.1. Child 4.2.1.1 owns the six provisional-store source/test paths, the existing 4.2 lifecycle integration, and the distinct atomic replacement operation for the version-2 lifecycle record, including POSIX/Darwin custody flush and Windows ACL/handle/WRITE_THROUGH behavior. The existing immutable SaveProvisional enrollment publisher remains no-replace. Future 4.3.1 depends on 4.2.1.1; no second backend or M4 implementation is authorized.

### Normal rotation exchange and operation ordering

Normal rotation is an internal authenticated HTTP control, not the restricted
late-completion carrier. Under the ordinary strict native channel add exactly
`POST /api/v1/lifecycle/rotation/prepare`, `/bind`, `/confirm` and `/result`.
Each opens a separate ordinary connection with exactly one request; each request
and reply is at most 32 KiB, uses the shared strict decoder, coordinator and
bounded existing worker, and never enters a plugin or consumes an artifact.
An active enrollment needs no account grant to maintain its own credentials.
It still needs its exact accepted current access key, ordinary certificate
validity, no denial and time before inactivity/grace cutoff.

The version-1 envelope carries purpose `arbiter-rotation-{phase}-v1`, server,
agent and enrollment IDs, operation UUID, expected live revision, pending UUID
(or null only on initial prepare), and the phase fields below. No public URL or
header supplies these identities. Prepare is an authentication-only preflight:
its reply is either not-due with current version/revision, or the exact pending
ID, immutable prepared/grace times, current-key fingerprint, phase, candidate
certificate/hash if bound, and a 32-byte server challenge. At first due prepare,
the writer creates that pending ID/challenge before asking for a candidate;
repeated prepare returns the same pending state and never extends time. Retain
the preparation revision as history. A later grant revision can return a fresh
current live-revision snapshot for the same pending ID; confirmation must sign
that current snapshot and the writer rechecks it. An actual key replacement,
denial or inactivity cannot be papered over by updating the snapshot.

Bind adds candidate SPKI and new-key signature over the envelope, stored challenge
and fresh exporter. The authenticated current key plus new possession permits
one candidate certificate, issued through the current server authority. Return
and retain that exact certificate/phase/result, without activating it. Same
operation/key retries return it; another key or pending ID fails. Confirm carries
the old-and-new signatures specified below, only after candidate custody is
saved. Result carries the same operation/pending IDs and fresh candidate-key
proof; before activation it reports only authenticated pending state, and after
activation it returns the exact committed receipt. A completed result requires
candidate possession through the fixed result control if ordinary current-key
TLS is no longer possible. That fixed control cannot prepare or bind a new key.

In 4.2.1, every selected client constructor runs one shared lifecycle preflight
under the existing per-selector lock before submitting a user request. It reads
state, prepares/resumes, saves a candidate before bind, saves the returned exact
certificate before confirm, and durably promotes only a verified receipt through the distinct mutable publisher; SaveProvisional remains an immutable no-replace publisher for enrollment material. A
fresh ordinary connection then submits the user request once with the resulting
credential. All exchanges share the invocation's existing absolute connect/API
budget; their connections, phase transitions and authentication-only retries do
not restart it. Do not serialize a user body, capability or consuming nonce into
any lifecycle exchange. No new background job or second HTTP/timer stack exists.

If prepare/bind is incomplete before grace, authenticated state may still prove
the current key usable; the next invocation resumes the same pending transition.
A network error is not such proof. If confirm may have committed, persist the
ambiguous phase and reconcile via result with the saved candidate before sending
any user work; never blindly confirm again or fall back to an unproven old key.
An exhausted budget fails this invocation without user-operation submission.
After grace, only the recorded late-completion journey can proceed. Save failure,
concurrent clients, writer busy/stale revision, denial and every lost reply get
real peer tests at their first owner, not only the final integration cut.

Confirmation binds purpose `arbiter-rotation-v1`, server/enrollment/agent IDs,
pending ID, expected revision, both key fingerprints, candidate certificate hash,
server challenge and exporter. Verify old and candidate signatures, then recheck
pending identity, grace/inactivity/denial and candidate correspondence under the
live writer. Commit new current, one predecessor and exact result together;
invalidate superseded sessions before returning success. A repeated completed
confirmation returns its original result only to the activated candidate proof.

After grace, old ordinary access is refused; the fixed control endpoint can
only complete the recorded pending rotation. Verify the stored issuer/signature,
exact DER/SPKI/IDs and possession. Relax **only certificate time** for this exact
old/candidate pair; require fresh channel binding, no denial and current time
before inactivity cutoff. Reissue a valid certificate for that same candidate
key without changing the pending ID or grace. The control may not prepare a
new rotation, issue another key or construct an ordinary caller. A completion
that misses inactivity requires the accepted owner repair journey.

Credential-status control authenticates the remembered server and the presented
current key before returning a purpose-bound cause. Only unambiguous rejection
of that current credential by this verified server permits one authentication-only
predecessor attempt. That attempt must satisfy ordinary validity, live accepted
key, grace, denial and inactivity checks. It occurs before submission, carries no
operation body or artifact nonce and does not restart logical timeouts. Discard
predecessor on expiry, completed superseding recovery or unenrollment. No receipt
cleanup deadline may shorten the required completion interval.

Ownership: 4.1 owns server pending state and ordinary prepare/bind/confirm/result
handlers with real private peers/clock fixtures; 4.2.1 owns the client replaceable
record, native mutable publisher, shared pre-operation constructor integration and activation; immutable enrollment publication remains no-replace; 4.3 follows linked 4.2.1 and owns restricted proofs/reissue; 4.4 owns
status/fallback; 4.5 extends their shared process/clock harness. Each earlier cut
has its own real peer and failures. Parent acceptance is the complete due → save
→ activate → lost receipt → expired-key completion journey, with simultaneous
denial, withholding, 30-day/24-hour/180-day boundaries and actual restarts.

## Milestone 5 — owner-authorized client recovery

Local `enrol repair` reuses bounded Noise pairing with an explicit existing
enrollment selected by OS-authorized administration. Bind its stable identity,
current live revision and unchanged grants/denial into approval. New enrollment
cannot smuggle that selector into its own approval. Commit replacement and
invalidate stale access/pending/completion sessions through the same coordinator.
An owner may replace credentials on a denied enrollment; it remains denied.

The first repair consumer, 5.1.1, adds one positive signed-64-bit
`owner_recovery_epoch` to the existing enrollment row through the existing
authority startup/schema writer. Initialize existing and fresh enrollments to 1;
preserve prepared receipts, grants, denial and inactivity. No second registry or
migration mechanism is introduced. Only a completed independently owner-authorized
recovery or approved OS-local pairing repair increments this epoch. Ordinary
access rotation, grant/denial changes, contact, renewal and unauthenticated
requests cannot change it. Reject malformed, nonpositive or exhausted epochs
without partial mutation. Upgrade/restart tests must preserve prior receipts and
reject unknown future schemas. Save the epoch in public enrollment metadata and
the existing private client credential transaction; ordinary rotations retain it.
The epoch is concurrency metadata, never an authentication credential.

5.1.1 also upgrades the exact version-2 private lifecycle record introduced by
4.2.1 to version 3 under the existing per-selector/custody lock, before any
recovery request or ordinary lifecycle write. Validate the recognized version-2
public enrollment/trust/receipt binding, initialize its public epoch metadata
to 1, and atomically save it in the same private credential transaction. Preserve
all keys, trust, receipts and pending/predecessor state, including an explicitly
lost access key; migration cannot require possession of the key being recovered
or manufacture missing private material. An exact version-1 enrolled record first
uses the existing 4.2.1 version-1→2 migration under that same lock, then this
version-2→3 conversion. Do not repeat either migration on an already converted
record, alter an immutable historical receipt, or delete the only durable source
before the version-3 replacement is durable. Fresh clients write version 3 with
the enrollment's returned epoch; every lifecycle reader/writer preserves it.

Epoch 1 is justified only for the recognized pre-epoch format: no owner-epoch
repair existed when it was written, and the server's one-way migration initializes
the corresponding enrollment to 1. This is a local format upgrade, never a guess
at current server state. If a later owner/pairing repair has already advanced the
server epoch, this stale migrated client fails the authoritative comparison and
needs that repair's public result metadata or explicit local pairing guidance.
It cannot learn the new epoch from public issuance. Version-3 records missing an
epoch, unknown versions, malformed records and overflow fail closed, without
silently defaulting to 1. Torn-save, restart, concurrent ordinary rotation,
first owner recovery with a lost key/denial/inactivity, and already-superseded
legacy-client cases belong to 5.1.1's migration tests.

### Non-monopolizing request, offline authorization and access commit

`recover-request` generates replacement access keys in private client custody,
then obtains a **stateless** challenge cookie over the verified server's fixed
recovery control. Its version-1 public request binds purpose, request/operation
UUIDs, server/owner/agent/enrollment IDs, the locally retained expected
`owner_recovery_epoch`, a random 32-byte challenge, creation/expiry and exact
replacement SPKI plus optional portable binding. It expires after ten minutes
and is at most 64 KiB including certificates and proofs. A purpose-separated
ES256 JWS with typ `arbiter-recovery-challenge-v1` authenticates those exact bytes
using the existing server-held backup-origin signing key. This key cannot
authorize recovery. The offline owner file already pins that server's origin
SPKI; the offline command verifies this signature through that pinned key,
never an incoming JWK/root. No new operator key, trust store or secret export
is introduced.

Request issuance allocates **no per-enrollment pending slot**, row or durable
candidate. It only uses the existing globally bounded carrier/crypto admission
while serving the request. Multiple proposed keys may obtain independent cookies;
one cannot exclude another. New-key possession bounds a usable request but is
not owner authority. Cookie issuance does not look up enrollment state. It signs
the bounded caller-supplied expected identity and owner-epoch fields in the same
response schema for known, unknown, stale, inactive and denied enrollments.
Only owner-authorized completion checks authoritative enrollment binding, epoch,
activity and denial state. Invalid public schema or possession proofs fail
generically without revealing accounts or specific private state. Transient busy
is generic, not a per-enrollment reservation. Expiry or a competing completed
owner repair requires a fresh request and authorization; retries never slide
expiry. The expected epoch comes from retained public enrollment metadata even
when the private access key is lost. Ordinary compromised access cannot advance
it. Public issuance never discovers or returns current server-side credentials,
epochs or service revisions. A stale client after another legitimate owner
repair needs that repair's resulting public metadata and a new authorization.
Do not add unauthenticated state discovery or accept a missing epoch in the
new format as current; only the exact local legacy-format migration above may
initialize 1.

The existing offline `recovery authorize` command verifies cookie signature,
registered owner/server binding, strict purpose/schema and expiry. It displays
the exact identity/change and expected epoch, reads the private operator file
and signs only these exact bytes with typ `arbiter-owner-recovery-v1`. Private
owner material never leaves that machine. Completion carries this JWS, original
signed cookie and a fresh replacement-key/exporter signature. Under the live
writer, independently select the enrolled recovery verifier and verify owner
authorization and new-key possession. First check for the exact previously
consumed operation/cookie/new-key result with its retained authenticated binding;
only a new mutation checks authorization expiry and compares the expected epoch.
Require a freshly generated replacement key distinct from current access.

In one conditional transaction, compare and increment `owner_recovery_epoch`,
replace whatever access credential is current, consume the operation/cookie digest
and retain its exact result including the new epoch. First valid owner completion
wins; another operation authorized for that old epoch is stale. Ordinary access
rotation before request, while owner authorization is offline or immediately
before writer commit must not invalidate the owner authorization or prevent
replacement. Grant, denial and inactivity changes do not invalidate it either.
Read and preserve latest grants, denial and other restrictions under the writer;
advance `live_revision` from its current value for session invalidation without
requiring the offline client to know it. Arbitrary unauthenticated requests cannot
create or overwrite this receipt. Preserve historical bytes; owner-authorized
replacement can repair expired/inactive access, but cannot clear denial. At
completed owner repair, set last-contact/inactivity from actual completion time
under the unchanged 180-day policy. Incomplete or unauthenticated traffic cannot
refresh it. Invalidate compromised current/predecessor access, pending rotation,
stale recovery and completion sessions atomically. Pairing repair uses the same
epoch increment and supersession rules; two owner repairs against one epoch
cannot both commit.

The activated replacement key can reconcile the exact result through fresh
possession after a lost reply without reapplying the mutation. Authenticate the
original operation/cookie binding and replacement key before stale-epoch rejection.
Receipt retrieval does not depend on the ten-minute authorization expiry. A later
owner repair supersedes this receipt authority; it never clears a later denial.
Use existing latest-result retention and bounded decoding. Save returned epoch,
credential and exact receipt together through the existing private client
transaction before publication; a save failure retries the same result.

Tests continuously issue attacker-generated valid new-key requests while the
legitimate owner completes, including stolen-key rotation before request, during
offline authorization and before writer commit. Cover competing owner/pairing
repairs, expiration, grant/deny/inactivity changes, migration/overflow/corruption,
restart and every lost-result/save boundary. Ordinary rotations and service-state
changes must allow recovery with current restrictions preserved and one owner
approval. A competing completed owner repair fails stale or reconciles its exact
prior result. Compare public cookie fields across known, unknown, stale, inactive
and denied cases; each echoes only supplied expected fields without lookup.

### Portable signing and partial multi-server recovery

Portable replacement is **one key, separate server authorizations** through the
already accepted `identity replace-request` → `enrol recover-request
--portable-request` → offline `recovery authorize` → `enrol recover` journey.
The private client replacement record stores one new portable key and the public
binding: stable agent/owner IDs, original issuer certificate/SPKI fingerprints,
old portable certificate hash, new SPKI, operation UUID and new-key possession.
Each server's cookie and owner JWS covers that complete binding as well as its
own replacement access key. An owner signature is authorization, not an X.509
issuer signature. Neither ordinary enrolled access nor portable possession alone
can request a different portable key or another agent's certificate.

At the original issuing server, owner-authorized completion checks signing
eligibility only if its **locally held owner-issuer private key** matches the original issuer
SPKI/owner ID and still-valid registered issuer certificate. A remotely registered
public issuer is never enough. The server's registered recovery verifier must be
the verifier for that owner; do not let this server's administrator authorize a
different owner's identity. There is no existing signing control to reuse:
5.4.1 adds this narrowly purpose-bound handler to the fixed recovery control and
live writer, within the existing public request/authorize/complete commands.

Completion verifies the independent owner JWS, replacement access/exporter and
replacement portable-key signatures, exact original agent/enrollment binding,
expected owner-recovery epoch, current issuer eligibility and original
certificate provenance. Bind the exact original issuer identity/certificate in
the owner authorization; resolve its current active registration and matching
local private key under the writer, without asking the client to discover an
aggregate service or issuer registry revision. Independent
owner authorization and the original legitimate local issuer permit replacement
portable certification even when this server's enrollment is denied. Preserve
that denial, grants and every other server-local restriction. Portable issuance
confers no ordinary service access and cannot clear or bypass denial.
Prepare the exact normal-profile leaf for the new portable key, then atomically
commit access replacement, issued certificate/result and portable-binding
revision under the same writer; failure before commit activates neither. A
simultaneous owner/pairing repair that advances the epoch or issuer removal makes
the guarded transaction fail, not a partial issue. Ordinary access rotation does
not veto independent owner repair. Grant, denial or inactivity changes do
not invalidate this owner authorization. Preserve current grants and denial
under the writer; reset inactivity only through the completed owner-repair rule
above. Denial remains in force before and after issuance. Stable operation retries retrieve this exact certificate
only after new access **and portable** key possession; they cannot mint again.

The client verifies normal role/issuer/agent/key/time correspondence, privately
saves the returned certificate and receipt, then atomically publishes that same
portable key/certificate under its identity lock. Record a completed receipt
before selector publication so a crash/lost reply reconciles without another
owner authorization or replacement key. Per-server access records and their new owner-recovery epochs are promoted
only from their own exact verified results. No second enrollment approval occurs.

Other already-enrolled servers consume their own challenges and owner signatures
and replace only their local access credentials. They neither sign for the
original issuer nor trust a new issuer automatically. These recoveries may finish
before the original issuer is reachable: keep the public old certificate as
history and new portable credential explicitly pending; ordinary access does not
require a currently valid portable leaf. Once the original issuer's exact result
is saved, publish the shared portable certificate once and record each server's
independent completion. Retry only unfinished authentication/result exchanges,
never user operations. Fresh enrollment elsewhere waits for legitimate issuer
certification and that server's independent issuer-registration rule. An absent
original enrollment, unavailable/expired issuer, missing signer or wrong owner
leaves portable certification pending with restore/issuer-registration guidance;
never mint a replacement CA or attach the old leaf to a new key.

### Same-key issuer and portable renewal

Keep issuer validity 3,650 days, leaf365, five-minute backdate and renewal windows
366 days/30 days before expiry. In5.5, local authenticated lifecycle maintenance
renews an owner issuer using **that same locally held key**, owner ID and CA
profile while the current issuer is still valid. Sign the new self-signed root
and a bounded purpose `arbiter-owner-issuer-renewal-v1` statement over exact old
and new certificate hashes, unchanged SPKI/owner, issuer revision and operation
ID. Persist the new certificate, statement and result atomically before serving
it; a lost result returns identical bytes. This is certificate-time renewal,
not a new identity/key authorization or a general remote CA-issue interface.

An enrolled client fetches this public statement from the remembered issuing
server before supplying credentials to a changed certificate. Verify the actual
channel's unchanged authority/key and old trust, both exact certificate profiles,
same SPKI/owner, old certificate still valid locally, monotonic issuer revision
and the signed old→new binding before saving it. For another server's exact-
fingerprint public registry, forward this same bounded public statement through
an authenticated lifecycle renewal control. Its writer must find the exact old
active registered certificate, still valid **at that receiving server**, and
verify unchanged owner/SPKI/CA constraints, statement and self-signature. Retain
the old fingerprint as provenance and add the exact renewed-certificate alias
under the same trust identity/revision. Removal/denial of the original trust
blocks this transition; it cannot resurrect inactive trust, change issuer key,
register an unrelated CA or authorize new accounts. No incoming root authenticates
its own first registration. A missed validity window needs explicit legitimate
registration/restore guidance, not automatic expired-root acceptance.

For same-key portable leaf renewal, the original issuer's strict ordinary
`POST /api/v1/lifecycle/portable/renew` consumes a bounded version-1 request with
purpose `arbiter-portable-renew-v1`, exact server/owner/agent/enrollment IDs,
current issuer/leaf hashes, unchanged portable SPKI, expected live/issuer revisions,
operation ID and portable-key/exporter proof. Require accepted active access,
no denial/inactivity, recorded agent binding, matching locally held issuer key
and still-valid original portable leaf/registered issuer. Issue only the same
agent/key/profile with renewed dates; atomically save the exact result and
recorded portable-certificate revision. Wrong key, missed leaf validity or issuer
loss requires owner recovery, never access-only recertification. Client checks
and saves issuer continuity first, then the leaf, using existing private custody.
Lost result uses the same operation and both-key proof, not another issuance.
Renewal does not rotate access, change grants or make portability native authority.

Ownership:5.1.1 pairing repair and one epoch migration/public client metadata;
5.2.1 stateless request/JWS/offline authorizer;5.3.1 live once-only epoch commit/result;5.4.1 original-issuer signing and partial multi-server
client orchestration;5.5 same-key issuing/registry/leaf renewal. Focused tests in
each owning cut use the actual fixed/ordinary controls and durable client state.
The two-server parent journey preserves independent grants and denial, survives
attacker request floods, loses every result/save boundary, removes original
issuer availability and races renewal/removal/recovery without a second approval.

## Milestone 6 — server identity and certificate continuity

Store server transitions in the same authority DB, keyed by monotonic local
transition revision and operation UUID. This is local trust-history ordering,
not a migration epoch/fencing system. Each bounded signed record contains version,
purpose, durable server ID, prior authority SPKI/certificate hash, next authority
SPKI/certificate hash, revision, operation ID and reason. Staging verifies the
new key/certificate and immutable old state before publication. New authority
possession signs the same statement; planned transition also carries old authority
endorsement. Compromise transition instead requires the independent registered
owner signature on the exact replacement/challenge and cannot be authorized by
the old key alone. Retain at most 32 records per reply and page by exact prior
fingerprint/revision; retain history needed within the allowed client lifecycle.
Missing or conflicting history stops with repair guidance, not arbitrary roots.

The live local-control owner reserves the same coordinator writer, stages key
material privately and publishes active authority plus transition/result together.
The stopped owner uses the same exclusive instance lock; there is no concurrent
direct DB writer. Existing access leaves keep their exact accepted DER, live
revision and recorded issuing-authority verification until legitimate access
rotation. Historical issuer **public** keys verify those exact records only;
they cannot issue new accepted credentials or authorize the successor server.
Do not require all clients to rotate simultaneously or trust arbitrary leaves
signed by an old compromised CA.

Clients retrieve only bounded nonsecret transition material before sending access
credentials/capabilities. Verify the chain from remembered trust or independently
registered owner proof to the actual new channel key, including fresh new-key
exporter possession. Persist trust under the existing selector lock before any
ordinary credential is supplied. After adopting an owner-authorized compromise
transition, reject superseded old-authority transitions and forks. Before learning
an independent compromise repair, a client cannot magically diagnose compromise
of its still-trusted peer; this protocol does not claim retroactive detection.
A replayed record cannot roll client trust backwards. Failed save retains prior
trust and explicit repair guidance; no operation is submitted or replayed.

Same-key certificate renewal uses the existing issuer/leaf windows and purposes,
not a scheduled identity-key replacement. Verify the matching key/ID and store a
new certificate only through still-valid registered authority. Missed trust-root
validity needs independent owner recovery or explicit pairing; do not accept a
peer-supplied expired root's self-renewal. Outer HTTPS and URL changes are separate.

Ownership: 6.1 server publication, 6.2 client adoption, 6.3 independent compromise
repair, 6.4 same-key renewal. Parent acceptance runs online and long-offline
clients, lost result/restart, multiple replacements, missing/forked history,
missed validity and retained access/grants/denial without exposing credentials
to a substituted server.

## Milestone 7 — encrypted creator-bound server artifacts

First, 7.1.1 adopts the selected shared binary age/X25519 backend and adds the
Python/Go dependency metadata and first-use native/install/advisory checks. It
uses this backend for the real recipient-possession challenge below. This is
the first executable consumer, not a foundation-only cut. Preserve the current
Python/Go floors and OS/architecture matrix; a failed first-use check blocks
7.1.1. Later 7.2 extends the same backend to bounded streaming, encrypted
metadata and sticky I/O/finalization checks; 7.6 extends integrated packaging
and contention coverage. No second cipher implementation or format is added.

Register one current X25519 recipient version per enrollment through live access.
The server encrypts a fresh 32-byte challenge to the proposed recipient; return
its hash through the authenticated request and bind both access signature and
new recipient proof to enrollment/version/revision/exporter. Only then replace
current recipient. Retain old private recipient keys locally and server storage
keys while referenced by unexpired artifacts; a bounded 24-hour artifact maximum
and no replacement while another retained predecessor is needed prevent unbounded
key history. Recovery may explicitly lose old transient artifacts; do not turn
access rotation into recipient deletion. Public keys never authorize service.

A synchronous plugin receives immutable creator/enrollment/account context from
the coordinator. It cannot nominate another creator. Reserve artifact count,
50-MiB plaintext and worst-case ciphertext/metadata disk before reading producer
bytes. Use binary age X25519 for exactly the registered client recipient and
server storage recipient; bound header parsing to 16 KiB and expected stanza
count/size before general recipient handling. No passphrase/plugin/KDF attacker
input. For up to two recipients, reserve at most plaintext + 64 KiB total payload
overhead, plus bounded encrypted metadata/index; verify this bound against the
selected backend before activation and fail closed on unexpected overhead.
Actual bytes, including incomplete staging and consumed files retained by readers,
count toward 1 GiB and 2,000 slots. Do not lower the 50-MiB plaintext limit.

Write ciphertext privately, hash measured ciphertext and plaintext incrementally,
check sticky backend errors/finalization, flush and publish atomically. Encrypt
metadata/content details separately for the same recipients. The private index
contains only artifact/enrollment/account/recipient-version references, nonce
verifier, consumption/deadlines, lengths/hashes, file/quota references needed for
authorization and cleanup. Metadata is not plaintext in an outer sidecar. Server
inspection decrypts under its retained storage key into a bounded reader; no
persistent plaintext payload is created. Cleanup holds physical reservation until
all actual readers/writers stop and the file is deleted.

The authenticated descriptor has version, durable server/agent/enrollment IDs,
origin account, artifact UUID, recipient version, age format identifier, plaintext
and ciphertext lengths/SHA256, expiry and capability. Hold it privately in client
memory; never learn trusted origin from incoming ciphertext metadata or public
HEAD. It is delivered only to the authenticated creator under native TLS.
Bound metadata/descriptors to 64 KiB. Untrusted cipher/header errors are generic;
no descriptor, nonce or content enters routine logs.

HEAD and descriptor reads recheck creator + account grant + nonce + live revision
without consumption. GET commits consumption under the existing store lock and
coordinator token **before** opening output. Crash/failure after that point stays
consumed. The same final-write barrier blocks further delivery on grant removal
or denial. A backup intentionally omits transient artifacts; restore cannot
resurrect their capabilities. Preserve ten-minute idle and 24-hour maximum TTL.
After encrypted writing, quotas and authorized GET pass, 7.5.1 activates
the plugin adapter. Enable both IMAP exports only through encrypted delivery.
Exercise real mock-account operations, creator and grant checks at descriptor
and consumption time, single-use reads, cancellation and replay classification.
Suppress obsolete handling strings in `deliver`. Provide no command guidance
until the corresponding client is installed and tested. Legacy ownerless files/routes remain closed and confined cleanup
never scans mail, arbitrary state or client files.

Ownership: 7.1.1 recipient custody and shared backend first use; 7.2 streaming
encryption using that backend; 7.3 quotas and
restart; 7.4 origin/consume; 7.5 all plugin/inline activation; 7.6 native contention
and packaging extension. Parent check covers both recipients, genuine 50-MiB
boundary, tamper/truncation, shared-account nonce theft, slow/revoked GET,
full-disk/orphan recovery and real mock SMTP/IMAP creation/inspection.

## Milestone 8 — four explicit client processing paths

8.5.1 owns the final server-emitted handling instructions and installed CLI
checks. Exercise `deliver` through both IMAP exports. Require explicit
`with-stdin URL --stream true` or `--stream false`, `with-temp URL
--allow-plaintext-temp` and `save-decrypted URL PATH`. Remove all old
`artifact save` suggestions. Keep deliberate plaintext consent explicit.

Use the HLD commands exactly. `with-stdin` consumes a required literal string
`true` or `false` after `--stream`; do not use a parser whose Boolean flag leaves
`false` as an argv item. Reject omission, duplicates, mixed path flags, invalid
values and bad child argv **before consuming GET**. The `--` separator begins
child argv; child flags are not Arbiter flags. Use existing argv execution and
`{}` path substitution; no shell-string evaluation. Configured enrollment and
its explicit override apply to all four modes.

One process-wide four-transfer gate reserves worst-case staging/fallback before
GET. Reuse existing connect/header/idle-progress budgets and child stdout cap.
Child stdout/stderr handling remains bounded with concurrent pipe draining;
backpressure and cancellation must not leak a child or actual file/crypto owner.
No timeout or verification failure repeats consuming GET.

With `--stream true`, validate descriptor/server/key context first and decrypt
age chunks straight into child stdin. Hash/length/finalization are checked to EOF.
On failure, close input/cancel the child under existing policy, return nonzero
and disclose possible already-performed effects. This is authenticated chunk
processing, not complete origin verification before first input. No plaintext
input file exists, although the selected tool can write its own output.

With `--stream false`, download once into reserved private ciphertext staging,
then establish the immutable read-only handle or bounded snapshot described below.
Fully verify that exact immutable source: cipher hash/length, age decryption into
a discard/hash sink, origin, plaintext hash/length and finalization. Only after
those checks pass may the child start and receive a second decryption of that
same immutable source. Before the verification pass, on POSIX, close all writable
handles, reopen and verify the same inode read-only,
unlink its pathname and retain only the read-only descriptor; on Windows use
private ACL and exclusive sharing after closing writable aliases. If the platform
cannot establish stable bytes, copy into one reserved immutable byte snapshot
before the verification pass. Do not verify a mutable file and snapshot afterward.
Keep the exact descriptor/key/version in memory through both passes. Four maximum
50-MiB snapshots plus bounded overhead are reserved before GET. Path replacement,
a late writable alias or a reopened filename cannot switch verified bytes.

`with-temp --allow-plaintext-temp` writes private plaintext staging and verifies
fully before giving the pathname to the child. Remove it after actual child/file
owners finish; crash cleanup is best effort, not secure erase. `save-decrypted`
uses private same-filesystem staging, full verification and native atomic
**no-clobber** publication; a preexisting final path, symlink or publication race
fails without overwriting. On POSIX use link/no-replace publication and directory
flush; on Windows use the existing no-replace WRITE_THROUGH adapter. No ambiguous
`save` alias. Explicit bounded `get --stdout` remains immediate output with honest
final failure, not a fifth verified-before-start promise.

The persistent export consumes one exported artifact-safe facade from the existing
identity package: `identity.PublishNoReplace` accepts only a private,
same-filesystem verified staging path and its bound final destination, checks the
source/destination/parent custody boundary, delegates the existing native
no-replace publisher once and flushes the parent. It does not expose identity
record encoding, custody selectors or a second publisher. 8.4.1 owns this facade,
its generic test and the POSIX, Darwin and Windows no-clobber/failure tests; the
CLI only calls the exported interface. A later implementation must prove the
existing-target, symlink, final-write, cancellation/close/flush and ambiguous
publication cases on each supported platform.

Ownership: 8.1 strict parser/immediate pipe; 8.2.1 encrypted temp/immutability;
8.3 plaintext temp; 8.4.1 persistent export and the artifact-safe identity facade;
8.5 installed process composition.
8.3.1 consumes 8.2.1.1. The installed driver in 8.5.1 follows 8.4.1.1.

Parent check runs real path-only/stdin tools for all choices, wrong descriptor,
truncation/EOF, path aliases, child failure/signals, four-transfer saturation,
rotation/denial and crash orphan cleanup on the supported native platforms.

## Milestone 9 — complete consistent application backup

9.1.1 preserves deployment-relative path resolution, mail account policies,
preview settings, folder rules and SMTP Sent-copy account dependencies.
Round trip the saved configuration under an isolated deployment root.
Fail a missing dependency before publishing a generation. Preserve literal
operation arguments outside configuration resolution.

Extend `generations.py`; its existing initial-authority DB selector is not a
complete backup implementation. A saved configuration generation contains the
selected effective application configuration, configured policies and materialized
actual secrets. Resolve only configured `oc.env` and `secret_file` references;
never dump environment or recursively copy an arbitrary host tree. Bound reads,
use private regular-file no-follow handles, compare identity/stat and content on
both ends of capture, and retry only the pre-publication capture on changed
sources. Fail if an application-required resolver/source cannot be captured.
Normalize saved secret references into private generation-relative files or
resolved protected configuration fields, so restore never depends on the old
host's secret path. Preserve nonsecret host-dependent application settings for
ordinary operator edits; OS/service/proxy/deployment wiring remains excluded.

Publish saved configuration only after schema/policy/secret validation under the
same writer barrier as authority changes. Runtime reload and its saved-generation
reference change together before new requests see it; failed reload keeps old
runtime and saved state. Export captures that reference while holding the writer
barrier, takes a SQLite `backup` snapshot including its keys/accepted credentials/
contact/deadlines/grants/completion history, then releases the barrier before
hashing/encrypting the immutable private snapshot. There is no snapshot made by
copying a live SQLite file or pairing independently chosen config/authority times.
Read-only export remains available during maintenance.

One admin job owns snapshot, staging/disk credits and output until actual cleanup.
Private source snapshots may contain plaintext server secrets; they remain in
server-owned protected temporary generation storage and are removed afterward.
Only the **encrypted bundle** is published to the external job destination. The
external job gets the public recipient; the owner file's private signer/decryptor
is never required for export and never bundled.

Use one uncompressed record grammar inside binary age. Prefix is fixed magic
`ARBITER-BACKUP-1\n`, a big-endian u32 manifest length, exact manifest bytes, a
big-endian u16 detached-JWS field length (exactly 172), and exactly that many
ASCII bytes; then files in manifest order, each u64 length and exact bytes, and a
fixed terminator followed by age-authenticated EOF. The exact ASCII
`protected_header_bytes` are `{"alg":"ES256","typ":"application/arbiter-backup-manifest+jws"}`.
`protected_segment` is their unpadded canonical Base64url encoding;
`payload_segment` is unpadded canonical Base64url of the exact retained manifest
bytes; and `signature_segment` is unpadded canonical Base64url of the fixed-width
64-byte ES256 `R||S`. The JWS field is exactly the ASCII
`protected_segment + ".." + signature_segment`, with an empty payload segment.
These fixed segments make the compact field exactly 172 bytes. Sign exactly
`protected_segment + "." + payload_segment`; encode each byte input once as
defined above. Reject an embedded payload, raw ECDSA, altered/noncanonical
protected headers, duplicate, unknown or critical protected fields, changed
payload bytes and malformed signatures. The backup-origin key ID is exactly the
manifest's canonical server UUID. Select its verifier only from that UUID's
entry in the external operator file's existing `backup_origins_spki` map; never
search another server's keys after verification fails. Require the manifest
owner ID to equal the external file's owner ID before accepting file records.
Missing, duplicate or mismatched registrations fail. The bundle cannot supply
trust or independently nominate a different key ID.
The signed manifest identifies format, owner/server IDs, snapshot UTC time,
schema/config generation, registered backup-origin key ID, explicit omissions,
and sorted unique relative path/size/SHA256 entries. Signature verifies exact
manifest bytes. No general archive reader, compression, links, devices, absolute
paths, duplicate/case-colliding paths, traversal, Windows reserved/device/
alternate-stream names or platform-ambiguous separator/normalization is
permitted. Use a fixed ASCII managed-path grammar.

Limits: one admin job, 4 GiB total plaintext records, 10,000 entries, 64 MiB per
entry and 1 MiB manifest. Reject before allocation/stream growth; length counters
use checked 64-bit arithmetic. Age header is bounded to the selected one-recipient
profile. Validate all hashes, signature and authenticated EOF; reject extra bytes.
The 64-MiB per-entry bound applies to the captured DB as well; an overlarge saved
application fails export honestly instead of silently omitting rows. Reserve disk
for immutable snapshot, encrypted staging and retained final output first.

Export writes a private same-directory temporary output, checks all backend
sticky errors/length/finalization, flushes and atomically replaces the explicitly
selected bundle path. It never follows an arbitrary destination symlink. A failed
job leaves the last good file intact; lost local command receipt is resolved by
that operation's recorded result/output hash, not blindly replacing it again.
The external scheduler owns startup/cadence/off-host storage/retention/alerts;
document verified SSH invocation and nonzero failure reporting, without cloud
integration, a built-in scheduler or a first-enrollment backup gate.

The shared 9.3 verifier accepts only this bounded detached compact JWS and its
exact RFC 7515 signing input over retained manifest bytes. Its fixtures reject
embedded payloads, raw-manifest ECDSA, wrong alg/typ, duplicate/unknown/critical
protected fields, noncanonical encodings, changed bytes and malformed signatures.
The same verifier tests one operator file registered for servers A and B.
Reject B's valid signature over an A-labeled manifest, swapped key/server IDs,
owner mismatch and missing or duplicate registrations. Accept an honest B bundle
through B's registered verifier. These cases use the same codec and fixtures
consumed by 10.1.

Ownership: 9.1 complete saved config/secrets; 9.2 coherent SQLite snapshot;
9.3 format/strict shared verifier; 9.4 local encrypted publication; 9.5 external
job and round-trip/concurrency extension. Parent acceptance changes grants,
rotation and configured file secrets while exporting, verifies a coherent
restorable result through external trust, and tests final-write/full-disk/
cancellation with exact omissions and last-good preservation.

## Milestone 10 — offline full restore and latest undo

The CLI loads recovery/restore primitives before application configuration/plugin
startup. Broken ordinary startup must not prevent restore. Acquire the existing
exclusive instance lock before reading mutable state; concurrent server start,
restore and undo fail busy. Validate safe parents/ACLs and reserve disk for staged
new generation, active state and retained undo. Never use hard links between
mutable active state and an immutable recovery snapshot.

Decrypt into a new private same-filesystem generation. Bound every record before
writing; accept only allowlisted managed files. Verify complete signed manifest,
all hashes and age EOF against the separate operator file, certificate/key/role
correspondence, DB integrity/schema and configuration/policy validity before any
active reference changes. Require the restored authority DB's owner/server IDs
and registered backup-origin SPKI to equal the signed manifest IDs and the exact
external owner/server/verifier tuple selected by 9.3. Reject a cross-server or
owner mismatch even when the signature is valid. 10.1 extends the shared A/B
fixtures with a correctly signed bundle containing the other server's DB and
with an honest B-to-B restore on a different host. The destination's prior
configuration does not redefine the bundle's registered identity. Restore runs
no plugin/network/mail operation. Incomplete
staging is unreferenced and removed under the stopped owner on restart. Unknown
schema or required migration outside the supported version range fails before
activation. No target-configuration merge or saved deadline reset.

Upgrade the existing control selector to one bounded record:
`{version:2, active:UUID, undo:UUID|null, publication:UUID}`. All three references
are published in **one** durable control replacement after referenced files and
generation directories are flushed. Record publication intent and exact target
hash using the existing restart reconciliation; recovery accepts only the exact
old complete or new complete control. A malformed/missing referenced generation
fails closed. POSIX uses same-filesystem replace plus directory flush; Windows
uses the existing WRITE_THROUGH publication adapter with private handles/ACLs.
Native process-termination tests, not mocked rename success, prove each boundary.

On successful restore, the stopped previous active generation becomes the latest
immutable undo snapshot; the staged restored generation becomes active. Only
then may unreferenced older undo data be removed. Failure before committed control
publication preserves both prior active and prior undo references. Saved contact,
expiry, denial and grants reflect the selected snapshot; warnings explain stale
restored authorization and later excluded changes.

Undo after use clones that immutable pre-restore snapshot into **another fresh
active generation**, validates and flushes it, then changes only active/publication
while retaining the same undo UUID. Running the server after undo cannot mutate
that retained point. Repeated undo after more changes restores that same point;
it does not toggle into redo. Next successful restore replaces the point;
`undo-discard` atomically clears the reference before deleting only its now
unreferenced data. No expiry, hard post-use cutoff, acceptance phase or redo
history is introduced.

Before restore/undo/discard print snapshot time, excluded later changes, restored
credentials/grants/denials, lost post-restore local edits and irreversible upstream
effects. Explicit invocation selects the action without another mandatory approval
ceremony. Ordinary host-specific configuration edits precede startup. Clients
retain identity but may need bounded predecessor authentication or explicit owner
repair; diagnostics must not claim knowledge of unseen newer client state.

Ownership: 10.1 offline decoder/trust; 10.2 lock/staging; 10.3 active+undo durable
publication; 10.4 repeatable undo/discard; 10.5 native kill/client composition.
Parent acceptance covers empty/existing host, malformed bundles, failed restore
preserving an existing undo, after-use repeated undo, disk/ACL failure and process
termination around every flush/intent/control switch on supported platforms.

## Milestone 11 — cooperative migration and authenticated handoff

Maintenance begin takes the existing live writer barrier, commits persistent
ordinary-dispatch/admin-mutation inhibition, invalidates affected tokens and
drains/cancels actual owners. Return completion only after real cleanup. Restart
reads this persistent inhibition before route admission. Export/status and explicit
maintenance end remain available; failed capture/destination startup does not
automatically clear maintenance. Fixed controls that mutate credentials are also
inhibited. The operator controls the one writable installation; no epoch, takeover,
cluster state or automatic fencing is added.

The runbook is: begin maintenance → export final coherent bundle → keep source
disabled → restore stopped destination → edit ordinary host settings → start only
destination in restored maintenance mode → run `maintenance end` locally on the
destination only → verify paired clients. Destination verification must prove that
ordinary dispatch stays inhibited before that explicit step and becomes available
after it, while the source remains disabled. Rollback after destination use can lose later
state; show the same stale-restore warnings and never restart source automatically.
Use isolated synthetic staging on its separate port when implementing the runbook;
no live account or installation migration is authorized here.

`handoff` configures a fixed destination URL on the disabled source. Its service
loads only the saved source identity/transition evidence and the immutable URL;
no ordinary API, enrollment, grant, rotation, receipt-write or recovery mutation
handler is registered. A bounded fixed control authenticates the remembered source
and returns that URL before operation submission. The client then verifies the
destination's same durable ID/current authorized key chain, persists URL under
its existing custody owner and only then starts ordinary credential negotiation.
No access certificate, account, capability or operation body is forwarded by the
handoff. Later destination key replacement uses its legitimate chain/owner proof
and needs no edit to the old fixed URL. Invalid/unavailable old URL gives explicit
configuration guidance; no arbitrary redirect or uncertain operation replay.

Ownership: 11.1 maintenance/drain/runbook; 11.2 fixed handoff/client adoption;
11.3 multi-client and whole-auth installed staging/matrix. Parent acceptance
migrates several clients with different grants, pending/completed rotations and
receipts; tests wrong destination, later replacement, offline old URL, failed
URL save/lost control result and post-use undo. Source remains non-mutating.

## Integrated acceptance, reviews and delivery boundary

| Governing parent outcomes | First owning work and integrated completion |
| --- | --- |
| R01–R03 | Preserve merged setup/enrollment; each new CLI stays lightweight and owner-separated; 11.3 checks the complete installation without external identity service, daemon or browser/provider framework. |
| R04–R06 | 3.2.1.1 retains identities/bindings; 5.1.1–5.5 own exact client repair and issuer authority; 6.3 owns independent server compromise repair; 11.3 checks two-server custody/grants/denials. |
| R07–R09 | Existing merged pairing/result evidence stays valid; 3.1.1/3.2.1.1 regress shared carrier/receipt, 5.1.1 tests repair without a second identity; 11.3 includes restart/lost-result fresh and reused enrollment. |
| R10–R12 | 3.1.1–3.1.4.1 transport/admission, 3.5.2 safe cutover, 3.7 real proxy/native budgets; each new control/backend owns its aggregate bounds and actual cleanup. |
| R13–R14 | 3.2.1.1–3.6.2 live grant/admission/output linearization, 3.5.2 installed cutover; 7.4/7.5 compose creator/account artifact access; 11.3 checks full cross-connection denial. |
| R15–R17 | 4.1–4.5 fixed lifecycle/fallback; 5.5/6.4 renewal; 6.1–6.3 server continuity; 10.5 and 11.3 cover stale restored clients and no uncertain replay. |
| R18–R20 | 7.1–7.6 encrypted origin/store/quota and 8.1–8.5 all four paths; 8.5/11.3 exercise native real-child behavior, cleanup and partial-effect truth. |
| R21–R22 | 9.1–9.5 useful complete signed encrypted snapshot/external job, verified round trip into 10.1; 11.3 checks ongoing post-enrollment/config-change backup. |
| R23–R24 | 10.1–10.5 stopped full restore, failure preservation, immutable latest undo after use and warnings; 11.3 checks multiple stale client histories. |
| R25 | 11.1–11.3 cooperative maintenance, final capture, stopped destination and non-mutating verified handoff across destination replacement. |

The final 11.3 gate runs complete setup/enrollment at two isolated servers,
authenticated policy/grants/denial, clocks/recovery/renewal/server replacement,
all four encrypted artifact paths, concurrent export/offline restore/repeated undo,
and maintenance/handoff with real previously paired clients. Run full supported
Python/Go/OS/CPU install and execution matrices, contention and failure peers,
required checks, isolated staging, dependency/release metadata and docs/help/skill
consistency. Unavailable tests remain unverified and block the corresponding
publication claim. Completing a milestone is not package release, deployment,
live-account authorization or permission to implement another scope.
