# v2.0 Hero Specifications

Per-hero detailed specs. Each is written **just before its implementation sprint** — not all upfront. Heroes 1-10 inform each other; later specs benefit from earlier learnings.

## How to read these

- **Master plan**: `docs/v2-master-plan.md`
- **Running progress**: `docs/v2-execution-log.md`
- **This folder**: detailed design per hero (when/if written)

Each spec follows the same structure:

1. Problem statement (1 paragraph)
2. User pain it solves (concrete example)
3. Mechanism (which hook fires, signals consumed, when block/warn/allow)
4. Configuration knobs
5. Edge cases (false-positive handling)
6. Demo storyboard (10-second scene)
7. Acceptance test list (5-10 scenarios)

Specs cap at ~500 lines each. (Historical convention from the v2.0 sprint plan.)

## The line-up

Each spec is the original v2.0 design; its own **Status (4.3.0)** box at the
top says what the code does today. The "Status" column below is that verdict.

| # | Hero | Spec | Status on 4.3.0 |
|---|---|---|---|
| 0 | **Engine** (shared infrastructure) | [`00-engine.md`](./00-engine.md) | Shipped. 7 policies register by default. |
| P1 | **Pillar 1: `codevira setup`** | [`pillar-1-setup.md`](./pillar-1-setup.md) | Shipped, smaller surface than specced (one nudge file, `AGENTS.md`). |
| 4 | **Blast-Radius Veto** | [`04-blast-radius.md`](./04-blast-radius.md) | Shipped, default `block`. |
| 1 | **Decision Lock** | [`01-decision-lock.md`](./01-decision-lock.md) | Shipped, default `block`; symbol-scoped and content-aware; also a git pre-commit hook (opt-in). |
| 5 | **Cross-Session Consistency** | [`05-cross-session.md`](./05-cross-session.md) | Replaced in 2.2.0 by `RelevanceInject`. |
| 6 | **Token Budget Live View** | [`06-token-budget.md`](./06-token-budget.md) | Half shipped: the `Stop` policy persists the log; the `codevira budget` viewer was removed. |
| 2 | **Anti-Regression Memory** | [`02-anti-regression.md`](./02-anti-regression.md) | Shipped, default `block`; no `fix-noted` command, git scan only. |
| 7 | **Live Style Enforcement** | [`07-live-style.md`](./07-live-style.md) | **Removed** (2.2.0+). Design record only. |
| 10 | **AI Promotion Score** | [`10-ai-promotion.md`](./10-ai-promotion.md) | **Removed** (2.2.0+). Design record only. |
| 9 | **Proactive Intent Inference** | [`09-intent-inference.md`](./09-intent-inference.md) | **Removed** (2.2.0+). Design record only. |
| 3 | **Scope Contract Lock** | [`03-scope-contract.md`](./03-scope-contract.md) | **Removed** (2.2.0+). Design record only. |
| 8 | **Decision Replay** | [`08-decision-replay.md`](./08-decision-replay.md) | Shipped (`codevira replay`, `codevira://decisions` resource). Not a policy. |

Besides the heroes, two registered policies have no hero page:
`PostEditGraphRefresh` (refreshes graph nodes after an edit) and
`SessionLogEnforcer` (refuses a `Stop` that shipped commits without a
`write_session_log`; see [`CLAUDE.md`](../../CLAUDE.md)).

The order is dependency-aware (front-load easiest wins; defer riskiest), not numerical.

## Per-hero workflow (from master plan)

1. Write the spec in `docs/heroes/NN-name.md` (under 500 lines).
2. Sleep on it once.
3. Implement on feature branch `hero/NN-name`.
4. Tests from acceptance list.
5. Founder dogfood ≥ 48 hours.
6. Bundle into next alpha release.
7. Update `docs/v2-execution-log.md` Week-N entry.
8. Move to next hero.
