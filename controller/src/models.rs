//! Data models for the controller.

use serde::{Deserialize, Serialize};

/// Represents a single card from queue.json (real format: `card` key; legacy: `id`).
///
/// Real queue.json entries look like:
///   {"card":"factory-a","after":"factory-b","order":"listed","rebase_to":"main","source":"file.yaml","ts":"..."}
/// Legacy entries used `id` instead of `card` and had a `state` field.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct QueueCard {
    /// Card name — accepts both `card` (real format) and `id` (legacy alias).
    #[serde(alias = "id")]
    pub card: String,
    /// Optional `after` card name (real format).
    #[serde(default)]
    pub after: Option<String>,
    /// Optional order value: "listed" (default) or "sequential".
    #[serde(default)]
    pub order: Option<String>,
    /// Optional rebase_to target.
    #[serde(default)]
    pub rebase_to: Option<String>,
    /// Optional source file reference.
    #[serde(default)]
    pub source: Option<String>,
    /// Optional timestamp string.
    #[serde(default)]
    pub ts: Option<String>,
    /// Legacy `state` field (absent in the real format).  When non-empty, only
    /// `"ready"` cards are eligible (see `slot_math::select_next_card`).
    #[serde(default)]
    pub state: String,
    #[serde(default)]
    pub round_num: Option<u32>,
    #[serde(default)]
    pub engine: Option<String>,
}

impl QueueCard {
    /// Create a minimal QueueCard with just the card name (real format).
    pub fn named(name: &str) -> Self {
        QueueCard {
            card: name.into(),
            after: None,
            order: None,
            rebase_to: None,
            source: None,
            ts: None,
            state: String::new(),
            round_num: None,
            engine: None,
        }
    }
}

/// Everything the dispatcher's eligibility test reads besides `.hold`
/// (factory-95, factory-96).  All sets hold card names.
#[derive(Debug, Clone, Default)]
pub struct CardMarkers {
    /// The dispatcher's cards: `tasks/factory-*.md` (`Order`, `Depends`,
    /// `# SUPERSEDED`).  Only these can be picked (factory-96).
    pub specs: std::collections::BTreeMap<String, crate::eligibility::CardSpec>,
    /// `tasks/<card>.failed`: never eligible (`is_card_eligible`).
    pub failed: std::collections::BTreeSet<String>,
    /// `jobs/<card>.r<N>.status`, `.started`, `.state`: a round already ran or
    /// is running, so the card is not `queued` (`derive_card_state`).
    pub started: std::collections::BTreeSet<String>,
    /// The merged set (`get_merged_cards_from_git`): `card/` and named
    /// `direct/` merges on main, `jobs/<card>.merged`, `tasks/<card>.done`.
    /// Matched with `is_dep_merged` (prefix / full-name pairs).
    pub merged: std::collections::BTreeSet<String>,
    /// `scripts/fj-*-r1.sh` wrappers: a leftover `fj-<card>-*-r1.sh` means
    /// the card was already started (`is_card_eligible`).
    pub wrappers: std::collections::BTreeSet<String>,
    /// Cards waiting on intake locks: a one-line `tasks/<card>.hold` written by
    /// the intake plan gate plus an open `tasks/<card>.locks-needed.md`
    /// (`factory/s0/intake_locks.py::waiting_on_locks`).  A queue card whose
    /// `after` is one of these may pass it unless its `Depends` names it.
    pub waiting_on_locks: std::collections::BTreeSet<String>,
}

/// Parsed queue.json content.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct QueueData {
    #[serde(default)]
    pub cards: Vec<QueueCard>,
}

/// Parsed waiting.json content: the waiting card names.
///
/// Accepts the real map form `{"<card>":{"after":"...","after_state":"..."}, ...}`
/// and, as a tolerated fallback, the legacy `{"cards":[{"id":"..."}, ...]}`
/// form (chosen when a top-level `cards` array is present).  Malformed
/// individual entries are skipped; a non-object top level is empty.
#[derive(Debug, Clone, Default, Serialize)]
pub struct WaitingData {
    pub cards: Vec<QueueCard>,
}

