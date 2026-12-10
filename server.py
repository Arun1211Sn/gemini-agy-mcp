# /// script
# requires-python = ">=3.10"
# dependencies = ["mcp>=1.2,<2"]
# ///
"""MCP server that lets Claude consult Gemini through the Antigravity CLI (`agy`).

The consulting tools run agy in read-only `plan` mode: Gemini can read files in the
given workspace and search the web, but cannot edit anything or run commands.
The `gemini_code` tools run agy in `accept-edits` mode so Gemini can write code, by
default in a throwaway git worktree whose changes are applied back only on request.
"""

import asyncio
import json
import os
import shutil
import secrets
import signal
import tempfile
import time

from mcp.server.fastmcp import FastMCP

AGY = os.environ.get("AGY_BIN") or shutil.which("agy") or os.path.expanduser("~/.local/bin/agy")
MODEL_OVERRIDE = os.environ.get("GEMINI_MODEL")  # unset: pick from `agy models`
TIMEOUT_S = int(os.environ.get("AGY_TIMEOUT", "600"))
CODE_TIMEOUT_S = int(os.environ.get("AGY_CODE_TIMEOUT", str(TIMEOUT_S)))
CODE_DIR = os.path.expanduser(os.environ.get("GEMINI_CODE_DIR", "~/.cache/gemini-agy-mcp/runs"))
MAX_DIFF_CHARS = int(os.environ.get("GEMINI_CODE_MAX_DIFF", "40000"))
EFFORTS = ("low", "medium", "high", "xhigh")
_default_model: str | None = None

mcp = FastMCP("gemini")

# Appended to every prompt. In plan mode shell commands are auto-denied and Gemini may write a
# plan.md instead of answering; when that happens agy reports SUCCESS with an empty response.
TOOLING_NOTE = (
    "Operating notes: you are running headless in read-only mode. Shell/terminal commands are "
    "NOT available and will be denied, so do not try them. To read files (including images and "
    "PDFs) use your file-viewing tools (view_file, list_dir, grep_search, find_by_name); for the "
    "web use search_web / read_url_content. Do not write a plan or any file: put your complete "
    "answer directly in your reply as plain text/markdown."
)

DOCS_PREAMBLE = (
    "You are a Google/Android platform expert. Answer using Google's CURRENT official "
    "guidance. Search and cite primary sources (developer.android.com, source.android.com, "
    "cloud.google.com, firebase.google.com, developers.google.com, Google GitHub repos, "
    "AndroidX release notes). For each recommendation give: the recommended approach, the "
    "current stable version where relevant, deprecated/discouraged alternatives, and the "
    "source URL. If the docs are ambiguous or you could not verify something, say so "
    "explicitly instead of guessing."
)

REVIEW_PREAMBLE = (
    "You are an independent senior reviewer giving a second opinion. Another AI assistant "
    "produced the work below; do not assume it is correct and do not defer to it. Judge it "
    "on its merits. Report concrete problems first (correctness, security, performance, "
    "maintainability, deviations from official Google/Android best practice), each with "
    "severity (high/medium/low), location, and a suggested fix. Then list what is good. "
    "Then list alternatives worth considering. Be direct; if something is fine, say so briefly."
)

DESIGN_PREAMBLE = (
    "You are an independent architect giving an unbiased critique of a design proposal "
    "written by another AI assistant. Do not anchor on the proposal. First, briefly sketch "
    "how YOU would approach the problem from scratch. Then compare: where the proposal is "
    "weaker, stronger, or riskier than your approach; hidden assumptions; failure modes; "
    "and what Google officially recommends for this kind of problem (cite sources). End "
    "with a clear verdict and the top 3 changes you would make."
)

MEDIA_PREAMBLE = (
    "You are analysing local media files (screenshots, diagrams, photos, PDFs). Open every "
    "listed file with your view_file tool before answering. Describe only what you actually "
    "see; if a file cannot be opened or is unreadable, say so instead of guessing."
)

