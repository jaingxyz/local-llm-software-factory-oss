//! Fixture tests for the real queue.json / waiting.json shapes written by
//! factory/inbox/processor.py.  Synthetic data only (factory-a, factory-b,
//! ...), always in a scratch directory.  Only cards with a
//! `tasks/factory-*.md` spec can be picked (factory-96).

use std::fs;
use std::path::PathBuf;
use std::process::Command;

use factory_cell_controller::{
    load_specs, parse_hold_files, parse_queue, parse_waiting, ready_set, CardMarkers,
};

fn scratch(name: &str) -> PathBuf {
    let dir = std::env::temp_dir().join(format!("fcc-fmt-{}-{name}", std::process::id()));
    let _ = fs::remove_dir_all(&dir);
    fs::create_dir_all(dir.join("config")).unwrap();
    fs::create_dir_all(dir.join("state/tasks")).unwrap();
    dir
}

fn entry(card: &str, after: Option<&str>) -> serde_json::Value {
    serde_json::json!({
        "card": card, "after": after, "order": "listed", "rebase_to": "main",
        "source": format!("{card}.yaml"), "ts": "2026-01-01 00:00:00",
    })
}

fn spec(root: &PathBuf, card: &str, body: &str) {
    fs::write(root.join(format!("state/tasks/{card}.md")), format!("# {card}\n{body}")).unwrap();
}

fn write_queue(root: &PathBuf, entries: &[serde_json::Value]) {
    for e in entries {
        let card = e["card"].as_str().unwrap();
        if !root.join(format!("state/tasks/{card}.md")).exists() {
            spec(root, card, "");
        }
    }
    let q = serde_json::json!({"cards": entries, "updated": "2026-01-01 00:00:00"});
    fs::write(root.join("state/queue.json"), q.to_string()).unwrap();
}

fn write_waiting(root: &PathBuf, body: &str) {
    fs::write(root.join("state/waiting.json"), body).unwrap();
}

/// Ordered ready set from the library (not just the first pick).
fn ready(root: &PathBuf) -> Vec<String> {
    let queue = parse_queue(&root.join("state/queue.json"));
    let holds = parse_hold_files(&root.join("state/tasks"));
    let markers = CardMarkers { specs: load_specs(&root.join("state/tasks")), ..CardMarkers::default() };
    ready_set(&queue, &holds, &markers, None)
}

fn next_card(root: &PathBuf) -> serde_json::Value {
    let out = Command::new(env!("CARGO_BIN_EXE_factory-cell-controller"))
        .arg("--repo-root")
        .arg(root)
        .arg("--dry-run")
        .output()
        .unwrap();
    assert!(out.status.success(), "{}", String::from_utf8_lossy(&out.stderr));
    let v: serde_json::Value = serde_json::from_slice(&out.stdout).unwrap();
    v["next_card"].clone()
}

#[test]
fn real_queue_gives_non_empty_ready_set_in_order() {
    let root = scratch("order");
    write_queue(&root, &[entry("factory-c", None), entry("factory-a", None), entry("factory-b", None)]);
    write_waiting(&root, "{}");
    assert_eq!(ready(&root), ["factory-c", "factory-a", "factory-b"]);
    assert_eq!(next_card(&root), "factory-c");
}

#[test]
fn stale_waiting_map_is_not_an_input() {
    // waiting.json is what the last Python tick wrote; the pick recomputes it.
    let root = scratch("waiting");
    write_queue(&root, &[entry("factory-a", None), entry("factory-b", None)]);
    write_waiting(&root, r#"{"factory-a":{"after":"factory-z","after_state":"held"}}"#);
    assert_eq!(ready(&root), ["factory-a", "factory-b"]);
    assert_eq!(next_card(&root), "factory-a");
}

#[test]
fn hold_file_removes_card() {
    let root = scratch("hold");
    write_queue(&root, &[entry("factory-a", None), entry("factory-b", None)]);
    fs::write(root.join("state/tasks/factory-a.hold"), "").unwrap();
    assert_eq!(ready(&root), ["factory-b"]);
    assert_eq!(next_card(&root), "factory-b");
}

#[test]
fn after_not_done_removes_card() {
    // factory-a is held (not merged, so not done); factory-b is after it.
    let root = scratch("after");
    write_queue(&root, &[entry("factory-a", None), entry("factory-b", Some("factory-a")), entry("factory-c", None)]);
    fs::write(root.join("state/tasks/factory-a.hold"), "").unwrap();
    assert_eq!(ready(&root), ["factory-c"]);
    assert_eq!(next_card(&root), "factory-c");
}

#[test]
fn after_pruned_from_queue_is_done_only_when_merged() {
    let root = scratch("afterdone");
    write_queue(&root, &[entry("factory-b", Some("factory-a")), entry("factory-c", None)]);
    // factory-a is not merged (and has no spec): a typo/stale `after` blocks.
    assert_eq!(next_card(&root), "factory-c");
    fs::write(root.join("state/tasks/factory-a.done"), "merged\n").unwrap();
    assert_eq!(next_card(&root), "factory-b");
}

#[test]
fn cards_outside_the_queue_follow_it_by_order() {
    let root = scratch("nonqueue");
    spec(&root, "factory-7-x", "");
    spec(&root, "factory-3-y", "");
    write_queue(&root, &[entry("factory-9-q", None)]);
    assert_eq!(ready(&root), ["factory-9-q", "factory-3-y", "factory-7-x"]);
    fs::write(root.join("state/queue.json"), "").unwrap();
    assert_eq!(next_card(&root), "factory-3-y");
}

#[test]
fn legacy_id_form_still_parses() {
    let root = scratch("legacy");
    spec(&root, "factory-b", "");
    fs::write(
        root.join("state/queue.json"),
        r#"{"cards":[{"id":"factory-a","state":"done"},{"id":"factory-b","state":"ready"}]}"#,
    )
    .unwrap();
    write_waiting(&root, r#"{"cards":[{"id":"card-x","state":"waiting"}]}"#);
    let q = parse_queue(&root.join("state/queue.json"));
    assert_eq!(q.iter().map(|c| c.card.as_str()).collect::<Vec<_>>(), ["factory-a", "factory-b"]);
    let w = parse_waiting(&root.join("state/waiting.json"));
    assert_eq!(w.len(), 1);
    assert_eq!(w[0].card, "card-x");
    assert_eq!(next_card(&root), "factory-b");
}

#[test]
fn invalid_json_is_empty_noop() {
    let root = scratch("invalid");
    fs::write(root.join("state/queue.json"), "{not json").unwrap();
    write_waiting(&root, "{not json");
    assert!(parse_queue(&root.join("state/queue.json")).is_empty());
    assert!(parse_waiting(&root.join("state/waiting.json")).is_empty());
    assert_eq!(next_card(&root), serde_json::Value::Null);
}

#[test]
fn unknown_fields_and_bad_waiting_entries_are_ignored() {
    let root = scratch("extra");
    let mut a = entry("factory-a", None);
    a["future_field"] = serde_json::json!({"x": 1});
    write_queue(&root, &[a, entry("factory-b", None)]);
    write_waiting(&root, r#"{"factory-a":"not-an-object","factory-b":{"after":"factory-z","after_state":"queued","extra":1}}"#);
    let w = parse_waiting(&root.join("state/waiting.json"));
    assert_eq!(w.iter().map(|c| c.card.as_str()).collect::<Vec<_>>(), ["factory-b"]);
    assert_eq!(next_card(&root), "factory-a");
}
