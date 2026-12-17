<!--
  GENERATED FILE — DO NOT EDIT.
  Source of truth: AGENTS.md (cross-vendor standard).
  Override file:   .agent-overrides/copilot.md (optional, appended below)
  Regenerate with: scripts/render-agent-md.py
-->

# AGENTS.md

Self-contained instructions for Codex and other AI agents working on social-publish
(formerly linkedin-publish; renamed in ORG-PLAN-652 C5b).

> **AGENTS.md is the canonical instruction file** for this repo (cross-vendor standard).
> `CLAUDE.md` and `.github/copilot-instructions.md` are generated from this file by
> `scripts/render-agent-md.py`. Gemini CLI reads this file directly via
> `context.fileName: ["AGENTS.md"]` in `.gemini/settings.json`. **Do not hand-edit
> the generated files.**

<!-- org-core:start v3 GENERATED from global-skills/global-instructions/org-core.md by stromy-org scripts/render-org-core.py; edit the source, not this copy -->
## Org core — how work lands in this org

This repository belongs to the stromy-org fleet. These rules apply here whichever agent you are and wherever this clone lives. The machine rules (git safety, worktrees, commits, `.env`) come from your user-level instructions; this block does not repeat them.

- **The control plane is `stromy-org/stromy-org`.** Its `catalog.json` is the inventory of every repo. **Work that spans more than one repo starts from a stromy-org root checkout, not from here.** That includes a parent submodule pointer, a shared template or skill, and a fleet-wide check.
- **Land through a branch and a PR** (`gh pr create`, or `scripts/sync.sh land` from the stromy-org root). A pushed branch without a PR is parked, not landed. **Every PR you mention carries its full URL** (`https://github.com/<owner>/<repo>/pull/<n>`), never only `#<n>`.
- **Parent submodule pointers are bot-owned.** When this repo is a stromy-org submodule, push its branch and stop. Never hand-edit or stage the parent's gitlink.
- **Merging a `deploy_on_main` repo deploys it.** `catalog.json` marks those repos. A merge needs an explicit deploy decision: the reviewed route (`premerge_review.py`, then `merge-reviewed.sh`, both run from the stromy-org root) or an operator yes for that specific PR. It is never a wrap-up side effect. A red check holds unless it is proven to already exist on `main`, or the operator approved one exact public-plugin protected-caller repin and its fresh SHA-bound pre-merge review proves that only the caller's own entitlement check failed. The latter route is never unattended and grants no other red check.
- **Every commit goes through the `conventional-commit` skill**: Conventional Commits with gitmoji.
- **Backlog and plans:** track work with the `backlog` skill against this repo's own backlog, and plan with the `plan-*` skills. Never hand-edit a rendered `BACKLOG.md` or `DONE.md` where a renderer owns it.
- **Generated files are never hand-edited.** `CLAUDE.md` and `.github/copilot-instructions.md` are rendered from `AGENTS.md` (`scripts/render-agent-md.py`). This block is rendered from the org-core source in `global-skills`, and `scripts/check-org-core.py --check` verifies it. To change it, edit the source in `global-skills` and re-render; never edit the copy here.
- **Each check has one home:** a behaviour test on fixtures on the PR (never the real tree, clock or network); a declaration lint in the first gate on the changed files; an audit of living state (robot records, dates, other repos) on a schedule, reported to the operator inbox. Template and shared logic is tested once, where it lives. Detail: the `ci-test-design` skill; in stromy-org, `.claude/rules/test-authoring.md`.
- **Client confidentiality:** never name a client, its end clients, projects or people in anything another client can read.
- **Contract:** `infra-docs/ai/instruction-distribution.md` defines which instructions reach which agent, and the budgets.
<!-- org-core:end -->

## Project Overview

Official-API organic social publishing for Stromy: small provider transports, and
a durable, approval-gated publication ledger on top of them. Built for
ORG-PLAN-285 (the LinkedIn presence & publishing rail) and generalised to Meta
(Facebook Page, Instagram professional) by ORG-PLAN-652 C5a.

**Names.** The distribution, the repository and the canonical CLI are
`social-publish`; the canonical import namespace is `social_publish`. Everything
LinkedIn callers used before the rename keeps working and is tested: the
`linkedin_publish` imports, the `linkedin-publish` CLI command, the
`LINKEDIN_PUBLISH_*` settings, the `linkedin_publish` database schema and its
role names. The old distribution name lives on in the historical tags
(v0.1.0 to v0.11.0). Retire a compatibility path only in a separately
announced breaking release, after consumer evidence supports it.

**Client-neutral, by construction and by rule.** This library never reads
`client-data`, resolves a `client_slug`, parses an Entra claim, or imports
anything that knows what a brand is. It takes resolved data and opaque trusted
subjects. Brand knowledge belongs in the L3 skills, client context in the plugin
layer, and credential resolution in the hosted consumers (`linkedin-mcp`, the
Stromy ticks). A PR that adds a `client_slug` argument to any signature here is
in the wrong repo.

**Nothing is commissioned by code.** Every binding defaults to
`publish_enabled=false` with every capability `unknown`. Capabilities are
enabled only from recorded commissioning receipts of their own shape.

## Commands

```bash
uv sync
uv sync --extra all              # All optional extras
uv run pytest -v
uv run ruff check src/
uv run pyright src/linkedin_publish src/social_publish
uv run social-publish --help     # canonical
uv run linkedin-publish --help   # compatibility alias, same program
```


## Architecture

Two packages in one wheel. `social_publish` is the platform-neutral core and
the Meta adapter; `linkedin_publish` is the LinkedIn adapter, the operator CLI,
the Postgres store and the migrations, and it re-exports the shared core so its
public API is unchanged.

