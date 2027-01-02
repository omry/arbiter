# Native authentication delivery status

The existing fixed-control transport uses a shared bounded TLS pump and unified
carrier byte ledger. Both WebSocket frame admission checks charge live adapter,
fragment, queued, TLS, worker-held, and outbound write-buffer bytes before
copying. Pump failure, cancellation, or disconnect closes the carrier while
running workers retain their lease, capacity slot, and byte credits until they
exit.

One deadline covers the first complete request header on every connection. The
HTTP guard reserves native capacity before an upgrade and hands the bytes that
follow the header to the carrier once, without copying the delivery. All paths
under `/api/v1/native/` and `/api/v1/enrollment/requests/` are reserved for the
native carrier. The guard accepts one strict upgrade form on them: an HTTP/1.1
`GET` with an exact native path, one valid value for each WebSocket handshake
header, no body, no extension and no subprotocol. Headers that a proxy adds are
allowed. Every other native request is refused and never reaches the ordinary
application, also when its path is written with a query string or
percent-encoding. A request whose target does not start with `/`, such as a full
URL, is refused on every path. The guard's own refusal sends at most one short
reply and does not wait for a peer that does not read or answer, with or without
outer TLS. A native request that only the ordinary HTTP parser recognizes, for
example after an ordinary request on the same connection, gets a normal 400
reply and close instead.

Ordinary access has its own strict TLS handshake, for private test peers only.
It uses TLS 1.3 and the protocol name `arbiter-native-v1`. The client must
present exactly one certificate: the access certificate that this server issued
at enrollment, valid now. A portable certificate, a certificate of another server
or any other client certificate is refused. The server takes at most 32 KiB from
the client in this handshake. The result names the server, agent and
enrollment. It is not an authorization: the live enrollment, denial and grants are
checked in a later cut. The server reads its own certificate for every
connection. After that certificate expires, the server still starts, and health
and local commands still answer, but every native handshake is refused.

The Go client loads an identity for this handshake only from a completely
enrolled record. It sends its access certificate only after the remembered server
has proved its identity on the same connection.

The Go client can now send ordinary HTTP over this handshake, for private test
peers only. No command uses it yet. Each request opens its own connection:
outer HTTPS, WebSocket upgrade, inner TLS. The outer server is not trusted, so
its certificate is not checked. It sees the address and the path of the
upgrade, but no client identity, operation or content. The server URL must use
`https`. The client checks the dates of its own certificate for every
connection, and it sends no request to a server that does not ask for that
certificate. It uses no proxy from the environment, follows no redirect and
never repeats a request. The connect timeout covers all steps until the
enrolled server has proved its identity. The response and download timeouts
start after that.

The client keeps these failures apart:

- The server or something in between refused the connection with an HTTP status,
  or the connection ended early. Nobody proved an identity, so this says nothing
  about access. The client reads at most 32 KiB of status and headers and
  ignores the rest.
- The server did not prove that it is the enrolled server. The client sent no
  identity.
- The enrolled server proved its identity, but no valid HTTP reply arrived. The
  cause is unknown: the server can be busy, or this client may not be permitted.
  The client says that the server closed the connection only after a TLS close
  notification. If the request was sent, its result is uncertain.

The carrier can also stream through the same TLS pump, for private test peers
only. Each direction stages at most `max_buffered_bytes`. When input does not
fit, the carrier stops reading, keeps the one delivery it already has and
continues in order as the consumer makes space. Frames that carry no data count
toward the control-frame limit, and many small frames are handled in short turns,
so one stream cannot hold up other connections. A successful stream ends with a
TLS close notification after all its data. Failure, cancellation or disconnect
ends the carrier without one.

The server can also read one HTTP request from such a stream and run an
application for it, for private test peers only. It uses the installed HTTP
parser and accepts one HTTP/1.1 request with a plain path, a header of at most
32 KiB and a body of at most the limit that its caller sets. It reserves an
operation worker right after the header, before it answers `100 Continue` or
reads the body, and the request keeps that one worker. Upgrades, `CONNECT`, full
URLs, trailers, a request with both a length and a transfer encoding, and more
bytes behind the request are refused. A refused request, a broken body and a full
worker pool end the connection without a reply, because no check of the client's
live enrollment has allowed one yet. Only `100 Continue` can come before a body
that then breaks. After a disconnect the worker and the native
connection slot stay taken until the worker has really ended. If the application
answers before it has read the whole body, the client still gets the complete
reply: the server ignores the rest until the client hangs up, for at most 10 seconds.

An ordinary connection has these time limits:

- The whole request must arrive within
  `arbiter.limits.native_transport.request_receive_timeout`, 30 seconds by
  default, counted from the end of the TLS handshake. Slow or partial data does
  not extend it. If it ends, the connection closes without a reply, and the
  request never runs. The value must be a positive number.
