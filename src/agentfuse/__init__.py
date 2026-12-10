"""agentfuse: fail-closed infrastructure for LLM agents that touch money.

The package is split by concern:

* ``agentfuse.core``: money, clocks, database and Redis plumbing, small utilities.
* ``agentfuse.llm``: the LLM gateway (PII scrub, cache guard, breakers, caps, ledger).
* ``agentfuse.rails``: hard rails outside the model (kill switch, bounded-loss check).
* ``agentfuse.mcp``: a locked-down MCP server in front of the rails.
* ``agentfuse.pit``: point-in-time guards for machine-learning data and backtests; the
  agent path (gateway, rails, MCP server) does not use them.
"""

__version__ = "0.1.0"
