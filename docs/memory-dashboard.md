# Memory dashboard plugin (Hermes-owned, factory-93)

The memory dashboard is a **read-only** Hermes dashboard tab that shows what the Hermes KB
memory-provider plugin stores, recalls and refuses. It is a Hermes / personal-agent concern, **not**
a factory-job dependency: factory build/ship uses the builtin memory provider
(`memory_provider: builtin`, `personal_memory: off`, `kb_sweep: off`; factory-56a).

Its data is **class P** (the external KB directory at `$KB_MEMORY_ROOT`, outside this repo): it is
served only by the local, authenticated dashboard (unauthenticated API calls get `401`) and never
leaves the machine. There are no edits or deletions from the page.

The plugin source, its installer and the host-skill patch live in this repo only temporarily; see
[`ops/hermes/HERMES-OWNED.md`](../ops/hermes/HERMES-OWNED.md) for their paths and install steps.
Install only when idle (`ops/hermes/factory-wait-for-idle-then.sh`), then reload only the
dashboard (`com.example.hermes-dashboard`). `uninstall` disables the plugin and removes only its
directory. The provider activity journal (`activity.jsonl`) it reads exists once the provider is
installed with `bash ops/hermes/install-memory-provider.sh install`.

Tests: `tests/test_memory_dashboard.py` (fixture KB and journal in tmp dirs only).
