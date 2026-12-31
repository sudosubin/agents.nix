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

from agents.nix import (
    configure_logging,
    discovery,
    github_token_headers,
    pool,
)

http = pool(github_token_headers())


def fetch_github_code(out: pathlib.Path) -> None:
    discovery.code(
        http,
        out,
        [
            '"plugins" filename:marketplace.json path:.agents/plugins',
            '"plugins" filename:api_marketplace.json path:.agents/plugins',
        ],
        paths={
            ".agents/plugins/marketplace.json",
            ".agents/plugins/api_marketplace.json",
        },
        ignore_dirs=discovery.PLUGIN_IGNORE_DIRS,
    )


if __name__ == "__main__":
    configure_logging()
    match sys.argv[1:]:
        case ["github-code", out]:
            fetch_github_code(pathlib.Path(out))
        case _:
            sys.exit("codex-marketplaces-scan.py github-code <out.json>")
