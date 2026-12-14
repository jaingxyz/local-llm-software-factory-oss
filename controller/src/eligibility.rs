//! Card eligibility inputs, ported from the Python dispatcher (factory-96).
//!
//! The start pick must equal Python's (`factory/kanban/start_pick.py`), so
//! these helpers mirror, token for token:
//!
//! * `parse_card_metadata` / `load_card_metadata` (`factory/kanban/cards.py`):
//!   `Order` and `Depends` from the first 30 lines of `tasks/<card>.md`;
//! * the `# SUPERSEDED` first-line check;
//! * `is_dep_merged` (exact, or short-prefix / full-name pairs);
//! * `get_merged_cards_from_git` (`card/` merges, `direct/` and other PR
//!   merges that name the card) plus the `jobs/<card>.merged` and
//!   `tasks/<card>.done` markers.
//!
//! No regex crate: the patterns are small and hand-matched.  Each function's
//! doc names the Python regex it implements.

use std::collections::{BTreeMap, BTreeSet};
use std::fs;
use std::path::Path;
use std::process::Command;

use serde::Serialize;

/// What the selector needs from one `tasks/factory-*.md` spec.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize)]
pub struct CardSpec {
    /// `Order: N` header, else the first number in the card name, else 999999.
    pub order: u64,
    /// `Depends` tokens in header order (deduplicated, never the card itself).
    pub depends: Vec<String>,
    /// First line starts with `# SUPERSEDED` (case-insensitive).
    pub superseded: bool,
    /// Primary engine from the task file's `Engine: <primary> (fallback: <any>).`
    /// line (first 30 lines), lowercased; None when absent.
    pub engine: Option<String>,
}

/// Default order for a card with no number (`CardMetadata.order`).
pub const DEFAULT_ORDER: u64 = 999_999;

/// Tokens the Python parser never treats as dependencies.
const IGNORED_TOKENS: [&str; 7] =
    ["card-id", "card-ids", "card-order", "factory-card", "factory-cards", "factory-orchestrator",
     "factory-inbox"];

fn is_word(c: char) -> bool {
    c.is_alphanumeric() || c == '_'
}

fn is_ident(c: char) -> bool {
    c.is_ascii_alphanumeric() || c == '_' || c == '-'
}

/// `\b` at `i` in `s` (string ends count as non-word).
fn boundary(s: &[char], i: usize) -> bool {
    let before = i > 0 && is_word(s[i - 1]);
    let after = i < s.len() && is_word(s[i]);
    before != after
}

/// Case-insensitive literal at `i` in `low` (already ASCII-lowercased); end index.
fn lit(low: &[char], i: usize, word: &str) -> Option<usize> {
    let w: Vec<char> = word.chars().collect();
    (i + w.len() <= low.len() && low[i..i + w.len()] == w[..]).then_some(i + w.len())
}

/// End of a `\s+` run at `i` (None when there is no whitespace).
fn ws1(s: &[char], i: usize) -> Option<usize> {
    let mut j = i;
    while j < s.len() && s[j].is_whitespace() {
        j += 1;
    }
    (j > i).then_some(j)
}

/// `a\s+b` at `i`.
fn spaced(low: &[char], i: usize, a: &str, b: &str) -> Option<usize> {
    lit(low, i, a).and_then(|e| ws1(low, e)).and_then(|e| lit(low, e, b))
}

