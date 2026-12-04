//! End-to-end tests of the factory-cell-controller binary against a scratch
//! repo root (never the real repo state).

use std::fs;
use std::path::PathBuf;
use std::process::{Command, Output};

fn scratch(name: &str) -> PathBuf {
    let dir = std::env::temp_dir().join(format!("fcc-cli-{}-{name}", std::process::id()));
    let _ = fs::remove_dir_all(&dir);
    fs::create_dir_all(dir.join("config")).unwrap();
    fs::create_dir_all(dir.join("state/tasks")).unwrap();
    dir
}

fn set_controller(root: &PathBuf, value: &str) {
    fs::write(root.join("config/factory-flags.yaml"), format!("controller: {value}\n")).unwrap();
}

/// Only cards with a `tasks/<card>.md` spec can be picked (factory-96): give
/// every queue.json card a plain spec so these tests keep their queue shape.
fn spec_queue_cards(root: &PathBuf) {
    let Ok(text) = fs::read_to_string(root.join("state/queue.json")) else { return };
    let Ok(v) = serde_json::from_str::<serde_json::Value>(&text) else { return };
    for e in v["cards"].as_array().into_iter().flatten() {
        if let Some(card) = e["card"].as_str() {
            let md = root.join(format!("state/tasks/{card}.md"));
            if !md.exists() {
                fs::write(md, format!("# {card}\n")).unwrap();
            }
        }
    }
}

fn run(root: &PathBuf, extra: &[&str]) -> Output {
    spec_queue_cards(root);
    Command::new(env!("CARGO_BIN_EXE_factory-cell-controller"))
        .arg("--repo-root")
        .arg(root)
        .args(extra)
        .output()
        .unwrap()
}

fn shadow(root: &PathBuf) -> PathBuf {
    root.join("state/controller/shadow.jsonl")
}

