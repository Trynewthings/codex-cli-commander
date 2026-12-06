# codex-cli-commander

A cross-agent **Agent Skill** (`codex-commander`) that lets any coding agent act as the **Commander** (planner, monitor, verifier, and decision-maker) while orchestrating **OpenAI Codex CLI** (`codex exec` / `codex exec resume`) as an autonomous **Worker** until acceptance criteria are verified.

## Repository Structure

```text
.
├── README.md
└── skills/
    └── codex-commander/
        ├── SKILL.md
        └── scripts/
            └── codex_commander.py
```

## Quick Install (Multi-Agent)

### Option 1: Install via `npx skills`

```bash
# Project-level install
npx skills add Trynewthings/codex-cli-commander --skill codex-commander

# Global install
npx skills add -g Trynewthings/codex-cli-commander --skill codex-commander
```

### Option 2: Manual Clone + Symlink

Clone the repo and link `skills/codex-commander` into your agent skill directories:

```bash
git clone https://github.com/Trynewthings/codex-cli-commander.git ~/.codex-cli-commander

# Codex CLI / Gemini CLI / Cursor / GitHub Copilot
mkdir -p ~/.agents/skills
ln -s ~/.codex-cli-commander/skills/codex-commander ~/.agents/skills/codex-commander

# Claude Code
mkdir -p ~/.claude/skills
ln -s ~/.codex-cli-commander/skills/codex-commander ~/.claude/skills/codex-commander
```

Update anytime with `git -C ~/.codex-cli-commander pull`.

## Helper Script Usage

`skills/codex-commander/scripts/codex_commander.py` uses Python 3 standard library only (no dependencies):

- `preflight`: Verify `codex` CLI installation and supported `exec` flags.
- `start`: Launch Turn 1 in `--json` mode, capture `thread_id`, and save logs under `--state-dir`.
- `status`: Parse JSONL events safely (ignoring partial streaming lines), track command/file counts, and detect stalls (`stalled_hint`).
- `resume`: Continue the same `thread_id` with a surgical follow-up directive (automatically placing global flags before `resume`).
- `stop`: Gracefully terminate a stuck or runaway turn (`SIGTERM` -> `SIGKILL`).

## Prerequisites

- OpenAI Codex CLI (`codex`) installed and authenticated in `PATH`
- Python 3.9+ (optional; `SKILL.md` also includes a direct CLI fallback)
