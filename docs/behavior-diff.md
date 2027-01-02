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

- Replays base and head git refs, or two plain files. Each side runs in its own process, in its own temporary
  copy, with seeded randomness, per-call and overall timeouts, and a short list of environment variables.
  Base's copy is deleted before head runs.
- Each version is replayed three times (`--replays`) with a different hash seed, every second time in reverse
  order. A row that gives a different result is inconclusive and flagged.
- Refuses to run (exit 2) when nothing would be compared: every input raises the same error in both
  versions, both refs are the same commit, or the code was imported from outside the checkout.
- Inputs from JSON, or synthetic orders (jurisdiction, subtotal, items, customer type) with edge cases:
  zero, one cent, half-cent rounding boundaries, large orders, exempt customers. JSON inputs can be Decimals:
  `{"__type__": "Decimal", "value": "10.00"}`.
- Exact, type-strict comparison, including nested values and stored object state: `Decimal("2.5")`,
  `Decimal("2.50")` and `2.5` are three different outputs.
- Flags every numeric change that isn't the one stated with `expect`, plus the other rules in the
  [README](../README.md#what-gets-flagged). A percentage may be off by one cent, to allow for rounding.
- Checks that changed code ran. Changed or removed statements that the function can reach and no input
  executed are flagged, and so is code on the same line as its condition (`if x: return y`), which can't be
  checked. The rest of the changed code is listed as a note.
- Flags a returned object as inconclusive when the code of its class, or something its methods use, changed.
  Its stored fields can match while a computed total differs.
- Markdown and JSON reports, and a [GitHub Action](design-partners.md) that keeps one comment per config
  up to date.

What does not exist yet: a GitHub App, auto-clear, production replay, LLM intent matching
against the ticket, non-Python, impure functions with side effects.

What a clean result does not cover:

- Inputs that aren't in the corpus. Running a changed line once doesn't try every value, and parts of a line
  (one side of an `or`, a lambda, a new entry in a table) can go unused without being noticed.
- Code reached only through `getattr` with a string, registration decorators or other processes. If it never
  ran it is listed as a note, not flagged.
- The clock. Time isn't pinned, so a change that takes effect on a future date looks unchanged today.
- Files, databases and network calls the function touches. Only its result, errors, arguments and printed
  output are compared.
- Every possible nondeterminism. Three replays are a sample, not a proof.
- Dict and set order, and anything written to stderr. Both are ignored.
- A numeric change below `flag-delta`, if you set it: it's counted as changed, but not flagged.
- Uncommitted changes and git submodules. Only committed files are checked out.
- On Windows, per-call timeouts are only noticed after the call returns.

Isolation, not a security sandbox: the code can still open network connections, and read and write files your
user can. That includes other processes' details on the same machine.

Looking for design partners who review billing, pricing, or financial-logic PRs.
