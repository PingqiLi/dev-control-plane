# Upgrade and recover Core

Before replacing the running build, take a [state snapshot](backup-and-restore.md), preserve Git refs and note active operations. The Python ReleaseManager offers three rotating slots. Deployment tooling can stage a release into a free slot, verify its artifact and activate it with the stage receipt. The switch is atomic and serialized. Rollback selects the previous release. [Release manager implementation](../../src/dcp/core/releases.py)

On shutdown the server stops accepting new work, drains requests, workers and shadow reviews against a deadline, reclaims warm workspaces and closes the database. Restart with the intended binary and state directory. Check `dcp status` and `dcp doctor`, then inspect operations that were in flight. A binary rollback does not itself restore a database snapshot.

## Expired leases

On the Core host, inspect stale claims and operations. The local maintenance command handles expired leases:

```sh
# Recover expired leases in the local state database.
dcp --db <DB_PATH> recover expire-leases
```

## Uncertain operations

Look up the original operation, inspect the authoritative Git ref or provider receipt, and record evidence for the outcome. Resolve against the latest version. A timeout alone is insufficient evidence to queue another external write. [Step-by-step settlement](../concepts/delivery-and-settlement.md#resolve-an-uncertain-write)
