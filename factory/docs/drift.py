"""Factory docs<->code drift gate (factory-55b).

Read-only, deterministic checker:

  (a) Flags: every flag in config/factory-flags.yaml has a row in
      docs/design/flags-and-kill-switch.md whose "Allowed values" equal
      FLAG_ALLOWED[flag] and whose "Current default" equals the YAML value;
      no doc row / FLAG_ALLOWED entry names a flag the YAML does not have;
      every YAML value is one of its allowed values.
  (b) review-and-merge.md: every `factory-job.sh:N[-M]` (or a bare `:N[-M]`
      continuing a factory-job.sh ref on the same line) must be pinned in
      JOB_LINE_PINS, be inside the file, and the cited lines must contain the
      pinned anchor strings.  Pins no longer cited by the doc are drift too.
  (c) DESIGN_CLAIMS: a small explicit allowlist of the design-doc claims
      factory-55a marked *material* (docs/docs-code-drift-report.md); each is
      checked against the code that makes it true.

Exit codes: 0 = OK, 2 = material drift (or a required file is missing).
"""
from __future__ import annotations

import re
import sys
from dataclasses import dataclass
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent.parent

FLAGS_YAML = "config/factory-flags.yaml"
FLAGS_DOC = "docs/design/flags-and-kill-switch.md"
REVIEW_DOC = "docs/design/review-and-merge.md"
JOB_SH = "ops/hermes/factory-job.sh"
MERGE_SH = "ops/hermes/factory-merge-pr.sh"
ARCH_DOC = "docs/design/architecture.md"

# ---------------------------------------------------------------------------
# (a) Allowed values per flag.  Must cover exactly the flags in
# config/factory-flags.yaml: a missing or extra entry is reported as drift,
# so adding a flag forces this table (and the doc row) to be updated.
# ---------------------------------------------------------------------------
FLAG_ALLOWED: dict[str, tuple[str, ...]] = {
    "kill_switch": ("off", "on"),
    "model_registry": ("off", "on"),
    "circuit_breaker": ("off", "shadow", "on"),
    "grok_interim_review": ("off", "on"),
    "claude_rereview_queue": ("off", "on"),
    "stall_detection": ("off", "shadow", "on"),
    "escalate_after_one_round": ("off", "on"),
    "escalation_engine": ("agy", "claude"),
    "langfuse_scores": ("off", "on"),
    "engine": ("hermes", "strands"),
    "strands_shadow": ("off", "dryrun"),
    "antigravity": ("off", "trial", "on"),
    "decider": ("off", "shadow", "on"),
    "personal_memory": ("off", "readonly"),
    "kb_sweep": ("off", "on"),
    "controller": ("launchd", "rust-shadow", "rust"),
    "cloud_cell": ("off", "approved", "on"),
    "learning_log": ("off", "on"),
    "auto_stall_recovery": ("off", "on"),
    "kanban_orchestrator": ("off", "on"),
    "kanban_claim_lane": ("off", "on"),
    "learning_loop": ("off", "on"),
    "lesson_auto_approve": ("off", "on"),
    "lesson_levels": ("off", "on"),
    "skills_autopromote": ("off", "shadow", "on"),
    "bandit": ("off", "shadow", "live"),
    "prompt_variant": ("off", "shadow", "on"),
    "kb_mcp": ("off", "on"),
    "worker_kb": ("off", "on"),
    "memory_provider": ("builtin", "kb"),
    "qwen_lora": ("off", "on"),
    "card_sizing_review": ("off", "on"),
    "self_tuning": ("off", "shadow", "on"),
    "parallel_slots": ("off", "shadow", "on"),
    "overlap": ("off", "shadow", "on"),
    "agy_skip_permissions": ("off", "vm"),
    "stall_escalation": ("off", "on"),
    "stall_escalation_minutes": ("5", "10", "15", "20", "30", "45", "60"),
    "hung_engine_minutes": ("0", "5", "10", "15", "20", "30"),
    "hermes_builder_proxy": ("off", "on"),
    "memory_admission": ("off", "shadow", "on"),
    "memory_degrade": ("off", "on"),
    "local_factory_skill_promote": ("off", "on"),
    "hermes_timeout_split": ("off", "on"),
    "vm_idle_stop": ("off", "on"),
    "card_intake_plan": ("off", "shadow", "on"),
    "factory_kb_recall": ("off", "shadow", "on"),
}


# ---------------------------------------------------------------------------
# (b) Pinned factory-job.sh line refs cited by review-and-merge.md.
# Key = the ref exactly as cited ("N" or "N-M"); value = (label, anchors).
# Every anchor must appear within the cited line range.
# ---------------------------------------------------------------------------
JOB_LINE_PINS: dict[str, tuple[str, tuple[str, ...]]] = {
    "573": ("VERDICT extraction", ("grep -iE '^[*_ #]*VERDICT",)),
    "647-655": ("verdict echoed to log/status", ('REVIEW route=$route', 'verdict=${v:-none}')),
    "514-520": ("ALLOW/DENY + read-only review prompt", ("ALLOW=", "DENY=", "READ-ONLY code review")),
    "662": ("review posted as PR comment", ('gh pr comment "$PRURL"',)),
}


