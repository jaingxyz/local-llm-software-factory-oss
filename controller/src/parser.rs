//! Read-only parsers for queue.json, waiting.json, tasks/*.hold, flags, caps,
//! and engine_health.json.
//!
//! Missing or empty files are treated as "clean" (no-op).

use std::collections::{BTreeMap, BTreeSet};
use std::fs;
use std::path::{Path, PathBuf};

use crate::models::{CostCapsData, FlagsData, HoldFile, QueueCard, QueueData, WaitingData};

/// Default paths (relative to repo root).
pub const DEFAULT_QUEUE_PATH: &str = "state/queue.json";
pub const DEFAULT_WAITING_PATH: &str = "state/waiting.json";
pub const DEFAULT_TASKS_DIR: &str = "state/tasks";
pub const DEFAULT_FLAGS_PATH: &str = "config/factory-flags.yaml";
pub const DEFAULT_CAPS_PATH: &str = "config/cost-caps.yaml";
pub const DEFAULT_ENGINE_HEALTH_PATH: &str = "state/engine_health.json";
pub const DEFAULT_SHADOW_PATH: &str = "state/controller/shadow.jsonl";

/// Parse queue.json. Returns empty Vec on missing/empty/invalid.
///
/// Accepts the real format: {"cards":[{"card":"name","after":"...","order":"listed",...},...]}
/// and the legacy format: {"cards":[{"id":"name","state":"ready"},...]}.
pub fn parse_queue(path: &Path) -> Vec<QueueCard> {
    match fs::read_to_string(path) {
        Ok(content) if content.trim().is_empty() => Vec::new(),
        Ok(content) => match serde_json::from_str::<QueueData>(&content) {
            Ok(q) => q.cards,
            Err(e) => {
                eprintln!("warning: cannot parse {}: {e}, treating as empty", path.display());
                Vec::new()
            }
        },
        Err(_) => Vec::new(),
    }
}

/// Parse waiting.json. Returns a Vec of card names that are waiting.
///
/// Accepts the real format: {"<card>":{"after":"...","after_state":"..."},...}
/// and the legacy format: {"cards":[{"id":"name","state":"waiting"},...]}.
pub fn parse_waiting(path: &Path) -> Vec<QueueCard> {
    match fs::read_to_string(path) {
        Ok(content) if content.trim().is_empty() => Vec::new(),
        Ok(content) => match serde_json::from_str::<WaitingData>(&content) {
            Ok(w) => w.cards,
            Err(e) => {
                eprintln!("warning: cannot parse {}: {e}, treating as empty", path.display());
                Vec::new()
            }
        },
        Err(_) => Vec::new(),
    }
}

/// Parse all tasks/*.hold files. Returns empty Vec on missing/empty/invalid.
pub fn parse_hold_files(tasks_dir: &Path) -> Vec<HoldFile> {
    let mut holds: Vec<HoldFile> = Vec::new();

    let entries = match fs::read_dir(tasks_dir) {
        Ok(e) => e,
        Err(_) => return holds,
    };

    for entry in entries.filter_map(|e| e.ok()) {
        let file_name = entry.file_name();
        let file_name_str = file_name.to_string_lossy();

        // Match files like "card-id.hold" (not "card-id.hold.bak")
        if file_name_str.ends_with(".hold") {
            // Strip exactly ".hold" (5 chars) from the file name to get the card ID.
            let card_id = file_name_str[..file_name_str.len() - 5].to_string();
            // The dispatcher holds a card on the marker's existence alone
            // (cards.py:232), so an empty/unreadable .hold still counts.
            let content = fs::read_to_string(entry.path()).unwrap_or_default();
            if content.trim().is_empty() {
                holds.push(HoldFile { card_id, reason: String::new(), round_num: None });
                continue;
            }

            // Try to parse as JSON first, then fall back to simple parsing.
            // The file name is authoritative for the card ID either way.
            let hold: HoldFile = match serde_json::from_str::<HoldFile>(&content) {
                Ok(h) => HoldFile { card_id, ..h },
                Err(_) => {
                    // Simple format: "reason: some text\nround: 1"
                    let mut reason = String::new();
                    let mut round_num: Option<u32> = None;
                    for line in content.lines() {
                        let line = line.trim();
                        if line.is_empty() {
                            continue;
                        }
                        if let Some(rest) = strip_prefix_nocase(line, "reason:") {
                            reason = rest.trim().to_string();
                        } else if let Some(rest) = strip_prefix_nocase(line, "round:") {
                            if let Ok(r) = rest.trim().parse::<u32>() {
                                round_num = Some(r);
                            }
                        } else if reason.is_empty() {
                            reason = line.to_string();
                        }
                    }
                    HoldFile {
                        card_id,
                        reason,
                        round_num,
                    }
                }
            };
            holds.push(hold);
        }
    }

    holds
}

