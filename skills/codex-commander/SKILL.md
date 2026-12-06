---
name: codex-commander
description: Orchestrate OpenAI Codex CLI as an autonomous worker while acting as the commander agent. Use whenever the user asks to delegate coding, debugging, refactoring, testing, or multi-step repo tasks to Codex CLI, run codex exec in a loop, monitor Codex progress, or continuously review and steer Codex until acceptance criteria are met. 当用户要求调用 codex cli 执行任务、监控 codex 输出、多轮指挥 codex 直至任务完成，或将自身作为指挥官编排 codex 时触发。
---
# Codex Commander

Act as the **Commander** (planner, monitor, verifier, and decision-maker) while delegating actual repository edits and command execution to **Codex CLI** (`codex exec` and `codex exec resume`) as the **Worker**.

## When to Use

- The user explicitly asks to invoke, drive, or orchestrate `codex` / Codex CLI to complete a task.
- A coding, refactoring, debugging, migration, or test-fixing task benefits from delegating execution to Codex CLI while another agent supervises, inspects diffs, runs independent checks, and iterates until done.
- A task requires multi-turn steering of a persistent Codex session rather than a single fire-and-forget prompt.

## Core Commander Principles

- **Separate command from execution**: You own the goal, acceptance criteria, safety boundaries, verification, and stop conditions. Codex owns reading code, making edits, and running local build/test commands inside its sandbox.
- **Verify, do not trust**: Never accept Codex's final message as proof of completion. After every turn, independently check `git status`, `git diff`, test outputs, or target files against your acceptance criteria.
- **Keep one persistent session per task**: Capture `thread_id` from the `thread.started` JSONL event on Turn 1 and continue with `codex exec ... resume <THREAD_ID>` so Codex retains full context across turns without re-scanning the repository.
- **Start with least privilege**: Default to `--sandbox workspace-write` for code changes and `--sandbox read-only` for audits or investigations. Escalate to `--sandbox danger-full-access` only if the user explicitly approves it.
- **Avoid deprecated flags**: Do not use `--full-auto` (removed in newer Codex CLI versions). Use explicit `--sandbox` settings instead.

## Workflow

### Step 1: Preflight and Mission Framing

1. Run the bundled helper script to verify `codex` is installed and inspect supported flags:

```bash
python3 scripts/codex_commander.py preflight
```

If `codex` is missing or not authenticated, stop and report the exact prerequisite to the user instead of guessing.

2. Before launching Turn 1, define 2 to 5 concrete, verifiable **acceptance criteria** (for example: specific files modified, unit tests passing, linter clean, no unintended diff).

3. Choose a dedicated state directory for this mission (for example `/tmp/codex-cmd-<short-task-name>`).

#### Select a worker model and reasoning effort

When asked which models or effort levels are available, run `codex debug models` in the worker's CLI environment. For each entry in `models` with `visibility` equal to `list`, report its `slug` and the `effort` values in `supported_reasoning_levels`. On CLI versions without that command, open the interactive Codex model picker with `/model`.

Honor the user's model and effort independently. On either helper command (`start` or `resume`), append the corresponding options shown below, substituting a model slug and an effort supported by that model:

```bash
--model "$MODEL" --extra-arg=-c --extra-arg="model_reasoning_effort=$EFFORT"
```

For a new session, omit either override to use the CLI default for that setting. On resume, omitted options inherit the session's saved values. Supplying any `--extra-arg` on resume replaces the saved extra argument list, so include any other overrides that should carry forward.

### Step 2: Launch Turn 1 (Start)

Craft a focused, self-contained initial directive for Codex that specifies:

- Objective and scope (what to change and what NOT to touch).
- Concrete acceptance criteria and verification commands Codex should run before finishing.
- Expected final report format (changed files, commands run, test results, remaining blockers).

Launch Turn 1 with `scripts/codex_commander.py start` (use `--prompt-file` for multi-line prompts to avoid shell escaping issues):

```bash
python3 scripts/codex_commander.py start \
  --state-dir /tmp/codex-cmd-task \
  --workdir /path/to/repo \
  --sandbox workspace-write \
  --prompt-file /tmp/codex-cmd-task/prompt_1.md \
  --wait --timeout 240
```

Add `--skip-git-repo-check` if `--workdir` is not a Git repository. Omit `--wait` if you want to launch asynchronously and poll progress yourself.

### Step 3: Monitor Execution

When running asynchronously, or when `--wait` returns while Codex is still running (`"state": "running"`), poll status every 15 to 30 seconds:

