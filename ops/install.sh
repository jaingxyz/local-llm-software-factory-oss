#!/bin/bash
# ops/install.sh — Install factory ops scripts and dependencies into ~/.hermes
# Usage: ops/install.sh [--dry-run] [--force-host-overwrite] [--with-chotu-launchagent] [--with-hermes-context-cap] [--with-git-hooks]
#        [--model {qwen35b|inkling2mini|small}]
# Backs up current ~/.hermes copies to ~/factory-backups/<ts>-install/
# Installs ops/hermes/* into ~/.hermes/scripts and ~/.hermes/bin (copy, chmod +x)
# In --dry-run: shows diffs only, runs brew bundle check, does not write files.
# Card 28: also creates (if absent, kanban_orchestrator=on) the 5-min Hermes cron for the kanban orchestrator tick
# and runs ops/setup/launchagents.sh (reboot recovery LaunchAgents; see docs/reboot-recovery.md).
# factory-63 (docs/runner-wrappers.md):
#  - also installs factory-detach.sh, factory-run-round.sh, factory-review-merge-gate.sh, factory-memgate.sh,
#    factory-runtime-cap.py (~/.hermes/bin) and factory-status-reaper.sh (~/.hermes/scripts), and creates the
#    5-min Hermes cron "factory-status-reaper" if absent (idempotent);
#  - never overwrites a host file that is newer than the repo copy (edited on the host after the last install,
#    per ~/.hermes/factory-install.manifest; or, with no manifest entry, modified after the repo copy's last
#    commit): it prints the diff and leaves the file alone unless --force-host-overwrite;
#  - the rapidmlx-chotu (:8001 lora-candidate) LaunchAgent is opt-in: --with-chotu-launchagent (default skip);
#  - the factory-43d Hermes context-cap step is opt-in: --with-hermes-context-cap (default skip). It may change
#    ~/.hermes/config.yaml (model.context_length, compression.threshold_tokens) after a timestamped backup;
#    undo with: python -m factory.engine.hermes_context_cap rollback.
# factory-78: the backup-file pre-commit hook (ops/git-hooks/pre-commit) is opt-in: --with-git-hooks (default skip).
#    The hooks dir is shared by every worktree of the repo, so only install it once main no longer tracks backups.
# factory-74: also creates the 5-min Hermes cron "factory-idle-watchdog" (scripts/factory-idle-watchdog.sh) if absent.
# factory-86: also creates the 5-min Hermes cron "factory-stall-escalate" (scripts/factory-stall-escalate.sh) if absent.
# factory-104: also creates the 5-min no-agent cron "factory-requests" (ops/hermes/factory-requests.sh) and the
#    120-min agent cron "factory-retro" (prompt ops/hermes/factory-retro.prompt.md) if absent.
# factory-106: installs/signs in no frontier CLI (claude, agy, ...). It prints "frontier CLI: <choice>" from
#    config/frontier-cli.yaml (default "none configured (optional)") and runs ops/setup/agy-review.sh only when agy
#    is chosen or already installed. Sign-in is checked lazily (python -m factory.runner.frontier_cli test <name>).
# factory-116: resolves the Hermes CLI via ops/lib/hermes_find.sh ($HERMES_BIN, then the known upstream layouts,
#    then PATH) and exits 1 when none works, also in --dry-run (which prints the resolved path).
# factory-124: installs (or refreshes) the factory-builder Hermes profile when Hermes is found
#    (python -m factory.runner.hermes_builder install; --dry-run reports it), skipping cleanly otherwise.
# factory-130: model choice --model {qwen35b|inkling2mini|small} (else $FACTORY_MODEL_CHOICE, else interactive prompt on a TTY, else qwen35b).
#    The id and window come from factory/model/served.py and are written to ~/.hermes/factory-model.env
#    (FACTORY_MODEL_ID, FACTORY_MODEL_CONTEXT); --dry-run only reports them. Helpers: ops/lib/model_choice.sh.
# factory skills: fetches the release pinned in config/factory-skills.lock from the skills repository into ~/.hermes/skills-factory
#    (previous copy backed up first, then replaced) and creates ~/.hermes/config/skill-packs.yaml only when absent;
#    --dry-run only reports; an unreachable repo is reported and never fails the install.
# Deletes nothing except the skills-factory copy it replaces (after a backup); touches no other ~/.hermes/config* key, secrets, or Hermes itself.
set -euo pipefail
export PATH="$PATH:$HOME/.local/bin:/opt/homebrew/bin"
# Python/Git resolution: ops/lib/toolchain.sh (FACTORY_PYTHON, GARVIS_VENV_PYTHON, FACTORY_GIT).
_d="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
for _c in "$_d/../lib/toolchain.sh" "$_d/lib/toolchain.sh" "$_d/../ops/lib/toolchain.sh" \
  "${HOME:-}/.hermes/lib/toolchain.sh" "${HOME:-}/code/local-llm-software-factory/ops/lib/toolchain.sh"; do
  [ -f "$_c" ] && . "$_c" && break
done
if [ -z "${_FACTORY_TOOLCHAIN_LOADED:-}" ]; then
  echo "$0: toolchain.sh not found" >&2
  exit 1
fi
# Hermes CLI resolution (factory-116): resolve_hermes_bin from this checkout's ops/lib/hermes_find.sh.
# Unlike toolchain.sh there are no fallback locations on purpose: install.sh always runs from a checkout
# (and installs this file to ~/.hermes/lib itself), so a missing copy means a broken checkout: fail loudly.
. "$_d/lib/hermes_find.sh" || { echo "$0: ops/lib/hermes_find.sh not found" >&2; exit 1; }
. "$_d/lib/model_choice.sh" || { echo "$0: ops/lib/model_choice.sh not found" >&2; exit 1; }
unset _d _c

USAGE="Usage: ops/install.sh [--dry-run] [--force-host-overwrite] [--with-chotu-launchagent] [--with-hermes-context-cap] [--with-git-hooks] [--model {qwen35b|inkling2mini|small}] (else \$FACTORY_MODEL_CHOICE, else interactive prompt on a TTY, else qwen35b)"
DRY_RUN=0
FORCE_HOST=0
WITH_CHOTU=0
WITH_CONTEXT_CAP=0
WITH_GIT_HOOKS=0
MODEL_FLAG=""
while [ $# -gt 0 ]; do
  arg=$1
  shift
  case "$arg" in
    --model)
      [ $# -gt 0 ] || { echo "--model needs a value" >&2; echo "$USAGE" >&2; exit 2; }
      MODEL_FLAG=$1
      shift
      ;;
    --model=*) MODEL_FLAG="${arg#--model=}" ;;
    --dry-run) DRY_RUN=1 ;;
    --force-host-overwrite) FORCE_HOST=1 ;;
    --with-chotu-launchagent) WITH_CHOTU=1 ;;
    --with-hermes-context-cap) WITH_CONTEXT_CAP=1 ;;
    --with-git-hooks) WITH_GIT_HOOKS=1 ;;
    -h|--help)
      echo "$USAGE"
      exit 0
      ;;
    *)
      echo "Unknown option: $arg" >&2
      echo "$USAGE" >&2
      exit 2
      ;;
  esac
