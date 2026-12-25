#!/usr/bin/env python3
"""Out-of-process OmniRoute executor for isolated Antigravity skill workflows.

Reads a PLAN.md with `## Files`, fenced `## Test Command`, and `## Instructions`,
calls an OpenAI-compatible OmniRoute `/v1/chat/completions` endpoint to generate
JSON file edits, enforces git-repo and strict allowlist guardrails, runs tests
with up to 2 retries (3 total attempts), writes full traces to
`.omni-executor/last_run.log`, and prints only a concise 3-4 line summary.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path, PurePosixPath
import posixpath
import re
import subprocess
import sys
import urllib.error
import urllib.request

DEFAULT_BASE_URL = "http://localhost:20128/v1"
DEFAULT_MODEL = "auto/coding"
DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_TIMEOUT = 120
LOG_RELATIVE_PATH = Path(".omni-executor") / "last_run.log"

_HEADING_RE = re.compile(r"^##\s+(.+?)\s*$")
_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})(.*)$")
_LIST_ITEM_RE = re.compile(r"^\s*(?:[-*+]|\d+\.)\s+(.+?)\s*$")
_BACKTICK_START_RE = re.compile(r"^`([^`]+)`")
_TRAILING_DESC_RE = re.compile(r"\s+(?:—|–|-|#)\s+.*$")
_DRIVE_LETTER_RE = re.compile(r"^[A-Za-z]:")

SYSTEM_PROMPT = """You are a precise code executor operating under strict file guardrails.
Return ONLY a single valid JSON object matching this exact schema (no prose, no extra keys):
{"edits": [{"path": "relative/path/to/file", "content": "full file content"}]}

