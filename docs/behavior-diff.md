# Behavior diff

## Thesis

Coding should become natural language.

You describe the change. An agent writes the code. The only thing a human should have to review is impact: what actually changed in behavior, proven by running old vs new, not summarized by a model.

Today that loop is broken. Prompting is easy, but review is still reading text diffs line by line, so impactful PRs are either rubber-stamped (bad changes ship) or bottlenecked on senior reviewers (good changes wait).

Vernacular closes the loop: prompt -> agent -> behavior diff -> human answers only the flagged edge cases -> merge.

Don't summarize the change. Run it.

## How it works

1. A PR touches deterministic logic: tax, billing, fees, pricing, permissions, eligibility.
2. Vernacular checks out base and head and runs both over the same input corpus in a sandbox.
3. It diffs the outputs and classifies deltas: intended, unintended, and edge cases needing a human call.
4. It posts the behavior diff on the PR: how many inputs changed, by how much, where, what is verified unchanged, and what needs a decision.
5. The reviewer answers the flagged edge cases. Then the PR can auto-clear.

## Wedge

Tax, billing, fee, and pricing logic first. Errors cost real money, behavior is deterministic and replayable, and the logic is usually pure functions.

Expansion: pricing and promos, permissions, eligibility, and any deterministic logic. Same engine, new corpus generators.

## Hard parts

- **Corpus**: representative inputs without production data. Synthetic generation from schemas, expanded test fixtures, fuzzed edge cases.
- **Harness**: running customer code safely and deterministically. Sandbox, pinned time and randomness, no network.
- **Intent matching**: intended vs unintended deltas, judged against the ticket and PR description. The deltas underneath are executed facts.
- **Trust**: precision over recall. Default to flagging. Earn auto-clear per repo with an audited escape rate.

## Status

Early. Interactive mock exists; looking for design partners who review billing, pricing, or financial-logic PRs.
