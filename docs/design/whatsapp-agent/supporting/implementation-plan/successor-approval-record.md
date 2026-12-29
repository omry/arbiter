# Successor design acceptance

On 2026-12-29 the owner was given a plain summary of the changed design and asked: `Do you accept this design, with the 30-day default and the 1 to 3650 range? If so, I'll redo the stamps for all three documents and then prepare the code updates for delivery.` The owner answered: `It sounds okay to me. What do you need to continue?`

This accepts the design with these exact technical contents:

| Document | SHA-256 |
| --- | --- |
| `requirements.md` | `3fc4dad99c2bd390937df2a7b7b9f47f5261ac05d0490e1e459de678c89bbd07` |
| `high-level-design.md` | `b4daa85187db5a883b3649ff9bd7700380cdde1ed610a3e59de75fa2e0ca3a5d` |
| `implementation-plan.md` | `688d194cd0d3b4cc830a120db18db6531857919e59c30b16d618ce8711bff2c1` |
| `slices.json` | `2dc057085e46b4315a80112f7c71f7ecf6dc2182fb8a475185c60d9ca1c486fe` |

The summary covered the configurable `history_days` window, its default and range, deletion of older records, read-only treatment of older messages, the stable-timestamp assumption, and the need to update or recheck slices 1, 2, 3, 5 and 8 before slice 7.1.1. Mythos had reviewed these bytes with no remaining findings. 

## Changes after acceptance

[accepted-to-current.diff](accepted-to-current.diff) is the exact difference between the accepted text and the current text. Reversing it restores the accepted hashes above.

- Status annotations record this acceptance.
- An independent Mythos review then found seven defects. The corrections keep the accepted behavior and goals. The most visible one: a reply that WhatsApp reports as not sent, for example because of a rate limit, can be sent again later. Before, it was refused permanently.

The acceptance permits preparing the code updates for delivery. It does not authorize merging, releasing, deploying or operating a live account.

## Renewed approval of the changed reply rule

On 2026-12-29 the owner was asked: `If WhatsApp says a reply was NOT sent (too many messages per minute, a temporary outage, or a rejected token), should Arbiter allow the same reply to be sent again later?` The alternative offered was to keep the earlier rule and never resend. The owner chose `Allow it later`.

This approves the changed rule in `high-level-design.md` SHA-256 `f8db732daa06320686f1402132cdf27d63901e53cbc2082b4c1a2fc1f1911bb2` and `implementation-plan.md` SHA-256 `45ae3b9fbc17ddf7d9e57bff2282c4929db9171ae87a59467786088f687980db`. When it is unclear whether a reply was sent, the plugin still never resends it.
