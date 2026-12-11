# Policy for a Python monorepo

With DCP and pytest installed, run `dcp project lint project.toml` and `python3 -m pytest -q tests/unit` from this directory. The latter exercises the actual merge policy for both migration chains. The [manifest](project.toml) models a team with independently serialized billing and inventory migration chains. Review project labels and protected paths before adopting it. Set `verify.repo_path` to the canonical Git repository, commit the [sample goal catalog](docs/goals.json) with the example, and make DCP and pytest available to the verifier.

The manifest declares the reviewer's identity and family. The operator supplies the executable or endpoint on each reviewer host and connects the notification relay. [Custom harness setup](../../docs/extending/harnesses.md) · [Configuration fields](../../docs/reference/configuration.md)
