# Dev Control Plane documentation

Start with a five-minute disposable delivery, register a Git checkout you already use, or copy our drop-in agent template into your repository. [中文导航](zh/index.md) · [Project overview](../README.md)

In v1.0.0, browse 4-column Kanban, dense List and interactive DAG views (with a docked isolated-tasks tray), inspect per-category progress cards and drill-down (`OPS`/`UI`/`CORE`/…), follow cross-harness A2A messages in the 4-tier Task Inspector, check Project Settings and System Runtime, and locate each database's isolated CAS for backup. [TaskBoard guide](guides/taskboard.md) · [Storage layout](concepts/storage.md)

## Getting started

- [Run the local demo](getting-started/local-demo.md)
- [Onboard a repository](getting-started/onboard-a-repository.md)
- [Connect coding agents (drop-in AGENTS.md template)](getting-started/agent-setup.md)

## Concepts

- [Architecture and boundaries](concepts/architecture.md)
- [Tasks, dependencies and leases](concepts/tasks-and-leases.md)
- [Delivery and settlement](concepts/delivery-and-settlement.md)
- [Review and acceptance](concepts/acceptance.md)
- [Rework policy and repair budgets](concepts/rework.md)
- [Storage and retention](concepts/storage.md)

## Guides

- [Claim and deliver work](guides/worker-workflow.md)
- [Choose paths for each stage of a task](guides/path-coordination.md)
- [Verify parallel delivery](guides/parallel-delivery.md)
- [Resume work and resolve conflicts](guides/task-resumption.md)
- [Read the TaskBoard](guides/taskboard.md)
- [Connect GitHub](guides/github.md)
- [Coordinate workers](guides/coordination.md)
- [Find current bottlenecks with Patrol](guides/patrol.md)
- [Distill evidence with Compound](guides/compound.md)
- [Resolve development ownership from paths (Domain Map)](guides/domain-map.md)
- [Verify domain matching during a release](guides/compound-domain-rollout.md)
- [Measure rework timing and quality](guides/rework-metrics.md)
- [Prevent repeat fixes and measure the result](guides/rework-prevention.md)

## Reference

- [CLI commands and exit codes](reference/cli.md)
- [HTTP routes and permissions](reference/http-api.md)
- [Project and host configuration](reference/configuration.md)

## Operations

- [Self-host Core](operations/self-hosting.md)
- [Back up and restore](operations/backup-and-restore.md)
- [Upgrade and recover](operations/upgrades-and-recovery.md)
- [Independent TaskBoard releases](operations/ui-releases.md)

## Extending

- [Build a project plugin](extending/plugins.md)
- [Connect an agent harness](extending/harnesses.md)
- [Read and maintain solution cards](extending/solution-cards.md)

## Contributing

- [Contributor guide](../CONTRIBUTING.md)
- [Brand and interface guidelines](contributing/brand.md)
