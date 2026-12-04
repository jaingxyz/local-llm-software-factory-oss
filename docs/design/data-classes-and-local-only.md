# Class-P / Local-Only Policy

Data classification, repo classification, and engine restrictions for personal data.

## Data classification

Cards are classified as **Class-O** (open) or **Class-P** (personal data). This is determined by:

1. The card spec file (`tasks/<card>.md`) header: `Data class: O` or `Data class: P`
2. The worktree path matching entries in `config/repos.yaml`
3. The card ID matching known personal data repo names

All cards default to Class-O unless explicitly specified.

## Repo classification (`config/repos.yaml`)

`config/repos.yaml` defines which repos and paths hold personal (class-P) data:

```yaml
version: 1
status: approved          # the maintainer approved 2026-10-26
approved_by: the maintainer
approved_on: "2026-10-26"
default_class: O
class_p:
  repos:
    - path: ~/code/<personal-agent-repo>
      paths: [runtime/, data/, state/, logs/]       # personal agent runtime data; code is class O
    - path: <external KB directory>                 # $KB_MEMORY_ROOT
      paths: [preferences/, memory/]                # KB preferences/ and memory/
    - path: ~/code/example-messages-mcp
      paths: [store/, data/, "*.db", "messages*"]   # WhatsApp message store
    - path: ~/code/example-mail-mcp
      paths: [data/, cache/, "*.db", "*.json"]      # email cache / tokens
    - path: ~/code/example-calendar-mcp
      paths: [data/, cache/, "*.db", "*.json"]      # email/calendar cache / tokens
    - path: ~/code/example-messages-app
      paths: [data/, "*.db"]                        # SMS/RCS message content
    - path: ~/code/example-personal-app
      paths: ["**"]                                  # name suggests personal data — the maintainer to confirm
  paths:
    - ~/.hermes/memories/           # Hermes memory (verify)
    - ~/.hermes/sessions/           # chat transcripts (verify)
    - ~/.hermes/secrets/            # credentials — never readable by any engine
    - ~/Library/Messages/
    - ~/Library/Mail/
visibility:
  public: [<personal-agent-repo>, example-messages-mcp, example-mail-mcp, example-calendar-mcp, example-messages-app]
  private: [local-llm-software-factory, <personal-agent-android-repo>, example-app]
```

Placeholders in `<...>` stand for the separate personal agent's repos and the external KB
directory (outside this repo); `config/repos.yaml` holds the real paths. The personal agent is not
part of the factory; these entries exist only so the factory refuses to send that data to
non-local engines.

### Personal data paths (class-P)

| Path | Content |
|------|---------|
| `~/.hermes/memories/` | Hermes memory |
| `~/.hermes/sessions/` | Chat transcripts |
| `~/.hermes/secrets/` | **Credentials — never readable by any engine** |
| `~/Library/Messages/` | iMessage data |
| `~/Library/Mail/` | Email data |
| `~/code/<personal-agent-repo>/{runtime,data,state,logs}/` | Personal agent runtime data |
| `<external KB directory>/{preferences,memory}/` | Knowledge base (`$KB_MEMORY_ROOT`) |
| `~/code/example-messages-mcp/{store,data,"*.db","messages*"}` | WhatsApp messages |
| `~/code/example-mail-mcp/{data,cache,"*.db","*.json"}` | Gmail cache/tokens |
| `~/code/example-calendar-mcp/{data,cache,"*.db","*.json"}` | Outlook cache/tokens |
| `~/code/example-messages-app/{data,"*.db"}` | SMS/RCS messages |
| `~/code/example-personal-app/**` | Full repo (provisional class-P) |

### Public repos (code is class-O)

- personal agent repo (code is class-O; runtime/data/state/logs dirs are class-P)
- `example-messages-mcp` (code is class-O; store/data/db files are class-P)
- `example-mail-mcp` (code is class-O; data/cache/db/json files are class-P)
- `example-calendar-mcp` (code is class-O; data/cache/db/json files are class-P)
- `example-messages-app` (code is class-O; data/db files are class-P)

