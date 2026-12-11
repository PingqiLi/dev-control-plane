# Local Python verification

Copy this directory to an empty repository and commit the three example files and this README on its default branch. From that repository run:

```sh
python3 -m unittest discover -v
dcp init --project local-demo --verify-cmd "python3 -m unittest discover -v"
dcp project lint project.toml
```

The test imports the example module and checks the greeting. To manage the registered policy from this manifest, first set `verify.repo_path` to the canonical path in the init receipt. [Onboarding guide](../../docs/getting-started/onboard-a-repository.md)