/// File names in `dir` (empty on a missing/unreadable dir).
fn file_names(dir: &Path) -> Vec<String> {
    match fs::read_dir(dir) {
        Ok(entries) => entries
            .filter_map(|e| e.ok())
            .map(|e| e.file_name().to_string_lossy().into_owned())
            .collect(),
        Err(_) => Vec::new(),
    }
}

/// Card names with a `tasks/<card>.failed` marker.  The dispatcher skips a
/// card on the marker's existence alone (`is_card_eligible`); stale markers
/// are removed by the Python tick before that check.
pub fn parse_failed_markers(tasks_dir: &Path) -> BTreeSet<String> {
    file_names(tasks_dir)
        .into_iter()
        .filter_map(|n| n.strip_suffix(".failed").filter(|c| !c.is_empty()).map(str::to_string))
        .collect()
}

/// The hold line the intake plan gate writes (`intake_locks.HOLD_PREFIX`).
pub const INTAKE_GATE_HOLD_PREFIX: &str = "intake plan gate: needs-locks";

/// Cards waiting on intake locks (`intake_locks.waiting_on_locks`): the
/// `.hold` is exactly one non-blank line starting with the gate's prefix (never
/// an inbox or human hold) and `<card>.locks-needed.md` exists.
pub fn parse_waiting_on_locks(tasks_dir: &Path) -> BTreeSet<String> {
    file_names(tasks_dir)
        .into_iter()
        .filter_map(|n| n.strip_suffix(".hold").filter(|c| !c.is_empty()).map(str::to_string))
        .filter(|c| {
            let text = fs::read_to_string(tasks_dir.join(format!("{c}.hold"))).unwrap_or_default();
            let lines: Vec<&str> = text.lines().filter(|l| !l.trim().is_empty()).collect();
            lines.len() == 1
                && lines[0].trim().starts_with(INTAKE_GATE_HOLD_PREFIX)
                && tasks_dir.join(format!("{c}.locks-needed.md")).is_file()
        })
        .collect()
}

/// Read `jobs/` markers into `(started, merged)` card sets.
///
/// started: `<card>.r<N>.status` (any round status means the card is no
/// longer `queued` in `derive_card_state`), `<card>.started`, `<card>.state`
/// ("never start twice" in `is_card_eligible`).  merged: `<card>.merged`.
/// A missing `jobs_dir` gives two empty sets.
pub fn parse_job_markers(jobs_dir: &Path) -> (BTreeSet<String>, BTreeSet<String>) {
    let mut started = BTreeSet::new();
    let mut merged = BTreeSet::new();
    for name in file_names(jobs_dir) {
        if let Some(card) = name.strip_suffix(".merged") {
            if !card.is_empty() {
                merged.insert(card.to_string());
            }
        } else if let Some(card) = name.strip_suffix(".started").or_else(|| name.strip_suffix(".state")) {
            if !card.is_empty() {
                started.insert(card.to_string());
            }
        } else if let Some(stem) = name.strip_suffix(".status") {
            // <card>.r<N>.status
            if let Some((card, round)) = stem.rsplit_once(".r") {
                if !card.is_empty() && !round.is_empty() && round.bytes().all(|b| b.is_ascii_digit()) {
                    started.insert(card.to_string());
                }
            }
        }
    }
    (started, merged)
}

