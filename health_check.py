#!/usr/bin/env python3
"""
Pi health checker — runs its checks and prints WARN/CRIT findings, which land in the
journal under systemd (journalctl -u pi-ops-health). Its one dependency is the ops-report package
(requirements.txt), installed into .venv by setup.sh.

Usage:
    .venv/bin/python health_check.py              # Normal: print WARN/CRIT findings only
    .venv/bin/python health_check.py --verbose    # Print all results
    .venv/bin/python health_check.py --dry-run    # Show findings without touching the cooldown state
"""

import argparse
import json
import os
import re
import subprocess
import time
import traceback
import urllib.request
from datetime import datetime
from pathlib import Path

import ops_report as ops

SCRIPT_DIR = Path(__file__).resolve().parent
CONFIG = json.loads((SCRIPT_DIR / "config.json").read_text())

METRICS_FILE = Path.home() / "data" / "metrics" / "health_metrics.jsonl"

# ---------------------------------------------------------------------------
# Severity levels
# ---------------------------------------------------------------------------
OK, WARN, CRIT = "OK", "WARN", "CRIT"
# A check that could not run at all. It is not a finding about the Pi, so it bypasses the alert cooldown
# and the state file: check_failed() reports it to the ops responder as an error the moment it happens.
ERROR = "ERROR"

# Set by main() on a real run. Off under --dry-run and when mcp_server.py imports the checks, so neither
# files errors as pi-ops-health.
REPORT = False

def result(name, severity, detail=""):
    return {"name": name, "severity": severity, "detail": detail}


def waiting_on_disk(proc=Path("/proc"), limit=12):
    """The processes blocked on the disk right now (state D), with their cgroup: what a command that timed out was
    queued behind. Kernel threads are left out, since they only carry out what a process wrote."""
    out = []
    for d in proc.glob("[0-9]*"):
        try:
            state = (d / "stat").read_text().rsplit(")", 1)[1].split()[0]
            args = (d / "cmdline").read_text().replace("\0", " ").strip()
            if state == "D" and args:
                out.append(f"{d.name} {args[:160]} [{(d / 'cgroup').read_text().strip().rsplit('/', 1)[-1]}]")
        except (OSError, IndexError):
            continue   # it exited while being read
    return out[:limit]


def check_failed(name, e):
    """The check itself raised: an error to the ops responder, with its stack and, for a command that timed out, what
    was waiting on the disk."""
    if REPORT:
        context = {"check": name}
        if isinstance(e, subprocess.TimeoutExpired):
            context["waiting_on_disk"] = waiting_on_disk()
        ops.report(f"check {name} failed: {type(e).__name__}: {e}", context=context, stack=traceback.format_exc())
    return result(name, ERROR, f"check failed: {e}")

# ---------------------------------------------------------------------------
# Check implementations
# ---------------------------------------------------------------------------

UNIT_GRACE_S = 30  # pull-repos restarts a unit on every push to its repo; stop+start takes ~1 s


def _unit_state(svc):
    return subprocess.run(
        ["systemctl", "is-active", svc], capture_output=True, text=True, timeout=5
    ).stdout.strip()


def check_services():
    """Check systemctl is-active for each configured service.

    A unit found in any state but active is read again every 2 s for up to UNIT_GRACE_S before it
    is reported: a deliberate restart (pull-repos after a push, a deploy) passes through
    deactivating/inactive/activating, and a tick landing in that second is not an outage. A unit
    still not active past the grace is reported with the state it is stuck in."""
    results = []
    for svc in CONFIG["services"]:
        try:
            state = _unit_state(svc)
            deadline = time.time() + UNIT_GRACE_S
            while state != "active" and time.time() < deadline:
                time.sleep(2)
                state = _unit_state(svc)
        except Exception as e:
            results.append(check_failed(f"svc:{svc}", e))
            continue

        if state == "active":
            results.append(result(f"svc:{svc}", OK, "active"))
        elif state == "activating":
            results.append(result(f"svc:{svc}", WARN, f"activating after {UNIT_GRACE_S} s"))
        else:
            results.append(result(f"svc:{svc}", CRIT, f"{state} after {UNIT_GRACE_S} s"))
    return results


