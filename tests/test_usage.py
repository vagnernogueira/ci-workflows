import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from scripts import usage as u


class UsageTests(unittest.TestCase):
    now = datetime(2026, 12, 24, 12, tzinfo=timezone.utc)
    job = dict(id=5, runner_name="GitHub Actions 100", labels=["ubuntu-slim"],
               started_at="2026-12-24T10:30:10Z", completed_at="2026-12-24T10:31:11Z")

    def test_round_up_and_labels(self):
        for name, price in (("ubuntu-slim", 4), ("ubuntu-latest", 12), ("macos-15", 124),
                            ("windows-2025", 20), ("larger", None), ("ubuntu-24.04", 12)):
            self.assertEqual(u.price(dict(self.job, labels=[name])), price)
        self.assertIsNone(u.price(dict(self.job, runner_name="local")))

    def test_jobs_by_date_include_retry_without_double_counting(self):
        run = dict(id=12, path=".github/workflows/delivery.yml", updated_at=self.now.isoformat())
        runs = [dict(run, path="dynamic/dependabot/foo"), run]
        jobs = [self.job, self.job, dict(self.job, id=6, runner_name=None),
                dict(self.job, id=11, labels=["unknown"]),
                dict(self.job, id=7, started_at="2026-11-29T00:00:00Z"),
                dict(self.job, id=8, labels=["macos-latest"])]
        with patch.object(u, "pages", side_effect=[runs, jobs]) as pages:
            estimate = u.compute(["o/r"], self.now)
        self.assertIn("filter=all", pages.call_args.args[0])
        self.assertEqual(estimate["estimated_usd"], .128)
        self.assertEqual((estimate["jobs"], estimate["unknown_jobs"]), (2, 1))

    def test_private_owner_only(self):
        with patch.object(u, "pages", return_value=[dict(full_name="someone/repo", private=True)]):
            with self.assertRaises(ValueError):
                u.projects("owner")
        with patch.object(u, "pages", return_value=[dict(full_name="owner/repo", private=False)]):
            with self.assertRaises(ValueError):
                u.projects("owner")

    def test_storage(self):
        with patch.object(u, "pages", return_value=[dict(size_in_bytes=3, expired=True),
                                                    dict(size_in_bytes=10, expired=False)]):
            self.assertEqual(u.stored(["o/r"]), 10)

    @patch.object(u, "api", return_value={"login": "o"})
    @patch.object(u, "projects", return_value=["o/r"])
    @patch.object(u, "stored", return_value=2**30)
    def test_month_and_week(self, *unused):
        with patch.object(u, "compute", side_effect=lambda repos, now: dict(
                at=now.isoformat(), estimated_usd=9)) as compute:
            data = u.sample({}, self.now)
            data = u.sample(data, self.now)
            data = u.sample(data, self.now + timedelta(hours=1))
            self.assertEqual(compute.call_count, 1)
            self.assertEqual(len(data["hours"]), 2)
            self.assertEqual(u.summary(data)["missing_hours"], 23*24 + 12)
            self.assertAlmostEqual(u.summary(data)["sampled_gb_month"], 2/(31*24), places=6)
            data = u.sample(data, self.now + timedelta(days=6))
            self.assertEqual(compute.call_count, 2)
            data = u.sample(data, datetime(2027, 1, 1, tzinfo=timezone.utc))
            self.assertEqual(compute.call_count, 3)
            self.assertEqual(len(data["hours"]), 1)
            self.assertEqual(len(u.summary(data)["review"]), 2)
            self.assertEqual(u.summary(data)["projected_gb_month"], 1)

    def test_account_change_and_atomic_state(self):
        with patch.object(u, "api", return_value={"login": "another"}):
            with self.assertRaises(ValueError):
                u.sample(dict(owner="before"), self.now)
        with TemporaryDirectory() as folder:
            path = Path(folder) / "data.json"
            u.write(path, {"before": True})
            with patch.object(u.os, "replace", side_effect=OSError):
                with self.assertRaises(OSError):
                    u.write(path, {})
            self.assertEqual(json.loads(path.read_text()), {"before": True})
            self.assertEqual(list(Path(folder).iterdir()), [path])