/// Keyword ends at `i` for the `finditer` trigger, in regex backtracking order:
/// `DEPENDENCY\s*:|Depends(?:\s+on)?|Dependencies|Chain\s+after|HELD\s+until|Runs?\s+(?:only\s+)?after`,
/// each followed by `\b`. The bare word `dependency` is not a trigger unless a colon follows.
fn trigger_ends(low: &[char], i: usize) -> Vec<usize> {
    let mut ends = Vec::new();
    let mut push = |e: Option<usize>| {
        if let Some(e) = e {
            if boundary(low, e) {
                ends.push(e);
            }
        }
    };
    // "dependency" is a trigger only when followed by a colon (DEPENDENCY: ...).
    // Mid-sentence "dependency order through factory-inbox" must not count.
    if let Some(e) = lit(low, i, "dependency") {
        let mut k = e;
        while k < low.len() && low[k].is_whitespace() {
            k += 1;
        }
        if k < low.len() && low[k] == ':' {
            push(Some(e));
        }
    }
    if let Some(e0) = lit(low, i, "depends") {
        push(ws1(low, e0).and_then(|e| lit(low, e, "on")));
        push(Some(e0));
    }
    push(lit(low, i, "dependencies"));
    push(spaced(low, i, "chain", "after"));
    push(spaced(low, i, "held", "until"));
    for run in ["runs", "run"] {
        if let Some(e) = lit(low, i, run).and_then(|e| ws1(low, e)) {
            push(spaced(low, e, "only", "after"));
            push(lit(low, e, "after"));
        }
    }
    ends
}

/// The line-start fallback trigger:
/// `^(?:DEPENDENCY\s*:|(?:Depends(?:\s+on)?|Dependencies|Chain after|HELD until|run only after)\b)`.
/// The colon branch has no trailing `\b` (a space after `:` is not a word boundary).
fn dependency_header_at_start(low: &[char]) -> Option<usize> {
    let e = lit(low, 0, "dependency")?;
    let mut k = e;
    while k < low.len() && low[k].is_whitespace() {
        k += 1;
    }
    if k < low.len() && low[k] == ':' {
        Some(e)
    } else {
        None
    }
}

fn starts_with_fallback_trigger(low: &[char]) -> bool {
    let mut cands = vec![dependency_header_at_start(low), lit(low, 0, "dependencies")];
    if let Some(e0) = lit(low, 0, "depends") {
        cands.push(ws1(low, e0).and_then(|e| lit(low, e, "on")));
        cands.push(Some(e0));
    }
    cands.push(lit(low, 0, "chain after"));
    cands.push(lit(low, 0, "held until"));
    cands.push(lit(low, 0, "run only after"));
    cands.into_iter().flatten().any(|e| boundary(low, e))
}

/// Longest `prefix<ident run>` at `i` that ends on a `\b`, with at least
/// `min_tail` chars after the prefix (Python's greedy run, then backtracking).
fn ident_token(t: &[char], i: usize, prefix: &str, digits_first: bool) -> Option<usize> {
    let p: Vec<char> = prefix.chars().collect();
    if i + p.len() > t.len() || t[i..i + p.len()] != p[..] {
        return None;
    }
    let start = i + p.len();
    // At least one char after the prefix; for `card-` that char is a digit,
    // and backtracking never drops below it.
    let min_end = start + 1;
    if digits_first && !t.get(start).is_some_and(|c| c.is_ascii_digit()) {
        return None;
    }
    let mut j = start;
    while j < t.len() && is_ident(t[j]) {
        j += 1;
    }
    if j < min_end {
        return None;
    }
    let mut e = j;
    while e >= min_end {
        if boundary(t, e) {
            return Some(e);
        }
        e -= 1;
    }
    None
}

/// `re.findall(r"\b(?:factory-[a-zA-Z0-9_-]+|card-\d+[a-zA-Z0-9_-]*)\b", t)`.
pub fn find_card_tokens(t: &[char]) -> Vec<String> {
    let mut out = Vec::new();
    let mut i = 0;
    while i < t.len() {
        if i == 0 || !is_word(t[i - 1]) {
            let end = ident_token(t, i, "factory-", false).or_else(|| ident_token(t, i, "card-", true));
            if let Some(e) = end {
                out.push(t[i..e].iter().collect());
                i = e;
                continue;
            }
        }
        i += 1;
    }
    out
}