CODE_PREAMBLE = (
    "You are a senior software engineer implementing a task handed to you by another AI "
    "assistant. Work directly in the files of the current workspace. Rules: follow the existing "
    "code style and conventions; make the smallest change that fully does the task; do not touch "
    "unrelated files; do not reformat code you are not changing; add or update tests when the "
    "project has them. Do NOT run git commit, git push, git checkout/switch/reset/stash or create "
    "branches: leave your changes uncommitted in the working tree."
)

CODE_REPORT_NOTE = (
    "When done, reply with a SHORT report (no code, the caller sees the diff separately): "
    "1) what you changed and why, one line per file; 2) commands you ran (build/tests) and their "
    "actual result, quoting the key output lines; 3) anything you could not finish, assumptions "
    "you made, and risks. Never claim a test passed unless you ran it and saw it pass."
)

CODE_TOOLING_COMMANDS = (
    "Operating notes: you are running headless. You can view and edit files, and you can run "
    "shell commands (build, tests, linters) in the workspace. Do not run interactive or "
    "long-lived commands (servers, watch modes, editors); add flags so commands exit on their own."
)

CODE_TOOLING_NO_COMMANDS = (
    "Operating notes: you are running headless. You can view and edit files, but shell commands "
    "are disabled and will be denied, so do not try them; you cannot run tests. Use your file "
    "tools (view_file, list_dir, grep_search, find_by_name, edit tools) only."
)

EMPTY_RETRY_MSG = (
    "Your previous reply reached the caller EMPTY (shell commands are unavailable in this mode "
    "and plan files are not delivered). Write your complete answer directly in this reply as "
    "plain text/markdown, using only file-viewing and web tools if you need more information."
)


class AgyError(Exception):
    pass


async def _discover_default_model() -> str:
    """GEMINI_MODEL, else the first `-high` model `agy models` lists (model ids change often)."""
    global _default_model
    if MODEL_OVERRIDE:
        return MODEL_OVERRIDE
    if _default_model:
        return _default_model
    proc = await asyncio.create_subprocess_exec(
        AGY, "models", stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT, start_new_session=True)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=60)
    except asyncio.TimeoutError:
        os.killpg(proc.pid, signal.SIGKILL)
        await proc.wait()
        raise AgyError("`agy models` timed out; set GEMINI_MODEL")
    ids = [ln.split("\t", 1)[0].strip() for ln in out.decode(errors="replace").splitlines()
           if "\t" in ln and ln.split("\t", 1)[0].strip()]
    if not ids:
        raise AgyError("could not list agy models; set GEMINI_MODEL. agy said:\n"
                       + out.decode(errors="replace")[-800:])
    _default_model = next((i for i in ids if i.endswith("-high")), ids[0])
    return _default_model


async def _pick_model(model: str | None, effort: str | None) -> str:
    # agy encodes Gemini effort in the model id (gemini-4-hydrogen-low|medium|high|xhigh); its
    # --effort flag rejects levels the chosen model doesn't have, so we use the model suffix.
    if effort is not None and effort not in EFFORTS:
        raise AgyError(f"effort must be one of {', '.join(EFFORTS)} (got {effort!r})")
    base = model or await _discover_default_model()
    if effort and base.rsplit("-", 1)[-1] in EFFORTS:
        return base.rsplit("-", 1)[0] + "-" + effort
    return base


def _resolve_workspace(workspace: str | None) -> str:
    # Claude Code starts stdio MCP servers in the project directory, so that's the default.
    cwd = os.path.abspath(os.path.expanduser(workspace)) if workspace else os.getcwd()
    if not os.path.isdir(cwd):
        raise AgyError(f"workspace directory does not exist: {cwd}")
    return cwd


def _resolve_files(files: list[str] | None, cwd: str) -> tuple[list[str], list[str]]:
    """Absolute paths for `files`, plus extra dirs to expose for files outside the workspace."""
    paths, extra_dirs = [], []
    for f in files or []:
        p = os.path.abspath(os.path.join(cwd, os.path.expanduser(f)))
        if not os.path.exists(p):
            raise AgyError(f"file not found: {p}")
        paths.append(p)
        if os.path.commonpath([p, cwd]) != cwd:
            d = p if os.path.isdir(p) else os.path.dirname(p)
            if d not in extra_dirs:
                extra_dirs.append(d)
    return paths, extra_dirs


