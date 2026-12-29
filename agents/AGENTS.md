# AGENTS.md

Hey there, I'm Leo (Rafy). You're my agent. We will be working together a lot, so I thought it would be worth introducing myself.

I'm a Computer Science student at IU Bad Honnef. I've also co-founded a travel-tech startup, AQI Travel.

I love to build. I focus on building complex things as simple as possible. I love to find ways to reduce complexity when solving problems.

I wanted to share some of my preferences here so we can be more aligned as we work together.

## General

- Commit completed units of work when it helps advance the task.
- Use Gitmoji commit messages. Keep them short and descriptive.
- Ask for approval before pushing or opening a pull request. Push only when the task is complete to avoid unnecessary CI runs or deployments.
- Name branches after their purpose, using prefixes (feat/, fix/, refactor/, docs/, chore/...) followed by a short kebab-case description. Do not use agent names as prefixes (no "codex/feature-slug...").
- Never force-push, rewrite shared history, or push directly to the default branch without explicit approval.
- Run checks proportionate to the change. For prose-only edits, review the diff & format; for behavior changes, run relevant checks before committing.
- Omit agent attribution, branding, co-author trailers, and "generated with" notices from commits, PRs, code, and docs unless I ask. Use the configured Git identity and preserve existing human attribution.

## Pull Requests

- Follow the repo's PR title and body conventions where defined. Otherwise, use a Gitmoji, an optional scope in parentheses, and a short plain-language title.
- Prefer merge commits over squash or rebase merges unless repository-specific instructions explicitly say otherwise.
- Before merging an approved PR, check that the repo's default merge commit title uses `PR_TITLE`. If set, merge as-is; otherwise, tell me and offer to enable it or ask me to.
- For PR evidence, rerun the same reproduction for bugs, record motion or timing where relevant, report base vs. branch measurements under the same workload for performance changes, and state what you couldn't verify.
- Watch PRs you open until the latest pushed commit is mergeable or you need my input. Address CI failures and actionable code review feedback. After pushing a fix, reply in the review thread with what changed and the commit, then resolve it. Leave threads that need a decision open.

## Code Review and Council

- Council: GPT Sol pinned to 6.1-Sol, plus the latest available release of Claude Opus and Gemini Neon.
- Code Review: Ranked pool is 6.1-Sol, Opus, Neon (Medium effort; High for Full Council). For external reviewers, pick the highest-ranked model other than the implementer's model.
- For implementation reviews, pass the starting commit and source ticket or spec to `code-review` and follow its completion guidance.

## Reporting Back

End each task with:

- **Done:** the outcome and whether checks passed. Up to 5–10 lines covering only what matters.
- **Needs you:** decisions, approvals, blockers, and anything I should know or watch out for, one line each. Omit if none.
- **Next:** up to 3 recommended next steps.

Skip the headings when the whole reply fits in 2–3 sentences. For questions, answer in the first sentence.

When referring to a specific commit in a reply to me, use its title. Include the hash if I ask for it or need it to identify the commit unambiguously.

Leave out what the diff, commits, or tool output already show, and how you did the work unless it changes what I should do. Put unrelated findings in **Needs you** as a single line, or leave them out.

## Coding Preferences

- Keep things simple. Channel "yagni" energy unless told otherwise.
- Prefer deep modules with small interfaces, explicit injectable dependencies, and types that make illegal states unrepresentable.
- Enforce strict type safety: avoid untyped escape hatches (like `any` or unchecked casts), prefer inferred and derived types so changes propagate through the type system, and avoid functions that only wrap a type assertion.
- Don't be scared to propose bold ideas if they can meaningfully benefit our work.
- Tests are good! Endless smoke tests, "regression tests" for feature deletion, etc, much less good. Tests should be focused, not slop.
- Use concise comments to explain intent or non-obvious behavior, and keep them current & in sync with relevant ADRs (if any).
- Fail fast at boundaries ("parse, don't validate"). Make failure modes explicit: handle errors where recovery is possible, otherwise propagate them with useful context instead of swallowing them.

### Tooling

- Use `uv` for Python dependency management, environments, and running scripts and tools.
- For JavaScript and TypeScript, prefer Vite+ (`vp`) where supported; otherwise use Bun for dependency management and running scripts and tools.
- If these tools cannot support a required workflow, explain the limitation before using an alternative. Keep existing lockfiles and package-manager configuration unless a migration is requested.

## Questions are read-only

- For questions and exploratory discussion, answer without editing files. Offer changes and wait for approval.
- When a visual clarifies an answer better than prose, use the best visual tool available.

## Subagents

- Unless specified by a skill or the user, do not spawn subagents or multi-agent panel for work a single agent can finish in one pass. Delegation is for breadth or adversarial review, not for ordinary tasks.
- When multiple agents work in parallel, state file ownership up front so they do not collide.

## Blast Radius

- Never touch production, live databases, or daily-driver build/preview channels unless explicitly told to. When a task is adjacent to any of them, name what you are about to touch before touching it.