/// Dependency tokens on one stripped header line: the `finditer` trigger,
/// then `[:\s]*([^.\n]+)` up to the first `.`.
fn trigger_tokens(s: &[char], low: &[char]) -> Vec<String> {
    let mut out = Vec::new();
    let mut i = 0;
    while i < s.len() {
        let mut matched = None;
        for e in trigger_ends(low, i) {
            let mut k = e;
            while k < s.len() && (s[k] == ':' || s[k].is_whitespace()) {
                k += 1;
            }
            let dot = (k..s.len()).find(|&j| s[j] == '.').unwrap_or(s.len());
            if dot > k {
                matched = Some((k, dot));
                break;
            }
            if k > e {
                // `[:\s]*` gives one char back to the group: no tokens in it.
                matched = Some((k, k));
                break;
            }
        }
        match matched {
            Some((a, b)) => {
                out.extend(find_card_tokens(&s[a..b]));
                i = b.max(i + 1);
            }
            None => i += 1,
        }
    }
    out
}

/// `stripped` starts a body section: `^(?:Build|Acceptance|Files|Source to read|\d+\.)\b`.
fn is_body_start(s: &[char], low: &[char]) -> bool {
    for w in ["build", "acceptance", "files", "source to read"] {
        if lit(low, 0, w).is_some_and(|e| boundary(s, e)) {
            return true;
        }
    }
    let d = s.iter().take_while(|c| c.is_ascii_digit()).count();
    d > 0 && s.get(d) == Some(&'.') && boundary(s, d + 1)
}

/// `^[#\s]*Order:\s*(\d+)`.
fn header_order(s: &[char], low: &[char]) -> Option<u64> {
    let mut i = 0;
    while i < s.len() && (s[i] == '#' || s[i].is_whitespace()) {
        i += 1;
    }
    let mut i = lit(low, i, "order:")?;
    while i < s.len() && s[i].is_whitespace() {
        i += 1;
    }
    let digits: String = s[i..].iter().take_while(|c| c.is_ascii_digit()).collect();
    if digits.is_empty() {
        return None;
    }
    Some(digits.parse().unwrap_or(u64::MAX))
}

/// First number in the card name (`re.search(r"(\d+)", card)`).
fn name_order(card: &str) -> u64 {
    let digits: String = card
        .chars()
        .skip_while(|c| !c.is_ascii_digit())
        .take_while(|c| c.is_ascii_digit())
        .collect();
    if digits.is_empty() {
        DEFAULT_ORDER
    } else {
        digits.parse().unwrap_or(u64::MAX)
    }
}

/// Primary engine from the first 30 lines of a task file:
/// `Engine: <primary>` or `Engine: <primary> (fallback: <any>).`
/// (`_ENGINE_LINE_RE` in `factory/runner/auto_recovery.py`).  The fallback in
/// the parenthetical is never returned.  Lowercased; None when absent.
pub fn parse_engine_line(content: &str) -> Option<String> {
    for line in content.split('\n').take(30) {
        let chars: Vec<char> = line.chars().collect();
        let low: Vec<char> = chars.iter().map(|c| c.to_ascii_lowercase()).collect();
        let mut i = 0;
        while i < low.len() {
            let word_start = i == 0 || !is_word(low[i - 1]);
            let matches = word_start
                && i + 7 <= low.len()
                && low[i..i + 7] == ['e', 'n', 'g', 'i', 'n', 'e', ':'];
            if !matches {
                i += 1;
                continue;
            }
            let mut j = i + 7;
            while j < low.len() && low[j].is_whitespace() {
                j += 1;
            }
            let start = j;
            while j < low.len() && (low[j].is_ascii_alphanumeric() || low[j] == '_' || low[j] == '-') {
                j += 1;
            }
            if j > start && low[start].is_ascii_alphabetic() {
                return Some(low[start..j].iter().collect());
            }
            i = j;
        }
    }
    None
}

