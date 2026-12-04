"""Keep building when GitHub is down (factory-94).

* ``github``  - classify gh/git failures as github-unavailable (auth / network), redact secrets,
                shared outage state with one needs-action ping per outage.
* ``markers`` - durable ``<card>.pending-publish`` markers for work that could not be published.
* ``retrier`` - the publish retrier cron: push, open missing PRs, run factory-merge-pr.sh in queue order.

CLI: ``python -m factory.publish {classify,job-fail,retry,status}``; see docs/github-outage.md.
"""
