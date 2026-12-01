#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.15"
# dependencies = ["agents.nix", "urllib3>=2.5"]
#
# [tool.uv.sources]
# "agents.nix" = { path = "../lib", editable = true }
#
# [tool.ty.rules]
# all = "error"
# ///

import json
import logging
import pathlib
import sys
import typing

from agents.nix import (
    configure_logging,
    discovery,
    github_token_headers,
    pool,
)

log = logging.getLogger(__name__)

http = pool()
github = pool(github_token_headers())


def fetch_claudemarketplaces() -> list[str]:
    # robots.txt disallows /api/ here, as it does at skillsdirectory.com
    url = "https://claudemarketplaces.com/api/marketplaces"
    response = http.request("GET", url)
    if response.status != 200:
        raise OSError(f"HTTP {response.status} for {url}")
    listed = typing.cast(list[dict[str, typing.Any]], json.loads(response.data))
    log.info("claudemarketplaces.com: %d marketplaces", len(listed))
    return [f"github:{repo}" for m in listed if (repo := m.get("repo"))]


def fetch_github_code(out: pathlib.Path) -> None:
    # only a marketplace's manifest carries that key
    query = '"claude-plugin" filename:marketplace.json'
    discovery.code(
        github, out, [query], ignore_dirs=discovery.PLUGIN_IGNORE_DIRS
    )


def fetch_github_topics() -> list[str]:
    return discovery.topics(
        github, ["claude-code-marketplace", "claude-code-plugins"]
    )


FETCHERS = {
    "claudemarketplaces-com": fetch_claudemarketplaces,
    "github-topics": fetch_github_topics,
}


if __name__ == "__main__":
    configure_logging()
    match sys.argv[1:]:
        case ["github-code", out]:
            fetch_github_code(pathlib.Path(out))
        case [site, out] if site in FETCHERS:
            discovery.write_scan(pathlib.Path(out), site, FETCHERS[site]())
        case _:
            sys.exit("claude-code-marketplaces-scan.py <site> <out.json>")