def check_memory():
    """Check available memory from /proc/meminfo."""
    info = {}
    with open("/proc/meminfo") as f:
        for line in f:
            parts = line.split()
            if parts[0].rstrip(":") in ("MemTotal", "MemAvailable"):
                info[parts[0].rstrip(":")] = int(parts[1])  # kB

    avail_mb = info.get("MemAvailable", 0) / 1024
    total_mb = info.get("MemTotal", 0) / 1024
    detail = f"{avail_mb:.0f} MB free / {total_mb:.0f} MB total"

    t = CONFIG["thresholds"]
    if avail_mb < t["mem_crit_mb"]:
        return [result("memory", CRIT, detail)]
    elif avail_mb < t["mem_warn_mb"]:
        return [result("memory", WARN, detail)]
    return [result("memory", OK, detail)]


def check_swap():
    """Check swap usage from /proc/meminfo."""
    info = {}
    with open("/proc/meminfo") as f:
        for line in f:
            parts = line.split()
            if parts[0].rstrip(":") in ("SwapTotal", "SwapFree"):
                info[parts[0].rstrip(":")] = int(parts[1])  # kB

    total = info.get("SwapTotal", 0)
    free = info.get("SwapFree", 0)
    if total == 0:
        return [result("swap", OK, "no swap configured")]

    used_pct = ((total - free) / total) * 100
    detail = f"{used_pct:.1f}% used ({(total - free) / 1024:.0f} / {total / 1024:.0f} MB)"

    t = CONFIG["thresholds"]
    if used_pct > t["swap_crit_pct"]:
        return [result("swap", CRIT, detail)]
    elif used_pct > t["swap_warn_pct"]:
        return [result("swap", WARN, detail)]
    return [result("swap", OK, detail)]


def _kb(text, key):
    m = re.search(rf"^{key}:\s+(\d+)", text, re.M)
    return int(m.group(1)) if m else 0


def _swap_pages(proc):
    v = dict(line.split() for line in (proc / "vmstat").read_text().splitlines())
    return int(v["pswpin"]), int(v["pswpout"])


def _used_mb(path):
    st = os.statvfs(path)
    return (st.f_blocks - st.f_bfree) * st.f_frsize >> 20


def memory_holders(proc=Path("/proc"), limit=12, sample_s=1.0, tmp="/tmp"):
    """What holds the Pi's memory now: the context of a swap or memory finding.

    By the time anyone looks, the sessions may be parked and the holders gone. Swap and anonymous
    resident memory are summed per cgroup (a systemd unit, or one Claude session) and listed for the
    largest processes, by name and script only, since a full command line can carry a secret. Pages
    moving in and out over sample_s tell cold swap (0) from thrashing. /tmp is a tmpfs, so its files
    are memory and swap that no process is charged for; deleted files still held open count too."""
    groups, procs = {}, []
    for d in proc.iterdir():
        if not d.name.isdigit():
            continue
        try:
            status = (d / "status").read_text()
            args = (d / "cmdline").read_text(errors="replace").split("\0")
            cgroup = (d / "cgroup").read_text().strip().rsplit("/", 1)[-1] or "/"
        except OSError:
            continue  # exited while listing
        swap, anon = _kb(status, "VmSwap") // 1024, _kb(status, "RssAnon") // 1024
        g = groups.setdefault(cgroup, [0, 0])
        g[0] += swap
        g[1] += anon
        script = next((Path(a).name for a in args[1:] if re.fullmatch(r"\S+\.(js|mjs|cjs|py|sh)", a)), "")
        name = re.search(r"^Name:\s+(.*)$", status, re.M).group(1)
        procs.append((swap, anon, f"{name} {script}".strip(), int(d.name), cgroup))
    before = _swap_pages(proc)
    time.sleep(sample_s)
    after = _swap_pages(proc)

    def line(swap, anon, what):
        return f"{swap} MB swapped, {anon} MB resident: {what}"

    top = sorted(groups.items(), key=lambda kv: -kv[1][0])[:limit]
    return {
        "mem_available_mb": _kb((proc / "meminfo").read_text(), "MemAvailable") // 1024,
        "tmp_used_mb": _used_mb(tmp),
        "swap_pages_in_out": [after[0] - before[0], after[1] - before[1]],
        "by_unit": [line(s, a, g) for g, (s, a) in top],
        "by_process": [line(s, a, f"{n} (pid {pid}, {g})") for s, a, n, pid, g in
                       sorted(procs, reverse=True)[:limit]],
    }