/// Strip a case-insensitive prefix from a string, returning the remainder.
fn strip_prefix_nocase<'a>(s: &'a str, prefix: &'a str) -> Option<&'a str> {
    if s.len() < prefix.len() {
        return None;
    }
    if s[..prefix.len()].eq_ignore_ascii_case(prefix) {
        Some(&s[prefix.len()..])
    } else {
        None
    }
}

/// Parse factory-flags.yaml. Returns default (empty) on missing/empty/invalid.
pub fn parse_flags(path: &Path) -> FlagsData {
    match fs::read_to_string(path) {
        Ok(content) if content.trim().is_empty() => FlagsData::default(),
        Ok(content) => match serde_yaml::from_str::<FlagsData>(&content) {
            Ok(f) => f,
            Err(_) => FlagsData::default(),
        },
        Err(_) => FlagsData::default(),
    }
}

/// Parse cost-caps.yaml. Returns default (empty) on missing/empty/invalid.
pub fn parse_caps(path: &Path) -> CostCapsData {
    match fs::read_to_string(path) {
        Ok(content) if content.trim().is_empty() => CostCapsData::default(),
        Ok(content) => match serde_yaml::from_str::<CostCapsData>(&content) {
            Ok(c) => c,
            Err(_) => CostCapsData::default(),
        },
        Err(_) => CostCapsData::default(),
    }
}

/// Parse engine_health.json into engine -> breaker state. Returns an empty map
/// on missing/empty/invalid.
///
/// Reads the store format `{"<engine>":{"state":"open",...},...}`.  A record
/// with no `state` is `closed`, as in `Breaker.get_state`; a record that is not
/// an object, or whose `state` is not a string, is skipped with a warning.
pub fn parse_engine_health(path: &Path) -> BTreeMap<String, String> {
    let mut states = BTreeMap::new();
    let records = match fs::read_to_string(path) {
        Ok(content) if content.trim().is_empty() => return states,
        Ok(content) => match serde_json::from_str::<serde_json::Map<String, serde_json::Value>>(&content) {
            Ok(r) => r,
            Err(e) => {
                eprintln!("warning: cannot parse {}: {e}, treating as empty", path.display());
                return states;
            }
        },
        Err(_) => return states,
    };
    for (engine, record) in records {
        let state = match record.as_object().map(|r| r.get("state")) {
            Some(None) => "closed",
            Some(Some(s)) if s.is_string() => s.as_str().unwrap_or_default(),
            _ => {
                eprintln!("warning: {}: bad record for {engine}, skipping", path.display());
                continue;
            }
        };
        states.insert(engine, state.to_string());
    }
    states
}

/// Read the current tick counter from an existing shadow.jsonl file.
/// Returns 0 if the file doesn't exist.
pub fn read_tick_counter(shadow_path: &Path) -> u64 {
    match fs::read_to_string(shadow_path) {
        Ok(content) => content.lines().filter(|l| !l.trim().is_empty()).count() as u64,
        Err(_) => 0,
    }
}

/// Get the next tick_id (current line count + 1).
pub fn next_tick_id(shadow_path: &Path) -> u64 {
    read_tick_counter(shadow_path) + 1
}

