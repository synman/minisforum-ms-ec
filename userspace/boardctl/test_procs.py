"""Tests for the process sampler (procs.py). Each test builds a fake /proc tree in a temporary directory."""
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from userspace.boardctl import procs

PAGE = 4096


def stat_line(pid, name, utime=0, stime=0, start=0, rss=0, threads=1):
    """A /proc/<pid>/stat line: stat field N is the Nth token after the comm's closing paren, counted from 3."""
    fields = {3: "S", 14: utime, 15: stime, 20: threads, 22: start, 24: rss}
    rest = [str(fields.get(number, 0)) for number in range(3, 25)]
    return f"{pid} ({name}) " + " ".join(rest)


class FakeProc:
    def __init__(self):
        self.dir = tempfile.TemporaryDirectory()
        self.root = self.dir.name
        self.set_total(1000)
        self.set_mem(8192000)

    def close(self):
        self.dir.cleanup()

    def set_total(self, total, cores=1):
        lines = "".join(f"cpu{n} 1 0 0 0 0 0 0 0 0\n" for n in range(cores))
        self._write("stat", f"cpu  {total} 0 0 0 0 0 0 0 0 0\n{lines}intr 1 2\n")

    def set_mem(self, kb):
        self._write("meminfo", f"MemTotal:       {kb} kB\nMemFree:  1 kB\n")

    def set_pid(self, pid, name, utime=0, stime=0, start=0, rss=0, threads=1):
        os.makedirs(f"{self.root}/{pid}", exist_ok=True)
        self._write(f"{pid}/stat", stat_line(pid, name, utime, stime, start, rss, threads))

    def remove_pid(self, pid):
        os.remove(f"{self.root}/{pid}/stat")
        os.rmdir(f"{self.root}/{pid}")

    def _write(self, rel, text):
        path = f"{self.root}/{rel}"
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text)


