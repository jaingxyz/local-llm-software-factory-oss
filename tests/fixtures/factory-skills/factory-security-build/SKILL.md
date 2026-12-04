---
name: factory-security-build
description: "Security rules for code that handles input, secrets, authentication, permissions, files, subprocesses or network calls. Use when a card touches credentials, tokens, sandboxing, parsing untrusted data, access control or leak checks."
license: MIT
metadata:
  author: the maintainer
  version: "1.0.1"
  kind: spoke
  role: builder
  sources: agent-skills-addy, general-practice
  trigger-keywords: (?<!\w)(?:untrusted|user input|auth(?:entic\w*|oriz\w*|n|z)?|secrets?|tokens?|credentials?|passwords?|sanitiz\w*|leaks?|gitleaks|trufflehog|permissions?|sandbox\w*|crypto\w*|injection|ssrf|xss|csrf|encrypt\w*)(?!\w)
  trigger-files: (auth|secret|credential|token|security|sandbox)[^/]*\.(py|rs|sh|js|ts)$
---
# factory-security-build (test fixture)

Placeholder text so the factory's tests can exercise routing and budgets without the real skills.