impl<'de> Deserialize<'de> for WaitingData {
    fn deserialize<D>(deserializer: D) -> Result<Self, D::Error>
    where
        D: serde::Deserializer<'de>,
    {
        use serde_json::Value;
        let cards = match Value::deserialize(deserializer)? {
            Value::Object(map) => match map.get("cards") {
                Some(Value::Array(items)) => items
                    .iter()
                    .filter_map(|item| serde_json::from_value::<QueueCard>(item.clone()).ok())
                    .collect(),
                _ => map
                    .iter()
                    .filter(|(_, v)| serde_json::from_value::<WaitingEntry>((*v).clone()).is_ok())
                    .map(|(name, _)| QueueCard::named(name))
                    .collect(),
            },
            _ => Vec::new(),
        };
        Ok(WaitingData { cards })
    }
}

/// A single entry in the real waiting.json map form.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct WaitingEntry {
    #[serde(default)]
    pub after: Option<String>,
    #[serde(default)]
    pub after_state: Option<String>,
}

/// Parsed factory-flags.yaml content (subset of interest).
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct FlagsData {
    #[serde(default)]
    pub controller: Option<String>,
    #[serde(default)]
    pub kanban_orchestrator: Option<String>,
    #[serde(default)]
    pub auto_stall_recovery: Option<String>,
    #[serde(default)]
    pub card_sizing_review: Option<String>,
    /// S8 cloud_cell flag: `"on"` and `"approved"` are the same state, burst
    /// budget authorized.  The burst stub still refuses.
    #[serde(default)]
    pub cloud_cell: Option<String>,
    /// Kill switch flag; `CostCapsData::kill_switch` is its mirror.
    #[serde(default)]
    pub kill_switch: Option<String>,
}

impl Default for FlagsData {
    fn default() -> Self {
        Self {
            controller: None,
            kanban_orchestrator: None,
            auto_stall_recovery: None,
            card_sizing_review: None,
            cloud_cell: None,
            kill_switch: None,
        }
    }
}

/// Parsed cost-caps.yaml content (subset of interest).
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CostCapsData {
    #[serde(default)]
    pub caps: Option<CapsSection>,
    #[serde(default)]
    pub per_card: Option<PerCardCap>,
    /// Kill switch mirror; `on` here or in the flags file means kill.
    #[serde(default)]
    pub kill_switch: Option<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CapsSection {
    #[serde(default)]
    pub per_card: Option<PerCardCap>,
    #[serde(default)]
    pub per_day: Option<PerDayCap>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct PerCardCap {
    #[serde(default = "default_max_paid")]
    pub max_paid_usd: f64,
    #[serde(default = "default_max_minutes")]
    pub max_wall_minutes: u32,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct PerDayCap {
    #[serde(default = "default_max_paid")]
    pub max_paid_usd: f64,
}

fn default_max_paid() -> f64 {
    0.0
}

fn default_max_minutes() -> u32 {
    45
}

impl Default for CostCapsData {
    fn default() -> Self {
        Self {
            caps: None,
            per_card: None,
            kill_switch: None,
        }
    }
}

/// A single .hold file from tasks/*.hold.
///
/// `card_id` always comes from the file name (`<card_id>.hold`), which is what
/// the dispatcher checks; JSON content only supplies `reason`/`round_num`.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct HoldFile {
    #[serde(default)]
    pub card_id: String,
    #[serde(default)]
    pub reason: String,
    #[serde(default)]
    pub round_num: Option<u32>,
}

/// The result of a single tick's slot accounting.
/// Matches the 42b schema from docs/cell-controller.md.
#[derive(Debug, Clone, Serialize)]
pub struct TickResult {
    pub tick_id: u64,
    pub slots_total: u32,
    pub slots_used: u32,
    pub slots_free: i32,
    pub next_card: Option<String>,
    pub status: String,
    pub reason: String,
    /// SHA-256 hex of the Rust-side canonical input snapshot
    /// (see `slot_math::canonical_snapshot`).
    pub inputs_hash: String,
    /// Always "rust": marks rows written by this binary, since the Python
    /// hook appends to the same shadow.jsonl.
    pub writer: String,
    /// Circuit-breaker state mirror: engine name → state string.
    /// Always emitted (empty map when no engine_health.json).
    pub breaker_states: std::collections::BTreeMap<String, String>,
    /// Burst decision for observability (stub always refuses).
    pub burst_status: String,
}