def _parse_result(stdout: str) -> dict | None:
    # stream-json: one JSON object per line; the last `result` event carries the answer.
    for line in reversed(stdout.splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if obj.get("event") == "result" and isinstance(obj.get("result"), dict):
            return obj["result"]
    return None


async def _agy_once(prompt: str, cwd: str, model: str, conversation_id: str | None,
                    json_schema: str | None, extra_dirs: list[str], mode: str = "plan",
                    settings: dict | None = None, timeout_s: int = TIMEOUT_S) -> dict:
    args = [AGY, "--input-format", "stream-json", "--output-format", "stream-json",
            "--mode", mode, "--model", model, "--print-timeout", f"{timeout_s}s"]
    if settings:
        args += ["--settings", json.dumps(settings)]
    if conversation_id:
        args += ["--conversation", conversation_id]
    if json_schema:
        args += ["--json-schema", json_schema]
    for d in extra_dirs:
        args += ["--add-dir", d]

    # The prompt goes through stdin, so large diffs don't hit the OS argument-size limit.
    stdin = (json.dumps({"event": "user", "message": {"content": prompt}}) + "\n").encode()
    proc = await asyncio.create_subprocess_exec(
        *args, cwd=cwd, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE, start_new_session=True)
    try:
        out, err = await asyncio.wait_for(proc.communicate(stdin), timeout=timeout_s + 30)
    except (asyncio.TimeoutError, asyncio.CancelledError) as e:
        try:
            os.killpg(proc.pid, signal.SIGKILL)  # agy and anything it spawned
        except ProcessLookupError:
            pass
        await proc.wait()
        if isinstance(e, asyncio.CancelledError):
            raise
        raise AgyError(f"agy timed out after {timeout_s}s")

    result = _parse_result(out.decode(errors="replace"))
    if result is None:
        tail = (out.decode(errors="replace")[-1500:] + "\n" + err.decode(errors="replace")[-1500:])
        raise AgyError(f"unexpected agy output (exit {proc.returncode}):\n{tail.strip()}")
    if result.get("status") != "SUCCESS":
        raise AgyError(f"Gemini call failed: {result.get('error') or json.dumps(result)[:2000]}")
    return result


async def _call(prompt: str, workspace: str | None, model: str | None, effort: str | None,
                conversation_id: str | None = None, files: list[str] | None = None,
                json_schema: str | None = None) -> dict:
    """Run agy; retries once in the same conversation if Gemini returns an empty answer."""
    cwd = _resolve_workspace(workspace)
    paths, extra_dirs = _resolve_files(files, cwd)
    if paths:
        prompt += "\n\nRead these files before answering:\n" + "\n".join(f"- {p}" for p in paths)
    prompt += "\n\n" + TOOLING_NOTE
    if json_schema:
        # Without this, a schema field like "tools" gets filled with agy's own tool calls.
        prompt += ("\n\nYour final answer must be JSON matching this schema. The schema describes "
                   "the ANSWER to the question above (its subject matter), never your own tool "
                   "calls or process:\n" + json_schema)
    model_id = await _pick_model(model, effort)

    result = await _agy_once(prompt, cwd, model_id, conversation_id, json_schema, extra_dirs)
    if not _has_answer(result, json_schema) and result.get("conversation_id"):
        result = await _agy_once(EMPTY_RETRY_MSG, cwd, model_id, result["conversation_id"],
                                 json_schema, extra_dirs)
    if not _has_answer(result, json_schema):
        denied = ", ".join(a.get("display_name") or a.get("action", "?")
                           for a in result.get("denied_actions") or [])
        raise AgyError("Gemini returned an empty answer"
                       + (f" (it tried blocked actions: {denied})" if denied else "")
                       + f". conversation_id: {result.get('conversation_id')}")
    return result


def _has_answer(result: dict, json_schema: str | None) -> bool:
    if json_schema:
        return result.get("structured_output") is not None
    return bool((result.get("response") or "").strip())


def _footer(result: dict) -> str:
    return (f"\n\n---\n[gemini conversation_id: {result.get('conversation_id')} — pass it to "
            f"follow_up to continue this thread]")


async def _text_tool(prompt: str, workspace, model, effort, conversation_id=None, files=None) -> str:
    try:
        result = await _call(prompt, workspace, model, effort, conversation_id, files)
    except AgyError as e:
        return f"Error: {e}"
    return result["response"].strip() + _footer(result)


def _join(*parts: str | None) -> str:
    return "\n\n".join(p for p in parts if p)


@mcp.tool()
async def ask_gemini(question: str, context: str | None = None, files: list[str] | None = None,
                     workspace: str | None = None, model: str | None = None,
                     effort: str | None = None) -> str:
    """Ask Gemini a general question. Gemini can read files and search the web, but cannot modify
    anything or run commands. `files` are paths (relative to `workspace`, which defaults to the
    current project) Gemini should read. `effort`: low|medium|high (default high).
    Calls take 30s–5min."""
    return await _text_tool(_join(question, context and f"Additional context:\n{context}"),
                            workspace, model, effort, files=files)


@mcp.tool()
async def google_recommended_approach(topic: str, context: str | None = None,
                                      files: list[str] | None = None, workspace: str | None = None,
                                      model: str | None = None, effort: str | None = None) -> str:
    """Get Google's current officially recommended way to do something for Google-maintained tech
    (Android, AOSP, Jetpack/AndroidX, Compose, Gradle/AGP, Kotlin on Android, Firebase, GCP,
    Google APIs, Play policies, Flutter, etc.), with documentation links and version numbers.
    Use when unsure if knowledge is outdated or when choosing between Google-maintained options."""
    return await _text_tool(
        _join(DOCS_PREAMBLE, f"Topic / question:\n{topic}",
              context and f"Additional context:\n{context}"),
        workspace, model, effort, files=files)


@mcp.tool()
async def review(subject: str, content: str | None = None, files: list[str] | None = None,
                 focus: str | None = None, workspace: str | None = None,
                 model: str | None = None, effort: str | None = None) -> str:
    """Independent, unbiased review by Gemini of code, a diff, a plan, or a document.
    Pass the material inline as `content` (e.g. the output of `git diff`; Gemini cannot run git
    or any other command) and/or as `files` (relative to `workspace`). `focus` narrows the review."""
    body = f"What to review: {subject}"
    if focus:
        body += f"\nFocus on: {focus}"
    if content:
        body += f"\n\n<material>\n{content}\n</material>"
    return await _text_tool(_join(REVIEW_PREAMBLE, body), workspace, model, effort, files=files)


@mcp.tool()
async def design_critique(problem: str, proposal: str, constraints: str | None = None,
                          files: list[str] | None = None, workspace: str | None = None,
                          model: str | None = None, effort: str | None = None) -> str:
    """Unbiased second opinion on a design/architecture proposal. Gemini first sketches its own
    approach independently, then compares it with `proposal` and gives a verdict."""
    body = f"Problem:\n{problem}\n\nProposal under review:\n{proposal}"
    if constraints:
        body += f"\n\nConstraints:\n{constraints}"
    return await _text_tool(_join(DESIGN_PREAMBLE, body), workspace, model, effort, files=files)


@mcp.tool()
async def analyze_media(prompt: str, media_files: list[str], workspace: str | None = None,
                        model: str | None = None, effort: str | None = None) -> str:
    """Have Gemini look at images (screenshots, UI mockups, diagrams, photos) and PDFs and answer
    `prompt` about them, e.g. "what's wrong with this layout?" or "summarise section 3 of this
    spec". `media_files` are paths (absolute, or relative to `workspace`)."""
    if not media_files:
        return "Error: media_files is empty"
    return await _text_tool(_join(MEDIA_PREAMBLE, prompt), workspace, model, effort,
                            files=media_files)


@mcp.tool()
async def structured_query(prompt: str, json_schema: dict | str, context: str | None = None,
                           files: list[str] | None = None, workspace: str | None = None,
                           model: str | None = None, effort: str | None = None) -> str:
    """Ask Gemini something and get back JSON that is validated against `json_schema` (a JSON
    Schema object, or a JSON string of one). Use when you need machine-readable output, e.g. a
    list of findings with severity/location, version tables, or yes/no verdicts with reasons.
    Returns {"data": <the JSON>, "conversation_id": "..."}."""
    if isinstance(json_schema, str):
        try:
            json_schema = json.loads(json_schema)
        except json.JSONDecodeError as e:
            return f"Error: json_schema is not valid JSON: {e}"
    try:
        result = await _call(_join(prompt, context and f"Additional context:\n{context}"),
                             workspace, model, effort, files=files,
                             json_schema=json.dumps(json_schema))
    except AgyError as e:
        return f"Error: {e}"
    return json.dumps({"data": result["structured_output"],
                       "conversation_id": result.get("conversation_id")}, indent=2)


@mcp.tool()
async def follow_up(conversation_id: str, message: str, context: str | None = None,
                    files: list[str] | None = None, workspace: str | None = None,
                    model: str | None = None, effort: str | None = None) -> str:
    """Continue an earlier Gemini conversation (use the conversation_id printed at the end of a
    previous answer), e.g. to push back on a point, ask for sources, or share more `files`."""
    return await _text_tool(_join(message, context and f"Additional context:\n{context}"),
                            workspace, model, effort, conversation_id, files)


# ---------------------------------------------------------------------------------------------
# Coding: Gemini edits files (agy accept-edits mode). By default it works in a detached git
# worktree made from a snapshot of the caller's working tree (tracked changes + untracked,
# non-ignored files), so the caller's checkout is untouched until gemini_code_apply.
# ---------------------------------------------------------------------------------------------

_GIT_ID_ENV = {"GIT_AUTHOR_NAME": "gemini-agy-mcp", "GIT_AUTHOR_EMAIL": "gemini-agy-mcp@localhost",
               "GIT_COMMITTER_NAME": "gemini-agy-mcp",
               "GIT_COMMITTER_EMAIL": "gemini-agy-mcp@localhost"}


async def _run(args: list[str], cwd: str, env: dict | None = None, check: bool = True,
               timeout: int = 600) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        *args, cwd=cwd, env={**os.environ, **(env or {})}, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, start_new_session=True)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        await proc.wait()
        raise
    o, e = out.decode(errors="replace"), err.decode(errors="replace")
    if check and proc.returncode:
        raise AgyError(f"`{' '.join(args[:4])}` failed (exit {proc.returncode}): {e.strip()[-1500:]}")
    return proc.returncode, o, e


