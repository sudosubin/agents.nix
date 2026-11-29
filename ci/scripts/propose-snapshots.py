#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.15"
# dependencies = ["agents.nix"]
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
import re
import sys
import typing

from agents.nix import NOTE, blob_at, configure_logging, git
from agents.nix.snapshot_landing import (
    Proposal,
    publish_batch,
    validation_basis,
)

log = logging.getLogger(__name__)

type Snapshot = dict[str, typing.Any]


def snapshot_at(rev: str, path: str) -> Snapshot | None:
    """A snapshot at a revision, or in the index when `rev` is empty."""
    text = git("show", f"{rev}:{path}", check=False)
    return typing.cast(Snapshot, json.loads(text)) if text else None


def short(rev: str) -> str:
    # a full sha reads as noise; a tag name is already as short as it gets
    return rev[:7] if re.fullmatch(r"[0-9a-f]{40}", rev) else rev


def proposal_for(
    file: str, base: str, basis: str, forges: dict[str, str], unit: str
) -> Proposal:
    key = file.removeprefix("data/").removesuffix(".json")
    kind, host, owner, repo = key.split("/")
    # the attribute path the flake exposes, which is what nixpkgs titles with
    attr = f"{kind}.{forges.get(host, host)}.{owner}.{repo}"
    branch = "update/" + re.sub(r"\.$", "-dot", key.replace("/.", "/dot-"))

    was = snapshot_at(base, file)
    now = snapshot_at("", file)
    if now is None:
        assert was is not None
        title = f"{attr}: remove"
        body = (
            "This repository was retired from collection. "
            f"It was last pinned at `{short(was['rev'])}`."
        )
    else:
        rev, version = short(now["rev"]), now["version"]
        count = sum(map(len, now["paths"].values()))
        packages = f"{count} {unit}{'' if count == 1 else 's'}"
        if was is None:
            title = f"{attr}: init at {version}"
            body = (
                f"Pinned at `{rev}`, packaging {packages}.\n\n"
                f"https://github.com/{owner}/{repo}/tree/{rev}"
            )
        else:
            old = short(was["rev"])
            # a revision can move under an unchanged version; say that instead
            moved = (old, rev) if was["version"] == version else None
            title = f"{attr}: {' → '.join(moved or (was['version'], version))}"
            body = (
                f"Pinned revision `{old}` → `{rev}`, packaging {packages}.\n\n"
                f"https://github.com/{owner}/{repo}/compare/{old}...{rev}"
            )

    return Proposal(
        branch=branch,
        file=file,
        base=base,
        basis=basis,
        title=title,
        body=f"## Summary\n\n{NOTE}\n\n{body}",
        blob=blob_at("", file) if now is not None else None,
        content=git("show", f":{file}").encode() if now is not None else None,
    )


def main(unit: str, patches: pathlib.Path) -> None:
    files = sorted(patches.rglob("shard.patch"))
    if not files:
        raise FileNotFoundError(f"no shard.patch files in {patches}")
    for patch in files:
        if patch.stat().st_size:
            git("apply", "--index", str(patch))
    changed = [
        file
        for file in git(
            "diff", "--cached", "--no-renames", "--name-only"
        ).splitlines()
        if file.endswith(".json")
    ]
    log.info("%d snapshots changed", len(changed))

    base = git("rev-parse", "HEAD").strip()
    basis = validation_basis(base)
    # a forge not listed keeps its directory name, which is already unique
    forges = typing.cast(
        dict[str, str], json.loads(pathlib.Path("nix/forges.json").read_text())
    )
    if not publish_batch(
        proposal_for(file, base, basis, forges, unit) for file in changed
    ):
        raise SystemExit(1)


if __name__ == "__main__":
    configure_logging()
    match sys.argv[1:]:
        case [unit, patches]:
            main(unit, pathlib.Path(patches))
        case _:
            sys.exit("propose-snapshots.py <unit> <patches/>")
