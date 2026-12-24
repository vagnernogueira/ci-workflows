"""Otimização do transporte, sem mudança do contrato publicado."""
import hashlib
import os
from pathlib import Path
import tempfile
import unittest
import yaml
from scripts import release


class Transport(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(root.name)
        self.dir = Path("incoming")
        self.dir.mkdir()
        self.plan = dict(profile="cli", outputs=["x.exe", "x", "x.sha256"],
                         companions={"x": "x.exe", "x.sha256": "x.exe"})
        digest = hashlib.sha256(b"binary").hexdigest()
        (self.dir / "x.exe").write_bytes(b"binary")
        (self.dir / "x.sha256").write_text(digest + "  x\n")
        (self.dir / "SHA256SUMS").write_text(
            f"{digest} *x.exe\n{digest}  x\n{release.sha256(self.dir / 'x.sha256')}  x.sha256\n")

    def test_roundtrip(self):
        for iteration in range(2):
            files = release.artifacts(self.plan)
            self.assertEqual(list(files), self.plan["outputs"])
            self.assertEqual(files["x"].read_bytes(), b"binary")
            self.assertFalse(files["x"].samefile(files["x.exe"]))

    def test_wrong_alias_checksum(self):
        f = self.dir / "SHA256SUMS"
        f.write_text(f.read_text().replace("  x\n", "  other\n"))
        with self.assertRaisesRegex(ValueError, "Hash"):
            release.artifacts(self.plan)
        self.assertFalse((self.dir / "x").exists())

    def test_missing_companion(self):
        (self.dir / "x.sha256").unlink()
        with self.assertRaises(ValueError):
            release.artifacts(self.plan)

    def test_link_is_not_missing(self):
        (self.dir / "x").symlink_to("other")
        with self.assertRaises(ValueError):
            release.artifacts(self.plan)
        self.assertFalse((self.dir / "other").exists())

    def test_web_requires_original(self):
        with self.assertRaises(ValueError):
            release.artifacts(dict(self.plan, profile="web"))


class Workflow(unittest.TestCase):
    def test_runners(self):
        jobs = yaml.safe_load(Path(".github/workflows/validate.yml").read_text())["jobs"]
        self.assertEqual(jobs["contract"]["runs-on"], "ubuntu-slim")
        self.assertEqual(jobs["check"]["runs-on"], "ubuntu-24.04")

    def test_only_pr_can_cancel(self):
        for f in ("examples/callers/delivery.yml", ".github/workflows/self-test.yml"):
            group = yaml.safe_load(Path(f).read_text())["concurrency"]
            self.assertIn("github.event.pull_request.number || github.run_id", group["group"])
            self.assertEqual(group["cancel-in-progress"], "${{ github.event_name == 'pull_request' }}")
