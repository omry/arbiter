# WhatsApp Agent Platform plugin

The goal is an optional Arbiter plugin that keeps provider credentials private and lets trusted local callers use operator-configured WhatsApp accounts under explicit policy. See the [requirements](requirements.md).

The [architecture](high-level-design.md) has a clean review and explicit owner approval. It uses one plugin, private binding/state, existing artifact capabilities and an operator-only registration/replacement adapter. All reachable callers share account policies; caller authentication stays separate.

The [engineering plan](implementation-plan.md) and [slice inventory](slices.json) cover enrollment, replay, source-keyed replies, statuses, media and installed-package integration. The inventory remains the canonical planning definition. The table below carries retained delivery status for the current campaign, including the reviewed replacement for slice 7.1 and its 7.1.1 continuation. Those delivery statuses do not change the planning inventory or establish implementation readiness by themselves.

<!-- awd:slice-table:start -->
| Status | Slice ID | Short description | Production lines | Test lines |
| --- | --- | --- | ---: | ---: |
| 🔎 In review | `whatsapp-account-plugin/1` | Enroll, replace and unenroll credentials safely | 850–1,250 | 1,100–1,600 |
| 🔎 In review | `whatsapp-account-plugin/2` | Receive updates with isolated replay | 350–500 | 450–650 |
| 🔎 In review | `whatsapp-account-plugin/3` | Send text replies without duplicate submission | 450–650 | 600–850 |
| ✅ Done | `whatsapp-account-plugin/4` | Apply independent read and typing policies | 100–180 | 160–260 |
| 🔎 In review | `whatsapp-account-plugin/8` | Install Pillow in shared test environments | 0–0 | 1–1 |
| 🔎 In review | `whatsapp-account-plugin/5` | Upload existing artifacts exactly once | 260–400 | 400–600 |
| 🔎 In review | `whatsapp-account-plugin/6` | Download, send and delete media safely | 350–500 | 450–700 |
| ↪ Replaced | `whatsapp-account-plugin/7` | Verify installation and publish complete operator documentation | 300–450 | 400–600 |
| ↪ Replaced | `whatsapp-account-plugin/7.1` | Verify WhatsApp installation, release notes and operator recovery | 315–450 | 390–530 |
| 🔎 In review | `whatsapp-account-plugin/7.1.1` | Verify installed plugins together, release tooling and operator recovery | 395–568 | 420–530 |
| | **Project total** | Current slices; replaced parents excluded. | **2,755–4,048** | **3,581–5,191** |
<!-- awd:slice-table:end -->

The owner accepted the successor design, including the configurable history window. See the [acceptance record](supporting/implementation-plan/successor-approval-record.md). Slices 1, 2, 3, 5, 6 and 8 have code that meets the successor acceptance, and slice 7.1.1 is implemented. All of them are in review as pull requests. Merging, a live-account check, deployment and package publication require separate authorization.

The requirements, HLD and current implementation plan retain their verified design-review evidence. Historical design reviews and approvals do not approve a new product checkpoint. Each remaining slice still needs current validation and review. The original owner account-setup messages and retained manual provide [declared provider inputs](supporting/implementation-plan/provider-source-notes.md); rollout checks require their own current evidence. See [fresh evidence and limits](supporting/implementation-plan/evidence-notes.md).
