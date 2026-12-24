---
name: code-review
description: "Review the changes since a fixed point (commit, branch, tag, or merge-base) along two axes: Standards (does the code follow this repo's documented coding standards?) and Spec (does the code match what the originating issue/spec asked for?). Chooses review depth automatically or on request and reports both axes side by side. Use when the user wants to review a branch, a PR, work-in-progress changes, or asks to \"review since X\"."
metadata:
  credits:
    skill: code-review
    author: Matt Pocock
    url: "https://github.com/mattpocock/skills/blob/dc4eb4d7e5e8c7a6720fb10d7823984ad11b49bf/skills/engineering/code-review/SKILL.md"
---

Two-axis review of the changes since a fixed point the user supplies:

- **Standards**: does the code conform to this repo's documented coding standards?
- **Spec**: does the code faithfully implement the originating issue / spec?

Start every reviewer with a fresh context window. When multiple reviewers run, give them the same candidate and keep their reviews independent.

The issue tracker should have been provided to you. If not, tell the user to run `/setup-matt-pocock-skills`.

## Review level

Use an explicit level from the user or approved launch brief. Otherwise,
choose Light or Standard from the completed diff and the implementer's
assessment. For an integration branch, assess the branch as a whole.

- **Light** uses one fresh reviewer for both axes. Prefer the implementer's model or the configured default. Use for bounded changes with clear acceptance criteria and little interaction with shared state.
- **Standard** starts with a fresh combined reviewer using the implementer's model for both axes. It then runs two independent focused reviewers (one for Standards, one for Spec) that both use the same model—the highest-ranked available model in the configured pool other than the implementer's model. Use for stateful, cross-cutting, or uncertain changes, including persistence, offline recovery, or concurrent updates.
- **Deep** uses every available model in the configured pool. Each reviews both axes independently, with extra attention to the highest-risk behavior. Use on explicit request.

Read the applicable agent instructions for the reviewer pool, model preferences,
and default effort. Honor explicit model and effort choices. Check availability,
including support for the requested effort, before delegating.
Report any unavailable requested assignment and mark missing required coverage
as partial. With no model policy or explicit selection, use the harness's
default reviewer for assignments it supports.

## Process

### 1. Pin the fixed point

Whatever the user said is the fixed point (a commit SHA, branch name, tag, `main`, `HEAD~5`, etc.). If they didn't specify one, ask for it.

The diff is `git diff --merge-base <fixed-point>` plus the untracked files (`git ls-files --others --exclude-standard`). List the commits with `git log <fixed-point>..HEAD --oneline`.

For a committed branch or PR, use `git diff <fixed-point>...<head>` and list
commits through that head. For working-tree reviews, scope the diff and
untracked file list to the requested work.

Confirm the fixed point resolves (`git rev-parse <fixed-point>`) and that
the scoped diff or untracked file list is non-empty. Record the base, head,
and any working-tree scope in the reviewer brief. Keep the candidate stable
until the round ends.

### 2. Identify the spec source

Look for the originating spec, in this order:

1. The source ticket or spec supplied by the user or implementation workflow.
2. Issue references in the commit messages (`#123`, `Closes #45`, GitLab `!67`, etc.), fetched via the workflow in the tracker doc.
3. A spec file under `docs/`, `specs/`, or `.scratch/` matching the branch name or feature.
4. If nothing is found, ask the user where the spec is. If they say there isn't one, the **Spec** sub-agent will skip and report "no spec available".

### 3. Identify the standards sources

Search the repo for every file that documents how code should be written. When `CODING_STANDARDS.md` or `CONTRIBUTING.md` exists, it must be on the list.

On top of whatever the repo documents, the Standards axis always carries the **smell baseline** below: a fixed set of Fowler code smells (_Refactoring_, ch.3) that applies even when a repo documents nothing. Two rules bind it:

- **The repo overrides.** A documented repo standard always wins; where it endorses something the baseline would flag, suppress the smell.
- **Always a judgement call.** Each smell is a labelled heuristic ("possible Feature Envy"), never a hard violation. Like any standard here, skip anything tooling already enforces.

Each smell reads *what it is* → *how to fix*; match it against the diff:

