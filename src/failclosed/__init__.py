"""failclosed: fail-closed infrastructure for LLM agents that touch money.

The package is split by concern:

* ``failclosed.core``: money, clocks, database and Redis plumbing, small utilities.
* ``failclosed.llm``: the LLM gateway (PII scrub, cache guard, breakers, caps, ledger).
* ``failclosed.rails``: hard rails outside the model (kill switch, bounded-loss check).
* ``failclosed.mcp``: a locked-down MCP server in front of the rails.
* ``failclosed.pit``: point-in-time guards for anything that learns from history.
"""

__version__ = "0.1.0"
