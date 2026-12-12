# Verify domain matching during a release

Run the isolated regression before rollout. It uses a temporary database, a bare snapshot, a local checkout and two projects.

    python -m pytest tests/test_compound_domain_e2e.py tests/test_compound_domain_map.py tests/test_compound_domain_matching.py tests/test_compound_domain_ui.py

Confirm the restore rehearsal, previous release, worker health and idle delivery queue. Use the normal single-writer deployment procedure and [independent UI switch](../operations/ui-releases.md). Record the installed commit and wheel hash, active and previous UI digests, and health result in the operator log. Keep private endpoints and credentials out of the source tree.

With the installed package and CLI on PATH, check a mapped path and an unrelated sibling. Use a second project without a declaration to verify the original behavior. Supply the authenticated HTTPS UI origin where the deployment supports it.

    python scripts/compound_domain_smoke.py --project demo --path src/api/export.py --domain service --require export-check
    python scripts/compound_domain_smoke.py --project demo --path src/api/list.py --exclude export-check

The script issues reads only. It compares the installed CLI and HTTP results, checks for duplicate references and validates the optional UI index. Run strict card validation separately for projects that require human summaries. Use isolated author-context tests for exposure checks. A preview never proves that an author saw a card.

If results differ, recheck the repository tree and mapping hash before attributing the difference to a release. Stop rollout on unresolved drift. Use the previous renderer and verified service release for rollback. Preserve accepted writes.
