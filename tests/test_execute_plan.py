"""Offline unit tests for .agents/skills/omni-executor/scripts/execute_plan.py."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
EXECUTOR_SCRIPT = REPO_ROOT / ".agents" / "skills" / "omni-executor" / "scripts" / "execute_plan.py"
EXAMPLE_PLAN = REPO_ROOT / "examples" / "PLAN.md"


class _MockOmniRouteServer:
    """In-process mock for OmniRoute's POST /v1/chat/completions endpoint."""

    def __init__(self, responses: list[str]) -> None:
        self._responses = list(responses)
        self.requests: list[dict[str, object]] = []
        self._lock = threading.Lock()
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                raw_body = self.rfile.read(length).decode("utf-8")
                parsed = json.loads(raw_body) if raw_body else {}
                with parent._lock:
                    parent.requests.append(
                        {
                            "path": self.path,
                            "headers": {k.lower(): v for k, v in self.headers.items()},
                            "body": parsed,
                        }
                    )
                    if parent._responses:
                        content = parent._responses.pop(0)
                    else:
                        content = json.dumps({"edits": []})

                if self.path != "/v1/chat/completions":
                    self.send_response(404)
                    self.end_headers()
                    self.wfile.write(b'{"error":"not found"}')
                    return

                payload = {
                    "id": "chatcmpl-mock",
                    "object": "chat.completion",
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": content},
                            "finish_reason": "stop",
                        }
                    ],
                }
                encoded = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._server.server_port
        self.base_url = f"http://127.0.0.1:{self.port}/v1"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> "_MockOmniRouteServer":
        self._thread.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


def _init_git_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=str(repo_dir), check=True)


def _make_env(base_url: str, api_key: str = "sk-super-secret-test-key") -> dict[str, str]:
    env = os.environ.copy()
    env["OMNIROUTE_BASE_URL"] = base_url
    env["OMNIROUTE_API_KEY"] = api_key
    env["OMNIROUTE_MODEL"] = "auto/coding"
    return env