- **Mysterious Name**: a function, variable, or type whose name doesn't reveal what it does or holds. → rename it; if no honest name comes, the design's murky.
- **Duplicated Code**: the same logic shape appears in more than one hunk or file in the change. → extract the shared shape, call it from both.
- **Feature Envy**: a method that reaches into another object's data more than its own. → move the method onto the data it envies.
- **Data Clumps**: the same few fields or params keep travelling together (a type wanting to be born). → bundle them into one type, pass that.
- **Primitive Obsession**: a primitive or string standing in for a domain concept that deserves its own type. → give the concept its own small type.
- **Repeated Switches**: the same `switch`/`if`-cascade on the same type recurs across the change. → replace with polymorphism, or one map both sites share.
- **Shotgun Surgery**: one logical change forces scattered edits across many files in the diff. → gather what changes together into one module.
- **Divergent Change**: one file or module is edited for several unrelated reasons. → split so each module changes for one reason.
- **Speculative Generality**: abstraction, parameters, or hooks added for needs the spec doesn't have. → delete it; inline back until a real need shows.
- **Message Chains**: long `a.b().c().d()` navigation the caller shouldn't depend on. → hide the walk behind one method on the first object.
- **Middle Man**: a class or function that mostly just delegates onward. → cut it, call the real target direct.
- **Refused Bequest**: a subclass or implementer that ignores or overrides most of what it inherits. → drop the inheritance, use composition.

### 4. Run the review

Brief each read-only reviewer with the repo path, scope, intent, diff command,
in-scope untracked files, commits, and available check results. Ask them to
read surrounding code and cite file, line, impact, and evidence for each finding.
Require a verdict, a merge-readiness score, and one sentence of reasoning.

| Score | Merge readiness |
| --- | --- |
| 1 | Serious defect or unacceptable risk. Block merge. |
| 2 | Material problems make the change unsafe to merge. |
| 3 | Material concern or verification gap. Hold merge. |
| 4 | Mergeable with minor issues. |
| 5 | Ready. No issues found within scope. |

Keep the candidate fixed across the initial review. Keep findings private
between reviewers. Run independent assignments in a round in parallel where
supported and collect all reports before fixing. For reviewers covering both
axes, give both briefs and ask for results under separate headings.

**Standards sub-agent prompt** should include:

- Both diff commands and the commit list.
- The list of standards-source files you found in step 3, **plus the smell baseline from step 3** pasted in full (the sub-agent has no other access to it).
- The brief: "Report, per file/hunk where relevant, (a) every place the diff violates a documented standard: cite the standard (file + the rule); and (b) any baseline smell you spot: name it and quote the hunk. Distinguish hard violations from judgement calls: documented-standard breaches can be hard, but baseline smells are always judgement calls, and a documented repo standard overrides the baseline. Skip anything tooling enforces. Under 400 words."

**Spec sub-agent prompt** should include:

- Both diff commands and the commit list.
- The path or fetched contents of the spec.
- The brief: "Report: (a) requirements the spec asked for that are missing or partial; (b) behaviour in the diff that wasn't asked for (scope creep); (c) requirements that look implemented but where the implementation looks wrong. Quote the spec line for each finding. Under 400 words."

If the spec is missing, skip the Spec sub-agent and note this in the final report.

### 5. Aggregate

Present the two reports under `## Standards` and `## Spec` headings, verbatim or lightly cleaned. Do **not** merge or rerank findings, because the two axes are deliberately separate (see _Why two axes_).

Verify findings against the code and distinguish actionable issues from nits.
Report the level, models and effort used, each reviewer's verdict and score,
missing coverage, and the total findings and most serious issue within each
axis. Record evidence when you rule out a finding.

### Completion and reruns

The implementation gate requires coverage of the assigned axes and a lowest
returned score of 4/5 or higher on the current candidate. The stricter gate
also requires every requested reviewer to finish and score at least 4/5. Report
missing scores and coverage as gaps. In standalone reviews, report the findings
and gate result.

- **Fix and recheck.** Verify and fix actionable findings. For scores of 3 or
  lower, address the finding or gather evidence before rerunning. After a
  substantive fix, send a fresh, targeted review with the original brief, the
  changes since the last candidate, and evidence for fixes or objections. Ask
  which findings are resolved or open, what regressed, and for a new verdict
  and score.
  Reuse the same reviewer model for each assignment across reruns (only swap
  if that model becomes unavailable). Recheck other assignments in the same
  round if their evidence changed.
- **Stop after 3 total review rounds (1 initial review + up to 2 reruns; the full Standard sequence counts as round 1).**
  Stop sooner if the gate passes with no actionable findings or if there are
  no new changes or evidence. If the gate still fails, report it and leave
  completion pending.
- **Escalate consequential disagreements.** Give the user the evidence and
  decision needed for unresolved findings, including disputed blockers,
  plausible low-confidence concerns with serious impact, and fixes that would
  materially expand scope or risk.

## Why two axes

A change can pass one axis and fail the other:

- Code that follows every standard but implements the wrong thing → **Standards pass, Spec fail.**
- Code that does exactly what the issue asked but breaks the project's conventions → **Spec pass, Standards fail.**

Reporting them separately stops one axis from masking the other.