```bash
python3 scripts/codex_commander.py status --state-dir /tmp/codex-cmd-task --tail 15
```

Watch these signals in the JSON output:

- `state`: `running`, `completed`, `failed`, `stopped`, or `exited_unknown`.
- `thread_id`: Session UUID captured from `thread.started`. Required for subsequent `resume` turns.
- `idle_sec` and `stalled_hint`: If `stalled_hint` is `true` (default > 120s with no new JSONL event or stderr output), inspect `stderr_tail` and `recent_events`.
- `counts.reconnects` vs `counts.errors`: Transient `"Reconnecting... X/Y"` messages are non-fatal; wait for recovery before intervening.
- **Abort runaway or stuck turns**: If Codex loops on the same failing command, modifies out-of-scope files, or remains stalled past 3 to 5 minutes, terminate the turn cleanly:

```bash
python3 scripts/codex_commander.py stop --state-dir /tmp/codex-cmd-task
```

Then inspect the workspace state before deciding whether to resume with tighter constraints or ask the user.

### Step 4: Independent Verification

When a turn finishes (`completed` or `failed`), inspect the real workspace state before issuing the next command:

1. Read `last_message` and `recent_events` from the `status` output.
2. Check actual repository changes (for example `git -C /path/to/repo status -s` and `git -C /path/to/repo diff --stat`). Watch out for an "empty-diff green build" where Codex claims success without modifying any files.
3. Run the verification command yourself (tests, typecheck, build, or targeted file checks) to confirm results independently.

### Step 5: Decide, Steer, and Loop

Evaluate the verified state against your acceptance criteria:

- **All criteria pass**: End the loop and report a concise summary to the user (what changed, verification results, and `thread_id` in case the user wants to inspect or continue the session).
- **Criteria not yet met**: Write a sharp follow-up directive and send it to the same Codex session via `resume`:

```bash
python3 scripts/codex_commander.py resume \
  --state-dir /tmp/codex-cmd-task \
  --prompt-file /tmp/codex-cmd-task/prompt_2.md \
  --wait --timeout 240
```

Make every follow-up directive surgical:

- State exactly what passed and what failed (quote concrete error lines, failing test names, or missing edge cases).
- Point to specific file paths or diffs that need correction.
- Restate the exact remaining acceptance criteria and forbid unrelated refactors.

### Step 6: Convergence and Stop Guardrails

Prevent infinite loops by enforcing strict commander limits:

- **Max turns**: Cap autonomous steering at 6 turns per task unless the user explicitly asks for more.
- **No-progress detector**: If two consecutive turns fail with the same root error or produce zero relevant diff, stop looping. Diagnose the blocker (missing dependency, sandbox network block, ambiguous requirement) and report to the user with concrete options.
- **Destructive or external actions**: If Codex reports it needs network access, credential access, database migrations, or destructive git operations outside the sandbox, stop and get user confirmation before widening permissions.

## Direct CLI Fallback (Without Helper Script)

If Python is unavailable, run Codex CLI directly with the same Commander loop:

1. Start Turn 1 and capture `thread_id`:

```bash
codex exec -C /path/to/repo --sandbox workspace-write --json -o /tmp/last.txt - < /tmp/prompt_1.md | tee /tmp/turn1.jsonl
```

2. Extract `thread_id` from the first `thread.started` JSONL line.

3. Resume the same session (note: global flags like `-C`, `--sandbox`, and `--json` MUST come BEFORE `resume`):

```bash
codex exec -C /path/to/repo --sandbox workspace-write --json -o /tmp/last.txt resume <THREAD_ID> - < /tmp/prompt_2.md | tee /tmp/turn2.jsonl
```

## Gotchas

- **Flag ordering on `resume`**: Passing `-C` or `--sandbox` after `resume` fails in Codex CLI. Always place `-C`, `--sandbox`, `--json`, and `-o` before the `resume` subcommand (the bundled script handles this automatically).
- **Default sandbox is `read-only`**: `codex exec` without `--sandbox workspace-write` can inspect files but cannot save edits.
- **Non-Git directories**: `codex exec` refuses to run outside a Git repo unless `--skip-git-repo-check` is passed.
- **Partial JSONL lines while streaming**: Large command outputs can flush mid-line. Always parse complete lines only (handled by `scripts/codex_commander.py`).
- **Context bloat**: Never paste raw `events.jsonl` logs into your own reasoning or into follow-up prompts. Use `status` summaries and targeted error excerpts.
