"""The five agent-model-binding handlers (design §3/§6, D5 — task 4.3).

``listAgentModelBinding`` (filter ``agent`` — the runtime's lookup) and
``getAgentModelBinding`` (any authenticated); ``createAgentModelBinding`` /
``patchAgentModelBinding`` (the rebind) / ``deleteAgentModelBinding`` (admin,
Cedar-gated). The ``agent`` is immutable; a rebind validates the new profile
and audits old + new profile names.
"""
