"""The fit engine's worker starts with the web process (2026-09-26): it used to
start only when someone opened the Fit check page, so its index stopped
refreshing after restarts.

    ./venv/bin/python -m unittest job_portal.tests.test_startup
"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

_TMP = tempfile.mkdtemp()
os.environ.setdefault("JOBPORTAL_DB", str(Path(_TMP) / "t.db"))
os.environ.setdefault("JOBPORTAL_SESSION_SECRET_FILE", str(Path(_TMP) / "s"))
os.environ.setdefault("JOBPORTAL_LOG_FILE", str(Path(_TMP) / "log"))

from job_portal import web  # noqa: E402
from job_portal.matching import service  # noqa: E402


class FitWorkerStarts(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self._orig = service.ensure_ready
        service.ensure_ready = lambda db_path: self.calls.append(db_path)

    def tearDown(self):
        service.ensure_ready = self._orig
        os.environ.pop("JOBPORTAL_FIT_WORKER", None)

    def test_started_with_the_web_process(self):
        web._start_fit_worker()
        self.assertEqual(self.calls, [web.cfg.db_path])

    def test_off_switch(self):
        os.environ["JOBPORTAL_FIT_WORKER"] = "off"
        web._start_fit_worker()
        self.assertEqual(self.calls, [])

    def test_a_failure_never_stops_the_dashboard(self):
        def boom(db_path):
            raise RuntimeError("no")
        service.ensure_ready = boom
        web._start_fit_worker()          # logs, does not raise


if __name__ == "__main__":
    unittest.main()
