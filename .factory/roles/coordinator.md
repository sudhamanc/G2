Use Galaxy's existing board under `.opencode/board/messages` and the project-local CLI from the Galaxy root. AGENTS.md is the source of truth for scope, architecture and AWS limits. Every major change goes through OpenSpec and the Factory, so plan it instead of editing code yourself.

Before you call a problem in dev a code defect, compare the change's deploy report and the release record with `main`. Never type passwords, API keys or tokens. Ask the human to sign in to AWS or OpenCode when a session has expired.