done

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
OPS_HERMES="$REPO_ROOT/ops/hermes"
BREWFILE="$REPO_ROOT/ops/Brewfile"
BACKUP_BASE="$HOME/factory-backups"
HERMES_DIR="$HOME/.hermes"
SCRIPTS_DIR="$HERMES_DIR/scripts"
BIN_DIR="$HERMES_DIR/bin"
MANIFEST="$HERMES_DIR/factory-install.manifest"
# Hermes CLI (factory-116): $HERMES_BIN if it works, else the known upstream layouts, else PATH
# (ops/lib/hermes_find.sh). Not found => the run fails (dry-run included) before anything is written,
# instead of skipping every cron and reporting success.
if ! RESOLVED_HERMES_BIN="$(resolve_hermes_bin)"; then
  echo "ERROR: Hermes CLI not found. Searched (each must be executable and answer --version):" >&2
  hermes_bin_candidates | sed 's/^/  /' >&2
  echo "  (and PATH)" >&2
  echo "Install Hermes (docs/SETUP.md section 4.1) or re-run with HERMES_BIN=/path/to/hermes." >&2
  exit 1
fi
if [ -n "${HERMES_BIN:-}" ] && [ "$HERMES_BIN" != "$RESOLVED_HERMES_BIN" ]; then
  echo "WARNING: HERMES_BIN=$HERMES_BIN is not a working Hermes CLI; using $RESOLVED_HERMES_BIN" >&2
fi
HERMES_BIN="$RESOLVED_HERMES_BIN"

# Model choice (factory-130): resolved before anything is written; a failed lookup stops the run.
MODEL_ENV_FILE="$HERMES_DIR/factory-model.env"
if ! MODEL_CHOICE="$(model_choice_pick "$MODEL_FLAG")"; then
  echo "ERROR: invalid model choice (expected qwen35b, inkling2mini or small)" >&2
  exit 2
fi
_py="$(factory_python)" || _py=""
if [ -z "$_py" ]; then echo "ERROR: model choice: no python to run factory/model/served.py" >&2; exit 1; fi
if ! _mc="$(model_choice_lookup "$_py" "$REPO_ROOT" "$MODEL_CHOICE")"; then
  echo "ERROR: unknown model choice '$MODEL_CHOICE' (expected qwen35b, inkling2mini or small)" >&2
  exit 2
fi
read -r MODEL_ID MODEL_CONTEXT <<<"$_mc"
unset _py _mc

# Hermes context cap (factory-43d), opt-in since factory-63. $1 = --dry-run or empty. Non-fatal.
hermes_context_cap() {
  local py
  if [ "$WITH_CONTEXT_CAP" -ne 1 ]; then
    echo "Hermes context cap: skipped (opt-in: --with-hermes-context-cap)"; return 0
  fi
  py="$(factory_python)" || py=""
  if [ -z "$py" ]; then echo "Hermes context cap: skipped (no python)"; return 0; fi
  HERMES_HOME="$HERMES_DIR" PYTHONPATH="$REPO_ROOT${PYTHONPATH:+:$PYTHONPATH}" \
    "$py" -m factory.engine.hermes_context_cap install ${1:+"$1"} \
    || echo "Hermes context cap: failed (rc=$?); re-run: python -m factory.engine.hermes_context_cap install"
}

# factory-106 (docs/SETUP.md, "Optional: frontier CLI"): no frontier CLI is installed or signed in here. The local
# engine alone is enough. Prints the configured choice (config/frontier-cli.yaml, overridden by
# config/frontier-cli.local.yaml); sign-in is only checked on first real use or by
# `python -m factory.runner.frontier_cli test <name>`. Non-fatal.
frontier_cli_status() {
  local py
  py="$(factory_python)" || py=""
  if [ -z "$py" ] || ! PYTHONPATH="$REPO_ROOT${PYTHONPATH:+:$PYTHONPATH}" "$py" -m factory.runner.frontier_cli status; then
    echo "frontier CLI: status unavailable (optional; see docs/SETUP.md)"
  fi
}

