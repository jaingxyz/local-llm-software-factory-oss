# Setting up the factory on a fresh Apple Silicon Mac

This guide is for a new contributor who wants to run the local-LLM software factory on their own Apple
Silicon Mac. It covers everything from an empty machine to a host that can run card rounds, get Claude
reviews, and merge through the factory merge gate.

The factory installs and runs on the **local engine alone** (Strands or Hermes on the local model). A frontier
CLI (Claude Code, Antigravity `agy`, or another CLI behind an adapter) is an optional extra. Setup does not
install one or sign in to one. You choose one later in [section 6.2](#62-optional-frontier-cli), and its
sign-in is checked only the first time it does real work, or when you test it explicitly.

Conventions used below:

| Placeholder | Meaning |
| :-- | :-- |
| `$REPO` | your checkout, which must be at `~/code/local-llm-software-factory` (many scripts hard-code that path) |
| `$HOME/.hermes` | the Hermes home (Hermes Agent's conventional location; the factory's host scripts live under it) |
| `$HOME/.venvs/factory` | the factory Python venv (conventional host path, used by every script) |
| `<GITHUB_USER>` | the GitHub account or org that owns your copy of the repo |
| `<card>` | a card id such as `factory-73-setup-guide` |

Anything marked **host-only** is a file that lives in `$HOME/.hermes` on the reference host and is not
(yet) in this repo. You cannot reproduce it from the repo alone. Ask the factory operator for a copy, and
never copy secrets along with it. Anything marked **upstream** is a command from a third-party tool's own
documentation, not from this repo.

> **Safety first.** Do not flip flags in `config/factory-flags.yaml`, do not raise caps in
> `config/cost-caps.yaml`, do not enable `cloud_cell` or the chotu (:8001) server, and do not run
> `ops/install.sh` without `--dry-run` against a host that is already running the factory. Changing any flag
> to a non-off value, or any cap, needs the factory owner's explicit approval (see
> [Flags & Kill Switch](design/flags-and-kill-switch.md)).

## Contents