- While the application works on a complete request, the connection has no limit
  of its own. The limits of the operation apply.
- A reply ends when the server can hand no more of it to the network for five
  minutes, because the client does not take it. The same limit covers the end of
  the reply until the client hangs up or closes the WebSocket. Without outer TLS
  the server closes earlier, as soon as the network has taken everything.
- If the application answers before the whole request is here, the connection
  closes at most 10 seconds after that reply, and never later than the first
  limit.

Pairing and fixed control keep their 10-second limits. When the server stops, it
gives up its ownership of the state directory only after such work has ended.

When every crypto worker is busy, only a new handshake is refused. A later step
of an admitted carrier waits for a worker in arrival order, within the carrier's
deadline, so a burst of new handshakes does not end an active exchange. This also
applies to pairing and fixed control.

These internal changes add no public API route.

The authority database is now version 5. Each enrolled client has its live state
there: when it was last seen, when it becomes inactive, a revision number, the
digest of its access certificate and the accounts that the owner approved. The
server upgrades a version 3 or 4 database when it starts, or when a stopped
`authority` command opens it. The upgrade takes each value only from the saved
result of that enrollment. It keeps every denial and every cutoff, and it gives
no client more time or more accounts. If a record is damaged, the server does not
start and no record is changed or lost. The upgrade from version 3 has two steps.
If only the second one fails, the database stays at version 4. An older server
refuses a newer version, so stop the server and back up its data directory first
if you may need to go back.

`arbiter-server enrollment list --enrolled --state-dir DIR` asks the running
server for its enrolled clients. For each one it shows the enrollment ID, the
agent ID, the selector that the client printed, whether it is denied, the
cutoff, the last contact, the end date of its access certificate and its
accounts. It shows no key. Times are in UTC. Today nothing refreshes the last
contact of a real client, so it is the time of the enrollment. The existing API
does not use this state yet. If the saved record of a client is damaged, its row says so and
leaves out what cannot be read. Without `--enrolled` the command lists pending
requests, as before.

`arbiter-server enrollment deny --enrollment-id ID --state-dir DIR` denies one
enrolled client, by the exact ID from that list. **This is permanent.** No
command reverses it, and this agent identity cannot enroll again at that server.
**It does not restrict the existing API yet**, because that API does not check
enrollments. The server must be running. A repeated denial changes nothing and
succeeds. An ID that does not exist is an error.

A denied client can no longer fetch its enrollment result. If the server is
sending that result at the moment of the denial, it stops, drops what it has not
sent yet and closes the connection. Bytes that have already left the server
cannot be recalled.

`arbiter-server enrollment grant add` and `enrollment grant remove` change the
accounts of one enrolled client of a running server:

```console
arbiter-server enrollment grant add --enrollment-id ID --grant imap/personal --state-dir DIR
arbiter-server enrollment grant remove --enrollment-id ID --grant imap/personal --state-dir DIR
```

**Grants do not restrict the existing API yet**, because that API does not check
enrollments. Only a configured account can be added. An account can be removed
also when it is no longer configured. Do that if its name may be used again
later: a grant that is still stored would then be valid for the new account. The
reply says whether something changed, and `no such grant found` if there was
nothing to remove. Repeating a command is harmless. Adding a grant does not undo a
denial.

A denial and the removal of a grant go before other work. If something else is
changing the database, or another local command is running, they wait until that
has ended and then run next. Until then no other change or local command can
start, and one that needs the database only now is told that it is busy. This
takes at most five seconds in total. If that is not enough, the command says that
access was not changed. Only one such command can wait at a time.

An enrolled client can now also call an operation over its private connection,
for private test peers only. The server decides in this order:

- Before the request body, the enrollment must be live: known, not denied, before
  its cutoff, and with exactly the certificate that it got at enrollment.
  Otherwise, and also when the server is busy, the connection closes without any
  reply.
- If no account of the client offers the requested operation, it gets a plain "not
  found" before its body is read. Everything else that it may not know about gets
  the same reply: another account, a request without an account, and a path that
  does not exist.
- An account counts only while it is configured, also if its grant is stored.
- Directly before the plugin runs, the server checks the account once more. If the
  account was removed or the client was denied, or if its connection has ended,
  the operation does not run.
- If that happens while the operation runs, the operation goes on, because it may
  already have had an effect. The client gets no result.
- If that happens while the reply is on its way, the server drops everything that it
  has not sent yet and closes the connection. This also ends the reply to a client
  that reads slowly. What has already left the server cannot be called back. So
  treat a reply that stops early as no result, and check before you repeat the
  operation.

