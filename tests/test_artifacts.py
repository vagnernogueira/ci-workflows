"""Somente os IDs da matriz CLI comprovadamente publicada podem ser excluídos."""
import io
import json
import unittest
from unittest.mock import patch
import zipfile

from scripts import artifacts as a


class Cleanup(unittest.TestCase):
    def setUp(self):
        self.repo = "owner/product"
        self.sha = "a" * 40
        self.tag = "v1.0.0"
        self.policy = a.policy.load(dict(target=dict(sha=self.sha, version="v1.0.0"), accepted=[]))
        self.run = dict(id=7, head_sha=self.sha, head_branch=self.tag, status="completed", event="push",
                        conclusion="success", repository={"full_name": self.repo},
                        path=".github/workflows/delivery.yml",
                        referenced_workflows=[dict(path=a.CENTRAL + self.sha, sha=self.sha)])
        self.plan = dict(profile="cli", outputs=["tool"], matrix=[dict(output="tool")],
                         tag=self.tag, action="release", sha=self.sha, single=True)
        manifest = dict(self.plan, run=f"https://github.com/{self.repo}/actions/runs/7")
        sums = {"tool": a.digest(b"binary"),
                "delivery-release.json": a.digest((json.dumps(manifest, indent=2) + "\n").encode())}
        sums["SHA256SUMS"] = a.digest("".join(f"{sums[n]}  {n}\n" for n in sorted(sums)).encode())
        self.record = dict(schema=1, repository=self.repo, run="7", attempt=1, tag=self.tag,
                           sha=self.sha, plan=self.plan, manifest=manifest, assets=sums)
        self.raw = json.dumps(self.record).encode()
        self.rel = dict(tag_name=self.tag, name=self.tag, target_commitish=self.sha, draft=False,
                        prerelease=False, published_at="date", author=dict(login=a.release.BOT),
                        body=a.release.marker("7", 1, self.raw),
                        assets=[dict(name=n, state="uploaded", digest="sha256:" + h) for n,h in sums.items()])
        self.item = dict(id=31, name="cli-tool", workflow_run=self.run, size_in_bytes=14)
        self.proof = dict(self.item, id=33, name="delivery-evidence-7-1")
        self.items = [self.item, self.proof, dict(self.item, id=37, name="cli-other")]

    def check(self):
        return a.verify(self.repo, self.run, self.items, self.rel, self.raw, self.plan)

    def test_only_cli_outputs(self):
        self.assertEqual(self.check(), [(31, "cli-tool", 14)])
        self.item["workflow_run"] = dict(self.run, id=123)
        self.assertEqual(self.check(), [])

    def test_bad_release(self):
        for field, value in dict(draft=True, prerelease=True, published_at=None, author={"login":"x"},
                                 target_commitish="main", assets=[], body="old", name="v1.1.0").items():
            with self.subTest(field=field), patch.dict(self.rel, {field: value}), self.assertRaises(ValueError):
                self.check()
        self.rel["assets"][0]["digest"] = "sha256:" + "f"*64
        with self.assertRaises(ValueError):
            self.check()

    def test_evidence_integrity(self):
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w") as out:
            out.writestr("evidence-7-1.json", self.raw)
        archive = stream.getvalue()
        self.proof.update(digest="sha256:" + a.digest(archive), size_in_bytes=len(archive))
        with patch.object(a, "gh", return_value=archive):
            self.assertEqual(a.evidence(self.repo, self.proof, "7", 1), self.raw)
            with self.assertRaises(ValueError):
                a.evidence(self.repo, self.proof, "7", 2)
            self.proof["digest"] = ""
            with self.assertRaises(ValueError):
                a.evidence(self.repo, self.proof, "7", 1)

    def test_do_not_touch_failures_or_untrusted_runs(self):
        for changes in [dict(status="in_progress"), dict(conclusion="failure"), dict(conclusion="cancelled"),
                        dict(event="pull_request"), dict(referenced_workflows=[]), dict(path="other.yml")]:
            with patch.object(a, "api", return_value=dict(self.run, **changes)) as api:
                self.assertEqual(a.candidates(self.repo, 7, self.policy), [])
                api.assert_called_once()

    def test_preview_then_unchanged(self):
        project = dict(private=True, full_name=self.repo, archived=False)
        with patch.object(a, "api", return_value=project), patch.object(a, "artifacts", return_value=self.items), \
                patch.object(a, "candidates", return_value=self.check()) as candidates, patch.object(a,"gh") as gh:
            a.cleanup(self.repo, self.policy, False)
            gh.assert_not_called()
            candidates.side_effect=[self.check(), []]
            with self.assertRaises(ValueError):
                a.cleanup(self.repo, self.policy, True)
            gh.assert_not_called()
            candidates.side_effect=None
            a.cleanup(self.repo, self.policy, True)
            gh.assert_called_once_with("repos/owner/product/actions/artifacts/31","--method","DELETE","--silent")
