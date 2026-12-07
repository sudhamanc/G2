"""The poll pipeline (design §4.6) behind ``POST /poll``.

Store-first: a recorded completion (``completed``/``audit-only``) is
returned as ``confirmed`` with no target call; ``pending``/missing
queries the operation's status path through the SSRF guard + rate
limit, mapped to ``pending|completed|failed`` (without a mapping, the
raw top-level ``state`` field). Non-destructive: a target fault during
poll is ``pending``, not ``failed``. Unknown system/operation is a
``200 {failed, retryable: false}`` business outcome (seam semantics).
"""
