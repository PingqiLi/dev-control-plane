# Using solution cards

When a change touches a known failure mode, read the matching card's mechanism and run its verification check. The frontmatter records narrow applicable paths, evidence, freshness dates, guard tests and code anchors. Verify anchors against the current commit before renewing a card. Publish edits through ordinary Git delivery so the lesson and its evidence can be reviewed together.

| Area | Card and question |
| --- | --- |
| Core | [Preserve claim invariants](../solutions/core/preserve-claim-invariants.md) — what survives escalation, a path edit and expiry? |
| Core | [Module size and hot/cold storage](../solutions/core/god-file-ratchet-and-hot-cold-store.md) — where should large payloads and new behavior live? |
| Pipeline | [Exempt settlement deadlock](../solutions/pipeline/exempt-settlement-deadlock.md) — can exempt work still reach settlement? |
| Pipeline | [Strict schema and ratchet](../solutions/pipeline/openai-strict-schema-and-ratchet.md) — do reviewer schemas satisfy the provider contract? |
| Server | [Escalation metadata hygiene](../solutions/server/escalation-metadata-hygiene.md) — which fields survive a decision? |
| Server | [Exploratory AC signoff hash](../solutions/server/exploratory-ac-signoff-hash.md) — does signoff cover the current acceptance contract? |

Store only machine-readable cards under `docs/solutions/`. Browse matches with `dcp compound cards --paths src/dcp/core/tasks/`. [Compound workflow](../guides/compound.md)
