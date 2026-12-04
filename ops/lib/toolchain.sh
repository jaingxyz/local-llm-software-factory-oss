# ops/lib/toolchain.sh — resolve the factory Python and Git.
# Source this file; do not execute it.
#
# Contract
# --------
# Python, first match:
#   1. $FACTORY_PYTHON       executable path (not probed; test fakes are allowed)
#   2. $GARVIS_VENV_PYTHON   executable path (not probed)
#   3. $HOME/.venvs/factory/bin/python   if that program actually runs
#   4. the first python3 on $PATH for which `python3 -c 'import sys'` exits 0
#
# Git, first match:
#   1. $FACTORY_GIT          executable path (not probed)
#   2. the first git on $PATH whose `git --version` prints "git version ..."
#      and which can `git -C <tmp> init` a fresh temp directory and report
#      `.git` from `git -C <tmp> rev-parse --git-dir` (independent of cwd)
#
# An explicit value must be a path (it contains a slash), not a bare command
# name. A PATH entry that is executable but exits non-zero is skipped. That is
# Apple's /usr/bin/python3 and /usr/bin/git when the Command Line Tools are not
# installed, and any shim that fails the same way. Scripts must not prepend
# /usr/bin in front of the caller PATH; that hides a standalone python3/git.
#
# factory_python and factory_git print the chosen path and return 0, or return
# 1 when nothing works. factory_install_git exports FACTORY_GIT and defines a
# git() function so later bare git commands in this shell use that binary,
# with its directory first on PATH so git's child `git` processes use it too.
# Child processes inherit FACTORY_GIT / FACTORY_PYTHON and should resolve
# again (or honor those variables) rather than calling the bare names.

if [ -n "${_FACTORY_TOOLCHAIN_LOADED:-}" ]; then
  return 0
fi
_FACTORY_TOOLCHAIN_LOADED=1

# $1 is an executable path (a slash, not a directory).
_factory_is_path() {
  [ -n "${1:-}" ] && [ "${1#*/}" != "$1" ] && [ -x "$1" ] && [ ! -d "$1" ]
}

# $1 binary, $2 kind: python|git. True when the program actually runs.
_factory_runs() {
  if [ "$2" = python ]; then
    "$1" -c 'import sys' >/dev/null 2>&1
  else
    # git: --version alone is not enough; a decoy can answer it. Require
    # the real version banner, then `init` a fresh temp repo and check that
    # `rev-parse --git-dir` reports it. -C keeps this independent of the
    # caller's cwd, and the GIT_* repo overrides are cleared so an inherited
    # GIT_DIR cannot satisfy the probe.
    local _ver _tmpdir _out _rc
    _ver="$("$1" --version 2>/dev/null)" || return 1
    case "$_ver" in "git version "*) ;; *) return 1 ;; esac
    _tmpdir="$(mktemp -d)" || return 1
    _out="$(unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_COMMON_DIR GIT_CEILING_DIRECTORIES
      "$1" -C "$_tmpdir" init -q >/dev/null 2>&1 &&
      "$1" -C "$_tmpdir" rev-parse --git-dir 2>/dev/null)"
    _rc=$?
    rm -rf "$_tmpdir"
    [ "$_rc" -eq 0 ] && [ "$_out" = ".git" ]
  fi
}

# $1 basename (python3|git), $2 kind. Prints the first PATH entry that runs.
_factory_scan_path() {
  local name="$1" kind="$2"
  local rest="${PATH:-}:" dir cand
  while [ -n "$rest" ]; do
    dir="${rest%%:*}"
    rest="${rest#*:}"
    [ -n "$dir" ] || dir="."
    cand="$dir/$name"
    if [ -x "$cand" ] && [ ! -d "$cand" ] && _factory_runs "$cand" "$kind"; then
      printf '%s\n' "$cand"
      return 0
    fi
  done
  return 1
}

factory_python() {
  if [ -n "${_FACTORY_PYTHON_CACHED+x}" ]; then
    if [ -n "$_FACTORY_PYTHON_CACHED" ]; then
      printf '%s\n' "$_FACTORY_PYTHON_CACHED"
      return 0
    fi
    return 1
  fi
  local cand="" venv
  if _factory_is_path "${FACTORY_PYTHON:-}"; then
    cand="$FACTORY_PYTHON"
  elif _factory_is_path "${GARVIS_VENV_PYTHON:-}"; then
    cand="$GARVIS_VENV_PYTHON"
  else
    venv="${HOME:-}/.venvs/factory/bin/python"
    if [ -n "${HOME:-}" ] && [ -x "$venv" ] && [ ! -d "$venv" ] && _factory_runs "$venv" python; then
      cand="$venv"
    else
      cand="$(_factory_scan_path python3 python)" || cand=""
    fi
  fi
  if [ -z "$cand" ]; then
    _FACTORY_PYTHON_CACHED=""
    return 1
  fi
  _FACTORY_PYTHON_CACHED="$cand"
  export FACTORY_PYTHON="$cand"
  printf '%s\n' "$cand"
}

factory_git() {
  if [ -n "${_FACTORY_GIT_CACHED+x}" ]; then
    if [ -n "$_FACTORY_GIT_CACHED" ]; then
      printf '%s\n' "$_FACTORY_GIT_CACHED"
      return 0
    fi
    return 1
  fi
  local cand=""
  if _factory_is_path "${FACTORY_GIT:-}"; then
    cand="$FACTORY_GIT"
  else
    cand="$(_factory_scan_path git git)" || cand=""
  fi
  if [ -z "$cand" ]; then
    _FACTORY_GIT_CACHED=""
    return 1
  fi
  _FACTORY_GIT_CACHED="$cand"
  export FACTORY_GIT="$cand"
  printf '%s\n' "$cand"
}

# Point bare `git` in this shell at the resolved binary. git re-executes
# `git` for some subcommands (e.g. `maintenance run --auto` after commit) and
# finds it on PATH when its exec-path has no `git` binary (portable builds),
# so the resolved git's directory goes first on PATH for git's own children.
factory_install_git() {
  local g
  g="$(factory_git)" || return 1
  export FACTORY_GIT="$g"
  git() { PATH="${FACTORY_GIT%/*}:$PATH" "$FACTORY_GIT" "$@"; }
}
