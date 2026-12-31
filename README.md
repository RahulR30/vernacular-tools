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
- **Behavior diff**: replay base vs head over the same inputs, diff the outputs, flag what needs a human.
  Don't summarize the change, run it. See below.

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

## Behavior diff a PR

Coding should become natural language. You describe the change, an agent writes it, and the only thing a
human should review is impact — proven by running old vs new, not summarized by a model.

Run from the clone root (the behavior module is not installed as a package yet):

```bash
cd ~/vernacular
python3 -m vernacular.behavior diff \
  --repo /path/to/repo --base main --head my-pr-branch \
  --function billing.tax:compute_total \
  --synthetic orders --count 10000 \
  --expect-group CA \
  --out report.md
```

It checks out both refs, replays the corpus against each version three times in isolated subprocesses
(seeded, per-call timeouts), and writes a PR-ready report: how many inputs changed, where, by how much,
what is verified unchanged, and flagged rows that need a human decision. Flagged:

- every numeric change, unless you declare expected groups with `--expect-group`; then sign flips and deltas
  of 5 or more (also inside nested output)
- changed errors (type or message), changed output types or shapes, NaN or infinity, in-place changes to the arguments, printed output
- changes outside the groups you declared with `--expect-group`, and any non-numeric change you didn't declare
- inconclusive rows: timed out in both versions, not reproducible on replay, or an output that can't be
  compared exactly

`--flag-delta` overrides the threshold. If you set it without `--expect-group`, a numeric change below it is
reported but **not flagged**. The same goes for a change below the threshold inside an expected group.

Exit codes: 0 nothing flagged, 1 flagged rows, 2 error, including when nothing could be compared (every
input raises, base and head are the same commit, or the code was imported from outside the checkout).
`--corpus corpus.json` takes your own inputs instead of synthetic orders, `--path src` handles a `src/`
layout, `--json-out` writes machine-readable output.

Worked example with a planted jurisdiction bug: [examples/behavior](examples/behavior/README.md).
Design and thesis: [docs/behavior-diff.md](docs/behavior-diff.md).

As a GitHub Action (design partners): add `vernacular.yml` + workflow, get one updated PR comment
and a failing check on flagged rows. 5-minute install, feedback labels, weekly report:
[docs/design-partners.md](docs/design-partners.md).

Early and honest about it: Python only, pure functions, synthetic or hand-built corpora. No GitHub App
yet. Intent is rule-based flagging (`expect-groups`, delta thresholds), not a model reading your ticket.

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
