//! BurstPlan / BurstDecision stub.
//!
//! This stub always returns ``refuse`` (no-op).  The guards below report why
//! a burst could not run: ``cloud_cell`` not ``on``/``approved``, a kill switch
//! not ``off``, or a ``max_paid_usd`` cap not above $0.  Real burst logic is
//! deferred to S8/46e (factory-46e) and requires the maintainer's budget approval.
//!
//! S8 must also honour what this stub does not read: ``state/KILL`` (or
//! ``FACTORY_KILL_FILE``), and an unreadable flags or caps file counting as
//! killed, both as in ``factory/s0/killswitch.py``.

use crate::models::{CostCapsData, FlagsData};
use crate::slot_math::{paid_cap_refusals, paid_caps};

/// Possible burst decisions.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum BurstDecision {
    /// Burst is refused because a guard condition is not met.
    Refuse { reason: String },
    /// Burst is approved (stub never reaches this in production).
    Approved,
}

/// A burst plan extracted from flags and caps.
///
/// The stub always refuses, but the struct captures the inputs so that
/// when real burst logic is implemented (S8/46e) the same data is
/// available for the decision.
#[derive(Debug, Clone)]
pub struct BurstPlan {
    pub cloud_cell: Option<String>,
    pub flags_kill_switch: Option<String>,
    pub caps_kill_switch: Option<String>,
    pub per_card_max_paid_usd: Option<f64>,
    pub per_day_max_paid_usd: Option<f64>,
}

/// Lower-cased, trimmed flag value; a missing flag is ``off``.
fn normalized(value: Option<&str>) -> String {
    value.unwrap_or("off").trim().to_lowercase()
}

/// Evaluate the burst guard conditions and return a decision.
///
/// This stub **always** returns ``Refuse`` because real burst logic is
/// deferred to S8/46e (factory-46e) and requires the maintainer's budget approval.
/// The guards are still evaluated for observability and to ensure that
/// when real logic is added, the same checks will apply.
///
/// Guards (all must pass for ``Approved``):
/// 1. ``cloud_cell`` flag is ``on`` or ``approved`` (case-insensitive).
/// 2. ``kill_switch`` is ``off`` in both the flags and the caps file.
/// 3. ``max_paid_usd > 0`` in both ``per_card`` and ``per_day`` caps.
///
/// Returns ``Refuse`` with a human-readable reason when any guard fails.
pub fn evaluate_burst_plan(
    flags: &FlagsData,
    caps: &CostCapsData,
) -> BurstDecision {
    // Build the plan for observability.
    let plan = build_burst_plan(flags, caps);

    // Guard 1: cloud_cell must be on/approved.
    let cloud_cell = normalized(plan.cloud_cell.as_deref());
    if cloud_cell != "on" && cloud_cell != "approved" {
        return BurstDecision::Refuse {
            reason: format!("cloud_cell={cloud_cell} (not approved)"),
        };
    }

    // Guard 2: kill_switch must be off in both files.
    for (source, value) in [
        ("flags", plan.flags_kill_switch.as_deref()),
        ("caps", plan.caps_kill_switch.as_deref()),
    ] {
        let kill_switch = normalized(value);
        if kill_switch != "off" {
            return BurstDecision::Refuse {
                reason: format!("kill_switch={kill_switch} ({source})"),
            };
        }
    }

    // Guard 3: both per_card and per_day max_paid_usd must be > 0.
    let refusals = paid_cap_refusals(plan.per_card_max_paid_usd, plan.per_day_max_paid_usd);
    if !refusals.is_empty() {
        return BurstDecision::Refuse {
            reason: format!("max_paid_usd: {} (must be > 0)", refusals.join(", ")),
        };
    }

    // Stub: always refuse until S8/46e is implemented.
    BurstDecision::Refuse {
        reason: "stub: burst not implemented (S8/46e)".to_string(),
    }
}

/// Extract a ``BurstPlan`` from the current flags and caps.
fn build_burst_plan(flags: &FlagsData, caps: &CostCapsData) -> BurstPlan {
    let (per_card_max_paid_usd, per_day_max_paid_usd) = paid_caps(caps);

    BurstPlan {
        cloud_cell: flags.cloud_cell.clone(),
        flags_kill_switch: flags.kill_switch.clone(),
        caps_kill_switch: caps.kill_switch.clone(),
        per_card_max_paid_usd,
        per_day_max_paid_usd,
    }
}

