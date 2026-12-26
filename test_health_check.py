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


class Cooldown(unittest.TestCase):
    def due(self, name, severity):
        return hc.should_alert(name, severity, {name: {"severity": severity, "time": hc.time.time()}})[0]

    def test_new_events_and_lasting_critical_heat_are_sent_every_time(self):
        for name, severity in (("oom-kill", hc.WARN), ("power", hc.WARN), ("temperature", hc.CRIT)):
            self.assertTrue(self.due(name, severity), name)

    def test_other_lasting_findings_wait(self):
        for name, severity in (("temperature", hc.WARN), ("swap", hc.WARN), ("power", hc.CRIT)):
            self.assertFalse(self.due(name, severity), name)


class Report(unittest.TestCase):
    def run_main(self, finding, holders):
        sent = []
        with mock.patch.object(hc, "run_all_checks", lambda: [finding]), \
             mock.patch.object(hc, "memory_holders", holders), \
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
