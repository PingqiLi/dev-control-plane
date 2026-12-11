# Storage and retention

SQLite WAL holds hot metadata such as task states, claims, operation versions and digest indexes. ContentStore compresses cold payloads and addresses them by digest so repeated content can share storage. Keep the database and cold store on the Core host. Use the [snapshot procedure](../operations/backup-and-restore.md) to preserve their relationship.

Pruning removes eligible old terminal records and unreferenced objects. GC follows durable roots and explicit pins, including task documents and active attempt snapshots. A 2 GiB target can remain exceeded while evidence is pinned. Check the receipt and the storage counters before reducing retention further.

```sh
dcp status
dcp --db <DB_PATH> recover prune --older-than-days 14 --cas-max-mb 2048
```

Verification worktrees share the canonical bare repository. Ordinary worktrees are removed after the job. An enabled warm pool reuses a bounded set of clean worktrees and drains at shutdown. Treat shared dependency caches as rebuildable, read-only inputs for jobs. Evict idle layers under cache pressure and preserve layers in active use. Monitor cache usage separately from cold evidence and Git object size.

## One cold store per database

A database named `<stem>.sqlite3` owns the adjacent `<stem>.cas/`. Other database names use `.dcp-cas/<name>/` with the full filename. Databases in one directory can therefore prune independently, even when they have the same stem. On first use with an old shared `cas/objects/`, DCP links the objects reachable from that database into its own store, or copies verified objects across filesystems. The per-database `.legacy-imported` marker records completion. The legacy objects remain available for other databases to import.

Workers checking the same project, commit and `plan_digest` can wait on an active verification and reuse its passing result. A fresh verify with `--no-reuse` bypasses reuse. [Verification flags](../reference/cli.md#verification-schedules-and-snapshots)