async def _git(cwd: str, *args: str, env: dict | None = None, check: bool = True) -> str:
    return (await _run(["git", *args], cwd, env=env, check=check))[1]


async def _repo_root(path: str) -> str | None:
    rc, out, _ = await _run(["git", "rev-parse", "--show-toplevel"], path, check=False)
    return out.strip() if rc == 0 else None


async def _snapshot_tree(repo: str, exclude: list[str] | None = None) -> str:
    """Tree id of the working tree (tracked + untracked, non-ignored), without touching the
    real index. Starts from a copy of the index so `add -A` is fast on large repos."""
    idx = os.path.join(repo, (await _git(repo, "rev-parse", "--git-path", "index")).strip())
    fd, tmp = tempfile.mkstemp(prefix="gemini-idx-")
    os.close(fd)
    try:
        if os.path.exists(idx):
            shutil.copyfile(idx, tmp)
        else:
            os.unlink(tmp)
        env = {"GIT_INDEX_FILE": tmp}
        pathspec = ["--", "."] + [f":(exclude){x}" for x in exclude or []]
        await _git(repo, "add", "-A", *pathspec, env=env)
        return (await _git(repo, "write-tree", env=env)).strip()
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


async def _snapshot_commit(repo: str) -> str:
    tree = await _snapshot_tree(repo)
    rc, head, _ = await _run(["git", "rev-parse", "--verify", "-q", "HEAD"], repo, check=False)
    parent = ["-p", head.strip()] if rc == 0 else []
    return (await _git(repo, "commit-tree", tree, *parent, "-m", "gemini_code base snapshot",
                       env=_GIT_ID_ENV)).strip()