CPU_SEEN = Path(os.path.expanduser("~/data/ops/cpu-seen.json"))
CGROUPS = Path("/sys/fs/cgroup")


def cpu_users(limit=5):
    """The units and Claude sessions that used the most CPU since the last check, most first, each as
    [name, average cores]. A hot reading follows what ran in the minutes before it, which may have ended by the
    time it is read, so this comes from the cgroups' running totals, against the ones the last check left in
    CPU_SEEN. Empty on the first check after a boot. A session that both began and closed in between is not
    seen: its cgroup is gone."""
    used = {}
    for pattern in ("system.slice/*.service", "system.slice/pi-desk.service/s/*", "user.slice/*/*"):
        for d in CGROUPS.glob(pattern):
            try:
                used[d.name] = int(re.search(r"^usage_usec (\d+)", (d / "cpu.stat").read_text(), re.M).group(1))
            except (OSError, AttributeError):
                continue  # closed while listing, or not a cgroup folder
    boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    now = time.monotonic()
    try:
        last = json.loads(CPU_SEEN.read_text())
    except (FileNotFoundError, ValueError):
        last = {}
    if not DRY_RUN and REPORT:
        CPU_SEEN.parent.mkdir(parents=True, exist_ok=True)
        CPU_SEEN.write_text(json.dumps({"boot": boot, "at": now, "used": used}))
    span = now - last.get("at", now)
    if last.get("boot") != boot or span <= 0:
        return []
    cores = {n: (u - min(last["used"].get(n, 0), u)) / 1e6 / span for n, u in used.items()}
    # pi-desk's own total includes its sessions, which are listed by themselves.
    if "pi-desk.service" in cores:
        cores["pi-desk.service"] -= sum(cores[d.name] for d in CGROUPS.glob("system.slice/pi-desk.service/s/*")
                                        if d.name in cores)
    return [[n, round(c, 2)] for n, c in sorted(cores.items(), key=lambda kv: -kv[1])[:limit] if c >= 0.01]


def finding_context(r, cpu=()):
    """What a finding's report carries beside its message. Failing to gather it never costs the finding."""
    if r["name"] == "temperature":
        return {"average_cores_since_last_check": [f"{c}: {n}" for n, c in cpu]}
    if r["name"] not in ("swap", "memory", "oom-kill"):
        return None
    try:
        context = memory_holders()
        if r["name"] == "oom-kill":
            context["killed"] = oom_victims()
        print(json.dumps(context, indent=1))
        return context
    except Exception as e:
        check_failed(f"{r['name']} holders", e)
        return None


def check_disk():
    """Check root filesystem usage."""
    st = os.statvfs("/")
    total = st.f_blocks * st.f_frsize
    free = st.f_bavail * st.f_frsize
    used_pct = ((total - free) / total) * 100
    detail = f"{used_pct:.1f}% used ({(total - free) / (1024**3):.1f} / {total / (1024**3):.1f} GB)"

    t = CONFIG["thresholds"]
    if used_pct > t["disk_crit_pct"]:
        return [result("disk", CRIT, detail)]
    elif used_pct > t["disk_warn_pct"]:
        return [result("disk", WARN, detail)]
    return [result("disk", OK, detail)]


DISK_SEEN = Path(os.path.expanduser("~/data/ops/disk-io-seen"))


