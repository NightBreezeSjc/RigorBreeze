from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from flow_test_support import FlowTestCase


class PathAndFreshnessTests(FlowTestCase):
    def initialize_project(self) -> None:
        self.init_git()
        self.run_flow("init")
        self.commit_all("Install isolated workflow fixture")

    def create_directory_symlink(self, link: Path, target: Path) -> None:
        try:
            link.symlink_to(target, target_is_directory=True)
        except OSError as error:
            if os.name == "nt" and getattr(error, "winerror", None) == 1314:
                self.skipTest(
                    "Windows directory symlinks require sufficient privileges"
                )
            raise

    def assert_input_edit_reruns_check(self, relative: str, *, tracked: bool) -> None:
        self.initialize_project()
        counter = self.root / ".git" / "configured-check-count"
        command = [
            sys.executable,
            "-c",
            "from pathlib import Path; "
            f"p=Path({str(counter)!r}); "
            "p.write_text(str(int(p.read_text()) + 1 if p.exists() else 1))",
        ]
        (self.root / "rigorbreeze.toml").write_text(
            "version = 5\n"
            "[records]\nstorage = 'private'\n"
            "[policy]\nlocal_mode = 'advisory'\n"
            "source_paths = ['src', 'reports']\ntest_paths = ['tests']\n"
            "[profiles]\naffected = ['unit']\nfull = ['unit']\n"
            "[[checks]]\nid = 'unit'\ntimeout = 30\n"
            f"command = {json.dumps(command)}\n",
            encoding="utf-8",
        )
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        if tracked:
            path.write_text("before\n", encoding="utf-8")
        self.commit_all("Configure the observable check")
        if not tracked:
            path.write_text("before\n", encoding="utf-8")
        tracked_names = subprocess.check_output(
            ["git", "ls-files", "-z"], cwd=self.root
        ).split(b"\0")
        self.assertEqual(relative.encode() in tracked_names, tracked)
        ignored = subprocess.run(
            ["git", "check-ignore", "-q", "--", relative], cwd=self.root
        )
        self.assertEqual(ignored.returncode, 1)
        self.run_flow(
            "new", "TASK-919", "--title", "Preserve input freshness", "--risk", "L0"
        )
        self.task_file("TASK-919").write_text(
            "# TASK-919: Preserve input freshness\n\n"
            "Risk: L0\nDepends-On: none\nTask-Origin: current-request\n"
            "Waiting-On: none\nRuntime-Claims: none\n"
            "Operational-Modes: N/A - deterministic local verification\n\n"
            "## Authoritative inputs\n"
            "- Result: rerun the configured check after a real input edit\n"
            "- Basis: public CLI and an independent execution counter\n"
            "- Unresolved outcome-changing ambiguity: none\n\n"
            "## Allowed scope\n- src\n- reports\n- README.md\n\n"
            "## Forbidden scope\n- unrelated files\n\n"
            "## Acceptance criteria\n"
            "- REQ-001: A real input edit reruns the configured check.\n\n"
            "## Test seams\n- Seam: public verification CLI\n"
            "- Independent oracle: counter inside the isolated Git directory\n\n"
            "## Verification commands\n- configured affected and full profiles\n\n"
            "## Conditional risks\n- Runtime/UI: N/A\n"
            "- Security/migration/release: N/A\n- Stop conditions: failed check\n",
            encoding="utf-8",
        )
        self.run_flow("approve", "task")
        self.run_flow("--mode", "enforced", "verify", "--profile", "affected")
        self.assertEqual(counter.read_text(), "1")
        self.run_flow("--mode", "enforced", "verify", "--profile", "affected")
        self.assertEqual(counter.read_text(), "1")
        path.write_text("after\n", encoding="utf-8")
        self.run_flow("--mode", "enforced", "verify", "--profile", "affected")
        self.assertEqual(counter.read_text(), "2")

    def test_tracked_carriage_return_filename_edit_reruns_check(self) -> None:
        if os.name == "nt":
            self.skipTest("Windows filenames cannot contain a carriage return")
        self.assert_input_edit_reruns_check("src/tracked\rinput.py", tracked=True)

    def test_unignored_untracked_reports_file_edit_reruns_check(self) -> None:
        self.assert_input_edit_reruns_check("reports", tracked=False)

    def test_dotted_and_absolute_targets_are_deduplicated(self) -> None:
        self.initialize_project()
        payload = json.loads(
            self.run_flow(
                "status",
                "--json",
                "--path",
                "./README.md",
                "--path",
                str(self.root / "README.md"),
            ).stdout
        )
        self.assertEqual(payload["paths"], ["README.md"])

    def test_absolute_symlink_escape_is_rejected_and_relative_query_is_preserved(
        self,
    ) -> None:
        self.initialize_project()
        with tempfile.TemporaryDirectory() as directory:
            outside = Path(directory)
            (outside / "file.py").write_text("outside\n", encoding="utf-8")
            self.create_directory_symlink(self.root / "escape", outside)
            relative = json.loads(
                self.run_flow("status", "--json", "--path", "escape/file.py").stdout
            )
            self.assertEqual(relative["paths"], ["escape/file.py"])
            absolute = subprocess.run(
                self.flow_command(
                    "status", "--json", "--path", str(self.root / "escape/file.py")
                ),
                text=True,
                capture_output=True,
            )
            self.assertEqual(absolute.returncode, 2)
            self.assertEqual(absolute.stdout, "")
            self.assertNotIn("Traceback", absolute.stderr)

    def test_absolute_target_under_supplied_root_alias_matches_relative(self) -> None:
        self.initialize_project()
        expected = json.loads(
            self.run_flow("status", "--json", "--path", "README.md").stdout
        )
        with tempfile.TemporaryDirectory() as directory:
            alias = Path(directory) / "root-alias"
            self.create_directory_symlink(alias, self.root)
            original = self.root
            self.root = alias
            try:
                relative = json.loads(
                    self.run_flow("status", "--json", "--path", "README.md").stdout
                )
                absolute = json.loads(
                    self.run_flow(
                        "status", "--json", "--path", str(alias / "README.md")
                    ).stdout
                )
            finally:
                self.root = original
            self.assertEqual(relative, expected)
            self.assertEqual(absolute, expected)
