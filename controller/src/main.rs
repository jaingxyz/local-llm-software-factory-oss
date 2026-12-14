//! factory-cell-controller binary.
//!
//! Usage: factory-cell-controller [OPTIONS]
//!
//! Options:
//!   --repo-root PATH        Repository root (default: current directory)
//!   --queue PATH            queue.json path (default: state/queue.json)
//!   --waiting PATH          waiting.json path (default: state/waiting.json)
//!   --tasks-dir PATH        tasks directory (default: state/tasks): factory-*.md specs are
//!                           the candidates (Order, Depends, # SUPERSEDED); *.hold and
//!                           *.failed skip a card; *.done means merged
//!   --jobs-dir PATH         jobs directory (optional): <card>.r<N>.status/.started/.state
//!                           mean in flight (skipped), <card>.merged means merged
//!   --scripts-dir PATH      scripts directory (optional): fj-<card>-*-r1.sh means started
//!   --merged-cards JSON     merged card names (default: git log --merges <merge-ref>
//!                           in --repo-root, card/ and named direct/ merges)
//!   --merge-ref REF         branch for the git merged set (default: main)
//!   --flags PATH            factory-flags.yaml path (default: config/factory-flags.yaml)
//!   --caps PATH             cost-caps.yaml path (default: config/cost-caps.yaml)
//!   --shadow PATH           shadow.jsonl path (default: state/controller/shadow.jsonl)
//!   --engine-health PATH    engine_health.json path (default: state/engine_health.json)
//!   --active-crons JSON     JSON array of active cron names (e.g. ["fj-other-r1"])
//!   --agent-running BOOL    Whether a local agent is running (default: false)
//!   --next-card TEXT        The dispatcher's selected next card (optional)
//!   --status TEXT           The dispatcher's status string (default: derived)
//!   --reason TEXT           The dispatcher's reason string (optional)
//!   --engine TEXT           Engine for the card, checked against cost-caps.yaml;
//!                          if omitted (and not --select-only), the primary engine is
//!                          read from the task file's `Engine:` line
//!   --select-only           Pick a card only; the engine is sent in a second call
//!   --dry-run               Print the tick result without writing shadow.jsonl
//!   --help                  Show help
//!
//! shadow.jsonl is appended when the controller flag resolves to
//! `rust-shadow` or `rust`; in `launchd` mode the result is printed but not
//! recorded.  The Rust binary writes in both `rust-shadow` and `rust` modes,
//! which intentionally differs from the Python hook (writes only in
//! `rust-shadow`).

use std::collections::{BTreeSet, HashSet};
use std::path::{Path, PathBuf};

use clap::Parser;
use factory_cell_controller::{
    append_shadow_record, compute_tick_result, git_merged_cards, load_specs, next_tick_id,
    parse_caps, parse_engine_health, parse_failed_markers, parse_flags, parse_hold_files,
    parse_job_markers, parse_queue, parse_waiting, parse_waiting_on_locks, r1_wrappers, resolve_controller_mode,
    resolve_paths, suffix_markers, CardMarkers,
};

#[derive(clap::Parser)]
#[command(name = "factory-cell-controller")]
#[command(about = "Read-only slot accounting core for the factory cell controller (S7).")]
struct Cli {
    /// Repository root directory.
    #[arg(long)]
    repo_root: Option<PathBuf>,

    /// Path to queue.json.
    #[arg(long)]
    queue: Option<PathBuf>,

    /// Path to waiting.json.
    #[arg(long)]
    waiting: Option<PathBuf>,

    /// Path to tasks directory.
    #[arg(long)]
    tasks_dir: Option<PathBuf>,

    /// Path to the jobs directory (round status / start / merge markers).
    /// Omitted: no jobs markers are read.
    #[arg(long)]
    jobs_dir: Option<PathBuf>,

    /// Path to the scripts directory: a leftover `fj-<card>-*-r1.sh` wrapper
    /// means the card already started.  Omitted: no wrappers are read.
    #[arg(long)]
    scripts_dir: Option<PathBuf>,

    /// JSON array of merged card names, used instead of reading
    /// `git log --merges <merge-ref>` in --repo-root (the dispatcher passes
    /// its own set).  jobs/<card>.merged and tasks/<card>.done always count.
    #[arg(long)]
    merged_cards: Option<String>,

    /// Branch whose merge commits name merged cards (default: main).
    #[arg(long, default_value = "main")]
    merge_ref: String,

    /// Path to factory-flags.yaml.
    #[arg(long)]
    flags: Option<PathBuf>,

    /// Path to cost-caps.yaml.
    #[arg(long)]
    caps: Option<PathBuf>,

    /// Path to shadow.jsonl.
    #[arg(long)]
    shadow: Option<PathBuf>,

    /// JSON array of active cron names (e.g. ["fj-other-r1"]).
    #[arg(long)]
    active_crons: Option<String>,

    /// Whether a local agent is running (true/false).
    #[arg(long)]
    agent_running: Option<bool>,