def check_disk_stall(proc=Path("/proc"), dev=None):
    """The root disk kept busy since the last check while hardly any data moved: a USB stick that has stopped
    answering, which otherwise shows only as other services' timeouts. Read from the kernel's own counters for
    the device "/" is on, against the last real run's (kept with the boot id and uptime in DISK_SEEN)."""
    try:
        dev = os.stat("/").st_dev if dev is None else dev
        rows = [line.split() for line in (proc / "diskstats").read_text().splitlines()]
        f = next((r for r in rows if r[:2] == [str(os.major(dev)), str(os.minor(dev))]), None)
        if f is None:
            raise LookupError("the device / is on is not in diskstats")
        sectors, busy_ms = int(f[5]) + int(f[9]), int(f[12])
        up = float((proc / "uptime").read_text().split()[0])
        boot = (proc / "sys/kernel/random/boot_id").read_text().strip()
    except Exception as e:
        return [check_failed("disk-stall", e)]
    prev = None
    try:
        b, u, sec, ms = DISK_SEEN.read_text().split()
        prev = (float(u), int(sec), int(ms)) if b == boot else None
    except FileNotFoundError:
        pass
    except Exception as e:
        check_failed("disk-stall last reading", e)
    if REPORT:
        DISK_SEEN.parent.mkdir(parents=True, exist_ok=True)
        DISK_SEEN.write_text(f"{boot} {up} {sectors} {busy_ms}\n")
    if prev is None or up - prev[0] < 60:
        return [result("disk-stall", OK, "no earlier reading to compare with")]
    secs = up - prev[0]
    busy = min(100.0, (busy_ms - prev[2]) % 2**32 / 10 / secs)   # the kernel's counter is 32 bits
    rate = (sectors - prev[1]) * 512 / 1e6 / secs                # diskstats counts 512-byte sectors
    detail = f"busy {busy:.0f}% of {secs:.0f} s, {rate:.2f} MB/s"
    t = CONFIG["thresholds"]
    if busy >= t["disk_stall_busy_pct"] and rate < t["disk_stall_mb_s"]:
        return [result("disk-stall", WARN, detail)]
    return [result("disk-stall", OK, detail)]


def check_temperature():
    """Check CPU temperature via vcgencmd."""
    try:
        out = subprocess.run(
            ["vcgencmd", "measure_temp"],
            capture_output=True, text=True, timeout=5
        )
        # Output: temp=52.0'C
        temp_str = out.stdout.strip().split("=")[1].rstrip("'C")
        temp = float(temp_str)
    except Exception as e:
        return [check_failed("temperature", e)]

    detail = f"{temp:.1f}°C"
    t = CONFIG["thresholds"]
    if temp > t["temp_crit_c"]:
        return [result("temperature", CRIT, detail)]
    elif temp > t["temp_warn_c"]:
        return [result("temperature", WARN, detail)]
    return [result("temperature", OK, detail)]


UNDERVOLT_SEEN = Path(os.path.expanduser("~/data/ops/undervoltage-seen"))
DRY_RUN = False


def check_power():
    """Under-voltage from the supply. The Pi has crashed repeatedly in boots that logged it, and the
    kernel line is the only trace, so each new event is a finding. vcgencmd's sticky bit stays set for
    the rest of the boot, so new events are counted from the kernel log against the count already
    reported (kept per boot id in UNDERVOLT_SEEN)."""
    try:
        thr = int(subprocess.run(["vcgencmd", "get_throttled"], capture_output=True, text=True,
                                 timeout=5).stdout.strip().split("=")[1], 16)
        log = subprocess.run(["journalctl", "-k", "-b", "-q", "--no-pager", "-g", "Undervoltage detected"],
                             capture_output=True, text=True, timeout=15).stdout
        boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except Exception as e:
        return [check_failed("power", e)]
    n = len([ln for ln in log.splitlines() if "Undervoltage detected" in ln])
    seen = 0
    try:
        b, c = UNDERVOLT_SEEN.read_text().split()
        seen = int(c) if b == boot else 0
    except FileNotFoundError:
        pass
    except Exception as e:
        check_failed("power count", e)
    if n > seen and not DRY_RUN:
        UNDERVOLT_SEEN.parent.mkdir(parents=True, exist_ok=True)
        UNDERVOLT_SEEN.write_text(f"{boot} {n}\n")
    if thr & 0x1:
        return [result("power", CRIT, f"under-voltage now (throttled=0x{thr:x}, {n} event(s) this boot)")]
    if n > seen:
        return [result("power", WARN, f"{n - seen} under-voltage event(s) since the last check, {n} this boot")]
    return [result("power", OK, f"throttled=0x{thr:x}")]