1. [Prerequisites](#1-prerequisites)
2. [Clone the repo and run the tests safely](#2-clone-the-repo-and-run-the-tests-safely)
3. [Local model serving (Rapid-MLX on :8000)](#3-local-model-serving-rapid-mlx-on-8000)
   - 3.1 [Small machine / test VM](#31-small-machine--test-vm)
   - 3.2 [Inkling 2 Mini 4-bit alongside Qwen 35B](#32-inkling-2-mini-4-bit-alongside-qwen-35b)
4. [Hermes: install, gateway, crons, handoffs](#4-hermes-install-gateway-crons-handoffs)
   - 4.1.1 [The factory-builder profile](#411-the-factory-builder-profile)
5. [Installing the factory scripts (file by file)](#5-installing-the-factory-scripts-file-by-file)
6. [Engines and the optional frontier CLI](#6-engines-and-the-optional-frontier-cli)
7. [The isolated Tart VM](#7-the-isolated-tart-vm)
   - 7.1 [Build the VM from a restore image](#71-build-the-vm-from-a-restore-image)
   - 7.2 [A throwaway test VM](#72-a-throwaway-test-vm)
     - 7.2.1 [Internet-only networking for an approved test VM](#721-internet-only-networking-for-an-approved-test-vm)
     - 7.2.2 [Install check on a small machine or test VM](#722-install-check-on-a-small-machine-or-test-vm)
   - 7.3 [What the VM can and cannot run](#73-what-the-vm-can-and-cannot-run)
   - 7.4 [Staging code into the isolated VM](#74-staging-code-into-the-isolated-vm)
8. [Flags, cost caps and the kill switch](#8-flags-cost-caps-and-the-kill-switch)
9. [PR workflow and the merge gate](#9-pr-workflow-and-the-merge-gate)
10. [Troubleshooting](#10-troubleshooting)
11. [Pieces that live outside git](#11-pieces-that-live-outside-git)

---

## 1. Prerequisites

> **Host requirements: read this before you start.**
>
> - **The factory host needs outbound internet.** Every install step in sections 1–6 downloads something:
>   the Command Line Tools, the Homebrew installer, `brew install` / `brew bundle`, cloning the repo,
>   `pip install -r requirements-dev.txt`, Hermes Agent, Rapid-MLX and its first-serve model download, and the
>   `gh` sign-in. When running, the factory pushes to GitHub over the network, and gets Claude reviews over
>   it too if you opt in to a frontier CLI. There is no offline install path for the full factory.
> - **No frontier CLI is needed to install or run the factory.** `claude`, `agy` or any other frontier CLI is
>   optional ([section 6.2](#62-optional-frontier-cli)). Nothing in sections 1–5 installs one or signs in to
>   one.
> - **The host needs about 64 GB of RAM** for the local model (Qwen3.6-35B-A3B 4-bit on `:8000`). Inkling 2 Mini 4-bit is a separate option; see section 3.2. A machine
>   with much less cannot serve the 35B model. On such a machine you can still check the install of sections 1, 2, 4
>   and 5 with `ops/setup/verify-install.sh` ([section 7.2.2](#722-install-check-on-a-small-machine-or-test-vm)).
> - **The isolated Tart VM is a guest test runner only** (section 7). It has discard-only networking (no
>   internet, no host network) and 2 CPUs / 6 GiB RAM on the reference host. It cannot install the factory
>   from this guide, cannot fit the local model, and cannot reach any model engine. Don't try to run the
>   full factory in it. To get code into it, use the offline staging path in
>   [section 7.4](#74-staging-code-into-the-isolated-vm).

| Need | Why | How |
| :-- | :-- | :-- |
| Apple Silicon Mac, 64 GB RAM recommended for Qwen3.6-35B-A3B 4-bit | The 35B model is sized for an M1 Max with 64 GB; see `docs/baselines/s0-memory-slots.md` for measured peaks. Inkling 2 Mini 4-bit (section 3.2) uses a separate Rapid-MLX 1.1.3 venv | — |
| A recent macOS | Rapid-MLX (Metal) and Tart (Apple Virtualization) need it. The repo does not pin a minimum macOS version; use a current release. | — |
| Xcode Command Line Tools | `git`, compilers. Without them `/usr/bin/python3` and `/usr/bin/git` are failing shims; `ops/lib/toolchain.sh` skips them on purpose | step 1 of [section 1.1](#11-bootstrap-an-empty-mac-in-order) (GUI or headless) |
| Homebrew | Installs everything in `ops/Brewfile` | step 2 of section 1.1 (upstream installer; needs an admin password) |
| `gh`, `git`, `python@3.14` | Needed to clone the repo and build the venv, so they are installed **before** the clone | step 3 of section 1.1: `brew install gh git python@3.14` |
| `ops/Brewfile` packages | The three above, plus `colima` / `docker` / `docker-compose` for local Langfuse | `brew bundle --file ops/Brewfile --no-upgrade` (section 2, after cloning) |
| Python 3.14 + the factory venv | Every script runs `$HOME/.venvs/factory/bin/python` | see section 2 |
| `uv` (optional) | Not required by the repo. Hermes Agent ships its own copy. The factory venv is created with `python -m venv` + `pip` | — |
| Hermes Agent v0.23.3 (known-good) | The platform: crons, Kanban board, gateway | upstream installer, section 4.1 |
| Rapid-MLX 0.15.7 (Qwen, known-good) **or** 1.1.3 (Inkling, known-good) + Homebrew `python@3.12` | Serves the local model on `:8000` | `pip` into `~/.rapid-mlx` or `~/.rapid-mlx-1.1.3`, section 3 |
| Rust toolchain (`cargo`) | The S7 controller in `controller/` (`controller/Cargo.toml`); `tests/test_controller_cargo.py` runs `cargo test` and skips itself if `cargo` is missing | upstream `rustup` |
| `gh` (GitHub CLI) | Cloning, PR creation, review diffs, merges | step 3 of section 1.1, then `gh auth login` (section 1.1; re-checked in section 6.5) |
| A frontier CLI: `claude`, `agy` or another (**optional**) | Cloud builder for escalated/fix rounds, and reviews. Claude is the only reviewer whose APPROVE can merge | not part of setup; choose one later in section 6.2. Its sign-in is checked on first real use |

`ops/lib/toolchain.sh` is how every script picks Python and Git. The order is `$FACTORY_PYTHON`,
a legacy personal-agent venv override (name in `factory/external_names.py`), `$HOME/.venvs/factory/bin/python`, then the first working `python3` on `PATH`. For
Git it is `$FACTORY_GIT`, then the first working `git` on `PATH`.

### 1.1 Bootstrap an empty Mac, in order

Run these steps top to bottom in Terminal, as a user in the **Administrators** group. A brand-new Mac has
no Command Line Tools (CLT), Homebrew, `git`, Python or `gh`. Until step 1 is done, `/usr/bin/git` and
`/usr/bin/python3` are only shims that open an "install developer tools" prompt (or fail when there is no
GUI), so don't use them for anything yet. The order matters: the repo's `ops/Brewfile` lives inside the
clone, so the tools you need to clone it (`gh`, `git`) come from a plain `brew install` first.

**Step 1: Xcode Command Line Tools.** Pick one.

- *GUI session* (logged in at the Mac's screen, or over Screen Sharing):

  ```bash
  xcode-select --install     # opens a dialog; click Install and wait for it to finish
  ```

- *Headless* (ssh, `tart exec`, no logged-in GUI). `xcode-select --install` fails here with "no install
  could be requested (perhaps no UI is present)". Use `softwareupdate` instead. The marker file makes
  `softwareupdate` list the CLT package; the label's version changes with each macOS release, so it is
  looked up rather than hard-coded:

  ```bash
  sudo touch /tmp/.com.apple.dt.CommandLineTools.installondemand.in-progress
  CLT_LABEL=$(softwareupdate --list 2>/dev/null \
    | sed -n 's/^[[:space:]]*\* Label: \(Command Line Tools for Xcode[- ].*\)$/\1/p' | sort -V | tail -n 1)
  echo "Installing: $CLT_LABEL"         # e.g. Command Line Tools for Xcode-16.4 or Xcode 27.2-27.2
  sudo softwareupdate --install "$CLT_LABEL" --verbose
  sudo rm -f /tmp/.com.apple.dt.CommandLineTools.installondemand.in-progress
  ```

  If `CLT_LABEL` comes back empty, run `softwareupdate --list` yourself and pass the exact label to
  `sudo softwareupdate --install`. The label will look like one of these:
  `Command Line Tools for Xcode-16.4` (dash, older macOS) or
  `Command Line Tools for Xcode 27.2-27.2` (space, newer macOS).

*Verify:* `xcode-select -p` prints `/Library/Developer/CommandLineTools`, and `/usr/bin/git --version`
prints `git version …` without opening a dialog.

**Step 2: Homebrew** (**upstream**, the command from brew.sh). The installer asks for your macOS (admin)
password for `sudo` and asks you to press Return to continue:

```bash
/bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"
```

For an unattended run (no Return prompt), cache your `sudo` credentials first and set `NONINTERACTIVE=1`.
This still needs an admin user who can `sudo`; it does not bypass the password:

```bash
sudo -v
NONINTERACTIVE=1 /bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"
```

**Headless Homebrew** (ssh or `tart exec`, no TTY). The `sudo -v` path above often fails here with
*"Insufficient permissions to install Homebrew to /opt/homebrew"*: without a TTY the cached sudo ticket
is not shared with the installer's child processes. Use `SUDO_ASKPASS` instead. The upstream installer
then runs `sudo -A`, which asks a helper program for the password instead of a terminal:

```bash
(
  set -e
  # The password lives only in this subshell's environment. read -s does not echo it, and it is
  # never typed on a command line, so it does not reach shell history. If the caller already
  # exported HB_SUDO_PASSWORD (e.g. from a password manager), the prompt is skipped.
  if [ -z "${HB_SUDO_PASSWORD-}" ]; then
    printf 'macOS admin password: ' >&2
    IFS= read -rs HB_SUDO_PASSWORD
    echo >&2
  fi
  export HB_SUDO_PASSWORD
  HB_ASKPASS=$(mktemp /tmp/hb-askpass.XXXXXX)
  trap 'rm -f "$HB_ASKPASS"; unset HB_SUDO_PASSWORD' EXIT   # runs even if the install fails
  printf '#!/bin/sh\nprintf "%%s\\n" "$HB_SUDO_PASSWORD"\n' > "$HB_ASKPASS"
  chmod 700 "$HB_ASKPASS"
  SUDO_ASKPASS="$HB_ASKPASS" NONINTERACTIVE=1 /bin/bash -c \
    "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"
)
```

The helper file in `/tmp` holds no secret: it only prints `$HB_SUDO_PASSWORD`, which exists in the
subshell's process environment and nowhere on disk. The `trap` removes the helper and unsets the
variable when the subshell exits, whether the install succeeded or not.

Then put `brew` on `PATH` for this shell and for future login shells:

```bash
eval "$(/opt/homebrew/bin/brew shellenv)"
echo 'eval "$(/opt/homebrew/bin/brew shellenv)"' >> ~/.zprofile
```

Recent installers print a *Next steps* block with `eval "$(/opt/homebrew/bin/brew shellenv zsh)"` (the
shell name added). For zsh that line is equivalent to the one above; use either form.

*Verify:* `command -v brew` prints `/opt/homebrew/bin/brew`, and `brew --version` prints `Homebrew …`.

**Step 3: `gh`, `git` and Python 3.14, before cloning.**

```bash
brew install gh git python@3.14
```

*Verify:* `command -v gh git` prints `/opt/homebrew/bin/gh` and `/opt/homebrew/bin/git`;
`/opt/homebrew/bin/python3.14 --version` prints `Python 3.14.…`.

**Step 4: sign in to GitHub.**

```bash
gh auth login --hostname github.com --git-protocol https --web
```

Say yes when it asks to authenticate Git with your GitHub credentials, so `git push` works later. With
`--web` it prints a one-time code and a URL; over ssh, open that URL on any machine with a browser. In a
GUI session the token is stored in the login keychain (see [section 6.5](#65-github-cli)); in a headless
session where the keychain is locked, `gh` may fall back to a plain-text config file under `~/.config/gh`.

> **Headless `gh auth login --web`** requires three extra steps that the GUI path does not:
> 1. **Simulate the Enter press:** `gh auth login --web` expects a keypress on stdin to continue after
>    printing the device URL and one-time code. Pipe a newline:
>    ```bash
>    echo '' | gh auth login --hostname github.com --git-protocol https --web
>    ```
> 2. **Ignore the clipboard warning.** `gh` prints *"Failed to copy one-time code to clipboard"* because
>    there is no GUI to copy to; this is harmless. Open the printed URL on any device, enter the
>    one-time code, and the session will be created.
> 3. **Run `gh auth setup-git` afterwards.** The `--web` flag may skip the git-credential prompt.
>    If `git push` later fails with auth errors, run:
>    ```bash
>    gh auth setup-git
>    ```
>    It sets `gh` as git's credential helper for github.com; it asks no questions.

*Verify:* `gh auth status` prints `Logged in to github.com account <GITHUB_USER>`.

(If you can't use `gh` yet and your copy of the repo is public, step 5 can use plain Git over HTTPS instead:
`git clone https://github.com/<GITHUB_USER>/local-llm-software-factory.git ~/code/local-llm-software-factory`.
You still need `gh auth login` before section 6.5.)

## 2. Clone the repo and run the tests safely

Continue from section 1.1. Every command below needs only what steps 1–4 installed.

**Step 5: clone.**

```bash
mkdir -p ~/code
gh repo clone <GITHUB_USER>/local-llm-software-factory ~/code/local-llm-software-factory
cd ~/code/local-llm-software-factory
```

*Verify:* `git -C ~/code/local-llm-software-factory status` prints `On branch main` and
`ops/Brewfile` exists.

**Step 6: the rest of the Brewfile** (adds `colima`, `docker`, `docker-compose`; leaves the step 3 packages
alone because of `--no-upgrade`).

```bash
brew bundle --file ops/Brewfile --no-upgrade
```

*Verify:* `brew bundle check --file ops/Brewfile` prints `The Brewfile's dependencies are satisfied.`

**Step 7: the factory venv.**

```bash
/opt/homebrew/bin/python3.14 -m venv ~/.venvs/factory
~/.venvs/factory/bin/pip install -r requirements-dev.txt
```

*Verify:* `~/.venvs/factory/bin/python --version` prints `Python 3.14.…`, and
`~/.venvs/factory/bin/python -c 'import strands, yaml, ruamel.yaml, pytest'` exits with no output.

`requirements.txt` pins the runtime packages: `strands-agents[openai]`, `strands-agents-tools`, `openai`,
`mlx-lm`, PyYAML and `ruamel.yaml`. `requirements-dev.txt` includes it and adds `pytest`.
`tests/test_fresh_clone_imports.py` fails if a test or `factory/` module imports a third-party
package that neither file pins. Keep the checkout at
`~/code/local-llm-software-factory`: `ops/hermes/factory-job.sh`, `ops/hermes/factory-merge-pr.sh`,
`ops/hermes/factory-review-merge-gate.sh` and the orchestrator cron wrapper all use that path.

Run the suite the same way the factory does, with live tests turned off:

```bash
cd ~/code/local-llm-software-factory
FACTORY_SKIP_LIVE=1 PYTHONDONTWRITEBYTECODE=1 \
  ~/.venvs/factory/bin/python -m pytest -q -p no:cacheprovider tests
```

What keeps this safe:

- `tests/conftest.py` points `HERMES_HOME`, the learning log, breaker state, the Langfuse spool and the kill
  file at a per-test temp directory, stubs the Langfuse network calls, and never runs the real `agy`.
  The suite does not touch `$HOME/.hermes`, the real Hermes Kanban board, or the repo's `state/`.
- Live-model tests in `tests/test_strands_session_live.py` are skipped unless `FACTORY_RUN_LIVE=1`. `FACTORY_SKIP_LIVE=1` also skips them (the merge helper sets this). When enabled, they still skip if Strands or the `:8000` server is missing, or if a live session times out.
- `tests/contract/` (live model / agy / cell contracts) runs only with `FACTORY_CONTRACT=1`. Leave it unset.
- Do not point tests at a live kind/k3d cluster. `tests/test_cell_deploy_stub.py` clears the
  `CELL_KIND_CLUSTER` / `CELL_K3D_CLUSTER` / `CELL_NAMESPACE` variables itself; don't export them for a test run.

## 3. Local model serving (Rapid-MLX on :8000)

The factory's default model endpoint is defined in `config/model-endpoints.yaml`:

| Endpoint | URL | Model id | Notes |
| :-- | :-- | :-- | :-- |
| `rapid-mlx-local` (active `MODEL_ENDPOINT`) | `http://127.0.0.1:8000/v1` | `qwen3.6-35b-4bit` | `context_limit: 131072`; tools, chat, stream |
| `lora-candidate` | `http://127.0.0.1:8001/v1` | `lora-candidate` | only served while a LoRA candidate is evaluated (`docs/qwen-lora-tuning.md`); never the active endpoint |

`qwen3.6-35b-4bit` is Rapid-MLX's alias for the Hugging Face model `mlx-community/Qwen3.6-35B-A3B-4bit`. Model
weights are never committed to this repo. Rapid-MLX downloads them into your local Hugging Face cache the first
time it serves the model.

**Known-good versions** (reference host):

| Component | Version | Source |
| :-- | :-- | :-- |
| Rapid-MLX (Qwen 35B) | 0.15.7 | recorded in `docs/qwen-lora-tuning.md` |
| Rapid-MLX (Inkling 2 Mini) | 1.1.3 | recorded in `docs/design/round-model-record.md` (runtime_version `rapid-mlx-1.1.3`) |
| Python for the Rapid-MLX venv | Homebrew `python@3.12` | the interpreter of the running server in the original benchmark run (raw bench results are not published) |
| Model | `mlx-community/Qwen3.6-35B-A3B-4bit` (alias `qwen3.6-35b-4bit`) | `config/model-endpoints.yaml` |
| Model | `mlx-community/Inkling-2-Mini-4bit` (Inkling 2 Mini 4-bit) | `docs/design/round-model-record.md` |

**Which model the reference host serves today.** The reference host serves Inkling 2 Mini 4-bit (`mlx-community/Inkling-2-Mini-4bit`, Rapid-MLX 1.1.3, 65536 context) as of the 30 Nov 2026 cutover; Qwen 35B remains the rollback target.

**Disk and RAM.** The first `serve` downloads about 20 GB of weights (19 GiB on disk) into the Hugging Face
cache (`~/.cache/huggingface/hub`); keep at least 25 GB free for the weights plus the venv. Serving needs about
64 GB of RAM: idle with the model loaded the host used 34–40 GiB system-wide, and one agent at 64K context
peaked at about 46 GiB (`docs/baselines/s0-memory-slots.md`).

**Install** (**upstream** package, into a dedicated venv under `$HOME/.rapid-mlx` with the launcher at
`$HOME/.local/bin/rapid-mlx`, the path the LaunchAgent templates and `ops/tuning/serve-lib.sh` use):

```bash
brew install python@3.12
/opt/homebrew/bin/python3.12 -m venv ~/.rapid-mlx
~/.rapid-mlx/bin/pip install --upgrade pip
~/.rapid-mlx/bin/pip install 'rapid-mlx==0.15.7'
mkdir -p ~/.local/bin
ln -sf ~/.rapid-mlx/bin/rapid-mlx ~/.local/bin/rapid-mlx
~/.local/bin/rapid-mlx --help
```

For Inkling 2 Mini 4-bit, install Rapid-MLX 1.1.3 into its own venv instead — see section 3.2.

The package is the PyPI distribution `rapid-mlx` (`https://pypi.org/project/rapid-mlx/`). Pin `0.15.7`
until a newer version has been checked against the factory: `ops/tuning/serve-lib.sh` depends on its CLI
(for example, it has no `--adapter-path`).

**Context length: 131072.** The model supports 262144 tokens, but the reference host serves a 131072 (128K)
window and `config/model-endpoints.yaml` (`context_limit: 131072`) and the Hermes context cap
([docs/oom-guard.md](oom-guard.md)) both use that value. The trade-off: a 256K window lets one session hold
more history before compaction, but a single near-full 256K prefill can push a 64 GB host into swap with
everything else running, and Hermes would only start compacting near the real limit. 128K keeps a margin
for one local agent plus the rest of the host. Only raise it on a host with more memory, and change the
config, the serve command and the Hermes cap together.

**64K minimum context floor.** Hermes Agent refuses to run with a model whose context window is below 64 000
tokens (`MINIMUM_CONTEXT_LENGTH` in `hermes-agent/agent/agent_init.py`): *"context window of 32 768 tokens,
which is below the minimum 64 000 required"*. Any model you configure through Hermes must have a window of at
least 64 000 tokens. When serving, the `--context-length` flag must be **≥ 65 536** (the reference host serves
at 131 072). If a model has a smaller window, Hermes will not start builds, reviews, or rounds — you must
switch to a model whose window meets the floor, or increase the served window.

**Run.** The serve command is:

```bash
mkdir -p /tmp/rapidmlx
$HOME/.local/bin/rapid-mlx serve qwen3.6-35b-4bit --port 8000 --no-spec-decode --context-length 131072 \
  >> /tmp/rapidmlx/serve.log 2>&1
```

(`docs/baselines/s0-memory-slots.md` was measured with `--context-length 262144`; those numbers are kept as a
historical baseline.)

**Start it at login (fresh install only).** `ops/setup/launchagents/rapidmlx.plist.template` renders the user
LaunchAgent `com.example.rapidmlx` (RunAtLoad + KeepAlive) for this command. The model id and
`--context-length` come from the `:8000` endpoint in `config/model-endpoints.yaml`. Installing it is
**opt-in**:

```bash
ops/setup/launchagents.sh --dry-run --with-rapidmlx   # show the plan
ops/setup/launchagents.sh --with-rapidmlx             # write and load it
```

Without `--with-rapidmlx` the agent is skipped. With it, the plist is only **created** when none exists. An
existing `com.example.rapidmlx` plist (the reference host's) is never rewritten or reloaded by this step;
`ops/setup/launchagents.sh` only adds `KeepAlive` to it if missing. The flag never touches the chotu
(`:8001`) agent, which stays behind its own `--with-chotu` opt-in.

**Check it:**

```bash
curl -s http://127.0.0.1:8000/v1/models
```

**Not inside the isolated VM.** The model server runs on the host only. The 4-bit 35B model needs far more
memory than the 6 GiB guest has, and under the current isolation (section 7) no model engine on the host is
reachable from inside the VM: there is no network path to `:8000`, and none may be added. Giving a guest
model access would be a change to the VM isolation, which is a security change that needs the factory
owner's explicit approval (see [Flags & Kill Switch](design/flags-and-kill-switch.md)). This guide does not
describe such access, and you should not set it up.

Only one local coding agent runs at a time. Two parallel local agents at 64K context peaked at about 57 GiB on
64 GB (`docs/parallel-slots.md`). Do **not** start the chotu / `:8001` server
(`ops/setup/launchagents.sh --with-chotu`, `ops/install.sh --with-chotu-launchagent`). It is opt-in and
currently disabled on purpose.

### 3.1 Small machine / test VM

The 35B model needs about 64 GB of RAM. On a small machine, or an approved throwaway test VM (section 7.2,
for example 2 CPUs / 6 GiB), serve a small model **on that machine itself** instead, with the same Rapid-MLX
install as above:

```bash
mkdir -p /tmp/rapidmlx
$HOME/.local/bin/rapid-mlx serve qwen3.5-4b-4bit --port 8000 --no-spec-decode --context-length 65536 \
  >> /tmp/rapidmlx/serve.log 2>&1
```

| | Small model (known good) |
| :-- | :-- |
| Alias / served id | `qwen3.5-4b-4bit` / `mlx-community/Qwen3.5-4B-MLX-4bit` |
| Weights | about 2.9 GB in the Hugging Face cache |
| RAM | fits a 6 GiB macOS guest (measured 2026-11-29: Rapid-MLX 0.15.7, MLX Metal `Device(gpu, 0)` in the guest); plan for at least 6 GiB |
| `--context-length` | **65536 or more**: the Hermes 64K floor above applies (factory-117) |

`rapid-mlx recipe` on a 6 GB machine suggests non-coding models; use the one above. It is **for install and
end-to-end checks only**: its coding quality is far below the 35B model, so never judge a card, a prompt or
an engine by its output, and never use it on the reference host.

**Telling the factory which model is served.** Nothing needs a hand edit. Both the Strands session and the
Hermes builder profile install resolve the model the same way (`factory/model/served.py`):

1. `FACTORY_MODEL_ID` (and optionally `FACTORY_MODEL_CONTEXT`), when set. This is the one setting for a
   non-default model. `FACTORY_MODEL_CONTEXT` must be at least 65536; without it a non-default model gets
   65536.
2. Otherwise `GET http://127.0.0.1:8000/v1/models` (loopback only): the served model's id and, when the
   server reports one, its window (else 65536). If the 35B model is listed, today's `qwen3.6-35b-4bit` /
   131072 apply.
3. If the server doesn't answer: `qwen3.6-35b-4bit` / 131072.

`STRANDS_MODEL` still overrides the id for Strands alone, and the `model_registry` flag is not changed. With the
small model serving, (re)write the builder profile. Re-run it after every model change; it backs up the old
profile and rewrites `model.default` and `context_length`:

```bash
python -m factory.runner.hermes_builder install --dry-run   # prints "model ... context_length ... (from server)"
python -m factory.runner.hermes_builder install
# or, explicitly (also works while the server is still loading):
FACTORY_MODEL_ID=qwen3.5-4b-4bit FACTORY_MODEL_CONTEXT=65536 python -m factory.runner.hermes_builder install
```

If you set `FACTORY_MODEL_ID`, export it in the environment the factory jobs run in too, so Strands uses the
same id. Your interactive `~/.hermes/config.yaml` is not touched by any of this; on a test VM point it at the
small model by hand if you use Hermes interactively.

**Keeping the server running on a headless machine.** In a session without a terminal (for example
`tart exec`), `nohup rapid-mlx serve … &` fails with "nohup: can't detach from console" and the server dies
when the session ends. The LaunchAgent above (`--with-rapidmlx`) loads only into a GUI login session, so it
does not start on a headless VM that nobody has logged in to. Use one of:

- **A long-lived session.** Keep one `tart exec -i <vm> …` (or SSH) session open and run the serve command in
  the foreground there; open a second session for the install and the rounds. Stopping that session stops
  the server.
- **`launchctl submit`.** Hands the command to launchd from the current session, so it outlives it and is
  restarted if it exits:

  ```bash
  launchctl submit -l local.rapidmlx-test -o /tmp/rapidmlx/serve.log -e /tmp/rapidmlx/serve.log -- \
    $HOME/.local/bin/rapid-mlx serve qwen3.5-4b-4bit --port 8000 --no-spec-decode --context-length 65536
  launchctl remove local.rapidmlx-test   # stop it again
  ```

  Only on a test VM or small machine, never on the reference host (its server is the `com.example.rapidmlx`
  LaunchAgent).

The guest's own network mode for downloading the weights is section 7.2.1 (softnet, or NAT only with the
owner's per-test acceptance). The rule above still holds: no guest ever reaches the host's `:8000`.

### 3.2 Inkling 2 Mini 4-bit alongside Qwen 35B

Inkling 2 Mini 4-bit is a second production local model. It is served by a separate Rapid-MLX 1.1.3 install,
not the 0.15.7 install used for Qwen, because Rapid-MLX 0.15.7 does not serve the Inkling weights.

**Install (separate venv).** Rapid-MLX 1.1.3 into `~/.rapid-mlx-1.1.3`, with its own launcher at
`~/.local/bin/rapid-mlx-inkling`:

```bash
brew install python@3.12
/opt/homebrew/bin/python3.12 -m venv ~/.rapid-mlx-1.1.3
~/.rapid-mlx-1.1.3/bin/pip install --upgrade pip
~/.rapid-mlx-1.1.3/bin/pip install 'rapid-mlx==1.1.3'
mkdir -p ~/.local/bin
ln -sf ~/.rapid-mlx-1.1.3/bin/rapid-mlx ~/.local/bin/rapid-mlx-inkling
~/.local/bin/rapid-mlx-inkling --help
```

**Serve.** The Inkling LaunchAgent uses its own label and flags:

```bash
mkdir -p /tmp/rapidmlx
$HOME/.local/bin/rapid-mlx-inkling serve mlx-community/Inkling-2-Mini-4bit --port 8000 --no-spec-decode --context-length 65536 \
  >> /tmp/rapidmlx/serve-inkling.log 2>&1
```

The LaunchAgent label is `com.example.rapidmlx-inkling` (a separate plist from the Qwen one, which keeps
`com.example.rapidmlx`). It runs with `--no-spec-decode --context-length 65536`. The repo now ships a template
(`ops/setup/launchagents/rapidmlx.plist.template`) and `ops/setup/launchagents.sh --with-rapidmlx` writes the
chosen model's agent. Note the installer (`ops/install.sh`) does not pass `--with-rapidmlx`, so after a fresh
install you must run it by hand:

```bash
ops/setup/launchagents.sh --with-rapidmlx
```

The choice comes from `FACTORY_MODEL_ID` / `FACTORY_MODEL_CONTEXT` in `~/.hermes/factory-model.env` (written by
the installer's `--model inkling2mini` / `FACTORY_MODEL_CHOICE=inkling2mini` step), or the env vars directly.
The helper writes the Inkling plist (label `com.example.rapidmlx-inkling`, launcher `~/.local/bin/rapid-mlx-inkling`,
log `/tmp/rapidmlx/serve-inkling.log`) and prints a warning if that launcher is missing; the Qwen plist is left
untouched. If you prefer to write the plist by
hand (or on a host where the installer was not run), a minimal plist looks like:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>com.example.rapidmlx-inkling</string>
  <key>ProgramArguments</key>
  <array>
    <string>/bin/sh</string>
    <string>-c</string>
    <string>mkdir -p /tmp/rapidmlx &amp;&amp; exec /Users/<you>/.local/bin/rapid-mlx-inkling serve mlx-community/Inkling-2-Mini-4bit --port 8000 --no-spec-decode --context-length 65536 &gt;&gt; /tmp/rapidmlx/serve-inkling.log 2&gt;&amp;1</string>
  </array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>30</integer>
  <key>ProcessType</key><string>Interactive</string>
  <key>EnvironmentVariables</key>
  <dict><key>PATH</key><string>/Users/<you>/.local/bin:/opt/homebrew/bin:/usr/bin:/bin</string></dict>
</dict>
</plist>
```

Write it to `~/Library/LaunchAgents/com.example.rapidmlx-inkling.plist` (substituting your own home path; launchd does not expand `$HOME` or `~` in plist strings), then load it with the same
`gui/$UID` bootstrap form the rest of the guide uses (see section 10 troubleshooting if you are headless):

```bash
launchctl bootstrap gui/$UID ~/Library/LaunchAgents/com.example.rapidmlx-inkling.plist
```

**Switching between the two models.** Stop the current server, start the other one, then tell the factory which
model is served (section 3.1's "Telling the factory which model is served" applies unchanged). The switch
block uses `bootout`/`bootstrap`, matching the guide's other LaunchAgent instructions:

```bash
# to Inkling:
launchctl bootout gui/$UID/com.example.rapidmlx 2>/dev/null || true
launchctl bootstrap gui/$UID ~/Library/LaunchAgents/com.example.rapidmlx-inkling.plist

# to Qwen:
launchctl bootout gui/$UID/com.example.rapidmlx-inkling 2>/dev/null || true
launchctl bootstrap gui/$UID ~/Library/LaunchAgents/com.example.rapidmlx.plist
```

Then, in the factory job environment, either unset `FACTORY_MODEL_ID` / `FACTORY_MODEL_CONTEXT` (so the
resolver reads `/v1/models`) or set them to the newly served model (Inkling:
`FACTORY_MODEL_ID=mlx-community/Inkling-2-Mini-4bit FACTORY_MODEL_CONTEXT=65536`; Qwen:
`FACTORY_MODEL_ID=qwen3.6-35b-4bit FACTORY_MODEL_CONTEXT=131072`).

**Rollback to Qwen.** `~/.hermes/rollback-to-qwen36.sh` exists on the reference host only (it is not in this
repo); it performs the switch above and reloads the Qwen LaunchAgent. To roll back manually: boot out the
Inkling agent, bootstrap the Qwen one, then unset (or set back to Qwen values) `FACTORY_MODEL_ID` /
`FACTORY_MODEL_CONTEXT` in the factory job environment, and re-run
`python -m factory.runner.hermes_builder install` so the builder profile's `model.default` and
`context_length` follow the served model.

**`FACTORY_MODEL_ID` / `FACTORY_MODEL_CONTEXT` follow the served model.** `config/model-endpoints.yaml` names
`rapid-mlx-local` / `qwen3.6-35b-4bit` with `context_limit: 131072` and is not edited per model switch; the
served-model resolver (`factory/model/served.py`, section 3.1) reads `FACTORY_MODEL_ID` /
`FACTORY_MODEL_CONTEXT` first, then the loopback `/v1/models` answer, then falls back to the 35B default. With
Inkling serving, export `FACTORY_MODEL_ID=mlx-community/Inkling-2-Mini-4bit` and `FACTORY_MODEL_CONTEXT=65536`
in the environment the factory jobs run in (or unset them so the resolver reads `/v1/models`). With the vars
unset, the resolver picks up the Inkling id with a 65536 window; what goes stale until the builder install is
re-run is the installed builder profile (`model.default` / `context_length`), not the resolver.

**Notes.**

- Inkling 2 Mini 4-bit weights download into the Hugging Face cache on first serve; keep the same free-disk headroom.
- The Hermes 64K minimum-context floor applies to Inkling too (`--context-length` must be >= 65536).
- The Qwen LaunchAgent and the Inkling LaunchAgent are never both loaded at once; `:8000` can only be served by one.


## 4. Hermes: install, gateway, crons, handoffs

Hermes Agent is the platform: it runs the crons, the Kanban board and the gateway. The factory runs as cron
scripts and board writes on top of it, so Hermes is never forked or patched by this repo.

### 4.1 Install Hermes Agent

Hermes Agent is an **upstream** project: source `https://github.com/NousResearch/hermes-agent`. Its installer
clones the repo to `$HOME/.hermes/hermes-agent` and installs the `hermes` CLI. Read the installer before piping
it to `bash`:

```bash
curl -fsSL https://raw.githubusercontent.com/NousResearch/hermes-agent/main/scripts/install.sh | bash
```

Where the CLI ends up depends on the upstream version:

| Layout | CLI path | Seen with |
| :-- | :-- | :-- |
| current upstream installer | `$HOME/.local/bin/hermes`, a launcher that execs `$HOME/.hermes/hermes-agent/.hermes/bin/hermes` | v0.23.5 (fresh-install retest 2026-11-29); there is **no** `venv/bin/hermes` |
| older installer | `$HOME/.hermes/hermes-agent/venv/bin/hermes` | the reference host (v0.23.1 canary, v0.23.3) |

The factory scripts find the CLI themselves through `ops/lib/hermes_find.sh` (factory-116). The search order
is `$HERMES_BIN`, then `$HOME/.hermes/hermes-agent/venv/bin/hermes`, then
`$HOME/.hermes/hermes-agent/.hermes/bin/hermes`, then `$HOME/.local/bin/hermes`, then `hermes` on `PATH`.
The first one that is executable and answers `--version` wins. `ops/install.sh` and
`ops/hermes/factory-boot-recover.sh` search this way. `factory/runner/stall_escalate.py` uses the same order but
only checks that the file is executable (no `--version` call; a broken CLI shows up as a gateway problem).
`ops/install.sh` prints `Hermes CLI: <path>`
(`--dry-run` too) and **exits 1** if nothing is found, rather than skipping the crons. Set `HERMES_BIN` only
for a CLI somewhere else.

The rest of this guide calls the CLI `$HERMES_BIN`. Set it to whichever path your install has, and check it:

```bash
HERMES_BIN=~/.local/bin/hermes   # older layout: ~/.hermes/hermes-agent/venv/bin/hermes
"$HERMES_BIN" --version
```

The installer skips `hermes setup` and `hermes gateway install` when it has no terminal ("setup skipped (no
terminal)"), for example under `tart exec` or a piped ssh command. In that case run both yourself (below and
section 4.2).

**Known-good versions** (reference host, as recorded in the repo):

| Version | Where recorded | Notes |
| :-- | :-- | :-- |
| v0.23.1+canary (git describe `v0.23.1+canary.20261116T070005Z-3-gf65af53f28e`, commit `f65af53f`) | `docs/design/factory-design-consolidated.md` | the platform the design was checked against |
| v0.23.3 | `docs/engine-scope.md` (2026-11-22) | current reference host; known gap: the scoped hermes engine launch cannot reach the v0.23 gateway, so the job runs hermes unscoped |
| v0.23.5 | fresh-install retest 2026-11-29 (factory-116) | installed by retest 2026-11-29; not yet verified for factory rounds. CLI at `$HOME/.local/bin/hermes` (see the layout table above) |

The installer tracks upstream `main`, so a fresh install can be newer than v0.23.5. The repo does not record a
tested way to pin an older Hermes checkout. If `"$HERMES_BIN" --version` shows something other than v0.23.x,
ask the operator for the exact commit before running factory rounds, and record it in this table.

Then run the interactive wizard once:

```bash
"$HERMES_BIN" setup
```

Point Hermes's model at the local endpoint (`http://127.0.0.1:8000/v1`, model `qwen3.6-35b-4bit`) with
`hermes model` or the wizard. Never commit `$HOME/.hermes/config.yaml`, `$HOME/.hermes/.env` or anything in
`$HOME/.hermes/secrets/`. Engines are never allowed to read those either (`factory/runner/scope.py`).

**Non-interactive alternative.** `hermes setup` is interactive only. When there is no terminal (for example
under `tart exec` or a piped ssh command) the installer skips it and prints "setup skipped (no terminal)".
Configure the model with `hermes config set` instead. This worked in the fresh-install retest (v0.23.5,
2026-11-29):

```bash
"$HERMES_BIN" config set model.provider custom
"$HERMES_BIN" config set model.default qwen3.6-35b-4bit
"$HERMES_BIN" config set model.base_url http://127.0.0.1:8000/v1
"$HERMES_BIN" config set model.api_key not-needed
"$HERMES_BIN" config set model.context_length 131072
"$HERMES_BIN" config set model.max_tokens 32768
```

The local server needs no key; `not-needed` is a placeholder. Hermes stores `model.api_key` as
`HERMES_MODEL_API_KEY` in `$HOME/.hermes/.env`. Don't print that file or echo the value back to check it.
Set `model.context_length` to the same value as `--context-length` on the serve command (section 3):
131072 here, as in `config/model-endpoints.yaml` and [docs/oom-guard.md](oom-guard.md). It must never be below
the 64 000-token Hermes floor (section 3) or above the served window.

**Verify** once the gateway is running (section 4.2; on a headless machine, see "Headless mode" there):

```bash
"$HERMES_BIN" -z 'Reply with exactly: OK'
```

This sends one real prompt through the gateway to the model on `:8000`. The reply should be `OK`. Two
failures to recognise:

- *"Gateway inaccessible: service_manager_unavailable"*: the gateway is not running. Start it (section 4.2)
  and retry.
- *"context window of … tokens, which is below the minimum 64 000 required"*: the served window is under the
  floor. Restart the server with `--context-length` of at least 65536 (section 3).

**Profiles.** The only Hermes profile the factory uses is the build-round profile `factory-builder`
(section 4.1.1), which `ops/install.sh` installs. Factory cards on the board are assigned to
`factory-worker`, which is deliberately **not** a profile. Never create `$HOME/.hermes/profiles/factory-worker/`,
because that would let the Hermes dispatcher spawn a chat worker for factory cards
(`docs/kanban-control-plane.md`). For the same reason, do not set `kanban.dispatch_profiles` or a global
`kanban.default_assignee`, and keep `kanban.auto_decompose: false`.

#### 4.1.1 The factory-builder profile

Hermes build rounds run under their own profile, `factory-builder` (`~/.hermes/profiles/factory-builder/`,
described in [docs/s2-coding-engine.md](s2-coding-engine.md)). It never touches `~/.hermes/config.yaml`.
**`ops/install.sh` installs it** (section 5) once Hermes is found, by running
`python -m factory.runner.hermes_builder install`. The step is idempotent: an up-to-date profile is left alone,
and a changed one is backed up to `~/.hermes/backups/` before it is rewritten. The model id and context window
follow the served model (`FACTORY_MODEL_ID`/`FACTORY_MODEL_CONTEXT`, else what `:8000` serves). Without Hermes the
step prints `factory-builder profile: skipped` (and `ops/install.sh` stops earlier anyway). `--dry-run` prints
what it would write.

Check it:

```bash
ls ~/.hermes/profiles/factory-builder            # config.yaml must be there
python -m factory.runner.hermes_builder status   # ... installed=1
```

**Without the profile**, Hermes rounds still run, but on the **legacy default-profile launch**: no builder
gateway and no scoped Hermes home. The round log says
`HERMES BUILDER profile=factory-builder not installed ...; legacy default-profile launch`. To install the profile
by hand (for example on a host where you install file by file), run
`python -m factory.runner.hermes_builder install` from the repo. To roll back, run
`python -m factory.runner.hermes_builder disable`, which moves the config to `~/.hermes/backups/`.

The same install step also installs the default **local-factory skill**
(`ops/hermes/skills/local-factory` → `~/.hermes/skills/local-factory` and
`~/.hermes/profiles/factory-builder/skills/local-factory`). It follows the
Agent Skills format (`SKILL.md` plus `references/` and `scripts/`) and is
versioned (`versions/vN/` is a complete snapshot, a `CURRENT` pointer, and
a changelog). It never overwrites `~/.hermes/config.yaml`. Re-running the
install is idempotent and backs up any file it replaces. Settings for
features that are not in the tree yet (automatic planning, installer model
choice) are applied when those keys exist and skipped safely when they do
not. The skill can self-improve through the learning loop (flag
`local_factory_skill_promote`, default on;
`python -m factory.learn.local_factory_skill rollback [vN]` rolls a version
back; set the flag to `off` to disable drafting and promotion). See
[docs/learning-loop.md](learning-loop.md).

**Headless machines** (no GUI login, so no launchd user domain): the scoped route never asks launchd, because it
starts its own sandboxed `gateway run --idle-exit`. The unscoped builder launch (the `SCOPE UNAVAILABLE` fallback
in `factory-job.sh`) first runs `hermes -p factory-builder gateway ensure`. On a headless machine that command
exits 7 with `state=inaccessible` (`service_manager_unavailable`). The launcher then starts the profile's own
unmanaged `gateway run --quiet --idle-exit` and waits for its socket, up to the ensure timeout. The round log
gives the reason on one line:
`HERMES BUILDER profile=factory-builder gateway=ready ensure-rc=7 state=inaccessible headless (no launchd user domain): unmanaged gateway run --idle-exit ensure-rc=0 state=ready`.
If that gateway exits or never listens, the line ends in `state=exited` or `state=timeout` instead, and the
gateway's output is in `~/.hermes/profiles/factory-builder/logs/gateway-stdio.log`.

### 4.2 The gateway LaunchAgent (`ai.hermes.gateway`)

The gateway runs the cron scheduler and the Kanban dispatcher. Install it as a user LaunchAgent:

```bash
"$HERMES_BIN" gateway install   # HERMES_BIN from section 4.1
"$HERMES_BIN" gateway status
```

The agent's label is `ai.hermes.gateway`. It must run in your **logged-in GUI (Aqua) session**. On the reference
host its plist has `LimitLoadToSessionType` = `Aqua`, `Background`, and it is loaded in the `gui/$UID` domain.
Keep it that way, for this reason:

- `claude`, `gh` and `agy` keep their credentials in the macOS **login keychain**. The login keychain is unlocked
  only in the GUI login session. A process started from a raw `ssh` session usually can't read it, so it gets
  `not logged in`, an auth prompt, or a hang.
- Every factory round is started by a Hermes cron. Cron children inherit the gateway's session, so when the
  gateway runs in the GUI session, rounds can use the keychain-backed logins.
- `ops/hermes/factory-detach.sh` starts each round in a new session (setsid + double fork, reparented to launchd)
  that **keeps** that GUI/keychain session but escapes the cron's 3600 s timeout (section 10).

So if you work over ssh, don't run `factory-job.sh`, `factory-merge-pr.sh` or `claude -p` directly from the ssh
shell. Hand the work to Hermes: through a request file (section 4.5), the decision inbox (section 4.6), or
`new-round.sh`, which registers a one-shot cron.

`docs/reboot-recovery.md` lists everything that comes back by itself after a reboot.

**Headless mode (no GUI login).** This covers a Mac where nobody is logged in to the desktop and you are
working through `tart exec`, a piped ssh command, or similar. It was seen in the fresh-install retest
(2026-11-29, Hermes v0.23.5). LaunchAgents live in the `gui/$UID` domain, and that domain only exists while
there is a GUI (Aqua) login. So without one:

1. **The gateway LaunchAgent cannot load.** `hermes gateway install` still writes
   `~/Library/LaunchAgents/ai.hermes.gateway.plist`, but `launchctl` refuses to load it ("Domain does not
   support specified action"). `hermes gateway status` will not show a loaded agent.
2. **Run the gateway as a detached process instead.** In the retest, `hermes gateway install` had already
   left one running (`hermes gateway run --external-supervisor`), and it worked. Check for it first:

   ```bash
   pgrep -fl 'hermes gateway run' || echo 'no gateway process'
   ```

   If none is running, start one detached from your shell, with its output in a log file:

   ```bash
   nohup "$HERMES_BIN" gateway run < /dev/null >> ~/.hermes/gateway.log 2>&1 &
   ```

   Then run the verify step from section 4.1 (`"$HERMES_BIN" -z 'Reply with exactly: OK'`). Before the
   gateway was running it failed with "Gateway inaccessible: service_manager_unavailable"; afterwards it
   replied `OK`.
3. **Nothing restarts at boot.** A gateway you started by hand does not come back after a reboot or a
   crash, so start it again. The same goes for the factory's own LaunchAgents: `ops/install.sh` writes
   their plists, but `launchctl bootstrap` fails (`com.example.factory-boot-recover: bootstrap failed
   rc=125`), so boot-recover (`docs/reboot-recovery.md`) **does not run at boot**. `ops/install.sh` then
   prints a `WARN: LaunchAgent bootstrap failed for: <labels>` line, and a `WARNING:` line just before
   `Installation Complete`. It still exits 0 because everything else was installed.
4. **No keychain logins.** The login keychain is locked without a GUI login (see the list above), so
   `claude`, `gh` and `agy` rounds that rely on keychain-backed credentials may not authenticate. A
   headless machine can configure and test Hermes. It is not a supported host for factory rounds.

To get a normal setup, log in to the GUI once (with auto-login if the Mac must come back by itself), then
re-run `"$HERMES_BIN" gateway install` and `ops/install.sh`. Stop any gateway you started by hand first,
so that two gateways don't run at once.

### 4.3 The `~/.hermes/handoffs/` layout

```
~/.hermes/handoffs/
  tasks/      card specs <card>.md, plus markers: <card>.hold, <card>.failed, <card>.done;
              hold-backup/ keeps released .hold files
  jobs/       per-round state: <card>.r<N>.status, .log, .review.md, .review.md.claude, .pr.diff,
              .tests.log, .guest.log, fj-*.pid and fj-*.detached.log (factory-detach.sh),
              <card>.merged, report-sent.log, boot-recover.log
  inbox/      decision inbox (docs/hermes-inbox.md): waiting *.yaml|*.yml|*.md, processed/, rejected/,
              state/queue.json, state/waiting.json, state/inbox.log
  requests/   request queue (factory-requests cron): waiting *.yaml, processed/, rejected/,
              state/requests.log, state/waiting.json
  reports/    human-readable reports written by operators and jobs (markdown)
```

Worktrees live at `~/code/factory-wt/<card>` on branch `card/<card>`.

### 4.4 Hermes crons the factory uses

List them with `"$HERMES_BIN" cron list` (section 4.1). Don't create, edit or remove crons on a shared
host without the operator.

| Cron name | Schedule | Kind | Script | What it does |
| :-- | :-- | :-- | :-- | :-- |
| `factory-kanban-orchestrator` | every 5 min | `--no-agent` | `~/.hermes/scripts/factory-kanban-orchestrator.sh`, a one-line wrapper that `exec`s `scripts/factory-kanban-orchestrator.sh` in the repo | The orchestrator tick (`factory/kanban/orchestrator.py`). It processes the decision inbox, picks the next eligible card, starts at most one round, merges approved PRs through `factory-merge-pr.sh`, and runs stall recovery when `auto_stall_recovery: on`. Runs only when `kanban_orchestrator: on`. |
| `factory-status-reaper` | every 5 min | `--no-agent` | `ops/hermes/factory-status-reaper.sh` → `~/.hermes/scripts/` | Marks `running` statuses with no live `factory-job.sh` (120 s–72 h old) as `aborted orphaned`, after a `.bak-before-reap-<ts>` backup. Silent when idle. |
| `factory-requests` | every 5 min | `--no-agent` | `ops/hermes/factory-requests.sh` → `~/.hermes/scripts/`, a one-line wrapper that `exec`s `~/.hermes/bin/factory-requests.py` (repo copy `ops/hermes/factory-requests.py`; later updates through `ops/hermes/install-factory-requests.sh`) | Processes `handoffs/requests/*.yaml` (section 4.5). Launches work only through `factory-detach.sh`. |
| `factory-retro` | every 120 min | **agent job** (not `--no-agent`) | none; prompt `ops/hermes/factory-retro.prompt.md` | A Hermes agent turn that proposes retrospective lessons in `state/learn/lessons.json`. Note that it is an agent job, not a no-agent script. See `docs/design/factory-design-consolidated.md` for the open issues with it. |

`ops/install.sh` creates all four if they are missing (matched by name, in any state), with exactly these
commands. For a name that already exists it prints `exists, skipped` (or `already exists`) and changes nothing.
`--dry-run` only prints the commands. Run them by hand only on a new host, and only when `hermes cron list`
doesn't already show the name:

```bash
HERMES_BIN=~/.local/bin/hermes   # or ~/.hermes/hermes-agent/venv/bin/hermes (section 4.1)
"$HERMES_BIN" cron create 5m --name factory-kanban-orchestrator --no-agent --script factory-kanban-orchestrator.sh --deliver local
"$HERMES_BIN" cron create 5m --name factory-status-reaper --no-agent --script factory-status-reaper.sh --deliver local
"$HERMES_BIN" cron create 5m --name factory-requests --no-agent --script factory-requests.sh --deliver local
"$HERMES_BIN" cron create 120m "$(cat ops/hermes/factory-retro.prompt.md)" --name factory-retro --deliver local
```

Before it creates `factory-requests`, `ops/install.sh` copies `ops/hermes/factory-requests.sh` to
`~/.hermes/scripts/`. If `~/.hermes/bin/factory-requests.py` is absent, it also installs the repo copy there. The
wrapper runs the processor under the factory venv python (`~/.venvs/factory/bin/python`, because it needs PyYAML;
`python3` only as a fallback), discards stdout and appends stderr to
`~/.hermes/handoffs/requests/state/requests.err`. When the `factory-requests` cron already exists, the installer
leaves the existing `~/.hermes/scripts/factory-requests.sh` (and any policy switches on it) unchanged. In the same
way, an existing `factory-retro` keeps the prompt it was created with, because the installer never edits a cron
that already exists. Per-round crons named `fj-<card>-r<N>` are one-shots written by
`ops/hermes/new-round.sh`, `ops/hermes/factory-job.sh` (fix rounds) and `factory/runner/wrappers.py`. You don't
create those by hand.

### 4.5 Request files (`~/.hermes/handoffs/requests/`, processor `ops/hermes/factory-requests.py`)

A request is a YAML **data** file. It is loaded with `yaml.safe_load`, and each action accepts only a fixed set
of keys. Nothing in it is executed. Common keys are `id`, `action`, `from`, `note` and `approved_by`. Write the
file atomically: write `.name.part`, then rename it to `name.yaml`.

| `action` | Extra keys | Effect |
| :-- | :-- | :-- |
| `fix_round` | `card`, `round` (int ≥ 2), `engine` (`claude`\|`strands`), `reviewer` (`claude`\|`agy`), `after` (`pid_file_gone` / `resolved`) | Starts round N of an existing card through `factory-detach.sh`, then runs the merge gate. It waits until the kill switch is off, the card is not held or merged, round N is within the card's `Round cap:`, r(N-1) has finished, the `after` conditions are met, and the factory is idle. |
| `create_card` | `card`, `title`, `body` (must contain `Round cap: N`), `release` (bool) | Writes `tasks/<card>.md`. It does not start a round. With `release: true` it also unholds the card. |
| `release` / `unhold` | `card` or `cards` | Moves `tasks/<card>.hold` to `tasks/hold-backup/`. It does not launch work or change queue order; use the inbox for that. |
| `raise_cap` | `card`, `from_cap`, `to_cap` | Raises the card's `Round cap:` by exactly +1. `from_cap` must match the file (a `to_cap` already in force is a no-op), and the task file is backed up first. Processed before any `fix_round` in the same pass. Set `approved_by`. Most raises need no request: see `docs/auto-cap-raise.md`. |
| `answer_locks` | `card`, `answers` (numbered lines, e.g. `2. use X`) | Answers the intake plan gate's open questions in `tasks/<card>.locks-needed.md`. Backs up the task file to `~/factory-backups/`, appends a `## Decisions (locked)` section (unanswered questions take the recommended default, marked `(default)`), and removes only the hold the gate itself wrote, so the gate runs once more. Never removes an inbox or human hold. |
| `deps_install` | `card`, `ecosystem` (`npm`\|`pip`\|`uv`\|`cargo`), `packages` (list of `name` or `name@version`), `approved_by` (required) | Adds a card's approved new dependency on the host, outside the engine sandbox (builders have no network), in the card's worktree on `card/<card>` (created from `origin/<base>` when missing). See below. |

Example:

```yaml
id: 20261117-fix-factory-73
action: fix_round
card: factory-73-setup-guide
round: 2
engine: claude
reviewer: claude
from: <your name>
note: second round after Claude review
```

Results appear in `requests/processed/` or `requests/rejected/`, with one line each in `requests/state/requests.log`.

#### `deps_install`: the networked dependency step

A card that needs a new package cannot add it from the sandbox, and must not hand-write lockfile hashes. File a
`deps_install` request instead. The next round is filed separately: this step never starts a round, clears
`.failed` or changes the cap.

```yaml
id: 20261213-deps-opendal
action: deps_install
card: factory-218-object-store
ecosystem: npm            # npm | pip | uv | cargo
packages: [opendal]       # name (latest stable, pinned exactly) or name@1.2.3 (exact versions only)
approved_by: <your name>  # required; a request without it is rejected
from: <your name>
note: object store backend
```

- A missing `approved_by`, an unknown ecosystem, a malformed or ranged version, or an unknown card is rejected.
- It waits while the kill switch is on or the card has a round running. It refuses a dirty worktree, a worktree
  not on `card/<card>`, and worktree config that could point the tool at another registry (`.npmrc`, `pip.conf`,
  `uv.toml`, `[tool.uv]` index or sources, `.cargo/config*`, non-registry lockfile URLs).
- Commands run with an argument list and a minimal environment pinned to the public registry, scripts and builds
  off: npm `npm install --save-exact --ignore-scripts --no-audit --no-fund <pkgs>`; pip resolves with
  `pip install --dry-run --report --no-deps --only-binary=:all:` and pins `name==version` in `requirements.txt`
  (pip has no lockfile); uv `uv add --no-sync --no-build name==version`; cargo `cargo add name@=version` (latest
  from `cargo search`).
- Verified before committing: only the manifest and lockfile changed and HEAD did not move; the new top-level
  entries are exactly the requested packages, pinned exactly, with no existing entry changed (transitive and
  platform packages may appear in the lockfile only); the tool output shows no install or build script. Otherwise
  the worktree is restored and the request is rejected with the reason.
- It commits `Add <pkgs> dependency (networked step)` and pushes `card/<card>` (normal push, after the same
  private-visibility and origin checks as the job). A GitHub outage keeps the local commit and is recorded in the
  shared outage state (one ping per outage); the next round pushes it. Any other push failure undoes the commit
  and rejects the request.
- The license and unpacked size of each new package (from the registry; `null` when it does not say) go to
  `jobs/<card>.deps.json` and the requests log.

### 4.6 The decision inbox and `ops/hermes/factory-inbox.sh`

The inbox controls **queue order and holds**. The full schema is in `docs/hermes-inbox.md`. Accepted keys are
`release`, `order` (`listed`\|`sequential`), `rebase_to` (only `main`), `hold`, `priority`, plus the
informational `note` / `from` / `id`.

```bash
F=~/code/local-llm-software-factory/ops/hermes/factory-inbox.sh
$F validate my-decision.yaml   # prints "valid" or "invalid: <reason>" (rc 1)
$F submit   my-decision.yaml   # validate, then copy atomically into ~/.hermes/handoffs/inbox/
$F process                     # apply now instead of waiting for the 5-min tick (sends acks)
$F status                      # waiting files, the queue, sequential cards still waiting
```

It runs `python -m factory.inbox` with `$HOME/.venvs/factory/bin/python` (override with `PY=`).
`ops/install.sh` does not install it, so run it from the repo.

The inbox handles `release` and `hold`; request files handle `fix_round`, `create_card`, `unhold`, `raise_cap`, `answer_locks` and `deps_install`.
A card can need both, for example an `unhold` request followed by an inbox `release` that puts it in the queue.

## 5. Installing the factory scripts (file by file)

`ops/install.sh` is the reference for what goes where. Read it; don't run it blind. It also runs
`brew bundle`, `ops/setup/agy-review.sh` (only when agy is chosen or installed) and `ops/setup/launchagents.sh`
(which can reload LaunchAgents), and it
creates crons. On a host that already runs the factory, it has previously re-enabled things that must stay off.
Always start with the dry run, which writes nothing:

```bash
cd ~/code/local-llm-software-factory
ops/install.sh --dry-run
```

Then install file by file, the way the factory's own operators do it. The mapping below is the `FILES` table
from `ops/install.sh`. The installer also installs the `factory-builder` Hermes profile, which is not a file
copy. When you install by hand, run `python -m factory.runner.hermes_builder install` too
([section 4.1.1](#411-the-factory-builder-profile)):

| Repo file | Host destination |
| :-- | :-- |
| `ops/lib/toolchain.sh` | `~/.hermes/lib/toolchain.sh` |
| `ops/hermes/factory-job.sh` | `~/.hermes/scripts/factory-job.sh` |
| `ops/hermes/factory-status-reaper.sh` | `~/.hermes/scripts/factory-status-reaper.sh` |
| `ops/hermes/new-round.sh` | `~/.hermes/scripts/new-round.sh` **and** `~/.hermes/bin/new-round.sh` |
| `ops/hermes/factory-merge-pr.sh` | `~/.hermes/bin/factory-merge-pr.sh` |
| `ops/hermes/factory-review-merge-gate.sh` | `~/.hermes/bin/factory-review-merge-gate.sh` |
| `ops/hermes/factory-report.sh` | `~/.hermes/bin/factory-report.sh` |
| `ops/hermes/factory-boot-recover.sh` | `~/.hermes/bin/factory-boot-recover.sh` |
| `ops/hermes/factory-wait-for-idle-then.sh` | `~/.hermes/bin/factory-wait-for-idle-then.sh` |
| `ops/hermes/factory-detach.sh` | `~/.hermes/bin/factory-detach.sh` |
| `ops/hermes/factory-run-round.sh` | `~/.hermes/bin/factory-run-round.sh` |
| `ops/hermes/factory-memgate.sh` | `~/.hermes/bin/factory-memgate.sh` |
| `ops/hermes/factory-runtime-cap.py` | `~/.hermes/bin/factory-runtime-cap.py` |

For each file: back up the host copy, read the diff, then copy it and make it executable.

```bash
REPO=~/code/local-llm-software-factory
BK=~/factory-backups/$(date +%Y%m%d-%H%M%S)-manual
mkdir -p "$BK" ~/.hermes/bin ~/.hermes/scripts ~/.hermes/lib

install_one() {   # install_one <repo-relative src> <host dest>
  src="$REPO/$1"; dest="$2"
  if [ -f "$dest" ]; then
    cp -p "$dest" "$BK/$(basename "$(dirname "$dest")")-$(basename "$dest")"
    diff -u "$dest" "$src" || true   # read this; stop if the host copy has changes the repo lacks
  fi
  cp "$src" "$dest" && chmod +x "$dest"
}

install_one ops/hermes/factory-detach.sh ~/.hermes/bin/factory-detach.sh
# ... one line per row of the table above
```

Rules that `ops/install.sh` follows, which you should follow by hand too:

- **Never overwrite a host file that is newer than the repo copy.** If the diff shows host-side changes, port them
  into `ops/hermes/` through a card first.
- Install `ops/hermes/factory-job.sh` only after the commit it depends on has reached the main checkout, as
  explained in `docs/autonomy-policy.md` ("Install order").
- Leave the opt-in steps off: `--with-chotu-launchagent` and `--with-hermes-context-cap`. The latter edits
  `$HOME/.hermes/config.yaml`.
- To roll back, copy the files back from your backup directory. Don't re-run `ops/install.sh` to roll back.

Other one-time setup scripts in the repo:

- `ops/setup/agy-review.sh [--dry-run]` writes read-only allow rules for headless agy review (section 6.4).
  `ops/install.sh` runs it only when agy is chosen (section 6.2) or already installed. Otherwise it prints
  `agy review permissions: skipped`.

`ops/install.sh` never installs or signs in to a frontier CLI. It prints the choice from section 6.2: on a
fresh install that is `frontier CLI: none configured (optional)`.
- `ops/setup/launchagents.sh [--dry-run]` writes the boot-recover LaunchAgent and, when a `serve.py` is found,
  the `:8090` page agent, from `ops/setup/launchagents/`. Without `--with-chotu` it never installs chotu. A
  non-dry run reloads changed agents with `launchctl bootout`/`bootstrap`.
- `ops/setup/langfuse.sh` sets up self-hosted Langfuse on Colima at `http://127.0.0.1:3000` (`docs/ops.md`).
  It is optional. With Langfuse down, scores spool locally.
- `ops/controller/install.sh [--dry-run]` builds the Rust controller and writes its plist in shadow mode only,
  without loading it. You don't need it while `controller: launchd`.

## 6. Engines and the optional frontier CLI

`config/engines.yaml` defines the engines. The flag `engine: strands` selects the default builder. The local
engines need no sign-in. The frontier CLIs are optional (section 6.2).

| Engine | Kind | How it runs | Login |
| :-- | :-- | :-- | :-- |
| `strands` (default builder) | local | `~/.venvs/factory/bin/python ~/code/local-llm-software-factory/factory/engine/strands_session.py WORKDIR PROMPT_FILE` against `:8000` | none (local model) |
| `hermes` | local | `hermes chat --query-file PROMPT_FILE --oneshot --in WORKDIR` | none (local model) |
| `claude` (optional) | Claude Code CLI | builder for escalated or fix rounds, and the **only** merge-authorizing reviewer | lazy: on first use (section 6.3) |
| `antigravity` (`agy`, optional) | cloud | `agy -p … --mode accept-edits --sandbox --settings <file> …`, only when flag `antigravity` is `trial`/`on` (currently `off`); always refused for class-P | lazy: on first use (section 6.4) |

### 6.1 Strands

Strands is installed by `requirements.txt` into the factory venv. It needs only the local server. To check it:

```bash
FACTORY_RUN_LIVE=1 ~/.venvs/factory/bin/python -m pytest -q -p no:cacheprovider tests/test_strands_session_live.py
```

This is the one live test. It needs `:8000` up and edits a throwaway file.

### 6.2 Optional: frontier CLI

You can skip this section. Without a frontier CLI the factory still builds cards on the local engine, runs
the tests and opens PRs. **What you can't do without Claude is merge:** the merge gate only accepts a Claude
APPROVE (section 9). Changing which reviewer can authorize a merge is an owner decision for a separate card,
and this section does not change it.

**A local-only install can build and test rounds, but it cannot merge** until a merge-authorizing reviewer is
configured. Today that reviewer is Claude: choose it below (`choose claude --for review`) and sign in. Until
then every round stops after its review with a `needs-action` report and the PR stays open. The owner decision
behind this is in [Frontier CLIs are optional; Claude stays the merge reviewer (factory-106)](design/review-and-merge.md#frontier-clis-are-optional-claude-stays-the-merge-reviewer-factory-106).

**What a local-only install gets instead: a local advisory review (factory-121).** When no frontier CLI is
configured **and** no `claude` or `agy` binary is installed, `factory-job.sh` makes no Claude or agy call. It
runs `python -m factory.runner.local_review`, which sends the card spec and the branch diff to the local model
as one chat completion with **no tools**, `temperature 0` and a bounded `max_tokens` (2048). A looping answer is
cut after the first copy of the loop. The review is written to `<card>.r<N>.review.md` and posted on the PR as
usual, marked advisory. The round status records `review_route=local-advisory verdict=none
local_advisory=<APPROVE|CHANGES_REQUESTED|none> hold=merge-reviewer-required`. The merge gate refuses that
route, and no fix round is queued automatically. If the model never prints a `VERDICT:` line, the result is
`advisory_verdict=none`. Don't use `hermes chat` or `hermes -z` as a reviewer: Hermes is a tool-using agent
and tried to write files and run code during a "review". The local server must be on loopback
(`http://127.0.0.1:8000/v1` by default; `FACTORY_LOCAL_REVIEW_BASE_URL` for another port). Details:
[local-advisory review](design/review-and-merge.md#local-advisory-review-factory-121).

**Choose a CLI** for coding (`code`), review, or both. The choice is recorded in a config file. Setup never
asks you to sign in:

```bash
cd ~/code/local-llm-software-factory
~/.venvs/factory/bin/python -m factory.runner.frontier_cli list                           # known adapters: agy, claude
~/.venvs/factory/bin/python -m factory.runner.frontier_cli choose claude --for code,review
~/.venvs/factory/bin/python -m factory.runner.frontier_cli choose agy --for review         # advisory reviewer
~/.venvs/factory/bin/python -m factory.runner.frontier_cli status
~/.venvs/factory/bin/python -m factory.runner.frontier_cli choose none                     # back to local only
```

| File | What it holds |
| :-- | :-- |
| `config/frontier-cli.yaml` | committed default: `coding: none`, `review: none`. Don't edit it to opt in |
| `config/frontier-cli.local.yaml` | your checkout's choice, written by `choose`. Not committed (`.gitignore`); wins over the default |
| `$FACTORY_FRONTIER_CLI_CONFIG` | an explicit path; wins over both (tests use this) |

`config/factory-flags.yaml` is separate and isn't touched by any of this: the `antigravity` flag still gates
agy builds, and the `engine` flag still picks the default builder.

**The reference host.** Its `ops/hermes/factory-job.sh` still calls `claude` and `agy` with the same command
lines as before, and it doesn't read this file, so rounds there behave exactly as they did. The reference
host's explicit entry, which the operator writes on that host (not through a card), is:

```bash
~/.venvs/factory/bin/python -m factory.runner.frontier_cli choose claude --for code,review
~/.venvs/factory/bin/python -m factory.runner.frontier_cli choose agy --for code,review
```

`ops/install.sh` still configures agy review rules there, because agy is installed.

**Lazy sign-in.** A CLI's sign-in is checked only in two cases:

1. the first time it is used for real work (a build or review turn through the adapter's `run()`), or
2. when you test it explicitly:

   ```bash
   ~/.venvs/factory/bin/python -m factory.runner.frontier_cli test claude
   ```

   The test sends no prompt and spends no tokens. It prints `ok: claude` (rc 0),
   `sign in to claude: <hint>` (rc 3) or `unavailable: claude: <reason>` (rc 1; for example
   `not installed`).

When the CLI isn't signed in, that turn or test stops with `sign in to <cli>: <hint>`, and the hint names
the existing secure sign-in flow (sections 6.3 and 6.4). Local work carries on unaffected. Adapters never
read, print or store credentials. The claude adapter only checks whether `~/.hermes/secrets/claude-token`
*exists*.

**Reviews.** In review mode every adapter is read-only. Claude runs with `Edit`, `Write` and `NotebookEdit`
denied. Headless agy runs without `--mode accept-edits`, so it auto-denies anything not on the read-only
allow list from `ops/setup/agy-review.sh`. Any CLI can review, but only a Claude review authorizes a merge
(`ops/hermes/factory-review-merge-gate.sh`, `ops/hermes/factory-merge-pr.sh`, unchanged). Reviews from agy or
any other CLI are advisory.

#### The adapter contract (`factory/runner/frontier_cli.py`)

| Member | Meaning |
| :-- | :-- |
| `name`, `binaries`, `default_paths` | the adapter name and how its binary is found (`find_binary()`) |
| `probe()` | a check that sends **no** prompt (like `python -m factory.runner.agy_probe`). Returns ok, or a reason such as `not installed` / `not signed in` |
| `needs_login()` | True only when `probe()` says `not signed in` |
| `argv(prompt, mode, ctx)` | the command line for `mode` = `code` or `review` |
| `review_denies_edits(argv)` | True when a review command can't edit. `run()` refuses a review command that fails this check |
| `run(prompt, mode)` | one real turn, with lazy sign-in. Never raises |
| `login_hint` | the text after `sign in to <cli>:` |

The `claude` and `agy` adapters reuse the existing command lines: `factory/runner/scope.py` for a Claude
build, and `ops/hermes/factory-job.sh` for the Claude review and the agy build/review.
`tests/test_frontier_cli.py` fails if either adapter drifts from those.

#### How to add another CLI

Subclass `FrontierCLI`, set the class fields, implement `probe()` without sending a prompt, implement
`argv()` with a read-only review mode, and register the class. This minimal example is the one
`tests/test_frontier_cli.py` uses (`example-cli` is not a real tool):

```python
from factory.runner import frontier_cli as fc

class ExampleCLI(fc.FrontierCLI):
    name = "example"
    binaries = ("example-cli",)
    login_hint = "run `example-cli login` in the GUI session"
    review_forbidden = ("--write",)              # tokens a review command must never carry

    def probe(self, runner=None, timeout_s=30.0):   # no prompt, no tokens
        path = self.find_binary()
        if not path:
            return fc.ProbeResult(False, fc.NOT_INSTALLED)
        rc, _ = fc._run_cmd(runner, [path, "whoami"], timeout_s)
        return fc.ProbeResult(True) if rc == 0 else fc.ProbeResult(False, fc.NOT_SIGNED_IN)

    def argv(self, prompt, mode, ctx):
        return ["example-cli", "run", "--read-only" if mode == "review" else "--write", prompt]

fc.register(ExampleCLI)
```

A new adapter should land in `factory/runner/frontier_cli.py` (or a module that registers it) through a
card, with fixture tests that never call the real CLI. A new CLI never authorizes a merge, and wiring one
into `ops/hermes/factory-job.sh` rounds is a separate card. Never route class-P work to a cloud CLI.

### 6.3 Claude Code (optional)

Skip this unless you chose `claude` in section 6.2. Install the Claude Code CLI per its upstream instructions
so that `claude` is on the `PATH` that cron scripts
see. `ops/hermes/factory-job.sh` and the other scripts put `$HOME/.local/bin` and `/opt/homebrew/bin` on `PATH`.

**Sign in at the Mac (preferred).** Open Terminal in the GUI session, run `claude`, and complete `/login` in the
browser. The credential goes into the login keychain, and the gateway's cron children use it. The review route in
the round status is then `review_route=hermes-cron-claude-native`.

**Sign in from ssh or a phone (OAuth token).** Over ssh the keychain is usually locked, so `/login` either fails
or stores the credential where cron children can't see it. Use the upstream Claude Code command that issues a
long-lived OAuth token instead:

```bash
claude setup-token     # upstream Claude Code command
```

It prints a sign-in URL. Open it on any device, such as your phone, approve, and paste the code back into the ssh
session. The command then prints a token. Save it, without echoing it into logs or chat, to the file the factory
reads:

```bash
umask 077; mkdir -p ~/.hermes/secrets
pbpaste | tr -d '[:space:]' > ~/.hermes/secrets/claude-token    # or paste with a here-doc; never commit it
chmod 600 ~/.hermes/secrets/claude-token
```

By default, `ops/hermes/factory-job.sh` tries the native keychain login first. When that fails with an auth
error, it retries with `CLAUDE_CODE_OAUTH_TOKEN` read from `$HOME/.hermes/secrets/claude-token`. That route
is recorded as `review_route=hermes-cron-claude-tokenfile-fallback`. Both routes count as Claude for the merge
gate. The same order applies to Claude build/fix rounds.

To use the token file first (and native login only if the token-file call fails with an auth error), set
`FACTORY_CLAUDE_AUTH=tokenfile` in `~/.hermes/config/factory-stall.env`. New rounds source that file. Unset the
key, or restore the file's backup, to return to native-first. The token is never echoed, logged, or written
elsewhere.

### 6.4 Antigravity (`agy`, optional)

Skip this unless you chose `agy` in section 6.2. Install the agy CLI per its upstream instructions so that `agy` is on the cron `PATH` (the reference host uses
`$HOME/.local/bin/agy`), and sign in from the GUI session for the same keychain reason as Claude. Then:

```bash
ops/setup/agy-review.sh --dry-run    # shows the read-only review allow rules it would add
ops/setup/agy-review.sh              # writes them (idempotent); never adds a permission-skip flag
~/.venvs/factory/bin/python -m factory.runner.agy_probe   # prints "ok" or "unavailable: <reason>"
```

The probe sends no prompt, so it uses no tokens. It reports `not signed in`, `needs a TTY`,
`quota/rate limited` and similar (`docs/engine-fallback.md`). `--dangerously-skip-permissions` is always
forbidden. agy reviews are advisory only and never authorize a merge. The `antigravity` flag stays `off` unless
the owner approves otherwise.

### 6.5 GitHub CLI

```bash
gh auth login            # in the GUI session, so the token lands in the keychain
gh auth status
```

`factory-job.sh` refuses to push a card branch unless the repo's visibility (via `gh api`) is `private`. Note that
the script names the repo it checks explicitly; a fork must be private too, and that line must be adjusted
through a card.

## 7. The isolated Tart VM

Guest-relevant cards (a `Guest suite: required` line, or a diff touching a `toolchain`/`tart`/`guest`/`vm` path)
also run the full test suite inside the headless macOS VM `factory-isolated-macos`, after the host suite and
before review (`docs/autonomy-policy.md`, `factory/autonomy_guest.py`). A `fail` or `blocked` guest result blocks
the merge.

**On-demand start (factory-127).** The VM is not kept running all the time. To start it by hand: `/bin/bash ~/.hermes/bin/factory-vm-headless.sh` (idempotent; execs `offline_vm_headless.py` with the discard-only flags). The gate starts it automatically for guest-relevant cards via `factory.vm_ondemand.ensure_up` (logs to `~/Library/Logs/factory-isolated-macos-headless.log`), waits for the isolation check + guest agent ping, and holds a per-card lease at `jobs/vm-ondemand.lease`. `python -m factory.vm_ondemand status` shows up/down, leases and last use. Keep the KeepAlive LaunchAgent disabled. `idle-stop` is behind the `vm_idle_stop` flag (default off). Its default mechanism is report-only, because no clean stop is available without new privileges. A one-time guest sudoers rule for `shutdown -h now` enables `--mechanism guest-sudo-shutdown` (`docs/autonomy-policy.md`). It never force-stops the VM.

**What the repo requires.** `factory/autonomy_guest.py` only ever uses `tart exec`. Before it runs anything, it
checks that the running `tart run … factory-isolated-macos` process has exactly these arguments and no others:

```
--net-fd=<N> --no-clipboard --no-audio --no-usb-accessories --no-graphics
```

That gives discard-only networking: one inherited datagram socket whose peer drops every frame. So there is no
NAT, softnet or bridged network, no `--dir` shares (so no host home), no extra disks, no VNC, no clipboard, no
audio and no USB. Any other argument makes the gate `blocked`. Guest paths it expects: user `factory`, venv
`~/.venvs/factory/bin/python` and `git` in `~/.local/bin` inside the guest. Each run clones a git bundle into a
fresh `~/code/factory-guest-suite/<card>` in the guest.

### 7.1 Build the VM from a restore image

Two names matter below. `factory-isolated-macos` is the only VM the gate talks to. `factory-build` is the
work VM you provision; it is cloned into the stopped checkpoints and finally into `factory-isolated-macos`.
(The reference host names its checkpoints `factory-isolated-macos-clean-install` and so on; plain names are
used here so no checkpoint or test VM can be mistaken for the factory VM.)

**Repo files used** (all in `ops/vm/`):

| File | Runs on | What it does |
| :-- | :-- | :-- |
| `ops/vm/offline_vm_supervisor.py` | host | Opens one private datagram socketpair, drops every frame on its end, and runs `tart run --net-fd=<N> --no-clipboard --no-audio --no-usb-accessories --no-graphics <vm>`. Options: `--vm <name>` (default `factory-isolated-macos`), `--graphics`, and `--internet-softnet`. Default mode is discard-only (no NAT, shares, clipboard, audio, USB). `--internet-softnet` (owner-approved test VMs only, [section 7.2.1](#721-internet-only-networking-for-an-approved-test-vm)) runs `tart run --net-softnet --no-clipboard --no-audio --no-usb-accessories --no-graphics <vm>` (internet only, no host or LAN); it refuses `factory-isolated-macos` and any name starting with it, and requires the upstream `softnet` binary on `PATH`, installed setuid-root on the host. |
| `ops/vm/factory-vm-headless.sh` | host | `factory-vm-headless.sh [vm]` starts the VM headless through the supervisor unless a `tart run … <vm>` (VM name as the whole last argument) or a supervisor `--vm <vm>` is already running. Never starts a second copy; a clone whose name only starts with the same text does not count. |
| `ops/vm/guest-agent.pin` | host + guest | Pinned official Tart guest agent release: `version`, `asset`, `sha256`. |
| `ops/vm/build-guest-agent-iso.sh` | host | `build-guest-agent-iso.sh <archive> <out.iso>` checks the archive against the pin and builds a read-only ISO holding the archive, the pin and the two guest files below. |
| `ops/vm/guest/install-guest-agent.sh` | guest only | Re-checks the hash, installs `/usr/local/bin/tart-guest-agent` and loads the LaunchDaemon. |
| `ops/vm/guest/com.factory.tart-guest-agent.plist` | guest only | LaunchDaemon: `tart-guest-agent --run-rpc` as user `factory`. RPC only (what `tart exec` uses); no vdagent, so no clipboard. |

**Never run plain `tart run` on any of these VMs.** Tart's default is NAT networking, which breaks the isolation
rule (and makes the gate refuse the factory VM). Always boot through the supervisor. Don't add shares, disks,
clipboard, VNC, sockets or copied credentials to the guest. Any isolation change is a security change that needs
the owner's approval.

Steps marked **[at the VM window]** need a person in the macOS GUI session, in front of the VM window. Everything
else runs in a host terminal from the repo checkout (`cd ~/code/local-llm-software-factory`).

1. **Install Tart.** Tart is an upstream tool (Cirrus Labs). Either `brew install cirruslabs/cli/tart`, or unpack
   the release app to `~/.hermes/vm-tools/tart/tart.app`. The repo looks for it at `$FACTORY_TART`, then
   `~/.hermes/vm-tools/tart/tart.app/Contents/MacOS/tart`, then `tart` on `PATH`. The commands below write `tart`
   for whichever one you use. Check it with `tart --version`.
2. **Create the work VM from an Apple restore image.**
   `tart create factory-build --from-ipsw latest --disk-size 64` downloads the current macOS restore image from
   Apple on the host. Pass a local `.ipsw` path instead of `latest` to pin one. Don't boot it with Tart directly.
3. **Checkpoint `clean-install`.** `tart clone factory-build clean-install`. Checkpoints stay stopped; you only
   ever clone them.
4. **[at the VM window] Setup Assistant.** `python3 ops/vm/offline_vm_supervisor.py --vm factory-build --graphics`
   opens the VM window on the discard-only network (no NAT). In Setup Assistant:
   - pick language and region. When asked to connect, choose that the computer does not connect to the internet
     (there is a network interface, but nothing answers);
   - skip Apple Account (Apple ID) sign-in, and leave Location Services, analytics, Siri, Screen Time and
     **FileVault off** (step 7 needs the data volume readable from the host);
   - create one local **administrator** account with the account name **`factory`**. Choose a password and keep
     it with the operator. It never goes into the repo, a card, a PR or a log;
   - when the desktop appears, check that System Settings → Users & Groups → *Automatically log in as* is **Off**;
   - shut the VM down from the Apple menu. The supervisor exits when Tart does.
5. **Checkpoint `initialized`.** `tart clone factory-build initialized`.
6. **Download the pinned guest agent and build the ISO.** `ops/vm/guest-agent.pin` pins release `v0.15.0`,
   asset `tart-guest-agent-darwin-all.tar.gz` and its SHA-256. Change the pin only through a card (checked
   against the release's published `checksums.txt`), never by hand on a live host. In a new empty directory
   `<dl>`:

   ```bash
   gh release download v0.15.0 --repo cirruslabs/tart-guest-agent \
     --pattern tart-guest-agent-darwin-all.tar.gz --dir <dl>
   ops/vm/build-guest-agent-iso.sh <dl>/tart-guest-agent-darwin-all.tar.gz <dl>/factory-agent.iso
   ```

   If `gh` says the release isn't found, run `gh release list --repo cirruslabs/tart-guest-agent` and use the
   tag shown for 0.15.0 (with or without the leading `v`). The tag only picks the download. The build script
   checks the archive against the pinned SHA-256 and refuses (exit 4) on any mismatch, or exit 3 if the pin
   is invalid.
7. **Stage the ISO on the stopped work VM's disk.** `factory-build` must be stopped (check `tart list`). The
   supervisor attaches no extra disks (the gate allows none), so the ISO is copied into the guest's
   `/Users/Shared` while the VM is off:

   ```bash
   hdiutil attach -nomount -imagekey diskimage-class=CRawDiskImage "${TART_HOME:-$HOME/.tart}/vms/factory-build/disk.img"
   diskutil list <diskN>          # <diskN> is printed by the attach; find its APFS volume named "Data"
   diskutil mount <dataVolume>    # mounts under /Volumes/<name>
   cp <dl>/factory-agent.iso "/Volumes/<name>/Users/Shared/factory-agent.iso"
   hdiutil detach <diskN>
   ```

   Copy nothing else onto the guest disk, and detach before the next boot.

   **Not yet tried on a clean host.** The reference host attached its ISO another way. This step assumes the
   guest's APFS Data volume mounts read-write on the host, which needs FileVault off in the guest, as in step 4. If
   the mount is read-only, or the copy fails on ownership, stop and report it with the operator. Don't add
   `--disk` or a share to the supervisor to get around it.
8. **[at the VM window] Install the guest agent.** Boot with
   `python3 ops/vm/offline_vm_supervisor.py --vm factory-build --graphics`, log in as `factory`, open Terminal
   and run:

   ```bash
   hdiutil attach -readonly /Users/Shared/factory-agent.iso    # mounts /Volumes/FACTORY_AGENT
   sudo /Volumes/FACTORY_AGENT/install-guest-agent.sh
   hdiutil detach /Volumes/FACTORY_AGENT && rm /Users/Shared/factory-agent.iso
   ```

   From a host terminal, `tart exec factory-build whoami` must print `factory`. If it says the guest agent isn't
   running, read `~/Library/Logs/tart-guest-agent.log` in the guest.
9. **[at the VM window] Guest toolchain.** The guest suite also expects `~/.venvs/factory/bin/python` and `git`
   in `~/.local/bin` for user `factory`. The guest has no network, and this guide doesn't cover how those get in
   (ask the operator). Without them `tart exec` still works, but guest-suite runs fail. Shut down from the Apple
   menu.
10. **Checkpoint `ready`.** `tart clone factory-build ready`.
11. **Create the factory VM and boot it headless.**

    ```bash
    tart clone ready factory-isolated-macos
    ops/vm/factory-vm-headless.sh               # stays in the foreground as the supervisor
    ```

    Check it from another terminal: `tart list` shows `factory-isolated-macos` as `running`,
    `ps -axo args= | grep '[t]art run'` shows exactly
    `… run --net-fd=<N> --no-clipboard --no-audio --no-usb-accessories --no-graphics factory-isolated-macos`,
    and `tart exec factory-isolated-macos whoami` prints `factory`. To keep it running across logins, point a
    per-user LaunchAgent at `ops/vm/factory-vm-headless.sh` in the checkout. It finds the supervisor next to
    itself, so copy both files together if you install them somewhere else.

### 7.2 A throwaway test VM

To try something without touching the factory VM, clone a checkpoint under a name that does **not** start with
`factory-isolated-macos`. The supervisor refuses such names, and the gate only ever talks to
`factory-isolated-macos`:

```bash
tart clone ready fim-test-1
ops/vm/factory-vm-headless.sh fim-test-1    # or: python3 ops/vm/offline_vm_supervisor.py --vm fim-test-1
tart exec fim-test-1 whoami                 # from another terminal
tart stop fim-test-1 && tart delete fim-test-1
```

A running test clone never stops the launcher from starting `factory-isolated-macos`, and the other way round.

The reference host's old checkpoints (`factory-isolated-macos-initialized` and so on) can't be booted through the
repo supervisor under those names. Clone one to a plain name first, for example
`tart clone factory-isolated-macos-initialized initialized`.

Until you have a VM, guest-relevant cards end with `guest=blocked`, which means they cannot merge. Other cards
get `guest=skip` and are unaffected.

#### 7.2.1 Internet-only networking for an approved test VM

The discard-only supervisor above is the default for every VM. When the owner has approved it, a **throwaway
test VM** (never the factory VM) can instead get internet-only networking through Tart's `--net-softnet`, for
example to retest this guide from a clean image.

**When this is allowed.** Only with the owner's explicit approval **for each test**: a specific test VM name, a
specific test, a specific duration. It is never a default, and the factory never uses it:
`ops/vm/factory-vm-headless.sh` and the guest gate only ever start the discard-only mode. The supervisor refuses
`factory-isolated-macos`, and any name starting with it, in this mode (exit code 2).

**Preparation: install softnet on the host (one time, owner step with `sudo`).** Tart's `--net-softnet` runs the
upstream `softnet` binary (from the Tart project), which needs root to set up the network:

1. Get the `softnet` binary from its upstream release.
2. Install it in a directory on the `PATH` of the shell that starts the supervisor, for example
   `/usr/local/bin/softnet`. Tart looks for `softnet` on `PATH` only, so a copy anywhere else is not used.
3. Make it setuid-root: `sudo chown root:wheel /usr/local/bin/softnet && sudo chmod 4755 /usr/local/bin/softnet`.

The supervisor checks `softnet` on `PATH` before starting Tart. If it isn't there, `--internet-softnet` exits 127
and nothing starts. If it is there but not setuid-root, the supervisor prints a warning and Tart will most likely
fail to start the VM. Nothing in the repo installs softnet or changes the host.

**How to start.**

```bash
tart clone ready fim-test-1
python3 ops/vm/offline_vm_supervisor.py --vm fim-test-1 --internet-softnet
```

The supervisor prints one line saying the VM has internet (no host, no LAN) and runs exactly
`tart run --net-softnet --no-clipboard --no-audio --no-usb-accessories --no-graphics fim-test-1`. There is no
`--net-softnet-allow`, and no shares, disks or VNC. `--graphics` is ignored in this mode.

**How to turn internet off again.** Shut the VM down gracefully, then boot it again through the discard-only
supervisor (as in section 7.2 above, without `--internet-softnet`):

```bash
tart stop fim-test-1                                   # graceful shutdown; the supervisor then exits
python3 ops/vm/offline_vm_supervisor.py --vm fim-test-1  # discard-only again
```

**NAT only with the owner's per-test acceptance; never bridged.** Plain `tart run` uses Tart's shared NAT,
which lets the guest reach host services that listen on all interfaces (measured on the reference host: the
Hermes gateway on `*:8644`, `limactl` on `*:53`, ControlCenter on `*:5000` and `*:7000`). `--net-softnet`
(above, factory-112) blocks the host and the LAN and allows only the internet, so prefer it. NAT is allowed
for a **throwaway test VM** only when the owner has explicitly accepted that measured exposure for that one
test (VM name, test, duration), as in the 2026-11-29 fresh-install retest; the acceptance ends with the test.
NAT is **never** used for `factory-isolated-macos` (or any name starting with it), never by the factory
(the supervisor and the guest gate start only discard-only mode), and never to give a guest a route to a host
model (section 3). `--net-bridged` puts the guest on the LAN and is never used.

#### 7.2.2 Install check on a small machine or test VM

A small machine, or an approved internet-only test VM (section 7.2.1, 2 CPUs / 6 GiB), can't serve the local
model, so it can't run the whole factory. It **can** check that this guide installs cleanly. That is the
supported *install check* profile:

| Section | On a small machine or test VM |
| :-- | :-- |
| 1 Prerequisites, 2 Clone/Brewfile/venv | run them; required |
| 3 Local model serving | **don't run the 35B model**; the check reports `SKIP` (not `FAIL`). To test end to end, serve the small model of section 3.1 on that machine |
| 4 Hermes, 5 Factory scripts | run them; required. In section 4.1, skip pointing Hermes at `:8000` |
| 6.2 Frontier CLI | optional; opt in only if you want a card to run end to end there |
| 7–11 | not part of the check |

Then run the read-only check from the checkout:

```bash
cd ~/code/local-llm-software-factory
bash ops/setup/verify-install.sh            # no network calls
bash ops/setup/verify-install.sh --online   # also probes the configured model endpoint's /models
```

It prints one `PASS`/`FAIL`/`SKIP` line per section (§1, §2, §3, §4, §5, §6.2), with the failing check under
each `FAIL`, and exits 0 only when every required section (1, 2, 4, 5) passes. It installs, starts and changes
nothing.

- **§3 is `SKIP`** when it isn't probed (no `--online`) or when the endpoint doesn't answer. The shipped
  `config/model-endpoints.yaml` always names `rapid-mlx-local` (`http://127.0.0.1:8000/v1`), so on a small machine
  you see `not probed` offline and `no model reachable` with `--online`. That is the expected result, not an
  error. (A `not configured` SKIP only appears if that file or its active endpoint is missing.) Add
  `--require-model` on a real factory host to make §3 required.
- **§2 checks the Brewfile with `brew list`**, not `brew bundle check`, so the check stays offline and writes
  nothing; it reports any Brewfile entry that isn't installed.
- **§4 gateway** names the rule that decided it (the matched word in `hermes gateway status`, or the launchd
  state of `ai.hermes.gateway` when the status text isn't recognised).
- **§6.2 is `SKIP`** when no frontier CLI is chosen (the default). It is `PASS` only when at least one chosen
  CLI's binary is found, and `FAIL` (optional, does not change the exit code) when none is.
- **Running a card end to end** needs an engine: a reachable model endpoint (§3 `PASS`) or an opted-in frontier
  CLI (§6.2 `PASS`, then signed in on first use). The last lines of the output say whether one is available. With
  neither, stop after the install check.

This does not change section 7.3: the isolated factory VM (`factory-isolated-macos`, discard-only networking)
still cannot install the factory from this guide, fit the local model or reach any model engine. Run the install
check only on a separate small machine or an approved throwaway test VM, and never add a network route from a
guest to a host model to make §3 pass.

### 7.3 What the VM can and cannot run

The VM is a **guest test runner only**. Because its network discards every frame and nothing is shared with
the host:

| Inside the VM you can | Inside the VM you cannot |
| :-- | :-- |
| Run the test suite against a checkout staged from the host (the guest gate does this per card) | Follow sections 1–6: every install step needs the internet |
| Install Python packages from a wheelhouse staged from the host ([section 7.4](#74-staging-code-into-the-isolated-vm)) | `gh repo clone`, `git fetch`, `pip install` from PyPI, `brew`, sign in to `claude` / `gh` / `agy` |
| Run trials that need no network and no model | Serve or reach a model: the 35B 4-bit model does not fit 6 GiB, and no host engine (`:8000`) is reachable |
| | Run the full factory (crons, Hermes, rounds, review, merge) |

**No model engine is reachable inside the VM under the current isolation.** That is deliberate. Any route
from the guest to a model (a relay, a forwarded port, a share, NAT or softnet networking) is a change to the
VM isolation. It is a security change that needs the factory owner's explicit approval, like a flag flip (see
[Flags & Kill Switch](design/flags-and-kill-switch.md)). Don't design or set one up as part of setup.

### 7.4 Staging code into the isolated VM

The supported offline path is the one the guest gate already uses: the host builds a **git bundle** of the
checkout's `HEAD` and, if the guest needs Python packages, a **pip wheelhouse** for the guest's Python. Both
are piped in over `tart exec -i` stdin. Nothing is shared or mounted, and the VM is never booted, stopped or
reconfigured. `ops/vm/stage-guest.sh` (logic in `factory/stage_guest.py`, bundle code shared with
`factory/autonomy_guest.py`) does this:

```bash
cd ~/code/local-llm-software-factory
bash ops/vm/stage-guest.sh --dry-run factory-isolated-macos            # check isolation and print the plan only
bash ops/vm/stage-guest.sh run factory-isolated-macos                  # stage HEAD
bash ops/vm/stage-guest.sh run factory-isolated-macos --wheels \
  --guest-python-version 3.14                                          # also build and install a wheelhouse
```

What it does:

1. Reads `ps` and refuses (exit 3) unless the running `tart run` for that VM has **exactly**
   `--net-fd=<N> --no-clipboard --no-audio --no-usb-accessories --no-graphics` (the same check as the guest
   gate). Any extra argument (`--dir`, `--vnc`, a NAT/softnet setting), no running VM, or two copies is a
   refusal. `--dry-run` makes the same check, then prints the steps and runs nothing.
2. In `run` mode, pings the guest agent (`tart exec <vm> /bin/echo PING`) and refuses if it does not answer.
3. On the host, writes a git bundle of `HEAD` into a temp folder. With `--wheels`, it also runs
   `pip download --only-binary=:all: --platform macosx_14_0_arm64 --python-version <X.Y>` for
   `requirements-dev.txt` (the same set as SETUP §2). That step needs the **host's** internet; the guest never
   needs it. Pass the guest venv's Python version (`--guest-python-version`). A package with no wheel for
   that platform fails the step.
4. Pipes one tar archive into the guest with `tart exec -i <vm> /usr/bin/tar -xf - -C <dest>`. The default
   `<dest>` is `/Users/factory/code/factory-staged`; `--dest` must be under `/Users/factory/`.
5. In the guest, makes a fresh `<dest>/repo` with the guest's git (`/Users/factory/.local/bin/git`), clones
   the bundle and checks out the exact commit. With `--wheels`, it installs the wheelhouse into the guest
   venv with `pip install --no-index --find-links <dest>/wheels`.

Exit codes: 0 ok, 2 usage, 3 refused, 4 a step failed. The guest's own git and venv must already exist
(they come with the `ready` checkpoint image); this script does not install them.

## 8. Flags, cost caps and the kill switch

All flags are in `config/factory-flags.yaml`, and `factory/flags.py` reads them at runtime. Every flag's off value
means the plain local pipeline. The full table, with allowed values and current defaults, is in
`docs/design/flags-and-kill-switch.md`. `tests/test_docs_flags_table_drift.py` and the drift gate
(`factory/docs/drift.py`) keep that table in sync with the YAML.

The flags a new contributor most often asks about (in-repo values at the time of writing):

| Flag | Current | Meaning |
| :-- | :-- | :-- |
| `self_tuning` | `shadow` | `off`: the tuner never runs. `shadow`: once per build round it writes cap recommendations to `$HERMES_HOME/state/self-tuning-shadow.jsonl` and changes nothing. `on`: it also applies safe learned caps (`docs/self-tuning.md`). |
| `parallel_slots` | `off` | `off`: one round at a time. `shadow`: logs second-slot decisions to `state/controller/shadow.jsonl` only. `on`: two slots, at most two local agents, memgate on every second-slot start (`docs/parallel-slots.md`). |
| `overlap` | `off` | `off`: no overlap. `shadow`: logs overlap decisions to `state/controller/shadow.jsonl` only. `on`: while a card is in Claude review, one overlap round of the next eligible card runs on local strands and is paused when the review lands (`docs/overlap-during-review.md`). |
| `controller` | `rust-shadow` | S7 cell controller mode: `rust-shadow` (today, 2026-11-24 soak), `launchd`, or `rust` (the Rust controller in `controller/`; `docs/cell-controller.md`). Rollback: `launchd`. |
| `cloud_cell` | `off` | S8. `off` refuses every cloud cell start. `approved`/`on` need the owner's budget sign-off. The kill switch always wins (`factory/cell/cloud.py`). |

**Cost caps** are in `config/cost-caps.yaml`: `per_card.max_paid_usd: 0`, `per_day.max_paid_usd: 0`,
`per_card.max_wall_minutes: 45`, and all `paid_paths` are `off`. Included-subscription CLIs (Claude review) are
not counted as paid cloud.

**Kill switch** (`factory/s0/killswitch.py`). It trips when any of these is true:

1. `kill_switch: on` in `config/factory-flags.yaml`;
2. `kill_switch: on` in `config/cost-caps.yaml`;
3. the file `state/KILL` exists in the repo checkout.

When it trips, every paid, cloud or non-local route is refused and routing falls back to local Qwen. It fails
closed: a missing or unreadable flag file also counts as killed. `state/KILL` is the emergency stop that needs no
YAML edit. On a shared host, only the operator should create or remove it.

As a contributor you never flip a flag or raise a cap. A flag or cap change goes through a card that says the
owner approved that specific change. The Claude reviewer checks that no other flag moved.

## 9. PR workflow and the merge gate

- **Factory rounds target only this repo.** `factory-job.sh` builds, tests, pushes and opens PRs only for
  `local-llm-software-factory`: worktrees come from this checkout, and the push guard checks the visibility of
  `jaingxyz/local-llm-software-factory` by name. The card's first `Repo:` line is checked right after the
  round-cap gate. Accepted values are `local-llm-software-factory` and `jaingxyz/local-llm-software-factory`;
  a trailing `.` is ignored, and a card with no `Repo:` line counts as this repo. Any other value, such as
  `Repo: sample-app-app`, ends the round before any worktree, engine, git or gh step. The round gets status
  `aborted foreign-repo`, a `REPO MISMATCH` line in `<card>.r<N>.log` and one `needs-action` report. Nothing is built,
  pushed or opened as a PR. Build other repos outside the factory for now. The proposed multi-repo design is in
  [docs/design/multi-repo-factory.md](design/multi-repo-factory.md).

- **Branches.** Every card is built in `~/code/factory-wt/<card>` on branch `card/<card>`, based on `origin/main`.
  `factory-job.sh` pushes that branch and opens or reuses one PR against `main`.
- **Never push to `main`**, never force-push, never rewrite history, never delete branches. The repo may not have
  GitHub branch protection, so these rules are enforced by the factory scripts below and by convention, not by
  GitHub. Don't add GitHub Actions as a substitute for the gate.
- **Review.** Claude reviews every PR in a separate, read-only session (`claude -p` with edit and commit tools
  denied). It ends with `VERDICT: APPROVE` or `VERDICT: CHANGES REQUESTED`. Changes requested means another fix
  round, up to the card's `Round cap:` (`ops/hermes/factory-runtime-cap.py` enforces it; the default is 4).
- **Local-only installs can't merge.** Without a configured merge-authorizing reviewer (Claude today), rounds
  still build, test and open PRs, but nothing merges. Instead of a Claude review, they get a tool-free local
  advisory review (section 6.2) recorded as `review_route=local-advisory verdict=none local_advisory=…
  hold=merge-reviewer-required`. The round then ends with a `needs-action` report and no fix round. To merge,
  configure Claude (section 6.2). Who can authorize a merge is an owner decision
  ([factory-106 note](design/review-and-merge.md#frontier-clis-are-optional-claude-stays-the-merge-reviewer-factory-106)).
- **The merge gate.** Only a Claude APPROVE can merge (factory-71, `docs/runner-wrappers.md`):
  - `ops/hermes/factory-review-merge-gate.sh <card> <round>` holds (rc 10) unless the round status is `done` with
    a Claude `review_route`, `verdict=APPROVE` and green tests. Otherwise it calls `factory-merge-pr.sh` and
    writes `jobs/<card>.merged` and `tasks/<card>.done`.
  - `ops/hermes/factory-merge-pr.sh <card|pr-url>` re-checks the same rule itself, so every caller is gated,
    including the orchestrator. It refuses `guest=fail|blocked`. It takes a git bundle backup, merges the exact PR
    head onto `origin/main` in a temp worktree, runs the full pytest suite there, and then runs
    `gh pr merge --merge --match-head-commit <tested sha>` (no squash).
  - agy APPROVE is advisory only. A missing, unknown or agy review route holds the merge.
  - `review_route=local-advisory` (factory-121) is not a Claude route. The gate holds (rc 10) and
    `factory-merge-pr.sh` refuses, even if a `verdict=APPROVE` were recorded with it.
- **Never call `gh pr merge` yourself.** Let the orchestrator tick merge, or call `factory-merge-pr.sh` through a
  Hermes job so that it runs with the GUI/keychain `gh` login.
- **Your own changes** go through a card too: write `tasks/<card>.md` (or file a `create_card` request) and let
  the factory build, review and merge it. `factory-merge-pr.sh` only accepts a Claude APPROVE recorded for the
  card's latest factory round, so a hand-pushed branch with no factory round cannot merge through the gate.

## 10. Troubleshooting

Start with the artifacts. They are all plain text. Don't paste secrets, tokens or `$HOME/.hermes/.env` into
reports or chat.

| Where | What |
| :-- | :-- |
| `~/.hermes/handoffs/jobs/<card>.r<N>.status` | first line = round state (`running`, `done … verdict=…`, `failed empty round …`, `deferred: low memory`, `aborted orphaned …`) |
| `~/.hermes/handoffs/jobs/<card>.r<N>.log` | full round log (engine, tests, PR, review) |
| `~/.hermes/handoffs/jobs/<card>.r<N>.review.md` | Claude's review and verdict |
| `~/.hermes/handoffs/jobs/fj-<card>-<engine>-r<N>.detached.log` / `.pid` | the detached launcher's output and PID |
| `~/.hermes/handoffs/inbox/state/` | `queue.json` (inbox queue), `waiting.json` (sequential waits), `inbox.log` |
| `~/.hermes/handoffs/requests/state/requests.log` | accepted and rejected requests |
| `~/.hermes/handoffs/reports/` | operator and job reports |
| `~/.hermes/handoffs/jobs/report-sent.log` | every event, including the ones suppressed by the autonomy policy |

**A card never starts.** Check, in order:

- **Markers:** `tasks/<card>.hold` (held) or `tasks/<card>.failed` (blocked). A `.failed` marker that newer
  evidence supersedes is cleared automatically (`factory/kanban/cards.py`). A held card needs a `release`/`unhold`.
- **Dependencies in the card markdown:** a `Depends:` / `Dependencies:` / `Depends on:` / `Chain after` line
  names cards that must be merged first. Dependencies on a card that is held, stale or superseded never resolve,
  so fix the card text (through a card or `create_card`) or get the dependency merged.
- **Inbox queue vs markdown:** `inbox/state/queue.json` orders cards and adds `sequential` waits. These are
  separate from the markdown dependencies. `factory-inbox.sh status` shows `— waiting on <card> (<state>)`, and a
  `queue stalled:` ack is sent when the predecessor is held, blocked, stuck or `failed_empty_round`. `{"cards": []}`
  clears the queue (`docs/hermes-inbox.md`, "Undo").
- **Board:** a card a human moved to Blocked, Scheduled or Todo on `/kanban` is never claimed
  (`docs/kanban-control-plane.md`).
- **Busy:** one local agent at a time. Any `factory-job.sh`, `strands_session.py`, `hermes chat` or `agy`
  process, or another live `fj-` cron, defers the tick.

**Cap exhaustion.** The round status or a `round_cap_reached` report says the card hit its `Round cap:`. The
request processor raises the cap by +1 on its own when the card is converging or the failure is mechanical (at
most 2 auto raises per card, never above cap 5, never for spend / cloud_cell / chotu / security cards without
an approval on record; `docs/auto-cap-raise.md`). After that the card is held with a re-scope report and the
owner decides. Cost caps are $0 by design, so a paid step is refused, not queued.

**Auth expiry.**

- `gh`: `gh auth status`; re-login in the GUI session.
- Claude: the review log shows `not logged in` / `/login` / `authentication` and no `VERDICT:` line. Run `/login`
  in the GUI session, or refresh `~/.hermes/secrets/claude-token` with `claude setup-token` (section 6.3). If
  the review fell back to agy, the status shows `verdict=none agy_advisory=… hold=claude-review-retry`. Nothing
  merges until a Claude review is re-run and succeeds.
- agy: `python -m factory.runner.agy_probe` → `unavailable: not signed in`. Sign in again in the GUI session.
- Any chosen frontier CLI: `python -m factory.runner.frontier_cli test <name>` prints `sign in to <name>: <hint>`
  when it needs a sign-in (section 6.2). Follow the hint. Local rounds keep running meanwhile.
- If any of these work in GUI Terminal but fail from ssh, that is the keychain/session issue from section 4.2.

**A round says `running` forever.** Hermes kills a `--no-agent` cron script, and every process it started, after
**3600 s**. Rounds therefore never run inside the cron process: each `fj-` wrapper `exec`s
`~/.hermes/bin/factory-detach.sh fj-<card>-<engine>-rN /bin/bash ~/.hermes/bin/factory-run-round.sh <card> <engine> N`,
which returns in about 1 s while the round continues in its own session (`docs/runner-wrappers.md`). Anything you
schedule as a Hermes cron that may run longer than a few minutes must use the same `factory-detach.sh` pattern.
If an old-style wrapper was killed, `factory-status-reaper` marks the status `aborted orphaned` within about
5 minutes. After a reboot, `factory-boot-recover.sh` marks interrupted rounds and relaunches them once.

**`deferred: low memory`.** `factory-memgate.sh` needs 12 GB or 25 % free for local engines (6 GB or 12 % for
cloud engines). Close other memory-heavy apps. `touch ~/.hermes/memgate.disabled` turns the gate off, but only the
operator should do that.

**`guest=blocked`.** Tart is missing, the guest agent is down, or the VM was started with arguments other than the
discard-only set (section 7). The engine can't fix this, so no fix round is queued. Fix the VM, then re-run the round.

**Empty round (`failed empty round … rc=5`).** The engine finished without commits or worktree changes, which is
common with Strands on large cards. The next round escalates to Claude after 2 failed local rounds
(`escalate_after_one_round: off`, `docs/engine-escalation.md`), or split the card (`docs/card-splitting.md`).

---

## 11. Pieces that live outside git

Git alone cannot rebuild a working factory. The pieces below live on the host, mostly under `~/.hermes`,
`~/factory-backups` and the macOS login keychain. This section says what each one is, where it lives, and how to
recreate or ask for it. None of them may be committed. Values of secrets are never written here, only names.

### 11.1 `~/.hermes/config.yaml`

Hermes Agent reads this file at startup: the model endpoint and providers, MCP servers (with their `env`
blocks), toolsets, memory, compression, display, terminal and kanban settings. Some values in it are secrets, such
as provider `api_key` values and MCP server `env` variables. **Never commit this file and never paste it into a
card, PR or log.**

A sanitized snapshot lives in the repo at `ops/hermes/config.example.yaml`. It shows the shape of the config with
every secret replaced by `REDACTED`, home paths shown as `~`, and comments dropped. Regenerate it on the host and
read the diff by hand before committing:

```bash
ops/hermes/export-config.sh                    # reads ~/.hermes/config.yaml, writes ops/hermes/config.example.yaml
git diff ops/hermes/config.example.yaml        # check by hand, then commit
ops/hermes/export-config.sh --check            # re-scan the committed example only (does not read the live config)
```

How the export stays safe (`ops/hermes/hermes_config_redact.py`, stdlib `python3` only):

- **Always redacted:** any key whose name contains a secret word (`key`, `token`, `secret`, `password`,
  `credential`, `auth`, `bearer`, `cookie`, `private`, `signature`, …), everything below such a key, and every
  value below an `env`, `environment` or `headers` mapping (so `mcp_servers/*/env/*` is redacted whatever the
  variable is called). Values that look like secrets are redacted under any key: token prefixes (`sk-`, `ghp_`,
  `xox*-`, `AKIA`, `AIza`, `hf_`, …), JWTs, UUIDs, long hex or random-looking strings, PEM blocks, and URLs with
  `user:pass@` or `?token=`-style parameters.
- **Allowlist, fail closed:** every other leaf key must be listed in `ops/hermes/export-allowlist.txt`. An unknown
  key stops the export (exit 1). The error lists the key *paths*, never the values. Read each value yourself, and
  add the key name to the allowlist only if it can never hold a secret. YAML the simple parser cannot follow (tabs,
  multi-line plain scalars, unterminated quotes, block scalars under unknown keys) also stops the export.
- **Final scan:** the whole output, comments included, is scanned again before it is written. Anything
  secret-looking, any `/Users/<name>` or `/home/<name>` path, any e-mail address, or any input value that was
  redacted makes the export fail. The output is built in a temp file under `$TMPDIR` and copied over
  `config.example.yaml` only after both checks pass. A failed run leaves the tracked file untouched.

The tests (`tests/test_hermes_config_sanitized.py`) use only the fake fixture
`tests/fixtures/hermes/config.fake.yaml` and temp paths (`EXPORT_INPUT`, `EXPORT_OUTPUT`). They never read the live
config or write the tracked example.

### 11.2 Cron schedules

The four factory crons live in the Hermes gateway's cron table on the host, but everything needed to recreate
them is in git: `ops/install.sh` creates any that are missing. List them with
`~/.hermes/hermes-agent/venv/bin/hermes cron list`. Section 4.4 has the scripts and the exact create commands.

| Cron name | Cadence | Kind | What it does | Recreate from |
| :-- | :-- | :-- | :-- | :-- |
| `factory-kanban-orchestrator` | every 5 min | `--no-agent` | Orchestrator tick: processes the decision inbox, picks the next eligible card, starts at most one round, merges approved PRs, runs stall recovery. | `ops/install.sh` (section 4.4) |
| `factory-requests` | every 5 min | `--no-agent` | Processes `~/.hermes/handoffs/requests/*.yaml` and launches work through `factory-detach.sh`. | `ops/install.sh` (section 4.4) |
| `factory-retro` | every 120 min | agent job | A Hermes agent turn that writes retrospective lessons. | `ops/install.sh` (section 4.4); prompt `ops/hermes/factory-retro.prompt.md` |
| `factory-status-reaper` | every 5 min | `--no-agent` | Marks `running` statuses with no live `factory-job.sh` (120 s–72 h old) as `aborted orphaned`. | `ops/install.sh` (section 4.4) |

Cron job ids are generated per host. Don't copy them between hosts or into docs; refer to crons by name.

### 11.3 The Tart VM

The isolated VM `factory-isolated-macos` (section 7) and its stopped checkpoint images (`clean-install`,
`initialized`, `ready`) live in Tart's own storage on the host (`~/.tart/vms/` unless `TART_HOME` is set), not in git. Rebuild
them from a restore image with section 7.1, then clone: `tart clone ready factory-isolated-macos`.

**Headless boot.** The repo has the launcher and supervisor (`ops/vm/factory-vm-headless.sh`,
`ops/vm/offline_vm_supervisor.py`, section 7.1). What stays on the host:

- the per-user LaunchAgent (`~/Library/LaunchAgents/com.<user>.factory-isolated-macos-headless.plist`) that
  runs the launcher at login and keeps it running;
- on the reference host, older **host-only** copies: `~/.hermes/bin/factory-vm-headless.sh` and the supervisor
  `offline_vm_headless.py` in a provisioning folder under `~/.hermes/handoffs/`. They behave the same, except the
  old launcher also treats any VM whose name starts with `factory-isolated-macos` as the factory VM. Switching the
  LaunchAgent to the repo copies is an operator change, not a card change.

Check it with `tart list` (`factory-isolated-macos` should be `running`) and `ps -axo args= | grep '[t]art run'`
(`--net-fd=<N> --no-clipboard --no-audio --no-usb-accessories --no-graphics` and the VM name, nothing more).
These are exactly the arguments `factory/autonomy_guest.py` accepts; any other argument makes the guest gate
`blocked`. Never replace the supervisor with a plain `tart run`, which uses NAT networking.

### 11.4 Kanban DB

Hermes keeps the `software-factory` board in SQLite at
**`~/.hermes/kanban/boards/software-factory/kanban.db`**, next to `board.json`. It is not in git.

Who touches it:

- Normal board changes go through the Hermes CLI (`hermes kanban --board software-factory …`), wrapped by
  `factory/kanban/board.py`, and through the `hermes_cli` kanban modules in the claim lane
  (`factory/kanban/claim_lane.py`).
- Some factory code opens the file directly: the metrics collector reads it read-only (`factory/metrics/collector.py`,
  `mode=ro`), the kanban mirror `ops/hermes/factory-kanban-sync.sh` writes it, and the lane migration
  (`factory/kanban/lane_migrate.py`) backs it up and changes it.

Backups go under `~/factory-backups/`, not `~/.hermes`:

| Who | Where |
| :-- | :-- |
| `factory-kanban-sync.sh`, before it writes | `~/factory-backups/kanban-sync/kanban.db.<ts>.bak` (keeps the newest 48) |
| `python -m factory.kanban.lane_migrate apply` | `~/factory-backups/kanban-lane-<ts>/` (`kanban.db.bak-before-factory-61` via the SQLite backup API, plus `board.json`, `config.yaml` and a `manifest.json`) |
| `ops/install.sh` | `~/factory-backups/<ts>-install/` (the `~/.hermes` scripts it replaces, not the DB) |

For a manual backup, use SQLite's online backup so you don't copy a half-written file:
`sqlite3 ~/.hermes/kanban/boards/software-factory/kanban.db ".backup '$HOME/factory-backups/kanban-manual-$(date +%Y%m%d-%H%M%S).db'"`.
`~/factory-backups/` holds a copy of `config.yaml` too, so treat it as secret-bearing and keep it off shared drives.

### 11.5 API keys and logins (names only, never values)

This is what a new host needs. It lists names and locations only; get the values from the operator or create
them with the commands in section 6. `config/engines.yaml` does **not** list these. It only names engines.

| Name | What it is for | Where it lives | How to create |
| :-- | :-- | :-- | :-- |
| Claude Code login (optional) | Builder/reviewer engine (keychain route) | macOS login keychain | `claude` then `/login` in the GUI session (section 6.3), only once you choose claude (section 6.2) |
| `claude-token` (optional) | Claude review/build token (`CLAUDE_CODE_OAUTH_TOKEN`); fallback by default, or first when `FACTORY_CLAUDE_AUTH=tokenfile` | `~/.hermes/secrets/claude-token` (mode 600) | `claude setup-token` (section 6.3) |
| GitHub CLI login | PRs and merges | macOS login keychain | `gh auth login` in the GUI session (section 6.5) |
| Antigravity login (optional) | `agy` engine | macOS login keychain | sign in from the GUI session (section 6.4), only once you choose agy (section 6.2) |
| `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY` | Local Langfuse tracing | `~/.hermes/secrets/langfuse.env` | `ops/setup/langfuse.sh` generates them |
| `langfuse-login.txt` | Local Langfuse web login | `~/.hermes/secrets/langfuse-login.txt` | `ops/setup/langfuse.sh` |
| Provider `api_key` entries | Hermes model providers | `~/.hermes/config.yaml` (shown as `REDACTED` in the example) | Rapid-MLX on `:8000` needs no real key; any other provider needs its own key |
| MCP server `env` variables | Credentials for MCP servers | `~/.hermes/config.yaml` under `mcp_servers/<name>/env` | Per server; ask the operator |
| `~/.hermes/.env` | Hermes gateway environment | `~/.hermes/.env` | Ask the operator |

Engines are never allowed to read `~/.hermes/secrets/` or `~/.hermes/.env` (`factory/runner/scope.py`). Never
print, paste or commit any of these values.

### 11.6 Summary: what you cannot get from git

| Piece | Location on the host | In the repo |
| :-- | :-- | :-- |
| Hermes config | `~/.hermes/config.yaml` | Sanitized `ops/hermes/config.example.yaml`, regenerated by `ops/hermes/export-config.sh` |
| Cron definitions | Hermes gateway cron table | All four factory crons are created by `ops/install.sh` (section 4.4); none is host-only |
| Tart VM and checkpoints | Tart storage (`~/.tart/vms/` or `$TART_HOME`) | No (rebuild per section 7) |
| VM headless launcher, supervisor, LaunchAgent | `~/.hermes/bin/`, `~/.hermes/handoffs/`, `~/Library/LaunchAgents/` | No |
| Kanban DB | `~/.hermes/kanban/boards/software-factory/kanban.db` | No |
| Backups | `~/factory-backups/` | No |
| Secrets and logins | `~/.hermes/secrets/`, `~/.hermes/.env`, login keychain | Names only (section 11.5) |

---

See also: [README](../README.md), [Operations](ops.md), [Runner wrappers](runner-wrappers.md),
[Hermes inbox](hermes-inbox.md), [Kanban control plane](kanban-control-plane.md),
[Autonomy policy](autonomy-policy.md), [Reboot recovery](reboot-recovery.md),
[Software Factory Design](design/factory-design.md), [Consolidated design (superseded)](design/factory-design-consolidated.md).
