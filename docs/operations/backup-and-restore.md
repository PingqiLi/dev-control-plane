# Back up and rehearse a restore

Run backup on the Core host against the local database. Choose a new or empty snapshot directory. The online backup takes a consistent SQLite read view, copies its reachable cold objects under the GC boundary and verifies content digests. It records Git refs observed per project, the SQLite checksum and object checksums in `manifest.json`, then publishes the snapshot with a `COMPLETE` marker.

```sh
dcp --db <DB_PATH> backup snapshots/before-upgrade
```

Inspect each project's Git inventory, including `available`, `head_sha` and refs. Back up the authoritative repositories and required staging refs separately. Keep host secrets and configuration in protected backups. A refs inventory cannot reconstruct missing Git objects.

## Restore drill

1. Choose a fresh offline destination on a recovery host. Run the restore command below. It checks the completion marker, manifest, SQLite integrity, referenced objects and their content before installing state.
2. Compare project IDs, task counts and a known operation against your records. Inspect the referenced evidence.
3. Restore Git separately and compare the target ref and required staging refs against the snapshot inventory. Reconcile any differences before enabling writes. Restore credentials and point workers at the recovered repositories only after verification.

```sh
dcp restore snapshots/before-upgrade recovery/state
dcp --db recovery/state/state.sqlite3 project list
dcp --db recovery/state/state.sqlite3 status --project <PROJECT_ID> --operation <OP_ID>
```

Use `--force` only when replacing an existing offline destination is intentional. Keep the original snapshot for comparison.

## Identify the cold objects in a snapshot

Backup reads only objects reachable from the chosen database's isolated CAS. The portable archive always uses `state.sqlite3` and `cas/objects/`, regardless of the live database name. Restore validates that inventory, publishes `state.sqlite3` with its own `state.cas/` and writes `.legacy-imported` so a neighboring legacy directory cannot be reimported. A forced restore preserves unrelated entries in the offline destination. [Live CAS locations and migration](../concepts/storage.md#one-cold-store-per-database)