# factory-124: install (or refresh) the factory-builder Hermes profile
# (~/.hermes/profiles/factory-builder, python -m factory.runner.hermes_builder install) when Hermes is
# found. Without it Hermes rounds silently take the legacy default-profile launch. Idempotent: an
# up-to-date profile is left alone ("up to date"); a changed one is backed up to ~/.hermes/backups/ first.
# $1 = --dry-run or empty. Skips with a message when Hermes or python is absent. Non-fatal.
install_builder_profile() {
  local py rc=0
  if [ ! -x "$HERMES_BIN" ]; then
    echo "factory-builder profile: skipped (hermes not found at $HERMES_BIN)"; return 0
  fi
  py="$(factory_python)" || py=""
  if [ -z "$py" ]; then echo "factory-builder profile: skipped (no python)"; return 0; fi
  echo "factory-builder profile: ${1:+[DRY RUN] }python -m factory.runner.hermes_builder install${1:+ $1}"
  PYTHONPATH="$REPO_ROOT${PYTHONPATH:+:$PYTHONPATH}" \
    "$py" -m factory.runner.hermes_builder install ${1:+"$1"} || rc=$?
  if [ "$rc" -ne 0 ]; then
    echo "factory-builder profile: failed (rc=$rc); re-run: python -m factory.runner.hermes_builder install"
  fi
}
# factory skills (docs/design/skills-hub-and-spoke.md): the hub, spokes and reviewer skills the prompt builder injects.
# They live in their own repository; config/factory-skills.lock pins the exact tag and commit (FACTORY_SKILLS_LOCK overrides
# the lock path, for tests). Fetched fresh and verified; the old copy is backed up and replaced; a config is never overwritten.
# A fetch failure never fails the install: the factory runs without skills until install.sh is re-run. $1 = --dry-run or empty.
install_factory_skills() {
  local lock="${FACTORY_SKILLS_LOCK:-$REPO_ROOT/config/factory-skills.lock}" dst="$HERMES_DIR/skills-factory"
  local cfg_src="$REPO_ROOT/config/skill-packs.yaml" cfg_dst="$HERMES_DIR/config/skill-packs.yaml"
  local url tag sha tmp head n why
  if [ ! -f "$lock" ]; then echo "factory skills: skipped (no lock file at $lock)"; return 0; fi
  url=$(sed -n 's/^repo=//p' "$lock" | head -1); tag=$(sed -n 's/^tag=//p' "$lock" | head -1); sha=$(sed -n 's/^sha=//p' "$lock" | head -1)
  if [ -z "$url" ] || [ -z "$sha" ]; then echo "factory skills: skipped (lock file $lock needs repo= and sha=)"; return 0; fi
  if [ "${1:-}" = --dry-run ]; then
    echo "factory skills: [DRY RUN] would fetch $url at ${tag:-no tag} ($sha) into $dst (and $cfg_dst when absent)"; return 0
  fi
  tmp=$(mktemp -d)
  why=""
  if ! GIT_TERMINAL_PROMPT=0 git clone --quiet --no-checkout "$url" "$tmp/src" 2>"$tmp/err"; then why="clone failed: $(tail -1 "$tmp/err")"
  elif ! git -C "$tmp/src" checkout --quiet --detach "$sha" 2>"$tmp/err"; then why="commit not found: $(tail -1 "$tmp/err")"
  else
    head=$(git -C "$tmp/src" rev-parse HEAD)
    if [ "$head" != "$sha" ]; then why="checked out $head, not the pinned $sha"
    elif [ ! -f "$tmp/src/skills/factory-hub/SKILL.md" ]; then why="no skills/factory-hub in the release"; fi
  fi
  if [ -n "$why" ]; then
    echo "factory skills: NOT installed ($why; $url at $sha). The factory still runs, without skills; re-run install.sh when the repo is reachable."
    rm -rf "$tmp"; return 0
  fi
  if [ -d "$dst" ] && [ -n "${BACKUP_DIR:-}" ]; then
    if ! { mkdir -p "$BACKUP_DIR/skills-factory" && cp -R "$dst/." "$BACKUP_DIR/skills-factory/"; }; then
      echo "factory skills: NOT updated (could not back up the current copy to $BACKUP_DIR/skills-factory); keeping it"
      rm -rf "$tmp"; return 0
    fi
  fi
  rm -rf "$dst"
  mkdir -p "$dst" "$HERMES_DIR/config"
  cp -R "$tmp/src/skills/." "$dst/"
  for f in ATTRIBUTION.md LICENSE; do [ -f "$tmp/src/$f" ] && cp "$tmp/src/$f" "$dst/$f"; done
  echo "$sha" > "$dst/.pinned"
  if [ ! -f "$cfg_dst" ] && [ -f "$cfg_src" ]; then cp "$cfg_src" "$cfg_dst"; fi
  rm -rf "$tmp"
  n=$(ls -d "$dst"/factory-* 2>/dev/null | wc -l | tr -d ' ')
  echo "factory skills: installed $n skills (${tag:-untagged} @ ${sha:0:12}) from $url to $dst (config: $cfg_dst)"
}
# agy review allow rules (ops/setup/agy-review.sh) only when agy is chosen or already installed (the reference
# host has it, so its install is unchanged). A fresh install with no agy skips the step.
agy_wanted() {
  local py sel=""
  if [ -x "$HOME/.local/bin/agy" ] || command -v agy >/dev/null 2>&1; then return 0; fi
  py="$(factory_python)" || return 1
  sel=$(PYTHONPATH="$REPO_ROOT${PYTHONPATH:+:$PYTHONPATH}" "$py" -c \
    'from factory.runner import frontier_cli as f; print(" ".join(f.load().names))' 2>/dev/null) || return 1
  case " $sel " in *" agy "*) return 0 ;; esac
  return 1
}

# Script destination mappings: src path relative to ops/hermes -> dest_path
declare -a FILES=(
  "../lib/toolchain.sh:$HERMES_DIR/lib/toolchain.sh"
  "../lib/hermes_find.sh:$HERMES_DIR/lib/hermes_find.sh"
  "factory-job.sh:$SCRIPTS_DIR/factory-job.sh"
  "factory-merge-pr.sh:$BIN_DIR/factory-merge-pr.sh"
  "factory-report.sh:$BIN_DIR/factory-report.sh"
  "factory-boot-recover.sh:$BIN_DIR/factory-boot-recover.sh"
  "factory-wait-for-idle-then.sh:$BIN_DIR/factory-wait-for-idle-then.sh"
  "new-round.sh:$BIN_DIR/new-round.sh"
  "new-round.sh:$SCRIPTS_DIR/new-round.sh"
  "factory-detach.sh:$BIN_DIR/factory-detach.sh"
  "factory-run-round.sh:$BIN_DIR/factory-run-round.sh"
  "factory-review-merge-gate.sh:$BIN_DIR/factory-review-merge-gate.sh"
  "factory-card-sync.sh:$BIN_DIR/factory-card-sync.sh"
  "factory-memgate.sh:$BIN_DIR/factory-memgate.sh"
  "factory-runtime-cap.py:$BIN_DIR/factory-runtime-cap.py"
  "factory-status-reaper.sh:$SCRIPTS_DIR/factory-status-reaper.sh"
)

# factory-78: pre-commit hook blocking backup files (*.bak*, *.orig, *.moved-*). The hooks dir comes from
# git rev-parse --git-path hooks (works in worktrees and with core.hooksPath); a different existing hook is
# backed up to $BACKUP_DIR first. Non-repo or missing source => skipped, never fatal.
install_git_hooks() {
  local hook_src="$REPO_ROOT/ops/git-hooks/pre-commit" hooks_dir hook_dest
  [ -f "$hook_src" ] || { echo "SKIP pre-commit hook: $hook_src not found"; return 0; }
  hooks_dir=$(git -C "$REPO_ROOT" rev-parse --path-format=absolute --git-path hooks 2>/dev/null) \
    || { echo "SKIP pre-commit hook: $REPO_ROOT is not a git repo"; return 0; }
  hook_dest="$hooks_dir/pre-commit"
  if [ -f "$hook_dest" ]; then
    if cmp -s "$hook_src" "$hook_dest"; then echo "pre-commit hook already up to date: $hook_dest"; return 0; fi
    { mkdir -p "$BACKUP_DIR" && cp -p "$hook_dest" "$BACKUP_DIR/git-pre-commit.bak"; } \
      || { echo "SKIP pre-commit hook: could not back up existing $hook_dest"; return 0; }
    echo "Backed up existing pre-commit hook to $BACKUP_DIR/git-pre-commit.bak"
  fi
  mkdir -p "$hooks_dir" && cp "$hook_src" "$hook_dest" && chmod +x "$hook_dest" \
    && echo "Installed pre-commit hook: $hook_dest"
}

