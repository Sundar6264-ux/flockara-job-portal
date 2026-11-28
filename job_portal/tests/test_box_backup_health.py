"""Job Portal's backup health once its own copy was retired (2026-10-26): the box-wide daily and full archives.

    ./venv/bin/python -m unittest job_portal.tests.test_box_backup_health
"""

from __future__ import annotations

import os
import tempfile
import time
import unittest
from pathlib import Path

from job_portal import health


def make(directory: Path, name: str, hours_old: float) -> None:
    p = directory / name
    p.write_bytes(b"x")
    t = time.time() - hours_old * 3600
    os.utime(p, (t, t))


class BoxBackupHealth(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())

    def test_fresh_daily_and_a_weekly_full_are_healthy(self):
        make(self.dir, "flockara-daily-20261026T003202Z.tar.zst.gpg", 2)
        make(self.dir, "flockara-full-20261025T063002Z.tar.zst.gpg", 6 * 24)
        self.assertEqual(health._check_box_backup(self.dir)["status"], health.HEALTHY)

    def test_a_stale_daily_is_degraded(self):
        make(self.dir, "flockara-daily-20261020T003202Z.tar.zst.gpg", 40)
        make(self.dir, "flockara-full-20261025T063002Z.tar.zst.gpg", 50)
        self.assertEqual(health._check_box_backup(self.dir)["status"], health.DEGRADED)

    def test_a_full_older_than_a_week_is_degraded(self):
        make(self.dir, "flockara-daily-20261026T003202Z.tar.zst.gpg", 2)
        make(self.dir, "flockara-full-20261011T063002Z.tar.zst.gpg", 15 * 24)
        self.assertEqual(health._check_box_backup(self.dir)["status"], health.DEGRADED)

    def test_no_full_at_all_is_degraded(self):
        make(self.dir, "flockara-daily-20261026T003202Z.tar.zst.gpg", 2)
        self.assertEqual(health._check_box_backup(self.dir)["status"], health.DEGRADED)


if __name__ == "__main__":
    unittest.main()