/// Convert a ``BurstDecision`` into a string suitable for ``burst_status``
/// in the tick JSON.
pub fn burst_decision_to_status(decision: &BurstDecision) -> String {
    match decision {
        BurstDecision::Refuse { reason } => format!("refuse: {reason}"),
        BurstDecision::Approved => "approved".to_string(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::models::{CapsSection, PerCardCap, PerDayCap};

    const STUB: &str = "refuse: stub: burst not implemented (S8/46e)";

    fn flags(cloud_cell: Option<&str>, kill_switch: Option<&str>) -> FlagsData {
        FlagsData {
            cloud_cell: cloud_cell.map(|s| s.to_string()),
            kill_switch: kill_switch.map(|s| s.to_string()),
            ..FlagsData::default()
        }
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

    fn status(f: &FlagsData, c: &CostCapsData) -> String {
        burst_decision_to_status(&evaluate_burst_plan(f, c))
    }

    #[test]
    fn cloud_cell_not_approved_refuses() {
        for val in ["off", "shadow", ""] {
            assert_eq!(
                status(&flags(Some(val), None), &caps(Some(5.0), Some(5.0))),
                format!("refuse: cloud_cell={val} (not approved)"),
            );
        }
    }

    #[test]
    fn missing_cloud_cell_defaults_to_off() {
        assert_eq!(
            status(&flags(None, None), &caps(Some(5.0), Some(5.0))),
            "refuse: cloud_cell=off (not approved)",
        );
    }

    #[test]
    fn cloud_cell_on_and_approved_are_the_same_state() {
        for val in ["on", "approved", "ON", "Approved"] {
            assert_eq!(status(&flags(Some(val), None), &caps(Some(5.0), Some(5.0))), STUB);
        }
    }

    #[test]
    fn kill_switch_in_flags_refuses() {
        assert_eq!(
            status(&flags(Some("on"), Some("on")), &caps(Some(5.0), Some(5.0))),
            "refuse: kill_switch=on (flags)",
        );
    }

    #[test]
    fn kill_switch_in_caps_refuses() {
        let mut c = caps(Some(5.0), Some(5.0));
        c.kill_switch = Some("on".into());
        assert_eq!(status(&flags(Some("on"), Some("off")), &c), "refuse: kill_switch=on (caps)");
    }

    #[test]
    fn kill_switch_typo_refuses() {
        assert_eq!(
            status(&flags(Some("on"), Some("ofg")), &caps(Some(5.0), Some(5.0))),
            "refuse: kill_switch=ofg (flags)",
        );
    }

    #[test]
    fn zero_caps_refuses() {
        assert_eq!(
            status(&flags(Some("on"), Some("off")), &caps(Some(0.0), Some(0.0))),
            "refuse: max_paid_usd: per_card max_paid_usd=0, per_day max_paid_usd=0 (must be > 0)",
        );
    }

    #[test]
    fn negative_caps_refuses() {
        assert_eq!(
            status(&flags(Some("on"), Some("off")), &caps(Some(-1.0), Some(5.0))),
            "refuse: max_paid_usd: per_card max_paid_usd=-1 (must be > 0)",
        );
    }

    #[test]
    fn missing_caps_report_missing() {
        assert_eq!(
            status(&flags(Some("on"), Some("off")), &CostCapsData::default()),
            "refuse: max_paid_usd: per_card cap missing, per_day cap missing (must be > 0)",
        );
    }

    #[test]
    fn only_per_card_above_zero_refuses() {
        assert_eq!(
            status(&flags(Some("on"), Some("off")), &caps(Some(5.0), None)),
            "refuse: max_paid_usd: per_day cap missing (must be > 0)",
        );
    }

    #[test]
    fn only_per_day_above_zero_refuses() {
        assert_eq!(
            status(&flags(Some("on"), Some("off")), &caps(None, Some(5.0))),
            "refuse: max_paid_usd: per_card cap missing (must be > 0)",
        );
    }

    #[test]
    fn all_guards_pass_but_stub_refuses() {
        assert_eq!(status(&flags(Some("on"), Some("off")), &caps(Some(5.0), Some(5.0))), STUB);
    }

    #[test]
    fn missing_kill_switch_defaults_to_off() {
        assert_eq!(status(&flags(Some("on"), None), &caps(Some(5.0), Some(5.0))), STUB);
    }

    #[test]
    fn burst_decision_to_status_refuse() {
        let d = BurstDecision::Refuse { reason: "test reason".into() };
        assert_eq!(burst_decision_to_status(&d), "refuse: test reason");
    }

    #[test]
    fn burst_decision_to_status_approved() {
        let d = BurstDecision::Approved;
        assert_eq!(burst_decision_to_status(&d), "approved");
    }

    #[test]
    fn burst_plan_struct_captures_inputs() {
        let f = flags(Some("on"), Some("on"));
        let mut c = caps(Some(5.0), None);
        c.kill_switch = Some("off".into());
        let plan = build_burst_plan(&f, &c);
        assert_eq!(plan.cloud_cell, Some("on".to_string()));
        assert_eq!(plan.flags_kill_switch, Some("on".to_string()));
        assert_eq!(plan.caps_kill_switch, Some("off".to_string()));
        assert_eq!(plan.per_card_max_paid_usd, Some(5.0));
        assert_eq!(plan.per_day_max_paid_usd, None);
    }
}
