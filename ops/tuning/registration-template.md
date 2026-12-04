# qwen-lora — Cron registration template (proposed patch)

This file is a PROPOSED PATCH — it is NOT applied to any live `~/.hermes`
configuration. It documents how to register the weekly QLoRA fine-tuning
cron job in Hermes when approved.

- **Feature flag:** `qwen_lora` in `config/factory-flags.yaml` (default: `off`)
- **Schedule:** Weekly overnight (Saturday ~01:00 PT, `0 1 * * 6`)
- **Hermes cron convention:**
  `hermes cron create --script` requires a bare filename placed directly
  under `~/.hermes/scripts/`, with no arguments passed. With `--no-agent`,
  Hermes delivers this script's stdout verbatim (empty stdout = silent).

## Registration Steps (do NOT run until approved by the maintainer)

1. Copy the wrapper to `~/.hermes/scripts/`:
   ```bash
   cp ops/tuning/lora-cron-wrapper.sh ~/.hermes/scripts/
   ```

2. Register the weekly cron job:
   ```bash
   hermes cron create \
     --name "qwen-lora-weekly" \
     --cron "0 1 * * 6" \
     --no-agent \
     --script "lora-cron-wrapper.sh" \
     --deliver local
   ```

3. Verification:
   ```bash
   hermes cron list
   ```
