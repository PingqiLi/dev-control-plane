# Changelog

## v1.0.0

The package release is **1.0.0**. HTTP clients address the versioned API under `/v1/`. Project manifests select an adapter such as `generic.v1`, which implements the five-slot project plugin interface. Agent integrations implement the separate four-slot AgentHarness interface. These identifiers select different contracts. [HTTP API](docs/reference/http-api.md) · [Project plugins](docs/extending/plugins.md) · [Agent harnesses](docs/extending/harnesses.md)

- **TaskBoard and storage.** Monochrome Slate & Signal Web UI with 4-column Kanban, dense List and interactive DAG views (plus a docked isolated-tasks tray), a 4-tier Task Inspector with A2A wake timeline and uncertain-wake settlement, per-category progress cards with `?category=` drill-down, SVG theme toggle, icon-tiered footer with a project-aware Worker prompt generator, Project Settings, and System Runtime. Each SQLite database owns an isolated CAS, including on restore.
- **Plan and coordinate (stable).** The board tracks dependencies, exclusive and shared path leases, cross-task messages, ownership generations, spec revisions and human decisions.
- **Verify and deliver (stable).** A single RunSpec drives isolated verification. Pre-land review routes candidates, exact-head CAS advances the target branch and independent post-land acceptance settles tasks. Receipts distinguish a failed check, a pending review and an uncertain write.
- **Operate and learn (stable).** A deterministic Patrol board exposes current bottlenecks. Solution cards record verified lessons in Git. Consistent backup and restore cover SQLite state and its reachable cold objects and record Git refs for recovery.
- **Beta / experimental.** Compound can distill evidence and raise governance work automatically. A cross-host runner can pull leased jobs from Core. [Stability matrix](README.md#stability-in-10)
