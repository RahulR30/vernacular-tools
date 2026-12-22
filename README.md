# Vernacular

Vernacular helps coding agents reuse the code a repository already has, and measures how often they don't.
Everything runs on your machine. It reads your code with Python's `ast` and `git`, needs no API key, and sends nothing anywhere.

- **Map**: when you give the agent a task, it also gets a short ranked list of the existing functions that look
  relevant, each with `file:line`. In a pre-registered test on the RepoReuse benchmark (66 task chains, 13
  repositories), this raised repository reuse from 36.4% to 47.0% (+10.6 points, 95% CI 5.8–15.7), with no
  change in pass rate.
- **Gate**: when the agent says it's done, new functions are compared with existing ones. A near-copy gets one
  short message asking the agent to call the existing function or say why not (at most twice per turn).
- **Audit**: a static report on a repository's history: how much is written by agents, and how often new code
  closely copies a function that already existed.

Requires Python 3.10 or newer. No other dependencies, except `mcp` for the optional MCP server.

## Install

```bash
git clone https://github.com/RahulR30/vernacular-tools ~/vernacular
cd ~/vernacular && python3 -m venv .venv && .venv/bin/pip install -e integrations/agents
```

## Audit a repository (2–10 minutes)

```bash
~/vernacular/.venv/bin/python -m vernacular.audit /path/to/your/repo --out report.html
```

It's static only: git reads and Python's `ast`, nothing from the repository is imported or executed. Use
`--exclude 'regex'` for generated or vendored code, and `--deliberate 'regex'` for folders where your team copies on
purpose (those pairs stay in the report, marked and counted separately). You get `report.html`, `report.json` and `report.md`.

## Add it to your agent (5 minutes)

```bash
cd /path/to/your/repo
~/vernacular/.venv/bin/vernacular init                       # Claude Code
~/vernacular/.venv/bin/vernacular init --agent cursor        # Cursor
```

For other MCP-capable agents and the git pre-commit hook, see
[integrations/agents/README.md](integrations/agents/README.md).

## Limits

- Python only.
- The audit can't tell a deliberate copy from an accidental one by itself. It marks likely sync/async twins and the
  paths you pass with `--deliberate`; whether any other copy should have been a call is a judgement for your team.
- The benchmark result is from one model (gpt-4.1-mini) and one run per arm.

## Licence

MIT. See `LICENSE`.
