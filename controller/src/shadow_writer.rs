//! Append a tick result to shadow.jsonl.

use std::fs::{self, OpenOptions};
use std::io::Write;
use std::path::Path;

use crate::models::TickResult;

/// Append a single TickResult as a JSON line to shadow.jsonl.
/// Creates parent directories if needed.
pub fn append_shadow_record(shadow_path: &Path, result: &TickResult) -> Result<(), String> {
    // Ensure parent directory exists.
    if let Some(parent) = shadow_path.parent() {
        fs::create_dir_all(parent).map_err(|e| format!("failed to create shadow dir: {e}"))?;
    }

    let json = serde_json::to_string(result)
        .map_err(|e| format!("failed to serialize tick result: {e}"))?;

    let mut file = OpenOptions::new()
        .create(true)
        .append(true)
        .open(shadow_path)
        .map_err(|e| format!("failed to open shadow file: {e}"))?;

    writeln!(file, "{json}")
        .map_err(|e| format!("failed to write shadow line: {e}"))?;

    Ok(())
}
