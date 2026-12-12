# WhatsApp Agent Platform plugin

The goal is an optional Arbiter plugin that keeps provider credentials private and lets trusted local callers use operator-configured WhatsApp accounts under explicit policy. See the [requirements](requirements.md).

The [architecture](high-level-design.md) has clean general/security review and explicit owner approval. It uses one plugin, private binding/state, existing artifact capabilities and an operator-only registration/replacement adapter. All reachable callers share account policies; caller authentication stays separate.

The [engineering plan](implementation-plan.md) has an accepted eight-slice scope with one [slice inventory](slices.json). It includes safe enrollment, replay, source-keyed replies, statuses, media, installed-package integration and user/operator documentation. Slices 1–4 have completed their required review and validation. The current delivery order is 1, 2, 3, 4, 8, 5, 6, 7; slice 8 supplies the shared test dependency before upload work. The table uses the retained campaign acceptance evidence.

<!-- awd:slice-table:start -->
| Status | Slice ID | Short description | Production lines | Test lines |
| --- | --- | --- | ---: | ---: |
| ✅ Done | `whatsapp-account-plugin/1` | Enroll accounts and replace credentials safely | 850–1,250 | 1,100–1,600 |
| ✅ Done | `whatsapp-account-plugin/2` | Receive updates with isolated replay | 350–500 | 450–650 |
| ✅ Done | `whatsapp-account-plugin/3` | Send text replies without duplicate submission | 450–650 | 600–850 |
| ✅ Done | `whatsapp-account-plugin/4` | Apply independent read and typing policies | 100–180 | 160–260 |
| ⏳ Pending | `whatsapp-account-plugin/5` | Upload existing artifacts exactly once | 260–400 | 400–600 |
| ⏳ Pending | `whatsapp-account-plugin/8` | Install Pillow in shared test environments | 0–0 | 1–1 |
| ⏳ Pending | `whatsapp-account-plugin/6` | Download, send and delete media safely | 350–500 | 450–700 |
| ⏳ Pending | `whatsapp-account-plugin/7` | Verify installation and publish complete operator documentation | 300–450 | 400–600 |
| | **Project total** | Current slices; replaced parents excluded. | **2,660–3,930** | **3,561–5,261** |
<!-- awd:slice-table:end -->

The owner authorized implementation and the reviewed prerequisite reorder. Next: qualify the replacement planning PR, deliver the shared Nox dependency as slice 8, then create a fresh upload checkpoint for slice 5. Superseded PRs 97 and 105 are closed without merging. The original history, accepted prefix, counters and budgets remain retained. Deployment and package publication require separate authorization.

The requirements, HLD and current implementation plan retain their verified design-review evidence. Historical design reviews and approvals do not approve a new product checkpoint. Each remaining slice still needs current validation and review. The original owner account-setup messages and retained manual provide [declared provider inputs](supporting/implementation-plan/provider-source-notes.md); rollout checks require their own current evidence. See [fresh evidence and limits](supporting/implementation-plan/evidence-notes.md).