### Private repos (not pushed publicly)

- `local-llm-software-factory`
- personal agent Android repo
- `example-app`

## Class-P enforcement

### Engine restrictions

When a card is classified as class-P:

1. **Antigravity (agy) is always refused** — raises `AntigravityRefusalError`
   - Checked in `factory/engine/antigravity.py:run()`: if `card.data_class == "P"`, raises `AntigravityRefusalError`
   - Checked in `factory/engine/engine_select.py:get_engine()`: raises `ValueError` for non-local engines
   - Checked in `factory/kanban/engine_choice.py:choose_engine()`: class-P allowlist excludes agy
   - Checked in `factory/runner/auto_recovery.py:_is_class_p()`: class-P cards cannot use agy even in auto-recovery
   - Checked in `factory/runner/hooks.py:_get_data_class()`: returns "class-P" for class-P worktrees

2. **Only local engines (hermes, strands) are allowed**
   - `factory/engine/engine_select.py:get_engine()` raises `ValueError` for non-local engines on class-P cards
   - `factory/kanban/engine_choice.py:choose_engine()` class-P allowlist excludes agy

3. **Claude review via local CLI only**
   - Per the maintainer decision 2026-10-24 17:43 PDT: class-P cards reviewed by Claude via local Claude CLI
   - Never Grok, never local Qwen for review (never merge unreviewed)
   - Controlled by `factory/breaker/router.py:route()`: class-P cards wait if Claude is unavailable

4. **Cloud engines refused under kill switch**
   - When `kill_switch: on`, all non-local routes are refused
   - Class-P cards can only run on local Qwen (hermes/strands)

### Code classification

The **code itself** in public repos is always class-O, regardless of what personal data those repos might also contain. Only the specific paths listed in `config/repos.yaml` under `class_p.paths` are class-P.

For example:
- `~/code/<personal-agent-repo>/` — the code is class-O
- `~/code/<personal-agent-repo>/runtime/`, `.../data/`, etc. — these paths are class-P

This means:
- A card working on that repo's *code* is class-O → can use agy (if flag on)
- A card working on its *runtime data* (runtime/, data/) is class-P → local engines only

## How class-P is detected

Two code paths detect class-P:

1. **`factory/runner/hooks.py:_get_data_class(worktree_path)`** — Checks if the worktree path matches any entry in `config/repos.yaml`. Matches by:
   - Repo path prefix (e.g., worktree starts with `~/code/example-messages-mcp/`)
   - Sub-path matching within the repo (e.g., `~/code/example-messages-mcp/data/` is matched by the `paths: [runtime/, data/, ...]` entry)
   - Global path entries (e.g., `~/.hermes/secrets/`)

2. **`factory/kanban/engine_choice.py:is_class_p(card, worktree, repos_yaml_path)`** — Same logic, used by the orchestrator's engine choice.

When either returns "class-P", the card is treated as personal data.

## Open questions (from repos.yaml)

- Verify exact runtime-data directory names in the personal agent / example-messages-mcp / gmail / outlook repos (listed names are guesses; verify)

## Safety notes

- **Secrets are never readable by any engine** — `~/.hermes/secrets/` is explicitly excluded from engine read access
- Claude reviews code diffs via local CLI only — never reads KB or message content
- The kill switch (`factory/s0/killswitch.py`) refuses all non-local endpoints under kill switch, including non-class-P repos
- Private repos (`local-llm-software-factory`, the personal agent Android repo, `example-app`) are never pushed to public remotes — enforced by merge script and git config

---

See also:
- [Flags & Kill Switch](flags-and-kill-switch.md) — flags that affect class-P handling
- [Architecture](architecture.md) — modules that enforce class-P (break, router, hooks, engine_choice)
- [Review & Merge](review-and-merge.md) — Claude review restrictions for class-P