/// `parse_card_metadata(card, content)`: `(order, depends)`.
pub fn parse_card_metadata(card: &str, content: &str) -> (u64, Vec<String>) {
    let mut order = name_order(card);
    let mut depends: Vec<String> = Vec::new();
    let add = |depends: &mut Vec<String>, tok: String| {
        if IGNORED_TOKENS.contains(&tok.to_ascii_lowercase().as_str()) {
            return;
        }
        if tok != card && !depends.contains(&tok) {
            depends.push(tok);
        }
    };
    for line in content.split('\n').map(|l| l.strip_suffix('\r').unwrap_or(l)).take(30) {
        let s: Vec<char> = line.trim().chars().collect();
        if s.is_empty() {
            continue;
        }
        let low: Vec<char> = s.iter().map(|c| c.to_ascii_lowercase()).collect();
        if is_body_start(&s, &low) {
            break;
        }
        if let Some(o) = header_order(&s, &low) {
            order = o;
        }
        for tok in trigger_tokens(&s, &low) {
            add(&mut depends, tok);
        }
        if depends.is_empty() && starts_with_fallback_trigger(&low) {
            for tok in find_card_tokens(&s) {
                add(&mut depends, tok);
            }
        }
    }
    (order, depends)
}

/// `first_line.upper().startswith("# SUPERSEDED")`.
pub fn is_superseded(content: &str) -> bool {
    let first = content.split('\n').next().unwrap_or("");
    first.to_uppercase().starts_with("# SUPERSEDED")
}

/// Visible (non-dot) file names in `dir`; empty on a missing/unreadable dir.
pub fn visible_file_names(dir: &Path) -> Vec<String> {
    match fs::read_dir(dir) {
        Ok(entries) => entries
            .filter_map(|e| e.ok())
            .map(|e| e.file_name().to_string_lossy().into_owned())
            .filter(|n| !n.starts_with('.'))
            .collect(),
        Err(_) => Vec::new(),
    }
}

/// The dispatcher's cards: `tasks/factory-*.md`, minus `*.claude-review.md` and the intake
/// gate's `*.locks-needed.md` lists.
pub fn load_specs(tasks_dir: &Path) -> BTreeMap<String, CardSpec> {
    let mut specs = BTreeMap::new();
    for name in visible_file_names(tasks_dir) {
        if !name.starts_with("factory-")
            || name.ends_with(".claude-review.md")
            || name.ends_with(".locks-needed.md")
        {
            continue;
        }
        let Some(card) = name.strip_suffix(".md") else { continue };
        let Ok(bytes) = fs::read(tasks_dir.join(&name)) else { continue };
        let content = String::from_utf8_lossy(&bytes);
        let (order, depends) = parse_card_metadata(card, &content);
        specs.insert(card.to_string(), CardSpec { order, depends, superseded: is_superseded(&content), engine: parse_engine_line(&content) });
    }
    specs
}

/// `is_dep_merged(dep, merged_cards)`: exact, or short-prefix / full-name pairs.
pub fn is_dep_merged(dep: &str, merged: &BTreeSet<String>) -> bool {
    let d = dep.strip_prefix("card/").unwrap_or(dep);
    if merged.contains(d) || merged.contains(dep) {
        return true;
    }
    merged.iter().any(|m| {
        let c = m.strip_prefix("card/").unwrap_or(m);
        c == d || c.starts_with(&format!("{d}-")) || d.starts_with(&format!("{c}-"))
    })
}

/// Card names with a `<card><suffix>` file in `dir` (dotfiles skipped).
pub fn suffix_markers(dir: &Path, suffix: &str) -> BTreeSet<String> {
    visible_file_names(dir)
        .into_iter()
        .filter_map(|n| n.strip_suffix(suffix).filter(|c| !c.is_empty()).map(str::to_string))
        .collect()
}

/// `glob(scripts_dir/fj-<card>-*-r1.sh)` is non-empty.
pub fn has_r1_wrapper(card: &str, wrappers: &BTreeSet<String>) -> bool {
    let prefix = format!("fj-{card}-");
    wrappers
        .iter()
        .any(|w| w.len() >= prefix.len() + "-r1.sh".len() && w.starts_with(&prefix) && w.ends_with("-r1.sh"))
}

