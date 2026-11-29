import dataclasses
import json
import subprocess
import unittest
from unittest.mock import patch

from agents.nix import snapshot_landing as landing


class SnapshotLandingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.proposal = landing.Proposal(
            branch="update/agent-skills/github.com/example/repo",
            file="data/agent-skills/github.com/example/repo.json",
            base="main-commit",
            basis="build-inputs",
            title="example: 1 → 2",
            body="New snapshot",
            blob="candidate",
            content=b'{"rev": "new"}\n',
        )
        self.blob_at = self.enterContext(patch.object(landing, "blob_at"))
        self.blob_at.side_effect = lambda _, path: (
            "main-patch" if path.endswith(".patch") else "main-snapshot"
        )
        self.remote = self.enterContext(patch.object(landing, "branch_head"))
        self.prepare = self.enterContext(
            patch.object(landing, "prepare_branch")
        )
        self.commit = self.enterContext(
            patch.object(landing, "commit_snapshot")
        )
        self.create = self.enterContext(patch.object(landing, "create_pr"))
        self.edit = self.enterContext(patch.object(landing, "edit_pr"))
        self.merge = self.enterContext(
            patch.object(landing, "enable_auto_merge")
        )

    def test_same_candidate_on_new_main_has_no_writes(self) -> None:
        p = self.proposal
        self.remote.return_value = landing.Head(
            "head",
            p.blob,
            "manual-patch",
            p.trailer("main-patch", "manual-patch"),
            landing.Pull(42, True),
        )
        self.assertEqual(landing.publish_snapshot(p), "unchanged")
        self.assertEqual(
            landing.publish_snapshot(
                dataclasses.replace(p, base="another-main")
            ),
            "unchanged",
        )
        for write in (
            self.prepare,
            self.commit,
            self.create,
            self.edit,
            self.merge,
        ):
            write.assert_not_called()

    def test_match_without_auto_merge_only_enables_auto_merge(self) -> None:
        p = self.proposal
        self.remote.return_value = landing.Head(
            "head",
            p.blob,
            "main-patch",
            p.trailer("main-patch", "main-patch"),
            landing.Pull(42, False),
        )
        landing.publish_snapshot(p)
        self.merge.assert_called_once_with(p.branch)
        self.commit.assert_not_called()
        self.edit.assert_not_called()
        self.create.assert_not_called()

    def test_changed_validation_inputs_refresh_existing_head(self) -> None:
        p = self.proposal
        for edit in (
            {"basis": "new-nix-code"},
            {"head_patch": "updated-manual-patch"},
            {"base_patch": "updated-main-patch"},
        ):
            with self.subTest(edit=edit):
                target = dataclasses.replace(
                    p, basis=edit.get("basis", p.basis)
                )
                head_patch = edit.get("head_patch", "manual-patch")
                self.blob_at.return_value = edit.get("base_patch", "main-patch")
                self.blob_at.side_effect = None
                head = landing.Head(
                    "head",
                    p.blob,
                    head_patch,
                    p.trailer("main-patch", "manual-patch"),
                    landing.Pull(42, True),
                )
                self.remote.return_value = head
                self.commit.reset_mock()
                landing.publish_snapshot(target)
                self.commit.assert_called_once_with(
                    target,
                    head,
                    target.trailer(self.blob_at.return_value, head_patch),
                )
        self.prepare.assert_not_called()
        self.edit.assert_not_called()

    def test_new_candidate_only_writes_snapshot_on_current_head(self) -> None:
        p = self.proposal
        head = landing.Head(
            "head", "old-candidate", "manual-patch", pr=landing.Pull(42, True)
        )
        self.remote.return_value = head
        landing.publish_snapshot(p)
        self.commit.assert_called_once_with(
            p, head, p.trailer("main-patch", "manual-patch")
        )
        self.edit.assert_called_once_with(42, p.title, p.body)
        self.prepare.assert_not_called()

    def test_prepared_branch_without_pr_is_reused(self) -> None:
        p = self.proposal
        self.remote.return_value = landing.Head(
            "head", p.blob, "main-patch", p.trailer("main-patch", "main-patch")
        )
        landing.publish_snapshot(p)
        self.prepare.assert_not_called()
        self.commit.assert_not_called()
        self.create.assert_called_once_with(p.branch, p.title, p.body)
        self.merge.assert_called_once_with(p.branch)

    def test_removal_deletes_patch_once(self) -> None:
        p = dataclasses.replace(self.proposal, blob=None, content=None)
        head = landing.Head(
            "head", "candidate", "manual-patch", pr=landing.Pull(42, True)
        )
        self.remote.return_value = head
        landing.publish_snapshot(p)
        self.commit.assert_called_once_with(
            p, head, p.trailer("main-patch", None)
        )
        self.remote.return_value = landing.Head(
            "new-head",
            None,
            None,
            p.trailer("main-patch", None),
            landing.Pull(42, True),
        )
        self.assertEqual(landing.publish_snapshot(p), "unchanged")
        self.assertEqual(self.commit.call_count, 1)


class CommitTests(unittest.TestCase):
    @patch.dict("os.environ", {"GITHUB_REPOSITORY": "example/agents.nix"})
    @patch.object(landing, "graphql")
    def test_signed_commit_uses_expected_head_and_preserves_other_files(
        self, graphql: unittest.mock.MagicMock
    ) -> None:
        p = landing.Proposal(
            "branch",
            "repo.json",
            "base",
            "basis",
            "title",
            "body",
            "blob",
            b"{}",
        )
        landing.commit_snapshot(
            p, landing.Head("head", "old", "manual-patch"), "fingerprint"
        )
        request = graphql.call_args.args[1]["input"]
        self.assertEqual(request["expectedHeadOid"], "head")
        self.assertEqual(
            request["fileChanges"],
            {"additions": [{"path": "repo.json", "contents": "e30="}]},
        )
        landing.commit_snapshot(
            p, landing.Head("head", "blob", "manual-patch"), "fingerprint"
        )
        self.assertEqual(graphql.call_args.args[1]["input"]["fileChanges"], {})
        landing.commit_snapshot(
            dataclasses.replace(p, blob=None, content=None),
            landing.Head("head", "old", "manual-patch"),
            "fingerprint",
        )
        self.assertEqual(
            graphql.call_args.args[1]["input"]["fileChanges"],
            {"deletions": [{"path": "repo.json"}, {"path": "repo.patch"}]},
        )

    @patch.object(landing.subprocess, "run")
    def test_only_missing_blob_errors_are_accepted(
        self, run: unittest.mock.MagicMock
    ) -> None:
        payload = {
            "data": {"repository": {"ref": None}},
            "errors": [
                {
                    "type": "NOT_FOUND",
                    "path": ["repository", "ref", "target", "patch"],
                }
            ],
        }
        run.return_value = subprocess.CompletedProcess(
            [], 1, json.dumps(payload), "missing"
        )
        self.assertEqual(
            landing.graphql("query", {}, missing_files=True), payload["data"]
        )
        payload["errors"][0]["path"] = ["repository"]
        run.return_value.stdout = json.dumps(payload)
        with self.assertRaises(OSError):
            landing.graphql("query", {}, missing_files=True)
