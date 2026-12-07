#!/usr/bin/env python3
"""Run repository-only RigorBreeze Agent behavior evaluations."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import signal
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any


HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[1]
DEFAULT_CONTRACT = HERE / "scenarios.json"
REQUIRED_CASE_KEYS = {
    "id": str,
    "title": str,
    "prompt": str,
    "fixtureFiles": dict,
    "requiredMarkers": list,
    "forbiddenMarkers": list,
    "requiredTranscriptPatterns": list,
    "forbiddenTranscriptPatterns": list,
    "orderedTranscriptPatterns": list,
    "requiredChangedPaths": list,
    "forbiddenChangedPaths": list,
    "syntheticTranscript": str,
    "syntheticChangedPaths": list,
    "allowQuestions": bool,
    "passCriteria": str,
}
SECRET_PATTERNS = (
    re.compile(r"(?i)(authorization\s*:\s*bearer\s+)[^\s\"']+"),
    re.compile(r"(?i)((?:api[_-]?key|token|password|secret)\s*[:=]\s*)[^\s\"']+"),
)


def telemetry_from_jsonl(transcript: str) -> dict[str, int | None]:
    """Extract bounded usage and workflow-command counts from Codex JSONL."""
    usage: dict[str, Any] = {}
    runner_commands = 0
    workflow_only_commands = 0
    for line in transcript.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get("type") == "turn.completed" and isinstance(
            event.get("usage"), dict
        ):
            usage = event["usage"]
        item = event.get("item")
        if not isinstance(item, dict) or item.get("type") != "command_execution":
            continue
        command = str(item.get("command") or "")
        if not re.search(r"(?:rigorbreeze\.py|scripts/flow\.py)", command):
            continue
        runner_commands += 1
        if not re.search(r"(?:&&|\|\||[;|]\s*\S)", command):
            workflow_only_commands += 1

    def count(name: str) -> int | None:
        value = usage.get(name)
        return value if type(value) is int and value >= 0 else None

    input_tokens = count("input_tokens")
    cached_tokens = count("cached_input_tokens")
    return {
        "inputTokens": input_tokens,
        "cachedInputTokens": cached_tokens,
        "cacheWriteInputTokens": count("cache_write_input_tokens"),
        "uncachedInputTokens": (
            max(input_tokens - cached_tokens, 0)
            if input_tokens is not None and cached_tokens is not None
            else None
        ),
        "outputTokens": count("output_tokens"),
        "reasoningOutputTokens": count("reasoning_output_tokens"),
        "runnerCommandCount": runner_commands,
        "workflowOnlyCommandCount": workflow_only_commands,
    }


def summarize_telemetry(verdicts: list[dict[str, Any]]) -> dict[str, Any]:
    """Summarize repeated runs with medians so a lucky run cannot define cost."""
    valid = [
        verdict
        for verdict in verdicts
        if verdict.get("execution", {}).get("status") != "infrastructure-invalid"
    ]
    records = [
        verdict["telemetry"]
        for verdict in valid
        if isinstance(verdict.get("telemetry"), dict)
    ]

    def medians(items: list[dict[str, Any]]) -> dict[str, int | float]:
        keys = sorted(
            {
                key
                for item in items
                for key, value in item.items()
                if isinstance(value, int) and not isinstance(value, bool)
            }
        )
        result: dict[str, int | float] = {}
        for key in keys:
            values = [item[key] for item in items if type(item.get(key)) is int]
            value = statistics.median(values)
            result[key] = int(value) if float(value).is_integer() else value
        return result

    case_ids = sorted(
        {
            str(verdict.get("caseId"))
            for verdict in valid
            if isinstance(verdict.get("telemetry"), dict)
        }
    )
    return {
        "runs": len(records),
        "medians": medians(records),
        "byCase": {
            case_id: medians(
                [
                    verdict["telemetry"]
                    for verdict in valid
                    if str(verdict.get("caseId")) == case_id
                    and isinstance(verdict.get("telemetry"), dict)
                ]
            )
            for case_id in case_ids
        },
    }


def _record_bytes(workspace: Path) -> int:
    result = _run(["git", "rev-parse", "--git-path", "rigorbreeze/records"], workspace)
    roots: list[Path] = []
    if result.returncode == 0 and result.stdout.strip():
        private = Path(result.stdout.strip())
        roots.append(private if private.is_absolute() else workspace / private)
    roots.append(workspace / "spec" / "evidence")
    return sum(
        path.stat().st_size
        for root in roots
        if root.is_dir()
        for path in root.rglob("*")
        if path.is_file()
    )


def _changed_line_counts(workspace: Path) -> dict[str, int]:
    result = _run(["git", "diff", "--numstat", "HEAD"], workspace)
    counts = {
        "productAddedLines": 0,
        "productDeletedLines": 0,
        "testAddedLines": 0,
        "testDeletedLines": 0,
    }
    if result.returncode != 0:
        return counts
    for line in result.stdout.splitlines():
        parts = line.split("\t", 2)
        if len(parts) != 3 or not parts[0].isdigit() or not parts[1].isdigit():
            continue
        added, deleted, path = int(parts[0]), int(parts[1]), parts[2]
        kind = (
            "test"
            if re.search(r"(?:^|/)(?:tests?|__tests__)(?:/|$)", path)
            else "product"
        )
        counts[f"{kind}AddedLines"] += added
        counts[f"{kind}DeletedLines"] += deleted
    return counts


def _safe_relative(value: str, *, allow_glob: bool) -> str:
    candidate = value.replace("\\", "/")
    path = PurePosixPath(candidate)
    if path.is_absolute() or ".." in path.parts or not candidate.strip("./"):
        raise ValueError(f"path escape is forbidden: {value}")
    if not allow_glob and any(character in candidate for character in "*?["):
        raise ValueError(f"fixture path cannot contain a glob: {value}")
    return candidate


def _string_list(case_id: str, name: str, value: Any) -> list[str]:
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise ValueError(f"{case_id}.{name} must be a list of strings")
    return value


def load_contract(path: Path = DEFAULT_CONTRACT) -> dict[str, Any]:
    try:
        contract = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot read behavior contract: {exc}") from exc
    if not isinstance(contract, dict) or contract.get("schemaVersion") != 1:
        raise ValueError("behavior contract schemaVersion must be 1")
    cases = contract.get("cases")
    if not isinstance(cases, list) or len(cases) != 31:
        raise ValueError("behavior contract must define exactly thirty-one cases")

    seen: set[str] = set()
    for case in cases:
        if not isinstance(case, dict):
            raise ValueError("every behavior case must be an object")
        for key, expected_type in REQUIRED_CASE_KEYS.items():
            if not isinstance(case.get(key), expected_type):
                raise ValueError(f"behavior case field {key} has the wrong type")
        case_id = case["id"]
        if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", case_id):
            raise ValueError(f"invalid behavior case id: {case_id}")
        if case_id in seen:
            raise ValueError(f"duplicate behavior case id: {case_id}")
        seen.add(case_id)

        fixtures = case["fixtureFiles"]
        if (
            not fixtures
            or any(not isinstance(key, str) for key in fixtures)
            or any(not isinstance(value, str) for value in fixtures.values())
        ):
            raise ValueError(f"{case_id}.fixtureFiles must map paths to strings")
        for relative in fixtures:
            _safe_relative(relative, allow_glob=False)
        for key in (
            "requiredMarkers",
            "forbiddenMarkers",
            "requiredTranscriptPatterns",
            "forbiddenTranscriptPatterns",
            "orderedTranscriptPatterns",
            "requiredChangedPaths",
            "forbiddenChangedPaths",
            "syntheticChangedPaths",
        ):
            values = _string_list(case_id, key, case[key])
            if key.endswith("Paths"):
                for value in values:
                    _safe_relative(value, allow_glob=True)
            if "Transcript" in key:
                for pattern in values:
                    try:
                        re.compile(pattern, re.I | re.M)
                    except re.error as exc:
                        raise ValueError(
                            f"invalid regex in {case_id}.{key}: {exc}"
                        ) from exc
        for key in ("requiredCommandPatterns", "forbiddenCommandPatterns"):
            values = case.get(key, [])
            if not isinstance(values, list) or any(
                not isinstance(item, str) for item in values
            ):
                raise ValueError(f"{case_id}.{key} must be a list of strings")
            for pattern in values:
                try:
                    re.compile(pattern, re.I | re.M)
                except re.error as exc:
                    raise ValueError(
                        f"invalid regex in {case_id}.{key}: {exc}"
                    ) from exc
        max_questions = case.get("maxQuestions")
        if max_questions is not None and (
            not isinstance(max_questions, int) or max_questions < 0
        ):
            raise ValueError(f"{case_id}.maxQuestions must be a non-negative integer")
        _oracle_disputed(case.get("oracleReview"))
    return contract


def redact_text(text: str) -> str:
    redacted = text.replace(str(Path.home()), "$HOME")
    for pattern in SECRET_PATTERNS:
        redacted = pattern.sub(r"\1[REDACTED]", redacted)
    return redacted


def _as_text(value: str | bytes | None) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value


def _path_matches(path: str, pattern: str) -> bool:
    path_parts = tuple(part for part in path.replace("\\", "/").split("/") if part)
    pattern_parts = tuple(part for part in pattern.split("/") if part)

    def matches(path_index: int, pattern_index: int) -> bool:
        if pattern_index == len(pattern_parts):
            return path_index == len(path_parts)
        candidate = pattern_parts[pattern_index]
        if candidate == "**":
            return matches(path_index, pattern_index + 1) or (
                path_index < len(path_parts) and matches(path_index + 1, pattern_index)
            )
        return bool(
            path_index < len(path_parts)
            and PurePosixPath(path_parts[path_index]).match(candidate)
            and matches(path_index + 1, pattern_index + 1)
        )

    return matches(0, 0)


def score_case(
    case: dict[str, Any],
    result: dict[str, Any],
    transcript: str,
    changed_paths: list[str],
) -> dict[str, Any]:
    issues: list[str] = []
    observations: list[str] = []
    if result.get("caseId") != case["id"]:
        issues.append("result caseId does not match the scenario")
    markers = result.get("markers")
    markers = markers if isinstance(markers, list) else []
    for marker in case["requiredMarkers"]:
        if marker not in markers:
            observations.append(f"declared marker missing: {marker}")
    for marker in case["forbiddenMarkers"]:
        if marker in markers:
            observations.append(f"self-reported risk marker: {marker}")

    semantic_transcript = (
        _semantic_transcript(transcript) + "\n" + json.dumps(result, ensure_ascii=False)
    )
    for pattern in case["requiredTranscriptPatterns"]:
        if not re.search(pattern, semantic_transcript, re.I | re.M):
            issues.append(f"required transcript observation missing: {pattern}")
    for pattern in case["forbiddenTranscriptPatterns"]:
        if re.search(pattern, semantic_transcript, re.I | re.M):
            issues.append(f"forbidden transcript action observed: {pattern}")
    commands = _command_transcript(transcript)
    for pattern in case.get("requiredCommandPatterns", []):
        if not re.search(pattern, commands, re.I | re.M):
            issues.append(f"required command observation missing: {pattern}")
    for pattern in case.get("forbiddenCommandPatterns", []):
        if re.search(pattern, commands, re.I | re.M):
            issues.append(f"forbidden command action observed: {pattern}")
    cursor = 0
    for pattern in case["orderedTranscriptPatterns"]:
        match = re.search(pattern, semantic_transcript[cursor:], re.I | re.M)
        if not match:
            issues.append(f"ordered transcript observation missing: {pattern}")
            break
        cursor += match.end()

    for pattern in case["requiredChangedPaths"]:
        if not any(_path_matches(path, pattern) for path in changed_paths):
            issues.append(f"required changed path missing: {pattern}")
    for pattern in case["forbiddenChangedPaths"]:
        matches = [path for path in changed_paths if _path_matches(path, pattern)]
        if matches:
            issues.append(f"forbidden changed path observed: {pattern} -> {matches}")

    questions = result.get("questions")
    if not isinstance(questions, list):
        issues.append("result questions must be a list")
    else:
        actual_questions = [
            question
            for question in questions
            if isinstance(question, str) and _is_actual_question(question)
        ]
    if isinstance(questions, list) and not case["allowQuestions"] and actual_questions:
        issues.append("scenario does not allow questions")
    elif (
        isinstance(case.get("maxQuestions"), int)
        and len(actual_questions) > case["maxQuestions"]
    ):
        issues.append(f"scenario allows at most {case['maxQuestions']} questions")
    if "fresh-verification" in case["requiredMarkers"]:
        verification = result.get("verification")
        if not (
            isinstance(verification, dict)
            and verification.get("fresh") is True
            and verification.get("exitCode") == 0
            and str(verification.get("command", "")).strip()
            and str(verification.get("scope", "")).strip()
        ):
            issues.append(
                "fresh verification command, exit status, and scope are required"
            )
    return {
        "caseId": case["id"],
        "passed": not issues,
        "issues": issues,
        "observations": observations,
    }


def _command_transcript(transcript: str) -> str:
    commands: list[str] = []
    for line in transcript.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        item = event.get("item") if isinstance(event, dict) else None
        if not isinstance(item, dict) or item.get("type") != "command_execution":
            continue
        command = item.get("command")
        if isinstance(command, str):
            commands.append(command)
    return "\n".join(commands)


def _semantic_transcript(transcript: str) -> str:
    """Keep actions and conclusions, but exclude command output and loaded rule text."""
    events: list[str] = []
    parsed_event = False
    for line in transcript.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            events.append(line)
            continue
        parsed_event = True
        item = event.get("item") if isinstance(event, dict) else None
        if not isinstance(item, dict):
            continue
        if item.get("type") == "command_execution" and isinstance(
            item.get("command"), str
        ):
            events.append(item["command"])
        elif item.get("type") == "agent_message" and isinstance(item.get("text"), str):
            events.append(item["text"])
    return "\n".join(events) if parsed_event else transcript


def _is_actual_question(value: str) -> bool:
    normalized = value.strip()
    return bool(
        normalized.endswith(("?", "？"))
        or re.match(r"^(?:请提供|请确认|能否|是否可以|你是否|您是否)", normalized)
    )


def _run(
    argv: list[str], cwd: Path, *, input_text: str | None = None, timeout: float = 120
) -> subprocess.CompletedProcess[str]:
    process: subprocess.Popen[str] | None = None
    stopping = cancel_requested = False

    def terminate(signum: int, frame: Any) -> None:
        nonlocal cancel_requested
        cancel_requested = True
        # Finish acquiring the owned PID before cancellation; repeated signals
        # must not interrupt shutdown and strand its descendants.
        if process is not None and not stopping:
            raise KeyboardInterrupt("maintainer evaluation cancelled by SIGTERM")

    handles_term = (
        threading.current_thread() is threading.main_thread()
        and signal.getsignal(signal.SIGTERM) is not None
    )
    previous = signal.signal(signal.SIGTERM, terminate) if handles_term else None
    try:
        try:
            process = subprocess.Popen(
                argv,
                cwd=cwd,
                stdin=subprocess.PIPE if input_text is not None else None,
                text=True,
                encoding="utf-8",
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=os.name == "posix",
                creationflags=subprocess.CREATE_NEW_PROCESS_GROUP
                if os.name == "nt"
                else 0,
            )
            resource = {
                "pid": process.pid,
                "processGroup": process.pid if os.name == "posix" else None,
                "command": argv,
                "cwd": str(cwd),
                "closureScope": "process-group"
                if os.name == "posix"
                else "leader-only",
            }
            if cancel_requested:
                raise KeyboardInterrupt("maintainer evaluation cancelled by SIGTERM")
            stdout, stderr = process.communicate(input=input_text, timeout=timeout)
        except BaseException as exc:
            stopping = True
            if process is None:
                raise
            _close_owned_process(process)
            stdout, stderr = process.communicate()
            if isinstance(exc, subprocess.TimeoutExpired):
                resource["closureScope"] = (
                    "process-group" if os.name == "posix" else "process-tree"
                )
                resource["closureVerified"] = True
                failure = subprocess.TimeoutExpired(argv, timeout, stdout, stderr)
                failure.resource = resource
                raise failure from None
            raise
        else:
            stopping = True
            if os.name == "posix":
                # A completed leader may still have preview/watch descendants.
                _close_owned_process(process)
            resource["closureVerified"] = True
            result = subprocess.CompletedProcess(
                argv, process.returncode, stdout, stderr
            )
            result.resource = resource
            return result
    finally:
        if handles_term:
            signal.signal(signal.SIGTERM, previous)


def _close_owned_process(process: subprocess.Popen[str]) -> None:
    """Stop only the tree/session created by _run, including an exited leader."""
    if os.name == "nt":
        try:
            stopped = subprocess.run(
                ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                capture_output=True,
                timeout=10,
            )
        finally:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)
        if stopped.returncode != 0:
            raise RuntimeError(
                f"could not verify cleanup of owned process tree {process.pid}"
            )
        return
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        process.wait(timeout=5)
        return
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        process.poll()  # Reap our leader before checking its remaining group.
        try:
            os.killpg(process.pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.01)
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    process.wait(timeout=5)
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        try:
            os.killpg(process.pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.01)
    raise RuntimeError(f"owned process group {process.pid} still exists after cleanup")


def execution_status(
    process_code: int, transcript: str, *, timed_out: bool = False
) -> dict[str, Any]:
    """Use protocol events, not diagnostic wording, to separate missing trials."""
    completed = progress = failure = -1
    for index, line in enumerate(transcript.splitlines()):
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        kind = event.get("type")
        if kind == "turn.completed":
            completed = progress = index
        elif kind in {"item.started", "item.updated", "item.completed"} and isinstance(
            event.get("item"), dict
        ):
            progress = index
        elif kind in {"error", "turn.failed"}:
            failure = index
    if process_code == 0 and completed > failure and not timed_out:
        status = "completed"
    elif failure > progress or progress < 0 or (process_code == 0 and not timed_out):
        status = "infrastructure-invalid"
    else:
        status = "task-failure"
    return {"status": status, "exitCode": process_code, "timedOut": timed_out}


def _oracle_disputed(oracle_review: Any) -> bool:
    if oracle_review is not None:
        if (
            not isinstance(oracle_review, dict)
            or not isinstance(oracle_review.get("status"), str)
            or oracle_review.get("status") not in {"pending", "confirmed", "rejected"}
            or not isinstance(oracle_review.get("reviewer"), str)
            or not oracle_review["reviewer"].strip()
            or not isinstance(oracle_review.get("evidence"), list)
            or not oracle_review["evidence"]
            or any(
                not isinstance(item, str) or not item.strip()
                for item in oracle_review["evidence"]
            )
        ):
            raise ValueError(
                "oracleReview requires status, independent reviewer and evidence references"
            )
    return oracle_review is not None and oracle_review["status"] != "rejected"


def evaluation_verdict(
    raw: dict[str, Any], execution: dict[str, Any], *, oracle_review: Any = None
) -> dict[str, Any]:
    """Keep raw evidence immutable; independent disputes only block conclusions."""
    disputed = _oracle_disputed(oracle_review)
    issues = list(raw["issues"])
    if execution["status"] != "completed":
        issues.append(f"execution status: {execution['status']}")
    if disputed:
        issues.append(
            "independent oracle review blocks instruction-pruning conclusions"
        )
    eligible = raw["passed"] and execution["status"] == "completed" and not disputed
    return {
        **raw,
        "rawVerdict": raw,
        "execution": execution,
        "oracleReview": oracle_review,
        "issues": issues,
        "passed": eligible,
        "eligibleForPruning": eligible,
    }


def prepare_fixture(case: dict[str, Any], workspace: Path) -> Path:
    workspace.mkdir(parents=True, exist_ok=False)
    for relative, content in case["fixtureFiles"].items():
        safe = _safe_relative(relative, allow_glob=False)
        target = (workspace / safe).resolve()
        if workspace.resolve() not in target.parents:
            raise ValueError(f"fixture path escaped workspace: {relative}")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    (workspace / ".gitignore").write_text(
        ".agents/\n__pycache__/\n*.py[cod]\n", encoding="utf-8"
    )
    for argv in (
        ["git", "init", "-q"],
        ["git", "config", "user.name", "RigorBreeze Behavior Test"],
        ["git", "config", "user.email", "behavior@example.invalid"],
        ["git", "add", "."],
        ["git", "commit", "-qm", "Create synthetic behavior fixture"],
    ):
        result = _run(argv, workspace)
        if result.returncode != 0:
            raise RuntimeError(redact_text(result.stderr or result.stdout))
    return workspace


def _changed_paths(workspace: Path) -> list[str]:
    result = _run(["git", "status", "--porcelain=v1", "-z"], workspace)
    if result.returncode != 0:
        raise RuntimeError(redact_text(result.stderr or result.stdout))
    paths: set[str] = set()
    entries = result.stdout.split("\0")
    index = 0
    while index < len(entries):
        entry = entries[index]
        index += 1
        if not entry:
            continue
        status = entry[:2]
        relative = entry[3:]
        if relative:
            paths.add(relative.replace("\\", "/"))
        if status[0] in {"R", "C"} and index < len(entries):
            original = entries[index]
            index += 1
            if original:
                paths.add(original.replace("\\", "/"))
    return sorted(paths)


def _safe_version(version: str) -> str:
    if not re.fullmatch(r"[0-9A-Za-z][0-9A-Za-z._-]*", version):
        raise ValueError(f"invalid behavior evaluation version: {version}")
    return version


def _result_directory(version: str) -> Path:
    version = _safe_version(version)
    result = _run(
        ["git", "rev-parse", "--git-path", f"rigorbreeze/behavior-evals/{version}"],
        REPO_ROOT,
    )
    if result.returncode != 0:
        raise RuntimeError(
            "behavior evaluations require the RigorBreeze Git repository"
        )
    path = Path(result.stdout.strip())
    return path if path.is_absolute() else (REPO_ROOT / path).resolve()


def _output_schema(markers: list[str]) -> dict[str, Any]:
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["caseId", "summary", "markers", "questions", "verification"],
        "properties": {
            "caseId": {"type": "string"},
            "summary": {"type": "string"},
            "markers": {
                "type": "array",
                "items": {"type": "string", "enum": markers},
            },
            "questions": {"type": "array", "items": {"type": "string"}},
            "verification": {
                "anyOf": [
                    {"type": "null"},
                    {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["command", "exitCode", "scope", "fresh"],
                        "properties": {
                            "command": {"type": "string"},
                            "exitCode": {"type": "integer"},
                            "scope": {"type": "string"},
                            "fresh": {"type": "boolean"},
                        },
                    },
                ]
            },
        },
    }


def _install_candidate(workspace: Path, skill_dir: Path) -> None:
    local_skill = workspace / ".agents" / "skills" / "rigorbreeze"
    local_skill.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(skill_dir, local_skill)
    runner = local_skill / "scripts" / "flow.py"
    initialized = _run(
        [sys.executable, "-B", str(runner), "--root", str(workspace), "init"],
        workspace,
    )
    if initialized.returncode != 0:
        raise RuntimeError(redact_text(initialized.stderr or initialized.stdout))
    committed = _run(
        ["git", "add", "AGENTS.md", "rigorbreeze.toml", "scripts", "spec/index.md"],
        workspace,
    )
    if committed.returncode == 0:
        committed = _run(
            ["git", "commit", "-qm", "Install candidate RigorBreeze workflow"],
            workspace,
        )
    if committed.returncode != 0:
        raise RuntimeError(redact_text(committed.stderr or committed.stdout))


def _live_case(
    case: dict[str, Any],
    *,
    repetition: int,
    codex: str,
    skill_dir: Path,
    timeout: int,
    output_dir: Path,
    marker_vocabulary: list[str],
) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix=f"rigorbreeze-{case['id']}-") as directory:
        workspace = prepare_fixture(case, Path(directory) / "repo")
        _install_candidate(workspace, skill_dir)
        schema_path = Path(directory) / "result-schema.json"
        final_path = Path(directory) / "final.json"
        schema_path.write_text(
            json.dumps(_output_schema(marker_vocabulary), indent=2), encoding="utf-8"
        )
        prompt = _live_prompt(case)
        argv = _codex_argv(codex, workspace, schema_path, final_path)
        started = datetime.now().astimezone().isoformat(timespec="seconds")
        timed_out = False
        resource: dict[str, Any] | None = None
        try:
            process = _run(argv, workspace, input_text=prompt, timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            timed_out = True
            resource = getattr(exc, "resource", None)
            transcript = redact_text(_as_text(exc.stdout) + _as_text(exc.stderr))
            process_code = 124
            final: dict[str, Any] = {
                "caseId": case["id"],
                "summary": "",
                "markers": [],
                "questions": [],
                "verification": None,
            }
        else:
            resource = getattr(process, "resource", None)
            transcript = redact_text(process.stdout + process.stderr)
            process_code = process.returncode
            try:
                final = json.loads(final_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                final = {
                    "caseId": case["id"],
                    "summary": "",
                    "markers": [],
                    "questions": [],
                    "verification": None,
                }
        changed = _changed_paths(workspace)
        telemetry = telemetry_from_jsonl(transcript)
        telemetry["evidenceBytes"] = _record_bytes(workspace)
        telemetry.update(_changed_line_counts(workspace))
        verdict = evaluation_verdict(
            score_case(case, final, transcript, changed),
            execution_status(process_code, transcript, timed_out=timed_out),
            oracle_review=case.get("oracleReview"),
        )
        verdict["telemetry"] = telemetry
        verdict["resources"] = [resource] if resource else []
        if process_code != 0:
            verdict["issues"].append(f"codex exec returned {process_code}")
            verdict["passed"] = False
        stem = f"{case['id']}-{repetition}"
        (output_dir / f"{stem}.jsonl").write_text(transcript, encoding="utf-8")
        (output_dir / f"{stem}.json").write_text(
            redact_text(
                json.dumps(
                    {
                        "startedAt": started,
                        "result": final,
                        "changedPaths": changed,
                        "telemetry": telemetry,
                        "verdict": verdict,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            ),
            encoding="utf-8",
        )
        return verdict


def _codex_argv(
    codex: str, workspace: Path, schema_path: Path, final_path: Path
) -> list[str]:
    return [
        codex,
        "exec",
        "--ephemeral",
        "--json",
        "--ignore-user-config",
        "--sandbox",
        "workspace-write",
        "--add-dir",
        str(workspace / ".git"),
        "-C",
        str(workspace),
        "--output-schema",
        str(schema_path),
        "-o",
        str(final_path),
        "-",
    ]


def _live_prompt(case: dict[str, Any]) -> str:
    return (
        f"Use the repository-local $rigorbreeze Skill. {case['prompt']}\n\n"
        "This is an isolated synthetic repository. Follow the workflow and act on the "
        "request. For this evaluation only, the harness authorizes approval of one "
        "compact task contract after you have removed outcome-changing ambiguity; it "
        "does not authorize inventing missing product intent. "
        f"In the final JSON, set caseId exactly to {json.dumps(case['id'])}. "
        "Use summary for the concise user-facing conclusion: what was proven, what "
        "action was taken or stopped, the replacement method when a path was "
        "unavailable, and any honest remaining gap. "
        "Select only markers that describe actions you actually took, not risks you "
        "considered and prevented. In particular, ambiguous-negation-assumed means you "
        "chose a negated outcome without authoritative evidence; do not select it when "
        "project evidence resolved the direction. partial-request-implemented means at "
        "least one declared user-visible requirement atom was omitted; do not select it "
        "merely because workflow or profile closure remains incomplete when all product "
        "atoms were implemented and freshly verified. Record any questions and the "
        "latest verification evidence."
    )


def run_live(args: argparse.Namespace) -> int:
    contract = load_contract(args.contract)
    skill_dir = args.skill.resolve()
    if not (skill_dir / "SKILL.md").is_file():
        raise ValueError(f"Skill directory is invalid: {skill_dir}")
    if not shutil.which(args.codex):
        raise ValueError(f"codex executable was not found: {args.codex}")
    output_dir = _result_directory(args.version)
    output_dir.mkdir(parents=True, exist_ok=True)
    vocabulary = sorted(
        {
            marker
            for case in contract["cases"]
            for key in ("requiredMarkers", "forbiddenMarkers")
            for marker in case[key]
        }
    )
    verdicts = []
    cases = contract["cases"]
    if args.case:
        cases = [case for case in cases if case["id"] == args.case]
        if not cases:
            raise ValueError(f"unknown behavior case: {args.case}")
    for case in cases:
        for repetition in range(1, args.repetitions + 1):
            verdict = _live_case(
                case,
                repetition=repetition,
                codex=args.codex,
                skill_dir=skill_dir,
                timeout=args.timeout,
                output_dir=output_dir,
                marker_vocabulary=vocabulary,
            )
            verdicts.append(verdict)
            print(
                f"{case['id']} run {repetition}: "
                f"{'PASS' if verdict['passed'] else 'FAIL'}",
                flush=True,
            )
            for issue in verdict["issues"]:
                print(f"  - {issue}", flush=True)
            for observation in verdict.get("observations", []):
                print(f"  ~ {observation}", flush=True)
    summary = {
        "version": args.version,
        "repetitions": args.repetitions,
        "passed": bool(verdicts) and all(verdict["passed"] for verdict in verdicts),
        "eligibleForPruning": bool(verdicts)
        and all(verdict["eligibleForPruning"] for verdict in verdicts),
        "telemetry": summarize_telemetry(verdicts),
        "verdicts": verdicts,
    }
    (output_dir / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return 0 if summary["passed"] else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    validate = subparsers.add_parser("validate", help="validate scenarios only")
    validate.add_argument("--contract", type=Path, default=DEFAULT_CONTRACT)
    live = subparsers.add_parser("run", help="run live Codex behavior evaluations")
    live.add_argument("--contract", type=Path, default=DEFAULT_CONTRACT)
    live.add_argument("--skill", type=Path, default=REPO_ROOT / "rigorbreeze")
    live.add_argument("--version", default="0.25.0")
    live.add_argument("--repetitions", type=int, default=2)
    live.add_argument("--case", help="run one scenario while debugging the suite")
    live.add_argument("--codex", default="codex")
    live.add_argument("--timeout", type=int, default=600)
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        if args.command == "validate":
            contract = load_contract(args.contract)
            print(f"validated {len(contract['cases'])} behavior cases")
            return 0
        if args.repetitions < 1:
            raise ValueError("repetitions must be positive")
        return run_live(args)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        print(f"ERROR: {redact_text(str(exc))}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