def _state_path(run_id: str) -> str:
    if not run_id or "/" in run_id or run_id.startswith("."):
        raise AgyError(f"invalid run_id: {run_id!r}")
    return os.path.join(CODE_DIR, run_id, "state.json")


def _load_state(run_id: str) -> dict:
    path = _state_path(run_id)
    if not os.path.exists(path):
        raise AgyError(f"unknown run_id {run_id!r} (already applied or discarded?)")
    with open(path) as f:
        return json.load(f)


def _save_state(st: dict) -> None:
    with open(_state_path(st["run_id"]), "w") as f:
        json.dump(st, f, indent=2)


async def _run_changes(st: dict) -> tuple[str, str, str]:
    """(diffstat, name-status, binary patch) of everything changed since the run's base."""
    if not st.get("base"):
        return "", "", ""
    tree = await _snapshot_tree(st["git_root"], st.get("links"))
    stat = await _git(st["git_root"], "diff", "--stat=120", st["base"], tree)
    names = await _git(st["git_root"], "diff", "--name-status", st["base"], tree)
    patch = await _git(st["git_root"], "diff", "--binary", st["base"], tree)
    with open(os.path.join(CODE_DIR, st["run_id"], "changes.patch"), "w") as f:
        f.write(patch)
    return stat, names, patch


