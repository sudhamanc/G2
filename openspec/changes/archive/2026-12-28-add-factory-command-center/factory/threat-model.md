# Local boundary

Treat worktree files, operator input and remote trace fields as untrusted. The trust anchor is the local OS operator and the checkout running the server. Other local processes under the same identity are outside the isolation boundary.

| Risk | Required control and verification |
|---|---|
| Cross-site request or rebinding | Loopback bind, exact host, no CORS, no framing, random expiring page token, same-origin JSON writes. Reject missing token and foreign Origin. |
| Worktree confusion or execution | Discover from git, qualify roots before joining, reject vanished or symlink targets. Invoke only the trusted CLI with separated arguments and fixed human identity. |
| Replay and stale intent | Durable unique request and attempt, live runner capability, atomic transition, authenticated confirmation, no automatic deployment retry. Replay a disposable attempt. |
| Credential disclosure | Resolve pinned secret only on server; allowlist trace summary fields, redact errors, never export trace payloads to the page. Test a secret sentinel and unavailable provider. |
| Spoofed status | Preserve formal verdict and source, never derive control authority from discussion or a remote trace. |
