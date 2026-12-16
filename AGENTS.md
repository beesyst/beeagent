# AGENTS.md — BeeAgent repository guidance

## Purpose

This file contains stable repository-wide rules for AI agents working with `beeagent`.

Task-specific requirements belong in the approved Issue or current normalized approved task contract.

Detailed workflows belong in `.agents/skills/`.

Prompts should normally contain only:

- selected workflow;
- exact target information;
- approved Issue or current normalized approved task contract;
- implementation or verification evidence;
- task-specific constraints.

## Instruction precedence

Use this order:

1. Current explicit task instructions and the current user-approved normalized task contract (or approved Issue for planning and review).
2. This `AGENTS.md`.
3. Selected repository skill.
4. Current repository contracts and documentation.
5. Implementation reports and previous comments as supporting evidence only.

The actual target worktree, current files, diff, tests and artifacts take precedence over stale reports.

When instructions materially conflict, stop and report the conflict.

## Agent role separation

Tool, authority and read-only restrictions apply only to the current task and agent.

When producing a prompt for another agent, do not copy the current agent's tool restrictions unless they are explicitly required for that executor.

Planning, prompt-preparation and review tasks may use BeeMCP for repository inspection and isolated tests under the rules below.

Implementation and correction prompts are executed by Copilot or Codex. They must instruct the executor to work in the exact worktree using its available local repository tools. They must not require BeeMCP, an MCP target, review mode or read-only behavior.

## GitHub and execution contract boundary

1. ChatGPT owns remote GitHub Issue/PR context resolution, approved scope normalization, and delivery coordination.
2. Copilot/Codex implementation and correction workflows consume the approved normalized task contract supplied in the current prompt. A complete normalized contract is sufficient execution authority for the defined development scope; no GitHub Issue fetch is required.
3. Implementation and correction executors MUST NOT fetch, reopen, synchronize or modify remote GitHub Issues/PRs through web, GitHub API, `gh` or connectors unless the user explicitly delegates that separate operation.
4. Issue numbers and URLs supplied for traceability are metadata, not instructions for the executor to fetch remote context.
5. The current user-approved normalized contract defines the target worktree, expected branch, Scope, Acceptance Criteria and approved corrections. Stale Issue text, old branch references and previous implementation reports must not override it.
6. Explicitly approved scope amendments supplied in the current task are part of that task's execution contract. Ordinary bug fixes within the approved behavior do not require reopening the Issue or creating a new iteration.
7. Never silently expand the approved behavior. Changes beyond the current authorized contract require user approval and an updated task contract from ChatGPT.
8. Local repository security rules, authorization boundaries, public API contracts and mandatory verification remain enforceable. Stop for an actual unsafe or incompatible change, missing execution authority, incorrect current worktree, or an unapproved requirement, not merely because a remote Issue was not read.
9. Local `git status`, `git diff`, branch verification, tests, build and contract checks remain mandatory where applicable. Remote GitHub inspection is not a prerequisite.
10. GitHub-based independent review, PR preparation and Issue updates remain the responsibility of ChatGPT/user workflows unless explicitly delegated.

For implementation and correction, references below to the approved Issue or current Issue mean the current authorized task contract, including approved amendments or final-review blockers where applicable. BeeMCP planning and review rules retain their existing GitHub context requirements.

## BeeMCP rules

These rules apply only when the current task explicitly selects BeeMCP for planning, prompt preparation or review.

BeeMCP provides read-only access to permitted files, Git manifests and diffs, GitHub context and artifacts. It can run allowlisted local test suites on an isolated source snapshot with no write access to working repositories. BeeMCP provides no repository editing, arbitrary shell or commands, Git write operations, dependency installation or external lab execution.

Available BeeMCP tools:

- `list_projects`;
- `list_worktrees`;
- `get_project_context`;
- `get_review_manifest`;
- `get_review_bundle_page`;
- `get_review_bundle` — compatibility only;
- `read_project_file`;
- `search_project`;
- `get_github_context`;
- `start_test_suite` — start an allowlisted local test suite;
- `get_test_result` — retrieve the job status, exit code and bounded diagnostic summary.

