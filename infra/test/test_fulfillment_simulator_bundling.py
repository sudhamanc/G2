"""Bundling parity tests (add-fulfillment-simulators task 7.2; HLD D1).

The shared-core risk (HLD D1): both simulator Lambdas must ship
``packages/fulfillment-core`` in their bundled asset. The jest suite
(``infra/test/fulfillment-simulator-stack.test.ts``, default) proves the
source-discovery level (``findWorkspaceLibrarySrcs`` includes
``packages/fulfillment-core/src`` for both entries). THIS suite proves the
asset level: it runs ``UvLocalBundling.tryBundle`` (the real uv bundling —
export, manylinux aarch64 wheel install, src copy, workspace-lib copy) for
BOTH simulator entries and asserts ``fulfillment_core/`` is present in the
asset output.

Placement note (board): task 7.2 assigns this tagged pytest to
devops-engineer, but ``tests/`` is outside the devops write scope (the
permission system rejected it), so it lives HERE — genuinely non-default:
the root pytest ``testpaths``/``norecursedirs`` never collect ``infra/``
(pyproject.toml), and ``tests/run_all_pytest.py`` does not target it.
Run it explicitly::

    GALAXY_RUN_BUNDLING_TESTS=1 uv run pytest infra/test/test_fulfillment_simulator_bundling.py -q

It skips unless ``GALAXY_RUN_BUNDLING_TESTS=1`` is set (it invokes the real
uv bundling twice — slow). test-engineer: relocate to ``tests/`` if you
prefer (the file is self-contained; only the ROOT computation changes).

(Fallback if bundling ever fights back — recorded in task 7.2: vendor the
core into each shell at build time from the one source with a drift-check
script; architecture unchanged, no construct change.)
"""

from __future__ import annotations

import os
import subprocess
import tempfile
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]

#: The tsx runner: bundles both simulator entries with the delivered
#: ``UvLocalBundling`` and asserts the shared core lands in each asset.
_RUNNER_TS = textwrap.dedent(
    """
    import * as fs from 'node:fs';
    import * as os from 'node:os';
    import * as path from 'node:path';
    import { pathToFileURL } from 'node:url';

    const repoRoot = process.cwd();
    const fnPath = pathToFileURL(
      path.join(repoRoot, 'infra', 'lib', 'constructs', 'galaxy-python-function.ts'),
    ).href;

    (async () => {
      const { UvLocalBundling, findWorkspaceLibrarySrcs } = await import(fnPath);
      let failed = false;
      for (const sys of ['cosmos', 'oso']) {
        const entry = path.join(repoRoot, 'simulators', sys);
        const coreSrc = path.join(repoRoot, 'packages', 'fulfillment-core', 'src');
        if (!findWorkspaceLibrarySrcs(entry).includes(coreSrc)) {
          console.error(`${sys}: findWorkspaceLibrarySrcs missing packages/fulfillment-core/src`);
          failed = true;
          continue;
        }
        const out = fs.mkdtempSync(path.join(os.tmpdir(), `galaxy-bundling-parity-${sys}-`));
        const ok = new UvLocalBundling(entry).tryBundle(out);
        if (!ok) {
          console.error(`${sys}: tryBundle returned false (uv unavailable or bundling failed)`);
          failed = true;
          continue;
        }
        if (!fs.existsSync(path.join(out, 'fulfillment_core'))) {
          console.error(`${sys}: fulfillment_core/ missing from the asset output`);
          failed = true;
          continue;
        }
        console.log(`${sys}: OK`);
      }
      process.exit(failed ? 1 : 0);
    })();
    """
)


@pytest.mark.skipif(
    os.environ.get("GALAXY_RUN_BUNDLING_TESTS", "").lower() not in ("1", "true", "yes"),
    reason=(
        "bundling parity test: runs the real uv bundling for both simulator "
        "entries (slow); set GALAXY_RUN_BUNDLING_TESTS=1 to run "
        "(add-fulfillment-simulators task 7.2)"
    ),
)
def test_try_bundle_includes_fulfillment_core_for_both_simulators() -> None:
    """`UvLocalBundling.tryBundle` ships `fulfillment_core/` for cosmos AND oso."""
    with tempfile.TemporaryDirectory() as tmp:
        script = Path(tmp) / "bundling-parity.ts"
        script.write_text(_RUNNER_TS)
        proc = subprocess.run(
            ["npx", "tsx", str(script)],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=1200,
        )
    assert proc.returncode == 0, f"bundling parity failed:\n{proc.stdout}\n{proc.stderr}"
    for sys in ("cosmos", "oso"):
        assert f"{sys}: OK" in proc.stdout, (
            f"{sys} bundling parity did not report OK:\n{proc.stdout}\n{proc.stderr}"
        )