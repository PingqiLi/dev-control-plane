"""Default container environment helpers for DockerHostExecutor."""

from __future__ import annotations

from collections.abc import Mapping

DEFAULT_SINGLE_THREAD_BLAS_ENV: tuple[tuple[str, str], ...] = (
    ("OPENBLAS_NUM_THREADS", "1"),
    ("OMP_NUM_THREADS", "1"),
    ("MKL_NUM_THREADS", "1"),
    ("NUMEXPR_NUM_THREADS", "1"),
    ("VECLIB_MAXIMUM_THREADS", "1"),
)


def python_profile_env_args(tmp_root: str, cmd_env: Mapping[str, str]) -> list[str]:
    """Return `-e K=V` Docker flags for the `python` runtime profile.

    - Bounds BLAS/OpenMP thread pools to 1 by default unless explicitly set in `cmd_env`.
    - When `/dcp-pytest-tmp` is mounted, directs bytecode caching to `/dcp-pytest-tmp/pycache`
      instead of setting `PYTHONDONTWRITEBYTECODE=1`, unless the caller explicitly sets
      either `PYTHONDONTWRITEBYTECODE` or `PYTHONPYCACHEPREFIX` in `cmd_env`.
    """
    args: list[str] = [
        "-e",
        f"PYTEST_BASETEMP={tmp_root}/pytest",
        "-e",
        f"UV_CACHE_DIR={tmp_root}/uv-cache",
        "-e",
        "PYTHONPATH=/workspace/src:/workspace",
    ]
    if "PYTHONDONTWRITEBYTECODE" not in cmd_env and "PYTHONPYCACHEPREFIX" not in cmd_env:
        if tmp_root == "/dcp-pytest-tmp":
            args.extend(["-e", "PYTHONPYCACHEPREFIX=/dcp-pytest-tmp/pycache"])
        else:
            args.extend(["-e", "PYTHONDONTWRITEBYTECODE=1"])
    for key, value in DEFAULT_SINGLE_THREAD_BLAS_ENV:
        if key not in cmd_env:
            args.extend(["-e", f"{key}={value}"])
    return args