Before a denial reports success, the server ends every request that it has already
accepted from this client, on all of its connections. The removal of a grant does
the same for the requests that use this grant. A request that the server has not
accepted yet is checked against the new state, and refused if that does not allow
it. This also works while all private connections and all operation workers are in
use. An operation that had already passed its last check can still start or finish
after the command has reported success. Its result goes nowhere.

While such a change is being saved, the server sends nothing to the connections that
it affects. A reply that needs to go on at that moment is lost, also if the change
then fails.

An operation that already runs keeps its worker and its connection slot until it
ends, and the server never starts it a second time. If such operations take all
workers, requests of other clients end without a reply until one is free. Health
requests and local commands still work, unless the computer itself has no resources
left. Local commands keep their own time limit, and can say that the state is busy.
A server that stops does not wait for these operations. But a new server cannot use
the same state until the last of them has ended or the old process is gone.

The client can also ask over this connection what is available. It uses the same
paths as the existing API, but the replies contain only its own accounts, their
plugins and policies, and the operations that it can use. Nothing says that there
is more, neither a number nor an error. If an account that such a reply depends on
is removed while the server prepares the reply, the client gets no reply.

**Email replies and drafts need two grants**: the `smtp` account and the `imap`
account of the same name, for example `smtp/personal` and `imap/personal`. They
read the original message and write the draft in that mailbox. With the `smtp`
account alone the server shows only the operations to preview and send a new
email, and it refuses the others before it opens the mailbox. A call of a client
that has both accounts depends on both: if either is removed while it runs, the
client gets no result.

There is one exception. If you configured a Sent copy for an SMTP account, the
server saves it also for a client that has only the `smtp` account. The result
says only whether the copy was saved, the account name, the folder and, if it
failed, the reason and the type of error.

**Files will not be available over this connection** when clients start to use it.
The operations that export an attachment or an original message are then not shown,
and calling one gives "not found". If another plugin tries to return a file, the
call fails with `artifact_unavailable`. The operation itself may already have run,
so check before you repeat it. The existing API still returns files.

Grants belong to the configured name. A new password or another server under the
same name keeps them. Use a new name if existing clients must not get the new
account.

A private request also updates the last contact and moves the cutoff to 180 days
after it, at most once an hour. This never revives a denied or inactive client,
and a request never fails because of it. For each private request of a verified
client the server log has one line with the enrollment ID and the outcome. It has no
key, no account and no content. The outcomes are:

- `status 200` or another status: the server sent this complete reply. The log cannot
  show that it arrived.
- `not permitted`: the enrollment gives no access.
- `busy`: no worker was free, a change of the access was being saved or had just
  been saved, or the database did not answer in time.
- `access removed`: a denial or the removal of a grant ended the request.
- `error`: the server failed before it had sent a complete reply. Another log line
  says where the server failed, without any content.
- `no reply`: the connection ended first. For example, the client sent something
  invalid, was too slow, or hung up.
- `status 200, then access removed`, and the same with `busy`, `error` or
  `connection ended`: the server had begun to send this reply. The client can have
  nothing, a part, or even all of it.

Only a status tells that the operation was answered. After every other outcome the
operation may still have run.

Only one change of this database runs at a time. Any other change that is not a
denial fails at once and says that the state is busy. A read in a running server
waits at most one second for a change that is being saved. It then says that the
state is busy. Only startup and
the commands for a stopped server recover an interrupted write.

## The active enrollment

`arbiter enrol` makes a new enrollment the active one, after it is complete and
saved. There is nothing to configure and nothing to add to a command. **The commands
of this version do not use it yet**: they still use the existing API, whatever the
server requires. A later version of the client will use it.

The saved identity belongs to the directory of `--config-dir`. `--config-name` only
selects the configuration file. `arbiter enrol resume=SELECTOR` completes an
interrupted enrollment. For one that was complete before, it only confirms it, and a
newer enrollment stays the active one if it can be used.

Earlier development versions saved an enrollment beside the configuration file. With
a file in a deeper directory, for example `--config-dir client --config-name
nested/client`, the records are in `client/nested`. To complete or reuse such an
enrollment, give that directory: `--config-dir client/nested --config-name client`.

When the commands start to use the private connection, they will all behave like
this:

- They use only the private connection of the active enrollment. There is no way back
  to the existing API. `arbiter.tls_ca_file` has no effect on it.
- Without an enrollment, or if it has expired, a command fails before it opens a
  connection, and says to run `arbiter enrol`.
- A failure is shown with the exact text of the private connection, as described
  earlier on this page. It says whether the server proved its identity and whether
  the result of the request is uncertain.
- Every artifact download is refused before any request is sent.

One client directory has one active enrollment. For a second identity on the same
computer use another directory, with `--config-dir` before the command.
