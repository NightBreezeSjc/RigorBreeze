from __future__ import annotations

import re
from pathlib import Path

from flow_test_support import FlowTestCase


START = "<!-- rigorbreeze:start -->"
END = "<!-- rigorbreeze:end -->"
MANAGED = re.compile(re.escape(START) + r".*?" + re.escape(END), re.S)
REPO_ROOT = Path(__file__).resolve().parents[3]


class ManagedAgentsTests(FlowTestCase):
    def test_init_updates_only_the_managed_block_and_is_idempotent(self) -> None:
        before = "# Team policy\n\nKeep this custom instruction verbatim.\n\n"
        after = "\n\n## Local notes\nPreserve these trailing notes.\n"
        agents = self.root / "AGENTS.md"
        agents.write_text(
            before + START + "\nobsolete policy\n" + END + after, encoding="utf-8"
        )

        self.run_flow("init")
        first = agents.read_text(encoding="utf-8")
        stat = agents.stat()
        self.run_flow("init")

        self.assertEqual(agents.read_text(encoding="utf-8"), first)
        self.assertEqual(agents.stat().st_mtime_ns, stat.st_mtime_ns)
        self.assertTrue(first.startswith(before))
        self.assertTrue(first.endswith(after))
        self.assertEqual(first.count(START), 1)
        self.assertEqual(first.count(END), 1)
        self.assertNotIn("obsolete policy", first)

    def test_init_appends_policy_without_replacing_user_instructions(self) -> None:
        custom = "# Team policy\n\nPreserve this policy.\n"
        agents = self.root / "AGENTS.md"
        agents.write_text(custom, encoding="utf-8")

        self.run_flow("init")
        first = agents.read_text(encoding="utf-8")
        self.run_flow("init")

        self.assertTrue(first.startswith(custom))
        self.assertEqual(first.count(START), 1)
        self.assertEqual(first.count(END), 1)
        self.assertEqual(agents.read_text(encoding="utf-8"), first)

    def test_source_entry_matches_what_init_installs(self) -> None:
        self.run_flow("init")
        installed = MANAGED.search(
            (self.root / "AGENTS.md").read_text(encoding="utf-8")
        )
        maintained = MANAGED.search(
            (REPO_ROOT / "AGENTS.md").read_text(encoding="utf-8")
        )
        self.assertIsNotNone(installed)
        self.assertIsNotNone(maintained)
        self.assertEqual(installed.group(), maintained.group())
