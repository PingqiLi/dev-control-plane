# Contributing

Open a repository issue for a reproducible defect or a proposed change. Include the DCP version, platform, a minimal repository or manifest and the expected and observed receipt. Remove credentials and private paths. Report vulnerabilities through the [security policy](SECURITY.md).

## Set up a checkout

Install **Git 2.38+** and **Python 3.12+** (DCP uses zero third-party runtime dependencies; `pytest` is used for tests). From the repository root:

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e . 'pytest>=8,<10'
pytest -v
python3 scripts/benchmark.py
```

Before publishing, check the wheel and sdist, exercise the installed CLI, and export the sanitized public Git snapshot (excluding `.dcp.toml` and scanning the exported tree) with the [release gate](scripts/release_gate.py). Run `python3 scripts/release_gate.py --help` for the commands.

## Submit a change

Keep Core project-independent. Put project rules in a manifest or a plugin, route verification through RunSpec and follow the [layer boundaries](docs/concepts/architecture.md). The god-file ratchet checks module sizes against existing budgets. Extract cohesive behavior when a module reaches its ceiling. Docs-as-Caller exercises published commands with the real parser and checks workflow receipts against Core. Update the caller examples alongside any changed CLI or policy.

Open a pull request describing the user-visible outcome, affected paths, how you verified it and any remaining limitations. Include before/after screenshots for UI changes. Maintainers translate the accepted scope into a TaskBoard task, bind a claim to the candidate, verify and land through the [worker workflow](docs/guides/worker-workflow.md). External contributors can participate through issues and pull requests.
