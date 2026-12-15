#!/usr/bin/env python3
"""Bring every open pull request that is behind its base branch up to date.

Runs after a push to the base branch, or after the Automerge workflow finishes
(its merges are pushes a workflow made, which start no push workflows). For each open pull request on that base
it merges the base into the PR branch with the update-branch API (a merge
update, never a rebase), pinned to the head it read so a concurrent push is
never overwritten.

Skipped and left alone: pull requests from forks, pull requests that are not
behind, pull requests with merge conflicts (or whose mergeability GitHub has not
worked out after a short wait), pull requests carrying a skip label (by default
automerge, which the automerge gate keeps up to date itself, one at a time), and
drafts when drafts are excluded.

When the update is made by the workflow itself, GitHub starts the pull_request
CI run for the new head but holds it as action_required. Those held runs are
approved so CI runs on the updated head. When the caller provides a user
account to make the update instead, CI starts normally and nothing is held.

One pull request's failure never stops the rest. A summary is printed at the
end, and the run fails only when an update or approval went wrong.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from typing import NamedTuple

MERGEABLE_POLLS = 5
MERGEABLE_POLL_SECONDS = 3
HEAD_WAIT_SECONDS = 45
RUN_WAIT_SECONDS = 60
POLL_SECONDS = 5


class Result(NamedTuple):
    number: int
    status: str  # updated | skipped | failed
    detail: str
    new_sha: str = ""


def split_list(raw: str) -> list[str]:
    return [part.strip() for part in raw.replace(";", ",").replace("\n", ",").split(",") if part.strip()]


def truthy(raw: str) -> bool:
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def label_names(pull: dict) -> list[str]:
    return [str(item.get("name") or "") for item in (pull.get("labels") or []) if isinstance(item, dict)]


def is_fork(pull: dict, repo: str) -> bool:
    head_repo = (pull.get("head") or {}).get("repo") or {}
    return str(head_repo.get("full_name") or "") != repo


def pre_skip_reason(pull: dict, repo: str, skip_labels: list[str], include_drafts: bool) -> str:
    """Reason to skip a PR before any further API calls, or empty string."""
    if str(pull.get("state") or "") != "open":
        return "not open"
    if is_fork(pull, repo):
        return "fork"
    if pull.get("draft") and not include_drafts:
        return "draft"
    present = sorted(set(label_names(pull)) & set(skip_labels))
    if present:
        return f"label {present[0]} (left to the automerge gate)" if present[0] == "automerge" else f"label {present[0]}"
    return ""


def conflict_reason(mergeable: object, mergeable_state: str) -> str:
    """Reason to leave a PR alone based on mergeability, or empty string."""
    if mergeable is False or mergeable_state == "dirty":
        return "merge conflict"
    if mergeable is None:
        return "mergeability unknown"
    return ""


def is_stale_head_error(text: str) -> bool:
    return "expected head sha" in text.lower()


def is_conflict_error(text: str) -> bool:
    return "conflict" in text.lower()


def is_workflow_refusal(text: str) -> bool:
    lowered = text.lower()
    return "workflow" in lowered and ("permission" in lowered or "refusing" in lowered)


def held_run_ids(runs: object) -> list[int]:
    """Ids of pull_request runs held as action_required."""
    ids: list[int] = []
    if not isinstance(runs, list):
        return ids
    for item in runs:
        if not isinstance(item, dict) or item.get("event") != "pull_request":
            continue
        if str(item.get("conclusion") or item.get("status") or "") != "action_required":
            continue
        if isinstance(item.get("id"), int):
            ids.append(item["id"])
    return ids


def has_pull_request_run(runs: object) -> bool:
    return isinstance(runs, list) and any(isinstance(r, dict) and r.get("event") == "pull_request" for r in runs)


def summarize(results: list[Result]) -> str:
    lines = []
    for status in ("updated", "skipped", "failed"):
        group = [r for r in results if r.status == status]
        lines.append(f"{status}: {len(group)}")
        for r in group:
            lines.append(f"  #{r.number}: {r.detail}")
    return "\n".join(lines)


def read_event(path: str) -> dict:
    """The triggering event payload, or {} when it cannot be read."""
    if not path:
        return {}
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def resolve_base(env: dict[str, str], event: dict) -> str:
    """Base branch to update PRs against.

    The explicit input wins. A push uses the pushed branch. Any other event
    (workflow_run after the Automerge workflow, which runs on the default branch)
    uses the repository's default branch.
    """
    explicit = env.get("UPDATE_BASE_BRANCH", "").strip()
    if explicit:
        return explicit
    ref = env.get("GITHUB_REF", "")
    if env.get("GITHUB_EVENT_NAME", "") == "push" and ref.startswith("refs/heads/"):
        return ref.removeprefix("refs/heads/")
    default = str((event.get("repository") or {}).get("default_branch") or "")
    if default:
        return default
    return ref.removeprefix("refs/heads/") if ref.startswith("refs/heads/") else ""


# --- GitHub calls -----------------------------------------------------------


def _run(cmd: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, env=env, text=True, capture_output=True, check=False)


def _api_json(path: str, env: dict[str, str]) -> object:
    result = _run(["gh", "api", path], env)
    if result.returncode != 0:
        raise RuntimeError((result.stderr or result.stdout).strip() or f"gh api {path} failed")
    return json.loads(result.stdout or "null")


def open_pulls(repo: str, base: str, env: dict[str, str]) -> list[dict]:
    result = _run(
        ["gh", "api", "--paginate", "--slurp", f"repos/{repo}/pulls?state=open&base={base}&per_page=100"],
        env,
    )
    if result.returncode != 0:
        raise RuntimeError((result.stderr or result.stdout).strip())
    pages = json.loads(result.stdout or "[]")
    return [pull for page in pages for pull in page if isinstance(pull, dict)]


def behind_by(repo: str, base: str, head_sha: str, env: dict[str, str]) -> int:
    data = _api_json(f"repos/{repo}/compare/{base}...{head_sha}", env)
    return int((data or {}).get("behind_by") or 0) if isinstance(data, dict) else 0


def poll_mergeable(repo: str, number: int, env: dict[str, str]) -> dict:
    pull: dict = {}
    for attempt in range(MERGEABLE_POLLS):
        data = _api_json(f"repos/{repo}/pulls/{number}", env)
        pull = data if isinstance(data, dict) else {}
        if pull.get("mergeable") is not None:
            return pull
        if attempt + 1 < MERGEABLE_POLLS:
            time.sleep(MERGEABLE_POLL_SECONDS)
    return pull


def head_sha(repo: str, number: int, env: dict[str, str]) -> str:
    data = _api_json(f"repos/{repo}/pulls/{number}", env)
    return str(((data or {}).get("head") or {}).get("sha") or "") if isinstance(data, dict) else ""


def runs_for_head(repo: str, sha: str, env: dict[str, str]) -> list[dict]:
    data = _api_json(f"repos/{repo}/actions/runs?head_sha={sha}&per_page=100", env)
    runs = (data or {}).get("workflow_runs") if isinstance(data, dict) else None
    return runs if isinstance(runs, list) else []


def update_one(pull: dict, repo: str, base: str, read_env: dict[str, str], update_env: dict[str, str]) -> Result:
    number = int(pull["number"])
    sha = str((pull.get("head") or {}).get("sha") or "")
    if behind_by(repo, base, sha, read_env) <= 0:
        return Result(number, "skipped", "up to date")
    fresh = poll_mergeable(repo, number, read_env)
    if str((fresh.get("head") or {}).get("sha") or sha) != sha:
        return Result(number, "skipped", "head moved; the next run handles it")
    reason = conflict_reason(fresh.get("mergeable"), str(fresh.get("mergeable_state") or ""))
    if reason:
        return Result(number, "skipped", reason)
    result = _run(
        ["gh", "api", "-X", "PUT", f"repos/{repo}/pulls/{number}/update-branch", "-f", f"expected_head_sha={sha}"],
        update_env,
    )
    if result.returncode != 0:
        text = (result.stderr or result.stdout).strip()
        if is_stale_head_error(text):
            return Result(number, "skipped", "head moved; the next run handles it")
        if is_conflict_error(text):
            return Result(number, "skipped", "merge conflict")
        if is_workflow_refusal(text):
            return Result(number, "failed", f"GitHub refused the update because it changes workflow files: {text}")
        return Result(number, "failed", f"update-branch failed: {text}")
    new_sha = sha
    deadline = time.monotonic() + HEAD_WAIT_SECONDS
    while time.monotonic() < deadline:
        new_sha = head_sha(repo, number, read_env) or sha
        if new_sha != sha:
            break
        time.sleep(POLL_SECONDS)
    if new_sha == sha:
        return Result(number, "failed", "update requested but the head did not move")
    return Result(number, "updated", f"{sha[:7]} -> {new_sha[:7]}", new_sha)


def approve_held_runs(updated: list[Result], repo: str, env: dict[str, str]) -> list[Result]:
    """Release the pull_request CI runs GitHub held for the updated heads."""
    out: list[Result] = []
    pending = {r.number: r for r in updated}
    runs_by_pr: dict[int, list[dict]] = {}
    deadline = time.monotonic() + RUN_WAIT_SECONDS
    while pending and time.monotonic() < deadline:
        for number, r in list(pending.items()):
            runs = runs_for_head(repo, r.new_sha, env)
            runs_by_pr[number] = runs
            if has_pull_request_run(runs):
                out.append(_approve(r, runs, repo, env))
                del pending[number]
        if pending:
            time.sleep(POLL_SECONDS)
    for number, r in pending.items():
        out.append(r._replace(detail=r.detail + "; no pull_request CI run appeared"))
    return out


def _approve(r: Result, runs: list[dict], repo: str, env: dict[str, str]) -> Result:
    released = 0
    for run_id in held_run_ids(runs):
        result = _run(["gh", "api", "-X", "POST", f"repos/{repo}/actions/runs/{run_id}/approve"], env)
        if result.returncode != 0:
            text = (result.stderr or result.stdout).strip()
            return r._replace(status="failed", detail=f"{r.detail}; could not approve held CI run {run_id}: {text}")
        released += 1
    return r._replace(detail=f"{r.detail}; released {released} held CI run(s)")


def main() -> int:
    env = os.environ.copy()
    repo = env.get("GITHUB_REPOSITORY", "")
    base = resolve_base(env, read_event(env.get("GITHUB_EVENT_PATH", "")))
    if not repo or not base:
        print("::error::repository or base branch is not known")
        return 1
    skip_labels = split_list(env.get("UPDATE_SKIP_LABELS", "automerge"))
    include_drafts = truthy(env.get("UPDATE_INCLUDE_DRAFTS", "true"))
    user_update = truthy(env.get("UPDATE_AS_USER", "false"))
    update_env = dict(env)
    if user_update and env.get("UPDATE_TOKEN"):
        update_env["GH_TOKEN"] = env["UPDATE_TOKEN"]
    else:
        user_update = False
    print(f"{repo}: updating open PRs behind {base} (drafts {'included' if include_drafts else 'skipped'}, "
          f"skip labels {', '.join(skip_labels) or 'none'}, update as {'user account' if user_update else 'workflow'})")

    results: list[Result] = []
    for pull in open_pulls(repo, base, env):
        number = int(pull.get("number") or 0)
        reason = pre_skip_reason(pull, repo, skip_labels, include_drafts)
        if reason:
            results.append(Result(number, "skipped", reason))
            continue
        try:
            results.append(update_one(pull, repo, base, env, update_env))
        except Exception as exc:  # one PR must not stop the rest
            results.append(Result(number, "failed", f"error: {exc}"))
        print(f"#{number}: {results[-1].status} ({results[-1].detail})")

    updated = [r for r in results if r.status == "updated"]
    others = [r for r in results if r.status != "updated"]
    if updated and not user_update:
        try:
            updated = approve_held_runs(updated, repo, env)
        except Exception as exc:
            updated = [r._replace(status="failed", detail=f"{r.detail}; approval error: {exc}") for r in updated]
    results = sorted(others + updated, key=lambda r: r.number)
    print(summarize(results))
    failed = [r for r in results if r.status == "failed"]
    for r in failed:
        print(f"::warning::#{r.number}: {r.detail}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
