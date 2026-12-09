"""Minimal fixture package used by infra/test/constructs.test.ts.

Stands in for a real ``services/<component>`` package so ``GalaxyPythonFunction``
can be exercised (uv local bundling + Docker fallback) without depending on the
production health service. Not part of any uv workspace.
"""