def _run_executor(
    cwd: Path,
    args: list[str],
    env: dict[str, str],
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(EXECUTOR_SCRIPT), *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


class TestExecutePlan(unittest.TestCase):
    def test_dry_run_parses_plan_without_calling_api(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, _MockOmniRouteServer([]) as mock:
            repo = Path(tmp)
            _init_git_repo(repo)
            (repo / "app.py").write_text("VALUE = 0\n", encoding="utf-8")
            (repo / "PLAN.md").write_text(
                "## Files\n"
                "- app.py\n\n"
                "## Test Command\n"
                "```bash\n"
                'python3 -c "import app; assert app.VALUE == 42"\n'
                "```\n\n"
                "## Instructions\n"
                "Set VALUE to 42.\n",
                encoding="utf-8",
            )

            result = _run_executor(repo, ["PLAN.md", "--dry-run"], _make_env(mock.base_url))

            self.assertEqual(result.returncode, 0, msg=result.stdout + result.stderr)
            self.assertEqual(
                result.stdout.strip().splitlines(),
                [
                    "STATUS: PASS (attempts: 0/3)",
                    "MODIFIED: none",
                    "TESTS: skipped (dry-run)",
                ],
            )
            self.assertEqual(len(mock.requests), 0)
            self.assertEqual((repo / "app.py").read_text(encoding="utf-8"), "VALUE = 0\n")
            self.assertFalse((repo / ".omni-executor").exists())

    def test_happy_path_passes_on_attempt_1(self) -> None:
        response = json.dumps(
            {"edits": [{"path": "app.py", "content": "VALUE = 42\n"}]}
        )
        secret_key = "sk-super-secret-test-key"
        with tempfile.TemporaryDirectory() as tmp, _MockOmniRouteServer([response]) as mock:
            repo = Path(tmp)
            _init_git_repo(repo)
            (repo / "app.py").write_text("VALUE = 0\n", encoding="utf-8")
            (repo / "PLAN.md").write_text(
                "## Files\n"
                "- app.py\n\n"
                "## Test Command\n"
                "```bash\n"
                'python3 -c "import app; assert app.VALUE == 42"\n'
                "```\n\n"
                "## Instructions\n"
                "Set VALUE to 42.\n",
                encoding="utf-8",
            )

            result = _run_executor(repo, ["PLAN.md"], _make_env(mock.base_url, secret_key))

            self.assertEqual(result.returncode, 0, msg=result.stdout + result.stderr)
            lines = result.stdout.strip().splitlines()
            self.assertEqual(
                lines,
                [
                    "STATUS: PASS (attempts: 1/3)",
                    "MODIFIED: app.py",
                    "TESTS: passed (exit 0)",
                ],
            )
            self.assertFalse(any(line.startswith("ERROR:") for line in lines))
            self.assertEqual((repo / "app.py").read_text(encoding="utf-8"), "VALUE = 42\n")
            self.assertEqual(len(mock.requests), 1)
            self.assertEqual(
                mock.requests[0]["headers"]["authorization"],  # type: ignore[index]
                f"Bearer {secret_key}",
            )
            log_path = repo / ".omni-executor" / "last_run.log"
            self.assertTrue(log_path.is_file())
            self.assertNotIn(secret_key, log_path.read_text(encoding="utf-8"))

    def test_retry_loop_passes_on_attempt_2_with_tail_only(self) -> None:
        noisy_test = (
            "for i in range(1, 81):\n"
            "    print(f'NOISE_LINE_{i:03d}')\n"
            "import app\n"
            "assert app.VALUE == 42, 'EXPECTED_TAIL_MARKER'\n"
        )
        attempt_1 = json.dumps(
            {"edits": [{"path": "app.py", "content": "VALUE = 1\n"}]}
        )
        attempt_2 = json.dumps(
            {"edits": [{"path": "app.py", "content": "VALUE = 42\n"}]}
        )
        with tempfile.TemporaryDirectory() as tmp, _MockOmniRouteServer(
            [attempt_1, attempt_2]
        ) as mock:
            repo = Path(tmp)
            _init_git_repo(repo)
            (repo / "app.py").write_text("VALUE = 0\n", encoding="utf-8")
            (repo / "check_app.py").write_text(noisy_test, encoding="utf-8")
            (repo / "PLAN.md").write_text(
                "## Files\n"
                "- app.py\n\n"
                "## Test Command\n"
                "```bash\n"
                "python3 check_app.py\n"
                "```\n\n"
                "## Instructions\n"
                "Make check_app.py pass by setting VALUE to 42.\n",
                encoding="utf-8",
            )

            result = _run_executor(repo, ["PLAN.md"], _make_env(mock.base_url))

            self.assertEqual(result.returncode, 0, msg=result.stdout + result.stderr)
            self.assertEqual(
                result.stdout.strip().splitlines(),
                [
                    "STATUS: PASS (attempts: 2/3)",
                    "MODIFIED: app.py",
                    "TESTS: passed (exit 0)",
                ],
            )
            self.assertEqual(len(mock.requests), 2)
            req2_body = mock.requests[1]["body"]
            user_content = req2_body["messages"][1]["content"]  # type: ignore[index]
            self.assertIn("EXPECTED_TAIL_MARKER", user_content)
            self.assertNotIn("NOISE_LINE_001", user_content)

    def test_file_allowlist_guardrail_blocks_unlisted_file(self) -> None:
        bad_response = json.dumps(
            {
                "edits": [
                    {"path": "app.py", "content": "VALUE = 42\n"},
                    {"path": "secret.txt", "content": "compromised\n"},
                ]
            }
        )
        with tempfile.TemporaryDirectory() as tmp, _MockOmniRouteServer([bad_response]) as mock:
            repo = Path(tmp)
            _init_git_repo(repo)
            (repo / "app.py").write_text("VALUE = 0\n", encoding="utf-8")
            (repo / "secret.txt").write_text("original\n", encoding="utf-8")
            (repo / "PLAN.md").write_text(
                "## Files\n"
                "- app.py\n\n"
                "## Test Command\n"
                "```bash\n"
                'python3 -c "import app; assert app.VALUE == 42"\n'
                "```\n\n"
                "## Instructions\n"
                "Set VALUE to 42.\n",
                encoding="utf-8",
            )

            result = _run_executor(repo, ["PLAN.md"], _make_env(mock.base_url))

            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(len(mock.requests), 1)
            lines = result.stdout.strip().splitlines()
            self.assertEqual(lines[0], "STATUS: FAIL (attempts: 1/3)")
            self.assertEqual(lines[1], "MODIFIED: none")
            self.assertEqual(lines[2], "TESTS: not run")
            self.assertTrue(lines[3].startswith("ERROR:"))
            self.assertIn("PermissionError", lines[3])
            self.assertEqual((repo / "app.py").read_text(encoding="utf-8"), "VALUE = 0\n")
            self.assertEqual((repo / "secret.txt").read_text(encoding="utf-8"), "original\n")
            log_text = (repo / ".omni-executor" / "last_run.log").read_text(encoding="utf-8")
            self.assertIn("PermissionError", log_text)
            self.assertIn("secret.txt", log_text)

    def test_non_git_directory_refuses_to_run(self) -> None:
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp, _MockOmniRouteServer([]) as mock:
            non_git = Path(tmp)
            (non_git / "PLAN.md").write_text(
                "## Files\n"
                "- app.py\n\n"
                "## Test Command\n"
                "```bash\n"
                'python3 -c "print(1)"\n'
                "```\n\n"
                "## Instructions\n"
                "Do something.\n",
                encoding="utf-8",
            )

            result = _run_executor(non_git, ["PLAN.md"], _make_env(mock.base_url))

            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(len(mock.requests), 0)
            lines = result.stdout.strip().splitlines()
            self.assertTrue(lines[0].startswith("STATUS: FAIL"))
            self.assertTrue(any(line.startswith("ERROR:") and "git" in line.lower() for line in lines))
            self.assertFalse((non_git / ".omni-executor").exists())

    def test_path_traversal_blocked_with_permission_error(self) -> None:
        traversal_response = json.dumps(
            {"edits": [{"path": "../outside.txt", "content": "escaped\n"}]}
        )
        with tempfile.TemporaryDirectory() as tmp, _MockOmniRouteServer(
            [traversal_response]
        ) as mock:
            outer = Path(tmp)
            repo = outer / "repo"
            _init_git_repo(repo)
            (repo / "app.py").write_text("VALUE = 0\n", encoding="utf-8")
            (repo / "PLAN.md").write_text(
                "## Files\n"
                "- app.py\n\n"
                "## Test Command\n"
                "```bash\n"
                'python3 -c "import app; assert app.VALUE == 42"\n'
                "```\n\n"
                "## Instructions\n"
                "Set VALUE to 42.\n",
                encoding="utf-8",
            )

            result = _run_executor(repo, ["PLAN.md"], _make_env(mock.base_url))

            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(len(mock.requests), 1)
            self.assertFalse((outer / "outside.txt").exists())
            lines = result.stdout.strip().splitlines()
            self.assertEqual(lines[0], "STATUS: FAIL (attempts: 1/3)")
            self.assertIn("PermissionError", lines[3])
            log_text = (repo / ".omni-executor" / "last_run.log").read_text(encoding="utf-8")
            self.assertIn("PermissionError", log_text)

    def test_retry_exhaustion_fails_after_3_attempts(self) -> None:
        bad_edits = [
            json.dumps({"edits": [{"path": "app.py", "content": f"VALUE = {i}\n"}]})
            for i in (1, 2, 3)
        ]
        with tempfile.TemporaryDirectory() as tmp, _MockOmniRouteServer(bad_edits) as mock:
            repo = Path(tmp)
            _init_git_repo(repo)
            (repo / "app.py").write_text("VALUE = 0\n", encoding="utf-8")
            (repo / "PLAN.md").write_text(
                "## Files\n"
                "- app.py\n\n"
                "## Test Command\n"
                "```bash\n"
                'python3 -c "import app; assert app.VALUE == 42, \'EXHAUSTED_MARKER\'"\n'
                "```\n\n"
                "## Instructions\n"
                "Set VALUE to 42.\n",
                encoding="utf-8",
            )

            result = _run_executor(repo, ["PLAN.md"], _make_env(mock.base_url))

            self.assertEqual(result.returncode, 1)
            self.assertEqual(len(mock.requests), 3)
            lines = result.stdout.strip().splitlines()
            self.assertEqual(lines[0], "STATUS: FAIL (attempts: 3/3)")
            self.assertEqual(lines[1], "MODIFIED: app.py")
            self.assertTrue(lines[2].startswith("TESTS: failed"))
            self.assertTrue(lines[3].startswith("ERROR:"))
            self.assertIn("EXHAUSTED_MARKER", lines[3])

    def test_fenced_json_and_hash_comments_in_instructions(self) -> None:
        fenced_response = (
            "```json\n"
            '{"edits": [{"path": "app.py", "content": "VALUE = 42\\n"}]}\n'
            "```"
        )
        with tempfile.TemporaryDirectory() as tmp, _MockOmniRouteServer(
            [fenced_response]
        ) as mock:
            repo = Path(tmp)
            _init_git_repo(repo)
            (repo / "app.py").write_text("VALUE = 0\n", encoding="utf-8")
            (repo / "PLAN.md").write_text(
                "## Files\n"
                "- `app.py`\n\n"
                "## Test Command\n"
                "```bash\n"
                'python3 -c "import app; assert app.VALUE == 42"\n'
                "```\n\n"
                "## Instructions\n"
                "Follow this snippet:\n"
                "```markdown\n"
                "## comment inside fence must not break section parsing\n"
                "VALUE = 42\n"
                "```\n"
                "Ensure VALUE equals 42.\n",
                encoding="utf-8",
            )

            result = _run_executor(repo, ["PLAN.md"], _make_env(mock.base_url))

            self.assertEqual(result.returncode, 0, msg=result.stdout + result.stderr)
            self.assertEqual(
                result.stdout.strip().splitlines(),
                [
                    "STATUS: PASS (attempts: 1/3)",
                    "MODIFIED: app.py",
                    "TESTS: passed (exit 0)",
                ],
            )
            req_user = mock.requests[0]["body"]["messages"][1]["content"]  # type: ignore[index]
            self.assertIn("Ensure VALUE equals 42.", req_user)

    def test_repo_example_plan_dry_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, _MockOmniRouteServer([]) as mock:
            repo = Path(tmp)
            _init_git_repo(repo)
            shutil.copy2(EXAMPLE_PLAN, repo / "PLAN.md")

            result = _run_executor(repo, ["PLAN.md", "--dry-run"], _make_env(mock.base_url))

            self.assertEqual(result.returncode, 0, msg=result.stdout + result.stderr)
            self.assertEqual(
                result.stdout.strip().splitlines(),
                [
                    "STATUS: PASS (attempts: 0/3)",
                    "MODIFIED: none",
                    "TESTS: skipped (dry-run)",
                ],
            )
            self.assertEqual(len(mock.requests), 0)


if __name__ == "__main__":
    unittest.main()
