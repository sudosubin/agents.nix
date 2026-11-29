import json
import logging
import os
import typing

import urllib3

log = logging.getLogger(__name__)
GONE_STATUSES = frozenset({403, 404, 410, 451})


class Error(typing.TypedDict, total=False):
    type: str
    path: list[str | int]
    message: str


class Payload[T](typing.TypedDict, total=False):
    data: dict[str, T | None] | None
    errors: list[Error]


def github_token_headers() -> dict[str, str]:
    if token := os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN"):
        return urllib3.make_headers(basic_auth=f"x-access-token:{token}")
    return {}


def _is_tos_blocked(http: urllib3.PoolManager, owner_repo: str) -> bool:
    try:
        response = http.request(
            "GET",
            f"https://api.github.com/repos/{owner_repo}",
            redirect=False,
            retries=False,
            timeout=10.0,
        )
    except urllib3.exceptions.HTTPError as error:
        log.warning("could not confirm access to %s: %s", owner_repo, error)
        return False
    if response.status != 403 or "Retry-After" in response.headers:
        return False
    try:
        body = json.loads(response.data)
    except ValueError:
        return False
    match body:
        case {"block": {"reason": "tos"}}:
            log.info(
                "GitHub blocked access to %s for a ToS violation", owner_repo
            )
            return True
        case _:
            return False


def _head(
    http: urllib3.PoolManager, url: str
) -> urllib3.BaseHTTPResponse | None:
    try:
        response = http.request("HEAD", url, redirect=False)
    except urllib3.exceptions.HTTPError as error:
        log.warning("could not reach %s: %s", url, error)
        return None
    if response.status in {403, 429} and "Retry-After" in response.headers:
        log.warning("throttled asking about %s", url)
        return None
    return response


def is_gone(http: urllib3.PoolManager, url: str) -> bool:
    response = _head(http, url)
    return response is not None and response.status in GONE_STATUSES


def is_repository_gone(http: urllib3.PoolManager, owner_repo: str) -> bool:
    """Confirm that a repository missing from GraphQL is unavailable."""
    response = _head(http, f"https://github.com/{owner_repo}")
    if response is None:
        return False
    if response.status in GONE_STATUSES:
        return True
    # GitHub can serve a disabled-repository page with status 200.
    content_type = response.headers.get("Content-Type", "")
    return (
        response.status == 200
        and content_type.split(";", 1)[0].strip().lower() == "text/html"
        and _is_tos_blocked(http, owner_repo)
    )


def is_too_many_gone(missing: int, total: int) -> bool:
    # 5% of a small kind is none, so a handful may always go
    return missing > max(total * 0.05, 5)


def is_not_found(payload: Payload[typing.Any]) -> set[str | int]:
    return {
        error["path"][0]
        for error in payload.get("errors") or []
        if error.get("type") == "NOT_FOUND" and error.get("path")
    }


def graphql[T](http: urllib3.PoolManager, query: str) -> Payload[T]:
    body = json.dumps({"query": query}).encode()
    try:
        response = http.request(
            "POST",
            "https://api.github.com/graphql",
            body=body,
            retries=urllib3.Retry(
                total=5,
                backoff_factor=2.0,
                allowed_methods=None,
                status_forcelist=[403, 429, 500, 502, 503, 504],
                raise_on_status=False,
            ),
        )
    except urllib3.exceptions.HTTPError as error:
        raise OSError(f"GraphQL API unreachable: {error}") from error
    if response.status != 200:
        raise OSError(f"HTTP {response.status} from the GraphQL API")
    return typing.cast(Payload[T], json.loads(response.data))
