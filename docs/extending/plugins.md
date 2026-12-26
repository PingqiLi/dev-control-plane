# Extend a project adapter

Select a project adapter by its registered name. The generic adapter can interpret a manifest with no project-specific Python. Use an installed plugin for policy that needs code.

| Slot | Contract |
| --- | --- |
| `verify: VerifyProvider` | Build the single RunSpec for an exact commit and changed paths. |
| `review: ReviewGate` | Evaluate review inputs and return a verdict. |
| `merge: MergePolicy` | Resolve serialization needs, validate candidates and plan delivery. |
| `wake: WakeNotifier` | Deliver an actionable signal and report its destination. |
| `acceptance: AcceptanceVerifier` (optional) | Build mechanical checks and determine whether goal items require human signoff. |

For example, override one required slot to select the existing Python monorepo verifier. Keep the remaining four from the generic adapter. In the extension's `orchard_adapter.py`:

```python
from dataclasses import replace
from dcp.plugins import PythonMonorepoVerifyProvider, build_generic_plugin

def build():
    return replace(build_generic_plugin(), name="orchard.v1",
                   verify=PythonMonorepoVerifyProvider())
```

Package that module and declare its factory in the extension's pyproject.toml:

```toml
[project.entry-points."dcp.plugins"]
"orchard.v1" = "orchard_adapter:build"
```

Install the distribution into the environment running Core and any CLI that lints its manifests. Set `adapter = "orchard.v1"` in the project header. Test discovery with `default_registry().get("orchard.v1")`, build a RunSpec for representative changed paths and exercise its gates on passing and failing evidence. [Protocol signatures](../../src/dcp/plugins/protocol.py) · [Registry contract tests](../../tests/test_architecture_guard.py)

### File notification receipts

A file inbox reports delivery after the record has been appended and flushed to disk. A repeat of the same delivery ID must not duplicate the entry. An unavailable or unconfigured destination cannot confirm receipt. The built-in file notifier returns `status=unconfigured` for a missing inbox and keeps the message pending until a later flush with a configured destination. Setting `wake.enabled` to false suspends dispatch. No consumer acknowledgement is implied by a file write.
