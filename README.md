# pi-ops

`health_check.py` runs on the Pi every five minutes (`pi-ops-health.timer`; the unit files are in pi-config `systemd/`). It checks
what no service can report about itself: memory, swap, disk space, a disk that stops answering, temperature, under-voltage, processes killed for memory, that the
main services are up and listening, and the size of the Claude transcripts and of its own readings. The live checkout is `~/pi-ops`.

- **Where a finding goes:** each one due is an error to the ops responder (health `responder/README.md`) as `pi/pi-ops-health`; a
  temperature WARN and a disk stall are occurrences, since one warm reading or one check of heavy small writes is ordinary. A check that could not run is an error of its own.
- **How often:** a finding is sent when it begins, when it worsens and, while it lasts, once per `cooldown_minutes` (a day). One that
  clears and returns is sent again, which is how the responder counts dips across a line. New out-of-memory kills, new under-voltage,
  disk stalls and critical heat are sent on every check (`EVERY_TIME`).
- **What it carries:** a memory finding lists what holds the memory; a temperature finding lists the units and Claude sessions that
  used the most CPU since the check before, in average cores (4 is the whole board); a check whose command timed out lists
  the processes waiting on the disk at that moment.
- **A disk stall** is the disk `/` is on being busy for `disk_stall_busy_pct` of the time since the last check while moving
  less than `disk_stall_mb_s` MB/s, from `/proc/diskstats`. The two limits are estimates, not measured on the Pi: every
  reading goes into the readings file as `disk_busy_pct` and `disk_mb_s`, which is what to set them from.
- **Limits** are in `config.json`.
- **Readings:** every check appends one line to `~/data/metrics/health_metrics.jsonl`, with the same CPU list under `cpu`, so a hot
  spell can be read back later. `logrotate/claude-services` starts a new file each month and keeps 36, compressed. A file past
  the log size limits means the rotation stopped.
- `mcp_server.py` serves the same checks to sessions as the `pi-ops` tools.

`sudo bash setup.sh` installs it. Look without reporting: `.venv/bin/python health_check.py --verbose --dry-run`.
Tests: `.venv/bin/python -m unittest test_health_check`.
