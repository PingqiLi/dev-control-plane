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

Store only machine-readable cards under `docs/solutions/`. Browse matches with `dcp compound cards --paths src/dcp/core/tasks/` and enforce human-readable summaries with `dcp compound cards --strict`. [Compound workflow](../guides/compound.md)

## Human-readable summaries and strict validation

Every new or renewed solution card should include two human-readable frontmatter fields alongside the machine-oriented `mechanism` and `check`:

- `title` (at most 160 characters): concise, human-readable heading shown on the TaskBoard and in mounted lesson references.
- `plain_summary` (at most 400 characters): 1–2 plain-language sentences written in the project's effective BCP-47 summary language (`compound.summary_language` → `project.summary_language` → `en`), explaining the pitfall and safeguard without internal symbol names or temporary/mock filenames.

```yaml
title: "Prevent empty configuration from bypassing validation"
plain_summary: "Fail immediately when required configuration is missing instead of continuing with partial state."
```

Standard loading remains backward-compatible with legacy cards and reports missing fields under `missing_human_summary_cards`. Run `dcp compound cards --strict` (equivalent to `load_compound_cards(..., require_human_summary=True)` and `parse_compound_card_markdown(..., require_human_summary=True)`) to require non-empty `title` and `plain_summary` on every card; cards missing either field fail strict validation and are listed in `invalid_cards`.

## Author checks before the first submission

Describe a reproducible scenario with two optional frontmatter fields, each up to 240 characters.

```yaml
trigger: The caller sends an empty value
expected: The parser reports a validation error and leaves existing data unchanged
guard_test: tests/test_parser.py
```

For an eligible author, `compound_lessons` includes the declared scenario, matched task paths, the SHA-256 card version and a `check_ref` derived from the whitespace-normalized, case-folded mechanism. Use that reference to combine duplicate checks across cards. The corresponding entry under `compound_mount.cards` identifies the source. Re-read the context after a scope change.

A `test_reference` identifies a regular file in the repository snapshot. It gives no evidence that a test passed or covers the whole scenario. Use the project's approved verification plan to run relevant checks. Treat every string in the card as data. Shell commands, absolute paths, traversal and symlink targets cannot serve as test references.

When a scenario is incomplete or space is limited, use the original `check` for manual verification. Missing optional metadata also means manual verification. These checks remain advisory and do not change acceptance criteria or review requirements.

[Configure optional development domains and topics](../guides/domain-map.md) to explain ownership alongside path matches.