/// Resolve default paths relative to repo_root.
pub fn resolve_paths(
    repo_root: Option<&Path>,
    queue: Option<&Path>,
    waiting: Option<&Path>,
    tasks_dir: Option<&Path>,
    flags: Option<&Path>,
    caps: Option<&Path>,
    shadow: Option<&Path>,
    engine_health: Option<&Path>,
) -> (PathBuf, PathBuf, PathBuf, PathBuf, PathBuf, PathBuf, PathBuf) {
    let base = repo_root.map_or(PathBuf::from("."), |p| p.to_path_buf());
    (
        queue.map_or(base.join(DEFAULT_QUEUE_PATH), |p| {
            if p.is_absolute() { p.to_path_buf() } else { base.join(p) }
        }),
        waiting.map_or(base.join(DEFAULT_WAITING_PATH), |p| {
            if p.is_absolute() { p.to_path_buf() } else { base.join(p) }
        }),
        tasks_dir.map_or(base.join(DEFAULT_TASKS_DIR), |p| {
            if p.is_absolute() { p.to_path_buf() } else { base.join(p) }
        }),
        flags.map_or(base.join(DEFAULT_FLAGS_PATH), |p| {
            if p.is_absolute() { p.to_path_buf() } else { base.join(p) }
        }),
        caps.map_or(base.join(DEFAULT_CAPS_PATH), |p| {
            if p.is_absolute() { p.to_path_buf() } else { base.join(p) }
        }),
        shadow.map_or(base.join(DEFAULT_SHADOW_PATH), |p| {
            if p.is_absolute() { p.to_path_buf() } else { base.join(p) }
        }),
        engine_health.map_or(base.join(DEFAULT_ENGINE_HEALTH_PATH), |p| {
            if p.is_absolute() { p.to_path_buf() } else { base.join(p) }
        }),
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Fresh, empty scratch directory under the system temp dir.
    fn scratch(name: &str) -> PathBuf {
        // nosemgrep: rust.lang.security.temp-dir.temp-dir -- scratch dir for tests, unique per process
        let dir = std::env::temp_dir()
            .join(format!("fcc-parser-{}-{name}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();
        dir
    }

    #[test]
    fn missing_files_are_clean() {
        let dir = scratch("missing");
        assert!(parse_queue(&dir.join("queue.json")).is_empty());
        assert!(parse_waiting(&dir.join("waiting.json")).is_empty());
        assert!(parse_hold_files(&dir.join("tasks")).is_empty());
        assert!(parse_flags(&dir.join("flags.yaml")).controller.is_none());
        assert!(parse_caps(&dir.join("caps.yaml")).caps.is_none());
        assert_eq!(next_tick_id(&dir.join("shadow.jsonl")), 1);
    }

    #[test]
    fn empty_files_are_clean() {
        let dir = scratch("empty");
        for f in ["queue.json", "waiting.json", "flags.yaml", "caps.yaml"] {
            fs::write(dir.join(f), "  \n").unwrap();
        }
        assert!(parse_queue(&dir.join("queue.json")).is_empty());
        assert!(parse_waiting(&dir.join("waiting.json")).is_empty());
        assert!(parse_flags(&dir.join("flags.yaml")).controller.is_none());
        assert!(parse_caps(&dir.join("caps.yaml")).caps.is_none());
    }

    #[test]
    fn queue_card_without_state_does_not_empty_queue() {
        let dir = scratch("queue");
        let p = dir.join("queue.json");
        // Legacy format with `id` (serde alias) still works.
        fs::write(&p, r#"{"cards":[{"id":"a","state":"ready"},{"id":"b"}]}"#).unwrap();
        let cards = parse_queue(&p);
        assert_eq!(cards.len(), 2);
        assert_eq!(cards[0].card, "a");
        assert_eq!(cards[0].state, "ready");
        assert_eq!(cards[1].card, "b");
        assert_eq!(cards[1].state, "");
        fs::write(&p, "not json").unwrap();
        assert!(parse_queue(&p).is_empty());
    }

    #[test]
    fn real_queue_format_parses_card_key() {
        let dir = scratch("realqueue");
        let p = dir.join("queue.json");
        fs::write(
            &p,
            r#"{"cards":[{"card":"card-a","after":"card-b","order":"listed","rebase_to":"main","source":"a.yaml","ts":"2026-01-01 00:00:00"},{"card":"card-b"}],"updated":"2026-01-01 00:00:00"}"#,
        )
        .unwrap();
        let cards = parse_queue(&p);
        assert_eq!(cards.len(), 2);
        assert_eq!(cards[0].card, "card-a");
        assert_eq!(cards[0].after.as_deref(), Some("card-b"));
        assert_eq!(cards[0].order.as_deref(), Some("listed"));
        assert_eq!(cards[1].card, "card-b");
        assert_eq!(cards[1].after, None);
    }

    #[test]
    fn real_waiting_map_parses() {
        let dir = scratch("realwaiting");
        let p = dir.join("waiting.json");
        fs::write(
            &p,
            r#"{"card-a":{"after":"card-b","after_state":"queued"},"card-c":{"after":null,"after_state":"unknown"}}"#,
        )
        .unwrap();
        let cards = parse_waiting(&p);
        assert_eq!(cards.len(), 2);
        let names: Vec<&str> = cards.iter().map(|c| c.card.as_str()).collect();
        assert!(names.contains(&"card-a"));
        assert!(names.contains(&"card-c"));
    }

    #[test]
    fn empty_waiting_map_is_empty() {
        let dir = scratch("emptywaiting");
        let p = dir.join("waiting.json");
        fs::write(&p, "{}").unwrap();
        let cards = parse_waiting(&p);
        assert!(cards.is_empty());
    }

    #[test]
    fn legacy_waiting_cards_still_works() {
        let dir = scratch("legacywaiting");
        let p = dir.join("waiting.json");
        fs::write(&p, r#"{"cards":[{"id":"x","state":"waiting"}]}"#).unwrap();
        let cards = parse_waiting(&p);
        assert_eq!(cards.len(), 1);
        assert_eq!(cards[0].card, "x");
    }

    #[test]
    fn hold_files_use_file_name_as_card_id() {
        let dir = scratch("holds");
        fs::write(dir.join("factory-1.hold"), "reason: waiting on the maintainer\nRound: 2\n").unwrap();
        fs::write(dir.join("factory-2.hold"), r#"{"card_id":"wrong","reason":"json"}"#).unwrap();
        fs::write(dir.join("factory-3.hold"), r#"{"reason":"no id"}"#).unwrap();
        fs::write(dir.join("factory-4.hold"), "").unwrap();
        fs::write(dir.join("factory-5.hold.bak"), "ignored").unwrap();
        let mut holds = parse_hold_files(&dir);
        holds.sort_by(|a, b| a.card_id.cmp(&b.card_id));
        let ids: Vec<&str> = holds.iter().map(|h| h.card_id.as_str()).collect();
        assert_eq!(ids, ["factory-1", "factory-2", "factory-3", "factory-4"]);
        assert_eq!(holds[0].reason, "waiting on the maintainer");
        assert_eq!(holds[0].round_num, Some(2));
        assert_eq!(holds[1].reason, "json");
        assert_eq!(holds[2].reason, "no id");
    }

    #[test]
    fn waiting_on_locks_needs_gate_hold_and_list() {
        let dir = scratch("locks");
        let gate = "intake plan gate: needs-locks: 2 open question(s); full list in x\n";
        for c in ["factory-a", "factory-b", "factory-c"] {
            fs::write(dir.join(format!("{c}.locks-needed.md")), "1. q\n").unwrap();
        }
        fs::write(dir.join("factory-a.hold"), gate).unwrap();
        // A human hold that mentions the gate is not the gate's own hold.
        fs::write(dir.join("factory-b.hold"), format!("held by a human\n{gate}")).unwrap();
        fs::write(dir.join("factory-c.hold"), "operator hold\n").unwrap();
        // Gate hold but no open list.
        fs::write(dir.join("factory-d.hold"), gate).unwrap();
        let got: Vec<String> = parse_waiting_on_locks(&dir).into_iter().collect();
        assert_eq!(got, ["factory-a"]);
        assert!(parse_waiting_on_locks(&dir.join("missing")).is_empty());
    }

    #[test]
    fn failed_markers_use_file_name() {
        let dir = scratch("failed");
        fs::write(dir.join("factory-56a.failed"), "stuck: r2 timed out\n").unwrap();
        fs::write(dir.join("factory-7.failed"), "").unwrap();
        fs::write(dir.join("factory-8.failed.bak"), "x").unwrap();
        fs::write(dir.join("factory-9.hold"), "").unwrap();
        fs::write(dir.join(".failed"), "").unwrap();
        let failed: Vec<String> = parse_failed_markers(&dir).into_iter().collect();
        assert_eq!(failed, ["factory-56a", "factory-7"]);
        assert!(parse_failed_markers(&dir.join("missing")).is_empty());
    }

    #[test]
    fn job_markers_split_started_and_merged() {
        let dir = scratch("jobs");
        for f in [
            "factory-53a.r1.status", "factory-53a.r1.log", "factory-60.r12.status",
            "factory-61.started", "factory-62.state", "factory-63.merged",
            "factory-64.rx.status", "factory-65.pending-publish", "kanban-batch-finished.flag",
        ] {
            fs::write(dir.join(f), "").unwrap();
        }
        let (started, merged) = parse_job_markers(&dir);
        let started: Vec<&str> = started.iter().map(String::as_str).collect();
        assert_eq!(started, ["factory-53a", "factory-60", "factory-61", "factory-62"]);
        assert_eq!(merged.into_iter().collect::<Vec<_>>(), ["factory-63"]);
        let (s, m) = parse_job_markers(&dir.join("missing"));
        assert!(s.is_empty() && m.is_empty());
    }

    #[test]
    fn real_flags_and_caps_shapes_parse() {
        let dir = scratch("yaml");
        fs::write(
            dir.join("flags.yaml"),
            "version: 1\ncontroller: launchd   # S7\nkanban_orchestrator: on\nengine: strands\n",
        )
        .unwrap();
        fs::write(
            dir.join("caps.yaml"),
            "version: 1\ncaps:\n  per_card:   { max_paid_usd: 0, max_wall_minutes: 45 }\n  per_day: { max_paid_usd: 0 }\n",
        )
        .unwrap();
        let flags = parse_flags(&dir.join("flags.yaml"));
        assert_eq!(flags.controller.as_deref(), Some("launchd"));
        assert_eq!(flags.kanban_orchestrator.as_deref(), Some("on"));
        let caps = parse_caps(&dir.join("caps.yaml"));
        let per_card = caps.caps.unwrap().per_card.unwrap();
        assert_eq!(per_card.max_wall_minutes, 45);
        assert_eq!(per_card.max_paid_usd, 0.0);
    }

    #[test]
    fn real_queue_gives_non_empty_ready_set_in_order() {
        let dir = scratch("realqueue_order");
        let p = dir.join("queue.json");
        fs::write(
            &p,
            r#"{"cards":[{"card":"card-a","after":null,"order":"listed","rebase_to":"main","source":"a.yaml","ts":"2026-01-01 00:00:00"},{"card":"card-b","after":"card-a","order":"sequential","rebase_to":"main","source":"b.yaml","ts":"2026-01-01 00:00:00"},{"card":"card-c","after":null,"order":"listed","rebase_to":"main","source":"c.yaml","ts":"2026-01-01 00:00:00"}],"updated":"2026-01-01 00:00:00"}"#,
        )
        .unwrap();
        let cards = parse_queue(&p);
        assert_eq!(cards.len(), 3);
        assert_eq!(cards[0].card, "card-a");
        assert_eq!(cards[1].card, "card-b");
        assert_eq!(cards[2].card, "card-c");
        assert_eq!(cards[1].order.as_deref(), Some("sequential"));
        assert_eq!(cards[1].after.as_deref(), Some("card-a"));
    }

    #[test]
    fn invalid_json_returns_empty() {
        let dir = scratch("invalidjson");
        let p = dir.join("queue.json");
        fs::write(&p, "this is not json at all").unwrap();
        assert!(parse_queue(&p).is_empty());
        fs::write(&p, "{broken").unwrap();
        assert!(parse_queue(&p).is_empty());
        fs::write(&p, "[]").unwrap();
        assert!(parse_queue(&p).is_empty());

        let w = dir.join("waiting.json");
        fs::write(&w, "{broken").unwrap();
        assert!(parse_waiting(&w).is_empty());
        fs::write(&w, "[]").unwrap();
        assert!(parse_waiting(&w).is_empty());
    }

    #[test]
    fn resolve_paths_defaults_and_overrides() {
        let root = Path::new("/repo");
        let (q, _, t, _, _, s, h) =
            resolve_paths(Some(root), Some(Path::new("/abs/q.json")), None, Some(Path::new("rel")), None, None, None, None);
        assert_eq!(q, PathBuf::from("/abs/q.json"));
        assert_eq!(t, PathBuf::from("/repo/rel"));
        assert_eq!(s, PathBuf::from("/repo/state/controller/shadow.jsonl"));
        assert_eq!(h, PathBuf::from("/repo/state/engine_health.json"));
    }

    #[test]
    fn parse_engine_health_missing_is_empty() {
        let dir = scratch("health");
        let p = dir.join("engine_health.json");
        let data = parse_engine_health(&p);
        assert!(data.is_empty());
    }

    #[test]
    fn parse_engine_health_empty_is_empty() {
        let dir = scratch("health_empty");
        let p = dir.join("engine_health.json");
        fs::write(&p, "").unwrap();
        let data = parse_engine_health(&p);
        assert!(data.is_empty());
        fs::write(&p, "  \n").unwrap();
        let data = parse_engine_health(&p);
        assert!(data.is_empty());
    }

    #[test]
    fn parse_engine_health_real_format() {
        let dir = scratch("health_real");
        let p = dir.join("engine_health.json");
        // Real store format: nested records with .state field.
        fs::write(
            &p,
            r#"{"claude":{"state":"open","opened_at":"2026-01-01T00:00:00Z","reason":"failures"},"strands":{"state":"closed","last_updated":"2026-01-02T00:00:00Z"},"hermes":{"state":"half_open","next_probe_at":"2026-01-03T00:00:00Z"}}"#,
        )
        .unwrap();
        let data = parse_engine_health(&p);
        assert_eq!(data.len(), 3);
        assert_eq!(data.get("claude"), Some(&"open".to_string()));
        assert_eq!(data.get("strands"), Some(&"closed".to_string()));
        assert_eq!(data.get("hermes"), Some(&"half_open".to_string()));
        assert!(data.get("agy").is_none());
    }

    #[test]
    fn parse_engine_health_record_without_state_is_closed() {
        let dir = scratch("health_no_state");
        let p = dir.join("engine_health.json");
        fs::write(&p, r#"{"agy":{"healthy":true},"claude":{}}"#).unwrap();
        let data = parse_engine_health(&p);
        assert_eq!(data.get("agy"), Some(&"closed".to_string()));
        assert_eq!(data.get("claude"), Some(&"closed".to_string()));
    }

    #[test]
    fn parse_engine_health_skips_bad_records() {
        let dir = scratch("health_bad");
        let p = dir.join("engine_health.json");
        fs::write(&p, r#"{"agy":"open","claude":{"state":1},"hermes":{"state":"open"}}"#).unwrap();
        let data = parse_engine_health(&p);
        assert_eq!(data.len(), 1);
        assert_eq!(data.get("hermes"), Some(&"open".to_string()));
    }

    #[test]
    fn parse_engine_health_invalid_json_is_empty() {
        let dir = scratch("health_invalid");
        let p = dir.join("engine_health.json");
        fs::write(&p, "not json").unwrap();
        let data = parse_engine_health(&p);
        assert!(data.is_empty());
    }
}