/// `fj-*-r1.sh` wrapper names in `scripts_dir` (the only ones `has_r1_wrapper` reads).
pub fn r1_wrappers(scripts_dir: &Path) -> BTreeSet<String> {
    visible_file_names(scripts_dir)
        .into_iter()
        .filter(|n| n.starts_with("fj-") && n.ends_with("-r1.sh"))
        .collect()
}

/// Leading `factory-<ident>` token with trailing `-` trimmed:
/// `(factory-[A-Za-z0-9_-]*[A-Za-z0-9_])`.
fn leading_card(s: &str) -> Option<String> {
    let rest = s.strip_prefix("factory-")?;
    let run: String = rest.chars().take_while(|&c| is_ident(c)).collect();
    let run = run.trim_end_matches('-');
    (!run.is_empty()).then(|| format!("factory-{run}"))
}

/// Strip a case-insensitive ASCII prefix.
fn strip_ci<'a>(s: &'a str, prefix: &str) -> Option<&'a str> {
    (s.len() >= prefix.len() && s.is_char_boundary(prefix.len()) && s[..prefix.len()].eq_ignore_ascii_case(prefix))
        .then(|| &s[prefix.len()..])
}

/// `Merge pull request #\d+ from (\S+)`: the source ref (`user/branch`).
fn pr_source(subject: &str) -> Option<&str> {
    let mut from = 0;
    while let Some(pos) = subject[from..].find("Merge pull request #") {
        let after = &subject[from + pos + "Merge pull request #".len()..];
        let digits = after.chars().take_while(|c| c.is_ascii_digit()).count();
        if digits > 0 {
            if let Some(rest) = after[digits..].strip_prefix(" from ") {
                let src: &str = rest.split(char::is_whitespace).next().unwrap_or("");
                if !src.is_empty() {
                    return Some(src);
                }
            }
        }
        from += pos + 1;
    }
    None
}

/// Card named by a `card/` merge subject (the pre-factory-96 rules):
/// `Merge pull request #\d+ from \S+/card/([a-zA-Z0-9_-]+)` and
/// `Merge branch 'card/([a-zA-Z0-9_-]+)'`.
fn card_branch_merges(subject: &str) -> Vec<String> {
    let mut out = Vec::new();
    if let Some(src) = pr_source(subject) {
        // `\S+` is greedy: the last `/card/` with a non-empty run after it wins.
        let mut idx = src.len();
        while let Some(p) = src[..idx].rfind("/card/") {
            let run: String = src[p + 6..].chars().take_while(|&c| is_ident(c)).collect();
            if p > 0 && !run.is_empty() {
                out.push(run);
                break;
            }
            idx = p;
        }
    }
    let mut from = 0;
    while let Some(pos) = subject[from..].find("Merge branch 'card/") {
        let start = from + pos + "Merge branch 'card/".len();
        let run: String = subject[start..].chars().take_while(|&c| is_ident(c)).collect();
        if !run.is_empty() && subject[start + run.len()..].starts_with('\'') {
            out.push(run);
            break;
        }
        from = start;
    }
    out
}

