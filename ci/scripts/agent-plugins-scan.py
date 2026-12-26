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

import pathlib
import sys

from agents.nix import configure_logging, discovery, github_token_headers, pool

http = pool(github_token_headers())


def fetch_github_code(out: pathlib.Path) -> None:
    # the schema host, which only an Agent Plugins manifest carries
    discovery.code(
        http,
        out,
        ['"agent-plugins.org/schemas" filename:plugin.json'],
        ignore_dirs=discovery.PLUGIN_IGNORE_DIRS,
    )


def fetch_github_topics() -> list[str]:
    return discovery.topics(http, ["agent-plugins"])


FETCHERS = {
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
            sys.exit("agent-plugins-scan.py <site> <out.json>")
