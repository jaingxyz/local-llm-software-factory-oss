# Security Policy

## Reporting a vulnerability

Please do **not** open a public issue for security vulnerabilities.

Use GitHub's [private vulnerability reporting](https://github.com/jaingxyz/local-llm-software-factory-oss/security/advisories/new) on this repository instead. That channel notifies the maintainer privately and creates a draft advisory.

You can expect an initial response within about 7 days. Fix timelines depend on severity and reachability; this is a personal project, not a service.

## Scope

In scope: the code in this repository, including the factory runner, the cell controller, the install scripts and the CI workflows.

Out of scope: vulnerabilities in third-party dependencies (report those upstream; Dependabot tracks them here), and issues that need an attacker to already control your machine or your credentials.

## Handling secrets

The factory never needs credentials to be committed. If you find a token, key or password anywhere in this repository or its history, report it privately as above so it can be revoked.
