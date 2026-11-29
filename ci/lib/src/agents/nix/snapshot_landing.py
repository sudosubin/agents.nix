import base64
import dataclasses
import hashlib
import json
import logging
import os
import subprocess
import typing

from .landing import blob_at, create_pr, edit_pr, enable_auto_merge, git

log = logging.getLogger(__name__)

BASIS = (
    "default.nix",
    "flake.nix",
    "flake.lock",
    "nix",
    ".github/workflows/validate.yml",
)
TRAILER = "Agents-Nix-Validation: "

BRANCH_QUERY = """
query($owner: String!, $repo: String!, $ref: String!,
      $snapshot: String!, $patch: String!) {
  repository(owner: $owner, name: $repo) {
    ref(qualifiedName: $ref) {
      target { ... on Commit {
        oid
        messageBody
        snapshot: file(path: $snapshot) { oid }
        patch: file(path: $patch) { oid }
      } }
      associatedPullRequests(baseRefName: "main", states: OPEN, first: 2) {
        nodes { number headRefOid autoMergeRequest { enabledAt } }
      }
    }
  }
}
"""
COMMIT_QUERY = """
mutation($input: CreateCommitOnBranchInput!) {
  createCommitOnBranch(input: $input) { commit { oid } }
}
"""


def graphql(
    query: str, variables: dict[str, typing.Any], *, missing_files: bool = False
) -> dict[str, typing.Any]:
    result = subprocess.run(
        ["gh", "api", "graphql", "--input", "-"],
        input=json.dumps({"query": query, "variables": variables}),
        capture_output=True,
        text=True,
        check=False,
    )
    try:
        payload = json.loads(result.stdout)
    except ValueError as error:
        raise OSError(
            result.stderr.strip() or "no GitHub GraphQL response"
        ) from error
    errors = payload.get("errors") or []
    # Commit.file reports a missing path as a partial GraphQL error.
    unexpected = [
        error
        for error in errors
        if not (
            missing_files
            and error.get("type") == "NOT_FOUND"
            and error.get("path", [])
            in [
                ["repository", "ref", "target", "snapshot"],
                ["repository", "ref", "target", "patch"],
            ]
        )
    ]
    if (
        unexpected
        or (result.returncode and not errors)
        or not payload.get("data")
    ):
        raise OSError(result.stderr.strip() or f"GitHub GraphQL: {unexpected}")
    return typing.cast(dict[str, typing.Any], payload["data"])


@dataclasses.dataclass(frozen=True, slots=True)
class Pull:
    number: int
    auto_merge: bool


@dataclasses.dataclass(frozen=True, slots=True)
class Head:
    oid: str
    snapshot: str | None
    patch: str | None
    message: str = ""
    pr: Pull | None = None


def branch_head(branch: str, snapshot: str, patch: str) -> Head | None:
    owner, repo = os.environ["GITHUB_REPOSITORY"].split("/", 1)
    response = graphql(
        BRANCH_QUERY,
        {
            "owner": owner,
            "repo": repo,
            "ref": f"refs/heads/{branch}",
            "snapshot": snapshot,
            "patch": patch,
        },
        missing_files=True,
    )["repository"]
    ref = response["ref"]
    if ref is None:
        return None
    pulls = ref["associatedPullRequests"]["nodes"]
    if len(pulls) > 1:
        raise OSError(f"inconsistent branch state for {branch}")
    target = ref["target"]
    pr = None
    if pulls:
        (pull,) = pulls
        if pull["headRefOid"] != target["oid"]:
            raise OSError(f"{branch} moved while reading its pull request")
        pr = Pull(pull["number"], pull["autoMergeRequest"] is not None)
    return Head(
        target["oid"],
        (target["snapshot"] or {}).get("oid"),
        (target["patch"] or {}).get("oid"),
        target["messageBody"],
        pr,
    )


def validation_basis(base: str) -> str:
    # Snapshot builds depend on these paths, not on the other moving snapshots.
    return git("ls-tree", "-z", base, "--", *BASIS)


@dataclasses.dataclass(frozen=True, slots=True)
class Proposal:
    branch: str
    file: str
    base: str
    basis: str
    title: str
    body: str
    blob: str | None
    content: bytes | None

    @property
    def patch(self) -> str:
        return self.file.removesuffix(".json") + ".patch"

    def trailer(self, base_patch: str | None, head_patch: str | None) -> str:
        # A patch might be inherited from main or added by hand on the PR.
        fields = [self.basis, self.file, self.blob, base_patch, head_patch]
        return TRAILER + hashlib.sha256(json.dumps(fields).encode()).hexdigest()


def prepare_branch(proposal: Proposal, head: Head | None) -> None:
    ref = f"refs/heads/{proposal.branch}"
    previous = head.oid if head else ""
    if previous != proposal.base:
        git(
            "push", "-q", f"--force-with-lease={ref}:{previous}", "origin",
            f"{proposal.base}:{ref}",
        )  # fmt: skip


def commit_snapshot(proposal: Proposal, head: Head, trailer: str) -> None:
    changes: dict[str, list[dict[str, str]]] = {}
    if proposal.content is None:
        deleted = [
            {"path": path}
            for path, blob in [
                (proposal.file, head.snapshot),
                (proposal.patch, head.patch),
            ]
            if blob is not None
        ]
        if deleted:
            changes["deletions"] = deleted
    elif head.snapshot != proposal.blob:
        changes["additions"] = [
            {
                "path": proposal.file,
                "contents": base64.b64encode(proposal.content).decode(),
            }
        ]
    # GitHub signs the commit and checks the head SHA; an empty fileChanges
    # pushes a fresh check without modifying any files or rebasing the PR.
    graphql(
        COMMIT_QUERY,
        {
            "input": {
                "branch": {
                    "repositoryNameWithOwner": os.environ["GITHUB_REPOSITORY"],
                    "branchName": proposal.branch,
                },
                "expectedHeadOid": head.oid,
                "fileChanges": changes,
                "message": {"headline": proposal.title, "body": trailer},
            }
        },
    )


def matches(head: Head, proposal: Proposal, trailer: str) -> bool:
    return (
        head.snapshot == proposal.blob
        and (proposal.blob is not None or head.patch is None)
        and trailer in head.message.splitlines()
    )


def publish_snapshot(
    proposal: Proposal,
) -> typing.Literal["published", "unchanged"]:
    base_patch = blob_at(proposal.base, proposal.patch)
    head = branch_head(proposal.branch, proposal.file, proposal.patch)
    after_patch = head.patch if head and proposal.blob is not None else None
    trailer = proposal.trailer(base_patch, after_patch)

    if head is None or (
        head.pr is None
        and (
            not matches(head, proposal, trailer)
            or (proposal.blob is not None and head.patch != base_patch)
        )
    ):
        prepare_branch(proposal, head)
        head = Head(
            proposal.base, blob_at(proposal.base, proposal.file), base_patch
        )
        trailer = proposal.trailer(
            base_patch, base_patch if proposal.blob is not None else None
        )

    commit = not matches(head, proposal, trailer)
    if commit:
        commit_snapshot(proposal, head, trailer)
    if head.pr is None:
        create_pr(proposal.branch, proposal.title, proposal.body)
    elif commit and head.snapshot != proposal.blob:
        edit_pr(head.pr.number, proposal.title, proposal.body)
    if head.pr is None or not head.pr.auto_merge:
        enable_auto_merge(proposal.branch)
    elif not commit:
        log.info("unchanged proposal: %s", proposal.file)
        return "unchanged"
    return "published"
