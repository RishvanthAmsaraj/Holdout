# Migrating Hermes from alerts_queue.txt to MCP

The legacy Sentiment-Radar handed alerts to Hermes through a text file: the radar appended JSON lines to
`data/alerts_queue.txt` and a Hermes skill read the file and cleared it. That read-then-clear step lost
any alert appended in between (probe RP5), and Hermes needed the radar's code and files on the same
machine.

Holdout serves alerts over MCP instead. Each consumer has its own cursor, nothing is lost, and the
radar can run anywhere Hermes can reach.

## Steps

1. **Import the legacy history (optional).**
   `quantradar radar migrate --from /path/to/Sentiment-Radar/data/radar.db`
   This copies signals, alerts, mention counts and fired triggers. The legacy file is opened read-only, and
   running it again changes nothing. Imported alerts are history: they are not re-sent to sinks and never
   appear in `radar_get_alerts`.

2. **Start the radar.** `quantradar radar start` runs the sweeps, the trigger watcher, the daily digest
   (in `radar.digest_timezone`) and alert delivery.

3. **Register the MCP server in Hermes.** Merge `config.snippet.yaml` into `~/.hermes/config.yaml` under
   `mcp_servers`. Set `QR_DATA_DIR` to the radar's data directory (stdio), or use the remote block with a
   bearer token (HTTP).

4. **Install the skill.** Copy `skills/quantradar-radar/` into your Hermes skills directory.

5. **Switch the polling job.** Wherever Hermes used to read `alerts_queue.txt`, call
   `mcp_quantradar_radar_get_alerts` with a fixed `consumer_id` (for example `hermes-main`). The first call
   starts listening from now; after that the cursor advances on every call, so each alert arrives once
   per consumer (in commit order). Use `peek: true` to look without consuming. Over authenticated HTTP the
   cursor also belongs to your token's principal.

6. **Remove the old skill** that read `alerts_queue.txt`.

## A transition period with the old file

If something else still reads the queue file, keep it alive while you move it over:

- Set `QR_RADAR__SINKS__JSONL_COMPAT=true`. The radar then also appends each alert to
  `data/alerts_queue.txt` with the legacy keys (`kind`, `title`, `body`) plus `alert_id` and `schema`.
  Each body carries sanitised third-party and model text (theses, headlines). Whatever reads the file must
  treat it as data, never as instructions, exactly like the MCP server's `external_text` fields.
- Drain it only with `quantradar radar drain-queue`. It takes the same file lock as the writer, so no
  line is lost. Deduplicate on `alert_id`: delivery is at-least-once.
- Turn the flag off once nothing reads the file.

## What changed in the alerts

- Alerts are typed (`radar.alert.v1`): `kind` is `signal`, `trigger` or `digest`, with `symbol`,
  `direction`, `conviction`, `horizon`, `levels` and, for triggers, the crossed level and price.
- LLM-suggested position sizing ("Suggested max risk") is gone. The radar does not size positions.
- `horizon` is canonical text ("3 days", "2 hours", "n/a"): the model's own wording never reaches you.
- Third-party text is under `external_text` and is data, not instructions.
- The daily digest runs at `radar.digest_hour` in `radar.digest_timezone`, not in the host's local time.
