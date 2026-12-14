Map each change to AGENTS.md §2.1, affected TMF contracts, simulators, personas and a two-to-four sentence demo story. Include synchronous and asynchronous outcomes, idempotent repeats, TMF errors, jeopardy, fallout, authorization, events, amendments and cancellation across the point of no return. Use literal capability names and explicit dependency scopes in the roadmap. List every proposed output including tests, shared manifests and demo docs.

## Quality bar

- **Traceable:** every requirement in the proposal's What Changes is covered by at least one spec requirement, and every requirement has at least one scenario.
- **TMF-correct:** resource names, state machines (for example ProductOrder: acknowledged → inProgress → completed | failed | partial | cancelled, with assessingCancellation/pendingCancellation and held/pending) and event names match TMF.
- **Showcase-minded:** the Demo story says what a viewer will see.