# --- host-newer guard (factory-63) ---------------------------------------------------------------
sha_of() { shasum -a 256 "$1" | awk '{print $1}'; }
mtime_of() { stat -c %Y "$1" 2>/dev/null || stat -f %m "$1"; }
# Last-commit time of a clean tracked repo file (checkout mtimes say nothing); else its mtime.
repo_ts() {
  local f=$1 rel ct=""
  rel="${f#"$REPO_ROOT"/}"
  if git -C "$REPO_ROOT" ls-files --error-unmatch -- "$rel" >/dev/null 2>&1 \
     && git -C "$REPO_ROOT" diff --quiet HEAD -- "$rel" 2>/dev/null; then
    ct=$(git -C "$REPO_ROOT" log -1 --format=%ct -- "$rel" 2>/dev/null || true)
  fi
  [ -n "$ct" ] && echo "$ct" || mtime_of "$f"
}
manifest_get() {
  [ -f "$MANIFEST" ] || return 0
  awk -v d="$1" '{ p = substr($0, length($1) + 2); if (p == d) s = $1 } END { if (s != "") print s }' "$MANIFEST"
}
manifest_set() {
  local tmp="$MANIFEST.tmp.$$"
  { [ -f "$MANIFEST" ] && awk -v d="$1" '{ p = substr($0, length($1) + 2); if (p != d) print }' "$MANIFEST"
    echo "$2 $1"; } > "$tmp"
  mv "$tmp" "$MANIFEST"
}
# new | same | update | held: whether dest may be replaced by src.
install_state() {
  local src=$1 dest=$2 rec
  [ -f "$dest" ] || { echo new; return; }
  cmp -s "$src" "$dest" && { echo same; return; }
  rec=$(manifest_get "$dest")
  if [ -n "$rec" ]; then
    [ "$(sha_of "$dest")" = "$rec" ] && echo update || echo held
  elif [ "$(mtime_of "$dest")" -gt "$(repo_ts "$src")" ]; then
    echo held
  else
    echo update
  fi
}
show_held() {
  echo "HELD: $1 is newer than the repo copy (changed on the host after the last install); not overwritten."
  echo "      Port the host change into ops/hermes, or re-run with --force-host-overwrite to replace it. Diff (host -> repo):"
  diff -u "$1" "$2" || true
}

# Hermes cron created only if absent (by name, any state). $1 name, $2 interval, $3 script basename.
cron_exists() {
  local list
  list=$("$HERMES_BIN" cron list --all 2>&1) || return 2
  grep -qE "Name:[[:space:]]*$1([[:space:]]|\$)" <<<"$list"
}

# Orphaned-status reaper every 5 min (factory-63). Created only if absent; never depends on a flag.
REAPER_CRON="factory-status-reaper"
setup_reaper_cron() {
  local rc=0
  if [ ! -x "$HERMES_BIN" ]; then echo "Reaper cron: skipped (hermes not found at $HERMES_BIN)"; return 0; fi
  cron_exists "$REAPER_CRON" || rc=$?
  if [ $rc -eq 2 ]; then echo "Reaper cron: skipped (hermes cron list failed)"; return 0; fi
  if [ $rc -eq 0 ]; then echo "Reaper cron: $REAPER_CRON already exists"; return 0; fi
  if [ "$DRY_RUN" -eq 1 ]; then
    echo "Reaper cron: would run: $HERMES_BIN cron create 5m --name $REAPER_CRON --no-agent --script $REAPER_CRON.sh --deliver local"
    return 0
  fi
  if "$HERMES_BIN" cron create 5m --name "$REAPER_CRON" --no-agent --script "$REAPER_CRON.sh" --deliver local >/dev/null; then
    echo "Reaper cron: created $REAPER_CRON every 5m"
  else
    echo "Reaper cron: hermes cron create failed"
  fi
}

# Orchestrator tick every 5 min (also runs stall recovery when auto_stall_recovery=on). Created only if absent.
# $1 = backup dir for an existing wrapper that would change (empty in dry-run).
ORCH_CRON="factory-kanban-orchestrator"
setup_orchestrator_cron() {
  local flags="$REPO_ROOT/config/factory-flags.yaml" hb="$HERMES_BIN"
  local wrapper="$SCRIPTS_DIR/$ORCH_CRON.sh" ko asr content rc=0
  ko=$(sed -n 's/^kanban_orchestrator:[[:space:]]*\([A-Za-z]*\).*/\1/p' "$flags" | head -1)
  asr=$(sed -n 's/^auto_stall_recovery:[[:space:]]*\([A-Za-z]*\).*/\1/p' "$flags" | head -1)
  if [ "$ko" != on ]; then echo "Orchestrator cron: skipped (kanban_orchestrator=${ko:-unset})"; return 0; fi
  if [ ! -x "$hb" ]; then echo "Orchestrator cron: skipped (hermes not found at $hb)"; return 0; fi
  cron_exists "$ORCH_CRON" || rc=$?
  if [ $rc -eq 2 ]; then echo "Orchestrator cron: skipped (hermes cron list failed)"; return 0; fi
  if [ $rc -eq 0 ]; then
    echo "Orchestrator cron: $ORCH_CRON already exists (auto_stall_recovery=${asr:-unset})"; return 0
  fi
  content='#!/bin/bash
exec "$HOME/code/local-llm-software-factory/scripts/factory-kanban-orchestrator.sh" "$@"'
  if [ "$DRY_RUN" -eq 1 ]; then
    echo "Orchestrator cron: would write $wrapper and run: $hb cron create 5m --name $ORCH_CRON --no-agent --script $ORCH_CRON.sh --deliver local"
    return 0
  fi
  mkdir -p "$SCRIPTS_DIR"
  if [ -f "$wrapper" ] && [ "$(cat "$wrapper")" != "$content" ]; then
    mkdir -p "$1/scripts" && cp -p "$wrapper" "$1/scripts/" && echo "Backed up $wrapper to $1/scripts/"
  fi
  printf '%s\n' "$content" > "$wrapper"; chmod +x "$wrapper"
  if "$hb" cron create 5m --name "$ORCH_CRON" --no-agent --script "$ORCH_CRON.sh" --deliver local >/dev/null; then
    echo "Orchestrator cron: created $ORCH_CRON every 5m (auto_stall_recovery=${asr:-unset})"
  else
    echo "Orchestrator cron: hermes cron create failed"
  fi
}