# ---------------------------------------------------------------------------
# (c) Material design claims from factory-55a (docs/docs-code-drift-report.md).
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Claim:
    ref: str            # where 55a marked it material
    doc: str            # repo-relative doc path
    doc_text: str       # text the doc must contain ("" = none required)
    code: str           # repo-relative code path backing the claim ("" = none)
    code_text: str      # text the code must contain
    forbid: str = ""    # text the doc must NOT contain (a removed false claim)


DESIGN_CLAIMS: list[Claim] = [
    Claim("55a §3c factory-71 merge gate", REVIEW_DOC,
          "factory-71 hard Claude APPROVE gate", MERGE_SH, "factory-71 hard merge gate"),
    Claim("55a §3c guest-suite merge gate", REVIEW_DOC,
          "guest=fail|blocked", MERGE_SH, "guest=(fail|blocked)"),
    Claim("55a §3c removed false claim", REVIEW_DOC,
          "", "", "", forbid="does not verify the verdict"),
    # factory-97: the per-PR design-impact gate stays documented and wired.
    Claim("factory-97 design-impact merge gate", REVIEW_DOC,
          "Design-impact gate (factory-97)", MERGE_SH, "factory.docs.cli design-impact"),
    Claim("factory-97 design-impact review prompt", REVIEW_DOC,
          "Design-impact gate (factory-97)", JOB_SH, "Design-impact gate (factory-97"),
]
# 55a §5: architecture.md flag count must equal the YAML flag count (computed).
_ARCH_COUNT_RE = re.compile(r"Feature flags \((\d+) flags\)")


def _read(rel: str, errors: list[str]) -> str | None:
    p = REPO_ROOT / rel
    try:
        return p.read_text()
    except FileNotFoundError:
        errors.append(f"MISSING: {rel} not found")
    except OSError as e:
        errors.append(f"MISSING: {rel}: read error: {e}")
    return None


def _norm(v: object) -> str:
    if v is True:
        return "on"
    if v is False:
        return "off"
    return str(v).strip()


def _load_yaml_flags(errors: list[str]) -> dict[str, str] | None:
    text = _read(FLAGS_YAML, errors)
    if text is None:
        return None
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as e:
        errors.append(f"FLAG DRIFT: {FLAGS_YAML}: parse error: {e}")
        return None
    if not isinstance(data, dict):
        errors.append(f"FLAG DRIFT: {FLAGS_YAML}: top-level is not a mapping")
        return None
    return {k: _norm(v) for k, v in data.items() if k != "version"}


# ---------------------------------------------------------------------------
# Check (a)
# ---------------------------------------------------------------------------
_ROW_RE = re.compile(r"^\|\s*\d+\s*\|\s*`(\w+)`\s*\|(.*)$", re.MULTILINE)
_ANNOT_RE = re.compile(r"\s*\([^)]*\)\s*$")


def _extract_flag_table(text: str) -> dict[str, dict[str, object]]:
    r"""Return {flag: {"allowed": tuple, "current": str}} from table rows.

    Row shape: ``| N | `flag` | `a` \| `b` | `cur` (annot) | description |``.
    ``_ROW_RE`` consumes through the pipe after the flag name, so cells[0]
    is "Allowed values" and cells[1] is "Current default".
    """
    out: dict[str, dict[str, object]] = {}
    for m in _ROW_RE.finditer(text):
        cells = re.split(r"(?<!\\)\|", m.group(2))
        if len(cells) < 2:
            continue
        allowed = []
        for v in cells[0].split("\\|"):
            v = _ANNOT_RE.sub("", v.replace("`", "")).strip()
            if v:
                allowed.append(v)
        current = _ANNOT_RE.sub("", cells[1].replace("`", "")).strip()
        out[m.group(1)] = {"allowed": tuple(allowed), "current": current}
    return out


def check_flags_and_kill_switch() -> list[str]:
    errors: list[str] = []
    flags = _load_yaml_flags(errors)
    doc_text = _read(FLAGS_DOC, errors)
    if flags is None or doc_text is None:
        return errors
    table = _extract_flag_table(doc_text)

    for name in sorted(set(table) - set(flags)):
        errors.append(f"FLAG DRIFT: '{name}' in {FLAGS_DOC} table but not in {FLAGS_YAML}")
    for name in sorted(set(FLAG_ALLOWED) - set(flags)):
        errors.append(f"FLAG DRIFT: '{name}' in drift.FLAG_ALLOWED but not in {FLAGS_YAML}")

    for name, value in flags.items():
        expected = FLAG_ALLOWED.get(name)
        if expected is None:
            errors.append(
                f"FLAG DRIFT: '{name}' in {FLAGS_YAML} has no FLAG_ALLOWED entry in "
                f"factory/docs/drift.py (add its allowed values)"
            )
        elif value not in expected:
            errors.append(f"FLAG DRIFT: '{name}' YAML value {value!r} not in allowed {expected}")
        entry = table.get(name)
        if entry is None:
            errors.append(f"FLAG DRIFT: '{name}' in {FLAGS_YAML} but not in {FLAGS_DOC} table")
            continue
        if expected is not None and set(entry["allowed"]) != set(expected):
            errors.append(
                f"FLAG DRIFT: '{name}' allowed values in docs {entry['allowed']} != {expected}"
            )
        if entry["current"] != value:
            errors.append(
                f"FLAG DRIFT: '{name}' YAML value={value!r} but docs current={entry['current']!r}"
            )
    return errors


