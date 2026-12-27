# pi-ops

`health_check.py` runs on the Pi every five minutes (`pi-ops-health.timer`; the unit files are in pi-config `systemd/`). It checks
what no service can report about itself: memory, swap, disk, temperature, under-voltage, processes killed for memory, that the
main services are up and listening, and the size of the Claude transcripts and of its own readings. The live checkout is `~/pi-ops`.

- **Where a finding goes:** each one due is an error to the ops responder (health `responder/README.md`) as `pi/pi-ops-health`; a
  temperature WARN is an occurrence, since one warm reading is ordinary. A check that could not run is an error of its own.
- **How often:** a finding is sent when it begins, when it worsens and, while it lasts, once per `cooldown_minutes` (a day). One that
  clears and returns is sent again, which is how the responder counts dips across a line. New out-of-memory kills, new under-voltage
  and critical heat are sent on every check (`EVERY_TIME`).
- **What it carries:** a memory finding lists what holds the memory; a temperature finding lists the units and Claude sessions that
  used the most CPU since the check before, in average cores (4 is the whole board).
- **Limits** are in `config.json`.
- **Readings:** every check appends one line to `~/data/metrics/health_metrics.jsonl`, with the same CPU list under `cpu`, so a hot
  spell can be read back later. `logrotate/claude-services` starts a new file each month and keeps 36, compressed. A file past
  the log size limits means the rotation stopped.
- `mcp_server.py` serves the same checks to sessions as the `pi-ops` tools.

`sudo bash setup.sh` installs it. Look without reporting: `.venv/bin/python health_check.py --verbose --dry-run`.
Tests: `.venv/bin/python -m unittest test_health_check`.