Rules:
- Only edit paths explicitly listed under Allowed Files.
- Output the COMPLETE updated content for every file you edit.
- Never attempt to create or modify unlisted files, absolute paths, parent traversals (..), or .git/.
"""


@dataclass(frozen=True)
class Plan:
    files: list[str]
    test_command: str
    instructions: str


@dataclass(frozen=True)
class Config:
    base_url: str
    api_key: str
    model: str
    max_attempts: int = DEFAULT_MAX_ATTEMPTS
    request_timeout: int = DEFAULT_TIMEOUT
    test_timeout: int = DEFAULT_TIMEOUT


def find_git_root(cwd: Path) -> Path:
    """Return the enclosing git worktree root or raise RuntimeError."""
    result = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0 or not result.stdout.strip():
        raise RuntimeError(
            "Not inside a git repository; refusing to run unguarded edits."
        )
    return Path(result.stdout.strip()).resolve()


def load_dotenv_defaults(repo_root: Path) -> dict[str, str]:
    """Parse simple KEY=VALUE lines from `<repo_root>/.env` if present."""
    env_path = repo_root / ".env"
    if not env_path.is_file():
        return {}
    values: dict[str, str] = {}
    for raw_line in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        if key:
            values[key] = val
    return values


def _parse_int_env(value: str | None, default: int) -> int:
    if not value:
        return default
    try:
        parsed = int(value)
    except ValueError:
        return default
    return parsed if parsed > 0 else default


def load_config(repo_root: Path, max_attempts: int = DEFAULT_MAX_ATTEMPTS) -> Config:
    """Load runtime config from os.environ with `.env` fallback for unset keys."""
    dotenv = load_dotenv_defaults(repo_root)

    def get_setting(name: str, default: str = "") -> str:
        if name in os.environ and os.environ[name] != "":
            return os.environ[name]
        return dotenv.get(name, default)

    base_url = get_setting("OMNIROUTE_BASE_URL", DEFAULT_BASE_URL).strip()
    api_key = get_setting("OMNIROUTE_API_KEY", "").strip()
    model = get_setting("OMNIROUTE_MODEL", DEFAULT_MODEL).strip()
    request_timeout = _parse_int_env(
        get_setting("OMNIROUTE_TIMEOUT", str(DEFAULT_TIMEOUT)), DEFAULT_TIMEOUT
    )
    test_timeout = _parse_int_env(
        get_setting("OMNIROUTE_TEST_TIMEOUT", str(DEFAULT_TIMEOUT)), DEFAULT_TIMEOUT
    )
    return Config(
        base_url=base_url or DEFAULT_BASE_URL,
        api_key=api_key,
        model=model or DEFAULT_MODEL,
        max_attempts=max_attempts,
        request_timeout=request_timeout,
        test_timeout=test_timeout,
    )


def normalize_repo_path(raw_path: str, repo_root: Path) -> tuple[str, Path]:
    """Validate and normalize a repo-relative path, blocking traversal and escapes."""
    cleaned = raw_path.strip().strip("`").strip()
    if not cleaned:
        raise ValueError("Empty file path.")
    if "\x00" in cleaned:
        raise ValueError(f"Invalid NUL byte in path: {raw_path!r}")
    if cleaned.startswith("/") or cleaned.startswith("\\") or _DRIVE_LETTER_RE.match(cleaned):
        raise ValueError(f"Absolute paths are not allowed: {cleaned}")

    slash_path = cleaned.replace("\\", "/")
    raw_parts = [part for part in slash_path.split("/") if part]
    if not raw_parts:
        raise ValueError(f"Invalid file path: {raw_path!r}")
    if any(part == ".." for part in raw_parts):
        raise ValueError(f"Path traversal ('..') is not allowed: {cleaned}")

    normalized = posixpath.normpath(slash_path)
    while normalized.startswith("./"):
        normalized = normalized[2:]
    if normalized in ("", ".", "..") or normalized.startswith("../"):
        raise ValueError(f"Invalid repo-relative path: {cleaned}")

    parts = PurePosixPath(normalized).parts
    if not parts or parts[0] == ".git" or ".git" in parts:
        raise ValueError(f"Writes inside .git/ are not allowed: {cleaned}")

    resolved_root = repo_root.resolve()
    resolved_target = (resolved_root / Path(*parts)).resolve()
    if not resolved_target.is_relative_to(resolved_root) or resolved_target == resolved_root:
        raise ValueError(f"Path escapes repository root: {cleaned}")

    resolved_rel = resolved_target.relative_to(resolved_root)
    if resolved_rel.parts and resolved_rel.parts[0] == ".git":
        raise ValueError(f"Resolved path points inside .git/: {cleaned}")

    return normalized, resolved_target


def _split_markdown_sections(text: str) -> dict[str, list[str]]:
    """Split Markdown by `## Heading` lines while ignoring headings inside code fences."""
    sections: dict[str, list[str]] = {}
    current_heading: str | None = None
    fence_char: str | None = None
    fence_len = 0

    for line in text.splitlines():
        fence_match = _FENCE_RE.match(line)
        if fence_match:
            marker = fence_match.group(1)
            info = fence_match.group(2).strip()
            if fence_char is None:
                fence_char = marker[0]
                fence_len = len(marker)
            elif marker[0] == fence_char and len(marker) >= fence_len and not info:
                fence_char = None
                fence_len = 0
            if current_heading is not None:
                sections[current_heading].append(line)
            continue

        if fence_char is None:
            heading_match = _HEADING_RE.match(line)
            if heading_match:
                current_heading = heading_match.group(1).strip()
                sections.setdefault(current_heading, [])
                continue

        if current_heading is not None:
            sections[current_heading].append(line)

    return sections


def _extract_first_fenced_block(lines: list[str]) -> str | None:
    """Return the contents of the first fenced code block in `lines`, or None."""
    fence_char: str | None = None
    fence_len = 0
    captured: list[str] = []

    for line in lines:
        fence_match = _FENCE_RE.match(line)
        if fence_match:
            marker = fence_match.group(1)
            info = fence_match.group(2).strip()
            if fence_char is None:
                fence_char = marker[0]
                fence_len = len(marker)
                captured = []
                continue
            if marker[0] == fence_char and len(marker) >= fence_len and not info:
                return "\n".join(captured).strip()
        if fence_char is not None:
            captured.append(line)

    return None


def parse_plan(plan_path: Path, repo_root: Path) -> Plan:
    """Parse and validate PLAN.md into a Plan object."""
    if not plan_path.is_file():
        raise FileNotFoundError(f"Plan file not found: {plan_path}")

    raw_text = plan_path.read_text(encoding="utf-8")
    sections = _split_markdown_sections(raw_text)

    required = ("Files", "Test Command", "Instructions")
    missing = [name for name in required if name not in sections]
    if missing:
        raise ValueError(
            "PLAN.md is missing required section(s): "
            + ", ".join(f"## {name}" for name in missing)
        )

    files: list[str] = []
    seen: set[str] = set()
    for line in sections["Files"]:
        match = _LIST_ITEM_RE.match(line)
        if not match:
            continue
        item = match.group(1).strip()
        bt_match = _BACKTICK_START_RE.match(item)
        if bt_match:
            candidate = bt_match.group(1).strip()
        else:
            candidate = _TRAILING_DESC_RE.sub("", item).strip().strip("`").strip()
        normalized, _ = normalize_repo_path(candidate, repo_root)
        if normalized not in seen:
            seen.add(normalized)
            files.append(normalized)

    if not files:
        raise ValueError("PLAN.md `## Files` section must list at least one file.")

    test_command = _extract_first_fenced_block(sections["Test Command"])
    if not test_command:
        raise ValueError(
            "PLAN.md `## Test Command` section must contain a non-empty fenced code block."
        )

    instructions = "\n".join(sections["Instructions"]).strip()
    if not instructions:
        raise ValueError("PLAN.md `## Instructions` section cannot be empty.")

    return Plan(files=files, test_command=test_command, instructions=instructions)


def _build_completions_url(base_url: str) -> str:
    stripped = base_url.rstrip("/")
    if stripped.endswith("/chat/completions"):
        return stripped
    return f"{stripped}/chat/completions"


def _post_chat_completions(
    url: str,
    headers: dict[str, str],
    payload: dict[str, object],
    timeout: int,
) -> dict[str, object]:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url=url, data=data, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw_body = resp.read().decode("utf-8", errors="replace")
    parsed = json.loads(raw_body)
    if not isinstance(parsed, dict):
        raise RuntimeError("OmniRoute returned a non-object JSON payload.")
    return parsed


def call_omniroute(config: Config, messages: list[dict[str, str]]) -> str:
    """Call OmniRoute OpenAI-compatible chat completions endpoint."""
    url = _build_completions_url(config.base_url)
    headers = {"Content-Type": "application/json"}
    if config.api_key:
        headers["Authorization"] = f"Bearer {config.api_key}"

    payload: dict[str, object] = {
        "model": config.model,
        "temperature": 0,
        "response_format": {"type": "json_object"},
        "messages": messages,
    }

    try:
        response_data = _post_chat_completions(url, headers, payload, config.request_timeout)
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        if exc.code == 400 and "response_format" in err_body.lower():
            payload.pop("response_format", None)
            try:
                response_data = _post_chat_completions(
                    url, headers, payload, config.request_timeout
                )
            except urllib.error.HTTPError as retry_exc:
                retry_body = retry_exc.read().decode("utf-8", errors="replace")
                raise RuntimeError(
                    f"OmniRoute HTTP {retry_exc.code}: {single_line_error(retry_body)}"
                ) from retry_exc
            except urllib.error.URLError as retry_exc:
                raise RuntimeError(
                    f"OmniRoute request failed: {retry_exc.reason}"
                ) from retry_exc
        else:
            raise RuntimeError(
                f"OmniRoute HTTP {exc.code}: {single_line_error(err_body)}"
            ) from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"OmniRoute request failed: {exc.reason}") from exc
    except TimeoutError as exc:
        raise RuntimeError("OmniRoute request timed out.") from exc
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"OmniRoute returned invalid JSON: {exc}") from exc

    choices = response_data.get("choices")
    if not isinstance(choices, list) or not choices:
        raise RuntimeError("OmniRoute response missing `choices`.")
    first = choices[0]
    if not isinstance(first, dict):
        raise RuntimeError("OmniRoute response choice is not an object.")
    message = first.get("message")
    if not isinstance(message, dict) or not isinstance(message.get("content"), str):
        raise RuntimeError("OmniRoute response missing string `message.content`.")
    return message["content"]


def _strip_json_fences(raw_content: str) -> str:
    text = raw_content.strip()
    lines = text.splitlines()
    if len(lines) >= 2:
        first_match = _FENCE_RE.match(lines[0])
        if first_match:
            fence_char = first_match.group(1)[0]
            fence_len = len(first_match.group(1))
            last_match = _FENCE_RE.match(lines[-1])
            if (
                last_match
                and last_match.group(1)[0] == fence_char
                and len(last_match.group(1)) >= fence_len
                and not last_match.group(2).strip()
            ):
                return "\n".join(lines[1:-1]).strip()
    return text


def parse_edits_response(raw_content: str) -> list[dict[str, str]]:
    """Parse model output into a list of `{"path": ..., "content": ...}` dicts."""
    cleaned = _strip_json_fences(raw_content)
    try:
        data = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Model response is not valid JSON: {exc}") from exc

    if not isinstance(data, dict):
        raise ValueError("Model JSON root must be an object.")

    edits: list[dict[str, str]] = []
    if "edits" in data:
        raw_edits = data["edits"]
        if not isinstance(raw_edits, list):
            raise ValueError("`edits` field must be a list.")
        for entry in raw_edits:
            if (
                not isinstance(entry, dict)
                or not isinstance(entry.get("path"), str)
                or not isinstance(entry.get("content"), str)
            ):
                raise ValueError(
                    "Each entry in `edits` must be an object with string `path` and `content`."
                )
            edits.append({"path": entry["path"], "content": entry["content"]})
        return edits

    if "files" in data and isinstance(data["files"], dict):
        for path, content in data["files"].items():
            if not isinstance(path, str) or not isinstance(content, str):
                raise ValueError(
                    "`files` map must contain only string paths and string contents."
                )
            edits.append({"path": path, "content": content})
        return edits

    raise ValueError("Model JSON must contain an `edits` list (or `files` mapping).")


def validate_and_apply_edits(
    edits: list[dict[str, str]],
    allowed_files: set[str],
    repo_root: Path,
) -> list[str]:
    """Atomically validate all edit paths against the allowlist before writing any file."""
    staged: list[tuple[str, Path, str]] = []
    for entry in edits:
        raw_path = entry["path"]
        content = entry["content"]
        try:
            normalized, target_path = normalize_repo_path(raw_path, repo_root)
        except ValueError as exc:
            raise PermissionError(f"Blocked unsafe edit path '{raw_path}': {exc}") from exc
        if normalized not in allowed_files:
            raise PermissionError(f"Blocked edit to unlisted file: {normalized}")
        staged.append((normalized, target_path, content))

    modified: list[str] = []
    seen: set[str] = set()
    for normalized, target_path, content in staged:
        target_path.parent.mkdir(parents=True, exist_ok=True)
        target_path.write_text(content, encoding="utf-8")
        if normalized not in seen:
            seen.add(normalized)
            modified.append(normalized)
    return modified


def run_test_command(
    test_command: str,
    repo_root: Path,
    timeout: int = DEFAULT_TIMEOUT,
) -> tuple[int, str, str]:
    """Execute the plan's test command inside `repo_root`."""
    try:
        completed = subprocess.run(
            test_command,
            shell=True,
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return completed.returncode, completed.stdout, completed.stderr
    except subprocess.TimeoutExpired as exc:
        stdout = exc.stdout if isinstance(exc.stdout, str) else (exc.stdout or b"").decode("utf-8", errors="replace")
        stderr = exc.stderr if isinstance(exc.stderr, str) else (exc.stderr or b"").decode("utf-8", errors="replace")
        return 124, stdout, (stderr + "\nTest command timed out.").strip()


def extract_error_tail(
    stdout: str,
    stderr: str,
    max_lines: int = 30,
    max_chars: int = 1500,
) -> str:
    """Return only the bounded trailing lines/chars of test output."""
    parts = [part.strip("\n") for part in (stdout, stderr) if part and part.strip()]
    if not parts:
        return "No test output captured."
    combined = "\n".join(parts)
    lines = combined.splitlines()
    tailed = "\n".join(lines[-max_lines:])
    if len(tailed) > max_chars:
        tailed = tailed[-max_chars:]
    return tailed


def single_line_error(text: str, max_chars: int = 300) -> str:
    """Collapse text into a single concise line capped at `max_chars` (keeping tail)."""
    collapsed = " ".join(text.split())
    if len(collapsed) > max_chars:
        return "..." + collapsed[-(max_chars - 3) :]
    return collapsed


def format_summary(
    status: str,
    attempts: int,
    max_attempts: int,
    modified: list[str],
    tests_summary: str,
    error: str | None = None,
) -> str:
    """Format the strict 3-4 line stdout verdict."""
    mod_str = ", ".join(modified) if modified else "none"
    lines = [
        f"STATUS: {status} (attempts: {attempts}/{max_attempts})",
        f"MODIFIED: {mod_str}",
        f"TESTS: {tests_summary}",
    ]
    if status == "FAIL" and error:
        lines.append(f"ERROR: {single_line_error(error)}")
    return "\n".join(lines)


def _read_current_files(plan: Plan, repo_root: Path) -> str:
    chunks: list[str] = []
    for rel_path in plan.files:
        _, target = normalize_repo_path(rel_path, repo_root)
        if target.is_file():
            content = target.read_text(encoding="utf-8", errors="replace")
            chunks.append(f"### {rel_path}\n```\n{content}\n```")
        else:
            chunks.append(f"### {rel_path}\n(does not exist yet)")
    return "\n\n".join(chunks)


def _build_messages(
    plan: Plan,
    repo_root: Path,
    previous_error_tail: str | None = None,
) -> list[dict[str, str]]:
    allowed_block = "\n".join(f"- {path}" for path in plan.files)
    current_contents = _read_current_files(plan, repo_root)

    sections = [
        f"## Allowed Files\n{allowed_block}",
        f"## Current File Contents\n{current_contents}",
        f"## Instructions\n{plan.instructions}",
        f"## Test Command\n```bash\n{plan.test_command}\n```",
    ]
    if previous_error_tail is not None:
        sections.append(f"## Previous Attempt Failure (Tail Only)\n```\n{previous_error_tail}\n```")

    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": "\n\n".join(sections)},
    ]