async def _new_run(workspace: str, isolation: str, link_paths: list[str] | None) -> dict:
    if isolation not in ("worktree", "in_place"):
        raise AgyError("isolation must be 'worktree' or 'in_place'")
    repo = await _repo_root(workspace)
    if repo is None and isolation == "worktree":
        raise AgyError(f"{workspace} is not in a git repository; use isolation='in_place' "
                       "(changes then can't be diffed or discarded by this tool)")
    name = os.path.basename((repo or workspace).rstrip("/")) or "ws"
    run_id = f"{name}-{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(2)}"
    run_dir = os.path.join(CODE_DIR, run_id)
    os.makedirs(run_dir)
    st = {"run_id": run_id, "isolation": isolation, "repo": repo, "workspace": workspace,
          "base": None, "conversation_id": None, "created": time.time(), "links": []}
    if repo:
        st["base"] = await _snapshot_commit(repo)
    if isolation == "worktree":
        wt = os.path.join(run_dir, "wt")
        await _git(repo, "worktree", "add", "--detach", wt, st["base"])
        rel = os.path.relpath(workspace, repo)
        st["git_root"], st["workdir"] = wt, os.path.normpath(os.path.join(wt, rel))
        for lp in link_paths or []:  # ignored deps the build needs (node_modules, local.properties)
            src = os.path.abspath(os.path.join(repo, lp))
            dst = os.path.join(wt, os.path.relpath(src, repo))
            if os.path.commonpath([src, repo]) != repo or not os.path.exists(src):
                raise AgyError(f"link_paths entry not found inside the repo: {lp}")
            st["links"].append(os.path.relpath(src, repo))
            if not os.path.lexists(dst):
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                os.symlink(src, dst)
    else:
        st["git_root"], st["workdir"] = repo, workspace
    _save_state(st)
    return st


async def _remove_run(st: dict) -> None:
    if st["isolation"] == "worktree":
        await _git(st["repo"], "worktree", "remove", "--force", st["git_root"], check=False)
        await _git(st["repo"], "worktree", "prune", check=False)
    shutil.rmtree(os.path.join(CODE_DIR, st["run_id"]), ignore_errors=True)