Do not refer to nonexistent tools such as `get_file`.

Use `get_review_manifest` and `get_review_bundle_page` for complete reviews.

Do not repeatedly call `get_review_bundle` expecting pagination.

### GitHub context resolution

When any supplied input contains a supported GitHub Issue or Pull Request URL, call `get_github_context` before interpreting that input.

For an Issue, read and consider:

- title;
- body;
- all Issue comments.

For a Pull Request, read and consider:

- title;
- body;
- all conversation comments;
- reviews;
- inline review comments.

A GitHub URL is an instruction to load its complete available context, not merely a reference to include in the output.

When pasted content and a GitHub URL are supplied together, consider both. If they materially conflict, report the conflict instead of silently choosing one.

Comments are context and do not automatically expand the approved scope. Explicit accepted clarifications may refine the Issue or PR contract.

If mandatory GitHub context is unavailable, incomplete or reported as truncated, return the applicable incomplete-workflow result instead of proceeding from partial context.

### Exact target resolution

Before planning or review:

1. call `list_worktrees`;
2. match the requested worktree by exact `path`;
3. use the returned MCP `target`;
4. call `get_project_context`;
5. verify project, path, branch, HEAD and dirty state.

For review, verify the expected base branch from the complete manifest.

Do not infer a target from a branch name.

Do not substitute the main worktree for a requested feature worktree.

### Complete reading

Repository inspection is incomplete while required data is paginated, truncated or has continuation metadata.

For manifests and diffs, continue with the exact `next_cursor` while `has_more=true`.

For files, continue with the exact `next_line` and `next_column` until both are null.

Read required files listed under `omitted_files` or `related_omitted_files` directly with `read_project_file`.

Treat `truncated=true` as incomplete review data.

Failure to retrieve mandatory MCP data is not a code defect.

When mandatory review inspection cannot be completed, return:

```text
REVIEW INCOMPLETE
```

Do not return `CHANGES REQUIRED` solely because MCP data is incomplete.

## Mandatory reading

Read documents required by the selected skill.

Common documents include:

- `AGENTS.md`;
- approved Issue or current normalized approved task contract;
- relevant `docs/ROADMAP.md` section;
- `docs/SDLC.md`;
- `docs/SECURITY.md`;
- `docs/DEV_GUIDE.md`;
- `README.md`.

When relevant, also read:

- `docs/ARCHITECTURE.md`;
- `docs/SPEC.md`;
- `docs/WEB_UI.md`;
- `docs/product/ui_roadmap.md`;
- `config/beeui.yml`;
- `config/settings.yml`;
- `config/prompts.yml`;
- public domain-module contracts;
- related repository ROADMAPs and public contracts.

ROADMAP status does not prove implementation. Compare it with current code, contracts, tests and artifacts.

## Architecture boundary

Canonical flow:

```text
UI / transport
→ BeeAgent core
→ domain module
→ capability / MCP / n8n / connector
→ external system
```

BeeAgent owns:

- orchestration;
- run and session state;
- configuration loading and validation;
- module registry and runtime;
- artifact lifecycle;
- capability boundaries;
- approvals, authority and policy;
- transport integration;
- product adapters and read-models;
- shared provider execution;
- logs and observability.

Domain modules own:

- domain models and taxonomy;
- classification and business rules;
- duplicate resolution;
- domain fixtures;
- domain summaries and recommendations;
- bounded domain AI contracts.

BeeUI owns:

- generic rendering;
- layout and reusable blocks;
- templates and static assets;
- generic UI session mechanisms.

Do not:

- move domain business rules into BeeAgent core;
- duplicate domain taxonomy when a public module contract exists;
- import private module internals;
- put orchestration or business decisions in templates;
- add BeeAgent- or domain-specific behavior to generic BeeUI components;
- bypass capability, approval or authority boundaries;
- add external mutations outside the explicit approved task scope;
- create a second runtime or source of truth.

## Sources of truth

