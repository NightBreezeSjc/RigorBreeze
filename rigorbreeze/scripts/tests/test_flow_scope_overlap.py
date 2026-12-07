from __future__ import annotations

import json
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import flow_parallel
from flow_test_support import FlowTestCase


class ScopeOverlapTests(unittest.TestCase):
    def test_equivalent_lexical_scopes_overlap_in_both_directions(self) -> None:
        pairs = (
            ("./src", "src/file.py"),
            ("src//./nested", "src/nested/file.py"),
            ("/src///", "src"),
            ("./src/.hidden", "src/.hidden/value"),
            ("./src/**/*.py", "src/nested/file.py"),
            ("src//file?.py", "src/file1.py"),
            ("./src/[ab].py", "src/a.py"),
        )
        for left, right in pairs:
            with self.subTest(left=left, right=right):
                self.assertTrue(flow_parallel.patterns_overlap(left, right))
                self.assertTrue(flow_parallel.patterns_overlap(right, left))

    def test_prefix_dotfile_parent_and_alias_boundaries_remain_distinct(self) -> None:
        pairs = (
            ("./src", "sourceRoot/file.py"),
            ("src//nested", "src/nested-extra/file.py"),
            ("./.git", "git/config"),
            ("./src/.hidden", "src/hidden/value"),
            ("src/../docs", "docs/file.py"),
            ("src/../docs", "src/docs/file.py"),
            ("alias", "src/file.py"),
            ("./src/**/*.py", "docs/file.py"),
        )
        for left, right in pairs:
            with self.subTest(left=left, right=right):
                self.assertFalse(flow_parallel.patterns_overlap(left, right))
                self.assertFalse(flow_parallel.patterns_overlap(right, left))

    def test_empty_legacy_scopes_remain_conservatively_broad(self) -> None:
        for empty in ("", "/", "///"):
            with self.subTest(scope=empty):
                self.assertTrue(flow_parallel.patterns_overlap(empty, "docs/file.py"))
                self.assertTrue(flow_parallel.patterns_overlap("docs/file.py", empty))


class StatusScopeOverlapTests(FlowTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.init_git()
        for relative in ("src/file.py", "sourceRoot/file.py", "docs/readme.md"):
            path = self.root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("baseline\n", encoding="utf-8")
        self.commit_all("Create scoped writer fixtures")
        self.writer = self.add_worktree("writer")
        self.unrelated = self.add_worktree("unrelated")
        self.registry = self.root / ".git/rigorbreeze/registry.json"
        self.registry.parent.mkdir(parents=True, exist_ok=True)
        self.contract = self.root / ".git/rigorbreeze/records/changes/WRITER.md"
        self.contract.parent.mkdir(parents=True, exist_ok=True)

    def add_worktree(self, name: str) -> Path:
        path = self.root / name
        subprocess.run(
            ["git", "worktree", "add", "-q", "-b", name, str(path)],
            cwd=self.root,
            check=True,
        )
        return path

    def register(self, *, integrated: bool = False) -> None:
        self.registry.write_text(
            json.dumps(
                {
                    "version": 1,
                    "tasks": {
                        "WRITER": {
                            "worktree": str(self.writer),
                            "branch": "writer",
                            "allowedScope": ["stale-registry-scope"],
                            "integrated": integrated,
                        },
                        "UNRELATED": {
                            "worktree": str(self.unrelated),
                            "branch": "unrelated",
                            "allowedScope": ["./docs"],
                        },
                    },
                }
            ),
            encoding="utf-8",
        )
        self.contract.write_text(
            "# WRITER: Update the scoped source\n\n"
            "Risk: L1\nTask-Origin: user\nWaiting-On: none\nDepends-On: none\n\n"
            "## Allowed scope\n- ./src\n\n"
            "## Acceptance criteria\n- RQ-1: Preserve scoped source behavior.\n\n"
            "## Runtime resources\n- none\n",
            encoding="utf-8",
        )

    def query(self, target: str) -> dict[str, object]:
        return json.loads(self.run_flow("status", "--json", "--path", target).stdout)

    def targets(self) -> tuple[str, ...]:
        return "src/file.py", "./src/file.py", str(self.root / "src/file.py")

    def test_public_status_finds_dotted_contract_scope_without_rewriting_records(
        self,
    ) -> None:
        self.register()
        original = self.registry.read_bytes(), self.contract.read_bytes()
        for target in self.targets():
            with self.subTest(target=target):
                payload = self.query(target)
                self.assertEqual(payload["nextAction"]["kind"], "safety-stop")
                self.assertEqual(
                    [writer["taskId"] for writer in payload["activeWriters"]],
                    ["WRITER"],
                )
                self.assertEqual(
                    payload["activeWriters"][0]["reason"], "active-overlap"
                )
        self.assertEqual(
            (self.registry.read_bytes(), self.contract.read_bytes()), original
        )

    def test_public_status_preserves_source_root_prefix_boundary(self) -> None:
        self.register()
        for target in ("sourceRoot/file.py", "./sourceRoot/file.py"):
            with self.subTest(target=target):
                payload = self.query(target)
                self.assertEqual(payload["activeWriters"], [])
                self.assertEqual(payload["nextAction"]["kind"], "work")

    def test_integrated_writer_with_dotted_scope_still_blocks_dirty_path(self) -> None:
        self.register(integrated=True)
        (self.writer / "src/file.py").write_text("dirty\n", encoding="utf-8")
        for target in self.targets():
            with self.subTest(target=target):
                payload = self.query(target)
                self.assertEqual(payload["nextAction"]["kind"], "safety-stop")
                self.assertEqual(
                    [
                        (writer["taskId"], writer["reason"])
                        for writer in payload["activeWriters"]
                    ],
                    [("WRITER", "dirty-overlap")],
                )
        (self.writer / "src/file.py").write_text("baseline\n", encoding="utf-8")
        payload = self.query("src/file.py")
        self.assertEqual(payload["activeWriters"], [])
        self.assertEqual(payload["ignoredHistorical"], 1)
