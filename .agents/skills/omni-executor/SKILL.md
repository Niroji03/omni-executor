---
name: omni-executor
description: Use when delegating well-scoped, multi-file code implementation or refactoring to OmniRoute with an automated test command to isolate Orchestrator context. Do NOT use when doing exploratory debugging, open-ended architecture, single-line edits, or tasks without an automated verification command.
---

# omni-executor

Delegate bounded coding tasks to OmniRoute out-of-process so generated code, diffs, and noisy test tracebacks stay out of the Orchestrator context window.

## When to Use / When NOT to Use

**Use when:**
- Implementing or refactoring well-scoped changes across known files.
- You have a deterministic test command that verifies success.
- You want to keep verbose edit/test/retry loops out of your main context.

**Do NOT use when:**
- Root-causing an unknown bug or exploring an unfamiliar codebase.
- Designing architecture or making ambiguous product trade-offs.
- Making a trivial one-line edit.
- No automated command can verify the result.

## 3-Step Workflow

### 1. Write `PLAN.md`

Create `PLAN.md` in the repository with exact `## Files`, `## Test Command` (fenced code block), and `## Instructions` headings:

```markdown
## Files
- src/slugify.py
- tests/test_slugify.py

## Test Command
```bash
python3 -m unittest tests/test_slugify.py
```

## Instructions
Implement `slugify(text: str) -> str` handling ASCII folding, punctuation,
repeated hyphens, and leading/trailing hyphens. Add unit tests covering each case.
```

### 2. Run the Executor

```bash
python .agents/skills/omni-executor/scripts/execute_plan.py PLAN.md
```

Validate the plan without calling OmniRoute or modifying files:

```bash
python .agents/skills/omni-executor/scripts/execute_plan.py PLAN.md --dry-run
```

### 3. Read ONLY the Short Summary

The script prints only 3–4 lines to stdout:

```text
STATUS: PASS | FAIL (attempts: N/3)
MODIFIED: <comma-separated file paths or none>
TESTS: <short pass/fail summary>
ERROR: <only when FAIL: concise tail of the error>
```

**Context-isolation rule:** When `STATUS: PASS`, trust the verdict and move on. Do **NOT** read `.omni-executor/last_run.log` or inspect generated/modified source files unless `STATUS: FAIL`.

## Environment Variables

Configure via shell environment or an untracked `.env` in the repo root:

- `OMNIROUTE_BASE_URL` — default `http://localhost:20128/v1`
- `OMNIROUTE_API_KEY` — optional (omitted when using keyless local routing)
- `OMNIROUTE_MODEL` — default `auto/coding`
