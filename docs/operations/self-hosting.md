# Self-hosting

On one host, `dcp up` starts or reuses a loopback API, embedded workers and the TaskBoard. Keep SQLite, the content store and canonical Git repositories on durable local storage. Check the printed UI address, then use `dcp doctor` in an anchored repository to inspect its connection, authority and verification prerequisites.

## Remote API clients

Place TLS termination or a secure tunnel in front of Core. Configure principals in an auth file, set the token in the server environment (at least 16 characters) and give each client only the scopes and projects it needs. A read-only principal in JSON:

```json
{"principals":[{"name":"reader","token_env":"DCP_READER_TOKEN","projects":["orchard"],"scopes":["projects:read","tasks:read","operations:read"]}]}
```

```sh
dcp serve --auth-config auth.json --host 127.0.0.1 --port 8780 --workers 4 --log-file core.log --log-max-bytes 10485760 --log-backup-count 3
```

A remote client selects the server with a [client profile](../reference/configuration.md#client-profile-and-checkout). A separate pull runner (beta) uses a principal with `runner:execute` and a project scope. Keep the worker's candidate repository and verification toolchain available on the execution host.

## Browser access behind a trusted proxy

Authenticate users at the proxy, strip any incoming identity header, then set it from the authenticated session. Route to a loopback-bound Core. Save a separate proxy TOML file:

```toml
origin = "https://board.example.org"
allowed_users = ["operator@example.org"]
identity_header = "X-Forwarded-User"
```

```sh
dcp serve --host 127.0.0.1 --auth-config auth.json --trusted-proxy-config proxy.toml
```

Core checks the allowed host and identity and requires the allowed Origin on mutations. Use `dcp status` for queue, storage and service counters. Compare queue growth with available worker capacity and inspect the rotating log for the affected operation.

## IPv6 and verification workers

Bind to IPv6 loopback with `dcp serve --host ::1 --port 8780` and open `http://[::1]:8780/ui`. The server also accepts a quoted bracketed host argument. Give each SQLite database its own adjacent cold store on durable storage. [Database and CAS layout](../concepts/storage.md#one-cold-store-per-database)

Workers sharing Core reserve verification by project, exact commit and plan digest. A second worker can wait on the matching active run and reuse passing evidence. Use `--no-reuse` on verify for a fresh execution. Docker job and sidecar names use sanitized run IDs, with a digest suffix when the ID needs shortening or character replacement. Use the verification receipt to correlate a container with its full run ID.

### Optional elastic candidate broker

A trusted host operator can bind an owner-only Unix socket at
`<database directory>/elastic-candidates/<project_id>.sock` (directory mode
0700, socket mode 0600, both owned by the Core user). This gives the operator's
broker the same trust over CI verdicts as a verification runner. Only enable it
for isolated Docker verification with trusted, pinned tools. Keep this directory
outside checkouts and container mounts. No listener means ordinary local CI.

For an eligible targeted task candidate the listener immediately sends the
byte `1` when available. Core sends one JSON line containing `nonce`, `plan`
(the resolved RunSpec without the local source path), and `digest`. Supply the
exact Git commit separately. Use `.\n` as a heartbeat at least every 10 seconds.
Return one JSON line with the matching `nonce` and a `result` containing the
verification result and `plan_digest`. The frame limit is 2 MiB. Never accept
a command from a checkout as broker configuration. Verify the command allowlist,
resource ceilings, image identities and time window before accepting a plan.

Stop listening to drain the host. Close an offer to decline it. Stop the isolated
job if the connection closes. Core falls back on a disconnect, stale heartbeat,
invalid result or infrastructure refusal. Completed test failures remain failures.
No delivery credentials, branch updates or merge-tree checks are delegated.