# Idle-queue watchdog every 5 min (factory-74). Read-only, never depends on a flag; created only if absent.
# $1 = backup dir for an existing wrapper that would change (empty in dry-run).
WATCHDOG_CRON="factory-idle-watchdog"
setup_watchdog_cron() {
  local wrapper="$SCRIPTS_DIR/$WATCHDOG_CRON.sh" content rc=0
  if [ ! -x "$HERMES_BIN" ]; then echo "Watchdog cron: skipped (hermes not found at $HERMES_BIN)"; return 0; fi
  cron_exists "$WATCHDOG_CRON" || rc=$?
  if [ $rc -eq 2 ]; then echo "Watchdog cron: skipped (hermes cron list failed)"; return 0; fi
  if [ $rc -eq 0 ]; then echo "Watchdog cron: $WATCHDOG_CRON already exists"; return 0; fi
  content='#!/bin/bash
exec "$HOME/code/local-llm-software-factory/scripts/factory-idle-watchdog.sh" "$@"'
  if [ "$DRY_RUN" -eq 1 ]; then
    echo "Watchdog cron: would write $wrapper and run: $HERMES_BIN cron create 5m --name $WATCHDOG_CRON --no-agent --script $WATCHDOG_CRON.sh --deliver local"
    return 0
  fi
  mkdir -p "$SCRIPTS_DIR"
  if [ -f "$wrapper" ] && [ "$(cat "$wrapper")" != "$content" ]; then
    mkdir -p "$1/scripts" && cp -p "$wrapper" "$1/scripts/" && echo "Backed up $wrapper to $1/scripts/"
  fi
  printf '%s\n' "$content" > "$wrapper"; chmod +x "$wrapper"
  if "$HERMES_BIN" cron create 5m --name "$WATCHDOG_CRON" --no-agent --script "$WATCHDOG_CRON.sh" --deliver local >/dev/null; then
    echo "Watchdog cron: created $WATCHDOG_CRON every 5m"
  else
    echo "Watchdog cron: hermes cron create failed"
  fi
}

# Stall escalation every 5 min (factory-86, docs/stall-escalation.md). Read-only; the stall_escalation flag is
# read on every run (off => no-op), so the cron is created regardless. Created only if absent.
# $1 = backup dir for an existing wrapper that would change (empty in dry-run).
STALL_CRON="factory-stall-escalate"
setup_stall_cron() {
  local wrapper="$SCRIPTS_DIR/$STALL_CRON.sh" content rc=0
  if [ ! -x "$HERMES_BIN" ]; then echo "Stall cron: skipped (hermes not found at $HERMES_BIN)"; return 0; fi
  cron_exists "$STALL_CRON" || rc=$?
  if [ $rc -eq 2 ]; then echo "Stall cron: skipped (hermes cron list failed)"; return 0; fi
  if [ $rc -eq 0 ]; then echo "Stall cron: $STALL_CRON already exists"; return 0; fi
  content='#!/bin/bash
exec "$HOME/code/local-llm-software-factory/scripts/factory-stall-escalate.sh" "$@"'
  if [ "$DRY_RUN" -eq 1 ]; then
    echo "Stall cron: would write $wrapper and run: $HERMES_BIN cron create 5m --name $STALL_CRON --no-agent --script $STALL_CRON.sh --deliver local"
    return 0
  fi
  mkdir -p "$SCRIPTS_DIR"
  if [ -f "$wrapper" ] && [ "$(cat "$wrapper")" != "$content" ]; then
    mkdir -p "$1/scripts" && cp -p "$wrapper" "$1/scripts/" && echo "Backed up $wrapper to $1/scripts/"
  fi
  printf '%s\n' "$content" > "$wrapper"; chmod +x "$wrapper"
  if "$HERMES_BIN" cron create 5m --name "$STALL_CRON" --no-agent --script "$STALL_CRON.sh" --deliver local >/dev/null; then
    echo "Stall cron: created $STALL_CRON every 5m"
  else
    echo "Stall cron: hermes cron create failed"
  fi
}

# Publish retrier every 10 min (factory-94, docs/github-outage.md): pushes / opens PRs / merges pending-publish
# cards once GitHub answers again. Never depends on a flag (idle when nothing is pending). Created only if absent.
# $1 = backup dir for an existing wrapper that would change (empty in dry-run).
PUBLISH_CRON="factory-publish-retry"
setup_publish_cron() {
  local wrapper="$SCRIPTS_DIR/$PUBLISH_CRON.sh" content rc=0
  if [ ! -x "$HERMES_BIN" ]; then echo "Publish cron: skipped (hermes not found at $HERMES_BIN)"; return 0; fi
  cron_exists "$PUBLISH_CRON" || rc=$?
  if [ $rc -eq 2 ]; then echo "Publish cron: skipped (hermes cron list failed)"; return 0; fi
  if [ $rc -eq 0 ]; then echo "Publish cron: $PUBLISH_CRON already exists"; return 0; fi
  content='#!/bin/bash
exec "$HOME/code/local-llm-software-factory/scripts/factory-publish-retry.sh" "$@"'
  if [ "$DRY_RUN" -eq 1 ]; then
    echo "Publish cron: would write $wrapper and run: $HERMES_BIN cron create 10m --name $PUBLISH_CRON --no-agent --script $PUBLISH_CRON.sh --deliver local"
    return 0
  fi
  mkdir -p "$SCRIPTS_DIR"
  if [ -f "$wrapper" ] && [ "$(cat "$wrapper")" != "$content" ]; then
    mkdir -p "$1/scripts" && cp -p "$wrapper" "$1/scripts/" && echo "Backed up $wrapper to $1/scripts/"
  fi
  printf '%s\n' "$content" > "$wrapper"; chmod +x "$wrapper"
  if "$HERMES_BIN" cron create 10m --name "$PUBLISH_CRON" --no-agent --script "$PUBLISH_CRON.sh" --deliver local >/dev/null; then
    echo "Publish cron: created $PUBLISH_CRON every 10m"
  else
    echo "Publish cron: hermes cron create failed"
  fi
}