# ---------------------------------------------------------------------------
# Check (b)
# ---------------------------------------------------------------------------
_REF_RE = re.compile(r"`([\w./-]*):(\d+)(?:-(\d+))?`")


def _job_refs(doc_text: str) -> list[tuple[int, str, int, int]]:
    """Return (doc_line, key, start, end) for each factory-job.sh line ref."""
    refs = []
    for ln, line in enumerate(doc_text.splitlines(), 1):
        last_path = ""
        for m in _REF_RE.finditer(line):
            path = m.group(1) or last_path
            last_path = path
            if not path.endswith("factory-job.sh"):
                continue
            start = int(m.group(2))
            end = int(m.group(3) or start)
            key = f"{start}-{end}" if m.group(3) else str(start)
            refs.append((ln, key, start, end))
    return refs


def check_review_and_merge() -> list[str]:
    errors: list[str] = []
    doc_text = _read(REVIEW_DOC, errors)
    job_text = _read(JOB_SH, errors)
    if doc_text is None or job_text is None:
        return errors
    job_lines = job_text.splitlines()
    cited = set()
    for ln, key, start, end in _job_refs(doc_text):
        cited.add(key)
        where = f"{REVIEW_DOC}:{ln} cites factory-job.sh:{key}"
        if end < start or start < 1 or end > len(job_lines):
            errors.append(f"DEAD REF: {where} but the file has {len(job_lines)} lines")
            continue
        pin = JOB_LINE_PINS.get(key)
        if pin is None:
            errors.append(
                f"DEAD REF: {where}, which is not pinned in drift.JOB_LINE_PINS "
                f"(pin it with the anchor text the cited lines must contain)"
            )
            continue
        label, anchors = pin
        span = "\n".join(job_lines[start - 1:end])
        for a in anchors:
            if a not in span:
                errors.append(f"DEAD REF: {where} ({label}) but {a!r} is not on those lines")
    for key in sorted(set(JOB_LINE_PINS) - cited):
        errors.append(f"DEAD REF: JOB_LINE_PINS[{key!r}] is no longer cited by {REVIEW_DOC} (remove the pin)")
    return errors


# ---------------------------------------------------------------------------
# Check (c)
# ---------------------------------------------------------------------------
def check_design_claims() -> list[str]:
    errors: list[str] = []
    cache: dict[str, str | None] = {}

    def text(rel: str) -> str | None:
        if rel not in cache:
            cache[rel] = _read(rel, errors)
        return cache[rel]

    for c in DESIGN_CLAIMS:
        doc = text(c.doc)
        if doc is None:
            continue
        if c.doc_text and c.doc_text not in doc:
            errors.append(f"CLAIM DRIFT [{c.ref}]: {c.doc} no longer says {c.doc_text!r}")
        if c.forbid and c.forbid in doc:
            errors.append(f"CLAIM DRIFT [{c.ref}]: {c.doc} says {c.forbid!r} again")
        if c.code:
            code = text(c.code)
            if code is not None and c.code_text not in code:
                errors.append(
                    f"CLAIM DRIFT [{c.ref}]: {c.doc} documents it but {c.code} "
                    f"no longer contains {c.code_text!r}"
                )

    flags = _load_yaml_flags(errors)
    arch = text(ARCH_DOC)
    if flags is not None and arch is not None:
        m = _ARCH_COUNT_RE.search(arch)
        if m is None:
            errors.append(f"CLAIM DRIFT [55a §5 flag count]: {ARCH_DOC} has no 'Feature flags (N flags)'")
        elif int(m.group(1)) != len(flags):
            errors.append(
                f"CLAIM DRIFT [55a §5 flag count]: {ARCH_DOC} says {m.group(1)} flags, "
                f"{FLAGS_YAML} has {len(flags)}"
            )
    return errors


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------
def collect() -> list[str]:
    return check_flags_and_kill_switch() + check_review_and_merge() + check_design_claims()


def check() -> int:
    """Run all drift checks. Return 0 = OK, 2 = material drift."""
    errors = collect()
    if errors:
        for err in errors:
            print(f"DRIFT: {err}", file=sys.stderr)
        print(f"FAIL: {len(errors)} material docs<->code drift finding(s)", file=sys.stderr)
        return 2
    print("OK: no material docs<->code drift detected")
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["check"]:
        return check()
    print("Usage: python -m factory.docs.cli check", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