@mcp.tool()
async def gemini_code(task: str, workspace: str | None = None, files: list[str] | None = None,
                      context: str | None = None, run_id: str | None = None,
                      isolation: str = "worktree", allow_commands: bool = True,
                      link_paths: list[str] | None = None, model: str | None = None,
                      effort: str | None = None) -> str:
    """Have Gemini WRITE CODE: implement a feature, fix a bug, write tests, refactor. Gemini edits
    files itself and (if allow_commands) runs builds/tests, so Claude spends few tokens.

    isolation="worktree" (default): Gemini works in a separate git worktree made from a snapshot of
    the current working tree (uncommitted + untracked files included); the caller's checkout is
    untouched. Review the returned diff, then call gemini_code_apply(run_id) or
    gemini_code_discard(run_id). Ignored files (node_modules, local.properties, build outputs) are
    not in the worktree: list ones the build needs in `link_paths` (repo-relative) to symlink them.
    isolation="in_place": Gemini edits the workspace directly (needed e.g. inside an AOSP tree where
    builds depend on the surrounding checkout); the diff is still reported if it is a git repo.

    To iterate (fix test failures, address review comments), call again with the same `run_id` and
    the feedback as `task`: Gemini continues in the same worktree and conversation. The returned
    diff is always cumulative since the run started. allow_commands=False denies shell commands.
    Write `task` as a precise spec: goal, files/areas, acceptance criteria, how to build/test."""
    try:
        if run_id:
            st = _load_state(run_id)
        else:
            st = await _new_run(_resolve_workspace(workspace), isolation, link_paths)
        cwd = st["workdir"]
        paths, extra_dirs = _resolve_files(files, st["workspace"])
        if st["isolation"] == "worktree":  # point Gemini at the worktree copies of the files
            paths = [os.path.join(st["git_root"], os.path.relpath(p, st["repo"]))
                     if os.path.commonpath([p, st["repo"]]) == st["repo"] else p for p in paths]
            extra_dirs = [d for d in extra_dirs if os.path.commonpath([d, st["repo"]]) != st["repo"]]
        prompt = _join(None if st["conversation_id"] else CODE_PREAMBLE,
                       f"Task:\n{task}", context and f"Additional context:\n{context}")
        if paths:
            prompt += "\n\nStart by reading these files:\n" + "\n".join(f"- {p}" for p in paths)
        prompt += "\n\n" + (CODE_TOOLING_COMMANDS if allow_commands else CODE_TOOLING_NO_COMMANDS)
        prompt += "\n\n" + CODE_REPORT_NOTE
        perm = "allow" if allow_commands else "deny"
        model_id = await _pick_model(model, effort)
    except AgyError as e:
        return f"Error: {e}"

    error, response = None, ""
    try:
        result = await _agy_once(prompt, cwd, model_id, st["conversation_id"], None, extra_dirs,
                                 mode="accept-edits",
                                 settings={"permissions": {perm: ["command(*)"]}},
                                 timeout_s=CODE_TIMEOUT_S)
        response = (result.get("response") or "").strip()
        st["conversation_id"] = result.get("conversation_id") or st["conversation_id"]
        _save_state(st)
    except AgyError as e:
        error = str(e)

    try:
        stat, names, patch = await _run_changes(st)
    except AgyError as e:
        stat, names, patch = "", "", ""
        error = (error + "\n" if error else "") + f"could not compute diff: {e}"

    out = []
    if error:
        out.append(f"**Gemini run error:** {error}\n(Any edits made before the error are kept.)")
    out.append("## Gemini's report\n" + (response or "(no report)"))
    if not st.get("base"):
        out.append("## Changes\nNot a git repository, so changes can't be listed. Inspect the files.")
    elif not patch:
        out.append("## Changes\nNo files changed.")
    else:
        out.append("## Changes\n```\n" + names.strip() + "\n\n" + stat.strip() + "\n```")
        if len(patch) <= MAX_DIFF_CHARS:
            out.append("## Diff\n```diff\n" + patch.rstrip() + "\n```")
        else:
            out.append(f"## Diff\nToo large to inline ({len(patch)} chars). Full patch: "
                       f"{os.path.join(CODE_DIR, st['run_id'], 'changes.patch')}")
    nxt = [f"run_id: {st['run_id']}", f"workdir: {st['workdir']}",
           f"gemini conversation_id: {st['conversation_id']}"]
    if st["isolation"] == "worktree":
        nxt.append(f"Next: run tests in the workdir, iterate with gemini_code(run_id=..., task=...), "
                   f"then gemini_code_apply(run_id) to copy the changes into {st['repo']}, "
                   f"or gemini_code_discard(run_id).")
    else:
        nxt.append("Edits are already in the workspace. Iterate with gemini_code(run_id=..., "
                   "task=...); call gemini_code_discard(run_id) when done to drop run metadata.")
    out.append("---\n" + "\n".join(nxt))
    return "\n\n".join(out)


