---
name: factory-ops
description: "Rules for shell scripts, launchd agents, Ansible, Kubernetes manifests, Dockerfiles and GitHub Actions workflows: idempotent, validated offline, least privilege, no live changes. Use when a card touches .sh, plist, ansible, k8s/helm, Docker or .github/workflows files."
license: MIT
metadata:
  author: the maintainer
  version: "1.0.1"
  kind: spoke
  role: builder
  sources: agent-skills-addy, general-practice, factory-lessons
  trigger-keywords: (?<!\w)(?:ansible|launchd|launchagents?|plist|shell script|bash|kubernetes|k8s|helm|kubectl|docker|dockerfile|github actions?|cron|systemd)(?!\w)
  trigger-files: \.sh$|\.plist$|\.github/workflows/|(^|/)ansible/|Dockerfile|(^|/)(k8s|deploy|helm)/
---
# factory-ops (test fixture)

Placeholder text so the factory's tests can exercise routing and budgets without the real skills.