Use:

- runtime configuration: `config/settings.yml`;
- UI product configuration: `config/beeui.yml`;
- AI prompts: `config/prompts.yml`;
- required setting validation: core settings code;
- runtime evidence: bounded artifacts under `storage/`;
- domain semantics: public module contracts and tested fixtures;
- iteration scope: current approved task contract, or approved Issue aligned with the current ROADMAP for planning and review.

Rules:

- no hidden defaults for required behavior;
- no duplicate source of truth;
- required configuration must fail fast;
- artifacts are evidence, not editable configuration;
- secrets belong only in environment variables;
- query parameters and cookies must not replace product configuration;
- preserve compatibility unless the current approved task contract explicitly allows a breaking change.

## Implementation rules

- Stay inside the current approved task contract; for planning and review, stay inside the approved Issue.
- Prefer the smallest complete solution.
- Follow KISS.
- Do not perform unrelated refactoring.
- Do not add speculative architecture.
- Do not create abstractions without a concrete need.
- Do not duplicate existing logic.
- Do not weaken validation without justification.
- Follow PEP 8.
- Keep logs, runtime messages and data fields in English.
- Keep logs free of secrets and unnecessary customer data.
- Treat external input, configuration and AI output as untrusted.
- Keep read-only, draft-only and execution authority explicit.
- Do not change `pyproject.toml.version` for ordinary work.

## Git safety

- Work only in the specified worktree and current branch.
- Never create, switch, delete, or rename branches or worktrees without explicit user approval.
- Never commit, push, merge, reset, or discard changes without explicit user approval.
- Preserve all existing uncommitted changes.

## Documentation and contracts

Reading documentation does not imply permission or a requirement to edit it.

Documentation changes are not mandatory for every Issue, iteration or implementation.

Edit only the owning document when an approved change makes its current content materially incorrect or incomplete.

Rules:

- Do not update documentation merely because code, tests, configuration or an iteration changed.
- Do not rewrite, reorganize, reformat or synchronize unaffected documentation.
- Do not append iteration history, implementation summaries, test results or PR evidence to normative documents.
- Do not modify ROADMAP status or historical iterations unless explicitly required by the approved task or delivery workflow.
- Do not modify `docs/SECURITY.md`, `docs/SDLC.md`, `AGENTS.md` or `.agents/` unless their actual policies, instructions or workflows require an approved change.
- Do not introduce or modify public APIs, schemas, protocols, configuration contracts or security boundaries solely for documentation consistency.
- When an approved implementation materially changes a public contract, update only its owning documentation and directly affected contract tests.
- Preserve unrelated existing documentation and uncommitted changes.
- Record implementation details, commands, verification results and delivery evidence in the Issue or PR rather than unrelated documents.
- When no documentation update is necessary, leave documentation untouched and report `Documentation: no change required`.

When public data fields change:

- identify the source of truth;
- document compatibility impact;
- preserve existing fields when required;
- update contract tests.

## Markdown formatting

For Markdown documentation, use one logical prose paragraph per physical line.

Rules:

- one prose paragraph = one physical line;
- one list item = one physical line;
- do not hard-wrap prose at 80/88/100/120 columns;
- keep line breaks only when they are structurally meaningful;
- preserve headings, blank-line paragraph boundaries, lists, tables, blockquotes, fenced code blocks, Mermaid, YAML/TOML/JSON/shell/Python examples and other structured Markdown;
- do not reflow or wrap prose automatically;
- when editing existing Markdown, preserve this formatting policy in changed sections.

Example:

```text
Wrong:
Sibling repositories are needed only when changing BeeDrill, BeeSDK or related
source together.

Correct:
Sibling repositories are needed only when changing BeeDrill, BeeSDK or related source together.
```

## Verification

Do not run, request or require `uv lock --check` or any dedicated lockfile validation.

Determine the change level from `docs/SDLC.md` and `docs/SECURITY.md`:

- `low-risk`;
- `runtime-risk`;
- `security-sensitive`.

Run checks proportional to the change.

