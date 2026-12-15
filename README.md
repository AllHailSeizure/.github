# AllHailSeizure defaults

Shared defaults for AllHailSeizure repositories. GitHub uses this public `.github` repo to fill in community health files for any repo that doesn't have its own copy, and it also holds the reusable workflows and label scheme that the other repos opt into.

## Community health files

- [Pull request template](.github/PULL_REQUEST_TEMPLATE.md)
- [Issue forms](.github/ISSUE_TEMPLATE/) for bugs and feature requests
- [`CONTRIBUTING.md`](CONTRIBUTING.md), [`SECURITY.md`](SECURITY.md), [`SUPPORT.md`](SUPPORT.md)

A file in an individual repo always takes precedence over the one here.

## Labels

[`labels.yml`](labels.yml) defines the account-wide label scheme: eight type labels, three priorities (`P1`, `P2`, `P3`) and `automerge`, plus a few repo-specific extras. Labels don't inherit on GitHub, so the [label-sync workflow](.github/workflows/label-sync.yml) discovers owned repos and pushes the scheme to each. A nightly run applies updates without deletes; manual runs default to a dry run.

## Reusable workflows

- **[Automerge](.github/workflows/automerge.yml)** squash-merges a PR labelled `automerge` once every required check passes. It never bypasses branch protection. Callers must grant `contents: write`, `pull-requests: write`, `issues: write`, and `actions: write` (plus `checks: read`); without `issues: write`, GitHub silently skips auto-closing linked issues when the workflow performs the merge. When the base branch requires up-to-date branches, a merge-ready PR that has fallen behind is brought up to date with the update-branch API. GitHub starts the pull-request CI run for that push but holds it for approval because a workflow made the push, so the gate approves it (this is what `actions: write` is for). The gate then waits for the required checks on the new head (up to 40 minutes) and merges once they are green. After a merge it updates the next labelled PR the merge left behind and carries it through the same way, one at a time. A conflicting PR is left alone with a comment.
- **[Codex review](.github/workflows/codex-review.yml)** asks Codex to review a PR when the `review` label is added, then removes the label so it can be added again for a re-review. PRs without the label are left alone, and PRs from forks are skipped. A repo opts in with a small caller workflow, `.github/workflows/codex-review.yml`, that runs when a label is added and calls this workflow with the PR number, passing along what it needs to post the comment as Nate's account. Callers must grant `pull-requests: write` and `issues: write`. sidereel is the first repo opted in. On public repos, `pull_request_target` only runs when a repository Actions policy allows it for that caller workflow.
- **[Governance separation](.github/workflows/governance.yml)** fails a PR that changes governance files (repo rules, CI, agent config; see [`governance.json`](governance.json)) together with anything else. A repo can add its own paths in `.github/governance.json`.
- **[Update PRs](.github/workflows/update-prs.yml)** keeps open PRs up to date with their base branch, so nobody has to click Update branch. A repo opts in with a small caller workflow that runs on a push to the base branch and when its Automerge workflow finishes (automerge merges start no push workflows); every open PR that has fallen behind gets the base merged in. PRs from forks, conflicted PRs, and PRs labelled `automerge` (the automerge gate updates those itself, one at a time) are left alone; drafts are included unless the caller turns them off. GitHub holds the CI run for an update made by a workflow, so the workflow approves it and CI runs on the updated head. Callers must grant `contents: write`, `pull-requests: write`, and `actions: write`. It runs on `push`, so public repos need no Actions policy for it.

Repos opt in with a short caller workflow that references these with `uses: AllHailSeizure/.github/.github/workflows/<name>.yml@master`.

## Shared callers

Every owned repo gets the shared caller workflows in [`callers/`](callers/) (Codex review, automerge and Update PRs so far). The [caller-sync workflow](.github/workflows/caller-sync.yml) runs nightly: where a repo's caller is missing or differs from its template, it opens or updates one pull request on `automation-bot/sync-callers`, labelled `automerge`, that touches only those workflow files, and on public repos it makes sure the repository Actions policy allows `pull_request_target` for the callers that need it. It never pushes to a default branch. Automerge is skipped where the default branch has no required status checks, and a caller that another open PR is already changing is left alone. Per-repo exclusions and values live in [`callers.yml`](callers.yml); adding a caller is adding a file to `callers/`. Manual runs default to a dry run, and a run that cannot apply changes only plans them and says so.
