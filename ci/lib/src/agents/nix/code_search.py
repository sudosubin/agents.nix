import datetime
import io
import json
import logging
import operator
import os
import pathlib
import subprocess
import time
import typing
import zipfile

import urllib3

log = logging.getLogger(__name__)


class Checkpoint(typing.TypedDict):
    key: str
    pages: dict[str, int]
    repositories: list[str]
    last_complete: str | None


class SearchPausedError(OSError):
    """There is work to resume after a timeout or transient error."""


def api(path: str) -> bytes:
    return subprocess.run(
        ["gh", "api", path], capture_output=True, check=True, timeout=15
    ).stdout


def restore(kind: str, file: str, key: str) -> Checkpoint:
    empty: Checkpoint = dict(
        key=key, pages={}, repositories=[], last_complete=None
    )
    if not kind or os.environ.get("GITHUB_REF") != "refs/heads/main":
        return empty

    repo = os.environ["GITHUB_REPOSITORY"]
    actions = f"repos/{repo}/actions"
    name = f"scan-{kind}-github-code"
    result = json.loads(api(f"{actions}/artifacts?name={name}&per_page=20"))
    artifacts = typing.cast(list[dict[str, typing.Any]], result["artifacts"])
    for artifact in sorted(
        artifacts, key=operator.itemgetter("id"), reverse=True
    ):
        run = artifact.get("workflow_run") or {}
        if (
            artifact["expired"]
            or run.get("head_branch") != "main"
            or run.get("head_repository_id")
            != int(os.environ["GITHUB_REPOSITORY_ID"])
        ):
            continue
        source = json.loads(api(f"{actions}/runs/{run['id']}"))
        if source["path"] != f".github/workflows/{kind}-fetch.yml" or source[
            "event"
        ] not in {"schedule", "workflow_dispatch"}:
            continue
        with zipfile.ZipFile(
            io.BytesIO(api(f"{actions}/artifacts/{artifact['id']}/zip"))
        ) as archive:
            if file not in archive.namelist():
                continue
            state = typing.cast(Checkpoint, json.loads(archive.read(file)))
        if state["key"] == key:
            return state
    return empty


def published(kind: str) -> set[str]:
    if not kind:
        return set()
    try:
        found = subprocess.run(
            ["git", "show", f"HEAD:data/{kind}/sources.json"],
            capture_output=True,
            check=True,
            timeout=20,
        )
    except subprocess.SubprocessError:
        log.warning("could not read sources.json; keeping pending candidates")
        return set()
    sources = json.loads(found.stdout)
    return {
        repo
        for name, source in sources.items()
        if "github-code" in source.get("via", [])
        for repo in (name, *source.get("was", []))
    }


class SearchBudget:
    def __init__(self, minutes: int) -> None:
        self.deadline = time.monotonic() + minutes * 60
        self.next_request = 0.0

    def request(
        self, http: urllib3.PoolManager, query: str, page: int, size: int
    ) -> dict[str, typing.Any]:
        url = "https://api.github.com/search/code"
        for attempt in range(3):
            now = time.monotonic()
            delay = max(0.0, self.next_request - now)
            if now + delay + 45 >= self.deadline:
                raise SearchPausedError("time budget reached")
            if delay:
                time.sleep(delay)
            self.next_request = time.monotonic() + 6.2
            try:
                response = http.request(
                    "GET",
                    url,
                    fields={
                        "q": query,
                        "per_page": str(size),
                        "page": str(page),
                    },
                    retries=False,
                    timeout=urllib3.Timeout(connect=10, read=30),
                )
            except urllib3.exceptions.HTTPError as error:
                raise SearchPausedError(f"code search: {error}") from error

            headers = response.headers
            reset = headers.get("X-RateLimit-Reset", "")
            limited = headers.get("X-RateLimit-Remaining") == "0"
            retry_after = headers.get("Retry-After", "")
            if limited and reset.isdecimal():
                self.defer(float(reset) - time.time() + 1)
            if response.status == 200:
                payload = typing.cast(
                    dict[str, typing.Any], json.loads(response.data)
                )
                if payload.get("incomplete_results"):
                    raise SearchPausedError(
                        "GitHub returned an incomplete page"
                    )
                return payload
            throttled = response.status == 429 or (
                response.status == 403
                and (
                    limited
                    or retry_after
                    or b"rate limit" in response.data.lower()
                )
            )
            if not throttled and response.status not in {500, 502, 503, 504}:
                raise OSError(
                    f"code search HTTP {response.status}: {query} page {page}"
                )
            if attempt == 2:
                raise SearchPausedError(
                    f"HTTP {response.status}: {query} page {page}"
                )
            delay = (
                float(retry_after)
                if retry_after.isdecimal()
                else (60 if throttled else 2 ** (attempt + 1))
            )
            self.defer(delay)
        raise AssertionError("unreachable")

    def defer(self, delay: float) -> None:
        self.next_request = max(self.next_request, time.monotonic() + delay)


def finish(
    path: pathlib.Path, state: Checkpoint, status: str, pages: int
) -> None:
    if status == "finished":
        state["last_complete"] = datetime.datetime.now(datetime.UTC).isoformat(
            timespec="seconds"
        )
    if os.environ.get("CODE_SEARCH_MINUTES"):
        path.write_text(json.dumps(state, separators=(",", ":")) + "\n")
    recorded = state["last_complete"] or "not recorded"
    message = (
        f"GitHub code search {status} "
        f"({pages} new pages; last finished: {recorded})."
    )
    log.info("%s", message)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with pathlib.Path(summary).open("a") as out:
            out.write(f"\n{message}\n")
