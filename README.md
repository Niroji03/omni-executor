# omni-executor

An open-source [Antigravity](https://antigravity.google/docs/skills/) Skill that delegates well-scoped multi-file implementation work to [OmniRoute](https://github.com/cheaper-inference/omniroute) **without** flooding your Orchestrator agent's context window.

## Why Not Raw OmniRoute MCP?

Wiring OmniRoute directly into your primary coding agent over raw MCP sounds convenient, but every call leaks tokens back into the Orchestrator context window:

1. **Tool schemas upfront** consume context on every turn.
2. **Full generated files, diffs, and retries** echo straight back into the Orchestrator transcript.
3. **Noisy test tracebacks** compound token cost and degrade reasoning on the high-level plan.

`omni-executor` replaces that loop with progressive disclosure (`SKILL.md`) plus a zero-dependency Python black-box script (`execute_plan.py`). The script runs the entire OmniRoute write–test–retry loop out-of-process, stores full traces in `.omni-executor/last_run.log`, and returns **only** a 3–4 line verdict to stdout:

```text
STATUS: PASS (attempts: 1/3)
MODIFIED: src/slugify.py, tests/test_slugify.py
TESTS: passed (exit 0)
```

## Architecture

```mermaid
flowchart LR
    Orch["Orchestrator Agent"] -->|"1. Writes"| Plan["PLAN.md"]
    Orch -->|"2. Runs CLI"| Exec["execute_plan.py (stdlib Python)"]
    Exec -->|"POST /v1/chat/completions"| Omni["OmniRoute (localhost:20128/v1)"]
    Omni -->|"JSON edits"| Exec
    Exec -->|"Git + Allowlist guardrails"| Repo["Repo Working Tree"]
    Exec -->|"Test Command (up to 3 attempts)"| Tests["Test Runner"]
    Tests -->|"Tail only on retry"| Exec
    Exec -->|"Full trace"| Log[".omni-executor/last_run.log"]
    Exec -->|"3. 3-4 line verdict"| Orch
```

## Installation

Copy `.agents/skills/omni-executor/` into your project root:

```bash
mkdir -p .agents/skills
cp -r path/to/omni-executor/.agents/skills/omni-executor .agents/skills/
```

Or install it globally for Antigravity:

```bash
mkdir -p ~/.gemini/antigravity/skills
cp -r path/to/omni-executor/.agents/skills/omni-executor ~/.gemini/antigravity/skills/
```

**Requirements:** Python 3.10+ (stdlib only, zero `pip` packages) and `git`.

## Configuration

Copy `.env.example` to `.env` (gitignored) or export variables directly in your shell. Shell environment variables always take precedence over `.env`.

| Variable | Default | Description |
|---|---|---|
| `OMNIROUTE_BASE_URL` | `http://localhost:20128/v1` | OpenAI-compatible OmniRoute endpoint URL |
| `OMNIROUTE_API_KEY` | *(empty)* | Optional bearer token (omitted for keyless local routing; never logged) |
| `OMNIROUTE_MODEL` | `auto/coding` | Model or OmniRoute routing alias |

Optional timeouts (in seconds): `OMNIROUTE_TIMEOUT` (default `120`) and `OMNIROUTE_TEST_TIMEOUT` (default `120`).

## Usage Example

1. Author a `PLAN.md` (see [`examples/PLAN.md`](examples/PLAN.md)):

````markdown
## Files
- src/slugify.py
- tests/test_slugify.py

## Test Command
```bash
python3 -m unittest tests/test_slugify.py -v
```

## Instructions
Implement `slugify(text: str) -> str` in `src/slugify.py` using only the Python standard library.
Add unit tests in `tests/test_slugify.py` covering lowercase ASCII folding, punctuation, repeated
hyphens, leading/trailing hyphens, and empty input.
````

2. Validate without calling OmniRoute or modifying files:

```bash
python .agents/skills/omni-executor/scripts/execute_plan.py examples/PLAN.md --dry-run
```

```text
STATUS: PASS (attempts: 0/3)
MODIFIED: none
TESTS: skipped (dry-run)
```

3. Run the executor:

```bash
python .agents/skills/omni-executor/scripts/execute_plan.py PLAN.md
```

On failure, stdout adds a single concise `ERROR:` line and full logs are written to `.omni-executor/last_run.log`:

```text
STATUS: FAIL (attempts: 3/3)
MODIFIED: src/slugify.py, tests/test_slugify.py
TESTS: failed (exit 1)
ERROR: AssertionError: 'hello--world' != 'hello-world'
```

## Safety Guardrails

- **Git repository required:** Refuses to run unguarded edits outside a git worktree (`git rev-parse --show-toplevel`) and writes nothing on refusal.
- **Strict atomic file allowlist:** Every edit returned by the model is validated before any file is written. Unlisted paths, absolute paths, `..` traversal, symlink escapes, and `.git/` writes raise `PermissionError` immediately with zero files modified.
- **Dry-run mode:** `--dry-run` validates the git root and `PLAN.md` grammar with zero network calls or writes.
- **Bounded retries with error tails:** Retries up to 2 times (3 total attempts), passing only the trailing 30 lines / 1,500 characters of test output back to OmniRoute.
- **Off-context logging & secret hygiene:** Full prompts/responses/test logs go to `.omni-executor/last_run.log` (gitignored); `OMNIROUTE_API_KEY` is never printed or logged.
- **Zero external dependencies:** Python standard library only.

## Running Tests

The unit test suite runs completely offline using an in-process mock HTTP server:

```bash
python3 -m unittest discover -s tests -v
```

## License

MIT — see [LICENSE](LICENSE).