OOM_SEEN = Path(os.path.expanduser("~/data/ops/oom-kills-seen"))


def check_oom_kills(proc=Path("/proc")):
    """Processes the kernel killed for memory since the last check: a tool server or a build that dies
    this way leaves no other report. Counted from the kernel's own counter, which includes kills inside
    one session's memory limit, against the count already reported (kept per boot id in OOM_SEEN)."""
    try:
        vmstat = dict(line.split() for line in (proc / "vmstat").read_text().splitlines())
        n = int(vmstat["oom_kill"])
        boot = (proc / "sys/kernel/random/boot_id").read_text().strip()
    except Exception as e:
        return [check_failed("oom-kill", e)]
    seen = 0
    try:
        b, c = OOM_SEEN.read_text().split()
        seen = int(c) if b == boot else 0
    except FileNotFoundError:
        pass
    except Exception as e:
        check_failed("oom-kill count", e)
    if n <= seen:
        return [result("oom-kill", OK, f"{n} this boot")]
    if not DRY_RUN:
        OOM_SEEN.parent.mkdir(parents=True, exist_ok=True)
        OOM_SEEN.write_text(f"{boot} {n}\n")
    return [result("oom-kill", WARN, f"{n - seen} process(es) killed for memory since the last check, {n} this boot")]


def oom_victims(limit=5):
    """The kernel's lines for the latest kills: which process, and which unit or session it was in."""
    log = subprocess.run(["journalctl", "-k", "-b", "-q", "--no-pager", "-g", "oom-kill:|Killed process"],
                         capture_output=True, text=True, timeout=15).stdout
    return [ln[:400] for ln in log.splitlines()[-2 * limit:]]


def check_log_sizes():
    """Check log file sizes."""
    results = []
    t = CONFIG["thresholds"]
    for log_path in CONFIG["log_files"]:
        p = Path(log_path)
        if not p.exists():
            results.append(result(f"log:{p.name}", OK, "file missing (ok)"))
            continue
        size_mb = p.stat().st_size / (1024 * 1024)
        detail = f"{size_mb:.1f} MB"
        if size_mb > t["log_crit_mb"]:
            results.append(result(f"log:{p.name}", CRIT, detail))
        elif size_mb > t["log_warn_mb"]:
            results.append(result(f"log:{p.name}", WARN, detail))
        else:
            results.append(result(f"log:{p.name}", OK, detail))
    return results


PORT_GRACE_S = 30  # a service restarted on purpose takes ~11 s to listen again (data-http)


def _listening():
    return subprocess.run(["ss", "-tlnH"], capture_output=True, text=True, timeout=5).stdout


def _open(port, listening):
    return re.search(rf":{port}\s", listening) is not None


def check_ports():
    """Check that expected ports are listening.

    A port found closed is probed again every 2 s for up to PORT_GRACE_S before it is CRIT: a
    deliberate restart (a deploy) leaves it closed for several seconds, and a single probe landing in
    that window is not an outage. A port that stays closed past the grace is reported as before."""
    results = []
    try:
        listening = _listening()
    except Exception as e:
        return [check_failed("ports", e)]

    for port in CONFIG["ports"]:
        deadline = time.time() + PORT_GRACE_S
        while not _open(port, listening) and time.time() < deadline:
            time.sleep(2)
            try:
                listening = _listening()
            except Exception as e:
                return [check_failed("ports", e)]
        if _open(port, listening):
            results.append(result(f"port:{port}", OK, "listening"))
        else:
            results.append(result(f"port:{port}", CRIT, f"not listening after {PORT_GRACE_S} s"))
    return results


