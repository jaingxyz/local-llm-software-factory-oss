# Model switch procedure

Read this when switching the local model served on port 8000. The Core
rules in `SKILL.md` still apply: never kill port 8000 mid-round, never
host two models at once, and never delete Hermes config or model files.

## Why a separate service label

The running model's LaunchAgent must keep serving until the replacement
is ready. Overwriting that service's plist mid-flight can drop the
listener or leave two models fighting for the port. Give the new model
its own label.

## Order

1. Write a new LaunchAgent plist under a **separate label** for the new
   model. Do not overwrite the running service's plist.
2. Boot out the old service.
3. Wait until the old service is gone (the label is unloaded and nothing
   is still bound to port 8000 from that process).
4. Bootstrap the new service.
5. Verify before releasing a factory hold:
   - `GET /v1/models` on port 8000 returns the expected model.
   - A chat completion on port 8000 succeeds.
6. Keep a rollback script that can boot out the new service and bring
   the previous label back.

If verification fails, run the rollback script and leave the hold in
place until the previous model is serving again.

## Memory gate

Before a local-model round or a switch, confirm at least 12 GB or 25%
of memory is free.
