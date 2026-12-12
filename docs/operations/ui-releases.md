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

## One-time Core integration

Install a Core runtime containing the UI client in a planned service window.
Set `DCP_UI_DIR` on the Core process to the absolute private runtime directory
used by the supervisor. Start Core once with no active selection and verify the
existing TaskBoard, health response, projects and workers. An unset variable
keeps built-in rendering. Do not replace the Core installation, change its
environment, drain the operation queue or pause projects during UI switches.
Build subsequent candidates from the UI source directory, leaving the installed
runtime unchanged. Use the same public origin and reverse proxy configuration.

After activation, check an authenticated board, a task detail, live state and
the CSS URL embedded in that board. Check the same operation ID, project state
and writer epoch before and after. A failed, overloaded or incompatible renderer
falls back to the built-in templates. Core limits concurrent external renders to
eight, uses a two-second socket deadline and briefly bypasses a failed release.
A fallback warning contains the render method only. Core serves fingerprinted
assets from the checked cache even if a renderer exits. To return to built-in
mode after multiple switches, select a known healthy release or remove the UI
selection while publishers are stopped. Keep the cache for any remaining clients.

## Isolated acceptance exercise

[The integration test](../../tests/test_ui_independent_delivery.py) starts a
loopback HTTP server, two renderer processes, a temporary Git repository and a
real delivery worker. A controlled reviewer holds the same submission while
the test activates B and rolls back to A. It checks the Core PID, start time,
writer epoch, active project, original claim, running operation, CSP, old asset
URLs and conditional requests. Releasing the reviewer completes verification
and updates the Git tree. A separate case stops the renderer and checks built-in
fallback, authorization, cross-origin rejection and a Core write. These checks
do not exercise production proxy or supervisor configuration.
