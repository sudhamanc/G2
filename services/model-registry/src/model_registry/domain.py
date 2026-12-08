"""Pure domain logic for model-registry (design §3/§4/§5 — tasks 3.1–3.3).

- the **field validation** rules (missing base URL, unknown auth type,
  non-positive timeout/max tokens, ``secretReference`` shape validation and
  the credential-value refusal — T-1), the ``name``/``state``/``agent``
  immutability rules and the unknown-field rejection (T-5);
- the **cycle-safe fallback walk** (D6/T-8): the ``name → fallback → …`` walk
  with a visited set, self-reference rejection and the cycle report;
- the **resolution sequence** (D2/D3): look up by name, the three
  distinguishable failures, the ``DescribeSecret`` existence check (never the
  value — R1/R3) and the runtime configuration;
- the **connectivity probe** (D7/D12, R2/T-2/T-4): the SSRF guard before any
  socket connect, the bounded one-attempt authenticated provider call, and
  the fixed-reason result — the fetched credential value never enters a log,
  error, response or trace and is released after the probe;
- the **TMF error-mapping rules** (design §12) as factory functions.
"""
