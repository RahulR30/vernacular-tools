# Vernacular for your coding agent

Vernacular checks that agent-written code reuses what your repository already has. It works with
the agent you already use, and it runs entirely on your machine. There are two parts:

- **Map**: when you give the agent a task, it gets a short ranked list of the existing functions
  that look relevant, each with `file:line`.
- **Gate**: when the agent says it is done, Vernacular compares every new or changed function with
  the existing ones. If one behaves the same (same outputs on generated probe inputs), the agent
  is sent back with a message like this:

```
1. `interval_to_errorbars` duplicates `seaborn.utils.ci_to_errsize` — call it or justify.
   yours: seaborn.errbars.interval_to_errorbars  [seaborn/errbars.py:4]
   existing: def ci_to_errsize(cis, heights)  [seaborn/utils.py:28]
   same outputs on 30/30 probe inputs; ...
```

The agent then calls the existing function, or it keeps its own with
`# vernacular: keep <specific reason>` above the `def`. The Gate rejects at most **2 times per
turn**, then it lets the turn finish.

| Agent | Map | Gate | Status |
|---|---|---|---|
| Claude Code | added to every prompt (`UserPromptSubmit`) | `Stop` hook blocks the stop | supported, tested against the documented hook JSON |
| Cursor | through MCP (`find_existing`) | `stop` hook sends a `followup_message` | best effort (see [Cursor](#cursor-best-effort)) |
| Any MCP client | `find_existing` tool | `check_duplicates` tool | supported |
| Codex, Aider, Copilot agent, anything that commits | through MCP if the agent supports it | git `pre-commit` hook | best effort |

## Install (one time)

You need Python 3.10 or newer and a checkout of this repository:

```bash
git clone <vernacular repo> ~/vernacular && cd ~/vernacular
python -m venv .venv && .venv/bin/pip install "mcp>=1.2"   # mcp is needed only for the MCP server
.venv/bin/pip install -e integrations/agents               # optional: puts `vernacular` on PATH
```

Without the pip install, use `~/vernacular/.venv/bin/python ~/vernacular/integrations/agents/vernacular_cli.py`
wherever this page says `vernacular`. From the checkout root, `python -m integrations.agents` also
works. Hooks always call the launcher by absolute path, so they don't depend on your PATH.

## 5-minute quickstart

### Claude Code

```bash
cd ~/code/myrepo
vernacular init                    # = --agent claude-code
```

This does four things:

1. It writes `.vernacular/config.json`.
2. It indexes the repository.
3. It takes a first snapshot.
4. It adds three hooks to `.claude/settings.local.json`, which is per-machine and not committed.
   Use `--shared` to write `.claude/settings.json` instead.

Then start `claude` in the repo as usual.

| Hook | What it does |
|---|---|
| `SessionStart` | Snapshots your `.py` files and tells Claude, in one paragraph, that the reuse check exists. |
| `UserPromptSubmit` | Snapshots the turn start and adds the Map for the prompt as `additionalContext`. Prompts under 4 words and `/commands` are skipped. |
| `Stop` | Runs the Gate on the working tree against the turn-start snapshot. If a duplicate is found, it returns `{"decision": "block", "reason": "<message>"}` and Claude keeps working. |

To try it, ask Claude for something your repo already has a helper for. You should see the Map in
the prompt context, and a `Stop hook` block if Claude writes its own version anyway.

To check by hand at any time:

```bash
vernacular map "parse an ISO date with a timezone"      # what the agent would be shown
vernacular check                                        # Gate: working tree vs session snapshot (else HEAD)
vernacular check --against head --json pkg/new_module.py
vernacular snapshot                                     # take a new baseline for `check`
```

`check` exits 1 when it finds a blocking duplicate, so it also works in CI.

### MCP (Claude Code, Cursor, Codex, any MCP client)

```bash
vernacular init --agent mcp        # writes .mcp.json (and .cursor/mcp.json with --agent cursor)
```

The server runs over stdio and offers two tools:

- **`find_existing(query, k=10)`** returns the existing functions that match a description. Each
  entry has `qname`, `signature`, `doc`, `location` and `score`.
- **`check_duplicates(paths=None)`** returns the Gate's findings for the working tree. The baseline
  is the session snapshot, or HEAD if there is none. Each finding has `new`, `existing`, both
  locations, `evidence`, `justified` and `blocking`.

For other clients, register this command:

```
<python> <checkout>/integrations/agents/vernacular_cli.py mcp --repo /path/to/repo
```

In interactive sessions, Claude Code asks you to approve project-scoped `.mcp.json` servers before
it uses them.

### Cursor (best effort)

```bash
vernacular init --agent cursor --agent mcp
```

This writes `.cursor/hooks.json` (version 1) with three hooks:

| Hook | What it does |
|---|---|
| `sessionStart` | Takes the session snapshot. |
| `beforeSubmitPrompt` | Takes the turn snapshot and returns `{"continue": true}`. |
| `stop` | When `status` is `completed`, runs the Gate and returns `{"followup_message": "<message>"}` on a duplicate, so the agent continues and fixes it. |

`beforeSubmitPrompt` cannot add context, so in Cursor the Map comes from the MCP server's
`find_existing` tool. Restart Cursor after `init`.

These field names follow Cursor's hooks reference (<https://cursor.com/docs/agent/hooks>), but I
could not re-check that page for this release because it was unreachable from my build
environment. The tests feed the hooks exactly those fields. If your Cursor version differs, the
hook does nothing (it fails open) rather than break your session.

### git pre-commit (any other agent: Codex, Aider, Copilot agent, ...)

```bash
vernacular init --agent pre-commit
```

This installs `.git/hooks/pre-commit`. If you already have a pre-commit hook, Vernacular does not
overwrite it. It writes `pre-commit.vernacular` instead for you to call from your own hook (or use
`--force` to replace yours).

How the hook works:

- **What it compares:** the working tree against the `.py` files of `HEAD`.
- **When it blocks:** on a duplicate, the commit fails with the Gate's message on stderr. Agents
  that run `git commit` themselves see that message as the command's output.
- **When it gives up:** after 2 blocked attempts on the same `HEAD`, the third attempt goes through.
- **How to skip it:** `git commit --no-verify`.

This is best effort. It only helps agents that commit, and it checks the whole working tree, not
just the staged changes.

If you use the [pre-commit](https://pre-commit.com) framework, add a local hook instead:

```yaml
- repo: local
  hooks:
    - id: vernacular
      name: vernacular reuse check
      entry: /abs/path/.venv/bin/python /abs/path/integrations/agents/vernacular_cli.py hook pre-commit run
      language: system
      pass_filenames: false
      types: [python]
```

### Remove

`vernacular uninstall` removes every hook and MCP entry that Vernacular added, and leaves your
other entries alone. To remove everything, also delete `.vernacular/`.

## Configuration (`.vernacular/config.json`)

| key | default | meaning |
|---|---|---|
| `source_root` | auto: `.`, or `src` for src layouts | directory that holds your top-level packages |
| `probe_python` | the repo's `.venv`/`venv` Python, else `$VIRTUAL_ENV`, else Vernacular's | interpreter the Gate runs your functions with. It needs your repo's dependencies. |
| `map.min_prompt_words` / `map.repo_budget` | 4 / 1200 tokens | when the Map is injected, and how large it can be |
| `gate.max_rejections` | 2 | rejections per turn (per HEAD commit for pre-commit) |
| `gate.budget_s` | 50 | maximum wall time of one Gate run |
| `map.enabled` / `gate.enabled` | true | turn either part off |

## Latency (measured)

These numbers come from a Linux container with Python 3.12. Every figure is the whole hook process
as the agent runs it, including interpreter start-up.

| step | tiny repo (1 package, 1 helper) | seaborn 0.13.2 (151 `.py` files, 771 Map entries) |
|---|---|---|
| `vernacular init` (one time; builds the Gate index cache) | 0.1 s | 6.3 s |
| `SessionStart` (snapshot) | 0.08 s | 0.09 s |
| `UserPromptSubmit` (turn snapshot + Map) | 0.15–0.18 s | 0.4–0.55 s |
| `Stop`, no new Python functions | 0.17 s | 0.16 s |
| `Stop`, one new function that duplicates a helper (blocked) | 1.7 s | 3.3 s |
| `Stop` after a block (state reloaded, re-checked) | 2.1 s | 2.8–3.4 s |
| `vernacular check` (one-shot) | 1.8 s | 2.8 s |

The duplicate on seaborn was a rewrite of `seaborn.utils.ci_to_errsize` with different names and
loop structure. It was caught on 30/30 probe inputs.

- **What drives the cost:** Gate time grows with the number of new functions and their candidates.
  The detector stops at `gate.budget_s`; pairs it hasn't checked by then aren't reported.
- **The first index is slow:** about 6 s on seaborn, which is why `init` builds it. After that,
  each turn reuses the cache, and only changed files are re-indexed.
- **Map size:** on seaborn the Map is about 35 lines (about 1,200 tokens) per qualifying prompt.

## Privacy

All of it runs locally. The Map is a BM25 ranking over your docstrings and signatures, and the
Gate runs your code on your machine. Nothing calls a model, an API or the network, and nothing
leaves the machine.

State and logs live in `<repo>/.vernacular/`, which is added to `.git/info/exclude` so it is never
committed:

- snapshots of your `.py` files
- an index cache
- `gate.jsonl`, a log of every Gate decision, including the source of functions you kept with a
  justification
- `errors.log`

## Limitations (please read)

- **The Gate runs code from your repository.** To compare functions, it imports your modules and
  calls the new and the existing functions on generated inputs. It does this in subprocesses under
  `probe_python`, with a temporary working directory and per-call timeouts. This is **not a
  security sandbox**: the code runs with your user's permissions. Use it on repositories whose
  code you would run anyway, such as your own repository or your agent's work in it. Module-level
  side effects of imported files also run.
- **Python only.** Only `.py` files under `source_root` are indexed. Notebooks, other languages,
  and functions that need heavy state are skipped or rarely matched. Constructing library objects
  is costly, so methods are checked less than plain functions.
- **The Map is lexical.** If a prompt shares no words with your docstrings or names, the Map comes
  out empty. "average" does not find a helper documented only as "mean". `find_existing` is the
  same search, so the agent may need to rephrase.
- **It fails open.** If the detector crashes, times out or can't import your code (for example,
  when `probe_python` lacks your dependencies), the turn is accepted. Claude Code shows a
  non-blocking hook error notice for crashes, and the details go to `.vernacular/errors.log` and
  `gate.jsonl`. Set `VERNACULAR_STRICT=1` to make hook crashes raise.
- **Per-turn baseline.** The Gate compares against the start of the current turn, following the
  Gate's one-Gate-per-turn policy (`vernacular/gate/policy.md`). Code accepted in an earlier turn,
  including code accepted after the 2-rejection cap, becomes part of the baseline. If you interrupt
  Claude (Esc), the `Stop` hook does not run, so nothing is checked for that turn.
  `vernacular check` against the session snapshot or HEAD covers the whole session.
- **Claude Code's own loop cap.** Claude Code also overrides a stop hook after 8 consecutive
  continuations. The Gate's 2-rejection budget stays well below that.
- **Installs from a checkout only.** The hooks call the checkout's launcher by absolute path, so if
  you move the checkout, re-run `vernacular init`. There is no standalone wheel yet.

## Hook contracts this is built on (verified 2026-12-02)

- Claude Code hooks: <https://code.claude.com/docs/en/hooks>.
  - **Where hooks live:** `.claude/settings.json`, `.claude/settings.local.json` or
    `~/.claude/settings.json`, as `{"hooks": {EVENT: [{"matcher"?, "hooks": [{"type": "command",
    "command", "timeout"}]}]}}`.
  - **Input:** JSON on stdin with `session_id`, `cwd` and `hook_event_name`. SessionStart adds
    `source`, UserPromptSubmit adds `prompt`, and Stop adds `stop_hook_active` and
    `last_assistant_message`.
  - **Adding context:** `hookSpecificOutput.additionalContext` for SessionStart and
    UserPromptSubmit.
  - **Blocking a stop:** `{"decision": "block", "reason": ...}` on Stop. This is routed the same way
    as exit code 2 with stderr.
  - **Exit codes:** any other non-zero exit is a non-blocking error.
  - **Loop guards:** `stop_hook_active`, plus the cap of 8 consecutive continuations.
  - **Timeouts:** the default is 600 s for command hooks and 30 s for UserPromptSubmit. Vernacular
    sets 60, 30 and 180 s.
  - **`CLAUDE_PROJECT_DIR`:** exported to hooks.
- Claude Code MCP: <https://code.claude.com/docs/en/mcp>. Covers the project-scoped `.mcp.json`
  with `mcpServers.<name>.{command, args, env}` and the approval prompt for project servers.
- Cursor hooks: <https://cursor.com/docs/agent/hooks>. I could **not** re-check this page for this
  release (see above).
- MCP Python SDK: <https://github.com/modelcontextprotocol/python-sdk>. Tested with `mcp` 2.3.0
  (`MCPServer`). On 1.x, `FastMCP` is used.

## Tests

```bash
.venv/bin/python -m pytest integrations/agents/tests -q      # about 1 min, offline, no model
```

Each test builds a temporary git repo with an existing helper (`pkg.stats.mean_of`), installs the
integration with `vernacular init`, and then plays the agent: it writes a duplicate and pipes the
documented hook JSON into the **installed command line**. The tests cover:

- the Claude Code, Cursor and pre-commit hooks
- the MCP server, both in-process and over stdio, started from the generated `.mcp.json`
- one end-to-end fake session (`test_session_e2e.py`): SessionStart → prompt (Map shown) →
  duplicate → Stop blocked → fix → Stop allowed → commit passes pre-commit
