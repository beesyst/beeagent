---
name: beeagent-implement-issue
description: Implement one approved BeeAgent Issue in the exact target worktree and return complete implementation and verification evidence.
---

# BeeAgent approved Issue implementation workflow

## Purpose

Use this workflow when a normalized task contract has been approved and the exact target worktree and branch are available.

This workflow may modify the target repository and run local checks.

Do not:

- work outside the approved task contract;
- perform unrelated refactoring or cleanup;
- create speculative abstractions;
- commit, push, create a PR or merge;
- change project version unless the approved task contract is explicitly release-related.

## Required inputs

Obtain:

- project;
- exact target worktree;
- expected branch;
- base branch;
- normalized approved task contract supplied in the current prompt;
- Issue number or URL as traceability metadata when supplied;
- planning constraints;
- related repository contracts when explicitly supplied.

## Execution authority

A complete normalized approved task contract supplied in the current prompt is sufficient execution authority instead of an Issue. It defines the target worktree, expected branch, Scope, Acceptance Criteria and any explicitly approved amendments or corrections. Issue numbers and URLs are traceability metadata; stale Issue text, old branch references and previous reports do not override the current contract.

Do not fetch, reopen, synchronize or modify remote GitHub Issues or PRs through web, GitHub API, `gh` or connectors unless the user explicitly delegates that separate operation. Remote GitHub inspection is not a prerequisite. Ordinary fixes within approved behavior need no reopened Issue or new iteration. Changes beyond the authorized contract require user approval and an updated task contract from ChatGPT.

Preserve local security, authorization, public contract, exact worktree, Git and mandatory verification gates. Stop for missing execution authority, an incorrect target, an unsafe or incompatible change, or an unapproved requirement; do not stop merely because a remote Issue was not read.

## Working contract

Before proposing or applying a change, read every declared file completely. Keep a file inventory; when another file becomes necessary, add it to the inventory and read it completely before editing it.

Map the work to the supplied current roadmap iteration and stay inside its approved scope. Before editing, determine `low-risk`, `runtime-risk` or `security-sensitive`, then derive required checks from `docs/SDLC.md` and `docs/SECURITY.md`.

Make the smallest complete KISS change. Do not refactor unrelated code, run formatters over unrelated content, remove an existing check without an explicit task-specific reason, or add first-party production/test comments, explanatory docstrings, `TODO`, `FIXME`, `NOTE` or decorative separators. Preserve required license, provenance and security annotations and unrelated existing comments.

Use proportional tests for acceptance criteria and public behavior. Prefer existing test files and helpers; create a file or helper only when demonstrably necessary. Keep client-specific and domain business logic out of BeeAgent core; report explicitly when a requested change belongs to a domain module.

Before reporting completion, inspect the final diff and remove every newly introduced prohibited comment and unrelated formatting change.

## Target safety gate

Before changing files:

1. verify the current working directory;
2. verify the current branch;
3. inspect `git status`;
4. verify that the worktree matches the requested target;
5. identify pre-existing staged, unstaged and untracked changes.

Stop when:

- the path or branch differs from the requested target;
- unrelated pre-existing changes make safe attribution impossible;
- the current approved task contract materially conflicts with `AGENTS.md` or repository contracts.

Do not silently switch branches or substitute another worktree.

## Required reading

Read before implementation:

- `AGENTS.md`;
- the normalized approved task contract supplied in the current prompt;
- the relevant `docs/ROADMAP.md` section;
- `docs/SDLC.md`;
- `docs/SECURITY.md`;
- directly relevant contracts, configuration, implementation and tests.

Read related repository files only when required to verify a public contract.

Do not modify a related repository unless the approved task contract explicitly assigns work to it.

## Change classification

Determine the actual change level:

- `low-risk`;
- `runtime-risk`;
- `security-sensitive`.

Use `docs/SDLC.md` and `docs/SECURITY.md` to derive required checks.

If the actual implementation requires a higher change level than the approved task contract declares, report the mismatch before continuing.

## Implementation

Implement the smallest complete solution satisfying Scope and Acceptance Criteria.

Requirements:

- follow KISS;
- preserve explicit core, module and UI ownership;
- use existing configuration and contracts;
- do not introduce hidden defaults for required behavior;
- do not create a second source of truth;
- do not duplicate existing logic;
- do not hardcode values that belong in an existing contract or configuration;
- follow PEP 8;
- keep runtime messages, logs and data fields in English;
- do not add comments;
- preserve compatibility unless the approved task contract explicitly permits a breaking change;
- keep `pyproject.toml.version` unchanged for ordinary feature, fix, docs and chore work.

When the approved task contract has no dependency change, do not inspect, regenerate, modify or separately validate `uv.lock`. When it explicitly requires a dependency change, allow only the necessary minimal registry lock update and inspect only that relevant diff. Never run or require `uv lock --check`, and do not treat unrelated lock noise as an independent finding.

## Tests and verification

Add or update only tests proportional to the approved task contract.

Select FAST or RELEASE using the canonical test execution policy in `AGENTS.md`. Security checks remain required in either stage when the changed boundary requires them.

Prefer existing test files and helpers.

Do not create a new test file or helper unless the required behavior cannot be covered cleanly in the existing structure.

Run all checks required by the actual change level, including as applicable:

- targeted tests;
- expected entrypoint or smoke scenario;
- logs inspection;
- artifacts inspection;
- configuration and fail-fast validation;
- contract verification;
- SAST;
- SCA;
- DAST;
- IAST;
- fuzzing.

Use `uv run` for Python commands when applicable.

Record exact commands, exit codes, passed, failed, skipped and warnings.

Do not claim a check passed when it was not executed.

## Implementation report

Return one report containing:

1. `Target verification`
2. `Files read`
3. `Change level`
4. `Required checks`
5. `Source of truth`
6. `Core/module/UI boundary`
7. `Changed files`
8. `Acceptance Criteria coverage`
9. `Tests and commands`
10. `Smoke`
11. `Logs`
12. `Artifacts`
13. `Security review`
14. `Dependencies`
15. `Known limitations`
16. `Recommended Conventional Commit`
17. `Version status`

For every substantive correction made during implementation, describe:

- `File`
- `Before`
- `After`
- `Why`

Do not include a diff.

End with:

```text
version not changed
```

unless the approved task contract explicitly requires release versioning.
