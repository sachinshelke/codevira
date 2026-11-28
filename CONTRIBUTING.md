# Contributing to Codevira

Thank you for your interest in contributing! This is an early-stage open source project and every contribution — bug fixes, new features, documentation, or ideas — is genuinely appreciated.

---

## Table of Contents

- [Code of Conduct](#code-of-conduct)
- [Getting Started](#getting-started)
- [Contributing with an AI Agent](#contributing-with-an-ai-agent)
- [Development Discipline (Pillar 3)](#development-discipline-pillar-3)
- [How to Report a Bug](#how-to-report-a-bug)
- [How to Request a Feature](#how-to-request-a-feature)
- [How to Contribute Code](#how-to-contribute-code)
- [Development Setup](#development-setup)
- [Pull Request Guidelines](#pull-request-guidelines)
- [Commit Message Format](#commit-message-format)
- [Release Process](#release-process)
- [Good First Issues](#good-first-issues)

---

## Code of Conduct

This project follows the [Contributor Covenant Code of Conduct](CODE_OF_CONDUCT.md).
By participating, you agree to uphold a respectful and welcoming environment for everyone.

---

## Development Discipline (Pillar 3)

Codevira ships its own AI development discipline scaffold. If you (or
an AI agent helping you) make changes to this repo, this scaffold
enforces quality at three layers:

### 1. Skills (conversational guidance — when using Claude Code)

Auto-discovered from `.claude/skills/`:

- **`development-discipline`** — triggers on any Edit/Write. Forces a
  `CONTEXT → PURPOSE → REASON → CODE` sequence before any code change.
  Sub-rules: reuse-first, single-source-of-truth, blast-radius-aware,
  minimal-diff, test-as-evidence.
- **`open-source-quality`** — triggers on commit/push/PR. Enforces
  Conventional Commits, atomic commits, ruff+mypy clean, docstrings,
  actionable error messages, CHANGELOG.md entries, backwards-compat.
- **`release-readiness`** — triggers on release-related phrases.
  Walks the G1–G5 gauntlet.
- **`epistemic-honesty`** — triggers on definitive claims, solution
  proposals, or bug diagnoses. Forces confidence calibration with
  inline evidence; refuses unverified "done" claims.
- **`foolproof-product`** — triggers on any change to the product
  surface (`mcp_server/`, `indexer/`). Enforces 10 product-reliability
  principles (no silent failures, atomic state, defensive parsing,
  reversible operations, helpful errors, …).

### 2. Pre-commit hooks (run automatically on every `git commit`)

Configured in `.pre-commit-config.yaml`:

- `ruff check --fix` and `ruff format` — lint and format (ruff is pinned to
  `0.15.14` in both `pyproject.toml` and `.pre-commit-config.yaml`; the repo has no
  `[tool.ruff]` section, so ruff's defaults apply)
- `mypy mcp_server indexer` — type-check
- Hygiene: trailing whitespace, large files, merge conflicts, private keys

Install: `make dev` (or `pip install -e ".[dev]" && pre-commit install`).
By hand: `make lint`, `make format`, `make type-check`.

### 3. Release gauntlet (`make release-gauntlet`)

The gates that must pass before a release reaches PyPI (the Makefile
`release-gauntlet` target runs G1 to G4; G5 is a human step):

| Gate | What | How |
|---|---|---|
| **G1** | Unit tests | `make test-unit` |
| **G1.5 to G1.8** | MCP round-trip, help-text consistency, sandboxed parent, docs cite real subcommands | `tests/integration/` |
| **G1.9** | CI is green on this exact commit | `scripts/check_ci_green.sh` |
| **G2** | First-contact e2e | `make test-e2e` against 4 fixtures |
| **G2.5** | Cold-install wheel smoke | `scripts/cold_install_smoke.sh` |
| **G3** | Real-IDE smoke | `scripts/check_real_ide_smoke.sh` (stub today; a skipped G3 blocks publishing) |
| **G4** | Crash-log clean | counts crash entries in the crash log |
| **G5** | Human verification | Maintainer confirms on a real machine (`G5_human_confirmed` in the evidence file) |

The PreToolUse hook (`.claude/hooks/pre-release-block.sh`) refuses
`twine upload` / `pipx publish` / `gh release create --draft=false`
unless `.release-evidence/<version>.json` shows every gate passed.

See [`docs/release-process.md`](docs/release-process.md) for the full
foolproof release walkthrough.

### Why this exists

v2.0.0 shipped to PyPI with silent-failure bugs (cataloged in
ROADMAP.md as A–O) because "all unit tests pass" was used as a release
signal. It wasn't enough. The discipline scaffold makes the gates
bypass-proof: skills are conversational; hooks + Makefile + CI are
hard walls that physically refuse unverified releases.

If you're working on this repo with Claude Code, the skills will
trigger automatically. If you're working without an AI agent, the
Makefile + hooks + CI still enforce the same discipline at the tool
layer.

### Release-planning discipline (added 2026-05-18)

Every `vX.Y.Z` release that has 3+ items gets a written plan at
`docs/plans/vX.Y.Z.md` BEFORE implementation begins. The plan covers:

- Context (why this release exists)
- Per-item: problem, design, files to touch, existing helpers to reuse,
  verification test
- Implementation order
- Explicitly deferred items + reasons
- Per-item documentation updates (see "Documentation discipline" below)

See [`docs/plans/v2.1.2.md`](docs/plans/v2.1.2.md) for the canonical
example.

### Documentation discipline (cross-cutting rule, added 2026-05-18)

**Every code change must update the relevant user-facing documentation
in the same commit.** Not deferred, not "we'll write docs later." The
per-release plan (see above) calls out which docs each item must touch
— typically a mix of: README.md, MIGRATING.md, CHANGELOG.md, MCP tool
docstrings, and any new docs/ pages the change warrants.

PR template includes a checklist line: *"Did this PR update the docs
listed in the plan for this item?"*

---

## Getting Started

1. **Fork** the repository on GitHub
2. **Clone** your fork locally:
   ```bash
   git clone https://github.com/YOUR-USERNAME/codevira.git
   cd codevira
   ```
3. **Install** in development mode:
   ```bash
   pip install -e .
   ```
4. **Create a branch** for your change:
   ```bash
   git checkout -b feat/your-feature-name
   ```
5. Make your changes, then **open a Pull Request**.

---

## Contributing with an AI Agent

**AI-assisted contributions are fully welcome — in fact, this project is built for exactly that workflow.**

Codevira exists to make AI-assisted coding better. Using it while contributing to this repo is the best way to contribute.

### Set up Codevira on your fork

```bash
# After cloning your fork
cd codevira
pip install -e .
codevira init
```

This auto-detects the project, builds the index, and configures your AI tool. Your agent now has full context of the codebase.

### Let the agent orient before coding

At the start of the session, your agent should call:

```
get_roadmap()                         -> understand the project state
get_node("mcp_server/tools/graph.py") -> read the rules for the file it will change
get_impact("mcp_server/tools/graph.py") -> know what else might be affected
search_decisions("topic")             -> check what's already been decided
```

### Keep the PR scope clean

AI agents can change many files quickly. For a PR to be reviewable:

- **Scope the change up front** — `record_decision(...)` the intent before the agent begins, and `write_session_log(...)` at the end (the `changesets` tools were removed in the 2026-05-22 surface-cut audit)
- **One concern per PR** — if the agent discovers additional improvements, open a separate issue
- **Review every file** the agent changed before submitting

### Include session decisions in your PR

When your agent calls `write_session_log()`, it captures key decisions. Include them in your PR description:

```
## What
Added tree-sitter chunker for TypeScript files.

## Agent session decisions
- Used tree-sitter over regex because it handles template literals and decorators correctly
- Kept Python AST chunker as the default; TypeScript chunker activates via config
- Fallback to line-based splitting when tree-sitter parse fails
```

---

## How to Report a Bug

1. Check [existing issues](https://github.com/sachinshelke/codevira/issues) first.
2. Open a [new bug report](https://github.com/sachinshelke/codevira/issues/new?template=bug_report.md).
3. Include: OS, Python version, AI tool, and full error message.

---

## How to Request a Feature

1. Check [existing issues](https://github.com/sachinshelke/codevira/issues) to avoid duplicates.
2. Open a [feature request](https://github.com/sachinshelke/codevira/issues/new?template=feature_request.md).
3. Describe the **problem** you're trying to solve, not just the solution.

For large features, please open an issue for discussion **before** writing code.

---

## How to Contribute Code

### 1. Fork and clone

```bash
git clone https://github.com/YOUR-USERNAME/codevira.git
cd codevira
```

### 2. Create a branch

```bash
git checkout -b feat/typescript-chunker
git checkout -b fix/graph-stale-detection
git checkout -b docs/cursor-setup-guide
```

Branch prefixes:
| Prefix | Use for |
|---|---|
| `feat/` | New features |
| `fix/` | Bug fixes |
| `docs/` | Documentation only |
| `refactor/` | Code restructuring, no behavior change |
| `test/` | Adding or fixing tests |

### 3. Make your changes

- Keep changes focused — one feature or fix per PR
- Follow the existing code style
- If you add a new MCP tool, register it in `mcp_server/server.py`
- If you change tool behavior, update the relevant section in `README.md`
- **If your change writes to disk, use `mcp_server.storage.atomic`.**
  Every product-surface write site goes through this helper for
  crash-safety + concurrent-writer safety. Hand-rolling
  `open(..., "w")` or fixed `<path>.tmp` patterns is the bug shape
  the v3.0.0 RC audit caught; don't re-introduce it. See
  `docs/architecture.md` § "Concurrent-write safety" for the contract.

### 4. Test your changes

```bash
# The Makefile runs tools as `$(PYTHON) -m ...`; use your venv with
#   make PYTHON=.venv/bin/python test-unit

# Fast unit suite (what CI and G1 run; excludes e2e and integration)
make test-unit            # python -m pytest tests/ -q --ignore=tests/e2e --ignore=tests/integration

# Same suite in random order (finds tests that leak state)
make test-unit-random

# E2e and integration suites
make test-e2e
make test-integration

# Lint and types (what CI runs)
make lint
make type-check

# Everything CI runs: lint + test-unit + test-e2e
make ci

# Release gauntlet (G1 to G4)
make release-gauntlet

# Adversarial probe (chaos smoke). Use this if your change touches
# storage / engine / MCP transport.
python scripts/chaos_smoke.py

# Verify the MCP server starts (it waits for an MCP client on stdio; Ctrl+C to stop)
python -m mcp_server

# If you modified the indexer, test on the project itself
codevira index --full
codevira status
```

**Concurrent-write changes specifically:** if your change touches a
read-modify-write path on any shared file, extend
`tests/storage/test_concurrent_writes.py` (50-thread stress) and
`tests/storage/test_cross_process_writes.py` (20-subprocess stress)
with a regression case. The chaos harness in `scripts/chaos_smoke.py`
is also a good place to add an adversarial scenario (SIGKILL mid-lock,
corrupt-file recovery, etc.).

### 5. Commit and push

```bash
git add .
git commit -m "feat(indexer): add tree-sitter support for TypeScript"
git push origin feat/typescript-chunker
```

### 6. Open a Pull Request

Go to GitHub and open a PR from your branch. Fill in the template.

---

## Development Setup

```bash
# Clone
git clone https://github.com/sachinshelke/codevira.git
cd codevira

# Install in development mode (editable, with dev extras: ruff, mypy, pytest)
pip install -e ".[dev]"

# Verify MCP server starts (waits for an MCP client on stdio; Ctrl+C to stop)
python -m mcp_server

# Run tests
make test-unit

# Initialize Codevira on this project (for AI-assisted development)
codevira init
```

**Recommended Python version:** 3.10 or higher.

### Project layout

```
codevira/
├── mcp_server/            # MCP server package
│   ├── server.py          # Server entry point + tool registration
│   ├── cli.py             # CLI entry point (30 subcommands; run `codevira --help`)
│   ├── daemon.py          # Shared local daemon (opt-in)
│   ├── egress.py          # The only module allowed to use the network
│   ├── engine/            # Policy engine (Decision Lock, Anti-Regression, ...)
│   ├── storage/           # JSONL/YAML stores, atomic writes
│   ├── detect.py          # Zero-config language/dir auto-detection
│   ├── ide_inject.py      # Auto-inject MCP config into IDEs
│   ├── paths.py           # Centralized path resolution
│   ├── global_sync.py     # Cross-project memory sync
│   ├── prompts.py         # MCP workflow prompts
│   ├── tools/             # MCP tool implementations
│   │   ├── graph.py
│   │   ├── roadmap.py
│   │   ├── search.py
│   │   ├── learning.py
│   │   ├── skills.py
│   │   ├── working.py
│   │   ├── provenance.py
│   │   ├── check_conflict.py
│   │   └── playbook.py
│   └── data/              # Bundled assets (agents, rules, config template)
├── indexer/               # Indexing and analysis
│   ├── index_codebase.py  # Build/update index + background watcher
│   ├── imports.py         # AST-based import extraction
│   ├── treesitter_parser.py
│   ├── sqlite_graph.py    # SQLite graph database
│   ├── graph_generator.py # Auto-generate graph stubs + symbols
│   ├── global_db.py       # Cross-project global database
│   ├── exclusions.py      # Which directories the indexer skips (worktrees, nested checkouts)
│   ├── outcome_classifier.py # Git-based feedback loop
│   └── fix_history.py     # Fix-commit history for Anti-Regression
├── tests/                 # Test suite
├── scripts/               # chaos_smoke, cold-install smoke, release checks
├── pyproject.toml         # Package config
└── README.md
```

---

## Pull Request Guidelines

- **One PR per concern** — don't bundle unrelated changes
- **Keep PRs small** — easier to review, faster to merge
- **Write a clear description** — what changed, why, and how to test it
- **Link related issues** — use `Closes #123`
- **Be responsive** — respond to review comments within a few days

PRs that pass review will be squash-merged to keep the main branch history clean.

---

## Commit Message Format

We follow [Conventional Commits](https://www.conventionalcommits.org/):

```
<type>(<scope>): <short description>
```

**Types:**
| Type | When to use |
|---|---|
| `feat` | New feature |
| `fix` | Bug fix |
| `docs` | Documentation change |
| `refactor` | Code restructuring |
| `test` | Adding or updating tests |
| `chore` | Tooling, config, dependencies |

**Examples:**
```
feat(indexer): add tree-sitter chunker for TypeScript
fix(roadmap): auto-create stub when roadmap is missing
docs(readme): update quick start for v1.5 zero-config
refactor(graph): migrate from YAML to SQLite
```

---

## Release Process

Codevira uses a release gauntlet (G1–G5, with sub-gates). The full walkthrough
lives in [`docs/release-process.md`](docs/release-process.md). Short
version:

```bash
make release-verify-version    # version coherence + git state
make release-gauntlet          # G1 to G4 (G3 is a stub and blocks publishing until a real run exists)
make release-build             # python -m build → dist/
make release-dry-run           # twine check dist/*
# ─── Manual G5: install on a real machine, verify, then ──────────────
#     edit .release-evidence/<version>.json and set:
#       "G5_human_confirmed": true
make release-publish           # twine upload (hook will verify gates)
make release-smoke             # post-release: install from PyPI, verify
```

The PreToolUse hook (`.claude/hooks/pre-release-block.sh`) refuses
`twine upload` / `pipx publish` / `gh release ... --draft=false`
without every gate green in the evidence file. Bypass requires
explicit `CODEVIRA_RELEASE_OVERRIDE=1` and is logged to
`.release-evidence/overrides.log` for audit.

---

## Good First Issues

New to the project? Look for issues tagged [`good first issue`](https://github.com/sachinshelke/codevira/issues?q=label%3A%22good+first+issue%22).

Areas welcoming to new contributors:

- **Documentation** — examples, tutorials, setup guides for specific tools
- **Playbook entries** — add or improve the bundled rule playbooks in `mcp_server/data/rules/` (served by `mcp_server/tools/playbook.py`)
- **Bug fixes** — any open bug report
- **Test coverage** — add tests for edge cases

---

## Questions?

Open a [Discussion](https://github.com/sachinshelke/codevira/discussions) or comment on a relevant issue.
