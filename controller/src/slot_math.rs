//! Slot math: compute slots_free, select next card, determine reason.
//!
//! The dispatcher has a single slot (slots_total = 1).  The Rust controller
//! mirrors this: it counts active fj- crons (excluding the next card's own
//! cron) and whether a local agent is running.

use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet};

use serde_json::json;

use crate::burst::{burst_decision_to_status, evaluate_burst_plan};
use crate::eligibility::{has_r1_wrapper, is_dep_merged};
use crate::models::{CardMarkers, CostCapsData, FlagsData, HoldFile, QueueCard, TickResult};
use crate::modes::resolve_controller_mode;
use crate::sha256::sha256_hex;

/// Engines that cost nothing, so `max_paid_usd` does not apply to them.
/// Must match `LOCAL_ROUTES` in `factory/s0/killswitch.py`.  `claude` is
/// intentionally not on that kill-switch list (coding Claude stays blocked
/// when the kill switch is on) but factory builder rounds use the included
/// subscription / token-file route, not paid API billed against max_paid_usd.
const LOCAL_ROUTES: &[&str] =
    &["local", "hermes", "strands", "claude_review_local_cli", "qwen_local"];

/// Budget gate: LOCAL_ROUTES plus subscription Claude (`Engine: claude`).
fn budget_free(engine: &str) -> bool {
    engine == "claude" || LOCAL_ROUTES.contains(&engine)
}

/// Value of `TickResult::writer` for rows written by this binary.
pub const WRITER: &str = "rust";

/// Count used slots, matching `shadow_hook.py` (docs/cell-controller.md,
/// "Slot Counting"): fj- crons other than `fj-<next_card>-*`, and at least 1
/// if a local agent is running.
pub fn count_slots_used(
    active_crons: Option<&HashSet<String>>,
    agent_running: bool,
    next_card: Option<&str>,
) -> u32 {
    let count = active_crons.map_or(0, |crons| {
        crons
            .iter()
            .filter(|c| c.starts_with("fj-"))
            .filter(|c| match next_card {
                Some(next) if !next.is_empty() => !c.starts_with(&format!("fj-{next}-")),
                _ => true,
            })
            .count() as u32
    });
    if agent_running {
        count.max(1)
    } else {
        count
    }
}

/// True when an active cron belongs to `card` (`fj-<card>-...`), the
/// dispatcher's "already has an active cron job" skip.
fn has_own_cron(card: &str, active_crons: Option<&HashSet<String>>) -> bool {
    let prefix = format!("fj-{card}-");
    active_crons.is_some_and(|crons| crons.iter().any(|c| c.starts_with(&prefix)))
}

/// Python's sorted eligible list before inbox ordering
/// (`factory/kanban/start_pick.py::eligible_cards`): every `tasks/factory-*.md`
/// card whose derived state is `queued` and that `is_card_eligible` accepts,
/// sorted by `(order, card)`.
///
/// A card is out when it is superseded, merged (`is_dep_merged` against the
/// merged set), held, failed, has a round status / `.started` / `.state`
/// marker, has an active `fj-<card>-*` cron or a leftover `fj-<card>-*-r1.sh`
/// wrapper, or any `Depends` token is not merged.  The board column (`todo` /
/// `blocked`, claim-lane Ready) is not visible here.
pub fn eligible_cards(
    holds: &[HoldFile],
    markers: &CardMarkers,
    active_crons: Option<&HashSet<String>>,
) -> Vec<String> {
    let held: HashSet<&str> = holds.iter().map(|h| h.card_id.as_str()).collect();
    let mut out: Vec<(u64, &String)> = markers
        .specs
        .iter()
        .filter(|(card, spec)| {
            !spec.superseded
                && !is_dep_merged(card, &markers.merged)
                && !held.contains(card.as_str())
                && !markers.failed.contains(*card)
                && !markers.started.contains(*card)
                && !has_own_cron(card, active_crons)
                && !has_r1_wrapper(card, &markers.wrappers)
                && spec.depends.iter().all(|d| is_dep_merged(d, &markers.merged))
        })
        .map(|(card, spec)| (spec.order, card))
        .collect();
    out.sort();
    out.into_iter().map(|(_, c)| c.clone()).collect()
}

