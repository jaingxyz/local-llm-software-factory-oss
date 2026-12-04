"""Per-engine token ledger and authorship-survival metrics (factory-59).

* ``factory.metrics.tagging``        engine/card/round tags (headers or path prefix)
* ``factory.metrics.proxy``          loopback proxy in front of Rapid-MLX :8000
* ``factory.metrics.token_ledger``   JSONL rows, replay/backfill, summary
* ``factory.metrics.authorship``     authorship-survival per merge
* ``factory.metrics.langfuse_check`` self-hosted Langfuse check (optional)
* ``factory.metrics.api``            read-only contract for factory-58

The JSONL ledger is the source of truth; Langfuse is optional and
self-hosted only.  See docs/token-ledger.md.
"""