def check_claude_sessions():
    """Check total size of ~/.claude/projects/ directory."""
    projects_dir = Path.home() / ".claude" / "projects"
    if not projects_dir.exists():
        return [result("claude-sessions", OK, "no projects dir")]

    total_bytes = sum(f.stat().st_size for f in projects_dir.rglob("*") if f.is_file())
    total_mb = total_bytes / (1024 * 1024)
    detail = f"{total_mb:.0f} MB"

    t = CONFIG["thresholds"]
    if total_mb > t["claude_sessions_crit_mb"]:
        return [result("claude-sessions", CRIT, detail)]
    elif total_mb > t["claude_sessions_warn_mb"]:
        return [result("claude-sessions", WARN, detail)]
    return [result("claude-sessions", OK, detail)]


def check_sync_freshness():
    """Check how recently sync timers last fired."""
    results = []
    t = CONFIG["thresholds"]
    for timer in CONFIG["sync_timers"]:
        try:
            out = subprocess.run(
                ["systemctl", "show", timer, "--property=LastTriggerUSec"],
                capture_output=True, text=True, timeout=5
            )
            # LastTriggerUSec=Sun 2026-03-01 19:59:32 EST
            val = out.stdout.strip().split("=", 1)[1]
            if not val or val == "n/a":
                results.append(result(f"sync:{timer}", WARN, "never triggered"))
                continue

            # Parse the timestamp
            # systemd format: "Day YYYY-MM-DD HH:MM:SS TZ"
            parts = val.split()
            # parts: ['Sun', '2026-03-01', '19:59:32', 'EST']
            dt_str = f"{parts[1]} {parts[2]}"
            last = datetime.strptime(dt_str, "%Y-%m-%d %H:%M:%S")
            age_min = (datetime.now() - last).total_seconds() / 60
            detail = f"{age_min:.0f} min ago"

            if age_min > t["sync_stale_min"]:
                results.append(result(f"sync:{timer}", WARN, detail))
            else:
                results.append(result(f"sync:{timer}", OK, detail))
        except Exception as e:
            results.append(check_failed(f"sync:{timer}", e))
    return results



# ---------------------------------------------------------------------------
# Metrics logging
# ---------------------------------------------------------------------------

def extract_value(check):
    """Pull numeric/boolean values out of a check result's detail string."""
    name = check["name"]
    detail = check["detail"]
    try:
        if name == "memory":
            # "3453 MB free / 4050 MB total"
            parts = detail.split()
            return {"mem_free_mb": float(parts[0]), "mem_total_mb": float(parts[4])}
        if name == "swap":
            # "3.2% used (65 / 2048 MB)"
            pct = float(detail.split("%")[0])
            inner = detail.split("(")[1].split(")")[0].split("/")
            return {"swap_pct": pct, "swap_used_mb": float(inner[0].strip()), "swap_total_mb": float(inner[1].strip().split()[0])}
        if name == "disk":
            # "44.0% used (12.2 / 27.6 GB)"
            pct = float(detail.split("%")[0])
            inner = detail.split("(")[1].split(")")[0].split("/")
            return {"disk_pct": pct, "disk_used_gb": float(inner[0].strip()), "disk_total_gb": float(inner[1].strip().split()[0])}
        if name == "disk-stall":
            # "busy 12% of 300 s, 0.40 MB/s"
            m = re.match(r"busy (\d+)% of \d+ s, ([\d.]+) MB/s", detail)
            return {"disk_busy_pct": float(m[1]), "disk_mb_s": float(m[2])} if m else {}
        if name == "temperature":
            # "57.1°C"
            return {"temp_c": float(detail.replace("°C", ""))}
        if name == "claude-sessions":
            # "49 MB"
            return {"size_mb": float(detail.split()[0])}
        if name.startswith("log:"):
            # "9.9 MB" or "file missing (ok)"
            if "missing" in detail:
                return {"size_mb": 0.0}
            return {"size_mb": float(detail.split()[0])}
        if name.startswith("svc:"):
            return {"active": detail == "active"}
        if name.startswith("port:"):
            return {"listening": detail == "listening"}
        if name.startswith("sync:"):
            # "12 min ago" or "never triggered"
            if "never" in detail:
                return {"age_min": None}
            return {"age_min": float(detail.split()[0])}
    except Exception as e:
        check_failed(f"{name} value", e)
    return {}