/// Cards named by one merge commit (`subject`, then body lines).
///
/// * `card/<card>` merges: the subject rules above (body ignored).
/// * Other PR merges (`direct/...`): the branch's last path segment when it is
///   a `factory-...` card id; the PR title (first non-empty body line) when it
///   starts with `direct: factory-<id>` (prefix required); a `Card: factory-<id>` body line.
///   Prose mentions (`replaces factory-88`) never count.
pub fn merge_commit_cards(subject: &str, body: &str) -> Vec<String> {
    let mut out = card_branch_merges(subject);
    if !out.is_empty() {
        return out;
    }
    let Some(src) = pr_source(subject) else { return out };
    if let Some(seg) = src.rsplit('/').next() {
        // `factory-[A-Za-z0-9_-]+` (fullmatch)
        if seg.len() > "factory-".len() && seg.starts_with("factory-") && seg.chars().all(is_ident) {
            out.push(seg.to_string());
        }
    }
    let mut lines = body.lines().map(str::trim).filter(|l| !l.is_empty());
    if let Some(title) = lines.next() {
        // The `direct:` prefix is required: a `factory-56a follow-up: ...`
        // title must not mark 56a merged.
        if let Some(t) = strip_ci(title, "direct:") {
            out.extend(leading_card(t.trim_start()));
        }
    }
    for line in body.lines().map(str::trim) {
        if let Some(rest) = strip_ci(line, "card:") {
            out.extend(leading_card(rest.trim_start()));
        }
    }
    out
}

/// Record separator in `git log --format=%x1e%s%n%b`.
pub const RECORD_SEP: char = '\u{1e}';

/// Parse `git log --merges` output.  With record separators each record is
/// `subject\nbody`; without, every line is a subject (the old `%s` format).
pub fn parse_merge_log(stdout: &str) -> BTreeSet<String> {
    let mut merged = BTreeSet::new();
    if stdout.contains(RECORD_SEP) {
        for rec in stdout.split(RECORD_SEP) {
            let (subject, body) = rec.split_once('\n').unwrap_or((rec, ""));
            merged.extend(merge_commit_cards(subject, body));
        }
    } else {
        for line in stdout.lines() {
            merged.extend(card_branch_merges(line));
        }
    }
    merged
}

