import collections.abc
import hashlib
import json
import logging
import os
import pathlib
import time
import typing

import urllib3

from . import code_search

log = logging.getLogger(__name__)

# GitHub counts more matches than it lets us page through.
CEILING = 1000
PAGE = 100
type ReadPage = collections.abc.Callable[
    [str, int], dict[str, typing.Any] | None
]
IGNORE_DIRS = frozenset(
    """
    node_modules .git vendor Pods .bundle .pnpm-store .venv venv
    fixtures _fixtures __fixtures__ testdata backups
    """.split()
)
PLUGIN_IGNORE_DIRS = IGNORE_DIRS | {
    "templates",
    "_example",
    "_tools",
    "conformance",
    "template-claude",
}


def ignored(
    path: str, ignore_dirs: collections.abc.Set[str] = IGNORE_DIRS
) -> bool:
    return not ignore_dirs.isdisjoint(pathlib.PurePosixPath(path).parts)


class SearchRetry(urllib3.Retry):
    def get_retry_after(
        self, response: urllib3.response.BaseHTTPResponse
    ) -> float | None:
        delay = super().get_retry_after(response)
        if delay is not None or response.status not in {403, 429}:
            return delay
        # GitHub can send a limit response without Retry-After.
        reset = response.headers.get("X-RateLimit-Reset")
        if response.headers.get("X-RateLimit-Remaining") == "0" and reset:
            return max(1, float(reset) - time.time() + 1)
        return max(60, self.get_backoff_time())


def write_scan(
    out: pathlib.Path, site: str, repos: collections.abc.Iterable[str]
) -> None:
    names: set[str] = set()

    def save() -> None:
        log.info("%s: %d repositories", site, len(names))
        out.parent.mkdir(parents=True, exist_ok=True)
        listed = {"site": site, "repositories": sorted(names)}
        pending = out.with_suffix(".tmp")
        pending.write_text(json.dumps(listed, indent=0) + "\n")
        pending.replace(out)

    try:
        names.update(repo.lower() for repo in repos)
    finally:
        save()


def get(
    http: urllib3.PoolManager, kind: str, query: str, page: int
) -> dict[str, typing.Any]:
    url = f"https://api.github.com/search/{kind}"
    fields = {"q": query, "per_page": str(PAGE), "page": str(page)}
    try:
        response = http.request(
            "GET",
            url,
            fields=fields,
            headers={**http.headers, "Accept": "application/vnd.github+json"},
            retries=SearchRetry(
                total=5,
                backoff_factor=30,
                status_forcelist=[403, 429, 500, 502, 503, 504],
            ),
        )
    except urllib3.exceptions.HTTPError as error:
        raise OSError(f"{kind} search {query!r}: {error}") from error
    log.info("%s page %d: HTTP %d", kind, page, response.status)
    if response.status != 200:
        raise OSError(f"HTTP {response.status} for {kind} search {query!r}")
    return typing.cast(dict[str, typing.Any], json.loads(response.data))


def search(
    read: ReadPage, base: str, field: str, low: int = 0, high: int | None = None
) -> collections.abc.Iterator[dict[str, typing.Any]]:
    """Every search result, split on `field` past the ceiling."""
    size = f"{low}..{high}" if high is not None else f">={low}"
    query = f"{base} {field}:{size}"
    first = read(query, 1)
    if first is None:
        return
    total = typing.cast(int, first["total_count"])
    if total > CEILING and low != high:
        middle = (low * 2 or 8) if high is None else (low + high) // 2 + 1
        yield from search(read, base, field, low, middle - 1)
        yield from search(read, base, field, middle, high)
        return
    if total > CEILING:
        log.warning("%r counts %d and cannot split further", query, total)
    elif total:
        log.info("  %s → %d", query, total)
    yield from first.get("items") or []
    for page in range(2, -(-min(total, CEILING) // PAGE) + 1):
        payload = read(query, page)
        if payload is None:
            break
        yield from payload.get("items") or []


def topics(
    http: urllib3.PoolManager, names: collections.abc.Iterable[str]
) -> list[str]:
    def read(query: str, page: int) -> dict[str, typing.Any] | None:
        try:
            return get(http, "repositories", query, page)
        except OSError as error:
            log.warning("stopped %r at page %d: %s", query, page, error)
            return None

    repos: list[str] = []
    for topic in names:
        log.info("topic:%s", topic)
        repos += [
            f"github:{item['full_name']}"
            for item in search(read, f"topic:{topic}", "stars")
        ]
    return repos


def code(
    http: urllib3.PoolManager,
    out: pathlib.Path,
    queries: list[str],
    *,
    paths: set[str] | None = None,
    filenames: set[str] | None = None,
    ignore_dirs: collections.abc.Set[str] = IGNORE_DIRS,
) -> None:
    inputs = [
        1, queries, sorted(ignore_dirs),
        sorted(paths) if paths is not None else None,
        sorted(filenames) if filenames is not None else None,
    ]  # fmt: skip
    key = hashlib.sha256(json.dumps(inputs).encode()).hexdigest()
    kind = os.environ.get("KIND", "")
    checkpoint = out.with_suffix(".checkpoint")
    state = code_search.restore(kind, checkpoint.name, key)
    known = code_search.published(kind)
    repositories = set(state["repositories"]) - known
    visited = state["pages"]
    previous = len(visited)
    budget = code_search.SearchBudget(
        int(os.environ.get("CODE_SEARCH_MINUTES", "150"))
    )

    def read(query: str, page: int) -> dict[str, typing.Any]:
        cursor = f"{page}:{query}"
        if cursor in visited:
            return {"total_count": visited[cursor]}
        log.info("code: %s (page %d)", query, page)
        result = budget.request(http, query, page, PAGE)
        visited[cursor] = result["total_count"]
        return result

    status = "stopped"
    try:
        for query in queries:
            for item in search(read, query, "size"):
                path = item.get("path", "")
                if (
                    item.get("repository")
                    and not ignored(path, ignore_dirs)
                    and (paths is None or path in paths)
                    and (
                        filenames is None
                        or pathlib.PurePosixPath(path).name in filenames
                    )
                ):
                    repo = f"github:{item['repository']['full_name'].lower()}"
                    if repo not in known:
                        repositories.add(repo)
        status = "finished"
        state["pages"] = {}
    except code_search.SearchPausedError as error:
        status = f"paused: {error}"
        if len(visited) == previous or not os.environ.get(
            "CODE_SEARCH_MINUTES"
        ):
            raise
    finally:
        state["repositories"] = sorted(repositories)
        write_scan(out, "github-code", state["repositories"])
        code_search.finish(checkpoint, state, status, len(visited) - previous)
