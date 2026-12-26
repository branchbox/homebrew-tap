"""Replay the public 0.14.0 release against two historical formulas."""

import copy
import subprocess
import unittest
from unittest.mock import patch

import sync_release as sync


def snapshot(commit):
    return subprocess.check_output(["git", "show", f"{commit}:{sync.FORMULA}"], text=True)


class Replay(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.old = snapshot("5399b8f3a5a757bd8421224d35f9dd8ea2e54035")
        cls.current = snapshot("db7b328db562eb6df29395fdb061addaeb490f35")
        cls.meta = sync.metadata(fixture=True)
        cls.manifest = sync.download(sync.SOURCE + "/download/v0.14.0/checksums.txt")

    def check(self, meta=None, manifest=None):
        data = self.manifest if manifest is None else manifest
        return sync.release(self.meta if meta is None else meta, lambda *_: data)

    def test_current_noop_and_previous_exact_update(self):
        version, hashes = self.check()
        self.assertEqual(version, "0.14.0")
        self.assertEqual(sync.render(self.current, version, hashes), self.current)
        self.assertEqual(sync.render(self.old, version, hashes), self.current)

    @patch.object(sync, "download")
    @patch.object(sync.subprocess, "check_output", return_value=b"{}")
    def test_metadata_uses_fixed_public_api_in_actions(self, command, download):
        with patch.dict(sync.os.environ, {"GITHUB_ACTIONS": "true", "GH_TOKEN": "mock"}, clear=True):
            for fixture, path in ((False, "latest"), (True, "tags/v0.14.0")):
                sync.metadata(fixture)
                command.assert_called_with(["gh", "api", "--hostname", "github.com",
                                            "repos/branchbox/branchbox/releases/" + path])
        download.assert_not_called()

    @patch.object(sync, "metadata")
    @patch.object(sync, "FORMULA")
    def test_verify_uses_only_the_validated_plan(self, formula, metadata):
        version, hashes = self.check()
        formula.is_symlink.return_value = False
        formula.read_text.return_value = self.old
        env = dict(VERSION=version, PLANNED_HASHES=",".join(hashes),
                   PLANNED_SHA256=sync.sha(self.current.encode()))
        for change in (dict(VERSION="1.0.0\n"), dict(PLANNED_HASHES=",".join(hashes[:-1])),
                       dict(PLANNED_HASHES=",".join(hashes[:-1] + ["x" * 64])),
                       dict(PLANNED_SHA256="0" * 64)):
            with patch.dict(sync.os.environ, {**env, **change}, clear=True), self.assertRaises(ValueError):
                sync.main("verify")
        formula.write_text.assert_not_called()
        with patch.dict(sync.os.environ, env, clear=True):
            sync.main("verify")
        formula.write_text.assert_called_once_with(self.current)
        metadata.assert_not_called()

    def test_reject_nonstable_or_unpublished(self):
        for bad in (dict(draft=True), dict(prerelease=True), dict(published_at=None),
                    dict(tag_name="v0.14.0-rc.1"), dict(tag_name="v00.14.0"),
                    dict(tag_name="v0.14.0\n"), dict(html_url="https://example.org")):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.check({**self.meta, **bad})

    def test_missing_duplicate_foreign_or_mismatched_asset(self):
        assets = self.meta["assets"]
        for missing in assets:
            bad = [a for a in assets if a != missing]
            with self.assertRaises(ValueError):
                self.check({**self.meta, "assets": bad})
        for bad in (assets + assets[:1], [{**assets[0], "state": "new"}] + assets[1:],
                    [{**assets[0], "browser_download_url": "https://example.org"}] + assets[1:],
                    [{**assets[0], "digest": "sha256:" + "0" * 64}] + assets[1:]):
            with self.assertRaises(ValueError):
                self.check({**self.meta, "assets": bad})

    def test_manifest_must_be_complete_unique_and_verified(self):
        with self.assertRaisesRegex(ValueError, "manifest digest"):
            self.check(manifest=self.manifest + b" ")
        line = self.manifest.splitlines(keepends=True)[0]
        for bad in (self.manifest + line, self.manifest[len(line):], b"bad hash\n"):
            meta = copy.deepcopy(self.meta)
            entry = next(a for a in meta["assets"] if a["name"] == "checksums.txt")
            entry.update(digest="sha256:" + sync.sha(bad), size=len(bad))
            with self.assertRaises(ValueError):
                self.check(meta, bad)

    def test_wrong_archive_bytes(self):
        version, hashes = self.check()
        with self.assertRaisesRegex(ValueError, "archive digest"):
            sync.verify_archives(version, hashes, lambda *_: b"wrong")

    def test_rollback_retag_and_formula_drift(self):
        version, hashes = self.check()
        with self.assertRaisesRegex(ValueError, "rollback"):
            sync.render(self.current, "0.13.4", hashes)
        with self.assertRaisesRegex(ValueError, "same version"):
            sync.render(self.current, version, list(reversed(hashes)))
        for bad in (self.old + '  version "0.13.4"\n', self.old.replace("github.com", "example.org")):
            with self.assertRaises(ValueError):
                sync.render(bad, version, hashes)

    @patch.object(sync, "metadata")
    @patch.object(sync, "FORMULA")
    def test_no_proposal_mode(self, formula, metadata):
        with self.assertRaisesRegex(ValueError, "unknown mode"):
            sync.main("propose")
        metadata.assert_not_called()
        formula.write_text.assert_not_called()

    @patch.object(sync, "verify_archives")
    @patch.object(sync, "metadata")
    @patch.object(sync, "FORMULA")
    def test_noop_schedule_skips_downloads_but_dispatch_checks_archives(self, formula, metadata, verify):
        metadata.return_value = self.meta
        formula.is_symlink.return_value = False
        formula.read_text.return_value = self.current
        release = self.check()
        with patch.object(sync, "release", return_value=release):
            for event in ("schedule", "workflow_dispatch"):
                with patch.dict(sync.os.environ, {"GITHUB_EVENT_NAME": event}, clear=True):
                    sync.main("plan")
                if event == "schedule":
                    verify.assert_not_called()
        verify.assert_called_once_with(*release)
        formula.write_text.assert_not_called()


if __name__ == "__main__":
    unittest.main()