def log_metrics(results, cpu=()):
    """Append one JSONL record with all check results + extracted values, and what used the CPU.
    logrotate/claude-services closes the file each month and keeps it compressed."""
    METRICS_FILE.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "ts": datetime.now().isoformat(timespec="seconds"),
        "checks": [
            {**r, **extract_value(r)}
            for r in results
        ],
        "cpu": list(cpu),
    }
    with METRICS_FILE.open("a") as f:
        f.write(json.dumps(record) + "\n")


# ---------------------------------------------------------------------------
# Aggregate runner (importable by mcp_server.py)
# ---------------------------------------------------------------------------

def run_all_checks():
    """Run every health check and return a flat list of result dicts."""
    all_results = []
    all_results.extend(check_services())
    all_results.extend(check_memory())
    all_results.extend(check_swap())
    all_results.extend(check_disk())
    all_results.extend(check_disk_stall())
    all_results.extend(check_temperature())
    all_results.extend(check_power())
    all_results.extend(check_oom_kills())
    all_results.extend(check_log_sizes())
    all_results.extend(check_ports())
    all_results.extend(check_claude_sessions())
    all_results.extend(check_sync_freshness())
    return all_results


# ---------------------------------------------------------------------------
# Alerting
# ---------------------------------------------------------------------------

def load_state():
    state_path = Path(CONFIG["state_file"])
    if state_path.exists():
        return json.loads(state_path.read_text())
    return {}


def save_state(state):
    state_path = Path(CONFIG["state_file"])
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps(state, indent=2) + "\n")


# Sent on every check that finds them, cooldown or not. An oom-kill, power or disk-stall WARN is
# about what happened since the last check only. The responder counts temperature CRITs (3 in 2h), so heat that
# stays has to be sent each time or it counts as one.
EVERY_TIME = {("oom-kill", WARN), ("power", WARN), ("disk-stall", WARN), ("temperature", CRIT)}

# Counted by the responder against a watch instead of opening an incident each (why: main()).
AS_OCCURRENCE = {("temperature", WARN), ("disk-stall", WARN)}


def should_alert(name, severity, state):
    """Decide if we should send an alert for this check result.

    Returns (should_send, reason) tuple.
    - New problem: always alert
    - Severity escalation (WARN→CRIT): alert (bypass cooldown)
    - A finding in EVERY_TIME: always alert
    - Same severity, within cooldown: suppress
    - Recovery (was WARN/CRIT, now OK): alert (recovery notification)
    """
    now = time.time()
    cooldown_sec = CONFIG["cooldown_minutes"] * 60

    if severity == OK:
        if name in state:
            # Recovery — was previously alerting
            return True, "recovery"
        return False, "ok"

    if (name, severity) in EVERY_TIME:
        return True, "every time"

    prev = state.get(name)
    if prev is None:
        # New problem
        return True, "new"

    prev_severity = prev.get("severity")
    prev_time = prev.get("time", 0)

    # Severity escalation bypasses cooldown
    if prev_severity == WARN and severity == CRIT:
        return True, "escalation"

    # Within cooldown
    if now - prev_time < cooldown_sec:
        return False, "cooldown"

    return True, "repeat"


def next_state(state, results, alerted, now):
    """The state the next check starts from. A finding's `time` is when it was last SENT, so the cooldown runs out
    while it lasts; `since` is when it began."""
    checked = {r["name"] for r in results}
    new = {name: v for name, v in state.items() if name in checked}   # a check since removed leaves nothing behind
    for r in results:
        name = r["name"]
        if r["severity"] == ERROR:
            continue
        if r["severity"] == OK:
            new.pop(name, None)
            continue
        prev = state.get(name, {})
        sent = now if name in alerted or not prev else prev.get("time", now)
        new[name] = {"severity": r["severity"], "time": sent, "since": prev.get("since", prev.get("time", now))}
    return new