/// `order_eligible` (factory/inbox/processor.py) without its side effects:
/// live queue cards first in queue order, then the rest in `eligible` order;
/// a queue card whose `after` is not done waits.
///
/// `done(c)` is Python's `card_states[c] in (merged, superseded) or
/// is_dep_merged(c, merged)`: a held, failed, in-flight, unknown or typo
/// `after` card is not done, so it blocks.  An empty queue leaves `eligible`
/// as it is.
pub fn order_by_queue(eligible: Vec<String>, queue_cards: &[QueueCard], markers: &CardMarkers) -> Vec<String> {
    if queue_cards.is_empty() {
        return eligible;
    }
    let done = |c: &str| {
        markers.specs.get(c).is_some_and(|s| s.superseded) || is_dep_merged(c, &markers.merged)
    };
    let live: Vec<&QueueCard> = queue_cards.iter().filter(|e| !done(&e.card)).collect();
    let blocked = |a: Option<&str>| a.is_some_and(|a| !a.is_empty() && !done(a));
    // Stall guard (`order_eligible`'s `pass_through`): a card waiting on intake
    // locks does not stop the queue; a card that does not `Depends` on it waits
    // on that card's own `after` instead.
    let after_of: HashMap<&str, Option<&str>> =
        live.iter().map(|e| (e.card.as_str(), e.after.as_deref())).collect();
    let passes = |card: &str, after: &str| {
        markers.waiting_on_locks.contains(after)
            && !markers.specs.get(card).is_some_and(|s| {
                let target: BTreeSet<String> = [after.to_string()].into();
                s.depends.iter().any(|d| is_dep_merged(d, &target))
            })
    };
    let waiting: HashSet<&str> = live
        .iter()
        .filter(|e| {
            let mut a = e.after.as_deref();
            if blocked(a) {
                let mut seen: HashSet<&str> = HashSet::new();
                while let Some(cur) = a.filter(|c| !c.is_empty() && !seen.contains(c)) {
                    if !passes(&e.card, cur) {
                        break;
                    }
                    seen.insert(cur);
                    a = after_of.get(cur).copied().flatten();
                }
            }
            blocked(a)
        })
        .map(|e| e.card.as_str())
        .collect();
    // `{e["card"]: i ...}`: a duplicate entry keeps its last position.
    let pos: HashMap<&str, usize> = live.iter().enumerate().map(|(i, e)| (e.card.as_str(), i)).collect();
    let kept: Vec<String> = eligible.into_iter().filter(|c| !waiting.contains(c.as_str())).collect();
    let mut keyed: Vec<((u8, usize), String)> = kept
        .into_iter()
        .enumerate()
        .map(|(i, c)| (pos.get(c.as_str()).map_or((1, i), |&p| (0, p)), c))
        .collect();
    keyed.sort_by_key(|(k, _)| *k);
    keyed.into_iter().map(|(_, c)| c).collect()
}

/// The card Python's tick would start: `eligible_cards` ordered by the inbox
/// queue (`order_by_queue`), first entry.  `waiting.json` is an output of the
/// Python tick, not an input to its pick, so it is not read here.
pub fn select_next_card(
    queue_cards: &[QueueCard],
    holds: &[HoldFile],
    markers: &CardMarkers,
    active_crons: Option<&HashSet<String>>,
) -> Option<String> {
    ready_set(queue_cards, holds, markers, active_crons).into_iter().next()
}

/// The whole ordered ready set (Python's `eligible_cards` after `order_eligible`).
pub fn ready_set(
    queue_cards: &[QueueCard],
    holds: &[HoldFile],
    markers: &CardMarkers,
    active_crons: Option<&HashSet<String>>,
) -> Vec<String> {
    order_by_queue(eligible_cards(holds, markers, active_crons), queue_cards, markers)
}

/// Derive a status when the dispatcher did not pass one.
///
/// `started` means "the slot decision is to start this card"; the Rust core
/// is read-only and never starts anything itself.
fn derive_status(disabled: bool, next: &Option<String>, slots_free: i32) -> &'static str {
    if disabled {
        "disabled"
    } else if next.is_none() {
        "idle"
    } else if slots_free <= 0 {
        "running"
    } else {
        "started"
    }
}

/// Describe why a `max_paid_usd` cap refuses paid spend, or None if it allows it.
fn cap_refusal(name: &str, max_paid_usd: Option<f64>) -> Option<String> {
    match max_paid_usd {
        None => Some(format!("{name} cap missing")),
        Some(usd) if usd > 0.0 => None,
        Some(usd) => Some(format!("{name} max_paid_usd={usd}")),
    }
}

/// The `per_card` and `per_day` `max_paid_usd` caps; None when a cap is missing.
pub(crate) fn paid_caps(caps: &CostCapsData) -> (Option<f64>, Option<f64>) {
    let section = caps.caps.as_ref();
    let per_card = section
        .and_then(|c| c.per_card.as_ref())
        .or(caps.per_card.as_ref())
        .map(|c| c.max_paid_usd);
    let per_day = section.and_then(|c| c.per_day.as_ref()).map(|c| c.max_paid_usd);
    (per_card, per_day)
}

/// Why the `per_card` and `per_day` caps refuse paid spend; empty if they allow it.
pub(crate) fn paid_cap_refusals(per_card: Option<f64>, per_day: Option<f64>) -> Vec<String> {
    [cap_refusal("per_card", per_card), cap_refusal("per_day", per_day)]
        .into_iter()
        .flatten()
        .collect()
}

/// Apply the budget gate to a `started` decision; any other status means
/// nothing would start, so it passes through unchanged.
///
/// A budget-free engine (`LOCAL_ROUTES` or subscription `claude`) always
/// passes.  Anything else, including an unknown engine or None, needs both
/// `per_card` and `per_day` `max_paid_usd` above 0.  A missing cap counts as
/// $0.  Spend is not tracked, so any cap above $0 allows the start.
fn enforce_budget_caps(
    status: String,
    reason: String,
    next: &Option<String>,
    caps: &CostCapsData,
    engine: Option<&str>,
) -> (String, String) {
    if status != "started" || engine.is_some_and(|e| budget_free(e)) {
        return (status, reason);
    }
    let card = next.as_deref().unwrap_or("unknown");
    let Some(engine) = engine else {
        return (
            "budget".to_string(),
            format!("{card} blocked: budget: no engine given, treated as paid"),
        );
    };

    let (per_card, per_day) = paid_caps(caps);
    let refusals = paid_cap_refusals(per_card, per_day);
    if refusals.is_empty() {
        return (status, reason);
    }
    (
        "budget".to_string(),
        format!("{card} blocked: budget: {} (paid engine {engine})", refusals.join(", ")),
    )
}

