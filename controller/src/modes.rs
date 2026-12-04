//! Controller mode resolution.
//!
//! Maps the controller flag value to the S7 controller mode:
//! - `off` → `launchd`
//! - `shadow` → `rust-shadow`
//! - `on` → `rust` (matches factory/flags.py)
//! - `launchd`, `rust-shadow`, `rust` pass through.

/// Resolve the controller mode from a raw flag value.
/// Returns the canonical mode or "launchd" as default.
pub fn resolve_controller_mode(raw: Option<&str>) -> &str {
    match raw {
        Some("off") => "launchd",
        Some("shadow") => "rust-shadow",
        Some("on") => "rust",
        Some("launchd") => "launchd",
        Some("rust-shadow") => "rust-shadow",
        Some("rust") => "rust",
        _ => "launchd",
    }
}

#[cfg(test)]
mod tests {
    use super::resolve_controller_mode;

    #[test]
    fn legacy_and_canonical_values() {
        assert_eq!(resolve_controller_mode(None), "launchd");
        assert_eq!(resolve_controller_mode(Some("off")), "launchd");
        assert_eq!(resolve_controller_mode(Some("on")), "rust");
        assert_eq!(resolve_controller_mode(Some("launchd")), "launchd");
        assert_eq!(resolve_controller_mode(Some("shadow")), "rust-shadow");
        assert_eq!(resolve_controller_mode(Some("rust-shadow")), "rust-shadow");
        assert_eq!(resolve_controller_mode(Some("rust")), "rust");
        assert_eq!(resolve_controller_mode(Some("bogus")), "launchd");
    }
}
