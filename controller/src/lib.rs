//! factory-cell-controller: read-only slot accounting core (S7).
//!
//! Parses queue.json, waiting.json, tasks/*.hold, factory-flags.yaml,
//! cost-caps.yaml, and engine_health.json — missing or empty files are treated
//! as "clean" (no-op).
//! Computes per-tick slot math (slots_free = slots_total - slots_used),
//! selects the next card exactly as the Python dispatcher would (card specs,
//! `Depends`, the merged set, markers and inbox order; factory-96), and
//! appends a shadow.jsonl record — when the
//! controller mode is `rust-shadow` or `rust` (the Rust binary writes in
//! both modes; the Python hook writes only in `rust-shadow`).

mod eligibility;
mod models;
mod parser;
mod slot_math;
mod shadow_writer;
mod modes;
mod sha256;
mod burst;

pub use eligibility::*;
pub use models::*;
pub use parser::*;
pub use slot_math::*;
pub use shadow_writer::*;
pub use modes::*;
pub use sha256::sha256_hex;
pub use burst::{evaluate_burst_plan, burst_decision_to_status, BurstDecision, BurstPlan};
