# S6 — personal-memory adapter (retired from factory build/ship)

The read-only personal-memory adapter (`factory/memory/personal_memory.py`, class `PersonalMemory`)
is **not part of factory build/ship**. Since factory-56a the factory-job path uses the builtin
memory provider and never imports or requires the adapter or the external KB.

Factory flags (`config/factory-flags.yaml`):

```yaml
personal_memory: off      # S6 off|readonly
kb_sweep: off             # S6/M2 off|on
memory_provider: builtin  # S6/M4 builtin|kb
```

The personal agent is a separate system. The adapter remains in the repo only as a local,
read-only reader of `$KB_MEMORY_ROOT` (an external KB directory outside this repo; default set in
`factory/external_names.py`). With `personal_memory: off` every method raises `RuntimeError`; with
`readonly` it allows only local engines (`hermes`, `strands`), refuses paths that escape the root,
never writes, and never logs entry content or query text.

Tests: `tests/test_personal_memory*.py` (tmp-dir fixtures only) and
`tests/test_factory_builtin_memory_runtime.py` (factory build/ship never needs the adapter).

Hermes/personal-agent-owned ops that still live in this repo are listed in
[`ops/hermes/HERMES-OWNED.md`](../ops/hermes/HERMES-OWNED.md).

## Related ADRs

- [ADR-M1 — Hermes owns the loop](./adr/ADR-M1-hermes-owns-the-loop.md)