/// Human-readable reason for the decision when the dispatcher passed none.
pub fn build_reason(
    next: &Option<String>,
    status: &str,
    slots_used: u32,
    slots_free: i32,
    holds: &[HoldFile],
) -> String {
    let held = if holds.is_empty() {
        String::new()
    } else {
        let mut ids: Vec<&str> = holds.iter().map(|h| h.card_id.as_str()).collect();
        ids.sort_unstable();
        format!("; held: {}", ids.join(", "))
    };
    let base = match (status, next) {
        ("disabled", _) => "kanban_orchestrator flag is off".to_string(),
        (_, None) => "no eligible ready card".to_string(),
        (_, Some(card)) if slots_free <= 0 => {
            format!("{card} waits: slot busy (slots_used={slots_used}, slots_free={slots_free})")
        }
        (_, Some(card)) => format!("{card} selected: slot free (slots_free={slots_free})"),
    };
    format!("{base}{held}")
}

/// Rust-side canonical input snapshot, serialised as compact JSON with
/// sorted keys (serde_json's default map is a BTreeMap).
///
/// This intentionally does not reproduce Python's `_canonical_input_snapshot`
/// byte-for-byte (the Rust core does not see merged cards or derived card
/// states); rows are told apart by `writer` and paired by `tick_id`.
#[allow(clippy::too_many_arguments)]
pub fn canonical_snapshot(
    queue_cards: &[QueueCard],
    waiting_cards: &[QueueCard],
    holds: &[HoldFile],
    markers: &CardMarkers,
    flags: &FlagsData,
    caps: &CostCapsData,
    active_crons: Option<&HashSet<String>>,
    agent_running: bool,
    next_card: Option<&str>,
    status: &str,
    reason: &str,
    breaker_states: &BTreeMap<String, String>,
) -> String {
    let crons: Option<BTreeSet<&str>> =
        active_crons.map(|c| c.iter().map(String::as_str).collect());
    let holds: BTreeSet<&str> = holds.iter().map(|h| h.card_id.as_str()).collect();
    let waiting: BTreeSet<&str> = waiting_cards.iter().map(|c| c.card.as_str()).collect();
    let queue: Vec<&str> = queue_cards.iter().map(|c| c.card.as_str()).collect();
    let snapshot = json!({
        "active_crons": crons,
        "agent_running": agent_running,
        "breaker_states": breaker_states,
        "caps": caps,
        "controller": resolve_controller_mode(flags.controller.as_deref()),
        "failed": markers.failed,
        "flags": flags,
        "jobs_started": markers.started,
        "merged": markers.merged,
        "specs": markers.specs,
        "holds": holds,
        "next_card": next_card,
        "queue": queue,
        "reason": reason,
        "status": status,
        "waiting": waiting,
        "wrappers": markers.wrappers,
        "writer": WRITER,
    });
    serde_json::to_string(&snapshot).expect("snapshot is always serialisable")
}

