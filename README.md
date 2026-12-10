# gemini-agy-mcp

An MCP server that lets Claude (or any MCP client) consult Gemini through the
Antigravity CLI (`agy`), for:

- Google's current officially recommended approach for Android, AOSP, Jetpack/Compose,
  Gradle/AGP, Firebase, GCP, Flutter, Play and other Google-maintained tech, with doc links
- independent, unbiased reviews of code, diffs, plans and documents
- design critiques: Gemini sketches its own approach first, then compares

- delegated coding: Gemini implements a task and runs the build/tests itself, so Claude
  spends far fewer tokens

The consulting tools run agy in read-only `plan` mode: Gemini can read files (including
images and PDFs) and search the web, but cannot modify anything or run commands (so pass
diffs inline). The `gemini_code` tools run agy in `accept-edits` mode (see below).

## Tools

| Tool | Purpose |
|---|---|
| `google_recommended_approach` | Official Google guidance, versions, deprecations, source URLs |
| `review` | Independent review of code / diff / plan / doc |
| `design_critique` | Unbiased second opinion on a design proposal |
| `ask_gemini` | General question |
| `analyze_media` | Gemini looks at screenshots, diagrams, photos and PDFs |
| `structured_query` | Answer as JSON validated against a JSON Schema you supply |
| `follow_up` | Continue a previous Gemini conversation by `conversation_id` (can add files/context) |
| `agy_info` | List agy's models, agents, plugins or MCP servers |
| `gemini_code` | Gemini writes code (and runs builds/tests) in an isolated worktree; iterate with `run_id` |
| `gemini_code_apply` | Apply a run's changes to the original working tree (unstaged) and remove the worktree |
| `gemini_code_discard` | Drop a run and its worktree |
| `gemini_code_runs` | List runs not yet applied or discarded |

### How `gemini_code` works

1. It takes a snapshot of the working tree (tracked changes plus untracked, non-ignored files)
   without touching the index, and creates a detached git worktree from it under
   `~/.cache/gemini-agy-mcp/runs/<run_id>/wt`.
2. Gemini works there in agy `accept-edits` mode. With `allow_commands` (the default) it can run
   **any shell command with your user's permissions** (agy's `--sandbox` does not stop writes
   outside the workspace). Pass `allow_commands=false` to deny commands entirely.
3. The tool returns Gemini's report, the changed files, a diffstat and the diff (always
   cumulative since the run started; it is also saved as `changes.patch`).
4. Call `gemini_code` again with `run_id` to continue the same conversation in the same
   worktree, then `gemini_code_apply` (plain `git apply`, with a `--3way` fallback) or
   `gemini_code_discard`.

Ignored files (e.g. `node_modules`, `local.properties`) are not in the worktree: list the ones
the build needs in `link_paths` to symlink them in. Use `isolation="in_place"` when the build
depends on the surrounding checkout (e.g. an AOSP tree); the diff is still reported.

The Gemini tools accept `workspace` (directory Gemini runs in; defaults to the current
project), `files` (paths to read; files outside the workspace are exposed with `--add-dir`),
`model`, and `effort` (`low` / `medium` / `high`, which selects the Gemini variant).

Prompts are sent to agy over stdin (stream-json), so large diffs are fine. If Gemini
returns an empty answer, the server asks once more in the same conversation.

## Claude Code subagents

`agents/` holds Claude Code subagents that wrap these tools. Each one gathers the context
(diff, build files, design docs), calls Gemini, checks Gemini's claims against the code,
and returns a short verdict. The slow calls and long answers stay out of the main session,
and the subagents can run in the background.

| Agent | Use it for |
|---|---|
| `gemini-reviewer` | Independent review of a diff / branch / files, with each finding checked |
| `gemini-google-guide` | Current Google-recommended approach, fitted to the project's versions |
| `gemini-design-critic` | Second opinion on a design or plan (Gemini designs its own first) |
| `gemini-media-analyst` | Screenshots, mockups, diagrams, large PDFs |
| `gemini-researcher` | Sourced web research on non-Google tech, errors, CVEs, library APIs |
| `gemini-coder` | Delegated implementation: Gemini codes and tests, the agent checks the result, iterates, then applies it |

Install for all projects (or copy into a project's `.claude/agents/` instead):

```sh
mkdir -p ~/.claude/agents && cp agents/gemini-*.md ~/.claude/agents/
```

Claude delegates to them on its own based on their descriptions, or you can ask, e.g.
"have gemini-reviewer check my changes". They run on Sonnet: change `model:` in the
frontmatter to adjust that.

## Requirements

- `agy` (Antigravity CLI), logged in
- [`uv`](https://docs.astral.sh/uv/) (dependencies are declared inline in `server.py`)

## Install (Claude Code)

```sh
claude mcp add gemini --scope user -- uv run --script /path/to/gemini-agy-mcp/server.py
```

Calls take 30 seconds to several minutes, so raise Claude Code's MCP tool timeout,
e.g. in `~/.claude/settings.json`:

```json
{ "env": { "MCP_TOOL_TIMEOUT": "660000" } }
```

## Configuration (environment variables)

| Variable | Default |
|---|---|
| `GEMINI_MODEL` | first `-high` model listed by `agy models` |
| `AGY_TIMEOUT` | `600` (seconds) |
| `AGY_CODE_TIMEOUT` | `AGY_TIMEOUT` (seconds per `gemini_code` call; keep below `MCP_TOOL_TIMEOUT`) |
| `GEMINI_CODE_DIR` | `~/.cache/gemini-agy-mcp/runs` |
| `GEMINI_CODE_MAX_DIFF` | `40000` (chars of diff returned inline; larger diffs are only in `changes.patch`) |
| `AGY_BIN` | `agy` on `PATH`, else `~/.local/bin/agy` |

## Caveat

Gemini's answers, including version numbers, can be wrong or inconsistent between
runs. Check the cited source before acting on them.