```
social_publish
  canonical · errors · states     the one canonical encoding, failure taxonomy, state table
  approval · rights               scoped approval, trusted C3 import (Ed25519), rights evidence
  model · ledger · dispatch       platform-neutral intent, receipts, the dispatch service
  commissioning · bindings ·      Meta canary grant, bindings, token-expiry evidence
    tokens
  adapters/{meta,linkedin}        provider adapters behind one adapter contract
  postgres                        the Meta tables over the shared schema
  linkedin                        re-export of the supported LinkedIn API

linkedin_publish
  models · urns · errors          the LinkedIn contracts
  auth · media · limits           credentials, bytes, budgets
  adapters/{ugc,rest}             two complete, independent LinkedIn transports
  client · cma                    adapter selection, capability checks, quota; CMA (disabled)
  store · service                 the LinkedIn ledger and its state machine
  postgres · migrations/          the durable implementation (`postgres` extra)
  manifest                        publish manifest v1 + the canonical digest
  cli                             the operator CLI (`social-publish` / `linkedin-publish`)
```

Dependency direction is strictly downward inside each package. Transports never
import a service; a store never imports a client. The core never sends through
another adapter after an uncertain response, and never silently downgrades a
format.

**Database roles.** One schema, `linkedin_publish`, migrated only by the admin
group with `db migrate` (0001 to 0012). `linkedin_publish_runtime` is the job
role; `linkedin_publish_writer` the operator role that alone records approvals;
`linkedin_publish_commissioner` (0006) is limited to the commissioning send
transitions, `consumed_at` and quota. None of these names change with the
distribution rename.

### Invariants — do not relax without re-reading ORG-PLAN-285 and ORG-PLAN-652

1. **The guarantee is "no automatic replay after an ambiguous send"**, not
   exactly-once. Exactly-once across an external API and a database is not
   achievable and must never be claimed in code, docs or a commit message.
2. **`sending` is committed to the database before the HTTP request leaves.** The
   reverse ordering produces duplicate posts. A crash after that point leaves
   `unknown`, and recovery marks it so — never `pending`.
3. **A dead `claimed` lease returns to `pending`; a dead `sending` lease becomes
   `unknown`.** These are not symmetric and must never be collapsed.
4. **The adapter is selected from the trusted binding**, before validation or
   upload. No runtime fallback on 401/403/404/5xx, ever.
5. **A capability is enabled by recorded commissioning evidence of its own
   shape.** A text canary enables `text` and nothing else.
6. **Approval is over a payload digest.** Any change to content, destination,
   schedule, visibility or asset invalidates it.
7. **No upstream body reaches a caller, a log or an export.** LinkedIn echoes
   rejected content; only a sanitized status, provider code and request id
   survive `errors.sanitize_detail`.
8. **A SHA-256 handle is an identifier, not an authorization.** Asset reads pass
   the subject to the injected reader, which decides.
9. **The runtime database role cannot create an approval or rewrite an approved
   payload.** That is enforced by column-level GRANTs in `migrations/0002`, and
   tested by connecting *as that role* — not by a Python guard.
10. **No database transaction spans a provider request** (LinkedIn or Meta).

## Public API

Canonical: `social_publish/__init__.py` (`__all__`), entry points
`DispatchService` and the adapters. LinkedIn compatibility:
`linkedin_publish/__init__.py` (`__all__`), entry points `LinkedInClient`
(transport) and `PublicationService` (durable); `social_publish.linkedin`
re-exports the same objects. `tests/contract/test_distribution.py` pins the
distribution name, both CLI commands and the packaged migrations.

## Development Patterns

- ruff: line-length 120, rules `ASYNC, B, PERF, S, E, F, W, I`
- pyright: strict mode
- Optional dependencies guarded with `try/except` + `DependencyError` (see `exceptions.py`)
- All commits via `/conventional-commit` skill (machine-wide global skill install)

## Testing

```
tests/
  conftest.py
  unit/        # fast, isolated
  contract/    # API stability
  integration/ # end-to-end, may need env vars
```

Markers: `@pytest.mark.unit`, `@pytest.mark.contract`, `@pytest.mark.integration`.

`unit` and `contract` are fully offline: no credential, no database, no network.
The only thing ever faked is HTTP, via a recording `httpx.MockTransport` — so a
test can assert on the exact request that *would* have gone out, and count how
many did. Several tests are counting tests on purpose: "it refused" and "it
refused after posting" look identical from a return value.

`integration` needs a **real** Postgres and skips without
`LINKEDIN_PUBLISH_TEST_DSN`. **A skip is a NOT-RUN, not a pass** — it covers
multi-process compare-and-set, transactional rollback of partial quota
reservations, and role permissions, none of which an in-memory store can prove.

**Never write a test that performs a real LinkedIn or Meta request.** CI makes zero.


## Agent-md rendering

`AGENTS.md` is the only authored agent-instruction file. Regenerate the rest:

```bash
python3 scripts/render-agent-md.py            # CLAUDE.md + .github/copilot-instructions.md
python3 scripts/render-agent-md.py --check    # exit 1 if stale
```

**Never hand-edit** `CLAUDE.md` or `.github/copilot-instructions.md` — they carry a "GENERATED FILE" banner; edits are wiped on next render.

## Commit Standards

- Conventional Commits with gitmoji
- Every commit via the `conventional-commit` skill (machine-wide)
- Co-Authored-By trailer on AI-assisted commits

## Skill Workflow

- **Commits**: `/conventional-commit`
- **Library maintenance**: `/python-library-maintain` (in-satellite — bump version, tag release, refresh AGENTS, sync optional extras)
- **New skills (rare for libs)**: `/skill-creator`