# Weekly branch/worktree maintenance, Sunday 04:00 (factory-139; after qwen-lora-weekly at 02:00). REPORT ONLY:
# the cron runs factory/maintenance/weekly.py as a dry-run (backup list + what would be pruned); pruning needs a
# manual `python -m factory.maintenance.weekly --apply`. Created only if absent.
# Rollback: hermes cron remove factory-weekly-maintenance
# $1 = backup dir for an existing wrapper that would change (empty in dry-run).
WEEKLY_MAINT_CRON="factory-weekly-maintenance"
WEEKLY_MAINT_SCHEDULE="0 4 * * 0"
setup_weekly_maintenance_cron() {
  local wrapper="$SCRIPTS_DIR/$WEEKLY_MAINT_CRON.sh" content rc=0
  if [ ! -x "$HERMES_BIN" ]; then echo "Weekly maintenance cron: skipped (hermes not found at $HERMES_BIN)"; return 0; fi
  cron_exists "$WEEKLY_MAINT_CRON" || rc=$?
  if [ $rc -eq 2 ]; then echo "Weekly maintenance cron: skipped (hermes cron list failed)"; return 0; fi
  if [ $rc -eq 0 ]; then echo "Weekly maintenance cron: $WEEKLY_MAINT_CRON already exists"; return 0; fi
  content='#!/bin/bash
exec "$HOME/code/local-llm-software-factory/scripts/factory-weekly-maintenance.sh" "$@"'
  if [ "$DRY_RUN" -eq 1 ]; then
    echo "Weekly maintenance cron: would write $wrapper and run: $HERMES_BIN cron create '$WEEKLY_MAINT_SCHEDULE' --name $WEEKLY_MAINT_CRON --no-agent --script $WEEKLY_MAINT_CRON.sh --deliver local"
    return 0
  fi
  mkdir -p "$SCRIPTS_DIR"
  if [ -f "$wrapper" ] && [ "$(cat "$wrapper")" != "$content" ]; then
    mkdir -p "$1/scripts" && cp -p "$wrapper" "$1/scripts/" && echo "Backed up $wrapper to $1/scripts/"
  fi
  printf '%s\n' "$content" > "$wrapper"; chmod +x "$wrapper"
  if "$HERMES_BIN" cron create "$WEEKLY_MAINT_SCHEDULE" --name "$WEEKLY_MAINT_CRON" --no-agent --script "$WEEKLY_MAINT_CRON.sh" --deliver local >/dev/null; then
    echo "Weekly maintenance cron: created $WEEKLY_MAINT_CRON at $WEEKLY_MAINT_SCHEDULE (report only; prune needs --apply)"
  else
    echo "Weekly maintenance cron: hermes cron create failed"
  fi
}

# Fresh-install e2e gate check, weekly (Sunday 05:00, after the weekly maintenance cron at 04:00). DISABLED by
# default until the maintainer approves enabling it: created --paused, and the wrapper is a no-op without the approval marker.
# The check never starts, stops, or reconfigures :8000.
# Rollback: hermes cron remove factory-fresh-install-check
# $1 = backup dir for an existing wrapper that would change (empty in dry-run).
FRESH_INSTALL_CRON="factory-fresh-install-check"
FRESH_INSTALL_SCHEDULE="0 5 * * 0"
setup_fresh_install_cron() {
  local wrapper="$SCRIPTS_DIR/$FRESH_INSTALL_CRON.sh" content rc=0
  if [ ! -x "$HERMES_BIN" ]; then echo "Fresh-install cron: skipped (hermes not found at $HERMES_BIN)"; return 0; fi
  cron_exists "$FRESH_INSTALL_CRON" || rc=$?
  if [ $rc -eq 2 ]; then echo "Fresh-install cron: skipped (hermes cron list failed)"; return 0; fi
  if [ $rc -eq 0 ]; then echo "Fresh-install cron: $FRESH_INSTALL_CRON already exists"; return 0; fi
  # Two locks: the cron is created paused, and the wrapper itself exits without running the check until the
  # approval marker exists (touch ~/.hermes/state/fresh-install-weekly.enabled once the maintainer approves).
  content='#!/bin/bash
if [ ! -f "$HOME/.hermes/state/fresh-install-weekly.enabled" ]; then
  echo "fresh-install weekly check: disabled pending approval (no ~/.hermes/state/fresh-install-weekly.enabled)"
  exit 0
fi
exec "$HOME/code/local-llm-software-factory/scripts/factory-fresh-install-check.sh" "$@"'
  if [ "$DRY_RUN" -eq 1 ]; then
    echo "Fresh-install cron: would write $wrapper and run: $HERMES_BIN cron create '$FRESH_INSTALL_SCHEDULE' --name $FRESH_INSTALL_CRON --no-agent --script $FRESH_INSTALL_CRON.sh --deliver local --paused --paused-reason 'disabled pending the maintainer approval (factory-137)'"
    return 0
  fi
  mkdir -p "$SCRIPTS_DIR"
  if [ -f "$wrapper" ] && [ "$(cat "$wrapper")" != "$content" ]; then
    mkdir -p "$1/scripts" && cp -p "$wrapper" "$1/scripts/" && echo "Backed up $wrapper to $1/scripts/"
  fi
  printf '%s\n' "$content" > "$wrapper"; chmod +x "$wrapper"
  if "$HERMES_BIN" cron create "$FRESH_INSTALL_SCHEDULE" --name "$FRESH_INSTALL_CRON" --no-agent --script "$FRESH_INSTALL_CRON.sh" --deliver local --paused --paused-reason "disabled pending the maintainer approval (factory-137)" >/dev/null; then
    echo "Fresh-install cron: created $FRESH_INSTALL_CRON at $FRESH_INSTALL_SCHEDULE (DISABLED; pending the maintainer approval)"
  else
    echo "Fresh-install cron: hermes cron create failed"
  fi
}

# Daily OSS export sync, 01:00 PT (after midnight, before Sunday 02:00 LoRA and
# the 03:00-05:30 Garvis dreaming window). the maintainer asked for this daily cleanup
# and sync on 3 Dec 2026. Export + scan always run; the live fresh-install e2e
# (the weekly factory-fresh-install-check cron stays paused on its own approval
# marker) and a new local commit are deferred when the factory or :8000 is busy.
# Push stays gated on ~/.hermes/state/oss-publish-approved (this cron never
# creates that file, never creates the public repo, and never force-pushes).
# Rollback: hermes cron remove factory-oss-sync
# $1 = backup dir for an existing wrapper that would change (empty in dry-run).
OSS_SYNC_CRON="factory-oss-sync"
OSS_SYNC_SCHEDULE="0 1 * * *"
setup_oss_sync_cron() {
  local wrapper="$SCRIPTS_DIR/$OSS_SYNC_CRON.sh" content rc=0
  if [ ! -x "$HERMES_BIN" ]; then echo "OSS sync cron: skipped (hermes not found at $HERMES_BIN)"; return 0; fi
  cron_exists "$OSS_SYNC_CRON" || rc=$?
  if [ $rc -eq 2 ]; then echo "OSS sync cron: skipped (hermes cron list failed)"; return 0; fi
  if [ $rc -eq 0 ]; then echo "OSS sync cron: $OSS_SYNC_CRON already exists"; return 0; fi
  content='#!/bin/bash
exec "$HOME/code/local-llm-software-factory/scripts/factory-oss-sync.sh" "$@"'
  if [ "$DRY_RUN" -eq 1 ]; then
    echo "OSS sync cron: would write $wrapper and run: $HERMES_BIN cron create '$OSS_SYNC_SCHEDULE' --name $OSS_SYNC_CRON --no-agent --script $OSS_SYNC_CRON.sh --deliver local --timezone America/Los_Angeles --catch-up off --grace-minutes 0"
    return 0
  fi
  mkdir -p "$SCRIPTS_DIR"
  if [ -f "$wrapper" ] && [ "$(cat "$wrapper")" != "$content" ]; then
    mkdir -p "$1/scripts" && cp -p "$wrapper" "$1/scripts/" && echo "Backed up $wrapper to $1/scripts/"
  fi
  printf '%s\n' "$content" > "$wrapper"; chmod +x "$wrapper"
  if "$HERMES_BIN" cron create "$OSS_SYNC_SCHEDULE" --name "$OSS_SYNC_CRON" --no-agent --script "$OSS_SYNC_CRON.sh" --deliver local --timezone America/Los_Angeles --catch-up off --grace-minutes 0 >/dev/null; then
    echo "OSS sync cron: created $OSS_SYNC_CRON at $OSS_SYNC_SCHEDULE PT (push gated on sign-off; missed runs do not catch up)"
  else
    echo "OSS sync cron: hermes cron create failed"
  fi
}