#[test]
fn rust_mode_appends_shadow_rows() {
    let root = scratch("rust");
    set_controller(&root, "rust");
    // Real queue.json format: "card" key, no "state" field.
    fs::write(
        root.join("state/queue.json"),
        r#"{"cards":[{"card":"factory-a","after":null,"order":"listed","rebase_to":"main","source":"a.yaml","ts":"2026-01-01 00:00:00"},{"card":"factory-b","after":null,"order":"listed","rebase_to":"main","source":"b.yaml","ts":"2026-01-01 00:00:00"}],"updated":"2026-01-01 00:00:00"}"#,
    )
    .unwrap();
    fs::write(root.join("state/tasks/factory-a.hold"), "").unwrap();

    let out = run(&root, &["--active-crons", r#"["fj-other-r2","hermes-other"]"#]);
    assert!(out.status.success(), "{}", String::from_utf8_lossy(&out.stderr));
    let out2 = run(&root, &["--dry-run"]);
    assert!(out2.status.success());
    // Dry-run still computes the next tick; it only skips the append.
    let dry: serde_json::Value = serde_json::from_slice(&out2.stdout).unwrap();
    assert_eq!(dry["tick_id"], 2);

    let text = fs::read_to_string(shadow(&root)).unwrap();
    let rows: Vec<serde_json::Value> =
        text.lines().map(|l| serde_json::from_str(l).unwrap()).collect();
    assert_eq!(rows.len(), 1, "dry-run must not append");

    let r = &rows[0];
    assert_eq!(r["tick_id"], 1);
    assert_eq!(r["next_card"], "factory-b");
    assert_eq!(r["slots_total"], 1);
    assert_eq!(r["slots_used"], 1); // fj-other-r2 only; non-fj crons do not count
    assert_eq!(r["slots_free"], 0);
    assert_eq!(r["status"], "running");
    assert_eq!(r["writer"], "rust");
    assert_eq!(r["inputs_hash"].as_str().unwrap().len(), 64);

    // A second real run appends tick 2.
    let out3 = run(&root, &[]);
    assert!(out3.status.success());
    let text = fs::read_to_string(shadow(&root)).unwrap();
    let rows: Vec<serde_json::Value> =
        text.lines().map(|l| serde_json::from_str(l).unwrap()).collect();
    assert_eq!(rows.len(), 2);
    assert_eq!(rows[1]["tick_id"], 2);
}

#[test]
fn launchd_mode_prints_but_does_not_write() {
    let root = scratch("launchd");
    set_controller(&root, "launchd");
    let out = run(&root, &[]);
    assert!(out.status.success());
    let v: serde_json::Value = serde_json::from_slice(&out.stdout).unwrap();
    assert_eq!(v["status"], "idle");
    assert!(!shadow(&root).exists());
}

#[test]
fn missing_state_is_clean_noop() {
    // No flags, queue, waiting, tasks or caps at all.
    let root = std::env::temp_dir().join(format!("fcc-cli-{}-bare", std::process::id()));
    let _ = fs::remove_dir_all(&root);
    fs::create_dir_all(&root).unwrap();
    let out = run(&root, &[]);
    assert!(out.status.success(), "{}", String::from_utf8_lossy(&out.stderr));
    let v: serde_json::Value = serde_json::from_slice(&out.stdout).unwrap();
    assert_eq!(v["next_card"], serde_json::Value::Null);
    assert_eq!(v["slots_free"], 1);
    // Default mode is launchd: nothing written, directory not created.
    assert!(!root.join("state").exists());
}

#[test]
fn rust_shadow_appends_real_format_rows() {
    let root = scratch("shadow");
    set_controller(&root, "shadow"); // legacy value maps to rust-shadow
    // Real queue.json format: "card" key, no "state" field.
    fs::write(
        root.join("state/queue.json"),
        r#"{"cards":[{"card":"factory-a","after":null,"order":"listed","rebase_to":"main","source":"a.yaml","ts":"2026-01-01 00:00:00"},{"card":"factory-b","after":null,"order":"listed","rebase_to":"main","source":"b.yaml","ts":"2026-01-01 00:00:00"}],"updated":"2026-01-01 00:00:00"}"#,
    )
    .unwrap();
    fs::write(root.join("state/tasks/factory-a.hold"), "").unwrap();

    let out = run(&root, &["--active-crons", r#"["fj-other-r2","hermes-other"]"#]);
    assert!(out.status.success(), "{}", String::from_utf8_lossy(&out.stderr));
    let out2 = run(&root, &["--dry-run"]);
    assert!(out2.status.success());
    let out3 = run(&root, &["--agent-running", "true"]);
    assert!(out3.status.success());

    let text = fs::read_to_string(shadow(&root)).unwrap();
    let rows: Vec<serde_json::Value> =
        text.lines().map(|l| serde_json::from_str(l).unwrap()).collect();
    assert_eq!(rows.len(), 2, "dry-run must not append");

    let r = &rows[0];
    assert_eq!(r["tick_id"], 1);
    assert_eq!(r["next_card"], "factory-b");
    assert_eq!(r["slots_total"], 1);
    assert_eq!(r["slots_used"], 1); // fj-other-r2 only; non-fj crons do not count
    assert_eq!(r["slots_free"], 0);
    assert_eq!(r["status"], "running");
    assert_eq!(r["writer"], "rust");
    assert_eq!(r["inputs_hash"].as_str().unwrap().len(), 64);
    for key in ["tick_id", "slots_total", "slots_used", "slots_free", "next_card", "status", "reason", "inputs_hash"] {
        assert!(r.get(key).is_some(), "missing {key}");
    }

    assert_eq!(rows[1]["tick_id"], 2);
    assert_eq!(rows[1]["slots_used"], 1);
    assert_ne!(rows[0]["inputs_hash"], rows[1]["inputs_hash"]);
}

/// Live tick 1560 shape (factory-95): factory-53a in flight on its own cron,
/// factory-56a has a `.failed` marker, factory-66 waits on held factory-65.
/// Python went idle; the Rust pick must too, with the slot used.
fn write_tick_1560_state(root: &PathBuf) {
    fs::write(
        root.join("state/queue.json"),
        r#"{"cards":[{"card":"factory-53a","order":"listed"},{"card":"factory-56a","order":"listed"},{"card":"factory-65","order":"listed"},{"card":"factory-66","after":"factory-65","order":"sequential"}]}"#,
    )
    .unwrap();
    fs::write(root.join("state/tasks/factory-56a.failed"), "stuck: r2 timed out\n").unwrap();
    fs::write(root.join("state/tasks/factory-65.hold"), "reason: held\n").unwrap();
}

#[test]
fn failed_marker_and_in_flight_cron_leave_nothing_to_pick() {
    let root = scratch("tick1560");
    set_controller(&root, "rust-shadow");
    write_tick_1560_state(&root);

    // Without the live flags the LaunchAgent row used to pick factory-53a/56a.
    let v = tick_json(&root, &["--dry-run", "--active-crons", r#"["fj-factory-53a-claude-r1"]"#, "--agent-running", "false"]);
    assert_eq!(v["next_card"], serde_json::Value::Null);
    assert_eq!(v["status"], "idle");
    assert_eq!(v["slots_used"], 1);
    assert_eq!(v["slots_free"], 0);

    // No cron, but jobs/ shows 53a ran a round and a factory-job is running.
    let jobs = root.join("jobs");
    fs::create_dir_all(&jobs).unwrap();
    fs::write(jobs.join("factory-53a.r1.status"), "running engine=claude\n").unwrap();
    let jobs_arg = jobs.to_string_lossy().to_string();
    let v = tick_json(&root, &["--dry-run", "--jobs-dir", &jobs_arg, "--agent-running", "true"]);
    assert_eq!(v["next_card"], serde_json::Value::Null);
    assert_eq!(v["status"], "idle");
    assert_eq!((v["slots_used"].as_u64(), v["slots_free"].as_i64()), (Some(1), Some(0)));

    // Without --jobs-dir the in-flight card is not visible: old behaviour.
    let v = tick_json(&root, &["--dry-run"]);
    assert_eq!(v["next_card"], "factory-53a");
}

#[test]
fn failed_card_is_skipped_and_busy_slot_never_starts() {
    let root = scratch("failed-busy");
    fs::write(
        root.join("state/queue.json"),
        r#"{"cards":[{"card":"factory-a","order":"listed"},{"card":"factory-b","order":"listed"}]}"#,
    )
    .unwrap();
    fs::write(root.join("state/tasks/factory-a.failed"), "").unwrap();
    let v = tick_json(&root, &["--dry-run"]);
    assert_eq!(v["next_card"], "factory-b");
    assert_eq!(v["status"], "started");

    for extra in [
        vec!["--agent-running", "true"],
        vec!["--active-crons", r#"["fj-factory-x-r1"]"#],
    ] {
        let mut args = vec!["--dry-run"];
        args.extend(extra);
        let v = tick_json(&root, &args);
        assert_eq!(v["slots_used"], 1, "{args:?}");
        assert_eq!(v["slots_free"], 0, "{args:?}");
        assert_eq!(v["status"], "running", "{args:?}");
    }
}

#[test]
fn bad_active_crons_warns() {
    let root = scratch("badcrons");
    let out = run(&root, &["--active-crons", "not-json"]);
    assert!(out.status.success());
    assert!(String::from_utf8_lossy(&out.stderr).contains("invalid --active-crons"));
}

const HEALTH_FIXTURE: &str =
    concat!(env!("CARGO_MANIFEST_DIR"), "/../tests/fixtures/engine_health.json");

fn tick_json(root: &PathBuf, extra: &[&str]) -> serde_json::Value {
    let out = run(root, extra);
    assert!(out.status.success(), "{}", String::from_utf8_lossy(&out.stderr));
    serde_json::from_slice(&out.stdout).unwrap()
}

#[test]
fn breaker_states_are_in_tick_json_and_shadow_rows() {
    let root = scratch("breaker");
    set_controller(&root, "rust-shadow");
    fs::copy(HEALTH_FIXTURE, root.join("state/engine_health.json")).unwrap();

    let v = tick_json(&root, &[]);
    let expected = serde_json::json!({
        "agy": "closed", "claude": "open", "hermes": "half_open", "strands": "closed",
    });
    assert_eq!(v["breaker_states"], expected);
    let keys: Vec<&String> = v["breaker_states"].as_object().unwrap().keys().collect();
    assert_eq!(keys, ["agy", "claude", "hermes", "strands"]);

    let row: serde_json::Value =
        serde_json::from_str(fs::read_to_string(shadow(&root)).unwrap().trim()).unwrap();
    assert_eq!(row["breaker_states"], expected);
}

#[test]
fn breaker_states_default_to_an_empty_map() {
    let root = scratch("breaker-none");
    assert_eq!(tick_json(&root, &[])["breaker_states"], serde_json::json!({}));
    fs::write(root.join("state/engine_health.json"), "").unwrap();
    assert_eq!(tick_json(&root, &[])["breaker_states"], serde_json::json!({}));
}

#[test]
fn engine_health_flag_overrides_the_default_path() {
    let root = scratch("breaker-flag");
    fs::write(root.join("state/engine_health.json"), r#"{"strands":{"state":"open"}}"#).unwrap();
    let v = tick_json(&root, &["--engine-health", HEALTH_FIXTURE]);
    assert_eq!(v["breaker_states"]["claude"], "open");
    assert_eq!(v["breaker_states"]["strands"], "closed");
}

#[test]
fn breaker_states_change_the_hash_but_no_decision() {
    let root = scratch("breaker-hash");
    fs::write(
        root.join("state/queue.json"),
        r#"{"cards":[{"card":"factory-a","order":"listed"}]}"#,
    )
    .unwrap();
    let health = root.join("state/engine_health.json");

    fs::write(&health, r#"{"claude":{"state":"closed"},"strands":{"state":"closed"}}"#).unwrap();
    let closed = tick_json(&root, &[]);
    fs::write(&health, r#"{"strands":{"state":"closed"},"claude":{"state":"closed"}}"#).unwrap();
    let reordered = tick_json(&root, &[]);
    fs::write(&health, r#"{"claude":{"state":"open"},"strands":{"state":"closed"}}"#).unwrap();
    let open = tick_json(&root, &[]);

    assert_eq!(closed["inputs_hash"], reordered["inputs_hash"]);
    assert_ne!(closed["inputs_hash"], open["inputs_hash"]);
    for key in ["slots_total", "slots_used", "slots_free", "next_card", "status", "reason"] {
        assert_eq!(closed[key], open[key], "{key}");
    }
}

const STUB_REFUSAL: &str = "refuse: stub: burst not implemented (S8/46e)";

fn write_burst_config(root: &PathBuf, flags: &str, caps: &str) {
    fs::write(root.join("config/factory-flags.yaml"), flags).unwrap();
    fs::write(root.join("config/cost-caps.yaml"), caps).unwrap();
}

#[test]
fn burst_status_is_in_tick_json_and_shadow_rows() {
    let root = scratch("burst");
    set_controller(&root, "rust-shadow");

    let v = tick_json(&root, &[]);
    assert_eq!(v["burst_status"], "refuse: cloud_cell=off (not approved)");

    let text = fs::read_to_string(shadow(&root)).unwrap();
    let row: serde_json::Value = serde_json::from_str(text.lines().next().unwrap()).unwrap();
    assert_eq!(row["burst_status"], v["burst_status"]);
}

#[test]
fn burst_status_reports_each_refusal() {
    let paid = "caps:\n  per_card: { max_paid_usd: 5 }\n  per_day: { max_paid_usd: 5 }\n";
    let free = "caps:\n  per_card: { max_paid_usd: 0 }\n  per_day: { max_paid_usd: 0 }\n";
    let killed = format!("kill_switch: on\n{paid}");
    let cases = [
        ("cloud_cell: off\n", paid, "refuse: cloud_cell=off (not approved)"),
        ("cloud_cell: on\nkill_switch: on\n", paid, "refuse: kill_switch=on (flags)"),
        ("cloud_cell: on\n", killed.as_str(), "refuse: kill_switch=on (caps)"),
        (
            "cloud_cell: on\n",
            free,
            "refuse: max_paid_usd: per_card max_paid_usd=0, per_day max_paid_usd=0 (must be > 0)",
        ),
        (
            "cloud_cell: on\n",
            "",
            "refuse: max_paid_usd: per_card cap missing, per_day cap missing (must be > 0)",
        ),
        ("cloud_cell: on\n", paid, STUB_REFUSAL),
        ("cloud_cell: approved\n", paid, STUB_REFUSAL),
    ];
    let root = scratch("burst-refusals");
    for (flags, caps, expected) in cases {
        write_burst_config(&root, flags, caps);
        assert_eq!(tick_json(&root, &["--dry-run"])["burst_status"], expected, "{flags} {caps}");
    }
}

#[test]
fn burst_inputs_change_the_hash_but_no_decision() {
    let root = scratch("burst-hash");
    fs::write(
        root.join("state/queue.json"),
        r#"{"cards":[{"card":"factory-a","order":"listed"}]}"#,
    )
    .unwrap();
    let caps = "caps:\n  per_card: { max_paid_usd: 5 }\n  per_day: { max_paid_usd: 5 }\n";

    write_burst_config(&root, "cloud_cell: off\n", caps);
    let off = tick_json(&root, &["--dry-run"]);
    write_burst_config(&root, "cloud_cell: on\n", caps);
    let on = tick_json(&root, &["--dry-run"]);

    assert_ne!(off["burst_status"], on["burst_status"]);
    assert_ne!(off["inputs_hash"], on["inputs_hash"]);
    for key in ["slots_total", "slots_used", "slots_free", "next_card", "status", "reason"] {
        assert_eq!(off[key], on[key], "{key}");
    }
}
