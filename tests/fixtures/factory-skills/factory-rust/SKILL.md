---
name: factory-rust
description: "Rust rules for the factory's Rust core and other Rust crates: formatting, clippy, error handling without unwrap, unsafe discipline, async and lock hygiene, and parity tests where Rust mirrors Python behavior. Use when a card touches .rs files or Cargo.toml."
license: MIT
metadata:
  author: the maintainer
  version: "1.0.1"
  kind: spoke
  role: builder
  sources: factory-lessons
  trigger-keywords: (?<!\w)(?:rust|cargo|crate|clippy|tokio)(?!\w)
  trigger-files: \.rs$|Cargo\.(toml|lock)$
---
# factory-rust (test fixture)

Placeholder text so the factory's tests can exercise routing and budgets without the real skills.
