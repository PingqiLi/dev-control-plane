# Try an isolated local delivery

Start from a source checkout with **Git 2.38+** and **Python 3.12+**. For a first-run test, open a fresh shell. Save the checkout path and create a disposable directory for the virtual environment, home and demo.

```sh
checkout=$(pwd)
scratch=$(mktemp -d)
mkdir "$scratch/home"
export HOME="$scratch/home"
unset DCP_CONFIG DCP_PROJECT
python3 -m venv "$scratch/venv"
. "$scratch/venv/bin/activate"
python -m pip install "$checkout"
cd "$scratch"
dcp demo --dir run --json
```

The demo creates a tiny Git repository, a canonical bare repository, a database and two dependent tasks. It claims T-1 in a worktree and adds a regression test. Compare the two receipts:

| Attempt | Evidence | Effect |
| --- | --- | --- |
| `broken` | Failed verification, assertion in the test output | The canonical head stays at its original SHA. |
| `fixed` | Passed verification and a merge receipt with old and new heads | The new head matches canonical Git. T-1 is done and T-2 is ready. |

Use `dcp demo --setup-only` for the equivalent manual steps in another empty directory. To browse the result, run `dcp demo --serve` and open the printed UI URL. Each run prints a cleanup hint specific to its directory and service. Inspect and execute that hint when finished, deactivate the environment, leave the disposable directory and remove it. Close the shell to restore the original home.
