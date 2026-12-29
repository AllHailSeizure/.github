# Contributing

These are personal repositories, maintained by one person plus a few automation bots. Outside PRs are welcome; review may be slow, and there is no support SLA.

## Workflow

- Branch off `master` (lowercase). Do not use `main` or `Master`.
- One pull request per change, targeted at `master`.
- Fill in the pull request template. Link an issue with `Closes #N` when there is one.
- A pull request that changes how the repo operates (governance) may not also change anything else; split them.

## Proportionate Codex review

Required CI and branch protection always apply. Use the full current-head
Codex review loop for substantive changes: code, physics or numerical methods,
data handling, test and verification logic, dependencies, workflows,
permissions, repository governance, and releases. Request review on the ready
PR, address findings, test the fix, and request review again after each push.
For repositories with a mandatory Codex status check, that check must pass;
do not bypass it.

Small same-repository documentation-only edits may use a lighter review path
when the entire change is clearly confined to existing non-executable
`README.md` or prose Markdown below `docs/`. Limit this to ten files and 200
changed lines, with a complete textual diff and no additions, deletions,
renames, or mode changes. Do not exempt governance/agent instructions,
security, licenses, releases, tests, scientific reports, benchmarks, or
verification and research documentation. An unclear or mixed change requires
full review. Explicitly requested Codex reviews and unresolved findings still
require the review loop. A review exemption is not a review approval; all
required CI, merge authorization, and branch protection stay intact.

Where Codex review is optional, agents should use these same criteria rather
than mechanically requesting review on every eligible documentation edit.
The review label remains available when the maintainer wants extra scrutiny.

## Branch names

Each bot works only on branches prefixed with its own name, with a trailing slash: `ordo-repositos/`, `strategy-bot/`, `euphrate-keeler/`, and so on. Humans use any other descriptive branch name, and do not use a bot's prefix.

## Labels

Each issue or PR should have one type label and one priority label.

- Type: `bug`, `feat`, `docs`, `refactor`, `tooling`, `test`, `assets`. Use `question` when more information is needed.
- Priority: `P1` (high), `P2` (medium), `P3` (low).

A few repos also have extras, used only where they already mean something: `area:formality` on register-study, and `governance` on hotel-kline-game.

`automerge` is a shared label, not a type or priority. In a repo that has opted into the reusable automerge workflow, adding it to a pull request asks the workflow to squash-merge once required checks are green. Repos without required status checks must not opt in.

There are no status labels. Close a duplicate, invalid, or won't-fix issue with GitHub's close reasons (Duplicate or Not planned). If work is blocked, write `blocked by #N` in the issue instead of adding a label.

The canonical list is [`labels.yml`](labels.yml) in this repository.
