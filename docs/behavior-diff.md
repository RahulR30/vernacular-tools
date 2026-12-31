# Behavior diff

## Thesis

Coding should become natural language.

You describe the change. An agent writes the code. The only thing a human should have to review is impact: what actually changed in behavior, proven by running old vs new, not summarized by a model.

Today that loop is broken. Prompting is easy, but review is still reading text diffs line by line, so impactful PRs are either rubber-stamped (bad changes ship) or bottlenecked on senior reviewers (good changes wait).

Vernacular closes the loop: prompt -> agent -> behavior diff -> human answers only the flagged edge cases -> merge.

Don't summarize the change. Run it.

## How it works (target flow; see Status for what runs today)

1. A PR touches deterministic logic: tax, billing, fees, pricing, permissions, eligibility.
2. Vernacular checks out base and head and runs both over the same input corpus in isolated subprocesses.
3. It diffs the outputs and flags deltas needing a human call (today: rule-based flagging, not intent classification).
4. The behavior diff goes on the PR (today: a Markdown report you post, or a CI gate — no GitHub App yet): how many inputs changed, by how much, where, what is verified unchanged, and what needs a decision.
5. The reviewer answers the flagged edge cases. Then the PR can auto-clear (target; not implemented).

## Wedge

Tax, billing, fee, and pricing logic first. Errors cost real money, behavior is deterministic and replayable, and the logic is usually pure functions.

Expansion: pricing and promos, permissions, eligibility, and any deterministic logic. Same engine, new corpus generators.

## Hard parts

- **Corpus**: representative inputs without production data. Synthetic generation from schemas, expanded test fixtures, fuzzed edge cases.
- **Harness**: running customer code safely and deterministically. Sandbox, pinned time and randomness, no network.
- **Intent matching**: intended vs unintended deltas, judged against the ticket and PR description. The deltas underneath are executed facts.
- **Trust**: precision over recall. Default to flagging. Earn auto-clear per repo with an audited escape rate.

## Status

Working MVP in this repo: `vernacular/behavior/`.

What actually runs today:

- Replay base vs head git refs (detached worktrees) or two plain files, each side in its own subprocess,
  seeded randomness, per-call timeouts.
- Corpus from JSON, or synthetic orders (jurisdiction, subtotal, items, customer type) with edge cases:
  zero, one cent, half-cent rounding boundaries, large orders, exempt customers.
- Output diffing with numeric deltas to the cent, error-behavior changes, group breakdown
  (e.g. by jurisdiction), verified-unchanged counts.
- Rule-based flagging: error changes, sign flips, large deltas, changes outside declared
  `--expect-group`s. Flagged rows make the CLI exit 1 — a CI gate.
- Markdown PR-comment report plus JSON. Example with a planted jurisdiction bug:
  `examples/behavior/`. Tests: `vernacular/behavior/tests/`.
- A GitHub Action that runs this on a PR, keeps one comment up to date and fails the check on flagged rows:
  [design-partners.md](design-partners.md).

What does not exist yet: a GitHub App, production replay, LLM intent matching
against the ticket, non-Python, impure functions with side effects. The subprocess is isolation, not a
security sandbox.

Looking for design partners who review billing, pricing, or financial-logic PRs.
