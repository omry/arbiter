# Authentication design

Start with the [overview](overview.md) and the
[milestone 3 forecast](implementation-plan.md#milestone-3-forecast).

Only milestone 3 has an active plan: encrypted native transport, account grants
and live denial. It keeps Uvicorn and the existing HTTPS port. Native operations
stay encrypted end to end through a forwarding proxy. Overload handling is best
effort. Milestones 4–11 are a [roadmap](roadmap.md) and need their own designs.
All eleven milestones remain required for release.

Earlier reviews apply only to their exact bytes. This draft needs affected
review and grants no implementation or release authority.

- [Requirements](requirements.md) revise R12 and R16 and preserve R10.
- [High-level design](high-level-design.md) updates the B3 transport boundary and denial priority.
- [Implementation plan](implementation-plan.md): current detailed engineering for milestone 3.
- [Canonical slice inventory](slices.json): one ordered definition set; planning states are not delivery status.
- [Roadmap](roadmap.md): milestones 4–11 and their open findings.

Authority/setup and fresh plus reused portable enrollment are merged, including
2.10.1–2.10.4. No further authentication product work starts through this
design revision. Original consumed allowances and immutable review/receipt
history remain in their original records.

The [portable enrollment LLD](portable-enrollment-lld.md) remains historical
delivery authority for that merged correction. The old native LLD now points
to the current plan. The former plan and native LLD text is in version control at
revision `ab13e180470b`. Earlier design/security contracts, [decision evidence](evidence.md),
[review reports](reviews/README.md) and [archived interview](../archive/authentication-and-enrollment/README.md)
remain provenance. They do not reopen requirements or approve new design bytes.