def format_alert_message(alerts, recoveries):
    """Build a single batched findings message."""
    lines = []

    if alerts:
        lines.append("Pi Health Alert")
        lines.append("")
        for a in alerts:
            icon = "\u26a0\ufe0f" if a["severity"] == WARN else "\u274c"
            lines.append(f"{icon} [{a['severity']}] {a['name']}: {a['detail']}")

    if recoveries:
        if lines:
            lines.append("")
        lines.append("Recovered")
        lines.append("")
        for r in recoveries:
            lines.append(f"\u2705 {r['name']}: {r['detail']}")

    lines.append(f"\n{datetime.now().strftime('%Y-%m-%d %H:%M')}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="Pi health checker")
    parser.add_argument("--verbose", "-v", action="store_true", help="Print all check results")
    parser.add_argument("--dry-run", "-n", action="store_true", help="Show alerts without sending")
    args = parser.parse_args()
    global DRY_RUN, REPORT
    DRY_RUN = args.dry_run
    REPORT = not args.dry_run
    if not args.dry_run:
        # Also sends anything queued before the script exits, and reports a crash of the check itself.
        ops.install(machine="pi", service="pi-ops-health")

    all_results = run_all_checks()
    try:
        cpu = cpu_users()
    except Exception as e:
        check_failed("cpu", e)
        cpu = []
    if not args.dry_run:
        log_metrics(all_results, cpu)

    if args.verbose:
        print(f"Pi Health Check — {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
        print("-" * 60)
        for r in all_results:
            icon = {"OK": "\u2705", "WARN": "\u26a0\ufe0f ", "CRIT": "\u274c", "ERROR": "\u2757"}[r["severity"]]
            print(f"  {icon} [{r['severity']:4s}] {r['name']:35s} {r['detail']}")
        print("-" * 60)

    # Load state, determine what to alert on
    state = load_state()
    alerts = []
    recoveries = []

    for r in all_results:
        if r["severity"] == ERROR:
            continue  # reported by check_failed() already, and leaves the check's state as it was
        should, reason = should_alert(r["name"], r["severity"], state)
        if should:
            if reason == "recovery":
                recoveries.append(r)
            else:
                alerts.append(r)
                if args.verbose:
                    print(f"  ALERT ({reason}): {r['name']} [{r['severity']}]")
        elif args.verbose and r["severity"] != OK:
            print(f"  suppressed ({reason}): {r['name']} [{r['severity']}]")

    # Update state (skip on dry-run so it doesn't affect cooldowns)
    if not args.dry_run:
        save_state(next_state(state, all_results, {r["name"] for r in alerts}, time.time()))

    # Each finding that is due an alert is an error to the ops responder (health/responder), which groups
    # repeats, starts an agent and notifies the owner. Its own cooldown above decides what is due.
    # A temperature WARN is the exception: the Pi has no fan, and a burst of process starts (a Claude
    # session launching its MCP servers) lifts one 5-minute sample just past temp_warn_c, gone on the
    # next tick and well short of the 80°C throttle point. It is sent as an occurrence, which the
    # responder counts against its watch; CRIT stays an error. A disk stall is one too: a build or a boot can
    # hold the stick for one check, and the watch raises it when it keeps happening.
    if not args.dry_run:
        for r in alerts:
            message = f"{r['name']} [{r['severity']}]: {r['detail']}"
            if (r["name"], r["severity"]) in AS_OCCURRENCE:
                ops.occurrence(message)
            else:
                ops.report(message, context=finding_context(r, cpu))

    # Send batched alert
    if alerts or recoveries:
        message = format_alert_message(alerts, recoveries)
        if args.dry_run:
            print("\nDRY RUN — would send:")
            print(message)
        else:
            print(message)
            if args.verbose:
                print(f"\nLogged {len(alerts)} alerts, {len(recoveries)} recoveries")
    elif args.verbose:
        print("\nNo alerts to send.")


if __name__ == "__main__":
    main()
