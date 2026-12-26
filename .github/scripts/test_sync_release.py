"""Replay the published 0.14.0 snapshot. All proposal requests are mocked."""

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

    @patch.object(sync, "api")
    def test_no_privileged_calls_off_main_or_without_job_identity(self, api):
        env = dict(GITHUB_ACTIONS="true", GITHUB_REPOSITORY=sync.TAP, GH_TOKEN="mock",
                   GITHUB_REF="refs/heads/main", GITHUB_EVENT_NAME="schedule")
        for override in (dict(GITHUB_EVENT_NAME="pull_request"), dict(GH_TOKEN=""),
                         dict(GITHUB_REPOSITORY="fork/tap"), dict(GITHUB_REF="refs/heads/other")):
            with patch.dict(sync.os.environ, {**env, **override}, clear=True):
                with self.assertRaisesRegex(ValueError, "trusted default-branch"):
                    sync.main("propose")
        api.assert_not_called()

    @patch.object(sync, "api")
    def test_existing_pr_branch_or_moved_main_cannot_write(self, api):
        for responses in ([{"object": {"sha": "stale"}}],
                          [{"object": {"sha": "base"}}, [{"number": 1}], [{"filename": str(sync.FORMULA)}]],
                          [{"object": {"sha": "base"}}, [], [{"ref": "exists"}]]):
            api.side_effect = responses
            with self.assertRaises(ValueError):
                sync.propose("base", "0.14.0", self.current)
        self.assertFalse(any(call.kwargs for call in api.call_args_list))

    @patch.object(sync, "api")
    def test_manual_rename_or_truncated_pr_list_cannot_write(self, api):
        renamed = {"filename": "new.rb", "previous_filename": "Formula/branchbox.rb"}
        for responses in ([[{"number": 5}], [renamed]], [[{}] * 100],
                          [[{"number": 5}], [{"filename": "README.md"}] * 100]):
            api.side_effect = [{"object": {"sha": "base"}}, *responses]
            with self.assertRaises(ValueError):
                sync.propose("base", "0.14.0", self.current)
        self.assertFalse(any(call.kwargs for call in api.call_args_list))

    @patch.object(sync, "api")
    def test_draft_proposal_changes_only_formula(self, api):
        api.side_effect = [{"object": {"sha": "base"}}, [{"number": 5}], [{"filename": "README.md"}],
                           [], {"tree": {"sha": "original"}},
                           {"sha": "tree"}, {"sha": "commit"}, {}, {"html_url": "mock draft"}]
        sync.propose("base", "0.14.0", self.current)
        tree, commit, ref, pr = api.call_args_list[-4:]
        self.assertEqual(tree.kwargs["base_tree"], "original")
        self.assertEqual(tree.kwargs["tree"], [dict(path="Formula/branchbox.rb", mode="100644",
                                                   type="blob", content=self.current)])
        self.assertEqual(commit.kwargs["parents"], ["base"])
        self.assertEqual(ref.kwargs, dict(ref="refs/heads/automation/branchbox-v0.14.0", sha="commit"))
        self.assertEqual(pr.kwargs["base"], "main")
        self.assertTrue(pr.kwargs["draft"])


if __name__ == "__main__":
    unittest.main()