class SamplerTests(unittest.TestCase):
    def setUp(self):
        self.fake = FakeProc()
        self.addCleanup(self.fake.close)
        self.sampler = procs.Sampler(root=self.fake.root, page=PAGE)

    def by_pid(self, rows):
        return {row["pid"]: row for row in rows}

    def test_first_update_is_all_zero(self):
        self.fake.set_pid(5, "alpha", utime=500)
        rows = self.sampler.update()
        self.assertEqual([row["cpu"] for row in rows], [0.0])
        self.assertEqual(rows[0]["hist"], [0.0])

    def test_second_update_gives_the_share_of_the_whole_machine(self):
        self.fake.set_pid(5, "alpha", utime=100, start=7)
        self.sampler.update()
        self.fake.set_pid(5, "alpha", utime=150, start=7)
        self.fake.set_total(2000)
        rows = self.sampler.update()
        self.assertEqual(rows[0]["cpu"], 5.0)

    def test_reused_pid_with_new_starttime_starts_at_zero(self):
        self.fake.set_pid(5, "alpha", utime=100, start=7)
        self.sampler.update()
        self.fake.set_pid(5, "beta", utime=900, start=99)
        self.fake.set_total(2000)
        rows = self.sampler.update()
        self.assertEqual(rows[0]["cpu"], 0.0)
        self.assertEqual(rows[0]["hist"], [0.0])

    def test_vanished_pid_is_dropped_and_returns_at_zero(self):
        self.fake.set_pid(5, "alpha", utime=100, start=7)
        self.sampler.update()
        self.fake.remove_pid(5)
        self.assertEqual(self.sampler.update(), [])
        self.fake.set_pid(5, "alpha", utime=400, start=8)
        self.fake.set_total(2000)
        rows = self.sampler.update()
        self.assertEqual(rows[0]["cpu"], 0.0)
        self.assertEqual(rows[0]["hist"], [0.0])

    def test_zero_total_delta_gives_zero_cpu(self):
        self.fake.set_pid(5, "alpha", utime=100, start=7)
        self.sampler.update()
        self.fake.set_pid(5, "alpha", utime=300, start=7)
        rows = self.sampler.update()  # total unchanged at 1000
        self.assertEqual(rows[0]["cpu"], 0.0)

    def test_proc_delta_larger_than_total_delta_clamps_to_100(self):
        self.fake.set_pid(5, "alpha", utime=100, start=7)
        self.sampler.update()
        self.fake.set_pid(5, "alpha", utime=2000, start=7)
        self.fake.set_total(1100)
        rows = self.sampler.update()
        self.assertEqual(rows[0]["cpu"], 100.0)

    def test_cpu_is_per_core_like_btop(self):
        """One busy core of four reads 100, as btop's proc_per_core shows it, not 25."""
        self.fake.set_total(1000, cores=4)
        self.fake.set_pid(5, "alpha", utime=100, start=7)
        self.sampler.update()
        self.fake.set_pid(5, "alpha", utime=125, start=7)
        self.fake.set_total(1100, cores=4)
        self.assertEqual(self.sampler.update()[0]["cpu"], 100.0)

    def test_per_core_cpu_clamps_to_all_cores(self):
        self.fake.set_total(1000, cores=4)
        self.fake.set_pid(5, "alpha", utime=100, start=7)
        self.sampler.update()
        self.fake.set_pid(5, "alpha", utime=2000, start=7)
        self.fake.set_total(1100, cores=4)
        self.assertEqual(self.sampler.update()[0]["cpu"], 400.0)

    def test_history_keeps_the_last_ten_values(self):
        self.fake.set_pid(5, "alpha", utime=0, start=7)
        rows = []
        for step in range(1, 13):
            self.fake.set_pid(5, "alpha", utime=step * 10, start=7)
            self.fake.set_total(1000 + step * 1000)
            rows = self.sampler.update()
        self.assertEqual(len(rows[0]["hist"]), 10)
        self.assertEqual(rows[0]["hist"], [1.0] * 10)

    def test_threads_is_stat_field_20(self):
        self.fake.set_pid(5, "alpha", threads=37)
        self.assertEqual(self.sampler.update()[0]["threads"], 37)

    def test_name_keeps_parens_inside_the_comm(self):
        self.fake.set_pid(5, "my (odd) prog")
        self.assertEqual(self.sampler.update()[0]["name"], "my (odd) prog")

    def test_unreadable_and_short_stat_are_skipped(self):
        self.fake.set_pid(5, "alpha")
        os.makedirs(f"{self.fake.root}/6")
        with open(f"{self.fake.root}/6/stat", "w", encoding="utf-8") as handle:
            handle.write("garbage with no paren")
        os.makedirs(f"{self.fake.root}/7")
        with open(f"{self.fake.root}/7/stat", "w", encoding="utf-8") as handle:
            handle.write("7 (short) S 1")
        rows = self.sampler.update()
        self.assertEqual([row["pid"] for row in rows], [5])

    def test_missing_stat_gives_an_empty_list(self):
        os.remove(f"{self.fake.root}/stat")
        self.fake.set_pid(5, "alpha")
        self.assertEqual(self.sampler.update(), [])

    def test_rss_is_pages_times_page_size_and_mem_is_percent_of_memtotal(self):
        self.fake.set_pid(5, "alpha", rss=1000)
        row = self.sampler.update()[0]
        self.assertEqual(row["rss"], 4096000)
        self.assertAlmostEqual(row["mem"], 4096000 / (8192000 * 1024) * 100)

    def test_sort_is_cpu_then_rss_then_pid(self):
        self.fake.set_pid(1, "low", utime=0, start=1, rss=5)
        self.fake.set_pid(2, "tie-small", utime=0, start=1, rss=5)
        self.fake.set_pid(3, "tie-big", utime=0, start=1, rss=9)
        self.fake.set_pid(4, "busy", utime=0, start=1, rss=1)
        self.sampler.update()
        self.fake.set_pid(1, "low", utime=0, start=1, rss=5)
        self.fake.set_pid(2, "tie-small", utime=0, start=1, rss=5)
        self.fake.set_pid(3, "tie-big", utime=0, start=1, rss=9)
        self.fake.set_pid(4, "busy", utime=300, start=1, rss=1)
        self.fake.set_total(2000)
        rows = self.sampler.update()
        self.assertEqual([row["name"] for row in rows], ["busy", "tie-big", "low", "tie-small"])

    def test_cpu_share_counts_utime_plus_stime(self):
        self.fake.set_pid(5, "alpha", utime=0, stime=0, start=7)
        self.sampler.update()
        self.fake.set_pid(5, "alpha", utime=30, stime=20, start=7)
        self.fake.set_total(2000)  # total delta 1000: (30 + 20) / 1000 is 5 percent
        self.assertEqual(self.sampler.update()[0]["cpu"], 5.0)

    def test_user_name_is_cut_to_eight_characters(self):
        self.fake.set_pid(5, "alpha")
        with mock.patch.object(procs.pwd, "getpwuid", return_value=SimpleNamespace(pw_name="verylongusername")):
            rows = self.sampler.update()
        self.assertEqual(rows[0]["user"], "verylong")

    def test_user_is_cached_per_uid(self):
        self.fake.set_pid(5, "alpha")
        self.sampler.update()
        self.assertEqual(len(self.sampler._users), 1)
        self.sampler.update()
        self.assertEqual(len(self.sampler._users), 1)


if __name__ == "__main__":
    unittest.main()
