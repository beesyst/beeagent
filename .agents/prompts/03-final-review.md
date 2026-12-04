# BeeAgent final review

Use only BeeMCP.

Read:

- `AGENTS.md`
- `.agents/skills/beeagent-review-and-close/SKILL.md`

## Main target

- Project: `beeagent`
- Instruction worktree: `<INSTRUCTION_WORKTREE>`
- Target worktree: `<TARGET_WORKTREE>`
- Expected branch: `<FEATURE_BRANCH>`
- Base branch: `main`
- Mode: `<MODE>`
- Roadmap context: `<ROADMAP_CONTEXT>`

## Approved Issue

```text
<FULL_APPROVED_ISSUE>
```

## Current PR

```text
<CURRENT_PR_OR_NONE>
```

## Implementation and verification evidence

```text
<CURRENT_IMPLEMENTATION_EVIDENCE>
```

## Additional targets

```text
<ADDITIONAL_TARGETS_OR_NONE>
```

Rules:

- Conduct one full read-only review pass.
- Follow the declared `Role`, `Mode` and `Skill` for additional targets.
- The actual manifest, diff, files, templates, static assets, package contents and public contracts take precedence over the Issue, PR and reports.
- Do not modify files or run arbitrary commands. When needed, run only isolated allowlisted BeeMCP test suites under the rules in `AGENTS.md`.
- Do not add optional polish, new requirements or unrelated cleanup.
- Do not require `uv lock --check`.
- Return the result strictly in the format required by the review skill.