    /// The dispatcher's selected next card (optional).
    #[arg(long)]
    next_card: Option<String>,

    /// The dispatcher's status string (derived from the slot math if omitted).
    #[arg(long)]
    status: Option<String>,

    /// The dispatcher's reason string (optional).
    #[arg(long)]
    reason: Option<String>,

    /// The engine selected for this card (passed from Python orchestrator).
    /// If omitted (and not --select-only), the primary engine is read from the
    /// task file's `Engine:` line.
    #[arg(long)]
    engine: Option<String>,

    /// Pick a card only: the engine is not known yet, so a missing --engine
    /// is not blocked.  The caller must call again with --engine before starting.
    /// (Without --select-only, a missing --engine falls back to the task file's
    /// `Engine:` line.)
    #[arg(long)]
    select_only: bool,

    /// Print the tick result without writing shadow.jsonl.
    #[arg(long)]
    dry_run: bool,

    /// Path to engine_health.json (circuit-breaker state mirror).
    #[arg(long)]
    engine_health: Option<PathBuf>,
}

fn main() {
    let cli = Cli::parse();

    // Resolve paths.
    let (queue_path, waiting_path, tasks_dir, flags_path, caps_path, shadow_path, engine_health_path) =
        resolve_paths(
            cli.repo_root.as_deref(),
            cli.queue.as_deref(),
            cli.waiting.as_deref(),
            cli.tasks_dir.as_deref(),
            cli.flags.as_deref(),
            cli.caps.as_deref(),
            cli.shadow.as_deref(),
            cli.engine_health.as_deref(),
        );

    // Parse all inputs (missing/empty = clean).
    let queue_cards = parse_queue(&queue_path);
    let waiting_cards = parse_waiting(&waiting_path);
    let holds = parse_hold_files(&tasks_dir);
    let base = cli.repo_root.clone().unwrap_or_else(|| PathBuf::from("."));
    let under_root = |p: &Path| if p.is_absolute() { p.to_path_buf() } else { base.join(p) };
    let (started, jobs_merged) = match cli.jobs_dir.as_deref() {
        Some(dir) => parse_job_markers(&under_root(dir)),
        None => Default::default(),
    };
    // The merged set: git merges (or the caller's set), plus the
    // jobs/<card>.merged and tasks/<card>.done markers (factory-96).
    let mut merged: BTreeSet<String> = match cli.merged_cards {
        Some(ref json_str) => match serde_json::from_str::<Vec<String>>(json_str) {
            Ok(cards) => cards.into_iter().collect(),
            Err(e) => {
                eprintln!("warning: invalid --merged-cards JSON: {e}, treating as empty");
                BTreeSet::new()
            }
        },
        None => git_merged_cards(&base, &cli.merge_ref),
    };
    merged.extend(jobs_merged);
    merged.extend(suffix_markers(&tasks_dir, ".done"));
    let wrappers = cli.scripts_dir.as_deref().map(|d| r1_wrappers(&under_root(d))).unwrap_or_default();
    let markers = CardMarkers {
        specs: load_specs(&tasks_dir),
        failed: parse_failed_markers(&tasks_dir),
        started,
        merged,
        wrappers,
        waiting_on_locks: parse_waiting_on_locks(&tasks_dir),
    };
    let caps = parse_caps(&caps_path);
    let flags = parse_flags(&flags_path);
    let mode = resolve_controller_mode(flags.controller.as_deref());
    let breaker_states = parse_engine_health(&engine_health_path);

    // Parse active_crons from JSON.
    let active_crons: Option<HashSet<String>> = match cli.active_crons {
        Some(ref json_str) => match serde_json::from_str::<Vec<String>>(json_str) {
            Ok(crons) => Some(crons.into_iter().collect()),
            Err(e) => {
                eprintln!("warning: invalid --active-crons JSON: {e}, treating as empty");
                Some(HashSet::new())
            }
        },
        None => None,
    };

    // Compute tick result.
    let agent_running = cli.agent_running.unwrap_or(false);
    let result = compute_tick_result(
        &queue_cards,
        &waiting_cards,
        &holds,
        &markers,
        &flags,
        &caps,
        active_crons.as_ref(),
        agent_running,
        cli.next_card.as_deref(),
        cli.status.as_deref(),
        cli.reason.as_deref().unwrap_or(""),
        next_tick_id(&shadow_path),
        cli.engine.as_deref(),
        cli.select_only,
        &breaker_states,
    );

    // Record when mode is rust-shadow or rust (not launchd), so stdout
    // never shows an unrecorded row.
    if (mode == "rust-shadow" || mode == "rust") && !cli.dry_run {
        if let Err(e) = append_shadow_record(&shadow_path, &result) {
            eprintln!("shadow write error: {e}");
            std::process::exit(1);
        }
    }

    let json = serde_json::to_string_pretty(&result).expect("failed to serialize result");
    println!("{json}");
}