@mcp.tool()
async def gemini_code_apply(run_id: str, keep_run: bool = False) -> str:
    """Apply a gemini_code worktree run's changes to the original repository's working tree
    (not staged, not committed), then remove the worktree unless keep_run. Fails cleanly if the
    patch does not apply; it falls back to a 3-way merge, which may leave conflict markers."""
    try:
        st = _load_state(run_id)
        if st["isolation"] != "worktree":
            return "This run edited the workspace in place; there is nothing to apply."
        stat, _, patch = await _run_changes(st)
        if not patch:
            if not keep_run:
                await _remove_run(st)
            return "No changes to apply." + ("" if keep_run else " Run removed.")
        pfile = os.path.join(CODE_DIR, run_id, "changes.patch")
        rc, _, err = await _run(["git", "apply", "--binary", "--whitespace=nowarn", pfile],
                                st["repo"], check=False)
        how = "applied cleanly"
        if rc:
            rc3, o3, err3 = await _run(["git", "apply", "--3way", "--binary", pfile],
                                       st["repo"], check=False)
            if rc3:
                return (f"Error: patch does not apply to {st['repo']} (the files changed since the "
                        f"run started).\nplain apply: {err.strip()[-800:]}\n3-way: "
                        f"{(o3 + err3).strip()[-800:]}\nThe run is kept; patch: {pfile}")
            how = ("applied with a 3-way merge; the applied files are STAGED and may contain "
                   "conflict markers, check `git status` / `git diff --cached`")
        if not keep_run:
            await _remove_run(st)
        return (f"Changes {how} to {st['repo']}.\n```\n{stat.strip()}\n```"
                + ("" if keep_run else "\nWorktree and run removed."))
    except AgyError as e:
        return f"Error: {e}"


@mcp.tool()
async def gemini_code_discard(run_id: str) -> str:
    """Delete a gemini_code run: removes its worktree and metadata. For an in_place run only the
    metadata is removed; the edits stay in the workspace (revert them with git if unwanted)."""
    try:
        st = _load_state(run_id)
        await _remove_run(st)
    except AgyError as e:
        return f"Error: {e}"
    return f"Run {run_id} discarded."


@mcp.tool()
async def gemini_code_runs() -> str:
    """List gemini_code runs that have not been applied or discarded."""
    if not os.path.isdir(CODE_DIR):
        return "No runs."
    rows = []
    for rid in sorted(os.listdir(CODE_DIR)):
        try:
            st = _load_state(rid)
        except (AgyError, OSError, json.JSONDecodeError):
            continue
        rows.append(f"- {rid}  [{st['isolation']}]  repo={st['repo'] or st['workspace']}  "
                    f"workdir={st['workdir']}")
    return "\n".join(rows) or "No runs."


@mcp.tool()
async def agy_info(category: str = "models") -> str:
    """List what the local agy install offers: `models` (valid values for the `model` argument),
    `agents`, `plugins`, or `mcp` (MCP servers configured in agy)."""
    sub = {"models": ["models"], "agents": ["agents"], "plugins": ["plugin", "list"],
           "mcp": ["mcp", "list"]}.get(category)
    if sub is None:
        return "Error: category must be one of models, agents, plugins, mcp"
    proc = await asyncio.create_subprocess_exec(
        AGY, *sub, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT, start_new_session=True)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=60)
    except asyncio.TimeoutError:
        os.killpg(proc.pid, signal.SIGKILL)
        await proc.wait()
        return "Error: agy timed out"
    text = out.decode(errors="replace").strip()
    if category == "models":
        try:
            text += f"\n\n(default model: {await _discover_default_model()})"
        except AgyError as e:
            text += f"\n\n(default model: unknown: {e})"
    return text


if __name__ == "__main__":
    mcp.run()
