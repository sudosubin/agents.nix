import collections.abc
import importlib.util
import io
import pathlib
import tarfile
import types
import typing
import unittest

import urllib3
from agents.nix import Engine, Snapshot, Snapshots

ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "agent-skills-update.py"


def load_module() -> types.ModuleType:
    spec = importlib.util.spec_from_file_location("agent_skills_update", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


MOD = load_module()

MOO_AUTHORING = b"""---
name: moo-authoring
description: Use when adding or changing a skill, hook, or runtime file.
metadata:
  internal: true
---

Doctrine for authoring moo's own surfaces.
"""

NORMAL_SKILL = b"""---
name: anchor
description: Rewrite a rule so anyone applies it the same way.
---

Body text mentioning metadata.internal: true as prose.
"""


class FakeResponse:
    status = 200

    def __init__(self, payload: bytes) -> None:
        self._payload = payload

    def __enter__(self) -> typing.Self:
        return self

    def __exit__(self, *_: object) -> None:
        return None

    def stream(self, amt: int = 1 << 16) -> collections.abc.Iterator[bytes]:
        for offset in range(0, len(self._payload), amt):
            yield self._payload[offset : offset + amt]


class FakePool:
    def __init__(self, payload: bytes) -> None:
        self._payload = payload

    def request(
        self, method: str, url: str, *, preload_content: bool = True
    ) -> FakeResponse:
        assert method == "GET" and not preload_content and url
        return FakeResponse(self._payload)


def make_archive(
    entries: dict[str, bytes], symlinks: dict[str, str] | None = None
) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for path, data in entries.items():
            info = tarfile.TarInfo(f"repo-main/{path}")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        for path, target in (symlinks or {}).items():
            info = tarfile.TarInfo(f"repo-main/{path}")
            info.type = tarfile.SYMTYPE
            info.linkname = target
            tar.addfile(info)
    return buf.getvalue()


class IsInternalTest(unittest.TestCase):
    def test_detects_internal_frontmatter(self) -> None:
        cases = (
            ("moo-authoring", MOO_AUTHORING),
            ("capitalized bool", b"---\nmetadata:\n  internal: True\n---\n"),
            ("uppercase bool", b"---\nmetadata:\n  internal: TRUE\n---\n"),
            (
                "inline comments",
                (
                    b"---\nmetadata: # section\n"
                    b"  author: a\n  internal: true # hide\n---\n"
                ),
            ),
            (
                "bom and crlf",
                (
                    b"\xef\xbb\xbf---\r\nmetadata:\r\n"
                    b"    internal: true\r\n...\r\n"
                ),
            ),
            (
                "quoted keys",
                b"---\n\"metadata\":\n  'internal': true\n---\n",
            ),
            ("flow mapping", b"---\nmetadata: {internal: true}\n---\n"),
            (
                "flow mapping with hash in string",
                b'---\nmetadata: {note: "a # b", internal: true} # ok\n---\n',
            ),
        )
        for label, blob in cases:
            with self.subTest(label):
                self.assertTrue(MOD.is_internal(blob))

    def test_rejects_non_internal_and_false_positives(self) -> None:
        cases = (
            ("normal skill", NORMAL_SKILL),
            ("no frontmatter", b"metadata:\n  internal: true\n"),
            ("unclosed frontmatter", b"---\nmetadata:\n  internal: true\n"),
            (
                "body yaml block",
                (
                    b"---\nname: doc\n---\n"
                    b"```yaml\nmetadata:\n  internal: true\n```\n"
                ),
            ),
            ("top-level internal", b"---\nname: x\ninternal: true\n---\n"),
            ("false value", b"---\nmetadata:\n  internal: false\n---\n"),
            ("string true", b'---\nmetadata:\n  internal: "true"\n---\n'),
            ("numeric value", b"---\nmetadata:\n  internal: 1\n---\n"),
            (
                "other section after metadata",
                b"---\nmetadata:\n  author: a\nother:\n  internal: true\n---\n",
            ),
            (
                "nested mapping under metadata",
                b"---\nmetadata:\n  nested:\n    internal: true\n---\n",
            ),
            (
                "block scalar under metadata",
                b"---\nmetadata:\n  notes: |\n    internal: true\n---\n",
            ),
            (
                "metadata as block scalar",
                b"---\nmetadata: |\n  internal: true\n---\n",
            ),
            (
                "indented metadata in description scalar",
                b"---\ndescription: |\n  metadata:\n    internal: true\n---\n",
            ),
            (
                "nested flow mapping",
                b"---\nmetadata: {nested: {a: 1, internal: true}}\n---\n",
            ),
            ("commented out", b"---\nmetadata:\n  # internal: true\n---\n"),
            ("invalid utf-8", b"\xff\xfe---\nmetadata:\n  internal: true\n"),
        )
        for label, blob in cases:
            with self.subTest(label):
                self.assertFalse(MOD.is_internal(blob))


class SkillsInTest(unittest.TestCase):
    def test_drops_moo_authoring_and_keeps_normal_skills(self) -> None:
        files = [
            ".claude/skills/moo-authoring/SKILL.md",
            "hope/skills/anchor/SKILL.md",
            "sound/skills/find/SKILL.md",
        ]
        blobs = {
            ".claude/skills/moo-authoring/SKILL.md": MOO_AUTHORING,
            "hope/skills/anchor/SKILL.md": NORMAL_SKILL,
            "sound/skills/find/SKILL.md": NORMAL_SKILL,
        }
        self.assertEqual(
            MOD.skills_in("moo.md", files, blobs, {}),
            ["hope/skills/anchor", "sound/skills/find"],
        )

    def test_drops_internal_before_select_canonical(self) -> None:
        files = [
            ".claude/skills/dup/SKILL.md",
            "skills/dup/SKILL.md",
            "SKILL.md",
        ]
        blobs = {
            ".claude/skills/dup/SKILL.md": MOO_AUTHORING,
            "skills/dup/SKILL.md": NORMAL_SKILL,
            "SKILL.md": MOO_AUTHORING,
        }
        self.assertEqual(
            MOD.skills_in("demo", files, blobs, {}),
            ["skills/dup"],
        )

    def test_internal_filtering_runs_before_mirror_check(self) -> None:
        files = [f"skills/s{i:03d}/SKILL.md" for i in range(105)]
        blobs = {
            path: MOO_AUTHORING if i < 10 else NORMAL_SKILL
            for i, path in enumerate(files)
        }
        paths = MOD.skills_in("curated", files, blobs, {})
        self.assertEqual(len(paths), 95)
        self.assertNotIn("skills/s000", paths)
        self.assertIn("skills/s010", paths)


class FetchTreeGuardTest(unittest.TestCase):
    def _engine(self, archive: bytes) -> Engine[Snapshot]:
        pool = typing.cast(urllib3.PoolManager, FakePool(archive))
        snapshots: Snapshots[Snapshot] = Snapshots(
            pathlib.Path("/nonexistent"), "github.com"
        )
        return Engine(pool, snapshots)

    def test_fetch_tree_filters_internal_in_single_pass(self) -> None:
        archive = make_archive({
            ".claude/skills/moo-authoring/SKILL.md": MOO_AUTHORING,
            "hope/skills/anchor/SKILL.md": NORMAL_SKILL,
            "README.md": b"# moo.md\n",
        })
        _, files, blobs = self._engine(archive).fetch_tree(
            "saadshahd/moo.md",
            "abc1234",
            want=MOD.is_skill_file,
            strict=False,
        )
        self.assertEqual(
            sorted(blobs),
            [
                ".claude/skills/moo-authoring/SKILL.md",
                "hope/skills/anchor/SKILL.md",
            ],
        )
        self.assertEqual(
            MOD.skills_in("moo.md", files, blobs, {}),
            ["hope/skills/anchor"],
        )

    def test_mirror_cap_guard_avoids_crash_when_non_strict(self) -> None:
        entries = {
            f"skills/skill-{i:04d}/SKILL.md": NORMAL_SKILL for i in range(105)
        }
        archive = make_archive(entries)
        eng = self._engine(archive)

        with self.assertRaises(OSError):
            eng.fetch_tree(
                "owner/giant-mirror",
                "abc1234",
                want=MOD.is_skill_file,
                reads=100,
            )

        _, files, blobs = eng.fetch_tree(
            "owner/giant-mirror",
            "abc1234",
            want=MOD.is_skill_file,
            reads=100,
            strict=False,
        )
        self.assertEqual(blobs, {})
        self.assertEqual(MOD.skills_in("giant-mirror", files, blobs, {}), [])

    def test_non_strict_skips_unreadable_symlink_skill(self) -> None:
        archive = make_archive(
            {"skills/real/SKILL.md": NORMAL_SKILL},
            symlinks={
                ".claude/skills/link/SKILL.md": "../../../skills/real/SKILL.md"
            },
        )
        eng = self._engine(archive)

        with self.assertRaises(OSError):
            eng.fetch_tree("owner/repo", "abc1234", want=MOD.is_skill_file)

        _, files, blobs = eng.fetch_tree(
            "owner/repo",
            "abc1234",
            want=MOD.is_skill_file,
            strict=False,
        )
        self.assertEqual(list(blobs), ["skills/real/SKILL.md"])
        self.assertEqual(
            MOD.skills_in("repo", files, blobs, {}),
            [".claude/skills/link", "skills/real"],
        )


if __name__ == "__main__":
    unittest.main()
