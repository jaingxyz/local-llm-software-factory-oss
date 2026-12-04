# Auto cap raise (factory-80)

the maintainer, 21 Nov 2026: "Hermes should have acted, not you." Cards 68 (20 Nov) and 60 (21 Nov) used up their
`Round cap:`. The request processor rejected the next `fix_round` and the orchestrator asked for a cap raise
that the standing approval (16 Nov 2026, 10:17 PM PST) already covered. Earlier precedents: 46b 3→4,
45d 3→5, 64 3→4→5, 67 3→4, 68 2→3, 60 2→3.

The policy lives in the request processor, `ops/hermes/factory-requests.py`. It runs every 5 minutes as the
Hermes no-agent cron `factory-requests`.

## When Hermes raises a cap by itself

A card has used its last round when one of these happens:

- a `fix_round` request asks for round cap+1, or
- the scan finds a card whose last round is the cap round and finished within the last 24 hours, with no
  request pending for it.

Hermes raises the cap by **+1** when the last round is one of:

- **CHANGES REQUESTED and converging.** The number of BLOCKING/MAJOR finding lines in its review is not
  higher than in the previous review. A first review always counts as converging.
- **CHANGES REQUESTED with a mechanical failure.** The review names a syntax error, a needed rebase or merge
  conflict, an import error, or an environment problem (timeout, OOM, disk full, flaky test).
- **An empty or broken round.** The status is `failed ...` or `aborted ...`, or there is no verdict.

The raise is done in this order:

1. The task file is backed up to `~/.hermes/backups/<card>.md.bak-<ts>`.
2. `Round cap: N` becomes `N+1`, and an `## Auto cap raise (<time>)` section with the reason is added to the
   task file.
3. A report is written to `~/.hermes/handoffs/reports/<ts>-<card>-auto-cap-raise.md`.
4. An `auto-fixed` event is posted. The notify classifier never pings for `auto-fixed`
   (`factory/autonomy_policy.py`).
5. The next round goes ahead:
   - from the scan: a `fix_round` request named `auto-cap-<card>-r<N+1>-<ts>.yaml` is written. The engine is
     `claude` when the card's engine allowlist has it, otherwise `strands`, and the reviewer is `claude`.
   - from a request: that request's round is launched.

## Guardrails

- **At most 2 auto raises per card, and never above cap 5.** Raises are counted from the `## Auto cap raise`
  sections in the task file. Manual `raise_cap` requests don't count toward the 2.
- **When the auto raises are used up**, or the review findings are growing (the card is diverging), Hermes:
  1. writes `tasks/<card>.hold`,
  2. writes a re-scope report, `reports/<ts>-<card>-rescope.md`,
  3. only then posts `blocked: needs the maintainer — ...`.
- **Some cards are never auto-raised** unless an approval is on record:
  - spend, budget or paid cards,
  - GPU or cloud_cell cards,
  - chotu cards,
  - security cards and cards with a security hold,
  - cards whose title has `HUMAN` or `BUDGET GATE`,
  - cards whose header says "Do not raise caps".

  An approval on record is one of:
  - `approved_by` on the `fix_round` request,
  - `Auto cap raise: approved` in the task header,
  - a `handoffs/approvals/<card>*` file with `approved_by:` and `categories: [cap_raise]` (or `all`).

  Without one, Hermes posts `blocked: needs the maintainer` once per card and round.
- **Other limits.** Held or merged cards are skipped. Nothing happens while the kill switch is on. A request
  more than one round past the cap is rejected; file the rounds in order.

## Race fix

Each pass processes requests in this order:

1. `raise_cap`
2. `create_card`, `release`, `unhold`
3. `fix_round`

The round-cap check of a `fix_round` happens when it is processed, so a `raise_cap` filed next to its
`fix_round` lands first (this is what went wrong with 68). A `raise_cap` whose `to_cap` is already in force,
for example because the auto policy got there first, is a no-op and is not rejected.

## "needs the maintainer"

The phrase appears only for human decisions:

- product or scope (re-scope after a diverging card or used-up auto raises),
- spend beyond the caps, or a spend, cloud, chotu or security card,
- destructive steps.

Other rejections, such as a malformed request or a round far past the cap, are reported as `needs-action`
without that wording.

## Install and rollback

The repo copy is installed to the host while the factory is idle:

- `ops/hermes/install-factory-requests.sh`. It refuses while any job runs. It checks the syntax, backs up
  `~/.hermes/bin/factory-requests.py` to `~/.hermes/backups/factory-requests.py.bak-<ts>`, copies the new
  file and verifies the md5.
- `--with-skill` also writes this policy into the software-factory-ops skill and its lessons file, using
  `ops/hermes/apply-skill-cap-policy.py`. Both files are backed up first.

Rollback options:

- **Policy only:** set `FACTORY_AUTO_CAP_RAISE=0` in `~/.hermes/scripts/factory-requests.sh`. A cap overrun
  is then rejected as before.
- **Whole processor:** `cp -p ~/.hermes/backups/factory-requests.py.bak-<ts> ~/.hermes/bin/factory-requests.py`.
- **One raise:** restore the task file from the backup named in its report.
