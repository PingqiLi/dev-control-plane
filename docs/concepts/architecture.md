# Architecture

A human or agent uses the CLI or TaskBoard to declare scope and claim work. Core owns the durable task, operation and lease state. A worker claims an operation, runs the selected policy and records a receipt. A pull runner can perform supported work on another host with a lease and report back. Git holds candidate objects and authoritative refs. Only the delivery path advances the canonical head.

| Python package | Responsibility and dependency boundary |
| --- | --- |
| core | Contracts, SQLite transactions, content store and state transitions. Depends on the standard library and other core modules. |
| plugins | Project policy protocols and the generic adapter. Consumes core contracts. |
| providers | External service clients, including GitHub. Consumes core types. |
| harnesses | Session identity, hooks, wake and headless execution. Consumes core types. |
| executors | Local sandbox, container execution and Actions observation. Can use core and harnesses. |
| pipeline | Composes policy and execution into verification, readiness gates and delivery. |
| server | HTTP routing, application services, worker lifecycle and Web UI. Routers adapt requests, services own application behavior. |
| cli | Argument parsing, local and HTTP transports, operator and worker commands. |

Local and remote clients address the same application contracts. Every verification backend consumes RunSpec. Project-specific behavior enters through configuration and registered adapters. The import matrix and state-write tests enforce these boundaries. [Architecture guard](../../tests/test_architecture_guard.py)
