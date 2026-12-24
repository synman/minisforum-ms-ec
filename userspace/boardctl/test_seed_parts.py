"""Tests for seed_parts: every seed runs once, and a failure in one part is a failed test."""
import unittest

from .seed_parts import in_parts, split


class SeedPartsTests(unittest.TestCase):
    def test_the_ranges_cover_every_seed_once_in_order(self):
        for total, parts in ((300, 6), (300, 7), (500, 3), (100, 100), (1, 1)):
            ranges = split(total, parts)
            self.assertEqual(len(ranges), parts)
            self.assertEqual([seed for seeds in ranges for seed in seeds], list(range(total)))

    def test_a_split_that_would_leave_a_part_empty_is_refused(self):
        for total, parts in ((3, 4), (3, 0), (0, 1)):
            with self.assertRaises(ValueError):
                split(total, parts)

    def test_the_loader_finds_each_part_and_a_bad_seed_fails_only_its_own(self):
        ran = []

        class Fuzz(unittest.TestCase):
            @in_parts(10, 3)
            def test_fuzz(self, seeds):
                ran.extend(seeds)
                self.assertNotIn(4, seeds)

        names = unittest.TestLoader().getTestCaseNames(Fuzz)
        self.assertEqual(names, ["test_fuzz_seeds_0_to_2", "test_fuzz_seeds_3_to_5", "test_fuzz_seeds_6_to_9"])
        result = unittest.TestResult()
        unittest.TestSuite(Fuzz(name) for name in names).run(result)
        self.assertEqual(ran, list(range(10)))
        self.assertEqual([case.id().rsplit(".", 1)[-1] for case, _ in result.failures], ["test_fuzz_seeds_3_to_5"])
        self.assertEqual(result.errors, [])


if __name__ == "__main__":
    unittest.main()
