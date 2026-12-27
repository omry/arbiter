# Authentication roadmap: milestones 4–11

Nothing here is ready to build. Each milestone needs its own reviewed design and
plan when its turn comes, based on the code that exists then. The
[requirements](requirements.md) still apply in full, and the
[high-level design](high-level-design.md) records the intended architecture.
All eleven milestones remain necessary for releasable authentication support.

| Milestone | Outcome | Requirements |
| --- | --- | --- |
| 4 | Automatic access-key rotation, late completion and one fallback key. **Deadline:** before the first access certificate is 365 days old. | R15–R17 |
| 5 | Repair and recovery of a client by the owner | R04–R06 |
| 6 | Planned and emergency replacement of the server identity, and renewal of the server certificate. **Deadline:** before the server setup is 365 days old. | R06, R17 |
| 7 | Encrypted artifacts bound to their creator | R18–R20 |
| 8 | Four explicit ways for a client to process an artifact | R18–R20 |
| 9 | Complete application backup | R21–R22 |
| 10 | Offline restore and undo | R23–R24 |
| 11 | Migration to another host | R25 |

The two deadlines are hard. No code renews these certificates today. See the
[cutover decision](implementation-plan.md#cutover-and-acceptance). Server
certificate renewal could be designed separately and earlier than the rest of
milestone 6.

Milestone 3 closes both IMAP artifact exports at cutover. They return with
milestones 7 and 8, which could be designed earlier if that gap matters.

Milestone 3 follows a set of [rules that keep these milestones possible](implementation-plan.md#fit-with-later-milestones).
Each later design must check itself against that table.

## Open findings

These come from the general (F) and Mythos (S) reviews of 2026-12-25 to 2026-12-27. They are
deferred, not fixed. The next design for each milestone must resolve them.

| Finding | Milestone | What the design must settle |
| --- | --- | --- |
| F2 | 4 | "Version 2" is ambiguous. The outer private record stays at version 1, while its nested provisional record is version 1 or 2. Name the lifecycle record distinctly, and migrate both existing formats. |
| S10 | 4 | A rotation can reach the end of its grace period with no candidate key. Define the result and its diagnostic. |
| S04 | 4 | Lifecycle controls add fixed deadlines. Decide whether they need reserved capacity on a busy server. |
| S15 | 4 | List the macOS and POSIX store files with the durability work that needs them. |
| S02 | 5 | An enrolled client could renew an issuer at another server over the network. Portable enrollment allows only local registration. Keep it local or get an owner decision. |
| S09 | 5 | R16 requires pairing to repair an inactive enrollment. The old draft also allowed an owner recovery file to do it. Follow R16 or get an owner decision. |
| F7, S13 | 5 | The old draft signed recovery challenges with the backup key. Use a separate key, or justify the second role in the high-level design. |
| S03 | 6 | Emergency replacement covers only the server identity. Replace the backup, issuer and storage keys as well, or state the remaining risk. |
| F6 | 7–8 | Enable each encrypted export only when a client can process it. The milestone 3 native client refuses every artifact download, so older clients fail safely. The format marker belongs to the milestone 7 design. |
| S16 | 10 | R23 lets a surviving client identity pair with a new server that was set up without a backup. The merged client refuses to reuse an identity when its saved server URL equals the target URL. A new server at the old URL is therefore refused. Compare durable server IDs after the server is authenticated, rely on the server's agent binding alone, or get an owner decision that a new identity is acceptable. Also say how the new server gets the lost server's owner-issuer certificate, and what happens when the client's portable certificate has ended: it lasts 365 days and only the lost issuer can renew it. |

F3 is fixed in the high-level design: ordinary key rotation cannot defeat an
owner recovery.

The [detailed 2026-12-22 draft](../archive/authentication-and-enrollment/later-milestones-draft-2026-12-22.md)
is archived as input. It contains the problems above and has no authority.
