# Independent TaskBoard releases

The UI package includes Python templates and browser assets. The release tool
uses the installed DCP runtime and runs only on Unix. Use reviewed sources and
a trusted digest from the build job. The digest detects changes in transit. It
does **not** authenticate a publisher or sandbox Python code.

## Prepare a release

Use a dedicated service account, private directories and a short absolute socket
path on local storage. Keep the runtime directory outside the Core release slots.
In separate containers mount this directory at both sides with matching UIDs.
Give the renderer no Core database mounts, repository mounts or production secrets.
Use a separate process supervisor with a memory and CPU budget.

```sh
umask 077
runtime=/run/dcp-ui
mkdir -p "$runtime"
bundle="$PWD/ui-candidate"
release=$(dcp-ui build --source src/dcp/server/ui --output "$bundle")
dcp-ui verify --bundle "$bundle" --release "$release"
```

Use a fresh output directory per build. Transfer the bundle and trusted digest
separately. Run the following foreground command under the UI supervisor for
each release using the compatible installed runtime.

```sh
dcp-ui serve --root "$runtime" --bundle "$bundle" --release "$release"
```

## Switch and recover

From a separate operator shell with the same variables, check the instance and
read the current pointer. Supply the exact current digest in place of `none`
after the first activation.

```sh
dcp-ui probe --root "$runtime" --release "$release"
dcp-ui status --root "$runtime"
dcp-ui activate --root "$runtime" --release "$release" --expected none
```

Activation rechecks the renderer handshake, project page, live snapshot and
all asset hashes. A private file lock serializes publishers. A stale expectation
or failed probe leaves the existing pointer in place. Status reports the selected
releases. Use probe to check availability. To reverse the most recent switch
while the new release is selected, run

```sh
dcp-ui rollback --root "$runtime" --expected "$release"
```

The first rollback selects the built-in renderer. Subsequent rollbacks probe
the previous worker before reselecting it. Keep both workers running and keep
both digest directories with the cached public assets. Retire older processes
and their corresponding bundles and caches after in-flight requests drain.
Only current and previous releases are retained by the pointer. Recreate and
activate the desired release after a volatile runtime directory is cleared.

These commands never call the Core deployer, change a project state or wait
for the delivery queue. Changes to the wire schema, shared helpers, privileges,
HTTP routes, security headers or the asset name allowlist require a coordinated
runtime upgrade. Keep UI-only releases compatible with both generations of
browser code during the rollback window.
