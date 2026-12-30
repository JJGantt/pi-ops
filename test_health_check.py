"""Run: .venv/bin/python -m unittest test_health_check"""
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

try:
    import ops_report  # noqa: F401
except ImportError:
    sys.modules["ops_report"] = types.SimpleNamespace(report=None, occurrence=None, install=None)

import health_check as hc


def fake_proc(root, procs):
    (root / "meminfo").write_text("MemTotal: 4096000 kB\nMemAvailable: 1048576 kB\n")
    (root / "vmstat").write_text("pswpin 10\npswpout 20\n")
    for pid, name, args, cgroup, swap_mb, anon_mb in procs:
        d = root / str(pid)
        d.mkdir()
        (d / "status").write_text(f"Name:\t{name}\nRssAnon:\t{anon_mb * 1024} kB\nVmSwap:\t{swap_mb * 1024} kB\n")
        (d / "cmdline").write_text("\0".join(args) + "\0")
        (d / "cgroup").write_text(f"0::{cgroup}\n")


class MemoryHolders(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.root = Path(t.name)

    def test_sums_per_unit_largest_first_and_names_the_script_not_the_arguments(self):
        fake_proc(self.root, [
            (1, "node", ["node", "/x/dist/mcp.js", "--token=SECRET"], "/system.slice/voice-worker.service", 100, 5),
            (2, "node", ["node", "/x/other.js"], "/system.slice/voice-worker.service", 150, 5),
            (3, "claude", ["claude"], "/system.slice/pi-desk.service/s/hub-root-1", 200, 300),
        ])
        got = hc.memory_holders(self.root, sample_s=0)
        self.assertEqual(got["by_unit"], ["250 MB swapped, 10 MB resident: voice-worker.service",
                                          "200 MB swapped, 300 MB resident: hub-root-1"])
        self.assertEqual(got["by_process"][0], "200 MB swapped, 300 MB resident: claude (pid 3, hub-root-1)")
        self.assertIn("node mcp.js (pid 1", got["by_process"][2])
        self.assertNotIn("SECRET", str(got))
        self.assertEqual((got["mem_available_mb"], got["swap_pages_in_out"]), (1024, [0, 0]))

    def test_a_process_that_exited_or_has_no_memory_is_no_failure(self):
        fake_proc(self.root, [(1, "a", ["a"], "/u", 1, 1)])
        (self.root / "2").mkdir()                                    # gone while listing
        (self.root / "1" / "status").write_text("Name:\tkthread\n")  # a kernel thread: no Vm lines
        self.assertEqual(hc.memory_holders(self.root, sample_s=0)["by_unit"], ["0 MB swapped, 0 MB resident: u"])

    def test_what_tmp_holds_is_named_since_no_process_is_charged_for_it(self):
        fake_proc(self.root, [(1, "a", ["a"], "/u", 1, 1)])
        fs = types.SimpleNamespace(f_blocks=1000, f_bfree=200, f_frsize=1 << 20)
        with mock.patch.object(hc.os, "statvfs", return_value=fs) as statvfs:
            self.assertEqual(hc.memory_holders(self.root, sample_s=0)["tmp_used_mb"], 800)
        statvfs.assert_called_once_with("/tmp")

    def test_reads_this_machine(self):
        self.assertTrue(hc.memory_holders(sample_s=0)["by_process"])


class OomKills(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.proc = Path(t.name) / "proc"
        (self.proc / "sys/kernel/random").mkdir(parents=True)
        self.seen = Path(t.name) / "ops" / "seen"
        p = mock.patch.object(hc, "OOM_SEEN", self.seen)
        p.start()
        self.addCleanup(p.stop)

    def check(self, kills, boot="b1"):
        (self.proc / "vmstat").write_text(f"pswpin 1\noom_kill {kills}\n")
        (self.proc / "sys/kernel/random/boot_id").write_text(boot + "\n")
        [r] = hc.check_oom_kills(self.proc)
        return r["severity"], r["detail"].split()[0]

    def test_each_new_kill_is_found_once_and_a_reboot_starts_over(self):
        self.assertEqual(self.check(0), ("OK", "0"))
        self.assertEqual(self.check(2), ("WARN", "2"))
        self.assertEqual(self.check(2), ("OK", "2"))
        self.assertEqual(self.check(3), ("WARN", "1"))
        self.assertEqual(self.check(1, boot="b2"), ("WARN", "1"))

    def test_a_dry_run_leaves_the_kill_to_be_reported(self):
        with mock.patch.object(hc, "DRY_RUN", True):
            self.check(1)
        self.assertEqual(self.check(1), ("WARN", "1"))

    def test_a_kernel_without_the_counter_is_a_failed_check(self):
        (self.proc / "vmstat").write_text("pswpin 1\n")
        self.assertEqual(hc.check_oom_kills(self.proc)[0]["severity"], hc.ERROR)

    def test_the_finding_names_what_was_killed(self):
        with mock.patch.object(hc, "memory_holders", return_value={}), \
                mock.patch.object(hc, "oom_victims", return_value=["Killed process 1 (node)"]):
            got = hc.finding_context(hc.result("oom-kill", hc.WARN))
        self.assertEqual(got, {"killed": ["Killed process 1 (node)"]})


class DiskStall(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.root = Path(t.name)
        self.seen = self.root / "ops" / "disk-io-seen"
        self.report = mock.Mock()
        for target, name, value in ((hc, "DISK_SEEN", self.seen), (hc, "REPORT", True), (hc.ops, "report", self.report)):
            p = mock.patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)

    def check(self, up, sectors, busy_ms, boot="b1"):
        (self.root / "sys/kernel/random").mkdir(parents=True, exist_ok=True)
        (self.root / "sys/kernel/random/boot_id").write_text(boot + "\n")
        (self.root / "uptime").write_text(f"{up} 1.0\n")
        (self.root / "diskstats").write_text(
            "   8       0 sda 9 9 999999 9 9 9 999999 9 9 999999 9 0 0 0 0 0 0\n"
            f"   8       2 sda2 1 0 {sectors} 5 1 0 0 5 0 {busy_ms} 10 0 0 0 0 0 0\n")
        return hc.check_disk_stall(self.root, dev=hc.os.makedev(8, 2))[0]

    def test_busy_with_hardly_any_data_is_a_stall_each_time_and_busy_moving_data_is_not(self):
        self.assertEqual(self.check(100, 0, 0)["severity"], hc.OK)
        r = self.check(400, 20000, 290_000)
        self.assertEqual((r["severity"], r["detail"]), (hc.WARN, "busy 97% of 300 s, 0.03 MB/s"))
        self.assertEqual(hc.extract_value(r), {"disk_busy_pct": 97.0, "disk_mb_s": 0.03})
        self.assertEqual(self.check(700, 40000, 580_000)["severity"], hc.WARN)
        self.assertEqual(self.check(1000, 6_040_000, 870_000)["severity"], hc.OK)   # 10 MB/s
        self.assertEqual(self.check(1300, 6_040_000, 880_000)["severity"], hc.OK)   # idle
        lasting = {"disk-stall": {"severity": hc.WARN, "time": hc.time.time()}}
        self.assertTrue(hc.should_alert("disk-stall", hc.WARN, lasting)[0])
        self.assertIn(("disk-stall", hc.WARN), hc.AS_OCCURRENCE)

    def test_a_reboot_starts_over_and_a_look_without_reporting_moves_nothing(self):
        self.check(100, 0, 0)
        self.assertEqual(self.check(500, 0, 399_000, boot="b2")["severity"], hc.OK)
        before = self.seen.read_text()
        with mock.patch.object(hc, "REPORT", False):
            self.assertEqual(self.check(900, 0, 798_000, boot="b2")["severity"], hc.WARN)
        self.assertEqual(self.seen.read_text(), before)

    def test_a_counter_that_wrapped_is_still_read(self):
        self.check(100, 0, 2**32 - 1000)
        self.assertEqual(self.check(400, 0, 2000)["detail"], "busy 1% of 300 s, 0.00 MB/s")

    def test_a_disk_that_cannot_be_read_is_a_failed_check(self):
        self.check(100, 0, 0)
        self.assertEqual(hc.check_disk_stall(self.root, dev=hc.os.makedev(9, 9))[0]["severity"], hc.ERROR)
        self.report.assert_called_once()


class Cooldown(unittest.TestCase):
    def due(self, name, severity):
        return hc.should_alert(name, severity, {name: {"severity": severity, "time": hc.time.time()}})[0]

    def test_new_events_and_lasting_critical_heat_are_sent_every_time(self):
        for name, severity in (("oom-kill", hc.WARN), ("power", hc.WARN), ("temperature", hc.CRIT)):
            self.assertTrue(self.due(name, severity), name)

    def test_other_lasting_findings_wait(self):
        for name, severity in (("temperature", hc.WARN), ("swap", hc.WARN), ("power", hc.CRIT)):
            self.assertFalse(self.due(name, severity), name)


class LastingFinding(unittest.TestCase):
    def test_it_is_sent_again_once_the_cooldown_runs_out_and_keeps_when_it_began(self):
        disk, wait = hc.result("disk", hc.WARN, "85%"), hc.CONFIG["cooldown_minutes"] * 60
        state, sent = {}, []
        for tick in range(0, int(wait * 2.5), 300):
            with mock.patch.object(hc.time, "time", return_value=1e9 + tick):
                due = hc.should_alert("disk", hc.WARN, state)[0]
            if due:
                sent.append(tick)
            state = hc.next_state(state, [disk], {"disk"} if due else set(), 1e9 + tick)
        self.assertEqual(sent, [0, wait, 2 * wait])
        self.assertEqual(state["disk"]["since"], 1e9)

    def test_recovering_clears_it_and_a_check_that_could_not_run_leaves_it(self):
        state = hc.next_state({}, [hc.result("disk", hc.WARN)], {"disk"}, 5)
        self.assertEqual(hc.next_state(state, [hc.result("disk", hc.ERROR)], set(), 6), state)
        self.assertEqual(hc.next_state(state, [hc.result("disk", hc.OK)], set(), 6), {})


    def test_a_check_since_removed_leaves_nothing_behind(self):
        old = {"svc:gone": {"severity": hc.CRIT, "time": 1}}
        self.assertEqual(hc.next_state(old, [hc.result("disk", hc.OK)], set(), 6), {})


class CpuUsers(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.root = Path(t.name)
        for name, value in (("CGROUPS", self.root), ("CPU_SEEN", self.root / "ops" / "seen.json"), ("REPORT", True)):
            p = mock.patch.object(hc, name, value)
            p.start()
            self.addCleanup(p.stop)

    def users(self, at, **cores_s):
        for name, seconds in cores_s.items():
            d = self.root / "system.slice" / {"desk": "pi-desk.service", "web": "web.service"}.get(
                name, f"pi-desk.service/s/{name}")
            d.mkdir(parents=True, exist_ok=True)
            (d / "cpu.stat").write_text(f"usage_usec {int(seconds * 1e6)}\nuser_usec 1\n")
        with mock.patch.object(hc.time, "monotonic", return_value=at):
            return hc.cpu_users()

    def test_what_ran_since_the_last_check_busiest_first_with_sessions_apart_from_their_host(self):
        self.assertEqual(self.users(100, desk=50, web=10, hub1=40), [])
        self.assertEqual(self.users(400, desk=1010, web=40, hub1=940), [["hub1", 3.0], ["pi-desk.service", 0.2],
                                                                      ["web.service", 0.1]])

    def test_a_service_that_restarted_counts_from_nothing(self):
        self.users(100, web=900)
        self.assertEqual(self.users(200, web=5), [])
        self.assertEqual(self.users(300, web=105), [["web.service", 1.0]])

    def test_a_session_begun_since_the_last_check_counts(self):
        self.users(100, web=1)
        self.assertEqual(self.users(200, web=1, hub2=150), [["hub2", 1.5]])

    def test_a_damaged_record_starts_over(self):
        self.users(100, web=1)
        hc.CPU_SEEN.write_text("{")
        self.assertEqual(self.users(200, web=90), [])

    def test_reads_this_machine(self):
        with mock.patch.object(hc, "CGROUPS", Path("/sys/fs/cgroup")):
            hc.cpu_users()
            self.assertGreater(len(hc.json.loads(hc.CPU_SEEN.read_text())["used"]), 3)


class CheckThatCannotRun(unittest.TestCase):
    def test_ports_that_cannot_be_read_again_are_a_failed_check(self):
        with mock.patch.object(hc, "_listening", side_effect=["", OSError("no ss")]), mock.patch.object(hc.time, "sleep"):
            self.assertEqual(hc.check_ports()[0]["severity"], hc.ERROR)

    def test_a_command_that_timed_out_names_what_was_waiting_on_the_disk(self):
        with tempfile.TemporaryDirectory() as t:
            for pid, state, args in (("7", "D", "pip\0install\0"), ("8", "S", "node\0"), ("9", "D", "")):
                d = Path(t) / pid
                d.mkdir()
                (d / "stat").write_text(f"{pid} (a) b) {state} 1 1")
                (d / "cmdline").write_text(args)
                (d / "cgroup").write_text("0::/system.slice/hub-x\n")
            waiting = hc.waiting_on_disk(Path(t))
        self.assertEqual(waiting, ["7 pip install [hub-x]"])
        sent = []
        with mock.patch.object(hc, "REPORT", True), mock.patch.object(hc, "waiting_on_disk", lambda: waiting), \
             mock.patch.object(hc.ops, "report", lambda m, context=None, stack=None: sent.append(context)):
            hc.check_failed("power", hc.subprocess.TimeoutExpired("journalctl", 15))
            hc.check_failed("power", OSError("x"))
        self.assertEqual(sent, [{"check": "power", "waiting_on_disk": waiting}, {"check": "power"}])


class Report(unittest.TestCase):
    def run_main(self, finding, holders):
        sent = []
        with mock.patch.object(hc, "run_all_checks", lambda: [finding]), \
             mock.patch.object(hc, "memory_holders", holders), \
             mock.patch.object(hc, "cpu_users", lambda: [["hub1", 3.0]]), \
             mock.patch.object(hc, "log_metrics"), mock.patch.object(hc, "save_state"), \
             mock.patch.object(hc, "load_state", dict), mock.patch.object(sys, "argv", ["health_check.py"]), \
             mock.patch("builtins.print"), \
             mock.patch.multiple(hc.ops, install=lambda **k: None,
                                 report=lambda m, context=None, stack=None: sent.append((m, context))):
            hc.main()
        return sent

    def test_a_swap_finding_carries_the_holders_and_an_unchanged_message(self):
        f = hc.result("swap", hc.WARN, "86.4% used (1769 / 2048 MB)")
        self.assertEqual(self.run_main(f, lambda: {"by_unit": ["x"]}),
                         [("swap [WARN]: 86.4% used (1769 / 2048 MB)", {"by_unit": ["x"]})])

    def test_heat_names_what_used_the_cpu(self):
        f = hc.result("temperature", hc.CRIT, "81.0°C")
        self.assertEqual(self.run_main(f, lambda: {}),
                         [("temperature [CRIT]: 81.0°C", {"average_cores_since_last_check": ["3.0: hub1"]})])

    def test_another_finding_does_not(self):
        f = hc.result("disk", hc.CRIT, "91%")
        self.assertEqual(self.run_main(f, lambda: self.fail("gathered")), [("disk [CRIT]: 91%", None)])

    def test_failing_to_gather_is_reported_and_the_finding_still_goes_out(self):
        def broken():
            raise OSError("no /proc")
        sent = self.run_main(hc.result("swap", hc.CRIT, "96%"), broken)
        self.assertEqual([m for m, _ in sent], ["check swap holders failed: OSError: no /proc", "swap [CRIT]: 96%"])


if __name__ == "__main__":
    unittest.main()