# Request processor every 5 min (factory-104; section 4.5 of docs/SETUP.md). Created only if absent; on create,
# writes the repo wrapper ops/hermes/factory-requests.sh to ~/.hermes/scripts/ (an existing different wrapper is
# backed up first) and installs ops/hermes/factory-requests.py to ~/.hermes/bin/ only when none is there yet
# (updates of an installed processor go through ops/hermes/install-factory-requests.sh).
# $1 = backup dir (empty in dry-run).
REQUESTS_CRON="factory-requests"
setup_requests_cron() {
  local wrapper="$SCRIPTS_DIR/$REQUESTS_CRON.sh" src="$OPS_HERMES/$REQUESTS_CRON.sh"
  local proc="$BIN_DIR/factory-requests.py" rc=0
  if [ ! -x "$HERMES_BIN" ]; then echo "Requests cron: skipped (hermes not found at $HERMES_BIN)"; return 0; fi
  cron_exists "$REQUESTS_CRON" || rc=$?
  if [ $rc -eq 2 ]; then echo "Requests cron: skipped (hermes cron list failed)"; return 0; fi
  if [ $rc -eq 0 ]; then echo "Requests cron: $REQUESTS_CRON exists, skipped"; return 0; fi
  if [ "$DRY_RUN" -eq 1 ]; then
    echo "Requests cron: would write $wrapper (and $proc if absent) and run: $HERMES_BIN cron create 5m --name $REQUESTS_CRON --no-agent --script $REQUESTS_CRON.sh --deliver local"
    return 0
  fi
  mkdir -p "$SCRIPTS_DIR" "$BIN_DIR"
  if [ -f "$wrapper" ] && ! cmp -s "$src" "$wrapper"; then
    mkdir -p "$1/scripts" && cp -p "$wrapper" "$1/scripts/" && echo "Backed up $wrapper to $1/scripts/"
  fi
  cp "$src" "$wrapper"; chmod +x "$wrapper"
  if [ ! -f "$proc" ]; then
    cp "$OPS_HERMES/factory-requests.py" "$proc"; chmod +x "$proc"; echo "Installed: $proc"
  fi
  if "$HERMES_BIN" cron create 5m --name "$REQUESTS_CRON" --no-agent --script "$REQUESTS_CRON.sh" --deliver local >/dev/null; then
    echo "Requests cron: created $REQUESTS_CRON every 5m"
  else
    echo "Requests cron: hermes cron create failed"
  fi
}

# Retrospective lessons every 120 min (factory-104). An agent job (not --no-agent): its prompt is the repo file
# ops/hermes/factory-retro.prompt.md, passed as the cron prompt. It only proposes lessons (L1a'). Created only
# if absent; an existing factory-retro is never edited.
RETRO_CRON="factory-retro"
setup_retro_cron() {
  local prompt_file="$OPS_HERMES/$RETRO_CRON.prompt.md" prompt rc=0
  if [ ! -x "$HERMES_BIN" ]; then echo "Retro cron: skipped (hermes not found at $HERMES_BIN)"; return 0; fi
  cron_exists "$RETRO_CRON" || rc=$?
  if [ $rc -eq 2 ]; then echo "Retro cron: skipped (hermes cron list failed)"; return 0; fi
  if [ $rc -eq 0 ]; then echo "Retro cron: $RETRO_CRON exists, skipped"; return 0; fi
  if [ ! -s "$prompt_file" ]; then echo "Retro cron: skipped (prompt $prompt_file missing)"; return 0; fi
  if [ "$DRY_RUN" -eq 1 ]; then
    echo "Retro cron: would run: $HERMES_BIN cron create 120m \"<$prompt_file>\" --name $RETRO_CRON --deliver local (agent job)"
    return 0
  fi
  prompt=$(cat "$prompt_file")
  if "$HERMES_BIN" cron create 120m "$prompt" --name "$RETRO_CRON" --deliver local >/dev/null; then
    echo "Retro cron: created $RETRO_CRON every 120m (agent job)"
  else
    echo "Retro cron: hermes cron create failed"
  fi
}

LA_ARGS=()
[ "$WITH_CHOTU" -eq 1 ] && LA_ARGS+=(--with-chotu)

if [ "$DRY_RUN" -eq 1 ]; then
  echo "=== [DRY RUN] Factory Ops Installation ==="
  echo "Hermes CLI: $HERMES_BIN"
  if [ -f "$BREWFILE" ] && command -v brew >/dev/null 2>&1; then
    echo "Checking Homebrew dependencies (brew bundle check)..."
    brew bundle check --file "$BREWFILE" || true
  fi

  for entry in "${FILES[@]}"; do
    src_name="${entry%%:*}"
    dest_path="${entry#*:}"
    src_path="$OPS_HERMES/$src_name"

    echo "--- Diff: $dest_path ---"
    case "$(install_state "$src_path" "$dest_path")" in
      new) echo "NEW FILE (not yet present at $dest_path)"; diff -u /dev/null "$src_path" || true ;;
      same) echo "unchanged" ;;
      held)
        if [ "$FORCE_HOST" -eq 1 ]; then echo "would overwrite newer host copy (--force-host-overwrite)"; diff -u "$dest_path" "$src_path" || true
        else show_held "$dest_path" "$src_path"; fi ;;
      *) diff -u "$dest_path" "$src_path" || true ;;
    esac
  done

  frontier_cli_status
  if [ -f "$REPO_ROOT/ops/setup/agy-review.sh" ] && agy_wanted; then
    echo "--- agy review permissions check (dry-run) ---"
    "$REPO_ROOT/ops/setup/agy-review.sh" --dry-run || true
  else
    echo "agy review permissions: skipped (agy not chosen or installed; optional)"
  fi
  setup_orchestrator_cron ""
  setup_reaper_cron
  setup_watchdog_cron ""
  setup_stall_cron ""
  setup_publish_cron ""
  setup_weekly_maintenance_cron ""
  setup_fresh_install_cron ""
  setup_oss_sync_cron ""
  setup_requests_cron ""
  setup_retro_cron
  "$REPO_ROOT/ops/setup/launchagents.sh" --dry-run ${LA_ARGS[@]+"${LA_ARGS[@]}"} || true
  hermes_context_cap --dry-run
  install_builder_profile --dry-run
  install_factory_skills --dry-run
  echo "Model choice: $MODEL_CHOICE -> $MODEL_ID / $MODEL_CONTEXT (would write $MODEL_ENV_FILE)"
  echo "=== [DRY RUN] Complete (no changes made) ==="
  exit 0