class _RunLogger:
    def __init__(self, log_path: Path) -> None:
        self.log_path = log_path
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self._lines: list[str] = []

    def log(self, message: str) -> None:
        self._lines.append(message)

    def flush(self) -> None:
        self.log_path.write_text("\n".join(self._lines) + "\n", encoding="utf-8")


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Execute a PLAN.md via OmniRoute with isolated stdout summaries."
    )
    parser.add_argument(
        "plan_path",
        nargs="?",
        default="PLAN.md",
        help="Path to PLAN.md (default: PLAN.md)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate git repository and PLAN.md without calling OmniRoute or modifying files.",
    )
    parser.add_argument(
        "--max-attempts",
        type=int,
        default=DEFAULT_MAX_ATTEMPTS,
        help=f"Maximum total attempts including retries (default: {DEFAULT_MAX_ATTEMPTS}).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    max_attempts = args.max_attempts if args.max_attempts >= 1 else DEFAULT_MAX_ATTEMPTS

    try:
        repo_root = find_git_root(Path.cwd())
    except RuntimeError as exc:
        print(format_summary("FAIL", 0, max_attempts, [], "not run", str(exc)))
        return 1

    plan_path = Path(args.plan_path)
    if not plan_path.is_absolute():
        plan_path = Path.cwd() / plan_path

    try:
        plan = parse_plan(plan_path, repo_root)
    except (FileNotFoundError, ValueError) as exc:
        print(format_summary("FAIL", 0, max_attempts, [], "not run", str(exc)))
        return 1

    if args.dry_run:
        print(format_summary("PASS", 0, max_attempts, [], "skipped (dry-run)"))
        return 0

    config = load_config(repo_root, max_attempts=max_attempts)
    logger = _RunLogger(repo_root / LOG_RELATIVE_PATH)
    timestamp = datetime.now(timezone.utc).isoformat()
    logger.log(f"timestamp: {timestamp}")
    logger.log(f"plan_path: {plan_path}")
    logger.log(f"base_url: {config.base_url}")
    logger.log(f"model: {config.model}")
    logger.log(f"api_key_configured: {bool(config.api_key)}")
    logger.log(f"allowed_files: {', '.join(plan.files)}")
    logger.log(f"test_command: {plan.test_command}")

    allowed_set = set(plan.files)
    all_modified: list[str] = []
    seen_modified: set[str] = set()
    previous_error_tail: str | None = None
    last_tests_summary = "not run"
    last_error = "Unknown failure."
    attempts_used = 0

    for attempt in range(1, max_attempts + 1):
        attempts_used = attempt
        logger.log(f"\n--- Attempt {attempt}/{max_attempts} ---")
        messages = _build_messages(plan, repo_root, previous_error_tail)
        prompt_chars = sum(len(m["content"]) for m in messages)
        logger.log(f"prompt_chars: {prompt_chars}")

        try:
            raw_content = call_omniroute(config, messages)
        except RuntimeError as exc:
            last_error = str(exc)
            previous_error_tail = last_error
            logger.log(f"api_error: {last_error}")
            continue

        logger.log("raw_model_content:")
        logger.log(raw_content)

        try:
            edits = parse_edits_response(raw_content)
        except ValueError as exc:
            last_error = str(exc)
            previous_error_tail = last_error
            logger.log(f"parse_error: {last_error}")
            continue

        try:
            modified_this_attempt = validate_and_apply_edits(edits, allowed_set, repo_root)
        except PermissionError as exc:
            err_msg = f"PermissionError: {exc}"
            logger.log(err_msg)
            summary = format_summary(
                "FAIL", attempt, max_attempts, all_modified, "not run", err_msg
            )
            logger.log("\n--- Summary ---")
            logger.log(summary)
            logger.flush()
            print(summary)
            return 1

        for path in modified_this_attempt:
            if path not in seen_modified:
                seen_modified.add(path)
                all_modified.append(path)

        logger.log(
            "applied_edits: "
            + (", ".join(modified_this_attempt) if modified_this_attempt else "none")
        )

        returncode, stdout, stderr = run_test_command(
            plan.test_command, repo_root, timeout=config.test_timeout
        )
        logger.log(f"test_exit_code: {returncode}")
        logger.log("test_stdout:")
        logger.log(stdout)
        logger.log("test_stderr:")
        logger.log(stderr)

        if returncode == 0:
            summary = format_summary(
                "PASS", attempt, max_attempts, all_modified, "passed (exit 0)"
            )
            logger.log("\n--- Summary ---")
            logger.log(summary)
            logger.flush()
            print(summary)
            return 0

        last_tests_summary = f"failed (exit {returncode})"
        previous_error_tail = extract_error_tail(stdout, stderr)
        last_error = previous_error_tail

    summary = format_summary(
        "FAIL", attempts_used, max_attempts, all_modified, last_tests_summary, last_error
    )
    logger.log("\n--- Summary ---")
    logger.log(summary)
    logger.flush()
    print(summary)
    return 1


if __name__ == "__main__":
    sys.exit(main())
