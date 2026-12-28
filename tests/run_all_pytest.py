"""Run the whole Python test estate, one pytest process per package (board m-0119).

A bare ``uv run pytest`` from the root cannot collect every package in ONE process: the
service suites share top-level helper module names (``conftest``-imported ``fakedb``,
``principals``, ``memstore``, ``test_handler.py``) and Python's module cache makes the second
package see the first one's module. Per-package processes are the isolation boundary that
CI and the archived test reports already use; this script is the one-command form::

    uv run python tests/run_all_pytest.py [extra pytest args]

It exits non-zero when any package fails and prints a one-line summary per package.
(Permanent in-process fix = a root conftest hook that purges those helper modules from
``sys.modules`` between packages - owner devops-engineer, see the board thread.)
"""

from __future__ import annotations

import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def targets() -> list[Path]:
    found = [p for p in sorted((ROOT / "services").glob("*/tests")) if p.is_dir()]
    found += [p for p in sorted((ROOT / "packages").glob("*/tests")) if p.is_dir()]
    found += [p for p in sorted((ROOT / "simulators").glob("*/tests")) if p.is_dir()]
    found.append(ROOT / "tests")
    return found


def _run_one(path: Path, argv: list[str]) -> tuple[Path, int, str]:
    rel = path.relative_to(ROOT)
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", str(rel), "-q", "-p", "no:cacheprovider", *argv],
        check=False, cwd=ROOT, capture_output=True, text=True,
    )  # fmt: skip
    summary = (proc.stdout.strip().splitlines() or ["(no output)"])[-1]
    return path, proc.returncode, summary


def main(argv: list[str]) -> int:
    paths = targets()
    jobs = max(1, min(8, os.cpu_count() or 4))
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        results = list(pool.map(lambda path: _run_one(path, argv), paths))
    failed: list[str] = []
    for path, returncode, summary in results:
        rel = path.relative_to(ROOT)
        print(f"{'OK  ' if returncode == 0 else 'FAIL'} {rel}: {summary}")
        if returncode != 0:
            failed.append(str(rel))
    print("FAILED: " + ", ".join(failed) if failed else "ALL PACKAGES GREEN")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