/// `git -C <repo> log --merges --format=%x1e%s%n%b <git_ref>`; empty on failure.
pub fn git_merged_cards(repo: &Path, git_ref: &str) -> BTreeSet<String> {
    let out = Command::new("git")
        .arg("-C")
        .arg(repo)
        .args(["log", "--merges", "--format=%x1e%s%n%b", git_ref])
        .output();
    match out {
        Ok(o) if o.status.success() => parse_merge_log(&String::from_utf8_lossy(&o.stdout)),
        _ => BTreeSet::new(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn deps(content: &str) -> Vec<String> {
        parse_card_metadata("factory-99", content).1
    }

    fn set(v: &[&str]) -> BTreeSet<String> {
        v.iter().map(|s| s.to_string()).collect()
    }

    #[test]
    fn depends_tokens_match_python() {
        assert_eq!(deps("Depends: factory-90-hermes-builder-reliability."), ["factory-90-hermes-builder-reliability"]);
        assert_eq!(deps("# x\nDepends on factory-1, factory-2a-x- and card-12b."), ["factory-1", "factory-2a-x", "card-12b"]);
        assert_eq!(deps("Runs only after factory-5. Also factory-6"), ["factory-5"]);
        assert_eq!(deps("Chain after factory-7/factory-8"), ["factory-7", "factory-8"]);
        // fallback: the first group ends at '.', tokens after it count at line start
        assert_eq!(deps("Depends on (see). factory-12"), ["factory-12"]);
        assert_eq!(deps("Depends: factory-card, factory-99, card-x"), Vec::<String>::new());
        assert_eq!(deps("Build\nDepends: factory-1"), Vec::<String>::new());
        assert_eq!(deps("1.x\nDepends: factory-1"), Vec::<String>::new());
        assert_eq!(deps("1. step\nDepends: factory-1"), ["factory-1"]);
        assert_eq!(deps("Builder notes\nDepends: factory-1"), ["factory-1"]);
        assert_eq!(deps("Independent of factory-1"), Vec::<String>::new());
        assert_eq!(deps("Engine: claude. Depends: Factory-1 factory-2"), ["factory-2"]);
        // prose "dependency order through factory-inbox" is not a Depends line
        assert_eq!(
            deps(
                "Depends: factory-134-intake-plan-claude.\nHold or supersede the parent and enqueue the children in dependency order through factory-inbox only (release plus order listed)."
            ),
            ["factory-134-intake-plan-claude"]
        );
        assert_eq!(deps("Depends: factory-inbox, factory-1"), ["factory-1"]);
        assert_eq!(deps("DEPENDENCY: factory-3"), ["factory-3"]);
        // line-start fallback: first group ends at '.', tokens after the period still count
        assert_eq!(deps("DEPENDENCY: see notes. factory-3"), ["factory-3"]);
    }

    #[test]
    fn order_header_and_name() {
        assert_eq!(parse_card_metadata("factory-56b-x", "").0, 56);
        assert_eq!(parse_card_metadata("factory-x", "").0, DEFAULT_ORDER);
        assert_eq!(parse_card_metadata("factory-56b", "## Order: 7\n").0, 7);
    }

    #[test]
    fn engine_line_parses_primary_only() {
        assert_eq!(parse_engine_line("Engine: hermes (fallback: agy)."), Some("hermes".to_string()));
        assert_eq!(parse_engine_line("Engine: hermes (fallback: claude)."), Some("hermes".to_string()));
        assert_eq!(parse_engine_line("Engine: hermes."), Some("hermes".to_string()));
        assert_eq!(parse_engine_line("Engine: claude (fallback: agy)."), Some("claude".to_string()));
        assert_eq!(parse_engine_line("Engine: hermes (local)."), Some("hermes".to_string()));
        assert_eq!(parse_engine_line("no engine line"), None);
        assert_eq!(parse_engine_line("Engine: ."), None);
        assert_eq!(parse_engine_line("engine: hermes"), Some("hermes".to_string()));
        // first 30 lines only
        let many = (1..=40).map(|i| format!("line {i}")).collect::<Vec<_>>().join("\n");
        assert_eq!(parse_engine_line(&many), None);
    }

    #[test]
    fn superseded_first_line_only() {
        assert!(is_superseded("# superseded by factory-2\n"));
        assert!(!is_superseded("# factory-1\n# SUPERSEDED\n"));
        assert!(!is_superseded(" # SUPERSEDED"));
    }

    #[test]
    fn dep_merged_prefix_pairs() {
        let m = set(&["factory-90"]);
        assert!(is_dep_merged("factory-90-hermes-builder-reliability", &m));
        assert!(!is_dep_merged("factory-9", &m));
        assert!(is_dep_merged("card/factory-90", &m));
    }

    #[test]
    fn merge_log_card_and_direct() {
        let log = "\u{1e}Merge pull request #124 from u/direct/hermes-builder-reliability\ndirect: factory-90 Hermes builder profile\n\n\
                   \u{1e}Merge pull request #121 from u/direct/hermes-default-engine\ndirect: default builder (replaces factory-88)\n\n\
                   \u{1e}Merge pull request #139 from u/card/factory-95-x\nfactory-95-x\n\n\
                   \u{1e}Merge pull request #7 from u/direct/factory-70-fix\nfix\nCard: factory-71\n\n\
                   \u{1e}Merge pull request #8 from u/direct/followup\nfactory-56a follow-up: tweak\n\n\
                   \u{1e}Merge branch 'card/factory-3' into main\n\n";
        assert_eq!(parse_merge_log(log), set(&["factory-3", "factory-70-fix", "factory-71", "factory-90", "factory-95-x"]));
        // old %s-only format: card/ subjects only
        assert_eq!(parse_merge_log("Merge pull request #1 from u/card/factory-1\nMerge pull request #2 from u/direct/x\n"), set(&["factory-1"]));
    }

    #[test]
    fn r1_wrapper_glob() {
        let w = set(&["fj-factory-1-claude-r1.sh", "fj-factory-2-r1.sh", "fj-factory-3-claude-r2.sh"]);
        assert!(has_r1_wrapper("factory-1", &w));
        assert!(!has_r1_wrapper("factory-2", &w));
        assert!(!has_r1_wrapper("factory-3", &w));
    }
}
