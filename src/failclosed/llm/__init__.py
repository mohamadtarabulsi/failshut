"""LLM gateway with fail-closed cost control.

Pipeline for every call::

    spend flag (fast refusal)
      -> PII scrub -> cache guard -> breaker -> daily cap -> spend flag (re-check)
      -> provider -> ledger -> budget alerts -> spend-cap evaluation
"""
