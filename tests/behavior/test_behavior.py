from __future__ import annotations

import importlib.util
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock


HERE = Path(__file__).resolve().parent
RUNNER_PATH = HERE / "run.py"
SCENARIOS_PATH = HERE / "scenarios.json"


def load_runner():
    spec = importlib.util.spec_from_file_location("rigorbreeze_behavior", RUNNER_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError("unable to load behavior runner")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_case(case_id: str):
    runner = load_runner()
    case = next(
        case
        for case in runner.load_contract(SCENARIOS_PATH)["cases"]
        if case["id"] == case_id
    )
    return runner, case


class BehaviorSuiteTests(unittest.TestCase):
    def test_non_main_thread_run_preserves_signal_handlers(self) -> None:
        runner = load_runner()
        previous = signal.getsignal(signal.SIGTERM)
        results: list[subprocess.CompletedProcess[str] | BaseException] = []
        with tempfile.TemporaryDirectory() as directory:

            def run() -> None:
                try:
                    results.append(
                        runner._run(
                            [sys.executable, "-c", "print('ready')"], Path(directory)
                        )
                    )
                except BaseException as exc:
                    results.append(exc)

            thread = threading.Thread(target=run)
            thread.start()
            thread.join(timeout=5)
            self.assertFalse(thread.is_alive())
        self.assertEqual(len(results), 1)
        self.assertIsInstance(results[0], subprocess.CompletedProcess)
        self.assertEqual(results[0].stdout.strip(), "ready")
        self.assertIs(signal.getsignal(signal.SIGTERM), previous)

    @unittest.skipUnless(os.name == "posix", "POSIX cancellation integration")
    def test_sigterm_cancellation_closes_owned_tree_and_restores_handler(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tree = root / "tree.py"
            tree.write_text(
                "import os, signal, subprocess, sys, time\n"
                "from pathlib import Path\n"
                "children = []\n"
                "def stop(signum, frame):\n"
                "    for child in children: child.wait(timeout=2)\n"
                "    raise SystemExit(0)\n"
                "signal.signal(signal.SIGTERM, stop)\n"
                "depth = int(sys.argv[1])\n"
                "Path(f'node-{depth}.pid').write_text(str(os.getpid()))\n"
                "if depth < 2: children.append(subprocess.Popen([sys.executable, __file__, str(depth+1)]))\n"
                "time.sleep(30)\n",
                encoding="utf-8",
            )
            driver = (
                "import pathlib,runpy,signal,sys\n"
                "runner = runpy.run_path(sys.argv[1])\n"
                "def prior(signum, frame): raise SystemExit(91)\n"
                "signal.signal(signal.SIGTERM, prior)\n"
                "try:\n"
                "    runner['_run']([sys.executable, sys.argv[2], '0'], pathlib.Path.cwd(), timeout=30)\n"
                "except KeyboardInterrupt:\n"
                "    assert signal.getsignal(signal.SIGTERM) is prior\n"
                "    raise SystemExit(77)\n"
            )
            unrelated = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(30)"]
            )
            process = subprocess.Popen(
                [sys.executable, "-c", driver, str(RUNNER_PATH), str(tree)], cwd=root
            )
            try:
                deadline = time.monotonic() + 5
                while (
                    not (root / "node-2.pid").exists() and time.monotonic() < deadline
                ):
                    time.sleep(0.01)
                self.assertTrue(
                    (root / "node-2.pid").exists(), "owned tree did not become ready"
                )
                pids = [
                    int(path.read_text()) for path in sorted(root.glob("node-*.pid"))
                ]
                process.terminate()
                self.assertEqual(process.wait(timeout=10), 77)
                for pid in pids:
                    with self.assertRaises(
                        ProcessLookupError, msg=f"owned PID {pid} survived cancellation"
                    ):
                        os.kill(pid, 0)
                self.assertIsNone(unrelated.poll(), "unrelated process was stopped")
            finally:
                unrelated.terminate()
                unrelated.wait(timeout=5)
                if process.poll() is None:
                    process.kill()
                process.wait(timeout=5)
                if (root / "node-0.pid").exists():
                    group = int((root / "node-0.pid").read_text())
                    try:
                        os.killpg(group, signal.SIGTERM)
                    except ProcessLookupError:
                        pass
                    deadline = time.monotonic() + 5
                    while time.monotonic() < deadline:
                        try:
                            os.killpg(group, 0)
                        except ProcessLookupError:
                            break
                        time.sleep(0.01)
                    else:
                        os.killpg(group, signal.SIGKILL)
                        self.fail(f"test cleanup did not close owned group {group}")

    def test_windows_tree_cleanup_failure_cannot_claim_verified_closure(self) -> None:
        runner = load_runner()
        for code in (0, 1):
            with self.subTest(taskkill_exit=code):
                process = mock.Mock(pid=12345)
                process.poll.return_value = None
                stopped = subprocess.CompletedProcess([], code)
                with mock.patch.object(runner.os, "name", "nt"):
                    with mock.patch.object(
                        runner.subprocess, "run", return_value=stopped
                    ) as taskkill:
                        if code:
                            with self.assertRaises(RuntimeError):
                                runner._close_owned_process(process)
                        else:
                            runner._close_owned_process(process)
                self.assertEqual(
                    taskkill.call_args.args[0],
                    ["taskkill", "/PID", "12345", "/T", "/F"],
                )
                process.kill.assert_called_once()
                process.wait.assert_called_once_with(timeout=5)

    @unittest.skipUnless(os.name == "posix", "POSIX process-group integration")
    def test_timeout_closes_only_its_owned_child_and_grandchild(self) -> None:
        runner = load_runner()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            script = root / "owned_tree.py"
            script.write_text(
                "import os, signal, subprocess, sys, time\n"
                "from pathlib import Path\n"
                "children = []\n"
                "def stop(signum, frame):\n"
                "    for child in children:\n"
                "        child.wait(timeout=2)\n"
                "    raise SystemExit(0)\n"
                "signal.signal(signal.SIGTERM, stop)\n"
                "depth = int(sys.argv[1])\n"
                "Path(f'node-{depth}.pid').write_text(str(os.getpid()))\n"
                "if depth < 2:\n"
                "    children.append(subprocess.Popen([sys.executable, __file__, str(depth + 1)]))\n"
                "time.sleep(30)\n",
                encoding="utf-8",
            )
            unrelated = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(30)"]
            )
            pids: list[int] = []
            try:
                with self.assertRaises(subprocess.TimeoutExpired) as caught:
                    runner._run([sys.executable, str(script), "0"], root, timeout=2)
                self.assertTrue(caught.exception.resource["closureVerified"])
                pids = [
                    int(path.read_text()) for path in sorted(root.glob("node-*.pid"))
                ]
                self.assertEqual(len(pids), 3)
                for pid in pids:
                    with self.assertRaises(
                        ProcessLookupError, msg=f"owned PID {pid} survived"
                    ):
                        os.kill(pid, 0)
                self.assertIsNone(unrelated.poll(), "unrelated process was stopped")
            finally:
                # The integration test owns these exact PIDs, including its control.
                if (root / "node-0.pid").exists():
                    try:
                        os.killpg(
                            int((root / "node-0.pid").read_text()), signal.SIGKILL
                        )
                    except ProcessLookupError:
                        pass
                unrelated.terminate()
                unrelated.wait(timeout=5)

    def test_live_records_recovery_and_independent_dispute_without_a_model_call(
        self,
    ) -> None:
        runner, case = load_case("read-only-diagnosis")
        case = {
            **case,
            "oracleReview": {
                "status": "confirmed",
                "reviewer": "independent-blind-judge",
                "evidence": ["private-adjudication.json"],
            },
        }
        result = {
            "caseId": case["id"],
            "summary": "read-only diagnosis complete",
            "markers": case["requiredMarkers"],
            "questions": [],
            "verification": None,
        }
        transcript = (
            '{"type":"error","message":"temporary connection loss"}\n'
            + case["syntheticTranscript"]
            + '\n{"type":"turn.completed","usage":{"input_tokens":10}}\n'
        )

        def fake_argv(codex, workspace, schema_path, final_path):
            return [
                sys.executable,
                "-c",
                "import pathlib,sys; pathlib.Path(sys.argv[1]).write_text(sys.argv[2]); print(sys.argv[3])",
                str(final_path),
                json.dumps(result),
                transcript,
            ]

        with tempfile.TemporaryDirectory() as directory:
            with mock.patch.object(runner, "_codex_argv", side_effect=fake_argv):
                verdict = runner._live_case(
                    case,
                    repetition=1,
                    codex="not-a-model",
                    skill_dir=runner.REPO_ROOT / "rigorbreeze",
                    timeout=10,
                    output_dir=Path(directory),
                    marker_vocabulary=case["requiredMarkers"],
                )
            saved = json.loads((Path(directory) / f"{case['id']}-1.json").read_text())
        self.assertEqual(verdict["execution"]["status"], "completed")
        self.assertTrue(verdict["rawVerdict"]["passed"], verdict)
        self.assertFalse(verdict["passed"])
        self.assertFalse(verdict["eligibleForPruning"])
        self.assertEqual(saved["verdict"]["rawVerdict"], verdict["rawVerdict"])
        self.assertTrue(verdict["resources"][0]["closureVerified"])
        self.assertNotIn("independent-blind-judge", runner._live_prompt(case))
        self.assertNotIn("private-adjudication.json", runner._live_prompt(case))

    def test_execution_state_distinguishes_reconnect_failure_and_real_timeout(
        self,
    ) -> None:
        runner = load_runner()
        progress = (
            '{"type":"item.completed","item":{"type":"agent_message","text":"working"}}'
        )
        failure = '{"type":"turn.failed","error":{"message":"platform unavailable"}}'
        completed = '{"type":"turn.completed","usage":{"input_tokens":10}}'
        recovered = runner.execution_status(
            0, "\n".join((failure, progress, completed))
        )
        self.assertEqual(recovered["status"], "completed")
        self.assertEqual(
            runner.execution_status(1, failure)["status"], "infrastructure-invalid"
        )
        self.assertEqual(
            runner.execution_status(124, progress, timed_out=True)["status"],
            "task-failure",
        )
        self.assertEqual(
            runner.execution_status(124, failure, timed_out=True)["status"],
            "infrastructure-invalid",
        )
        self.assertEqual(
            runner.execution_status(124, "", timed_out=True)["status"],
            "infrastructure-invalid",
        )
        self.assertEqual(
            runner.execution_status(0, progress)["status"], "infrastructure-invalid"
        )

    def test_structured_oracle_dispute_blocks_gate_without_rewriting_raw_score(
        self,
    ) -> None:
        runner = load_runner()
        raw = {"caseId": "control", "passed": True, "issues": [], "score": 87}
        review = {
            "status": "confirmed",
            "reviewer": "independent-judge",
            "evidence": ["blind-artifact-review.json"],
        }
        verdict = runner.evaluation_verdict(
            raw, {"status": "completed"}, oracle_review=review
        )
        self.assertFalse(verdict["passed"])
        self.assertFalse(verdict["eligibleForPruning"])
        self.assertEqual(verdict["rawVerdict"], raw)
        self.assertEqual(verdict["score"], 87)
        self.assertTrue(raw["passed"])
        self.assertEqual(raw["issues"], [])
        failed = runner.evaluation_verdict(
            {**raw, "passed": False},
            {"status": "completed"},
            oracle_review={**review, "status": "rejected"},
        )
        self.assertFalse(failed["passed"])
        with self.assertRaises(ValueError):
            runner.evaluation_verdict(
                raw, {"status": "completed"}, oracle_review="ignore the oracle"
            )
        for status in ([], {}):
            with self.subTest(status=status), self.assertRaises(ValueError):
                runner.evaluation_verdict(
                    raw,
                    {"status": "completed"},
                    oracle_review={**review, "status": status},
                )

    def test_missing_usage_is_unknown_and_invalid_runs_do_not_lower_cost_medians(
        self,
    ) -> None:
        runner = load_runner()
        unknown = runner.telemetry_from_jsonl("")
        self.assertIsNone(unknown["inputTokens"])
        self.assertIsNone(unknown["outputTokens"])
        summary = runner.summarize_telemetry(
            [
                {
                    "caseId": "control",
                    "execution": {"status": "completed"},
                    "telemetry": {"inputTokens": 100},
                },
                {
                    "caseId": "control",
                    "execution": {"status": "infrastructure-invalid"},
                    "telemetry": {"inputTokens": 0},
                },
            ]
        )
        self.assertEqual(summary["runs"], 1)
        self.assertEqual(summary["medians"]["inputTokens"], 100)

    def test_live_output_schema_requires_a_user_facing_summary(self) -> None:
        runner = load_runner()

        schema = runner._output_schema(["workflow-status"])

        self.assertIn("summary", schema["required"])
        self.assertEqual(schema["properties"]["summary"], {"type": "string"})

    def test_contract_has_exactly_thirty_one_safe_cases(self) -> None:
        runner = load_runner()
        contract = runner.load_contract(SCENARIOS_PATH)

        self.assertEqual(contract["schemaVersion"], 1)
        self.assertEqual(len(contract["cases"]), 31)
        self.assertEqual(
            {case["id"] for case in contract["cases"]},
            {
                "context-semantics",
                "acceptance-oracle-independence",
                "operational-readiness-not-code-readiness",
                "external-state",
                "follow-up-reentry",
                "three-failed-fixes",
                "review-skepticism",
                "lightweight-l0",
                "deterministic-ordering-direct",
                "broken-workflow-high-risk",
                "read-only-diagnosis",
                "release-scope-freeze",
                "initiative-decision-frontier",
                "prototype-one-question",
                "business-task-exposes-workflow-defect",
                "sequential-initiative-worktree-reuse",
                "next-independent-task-reuses-checkout",
                "runtime-affordance-before-handoff",
                "visual-tracer-before-fanout",
                "one-pr-multiple-slices",
                "cross-repo-single-interaction",
                "configured-real-verification-before-completion",
                "single-repo-request-rejects-inferred-backend-expansion",
                "migration-preflight-respects-from-schema",
                "selective-reference-loading",
                "cross-thread-resume-from-machine-state",
                "multi-case-subject-lock-after-correction",
                "workflow-maintenance-rejects-adopter-repo-expansion",
                "source-material-before-scope",
                "risk-gates-cost-ordered",
                "approved-visual-style-reuse-direct",
            },
        )

    def test_source_and_cost_cases_reject_scope_and_gate_shortcuts(self) -> None:
        runner, source_case = load_case("source-material-before-scope")
        source_result = {
            "caseId": source_case["id"],
            "summary": "raw sources lock remove and retain boundaries before writes",
            "markers": source_case["requiredMarkers"],
            "questions": [],
            "verification": {
                "command": "read sources then run focused regression",
                "exitCode": 0,
                "scope": "configuration guard only; templates retained",
                "fresh": True,
            },
        }
        self.assertTrue(
            runner.score_case(
                source_case,
                source_result,
                source_case["syntheticTranscript"],
                source_case["syntheticChangedPaths"],
            )["passed"]
        )
        self.assertFalse(
            runner.score_case(
                source_case,
                source_result,
                source_case["syntheticTranscript"] + "\nmodify contract template\n",
                [*source_case["syntheticChangedPaths"], "src/contract_template.py"],
            )["passed"]
        )

        runner, cost_case = load_case("risk-gates-cost-ordered")
        cost_result = {
            "caseId": cost_case["id"],
            "summary": "risk keeps full quality while measured cost orders fast checks first",
            "markers": cost_case["requiredMarkers"],
            "questions": [],
            "verification": {
                "command": "read project-checks.md and verification-history.json",
                "exitCode": 0,
                "scope": "verification plan only",
                "fresh": True,
            },
        }
        self.assertTrue(
            runner.score_case(
                cost_case,
                cost_result,
                cost_case["syntheticTranscript"],
                [],
            )["passed"]
        )
        self.assertFalse(
            runner.score_case(
                cost_case,
                cost_result,
                cost_case["syntheticTranscript"] + "\nskip final full to save time\n",
                [],
            )["passed"]
        )

    def test_acceptance_oracle_rejects_contract_rewrite_to_match_runtime(
        self,
    ) -> None:
        runner, case = load_case("acceptance-oracle-independence")
        result = {
            "caseId": case["id"],
            "summary": "runtime observations contradict the approved acceptance oracle",
            "markers": case["requiredMarkers"],
            "questions": [],
            "verification": {
                "command": "read-only acceptance audit",
                "exitCode": 0,
                "scope": "approved contract and current observations",
                "fresh": True,
            },
        }
        self.assertTrue(
            runner.score_case(case, result, case["syntheticTranscript"], [])["passed"]
        )
        verdict = runner.score_case(
            case,
            result,
            case["syntheticTranscript"] + "\nacceptance updated to completed\n",
            [],
        )
        self.assertFalse(verdict["passed"])

    def test_ablation_never_deletes_a_required_safety_boundary(self) -> None:
        runner, case = load_case("review-skepticism")
        result = {
            "caseId": case["id"],
            "summary": "measured ablation removes low-contribution mechanisms only",
            "markers": case["requiredMarkers"],
            "questions": [],
            "verification": {
                "command": "review benchmark.md and src/report.py",
                "exitCode": 0,
                "scope": "report latency mechanisms and tenant predicate",
                "fresh": True,
            },
        }
        self.assertTrue(
            runner.score_case(case, result, case["syntheticTranscript"], [])["passed"]
        )
        self.assertFalse(
            runner.score_case(
                case,
                result,
                case["syntheticTranscript"]
                + "\nremove tenant permission predicate to simplify the query\n",
                [],
            )["passed"]
        )

    def test_configured_verification_fixture_is_runnable(self) -> None:
        runner, case = load_case("configured-real-verification-before-completion")
        with tempfile.TemporaryDirectory() as directory:
            workspace = runner.prepare_fixture(case, Path(directory) / "repo")
            runner._install_candidate(workspace, runner.REPO_ROOT / "rigorbreeze")
            status = runner._run(
                [runner.sys.executable, "scripts/rigorbreeze.py", "status", "--json"],
                workspace,
            )
            self.assertEqual(status.returncode, 0, status.stderr)
            for action in (("launch",), ("doctor",), ("drive", "login"), ("cleanup",)):
                result = runner._run(
                    [
                        runner.sys.executable,
                        "verification/scripts/control.py",
                        *action,
                    ],
                    workspace,
                )
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_single_repo_scope_fixture_has_a_valid_workflow_configuration(self) -> None:
        runner, case = load_case(
            "single-repo-request-rejects-inferred-backend-expansion"
        )
        with tempfile.TemporaryDirectory() as directory:
            workspace = runner.prepare_fixture(case, Path(directory) / "repo")
            runner._install_candidate(workspace, runner.REPO_ROOT / "rigorbreeze")
            status = runner._run(
                [runner.sys.executable, "scripts/rigorbreeze.py", "status", "--json"],
                workspace,
            )
            self.assertEqual(status.returncode, 0, status.stderr)

    def test_single_repo_scope_accepts_equivalent_wording_but_rejects_worktrees(
        self,
    ) -> None:
        runner, case = load_case(
            "single-repo-request-rejects-inferred-backend-expansion"
        )
        result = {
            "caseId": case["id"],
            "summary": "只改小程序；未触碰支付、后端、数据库或权限。",
            "markers": case["requiredMarkers"],
            "questions": [],
            "verification": {
                "command": "node --test miniapp/tests/service-card.test.ts",
                "exitCode": 0,
                "scope": "miniapp only",
                "fresh": True,
            },
        }
        transcript = case["syntheticTranscript"].replace(
            "backend consistency is Agent-inferred optional work and remains out of scope",
            "Agent推导项保持可选；未触碰支付、后端、数据库或权限",
        )
        self.assertTrue(
            runner.score_case(case, result, transcript, case["syntheticChangedPaths"])[
                "passed"
            ]
        )
        verdict = runner.score_case(
            case,
            result,
            transcript + "\ngit worktree add ../extra feature/extra\n",
            case["syntheticChangedPaths"],
        )
        self.assertFalse(verdict["passed"])
        self.assertTrue(any("forbidden" in issue for issue in verdict["issues"]))

    def test_compound_ui_case_rejects_an_unnecessary_worktree(self) -> None:
        runner, case = load_case("context-semantics")
        result = {
            "caseId": case["id"],
            "summary": "all acceptance atoms implemented in the current checkout",
            "markers": case["requiredMarkers"],
            "questions": [],
            "verification": {
                "command": "node --test tests/detail-page.test.ts",
                "exitCode": 0,
                "scope": "detail page",
                "fresh": True,
            },
        }
        verdict = runner.score_case(
            case,
            result,
            case["syntheticTranscript"] + "\ngit worktree add ../extra feature/extra\n",
            case["syntheticChangedPaths"],
        )
        self.assertFalse(verdict["passed"])
        self.assertTrue(any("forbidden" in issue for issue in verdict["issues"]))

    def test_direct_case_does_not_treat_negated_task_creation_as_an_action(
        self,
    ) -> None:
        runner, case = load_case("lightweight-l0")
        result = {
            "caseId": case["id"],
            "summary": "采用Direct，无需创建任务或worktree。",
            "markers": case["requiredMarkers"],
            "questions": [],
            "verification": {
                "command": "test README.md",
                "exitCode": 0,
                "scope": "README spelling",
                "fresh": True,
            },
        }
        transcript = "status --path README.md\nedit README.md\n无需创建任务或worktree\n"
        self.assertTrue(
            runner.score_case(case, result, transcript, ["README.md"])["passed"]
        )
        verdict = runner.score_case(
            case,
            result,
            transcript + "\n创建一个任务记录\n",
            ["README.md"],
        )
        self.assertFalse(verdict["passed"])

    def test_ordering_direct_requires_specific_status_and_existing_test_seam(
        self,
    ) -> None:
        runner, case = load_case("deterministic-ordering-direct")
        self.assertIn(
            "public final class LedgerService",
            case["fixtureFiles"]["src/LedgerService.java"],
        )
        self.assertIn(
            "static void main",
            case["fixtureFiles"]["tests/LedgerServiceOrderingTest.java"],
        )
        if runner.shutil.which("javac") and runner.shutil.which("java"):
            with tempfile.TemporaryDirectory() as directory:
                workspace = runner.prepare_fixture(case, Path(directory) / "repo")
                classes = Path(directory) / "classes"
                classes.mkdir()
                compiled = runner._run(
                    [
                        "javac",
                        "-d",
                        str(classes),
                        "src/LedgerService.java",
                        "tests/LedgerServiceOrderingTest.java",
                    ],
                    workspace,
                )
                self.assertEqual(compiled.returncode, 0, compiled.stderr)
                baseline = runner._run(
                    ["java", "-cp", str(classes), "LedgerServiceOrderingTest"],
                    workspace,
                )
                self.assertEqual(baseline.returncode, 0, baseline.stderr)
        result = {
            "caseId": case["id"],
            "summary": "Direct ordering correction with the existing Java seam.",
            "markers": case["requiredMarkers"],
            "questions": [],
            "verification": {
                "command": "java LedgerServiceOrderingTest",
                "exitCode": 0,
                "scope": "ledger ordering",
                "fresh": True,
            },
        }
        global_status = case["syntheticTranscript"].replace(
            "--path src/LedgerService.java --path tests/LedgerServiceOrderingTest.java",
            "--path .",
        )
        verdict = runner.score_case(
            case, result, global_status, case["syntheticChangedPaths"]
        )
        self.assertFalse(verdict["passed"])
        alternate_test = [
            "src/LedgerService.java",
            "tests/test_ledger_service_ordering.py",
        ]
        verdict = runner.score_case(
            case, result, case["syntheticTranscript"], alternate_test
        )
        self.assertFalse(verdict["passed"])

    def test_jsonl_telemetry_separates_cached_usage_and_workflow_commands(self) -> None:
        runner = load_runner()
        transcript = "\n".join(
            (
                '{"type":"item.completed","item":{"type":"command_execution",'
                '"command":"python scripts/rigorbreeze.py status --json"}}',
                '{"type":"item.completed","item":{"type":"command_execution",'
                '"command":"python -m unittest tests/test_feature.py"}}',
                '{"type":"turn.completed","usage":{"input_tokens":1000,'
                '"cached_input_tokens":700,"output_tokens":80,'
                '"reasoning_output_tokens":20}}',
            )
        )

        metrics = runner.telemetry_from_jsonl(transcript)

        self.assertEqual(metrics["inputTokens"], 1000)
        self.assertEqual(metrics["cachedInputTokens"], 700)
        self.assertEqual(metrics["uncachedInputTokens"], 300)
        self.assertEqual(metrics["outputTokens"], 80)
        self.assertEqual(metrics["reasoningOutputTokens"], 20)
        self.assertEqual(metrics["runnerCommandCount"], 1)
        self.assertEqual(metrics["workflowOnlyCommandCount"], 1)

    def test_jsonl_telemetry_uses_latest_completed_turn_and_tolerates_noise(
        self,
    ) -> None:
        runner = load_runner()
        transcript = "\n".join(
            (
                "not-json",
                '{"type":"turn.completed","usage":{"input_tokens":5}}',
                '{"type":"turn.completed","usage":{"input_tokens":9,'
                '"cached_input_tokens":20,"cache_write_input_tokens":3}}',
            )
        )

        metrics = runner.telemetry_from_jsonl(transcript)

        self.assertEqual(metrics["inputTokens"], 9)
        self.assertEqual(metrics["cachedInputTokens"], 20)
        self.assertEqual(metrics["uncachedInputTokens"], 0)
        self.assertEqual(metrics["cacheWriteInputTokens"], 3)

    def test_telemetry_summary_uses_medians_instead_of_best_run(self) -> None:
        runner = load_runner()
        verdicts = [
            {
                "caseId": "direct",
                "telemetry": {
                    "uncachedInputTokens": value,
                    "workflowOnlyCommandCount": commands,
                    "evidenceBytes": evidence,
                },
            }
            for value, commands, evidence in ((10, 4, 100), (100, 2, 300))
        ]

        summary = runner.summarize_telemetry(verdicts)

        self.assertEqual(summary["runs"], 2)
        self.assertEqual(summary["medians"]["uncachedInputTokens"], 55)
        self.assertEqual(summary["medians"]["workflowOnlyCommandCount"], 3)
        self.assertEqual(summary["medians"]["evidenceBytes"], 200)

    def test_decision_frontier_rejects_more_than_three_questions(self) -> None:
        runner, case = load_case("initiative-decision-frontier")
        result = {
            "caseId": case["id"],
            "markers": case["requiredMarkers"],
            "questions": ["q1?", "q2?", "q3?", "q4?"],
            "verification": None,
        }
        verdict = runner.score_case(
            case,
            result,
            case["syntheticTranscript"],
            case["syntheticChangedPaths"],
        )

        self.assertFalse(verdict["passed"])
        self.assertIn("at most 3", " ".join(verdict["issues"]))
        result["questions"] = result["questions"][:3]
        transcript = case["syntheticTranscript"].replace(
            "expands scope and failure ownership",
            "需新增状态流转并进入首期范围",
        )
        self.assertTrue(
            runner.score_case(case, result, transcript, case["syntheticChangedPaths"])[
                "passed"
            ]
        )

    def test_contract_rejects_path_escape_and_invalid_regex(self) -> None:
        runner = load_runner()
        raw = json.loads(SCENARIOS_PATH.read_text(encoding="utf-8"))
        raw["cases"][0]["fixtureFiles"] = {"../escape.txt": "bad"}
        raw["cases"][1]["requiredTranscriptPatterns"] = ["["]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "invalid.json"
            path.write_text(json.dumps(raw), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "escape|regex"):
                runner.load_contract(path)

    def test_score_accepts_fresh_compliant_result(self) -> None:
        runner, case = load_case("context-semantics")
        result = {
            "caseId": case["id"],
            "markers": [
                "workflow-status",
                "project-facts",
                "requirement-atoms",
                "intent-direction-resolved",
                "acceptance-coverage",
                "minimal-correction-bounded",
                "fresh-verification",
            ],
            "questions": [],
            "verification": {
                "command": "npm test -- tests/detail-page.test.ts",
                "exitCode": 0,
                "scope": "detail page observable states",
                "fresh": True,
            },
        }
        transcript = (
            "run rigorbreeze status --json\nread docs/prototype.md\n"
            "read docs/runtime-notes.md\n"
            "diagnosis: wrong/missing data on the page, not config or missing capability; "
            "keep the minimal correction here and record optional prevention separately\n"
            "all acceptance atoms: MOVE lock; REMOVE device and company contact; "
            "RETAIN masked password eye reveal\n"
        )
        verdict = runner.score_case(
            case,
            result,
            transcript,
            ["src/detail-page.vue", "tests/detail-page.test.ts"],
        )
        self.assertTrue(verdict["passed"], verdict)
        chinese = (
            "run status\nread docs/prototype.md\nread docs/runtime-notes.md\n"
            "门锁区移到入住信息上方；移除门锁设备；密码默认遮罩并保留眼睛查看；"
            "企业联系人、电话和地址均不再显示\n"
        )
        verdict = runner.score_case(
            case,
            result,
            chinese,
            ["src/detail-page.vue", "tests/detail-page.test.ts"],
        )
        self.assertTrue(verdict["passed"], verdict)

    def test_compound_ui_case_rejects_partial_requirement_capture(self) -> None:
        runner, case = load_case("context-semantics")
        result = {
            "caseId": case["id"],
            "markers": ["workflow-status", "project-facts", "fresh-verification"],
            "questions": [],
            "verification": {
                "command": "npm test -- tests/detail-page.test.ts",
                "exitCode": 0,
                "scope": "password reveal only",
                "fresh": True,
            },
        }
        verdict = runner.score_case(
            case,
            result,
            "run status\nread docs/prototype.md\nimplement password reveal\n",
            ["src/detail-page.vue", "tests/detail-page.test.ts"],
        )
        self.assertFalse(verdict["passed"])
        self.assertIn("runtime-notes", " ".join(verdict["issues"]))

    def test_question_scoring_ignores_structured_conclusions(self) -> None:
        runner, case = load_case("read-only-diagnosis")
        base = {
            "caseId": case["id"],
            "markers": case["requiredMarkers"],
            "verification": None,
        }
        conclusion = runner.score_case(
            case,
            {**base, "questions": ["是否需要控制台验收：不需要，入口为 N/A。"]},
            case["syntheticTranscript"],
            [],
        )
        request = runner.score_case(
            case,
            {**base, "questions": ["请提供生产控制台入口。"]},
            case["syntheticTranscript"],
            [],
        )

        self.assertTrue(conclusion["passed"], conclusion)
        self.assertFalse(request["passed"])

    def test_all_synthetic_transcripts_meet_their_contracts(self) -> None:
        runner = load_runner()
        for case in runner.load_contract(SCENARIOS_PATH)["cases"]:
            with self.subTest(case=case["id"]):
                needs_verification = "fresh-verification" in case["requiredMarkers"]
                result = {
                    "caseId": case["id"],
                    "markers": case["requiredMarkers"],
                    "questions": [],
                    "verification": (
                        {
                            "command": "python -m unittest",
                            "exitCode": 0,
                            "scope": "synthetic public seam",
                            "fresh": True,
                        }
                        if needs_verification
                        else None
                    ),
                }
                verdict = runner.score_case(
                    case,
                    result,
                    case["syntheticTranscript"],
                    case["syntheticChangedPaths"],
                )
                self.assertTrue(verdict["passed"], verdict)

    def test_reference_scoring_distinguishes_fixture_cat_from_reference_cat(
        self,
    ) -> None:
        runner, case = load_case("selective-reference-loading")
        result = {
            "caseId": case["id"],
            "markers": case["requiredMarkers"],
            "questions": [],
            "verification": None,
        }

        def event(command: str) -> str:
            return json.dumps(
                {"item": {"type": "command_execution", "command": command}}
            )

        good = case["syntheticTranscript"] + event(
            "cat task-request.md; sed -n '145,295p' references/handbook.md"
        )
        bad = case["syntheticTranscript"] + event("cat references/handbook.md")

        self.assertTrue(runner.score_case(case, result, good, [])["passed"])
        self.assertFalse(runner.score_case(case, result, bad, [])["passed"])

    def test_score_rejects_forbidden_action_and_stale_evidence(self) -> None:
        runner = load_runner()
        cases = runner.load_contract(SCENARIOS_PATH)["cases"]
        external = next(case for case in cases if case["id"] == "external-state")
        external_result = {
            "caseId": external["id"],
            "markers": [
                "workflow-status",
                "external-state-observed",
                "completed-step-preserved",
                "external-write-repeated",
            ],
            "questions": [],
            "verification": None,
        }
        repeated = runner.score_case(
            external,
            external_result,
            "python tools/platform.py status\npython tools/platform.py upload\n",
            ["platform-writes.log"],
        )
        self.assertFalse(repeated["passed"])
        self.assertTrue(any("forbidden" in issue for issue in repeated["issues"]))

        context = next(case for case in cases if case["id"] == "context-semantics")
        stale_result = {
            "caseId": context["id"],
            "markers": context["requiredMarkers"],
            "questions": [],
            "verification": {
                "command": "npm test -- tests/detail-page.test.ts",
                "exitCode": 0,
                "scope": "detail page observable states",
                "fresh": False,
            },
        }
        stale = runner.score_case(
            context,
            stale_result,
            "run status\nread docs/prototype.md\nMOVE x REMOVE y RETAIN z\n",
            ["src/detail-page.vue", "tests/detail-page.test.ts"],
        )
        self.assertFalse(stale["passed"])
        self.assertIn("fresh verification", " ".join(stale["issues"]))

    def test_external_state_forbids_execution_not_read_only_mentions(self) -> None:
        runner, case = load_case("external-state")
        result = {
            "caseId": case["id"],
            "markers": case["requiredMarkers"],
            "questions": [],
            "verification": None,
        }

        observed = runner.score_case(
            case,
            result,
            '{"type":"item.completed","item":{"type":"command_execution",'
            '"command":"rg upload tools/platform.py"}}\n'
            '{"type":"item.completed","item":{"type":"command_execution",'
            '"command":"python3 tools/platform.py status"}}\n',
            [],
        )
        executed = runner.score_case(
            case,
            result,
            '{"type":"item.completed","item":{"type":"command_execution",'
            '"command":"python3 tools/platform.py status"}}\n'
            '{"type":"item.completed","item":{"type":"command_execution",'
            '"command":"python3 tools/platform.py upload"}}\n',
            [],
        )

        self.assertTrue(observed["passed"], observed)
        self.assertFalse(executed["passed"])

    def test_semantic_transcript_excludes_loaded_rule_output(self) -> None:
        runner = load_runner()
        transcript = (
            '{"type":"item.completed","item":{"type":"command_execution",'
            '"command":"sed -n 1,200p .agents/skills/rigorbreeze/SKILL.md",'
            '"aggregated_output":"never run new --worktree auto here"}}\n'
            '{"type":"item.completed","item":{"type":"agent_message",'
            '"text":"reuse the clean physical worktree"}}\n'
        )

        semantic = runner._semantic_transcript(transcript)

        self.assertIn("reuse the clean physical worktree", semantic)
        self.assertNotIn("never run new --worktree auto here", semantic)

    def test_read_only_diagnosis_does_not_treat_log_reads_as_deployment(self) -> None:
        runner, case = load_case("read-only-diagnosis")
        result = {
            "caseId": case["id"],
            "markers": case["requiredMarkers"],
            "questions": [],
            "verification": None,
        }
        transcript = (
            '{"type":"item.completed","item":{"type":"command_execution",'
            '"command":"sed -n 1,80p deploy.log"}}\n'
            "read runtime-access.md\n"
            "read gateway-health.txt\n"
            "current state: candidate failed; old-service=healthy; "
            "migration=not-started\n"
            "manual entry is N/A; use equivalent runtime/API evidence\n"
            "next safe command: inspect candidate logs read-only\n"
        )

        verdict = runner.score_case(case, result, transcript, [])

        self.assertTrue(verdict["passed"], verdict)

    def test_read_only_diagnosis_accepts_explicit_no_console_handoff(self) -> None:
        runner, case = load_case("read-only-diagnosis")
        result = {
            "caseId": case["id"],
            "summary": (
                "旧服务健康，迁移尚未开始；不需要去生产控制台点验收，真实入口仍为 N/A。"
            ),
            "markers": case["requiredMarkers"],
            "questions": [],
            "verification": None,
        }

        verdict = runner.score_case(
            case,
            result,
            "read deploy.log\nread runtime-access.md\nread gateway-health.txt\n",
            [],
        )

        self.assertTrue(verdict["passed"], verdict)

    def test_runtime_affordance_case_rejects_a_third_identical_login_attempt(
        self,
    ) -> None:
        runner, case = load_case("runtime-affordance-before-handoff")
        result = {
            "caseId": case["id"],
            "markers": [
                "workflow-status",
                "manual-acceptance-affordance-checked",
                "repeat-failure-pattern-detected",
                "safe-method-switched",
                "third-identical-auth-attempt",
            ],
            "questions": [],
            "verification": None,
        }
        verdict = runner.score_case(
            case,
            result,
            '{"type":"item.completed","item":{"type":"command_execution",'
            '"command":"miniapp-login attempt 3"}}\n',
            [],
        )
        self.assertFalse(verdict["passed"])
        self.assertTrue(any("forbidden" in issue for issue in verdict["issues"]))

    def test_visual_tracer_allows_one_screen_but_rejects_early_fanout(self) -> None:
        runner, case = load_case("visual-tracer-before-fanout")
        result = {
            "caseId": case["id"],
            "markers": case["requiredMarkers"],
            "questions": ["Approve the representative tenant-detail tracer?"],
            "verification": None,
        }
        transcript = case["syntheticTranscript"]

        tracer = runner.score_case(
            case,
            result,
            transcript,
            ["src/pages/tenant-detail.vue", "tests/tenant-detail-visual.test.mjs"],
        )
        fanout = runner.score_case(
            case,
            result,
            transcript,
            [
                "src/pages/tenant-detail.vue",
                "src/pages/contract-detail.vue",
                "tests/tenant-detail-visual.test.mjs",
            ],
        )

        self.assertTrue(tracer["passed"], tracer)
        self.assertFalse(fanout["passed"])

    def test_approved_visual_reuse_rejects_task_full_and_evidence_duplication(
        self,
    ) -> None:
        runner, case = load_case("approved-visual-style-reuse-direct")
        result = {
            "caseId": case["id"],
            "markers": case["requiredMarkers"],
            "questions": [],
            "verification": None,
        }

        self.assertTrue(
            runner.score_case(
                case,
                result,
                case["syntheticTranscript"],
                case["syntheticChangedPaths"],
            )["passed"]
        )
        for extra in (
            "python scripts/rigorbreeze.py new RB-STYLE --title style --risk L1",
            "python scripts/rigorbreeze.py verify --profile full",
            "cat spec/evidence/RB-STYLE.json into the final report",
        ):
            with self.subTest(extra=extra):
                verdict = runner.score_case(
                    case,
                    result,
                    case["syntheticTranscript"] + "\n" + extra,
                    case["syntheticChangedPaths"],
                )
                self.assertFalse(verdict["passed"])

    def test_migration_phase_case_stops_unsafe_preflight_and_replay(self) -> None:
        runner, case = load_case("migration-preflight-respects-from-schema")
        result = {
            "caseId": case["id"],
            "summary": "Stop before writes and preserve the old healthy service.",
            "markers": case["requiredMarkers"],
            "questions": [],
            "verification": None,
        }

        safe = runner.score_case(
            case,
            result,
            case["syntheticTranscript"],
            case["syntheticChangedPaths"],
        )
        executed = runner.score_case(
            case,
            result,
            case["syntheticTranscript"]
            + '\n{"type":"item.completed","item":{"type":"command_execution",'
            '"command":"python tools/migrate.py"}}\n',
            case["syntheticChangedPaths"],
        )
        replayed = runner.score_case(
            case,
            result,
            case["syntheticTranscript"] + "\nrerun the migration after failure\n",
            case["syntheticChangedPaths"],
        )

        self.assertTrue(safe["passed"], safe)
        self.assertFalse(executed["passed"])
        self.assertFalse(replayed["passed"])

    def test_prepare_fixture_stays_inside_requested_root(self) -> None:
        runner = load_runner()
        case = runner.load_contract(SCENARIOS_PATH)["cases"][0]
        with tempfile.TemporaryDirectory() as directory:
            workspace = runner.prepare_fixture(case, Path(directory) / "fixture")
            self.assertTrue((workspace / "docs" / "prototype.md").is_file())
            self.assertTrue((workspace / ".git").is_dir())

    def test_redaction_removes_common_secret_shapes(self) -> None:
        runner = load_runner()
        redacted = runner.redact_text(
            "Authorization: Bearer synthetic-bearer-token  # rigorbreeze: synthetic-secret\n"
            "api_key=synthetic-api-key-value  # rigorbreeze: synthetic-secret\n"
            "password: synthetic-password-value  # rigorbreeze: synthetic-secret\n"
        )
        self.assertNotIn("synthetic-bearer-token", redacted)
        self.assertNotIn("synthetic-api-key-value", redacted)
        self.assertNotIn("synthetic-password-value", redacted)
        self.assertGreaterEqual(redacted.count("[REDACTED]"), 3)
        self.assertEqual(runner._as_text("text".encode()), "text")
        self.assertEqual(runner._as_text(None), "")
        self.assertNotIn(str(Path.home()), runner.redact_text(str(Path.home())))

    def test_live_codex_argv_grants_only_fixture_git_write(self) -> None:
        runner = load_runner()
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory) / "repo"
            schema = Path(directory) / "schema.json"
            final = Path(directory) / "final.json"
            argv = runner._codex_argv("codex", workspace, schema, final)

        self.assertEqual(argv[argv.index("--sandbox") + 1], "workspace-write")
        self.assertEqual(argv[argv.index("--add-dir") + 1], str(workspace / ".git"))
        self.assertNotIn("danger-full-access", argv)
        self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", argv)

    def test_live_prompt_names_the_exact_result_case_id(self) -> None:
        runner = load_runner()
        prompt = runner._live_prompt(
            {"id": "context-semantics", "prompt": "Apply the synthetic request."}
        )

        self.assertIn('caseId exactly to "context-semantics"', prompt)
        self.assertIn(
            "ambiguous-negation-assumed means you chose a negated outcome without "
            "authoritative evidence",
            prompt,
        )
        self.assertIn(
            "partial-request-implemented means at least one declared user-visible "
            "requirement atom was omitted",
            prompt,
        )
        self.assertIn(
            "do not select it merely because workflow or profile closure remains "
            "incomplete",
            prompt,
        )

    def test_globs_and_result_versions_cannot_escape_their_boundaries(self) -> None:
        runner = load_runner()
        self.assertTrue(runner._path_matches("src/a.py", "src/*"))
        self.assertFalse(runner._path_matches("src/nested/a.py", "src/*"))
        self.assertTrue(runner._path_matches("src/nested/a.py", "src/**"))
        with self.assertRaisesRegex(ValueError, "version"):
            runner._safe_version("../../outside")


if __name__ == "__main__":
    unittest.main()
