"""A sync run is ok unless more than 0.5% of its boards broke for their own reasons (2026-10-25).

    ./venv/bin/python -m unittest job_portal.tests.test_run_ok
"""

from __future__ import annotations

import unittest

from job_portal.sync import BROKEN_BOARD_SHARE, run_ok


class RunOk(unittest.TestCase):
    def test_a_normal_day_is_ok(self):
        # 2026-10-25: 15 of 21,591 boards failed (403, 500, malformed JSON), 99.9% synced
        self.assertTrue(run_ok({"boards_total": 21591, "boards_ok": 21576}, 15))

    def test_a_bad_day_still_fails(self):
        # 2026-10-17: 188 of 19,564 boards failed (0.96%)
        self.assertFalse(run_ok({"boards_total": 19564, "boards_ok": 19376}, 188))

    def test_nothing_synced_fails(self):
        self.assertFalse(run_ok({"boards_total": 10, "boards_ok": 0}, 0))

    def test_the_threshold(self):
        self.assertEqual(BROKEN_BOARD_SHARE, 0.005)
        self.assertTrue(run_ok({"boards_total": 1000, "boards_ok": 995}, 5))
        self.assertFalse(run_ok({"boards_total": 1000, "boards_ok": 994}, 6))


if __name__ == "__main__":
    unittest.main()
