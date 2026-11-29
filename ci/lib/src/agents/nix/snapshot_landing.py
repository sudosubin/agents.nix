import base64
import collections.abc
import dataclasses
import hashlib
import html
import json
import logging
import os
import pathlib
import subprocess
import time
import typing

import urllib3

from . import publication
from .github import github_token_headers
from .landing import blob_at, git

log = logging.getLogger(__name__)

BASIS = (
    "default.nix",
    "flake.nix",
    "flake.lock",
    "nix",
    ".github/workflows/validate.yml",
)
TRAILER = "Agents-Nix-Validation: "
HTTP = urllib3.PoolManager()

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
    try:
        response = HTTP.request(
            "POST",
            "https://api.github.com/graphql",
            body=json.dumps({"query": query, "variables": variables}).encode(),
            headers=github_token_headers()
            | {
                "Content-Type": "application/json",
                "User-Agent": "agents-nix-ci",
            },
            timeout=urllib3.Timeout(total=40, connect=10),
            redirect=False,
            retries=False,  # POST may have already committed, even on timeout
        )
    except urllib3.exceptions.HTTPError as error:
        raise publication.RemoteError(str(error), retryable=True) from error
    after = response.headers.get("Retry-After")
    delay = float(after) if after and after.isdecimal() else None
    reset = response.headers.get("X-RateLimit-Reset")
    if (
        response.headers.get("X-RateLimit-Remaining") == "0"
        and reset
        and reset.isdecimal()
    ):
        delay = max(delay or 0.0, float(reset) - time.time() + 1)
    if response.status != 200:
        detail = response.data[:400].decode(errors="replace")
        raise publication.remote_error(
            f"HTTP {response.status}: {detail}", response.status, delay
        )
    try:
        payload = json.loads(response.data)
    except ValueError as error:
        raise publication.RemoteError(
            "no JSON in GitHub GraphQL response", retryable=True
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
    if unexpected or not payload.get("data"):
        raise publication.remote_error(
            f"GitHub GraphQL: {unexpected or 'no data'}", 200, delay
        )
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
        publication.run(
            "git", "push", "-q", f"--force-with-lease={ref}:{previous}",
            "origin", f"{proposal.base}:{ref}",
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


def create_pr(branch: str, title: str, body: str) -> None:
    publication.run(
        "gh", "pr", "create", "--head", branch, "--base", "main",
        "--title", title, "--body", body,
    )  # fmt: skip


def edit_pr(number: int, title: str, body: str) -> None:
    publication.run(
        "gh", "pr", "edit", str(number), "--title", title, "--body", body
    )


def pull_state(selector: str) -> dict[str, typing.Any]:
    result = publication.run(
        "gh", "pr", "view", selector,
        "--json", "state,title,body,autoMergeRequest",
    )  # fmt: skip
    return typing.cast(dict[str, typing.Any], json.loads(result))


def merge_enabled(selector: str) -> bool:
    pull = pull_state(selector)
    return pull["state"] == "MERGED" or (
        pull["state"] == "OPEN" and pull["autoMergeRequest"] is not None
    )


def enable_auto_merge(selector: str) -> None:
    publication.run("gh", "pr", "merge", "--auto", "--squash", selector)


def publish_snapshot(
    proposal: Proposal, retries: publication.Retries | None = None
) -> typing.Literal["published", "unchanged"]:
    retries = retries or publication.Retries()
    base_patch = blob_at(proposal.base, proposal.patch)

    def remote() -> Head | None:
        return branch_head(proposal.branch, proposal.file, proposal.patch)

    head = retries.read(remote)
    after_patch = head.patch if head and proposal.blob is not None else None
    trailer = proposal.trailer(base_patch, after_patch)

    if head is None or (
        head.pr is None
        and (
            not matches(head, proposal, trailer)
            or (proposal.blob is not None and head.patch != base_patch)
        )
    ):
        previous = head

        def prepared() -> bool:
            observed = remote()
            return observed is not None and observed.oid == proposal.base

        retries.write(lambda: prepare_branch(proposal, previous), prepared)
        head = Head(
            proposal.base, blob_at(proposal.base, proposal.file), base_patch
        )
        trailer = proposal.trailer(
            base_patch, base_patch if proposal.blob is not None else None
        )

    target = head

    def committed() -> bool:
        observed = remote()
        return observed is not None and matches(observed, proposal, trailer)

    commit = not matches(target, proposal, trailer)
    if commit:
        retries.write(
            lambda: commit_snapshot(proposal, target, trailer), committed
        )
    pr = target.pr
    if pr is None:

        def created() -> bool:
            observed = remote()
            return (
                observed is not None
                and observed.pr is not None
                and matches(observed, proposal, trailer)
            )

        retries.write(
            lambda: create_pr(proposal.branch, proposal.title, proposal.body),
            created,
        )
    elif commit and target.snapshot != proposal.blob:

        def edited() -> bool:
            observed = pull_state(str(pr.number))
            return (
                observed["title"] == proposal.title
                and observed["body"] == proposal.body
            )

        retries.write(
            lambda: edit_pr(pr.number, proposal.title, proposal.body), edited
        )
    if pr is None or not pr.auto_merge:
        selector = str(pr.number) if pr else proposal.branch

        def authorized() -> bool:
            return merge_enabled(selector)

        try:
            retries.write(lambda: enable_auto_merge(selector), authorized)
        except publication.RemoteError as error:
            # A PR may have merged before gh attempted to enable auto-merge.
            if error.retryable or not retries.read(authorized):
                raise
    elif not commit:
        log.info("unchanged proposal: %s", proposal.file)
        return "unchanged"
    return "published"


def publish_batch(proposals: collections.abc.Iterable[Proposal]) -> bool:
    retries = publication.Retries()
    published = unchanged = 0
    failures: list[tuple[str, str]] = []
    for proposal in proposals:
        try:
            result = publish_snapshot(proposal, retries)
        except (OSError, subprocess.CalledProcessError) as error:
            detail = " ".join(str(error).split())[:500]
            failures.append((proposal.file, detail))
            log.error("could not publish %s: %s", proposal.file, detail)
        else:
            published += result == "published"
            unchanged += result == "unchanged"

    result = (
        f"Snapshot publication: {published} published, {unchanged} unchanged, "
        f"{len(failures)} failed"
    )
    log.info("%s", result)
    if path := os.environ.get("GITHUB_STEP_SUMMARY"):
        with pathlib.Path(path).open("a") as summary:
            summary.write(f"\n{result}\n\n")
            for file, detail in failures:
                item = f"- <code>{html.escape(file)}</code>: "
                summary.write(item + html.escape(detail) + "\n")
    return not failures