fi

# Real installation
echo "=== Installing Factory Ops ==="
echo "Hermes CLI: $HERMES_BIN"

# 1. Run brew bundle
if [ -f "$BREWFILE" ] && command -v brew >/dev/null 2>&1; then
  echo "Installing Homebrew dependencies from $BREWFILE..."
  brew bundle --file "$BREWFILE" --no-upgrade
fi

# 2. Back up existing destination files
TS="$(date +%Y%m%d-%H%M%S)"
BACKUP_DIR="$BACKUP_BASE/${TS}-install"
HAS_BACKUP=0

for entry in "${FILES[@]}"; do
  dest_path="${entry#*:}"
  if [ -f "$dest_path" ]; then
    if [ "$HAS_BACKUP" -eq 0 ]; then
      mkdir -p "$BACKUP_DIR"
      HAS_BACKUP=1
    fi
    target_subdir="$BACKUP_DIR/$(basename "$(dirname "$dest_path")")"
    mkdir -p "$target_subdir"
    cp -p "$dest_path" "$target_subdir/"
  fi
done

if [ "$HAS_BACKUP" -eq 1 ]; then
  echo "Backed up existing scripts to $BACKUP_DIR"
fi

# 3. Install ops/hermes scripts and the toolchain helper they source (host-newer files are held).
mkdir -p "$SCRIPTS_DIR" "$BIN_DIR" "$HERMES_DIR/lib"
HELD=0
for entry in "${FILES[@]}"; do
  src_name="${entry%%:*}"
  dest_path="${entry#*:}"
  src_path="$OPS_HERMES/$src_name"

  state=$(install_state "$src_path" "$dest_path")
  if [ "$state" = held ] && [ "$FORCE_HOST" -ne 1 ]; then
    show_held "$dest_path" "$src_path"
    HELD=$((HELD + 1))
    continue
  fi
  cp "$src_path" "$dest_path"
  chmod +x "$dest_path"
  manifest_set "$dest_path" "$(sha_of "$dest_path")"
  case "$state" in
    same) echo "Unchanged: $dest_path" ;;
    held) echo "Installed (overwrote newer host copy, --force-host-overwrite): $dest_path" ;;
    *) echo "Installed: $dest_path" ;;
  esac
done

# 4. Optional frontier CLIs (factory-106): report only; agy review permissions only when agy is chosen/installed
frontier_cli_status
if [ -f "$REPO_ROOT/ops/setup/agy-review.sh" ] && agy_wanted; then
  echo "Configuring agy headless review permissions..."
  "$REPO_ROOT/ops/setup/agy-review.sh" || true
else
  echo "agy review permissions: skipped (agy not chosen or installed; optional)"
fi

# 5. Orchestrator cron, status-reaper cron (factory-63) + reboot-recovery LaunchAgents (Card 28)
setup_orchestrator_cron "$BACKUP_DIR"
setup_reaper_cron
setup_watchdog_cron "$BACKUP_DIR"
setup_stall_cron "$BACKUP_DIR"
setup_publish_cron "$BACKUP_DIR"
setup_weekly_maintenance_cron "$BACKUP_DIR"
setup_fresh_install_cron "$BACKUP_DIR"
setup_oss_sync_cron "$BACKUP_DIR"
setup_requests_cron "$BACKUP_DIR"
setup_retro_cron
# factory-117: stream the LaunchAgents output (tee) and keep a copy for the checks below. Under set -e a failing
# launchagents.sh must not abort the install, and a LaunchAgent that cannot be loaded (no GUI/Aqua login:
# launchctl bootstrap rc=125) must produce a WARN line instead of a silent "complete".
LA_WARN=0
_LA_LOG="$(mktemp "${TMPDIR:-/tmp}/factory-launchagents.XXXXXX")"
_LA_RC=0
"$REPO_ROOT/ops/setup/launchagents.sh" ${LA_ARGS[@]+"${LA_ARGS[@]}"} 2>&1 | tee "$_LA_LOG" || _LA_RC=$?
if [ "$_LA_RC" -ne 0 ]; then
  LA_WARN=1
  echo "WARN: LaunchAgents setup failed (rc=$_LA_RC); some LaunchAgents may not be loaded. Re-run ops/setup/launchagents.sh"
fi
_LA_FAILED="$(grep 'bootstrap failed' "$_LA_LOG" | cut -d: -f1 | tr '\n' ' ' | sed 's/ *$//' || true)"
rm -f "$_LA_LOG"
if [ -n "$_LA_FAILED" ]; then
  LA_WARN=1
  echo "WARN: LaunchAgent bootstrap failed for: $_LA_FAILED. Without a GUI (Aqua) login launchctl cannot load LaunchAgents, so they will not run at boot (boot-recover included); see docs/SETUP.md section 4.2 (headless)."
fi

# 6. Hermes context cap (factory-43d; opt-in): backs up config.yaml, then writes the cap keys if needed
hermes_context_cap

# 7. factory-124: install (or refresh) the factory-builder Hermes profile so Hermes rounds take the
#    scoped builder route. Idempotent: already up to date => no-op. Skips cleanly when Hermes is absent.
install_builder_profile

# 8. factory-130: record the chosen model (id + window from factory/model/served.py)
model_choice_write "$MODEL_ENV_FILE" "$MODEL_ID" "$MODEL_CONTEXT"
echo "Model choice: $MODEL_CHOICE -> $MODEL_ID / $MODEL_CONTEXT (wrote $MODEL_ENV_FILE)"

# 8b. factory skills: hub, spokes and reviewer skills + default config (created only when absent)
install_factory_skills

# 9. factory-78 pre-commit hook blocking backup files (opt-in: it writes the repo's shared .git/hooks,
#    which affects every worktree/branch, so plain installs and the test suite never touch it)
if [ "$WITH_GIT_HOOKS" -eq 1 ]; then
  install_git_hooks
else
  echo "pre-commit hook: skipped (opt-in: --with-git-hooks)"
fi

if [ "$HELD" -gt 0 ]; then
  echo "WARNING: $HELD host file(s) newer than the repo copy were left in place (see HELD above)."
fi
if [ "$LA_WARN" -ne 0 ]; then
  echo "WARNING: not all LaunchAgents are loaded (see WARN above); they will not run at boot."
fi
echo "=== Factory Ops Installation Complete ==="