/// Compute the slot accounting result.
///
/// Arguments:
/// - `queue_cards`: inbox queue.json entries (order and `after`).
/// - `waiting_cards`: cards from waiting.json (in the inputs hash only; the
///   pick recomputes waiting from the queue, as Python does).
/// - `holds`: cards from tasks/*.hold (never selected as next card).
/// - `markers`: card specs, tasks/*.failed, jobs/ round markers, the merged
///   set and r1 wrappers (factory-95/96; see `select_next_card`).
/// - `flags`: parsed factory-flags.yaml (`kanban_orchestrator: off` → `disabled`).
/// - `caps`: parsed cost-caps.yaml (part of the inputs hash).
/// - `active_crons`: set of active cron job names (from hermes cron list).
/// - `agent_running`: whether a local agent is running.
/// - `next_card`: the dispatcher's selected next card (if any).
/// - `status`: the dispatcher's status string (derived if None).
/// - `reason`: the dispatcher's reason string (built if empty).
/// - `tick_id`: tick id for this row (see `parser::next_tick_id`).
/// - `engine`: the engine selected for this card.  Given in any mode, it goes
///   through the budget gate.  `None` (with `--select-only` unset) is resolved
///   from the card's task file `Engine:` line; `None` in select-only mode is
///   not gated, leaving it for the second call.  A missing/unparseable engine
///   is blocked in `rust` mode.
/// - `select_only`: the caller is only asking for the pick and will come back
///   with its engine, so a `None` engine is not blocked.
/// - `breaker_states`: engine -> breaker state from state/engine_health.json.
///   Mirrored into the result and `inputs_hash`; no decision reads it.
#[allow(clippy::too_many_arguments)]
pub fn compute_tick_result(
    queue_cards: &[QueueCard],
    waiting_cards: &[QueueCard],
    holds: &[HoldFile],
    markers: &CardMarkers,
    flags: &FlagsData,
    caps: &CostCapsData,
    active_crons: Option<&HashSet<String>>,
    agent_running: bool,
    next_card: Option<&str>,
    status: Option<&str>,
    reason: &str,
    tick_id: u64,
    engine: Option<&str>,
    select_only: bool,
    breaker_states: &BTreeMap<String, String>,
) -> TickResult {
    let slots_total: u32 = 1;
    let disabled = flags
        .kanban_orchestrator
        .as_deref()
        .is_some_and(|v| v.eq_ignore_ascii_case("off"));

    // Use the dispatcher's selection if given, otherwise pick one ourselves.
    // A disabled orchestrator selects nothing.
    let next = if disabled {
        None
    } else if let Some(nc) = next_card {
        Some(nc.to_string())
    } else {
        select_next_card(queue_cards, holds, markers, active_crons)
    };

    let slots_used = count_slots_used(active_crons, agent_running, next.as_deref());
    let slots_free = (slots_total as i32) - (slots_used as i32);

    let status = match status {
        Some(s) => s.to_string(),
        None => derive_status(disabled, &next, slots_free).to_string(),
    };
    let reason = if reason.is_empty() {
        build_reason(&next, &status, slots_used, slots_free, holds)
    } else {
        reason.to_string()
    };

    // Resolve the engine for the budget gate: an explicit --engine wins;
    // otherwise (not --select-only) parse the primary engine from the card's
    // task file.  --select-only leaves a missing engine for the second call.
    let engine: Option<String> = match engine {
        Some(e) => Some(e.to_string()),
        None if !select_only => next
            .as_deref()
            .and_then(|c| markers.specs.get(c))
            .and_then(|s| s.engine.clone()),
        None => None,
    };
    let engine_ref = engine.as_deref();

    let rust_mode = resolve_controller_mode(flags.controller.as_deref()) == "rust";
    let (status, reason) = if engine_ref.is_some() || (rust_mode && !select_only) {
        enforce_budget_caps(status, reason, &next, caps, engine_ref)
    } else {
        (status, reason)
    };

    let inputs_hash = sha256_hex(
        canonical_snapshot(
            queue_cards,
            waiting_cards,
            holds,
            markers,
            flags,
            caps,
            active_crons,
            agent_running,
            next.as_deref(),
            &status,
            &reason,
            breaker_states,
        )
        .as_bytes(),
    );

    // Burst decision (stub: always refuse).
    let burst_decision = evaluate_burst_plan(flags, caps);
    let burst_status = burst_decision_to_status(&burst_decision);

    TickResult {
        tick_id,
        slots_total,
        slots_used,
        slots_free,
        next_card: next,
        status,
        reason,
        inputs_hash,
        writer: WRITER.to_string(),
        breaker_states: breaker_states.clone(),
        burst_status,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::eligibility::{parse_engine_line, CardSpec};
    use crate::models::{CapsSection, PerCardCap, PerDayCap};

    fn card(id: &str) -> QueueCard {
        QueueCard::named(id)
    }

    fn card_after(id: &str, after: &str) -> QueueCard {
        QueueCard { after: Some(after.into()), ..QueueCard::named(id) }
    }

    fn hold(id: &str) -> HoldFile {
        HoldFile { card_id: id.into(), reason: String::new(), round_num: None }
    }

    fn crons(names: &[&str]) -> HashSet<String> {
        names.iter().map(|s| s.to_string()).collect()
    }

    fn tick(
        queue: &[QueueCard],
        waiting: &[QueueCard],
        holds: &[HoldFile],
        flags: &FlagsData,
        active: Option<&HashSet<String>>,
        agent: bool,
        next: Option<&str>,
    ) -> TickResult {
        compute_tick_result(
            queue, waiting, holds, &with_specs(queue, CardMarkers::default()), flags, &CostCapsData::default(), active, agent, next, None, "", 1, None, false, &BTreeMap::new(),
        )
    }

    /// `markers` plus a plain `tasks/<card>.md` spec for every queue card.
    fn with_specs(queue: &[QueueCard], mut markers: CardMarkers) -> CardMarkers {
        for c in queue {
            markers.specs.entry(c.card.clone()).or_insert(CardSpec { order: 1, ..CardSpec::default() });
        }
        markers
    }

    #[test]
    fn slots_exclude_next_cards_own_cron() {
        let c = crons(&["fj-a-r1", "fj-b-r2", "other-job"]);
        assert_eq!(count_slots_used(Some(&c), false, Some("a")), 1);
        assert_eq!(count_slots_used(Some(&c), false, None), 2);
        // Prefix match must not swallow fj-ab-*.
        let c = crons(&["fj-ab-r1"]);
        assert_eq!(count_slots_used(Some(&c), false, Some("a")), 1);
    }

    #[test]
    fn agent_running_is_at_least_one_not_additive() {
        assert_eq!(count_slots_used(None, true, None), 1);
        let c = crons(&["fj-x-r1", "fj-y-r1"]);
        assert_eq!(count_slots_used(Some(&c), true, None), 2);
        assert_eq!(count_slots_used(Some(&crons(&["fj-a-r1"])), true, Some("a")), 1);
    }

    #[test]
    fn slots_free_goes_negative_when_oversubscribed() {
        let c = crons(&["fj-x-r1", "fj-y-r1", "fj-z-r1"]);
        let r = tick(&[card("a")], &[], &[], &FlagsData::default(), Some(&c), false, None);
        assert_eq!(r.slots_used, 3);
        assert_eq!(r.slots_free, -2);
        assert_eq!(r.status, "running");
        assert_eq!(r.next_card.as_deref(), Some("a"));
    }

    #[test]
    fn free_slot_selects_first_card() {
        let q = [card("a"), card("b"), card("c")];
        let r = tick(&q, &[], &[], &FlagsData::default(), None, false, None);
        assert_eq!(r.next_card.as_deref(), Some("a"));
        assert_eq!((r.slots_used, r.slots_free), (0, 1));
        assert_eq!(r.status, "started");
        assert!(r.reason.contains("a selected"), "{}", r.reason);
    }

    #[test]
    fn held_cards_are_skipped_and_stale_waiting_json_is_not_read() {
        // waiting.json is the Python tick's output; the pick recomputes it.
        let q = [card("a"), card("b"), card("c")];
        let r = tick(&q, &[card("b")], &[hold("a")], &FlagsData::default(), None, false, None);
        assert_eq!(r.next_card.as_deref(), Some("b"));
        assert!(r.reason.contains("held: a"), "{}", r.reason);
    }

    #[test]
    fn all_held_is_idle() {
        let r = tick(&[card("a")], &[], &[hold("a")], &FlagsData::default(), None, false, None);
        assert_eq!(r.next_card, None);
        assert_eq!(r.status, "idle");
    }

    #[test]
    fn empty_queue_is_idle_noop() {
        let r = tick(&[], &[], &[], &FlagsData::default(), None, false, None);
        assert_eq!(r.next_card, None);
        assert_eq!((r.slots_total, r.slots_used, r.slots_free), (1, 0, 1));
        assert_eq!(r.status, "idle");
        assert_eq!(r.reason, "no eligible ready card");
    }

    #[test]
    fn dispatcher_values_win() {
        let r = compute_tick_result(
            &[card("a")], &[], &[], &CardMarkers::default(), &FlagsData::default(), &CostCapsData::default(),
            None, false, Some("z"), Some("held"), "sizing review", 7, None, false, &BTreeMap::new(),
        );
        assert_eq!(r.next_card.as_deref(), Some("z"));
        assert_eq!(r.status, "held");
        assert_eq!(r.reason, "sizing review");
        assert_eq!(r.tick_id, 7);
    }

    #[test]
    fn kanban_off_is_disabled() {
        let flags = FlagsData { kanban_orchestrator: Some("off".into()), ..FlagsData::default() };
        let r = tick(&[card("a")], &[], &[], &flags, None, false, None);
        assert_eq!(r.status, "disabled");
        assert_eq!(r.next_card, None);
    }

    #[test]
    fn inputs_hash_is_sha256_and_input_sensitive() {
        let q = [card("a")];
        let r1 = tick(&q, &[], &[], &FlagsData::default(), None, false, None);
        let r2 = tick(&q, &[], &[], &FlagsData::default(), None, false, None);
        let r3 = tick(&q, &[], &[hold("a")], &FlagsData::default(), None, false, None);
        assert_eq!(r1.inputs_hash.len(), 64);
        assert!(r1.inputs_hash.chars().all(|c| c.is_ascii_hexdigit()));
        assert_eq!(r1.inputs_hash, r2.inputs_hash);
        assert_ne!(r1.inputs_hash, r3.inputs_hash);
        assert_eq!(r1.writer, "rust");
    }

    #[test]
    fn snapshot_is_order_independent_for_sets() {
        let a = crons(&["fj-a-r1", "fj-b-r1", "x"]);
        let b = crons(&["x", "fj-b-r1", "fj-a-r1"]);
        let f = FlagsData::default();
        let caps = CostCapsData::default();
        let m = CardMarkers::default();
        let s1 = canonical_snapshot(&[], &[], &[], &m, &f, &caps, Some(&a), false, None, "idle", "", &BTreeMap::new());
        let s2 = canonical_snapshot(&[], &[], &[], &m, &f, &caps, Some(&b), false, None, "idle", "", &BTreeMap::new());
        assert_eq!(s1, s2);
        assert!(s1.contains(r#""active_crons":["fj-a-r1","fj-b-r1","x"]"#), "{s1}");
    }

    #[test]
    fn queue_card_without_a_spec_is_never_picked() {
        let q = [card("a"), card("b")];
        let mut m = CardMarkers::default();
        m.specs.insert("b".into(), CardSpec::default());
        let r = tick_m_raw(&q, &m, None, false);
        assert_eq!(r.next_card.as_deref(), Some("b"));
    }

    #[test]
    fn after_not_done_is_skipped() {
        // a is held (still in the queue, so not done); b waits on a.
        let q = [card("a"), card_after("b", "a"), card("c")];
        let r = tick(&q, &[], &[hold("a")], &FlagsData::default(), None, false, None);
        assert_eq!(r.next_card.as_deref(), Some("c"));
    }

    #[test]
    fn typo_or_unknown_after_is_not_done() {
        // #139 MINOR: Python's done() is merged/superseded only, so a typo
        // `after` (no spec, not merged) blocks its card.
        let q = [card_after("b", "gone"), card("c")];
        let r = tick(&q, &[], &[], &FlagsData::default(), None, false, None);
        assert_eq!(r.next_card.as_deref(), Some("c"));
    }

    #[test]
    fn after_merged_by_prefix_or_superseded_is_done() {
        let q = [card_after("b", "factory-90"), card("c")];
        let r = tick_m(&q, &marked(&[], &[], &["factory-90-full-name"]), None, false);
        assert_eq!(r.next_card.as_deref(), Some("b"));
        let mut m = marked(&[], &[], &[]);
        m.specs.insert("a".into(), CardSpec { superseded: true, ..CardSpec::default() });
        let q = [card("a"), card_after("b", "a")];
        assert_eq!(tick_m(&q, &m, None, false).next_card.as_deref(), Some("b"));
    }

    #[test]
    fn non_queue_cards_follow_queue_cards_in_order() {
        let mut m = CardMarkers::default();
        for (c, o) in [("x", 1), ("y", 2), ("q", 9)] {
            m.specs.insert(c.into(), CardSpec { order: o, ..CardSpec::default() });
        }
        assert_eq!(eligible_cards(&[], &m, None), ["x", "y", "q"]);
        assert_eq!(order_by_queue(eligible_cards(&[], &m, None), &[card("q")], &m), ["q", "x", "y"]);
        // empty queue: plain (order, card) order
        assert_eq!(select_next_card(&[], &[], &m, None).as_deref(), Some("x"));
    }

    #[test]
    fn depends_superseded_and_wrappers_make_a_card_ineligible() {
        let mut m = CardMarkers::default();
        m.specs.insert("a".into(), CardSpec { order: 1, depends: vec!["factory-90".into()], superseded: false, ..CardSpec::default() });
        m.specs.insert("b".into(), CardSpec { order: 2, superseded: true, ..CardSpec::default() });
        m.specs.insert("c".into(), CardSpec { order: 3, ..CardSpec::default() });
        m.specs.insert("d".into(), CardSpec { order: 4, ..CardSpec::default() });
        m.wrappers.insert("fj-c-claude-r1.sh".into());
        assert_eq!(eligible_cards(&[], &m, None), ["d"]);
        m.merged.insert("factory-90-hermes-builder-reliability".into());
        assert_eq!(eligible_cards(&[], &m, None), ["a", "d"]);
    }

    #[test]
    fn card_merged_by_prefix_is_not_picked() {
        let q = [card("factory-90-x"), card("c")];
        let r = tick_m(&q, &marked(&[], &[], &["factory-90"]), None, false);
        assert_eq!(r.next_card.as_deref(), Some("c"));
    }

    #[test]
    fn after_56a_held_blocks_56b() {
        // 2026-11-24: 56a auto-held at AUTO_MAX_CAP, 56b listed after it.
        let q = [card("factory-56a"), card_after("factory-56b", "factory-56a")];
        let r = tick(&q, &[], &[hold("factory-56a")], &FlagsData::default(), None, false, None);
        assert_eq!(r.next_card, None);
    }

    fn locks_markers(queue: &[QueueCard], waiting: &[&str]) -> CardMarkers {
        let mut m = with_specs(queue, CardMarkers::default());
        m.waiting_on_locks = waiting.iter().map(|s| s.to_string()).collect();
        m
    }

    #[test]
    fn card_after_one_waiting_on_locks_passes_it() {
        // The intake stall guard: A waits on locks, B is queued after A but does not depend on it.
        let q = [card("factory-a"), card_after("factory-b", "factory-a")];
        let m = locks_markers(&q, &["factory-a"]);
        let ready = order_by_queue(eligible_cards(&[hold("factory-a")], &m, None), &q, &m);
        assert_eq!(ready, ["factory-b"]);
    }

    #[test]
    fn card_depending_on_a_locks_card_still_waits() {
        let q = [card("factory-a"), card_after("factory-b", "factory-a")];
        let mut m = locks_markers(&q, &["factory-a"]);
        m.specs.get_mut("factory-b").unwrap().depends = vec!["factory-a".into()];
        let ready = order_by_queue(eligible_cards(&[hold("factory-a")], &m, None), &q, &m);
        assert!(ready.is_empty());
    }

    #[test]
    fn locks_pass_through_waits_on_the_locks_cards_own_after() {
        // C after B after A; B waits on locks, A is still live: C now waits on A.
        let q = [card("factory-a"), card_after("factory-b", "factory-a"), card_after("factory-c", "factory-b")];
        let m = locks_markers(&q, &["factory-b"]);
        let ready = order_by_queue(eligible_cards(&[hold("factory-b")], &m, None), &q, &m);
        assert_eq!(ready, ["factory-a"]);
        // An ordinary (non-gate) hold on A still blocks B.
        let m = locks_markers(&q, &[]);
        assert!(order_by_queue(eligible_cards(&[hold("factory-a")], &m, None), &q, &m).is_empty());
    }

    fn marked(failed: &[&str], started: &[&str], merged: &[&str]) -> CardMarkers {
        let set = |v: &[&str]| v.iter().map(|s| s.to_string()).collect();
        CardMarkers { failed: set(failed), started: set(started), merged: set(merged), ..CardMarkers::default() }
    }

    fn tick_m(
        queue: &[QueueCard],
        markers: &CardMarkers,
        active: Option<&HashSet<String>>,
        agent: bool,
    ) -> TickResult {
        tick_m_raw(queue, &with_specs(queue, markers.clone()), active, agent)
    }

    fn tick_m_raw(
        queue: &[QueueCard],
        markers: &CardMarkers,
        active: Option<&HashSet<String>>,
        agent: bool,
    ) -> TickResult {
        compute_tick_result(
            queue, &[], &[], markers, &FlagsData::default(), &CostCapsData::default(), active, agent,
            None, None, "", 1, None, false, &BTreeMap::new(),
        )
    }

    #[test]
    fn failed_card_is_skipped() {
        let q = [card("a"), card("b")];
        let r = tick_m(&q, &marked(&["a"], &[], &[]), None, false);
        assert_eq!(r.next_card.as_deref(), Some("b"));
        let r = tick_m(&[card("a")], &marked(&["a"], &[], &[]), None, false);
        assert_eq!(r.next_card, None);
        assert_eq!(r.status, "idle");
    }

    #[test]
    fn failed_marker_changes_the_inputs_hash() {
        let q = [card("a"), card("b")];
        let none = tick_m(&q, &CardMarkers::default(), None, false);
        let failed = tick_m(&q, &marked(&["z"], &[], &[]), None, false);
        assert_ne!(none.inputs_hash, failed.inputs_hash);
    }

    #[test]
    fn sequential_failed_or_unmerged_predecessor_blocks_later_cards() {
        // Live shape: b, c sequential after a; a is failed (still queued, not merged).
        let q = [card("a"), card_after("b", "a"), card_after("c", "b")];
        let r = tick_m(&q, &marked(&["a"], &[], &[]), None, false);
        assert_eq!(r.next_card, None);
        assert_eq!(r.status, "idle");
        // a in flight (round status in jobs/): still unmerged, b and c wait.
        let r = tick_m(&q, &marked(&[], &["a"], &[]), None, false);
        assert_eq!(r.next_card, None);
        // a merged (jobs/a.merged, not yet pruned from queue.json): b is next.
        let r = tick_m(&q, &marked(&[], &[], &["a"]), None, false);
        assert_eq!(r.next_card.as_deref(), Some("b"));
    }

    #[test]
    fn listed_card_after_a_blocked_sequence_is_picked() {
        let q = [card("a"), card_after("b", "a"), card("c")];
        let r = tick_m(&q, &marked(&["a"], &[], &[]), None, false);
        assert_eq!(r.next_card.as_deref(), Some("c"));
    }

    #[test]
    fn in_flight_card_with_own_cron_is_not_picked_and_holds_the_slot() {
        // tick 1560 shape: 53a in flight on its own cron, 56a failed, rest wait.
        let q = [card("factory-53a"), card("factory-56a"), card_after("factory-66", "factory-65"), card("factory-65")];
        let busy = crons(&["fj-factory-53a-claude-r1"]);
        let mut m = marked(&["factory-56a"], &[], &[]);
        m.failed.insert("factory-65".into());
        let r = tick_m(&q, &m, Some(&busy), false);
        assert_eq!(r.next_card, None);
        assert_eq!(r.status, "idle");
        assert_eq!((r.slots_used, r.slots_free), (1, 0));
    }

    #[test]
    fn started_jobs_marker_is_not_picked() {
        let q = [card("a"), card("b")];
        let r = tick_m(&q, &marked(&[], &["a"], &[]), None, false);
        assert_eq!(r.next_card.as_deref(), Some("b"));
    }

    #[test]
    fn agent_running_holds_the_slot_and_never_starts() {
        let r = tick_m(&[card("a"), card("b")], &CardMarkers::default(), None, true);
        assert_eq!((r.slots_used, r.slots_free), (1, 0));
        assert_eq!(r.status, "running");
        assert_ne!(r.status, "started");
    }

    #[test]
    fn other_fj_cron_holds_the_slot_and_never_starts() {
        let busy = crons(&["fj-x-r1"]);
        let r = tick_m(&[card("a")], &CardMarkers::default(), Some(&busy), false);
        assert_eq!((r.slots_used, r.slots_free), (1, 0));
        assert_eq!(r.next_card.as_deref(), Some("a"));
        assert_eq!(r.status, "running");
    }

    fn caps(per_card: Option<f64>, per_day: Option<f64>) -> CostCapsData {
        CostCapsData {
            caps: Some(CapsSection {
                per_card: per_card.map(|usd| PerCardCap { max_paid_usd: usd, max_wall_minutes: 45 }),
                per_day: per_day.map(|usd| PerDayCap { max_paid_usd: usd }),
            }),
            ..CostCapsData::default()
        }
    }

    fn gated(caps: &CostCapsData, engine: Option<&str>) -> TickResult {
        gated_with(&FlagsData::default(), caps, engine, false)
    }

    fn gated_with(
        flags: &FlagsData,
        caps: &CostCapsData,
        engine: Option<&str>,
        select_only: bool,
    ) -> TickResult {
        compute_tick_result(
            &[card("a")], &[], &[], &with_specs(&[card("a")], CardMarkers::default()), flags, caps, None, false, None, None, "", 1, engine, select_only, &BTreeMap::new(),
        )
    }

    fn rust_flags() -> FlagsData {
        FlagsData { controller: Some("rust".into()), ..FlagsData::default() }
    }

    #[test]
    fn zero_caps_block_a_paid_engine() {
        let r = gated(&caps(Some(0.0), Some(0.0)), Some("agy"));
        assert_eq!(r.status, "budget");
        assert_eq!(r.next_card.as_deref(), Some("a"));
        assert_eq!(r.slots_free, 1);
        assert!(r.reason.contains("budget"), "{}", r.reason);
        assert!(r.reason.contains("per_card max_paid_usd=0"), "{}", r.reason);
        assert!(r.reason.contains("per_day max_paid_usd=0"), "{}", r.reason);
        assert!(r.reason.contains("agy"), "{}", r.reason);
    }

    #[test]
    fn local_engines_start_at_zero_caps_and_without_caps() {
        for engine in LOCAL_ROUTES.iter().copied().chain(["claude"]) {
            assert_eq!(gated(&caps(Some(0.0), Some(0.0)), Some(engine)).status, "started");
            assert_eq!(gated(&CostCapsData::default(), Some(engine)).status, "started");
        }
    }

    #[test]
    fn each_cap_blocks_on_its_own() {
        let r = gated(&caps(Some(0.0), Some(5.0)), Some("agy"));
        assert_eq!(r.status, "budget");
        assert!(r.reason.contains("per_card") && !r.reason.contains("per_day"), "{}", r.reason);
        let r = gated(&caps(Some(5.0), Some(0.0)), Some("agy"));
        assert_eq!(r.status, "budget");
        assert!(r.reason.contains("per_day") && !r.reason.contains("per_card"), "{}", r.reason);
    }

    #[test]
    fn caps_above_zero_allow_a_paid_engine() {
        assert_eq!(gated(&caps(Some(5.0), Some(5.0)), Some("agy")).status, "started");
    }

    #[test]
    fn top_level_per_card_is_read() {
        let mut c = caps(None, Some(5.0));
        c.per_card = Some(PerCardCap { max_paid_usd: 5.0, max_wall_minutes: 45 });
        assert_eq!(gated(&c, Some("agy")).status, "started");
    }

    #[test]
    fn missing_caps_block_and_say_so() {
        let r = gated(&CostCapsData::default(), Some("agy"));
        assert_eq!(r.status, "budget");
        assert!(r.reason.contains("per_card cap missing"), "{}", r.reason);
        assert!(r.reason.contains("per_day cap missing"), "{}", r.reason);
        assert_eq!(gated(&caps(Some(5.0), None), Some("agy")).status, "budget");
        assert_eq!(gated(&caps(None, Some(5.0)), Some("agy")).status, "budget");
    }

    #[test]
    fn negative_and_nan_caps_block() {
        assert_eq!(gated(&caps(Some(-1.0), Some(5.0)), Some("agy")).status, "budget");
        assert_eq!(gated(&caps(Some(f64::NAN), Some(5.0)), Some("agy")).status, "budget");
    }

    #[test]
    fn unknown_engines_count_as_paid() {
        for engine in ["antigravity", "grok", "cloud", "none", ""] {
            assert_eq!(gated(&caps(Some(0.0), Some(0.0)), Some(engine)).status, "budget");
        }
    }

    #[test]
    fn task_engine_line_drives_the_budget_gate() {
        // Build the spec from task-file text so parse and gate are tested together.
        for text in [
            "Engine: hermes (fallback: agy).",
            "Engine: hermes (fallback: claude).",
            "Engine: hermes.",
        ] {
            let engine = parse_engine_line(text);
            let mut markers = CardMarkers::default();
            markers.specs.insert("a".to_string(), CardSpec { order: 1, engine, ..CardSpec::default() });
            let r = compute_tick_result(
                &[card("a")], &[], &[], &markers, &rust_flags(), &caps(Some(0.0), Some(0.0)),
                None, false, None, None, "", 1, None, false, &BTreeMap::new(),
            );
            assert_eq!(r.status, "started", "{text}: {}", r.reason);
        }
        // An unknown primary still fails closed.
        let engine = parse_engine_line("Engine: grok.");
        let mut markers = CardMarkers::default();
        markers.specs.insert("a".to_string(), CardSpec { order: 1, engine, ..CardSpec::default() });
        let r = compute_tick_result(
            &[card("a")], &[], &[], &markers, &rust_flags(), &caps(Some(0.0), Some(0.0)),
            None, false, None, None, "", 1, None, false, &BTreeMap::new(),
        );
        assert_eq!(r.status, "budget");
    }

    #[test]
    fn missing_engine_line_still_fails_closed() {
        let markers = with_specs(&[card("a")], CardMarkers::default());
        let r = compute_tick_result(
            &[card("a")], &[], &[], &markers, &rust_flags(), &caps(Some(0.0), Some(0.0)),
            None, false, None, None, "", 1, None, false, &BTreeMap::new(),
        );
        assert_eq!(r.status, "budget");
        assert!(r.reason.contains("no engine"), "{}", r.reason);
    }

    #[test]
    fn rust_mode_blocks_a_missing_engine() {
        let c = caps(Some(5.0), Some(5.0));
        let r = gated_with(&rust_flags(), &c, None, false);
        assert_eq!(r.status, "budget");
        assert!(r.reason.contains("no engine"), "{}", r.reason);
    }

    #[test]
    fn select_only_leaves_a_missing_engine_for_the_second_call() {
        let c = caps(Some(0.0), Some(0.0));
        assert_eq!(gated_with(&rust_flags(), &c, None, true).status, "started");
        // An engine is still gated, so the flag cannot wave a paid start through.
        assert_eq!(gated_with(&rust_flags(), &c, Some("agy"), true).status, "budget");
    }

    #[test]
    fn other_modes_do_not_gate_a_missing_engine() {
        assert_eq!(gated(&caps(Some(0.0), Some(0.0)), None).status, "started");
    }

    #[test]
    fn busy_slot_stays_running_for_a_paid_engine() {
        let busy = crons(&["fj-x-r1"]);
        let r = compute_tick_result(
            &[card("a")], &[], &[], &with_specs(&[card("a")], CardMarkers::default()), &FlagsData::default(), &caps(Some(0.0), Some(0.0)),
            Some(&busy), false, None, None, "", 1, Some("agy"), false, &BTreeMap::new(),
        );
        assert_eq!(r.status, "running");
    }

    #[test]
    fn budget_status_changes_the_inputs_hash() {
        let c = caps(Some(0.0), Some(0.0));
        assert_ne!(gated(&c, Some("agy")).inputs_hash, gated(&c, Some("hermes")).inputs_hash);
    }
}