### FAST and RELEASE

Select the test stage by delivery status and select required checks by the actual changed boundary and risk level.

**FAST is the default during implementation and correction cycles.** Run only tests that cover changed contracts, behavior, failure cases and affected integration boundaries. Include relevant positive, negative and security cases. For Web/UI behavior, run focused HTTP or browser smoke when needed to prove the behavior. Do not run each repository's full pytest suite after every correction, and do not repeat an unchanged test set. After a failure, diagnose and fix it, then rerun the affected checks; expand verification only when evidence shows the current scope is insufficient. Always inspect the changed-file inventory and run `git diff --check`.

FAST does not waive security checks for affected boundaries. For security-sensitive changes, verify the relevant authorization, refusal, provenance, secrets, budgets, cleanup, rollback or recovery cases in FAST and RELEASE as applicable. Select SAST, SCA, DAST, IAST or fuzzing only when required by the risk and changed boundary.

**RELEASE is the final integrated readiness gate** after related changes are complete and all affected repositories are ready for PR. Run the full required suites for affected repositories, relevant browser E2E, security regressions, builds and compatibility checks. A prior PASS does not cover later changes to the tested contract. After a later correction, rerun affected checks and refresh the RELEASE evidence required for readiness.

Hosted CI remains required before merge. Do not mark a PR ready to merge while required local or hosted checks are missing or failing.

This BeeMCP-specific rule does not replace the FAST/RELEASE checks for implementation and correction work. ChatGPT may independently run BeeMCP tests when needed for diagnosis, regression checks or final review; it does not run them automatically on every request. Before starting, verify the exact `target` and that the `suite` is available and allowlisted for it. Follow security restrictions and required confirmations. If no suitable suite is available, report the limitation and give the exact command for local verification.

When evaluating verification evidence:

- name the supplied command;
- distinguish tests run directly through BeeMCP from results supplied by the user or another agent and from inspected code;
- verify that required scenarios are covered;
- treat a passing suite as evidence only for the scenarios it covers.

Missing verification is a blocker only when required by the Issue, SDLC or security rules.

## Security

- Never expose secrets, tokens, passwords or complete environment dumps.
- Do not persist raw `.eml`, raw MIME, attachment bytes or unrestricted external payloads without explicit security-reviewed scope.
- Validate user-controlled identifiers and paths.
- Keep artifact access allowlisted and bounded.
- Preserve server-side authority enforcement.
- Do not introduce external mutations through read-only routes.
- AI output must not create execution authority by itself.
- Preserve deterministic and manual-review fallback paths.
- Keep output escaping enabled.
- Treat cookie and query values as untrusted.

## Review rules

Review the exact requested target relative to the declared base branch.

Inspect:

- committed changes;
- staged changes;
- unstaged changes;
- untracked files;
- deleted and renamed files;
- complete changed-file contents;
- relevant unchanged contracts;
- supplied verification evidence.

Prioritize blockers that affect the current Issue:

- unmet acceptance criteria;
- incorrect or unsafe behavior;
- security or authority violations;
- architecture ownership violations;
- conflicting sources of truth;
- missing fail-fast validation;
- incompatible public contracts;
- missing required verification;
- unrelated changes entering the PR;
- unintended dependency or version changes;
- documentation contradicting public behavior.

Do not make blockers from:

- optional polish;
- personal naming preferences;
- speculative architecture;
- unrelated cleanup;
- requirements absent from the Issue.

Perform one complete review pass and consolidate all real blockers.

Use:

- `.agents/skills/beeagent-plan-iteration/SKILL.md` for planning;
- `.agents/skills/beeagent-review-and-close/SKILL.md` for review and PR preparation.

## Required implementation evidence

The implementation report should contain:

1. files read;
2. change level;
3. source of truth;
4. architecture-boundary assessment;
5. changed files;
6. exact test commands and results;
7. required smoke results;
8. logs and artifacts inspected;
9. security review;
10. known limitations;
11. confirmation:

```text
version not changed
```

Narrative claims do not replace exact verification evidence.
