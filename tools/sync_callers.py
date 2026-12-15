#!/usr/bin/env python3
"""Keep every owned repository opted in to the shared workflow callers.

Callers are the templates in callers/ and the per-repo settings are in
callers.yml. For each owned, non-fork, non-archived, non-empty repository
(the .github repo excluded) this works out which callers are missing or
differ from their template, and on public repositories whether the
repository Actions policy allows pull_request_target for the callers that
use it.

Applying opens or updates one pull request per repository on a stable
branch, labelled automerge, that touches only those workflow files. It never
pushes to the default branch and never opens a second pull request. Policies
are created or extended to cover the shared callers; they are never widened
to other files.

Dry-run by default. Scheduled Actions runs always apply.

Usage:
  python3 tools/sync_callers.py --dry-run
  python3 tools/sync_callers.py --dry-run --repo sidereel
  python3 tools/sync_callers.py --apply
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import subprocess
import sys
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

try:
    import yaml
except ImportError:
    sys.exit("This script needs PyYAML. Install it with: pip install pyyaml")

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = ROOT / "callers.yml"
DEFAULT_CALLERS_DIR = ROOT / "callers"
DOT_GITHUB_REPO = ".github"
WORKFLOWS_DIR = ".github/workflows"
PLACEHOLDER = re.compile(r"(?<!\$)\{\{\s*([A-Za-z0-9_]+)\s*\}\}")
NEEDS_REQUIRED_CHECKS = {"automerge.yml"}
RAW_PARAMS = {"default_branch"}  # rendered as written, not quoted


class ApiError(RuntimeError):
    def __init__(self, status: int | None, message: str) -> None:
        super().__init__(message)
        self.status = status


# ---------------------------------------------------------------- config


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    env_dry = os.environ.get("DRY_RUN", "true").lower() not in ("false", "0", "no")
    env_repos = [r.strip() for r in os.environ.get("REPOS", "").split(",") if r.strip()]
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", dest="dry_run", action="store_true", help="Plan changes without applying them (default)")
    mode.add_argument("--apply", dest="dry_run", action="store_false", help="Open or update pull requests and policies")
    parser.set_defaults(dry_run=env_dry)
    parser.add_argument("--repo", action="append", dest="repo_flags", default=None, help="Limit to one repo (repeatable)")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--callers-dir", type=Path, default=DEFAULT_CALLERS_DIR)
    args = parser.parse_args(argv)
    names: list[str] = []
    for name in env_repos + (args.repo_flags or []):
        if name not in names:
            names.append(name)
    args.repos = names or None
    return args


def resolve_access(limited: bool, dry_run: bool) -> tuple[bool, str]:
    """Without the sync secret an applying run plans read-only and applies nothing (still a success)."""
    if limited and not dry_run:
        return True, "CALLER_SYNC_TOKEN is not set, so nothing was applied. This run only planned, with read-only access."
    return dry_run, ""


def resolve_dry_run(event_name: str | None, dry_run: bool) -> bool:
    """Scheduled runs always apply."""
    if (event_name or "").lower() == "schedule":
        return False
    return dry_run


def load_config(path: Path) -> dict[str, Any]:
    data = yaml.safe_load(path.read_text()) or {}
    for key in ("owner", "branch", "pr_label", "pr_title"):
        if not data.get(key):
            raise SystemExit(f"{path} must define {key}")
    data.setdefault("policy_events", ["pull_request_target", "workflow_run", "workflow_call"])
    repos = data.get("repos") or {}
    for name, cfg in list(repos.items()):
        cfg = dict(cfg or {})
        cfg["exclude"] = list(cfg.get("exclude") or [])
        cfg["params"] = dict(cfg.get("params") or {})
        repos[name] = cfg
    data["repos"] = repos
    return data


def repo_settings(config: dict[str, Any], repo: str) -> dict[str, Any]:
    return (config.get("repos") or {}).get(repo) or {"exclude": [], "params": {}}


def workflow_triggers(text: str) -> set[str]:
    """Event names in a workflow's on: block (PyYAML reads the key on as True)."""
    try:
        data = yaml.safe_load(text) or {}
    except yaml.YAMLError:
        return set()
    if not isinstance(data, dict):
        return set()
    on = data.get("on", data.get(True))
    if isinstance(on, str):
        return {on}
    if isinstance(on, list):
        return {str(x) for x in on}
    if isinstance(on, dict):
        return {str(k) for k in on}
    return set()


@dataclass
class Caller:
    file: str
    template: str
    params: list[str]
    pull_request_target: bool

    @property
    def path(self) -> str:
        return f"{WORKFLOWS_DIR}/{self.file}"


def load_callers(directory: Path) -> list[Caller]:
    callers: list[Caller] = []
    for item in sorted(directory.glob("*.yml")) + sorted(directory.glob("*.yaml")):
        text = item.read_text()
        params: list[str] = []
        for name in PLACEHOLDER.findall(text):
            if name not in params:
                params.append(name)
        probe = PLACEHOLDER.sub("x", text)
        callers.append(Caller(item.name, text, params, "pull_request_target" in workflow_triggers(probe)))
    if not callers:
        raise SystemExit(f"no caller templates in {directory}")
    return callers


# ---------------------------------------------------------------- rendering


def normalise(text: str | None) -> str | None:
    if text is None:
        return None
    return text.replace("\r\n", "\n").rstrip("\n") + "\n"


def render(template: str, values: dict[str, list[str]]) -> str:
    out: list[str] = []
    for line in template.splitlines():
        whole = re.fullmatch(r"(\s*)\{\{\s*([A-Za-z0-9_]+)\s*\}\}\s*", line)
        if whole:
            indent, name = whole.groups()
            out.extend(f"{indent}{value}" for value in values[name])
            continue
        out.append(PLACEHOLDER.sub(lambda m: _inline(m.group(1), values[m.group(1)]), line))
    return normalise("\n".join(out)) or ""


def _inline(name: str, items: list[str]) -> str:
    if name in RAW_PARAMS:
        return ", ".join(items)
    return ", ".join(json.dumps(v) for v in items)


def split_checks(raw: str) -> list[str]:
    """Split like the automerge gate: commas, semicolons and newlines, but not inside parentheses."""
    items: list[str] = []
    buf = ""
    depth = 0
    for ch in raw or "":
        if ch == "(":
            depth += 1
        elif ch == ")" and depth:
            depth -= 1
        if ch in ",;\n" and depth == 0:
            if buf.strip():
                items.append(buf.strip())
            buf = ""
            continue
        buf += ch
    if buf.strip():
        items.append(buf.strip())
    return items


def _as_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    return [str(v) for v in value]


def extract_ci_workflows(text: str) -> list[str]:
    data = yaml.safe_load(text) or {}
    on = data.get("on", data.get(True)) if isinstance(data, dict) else None
    if isinstance(on, dict):
        return _as_list((on.get("workflow_run") or {}).get("workflows"))
    return []


def extract_required_checks(text: str) -> list[str]:
    data = yaml.safe_load(text) or {}
    for job in ((data.get("jobs") or {}) if isinstance(data, dict) else {}).values():
        raw = ((job or {}).get("with") or {}).get("required_checks")
        if raw:
            return split_checks(str(raw))
    return []


EXTRACTORS: dict[str, Callable[[str], list[str]]] = {
    "ci_workflows": extract_ci_workflows,
    "required_checks": extract_required_checks,
}


# ---------------------------------------------------------------- planning


@dataclass
class RepoState:
    name: str
    private: bool
    default_branch: str
    files: dict[str, str | None]  # caller path -> current text on the default branch, None if absent
    detected: dict[str, list[str]] = field(default_factory=dict)
    policies: list[dict[str, Any]] | None = None  # None: could not read
    open_pr: dict[str, Any] | None = None
    pr_files: dict[str, str | None] = field(default_factory=dict)  # path -> text on the sync branch
    pr_paths: list[str] = field(default_factory=list)  # files the open sync PR changes
    other_prs: dict[str, int] = field(default_factory=dict)  # caller path -> another open PR changing it


@dataclass
class FilePlan:
    caller: str
    path: str
    status: str  # ok, missing, outdated, excluded, skipped, pending
    reason: str = ""
    desired: str | None = None

    @property
    def needs_change(self) -> bool:
        return self.status in ("missing", "outdated")


def resolve_values(caller: Caller, settings: dict[str, Any], current: str | None, detected: dict[str, list[str]], default_branch: str = "master") -> tuple[dict[str, list[str]], list[str]]:
    overrides = (settings.get("params") or {}).get(caller.file) or {}
    values: dict[str, list[str]] = {}
    missing: list[str] = []
    for name in caller.params:
        if name == "default_branch" and name not in overrides:
            values[name] = [default_branch]
            continue
        found = _as_list(overrides.get(name)) if name in overrides else []
        if not found and current is not None and name in EXTRACTORS:
            try:
                found = EXTRACTORS[name](current)
            except yaml.YAMLError:
                found = []
        if not found:
            found = list(detected.get(name) or [])
        if found:
            values[name] = found
        else:
            missing.append(name)
    return values, missing


def plan_files(callers: list[Caller], config: dict[str, Any], state: RepoState) -> list[FilePlan]:
    settings = repo_settings(config, state.name)
    plans: list[FilePlan] = []
    for caller in callers:
        current = state.files.get(caller.path)
        if caller.file in settings.get("exclude", []):
            plans.append(FilePlan(caller.file, caller.path, "excluded", "excluded in callers.yml"))
            continue
        overrides = (settings.get("params") or {}).get(caller.file) or {}
        if (
            caller.file in NEEDS_REQUIRED_CHECKS
            and "required_checks" in state.detected
            and not state.detected["required_checks"]
            and not overrides.get("required_checks")
        ):
            plans.append(FilePlan(caller.file, caller.path, "skipped", "no required status checks on the default branch"))
            continue
        values, missing = resolve_values(caller, settings, current, state.detected, state.default_branch)
        if missing:
            if "required_checks" in missing and caller.file in NEEDS_REQUIRED_CHECKS:
                reason = "no required status checks on the default branch"
            else:
                reason = f"no value for {', '.join(missing)} (set it in callers.yml)"
            plans.append(FilePlan(caller.file, caller.path, "skipped", reason))
            continue
        desired = render(caller.template, values)
        other = state.other_prs.get(caller.path)
        if other and normalise(current) != desired:
            plans.append(FilePlan(caller.file, caller.path, "pending", f"open PR #{other} already changes it"))
            continue
        if current is None:
            plans.append(FilePlan(caller.file, caller.path, "missing", desired=desired))
        elif normalise(current) != desired:
            plans.append(FilePlan(caller.file, caller.path, "outdated", desired=desired))
        else:
            plans.append(FilePlan(caller.file, caller.path, "ok", desired=desired))
    return plans


@dataclass
class PolicyPlan:
    action: str  # none, create, update, unknown, not-needed
    detail: str = ""
    policy_id: int | None = None
    body: dict[str, Any] | None = None


def _policy_paths(policy: dict[str, Any]) -> list[str] | None:
    """Paths the policy targets; None means every workflow."""
    include = (((policy.get("conditions") or {}).get("workflow_path") or {}).get("include"))
    if not include:
        return None
    return list(include)


def _allows_prt(policy: dict[str, Any]) -> bool:
    if policy.get("target") != "actions" or policy.get("enforcement") != "active":
        return False
    for rule in policy.get("rules") or []:
        if rule.get("type") == "restrict_action_events":
            if "pull_request_target" in ((rule.get("parameters") or {}).get("allowed_events") or []):
                return True
    return False


def plan_policy(callers: list[Caller], files: list[FilePlan], state: RepoState, events: list[str]) -> PolicyPlan:
    if state.private:
        return PolicyPlan("not-needed", "private repo")
    prt = {c.path for c in callers if c.pull_request_target}
    needed = sorted(f.path for f in files if f.path in prt and f.status in ("ok", "missing", "outdated", "pending"))
    if not needed:
        return PolicyPlan("not-needed", "no caller here uses pull_request_target")
    if state.policies is None:
        return PolicyPlan("unknown", "skipped: no access to repository Actions policies")
    covered: set[str] = set()
    for policy in state.policies:
        if not _allows_prt(policy):
            continue
        paths = _policy_paths(policy)
        if paths is None:
            return PolicyPlan("none", f"policy {policy.get('id')} allows pull_request_target for every workflow")
        covered.update(paths)
    missing = [p for p in needed if p not in covered]
    if not missing:
        return PolicyPlan("none", "policy covers " + ", ".join(Path(p).name for p in needed))
    ours = [p for p in state.policies if _allows_prt(p) and set(_policy_paths(p) or []) & prt]
    if ours:
        policy = ours[0]
        include = list(_policy_paths(policy) or []) + missing
        exclude = list((((policy.get("conditions") or {}).get("workflow_path") or {}).get("exclude")) or [])
        body = {
            "name": policy.get("name"),
            "target": "actions",
            "enforcement": policy.get("enforcement", "active"),
            "conditions": {"workflow_path": {"include": include, "exclude": exclude}},
            "rules": policy.get("rules"),
        }
        return PolicyPlan("update", f"add {', '.join(Path(p).name for p in missing)} to policy {policy.get('id')}", policy.get("id"), body)
    names = " and ".join(Path(p).name for p in needed)
    body = {
        "name": f"Allow pull_request_target for {names}",
        "target": "actions",
        "enforcement": "active",
        "conditions": {"workflow_path": {"include": needed, "exclude": []}},
        "rules": [{"type": "restrict_action_events", "parameters": {"allowed_events": list(events)}}],
    }
    return PolicyPlan("create", f"create a policy for {names}", None, body)


@dataclass
class PrPlan:
    action: str  # none, open, update, label, stale
    detail: str = ""
    changes: dict[str, str] = field(default_factory=dict)


def plan_pr(files: list[FilePlan], state: RepoState, label: str) -> PrPlan:
    changes = {f.path: f.desired or "" for f in files if f.needs_change}
    pr = state.open_pr
    if not changes:
        if pr:
            return PrPlan("stale", f"open sync PR #{pr.get('number')} is no longer needed (left open)")
        return PrPlan("none", "callers up to date")
    if pr:
        same_paths = sorted(state.pr_paths) == sorted(changes)
        same_text = all(normalise(state.pr_files.get(p)) == text for p, text in changes.items())
        if same_paths and same_text:
            labels = [l.get("name") for l in pr.get("labels") or []]
            if label not in labels:
                return PrPlan("label", f"sync PR #{pr.get('number')} is correct; add the {label} label", changes)
            return PrPlan("none", f"sync PR #{pr.get('number')} already has these changes", changes)
        return PrPlan("update", f"update sync PR #{pr.get('number')}", changes)
    return PrPlan("open", "open a sync PR", changes)


@dataclass
class RepoReport:
    repo: str
    private: bool
    files: list[FilePlan]
    policy: PolicyPlan
    pr: PrPlan
    result: str = ""


def plan_repo(callers: list[Caller], config: dict[str, Any], state: RepoState) -> RepoReport:
    files = plan_files(callers, config, state)
    policy = plan_policy(callers, files, state, config["policy_events"])
    pr = plan_pr(files, state, config["pr_label"])
    return RepoReport(state.name, state.private, files, policy, pr)


# ---------------------------------------------------------------- discovery


def discover_repos(owner: str, payload: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[tuple[str, str]]]:
    """Return (targets, skipped) from a repo listing."""
    targets: list[dict[str, Any]] = []
    skipped: list[tuple[str, str]] = []
    seen: set[str] = set()
    for item in payload:
        if not isinstance(item, dict):
            continue
        name = item.get("name") or ""
        if not name or name in seen:
            continue
        seen.add(name)
        login = (item.get("owner") or {}).get("login")
        if login and login != owner:
            continue
        if name == DOT_GITHUB_REPO:
            continue
        if item.get("fork"):
            skipped.append((name, "fork"))
        elif item.get("archived"):
            skipped.append((name, "archived"))
        elif not item.get("size"):
            skipped.append((name, "empty"))
        else:
            targets.append(item)
    return targets, skipped


# ---------------------------------------------------------------- GitHub API


def _status(text: str) -> int | None:
    match = re.search(r"\(HTTP (\d{3})\)", text) or re.search(r"HTTP(?:/[0-9.]+)?\s+([1-5]\d\d)\b", text)
    return int(match.group(1)) if match else None


def api(method: str, path: str, body: dict[str, Any] | None = None, paginate: bool = False) -> Any:
    cmd = ["gh", "api", "--method", method, "-H", "X-GitHub-Api-Version: 2026-03-10"]
    if paginate:
        cmd += ["--paginate", "--slurp"]
    cmd.append(path)
    if body is not None:
        cmd += ["--input", "-"]
    result = subprocess.run(cmd, input=json.dumps(body) if body is not None else None, text=True, capture_output=True, check=False)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise ApiError(_status(detail + "\n" + result.stdout), f"{method} {path}: {detail}")
    if not result.stdout.strip():
        return None
    data = json.loads(result.stdout)
    if paginate and isinstance(data, list) and all(isinstance(p, list) for p in data):
        data = [x for page in data for x in page]
    return data


def get_file(owner: str, repo: str, path: str, ref: str) -> str | None:
    try:
        data = api("GET", f"repos/{owner}/{repo}/contents/{path}?ref={urllib.parse.quote(ref, safe='')}")
    except ApiError as exc:
        if exc.status == 404:
            return None
        raise
    if not isinstance(data, dict) or data.get("type") != "file":
        return None
    return base64.b64decode(data.get("content") or "").decode("utf-8")


def list_repos(owner: str, limited: bool) -> list[dict[str, Any]]:
    if limited:
        return api("GET", f"users/{owner}/repos?type=owner&per_page=100", paginate=True) or []
    return api("GET", "user/repos?affiliation=owner&per_page=100", paginate=True) or []


def detect_required_checks(owner: str, repo: str, branch: str) -> list[str]:
    checks: list[str] = []
    ref = urllib.parse.quote(branch, safe="")
    try:
        rules = api("GET", f"repos/{owner}/{repo}/rules/branches/{ref}", paginate=True) or []
    except ApiError:
        rules = []
    for rule in rules:
        if rule.get("type") == "required_status_checks":
            for item in (rule.get("parameters") or {}).get("required_status_checks") or []:
                if item.get("context") and item["context"] not in checks:
                    checks.append(item["context"])
    try:
        info = api("GET", f"repos/{owner}/{repo}/branches/{ref}") or {}
        for ctx in (((info.get("protection") or {}).get("required_status_checks") or {}).get("contexts") or []):
            if ctx not in checks:
                checks.append(ctx)
    except ApiError:
        pass
    return checks


def _job_title(job_id: str, job: Any) -> str:
    title = str((job or {}).get("name") or job_id) if isinstance(job, dict) else str(job_id)
    return title.split("$" + "{{")[0].strip()


def pick_ci_workflows(workflows: dict[str, str], checks: list[str], skip: set[str]) -> list[str]:
    """Names of the workflows that produce the required checks (else every pull_request workflow)."""
    matched: list[str] = []
    fallback: list[str] = []
    for path, text in sorted(workflows.items()):
        if Path(path).name in skip:
            continue
        try:
            data = yaml.safe_load(text) or {}
        except yaml.YAMLError:
            continue
        if not isinstance(data, dict):
            continue
        name = str(data.get("name") or path)
        if "pull_request" in workflow_triggers(text) and name not in fallback:
            fallback.append(name)
        for job_id, job in (data.get("jobs") or {}).items():
            title = _job_title(job_id, job)
            if title and any(c == title or c.startswith(title + " (") or c.endswith(" / " + title) for c in checks):
                if name not in matched:
                    matched.append(name)
                break
    return matched or fallback


def fetch_state(owner: str, item: dict[str, Any], callers: list[Caller], config: dict[str, Any], limited: bool) -> RepoState:
    repo = item["name"]
    branch = item.get("default_branch") or "master"
    ref = urllib.parse.quote(branch, safe="")
    files = {c.path: get_file(owner, repo, c.path, branch) for c in callers}
    state = RepoState(repo, bool(item.get("private")), branch, files)
    settings = repo_settings(config, repo)
    active = [c for c in callers if c.file not in settings.get("exclude", [])]
    gated = [c for c in active if c.file in NEEDS_REQUIRED_CHECKS]
    wants_detect = [c for c in active if files.get(c.path) is None and {"required_checks", "ci_workflows"} & set(c.params)]
    if gated or wants_detect:
        checks = detect_required_checks(owner, repo, branch)
        state.detected["required_checks"] = checks
        if checks and wants_detect:
            try:
                listing = api("GET", f"repos/{owner}/{repo}/contents/{WORKFLOWS_DIR}?ref={ref}") or []
            except ApiError as exc:
                if exc.status != 404:
                    raise
                listing = []
            texts = {}
            for entry in listing:
                if entry.get("type") == "file" and entry.get("name", "").endswith((".yml", ".yaml")):
                    texts[entry["path"]] = get_file(owner, repo, entry["path"], branch) or ""
            state.detected["ci_workflows"] = pick_ci_workflows(texts, checks, {c.file for c in callers})
    if not state.private:
        try:
            summaries = (api("GET", f"repos/{owner}/{repo}/actions/policies?has_parents=false&per_page=100") or {}).get("policies") or []
            state.policies = [api("GET", f"repos/{owner}/{repo}/actions/policies/{p['id']}") for p in summaries]
        except ApiError as exc:
            if exc.status in (401, 403, 404):
                state.policies = None
            else:
                raise
    caller_paths = {c.path for c in callers}
    open_prs = api("GET", f"repos/{owner}/{repo}/pulls?state=open&per_page=100", paginate=True) or []
    prs = [p for p in open_prs if (p.get("head") or {}).get("ref") == config["branch"] and ((p.get("head") or {}).get("repo") or {}).get("full_name") == f"{owner}/{repo}"]
    for other in open_prs:
        if other in prs:
            continue
        for f in api("GET", f"repos/{owner}/{repo}/pulls/{other['number']}/files?per_page=100") or []:
            if f.get("filename") in caller_paths:
                state.other_prs.setdefault(f["filename"], other["number"])
    if prs:
        state.open_pr = prs[0]
        changed = api("GET", f"repos/{owner}/{repo}/pulls/{prs[0]['number']}/files?per_page=100", paginate=True) or []
        state.pr_paths = [f["filename"] for f in changed]
        for c in callers:
            state.pr_files[c.path] = get_file(owner, repo, c.path, config["branch"])
    return state


# ---------------------------------------------------------------- applying


def pr_body(report: RepoReport) -> str:
    lines = ["Brings the shared workflow callers from AllHailSeizure/.github up to date.", ""]
    for f in report.files:
        if f.needs_change:
            verb = "Add" if f.status == "missing" else "Update"
            lines.append(f"- {verb} {f.path}")
    lines += ["", "Opened by the caller-sync workflow in AllHailSeizure/.github. Governance only."]
    return "\n".join(lines)


def apply_report(owner: str, config: dict[str, Any], report: RepoReport, state: RepoState) -> list[str]:
    done: list[str] = []
    repo = report.repo
    if report.policy.action == "create":
        created = api("POST", f"repos/{owner}/{repo}/actions/policies", report.policy.body)
        done.append(f"created policy {(created or {}).get('id')}")
    elif report.policy.action == "update":
        api("PUT", f"repos/{owner}/{repo}/actions/policies/{report.policy.policy_id}", report.policy.body)
        done.append(f"updated policy {report.policy.policy_id}")

    pr = report.pr
    if pr.action in ("open", "update"):
        branch = config["branch"]
        base = api("GET", f"repos/{owner}/{repo}/git/ref/heads/{urllib.parse.quote(state.default_branch, safe='')}")
        base_sha = base["object"]["sha"]
        base_commit = api("GET", f"repos/{owner}/{repo}/git/commits/{base_sha}")
        tree = api("POST", f"repos/{owner}/{repo}/git/trees", {
            "base_tree": base_commit["tree"]["sha"],
            "tree": [{"path": p, "mode": "100644", "type": "blob", "content": t} for p, t in sorted(pr.changes.items())],
        })
        commit = api("POST", f"repos/{owner}/{repo}/git/commits", {
            "message": config["pr_title"],
            "tree": tree["sha"],
            "parents": [base_sha],
        })
        try:
            api("PATCH", f"repos/{owner}/{repo}/git/refs/heads/{branch}", {"sha": commit["sha"], "force": True})
        except ApiError as exc:
            if exc.status not in (404, 422):
                raise
            api("POST", f"repos/{owner}/{repo}/git/refs", {"ref": f"refs/heads/{branch}", "sha": commit["sha"]})
        number = (state.open_pr or {}).get("number")
        if number is None:
            created = api("POST", f"repos/{owner}/{repo}/pulls", {
                "title": config["pr_title"],
                "head": branch,
                "base": state.default_branch,
                "body": pr_body(report),
            })
            number = created["number"]
            done.append(f"opened PR #{number}")
        else:
            api("PATCH", f"repos/{owner}/{repo}/pulls/{number}", {"body": pr_body(report)})
            done.append(f"updated PR #{number}")
        api("POST", f"repos/{owner}/{repo}/issues/{number}/labels", {"labels": [config["pr_label"]]})
    elif pr.action == "label":
        number = (state.open_pr or {}).get("number")
        api("POST", f"repos/{owner}/{repo}/issues/{number}/labels", {"labels": [config["pr_label"]]})
        done.append(f"labelled PR #{number}")
    return done


# ---------------------------------------------------------------- output


def describe_files(files: list[FilePlan]) -> str:
    return "; ".join(f"{f.caller}: {f.status}" + (f" ({f.reason})" if f.reason else "") for f in files)


def summary_markdown(reports: list[RepoReport], skipped: list[tuple[str, str]], failures: list[tuple[str, str]], *, dry_run: bool, limited: bool, owner: str, notice: str = "") -> str:
    mode = "Dry run, nothing changed" if dry_run else "Applied"
    lines = [f"## Caller sync for {owner}", "", f"{mode}."]
    if notice:
        lines += ["", notice]
    if limited:
        lines += ["", "Ran with read-only access: private repos were not visible (skipped: no access) and repository Actions policies could not be read."]
    lines += ["", "| repo | visibility | callers | policy | pull request |", "| --- | --- | --- | --- | --- |"]
    for r in reports:
        pol = r.policy.action + (f": {r.policy.detail}" if r.policy.detail else "")
        pr = r.pr.action + (f": {r.pr.detail}" if r.pr.detail else "")
        if r.result:
            pr += f" ({r.result})"
        lines.append(f"| {r.repo} | {'private' if r.private else 'public'} | {describe_files(r.files)} | {pol} | {pr} |")
    for name, why in skipped:
        lines.append(f"| {name} | | skipped: {why} | | |")
    for name, why in failures:
        lines.append(f"| {name} | | FAILED: {why.replace('|', '/')[:300]} | | |")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    dry_run = resolve_dry_run(os.environ.get("GITHUB_EVENT_NAME"), args.dry_run)
    limited = os.environ.get("CALLER_SYNC_LIMITED", "false").lower() == "true"
    dry_run, notice = resolve_access(limited, dry_run)
    if notice:
        print(f"::notice::{notice}")
    config = load_config(args.config)
    callers = load_callers(args.callers_dir)
    owner = config["owner"]

    targets, skipped = discover_repos(owner, list_repos(owner, limited))
    failures: list[tuple[str, str]] = []
    if args.repos:
        known = {t["name"] for t in targets} | {n for n, _ in skipped}
        unknown = [n for n in args.repos if n not in known]
        if limited:
            skipped += [(n, "no access (private, or not an owned repo)") for n in unknown]
        else:
            failures += [(n, "not a discovered owned repo") for n in unknown]
        targets = [t for t in targets if t["name"] in args.repos]
        skipped = [s for s in skipped if s[0] in args.repos]

    print(f"{'DRY-RUN' if dry_run else 'APPLY'} caller sync for {owner}")
    print(f"callers: {', '.join(c.file for c in callers)}")
    print()
    reports: list[RepoReport] = []
    for item in targets:
        name = item["name"]
        try:
            state = fetch_state(owner, item, callers, config, limited)
            report = plan_repo(callers, config, state)
            if not dry_run:
                report.result = ", ".join(apply_report(owner, config, report, state))
            reports.append(report)
            print(f"{name}\n  callers  {describe_files(report.files)}\n  policy   {report.policy.action} {report.policy.detail}\n  pr       {report.pr.action} {report.pr.detail} {report.result}\n")
        except (ApiError, OSError, KeyError, TypeError, json.JSONDecodeError) as exc:
            if isinstance(exc, ApiError) and exc.status in (401, 403, 404) and limited:
                skipped.append((name, "no access"))
                print(f"{name}\n  skipped: no access\n")
                continue
            failures.append((name, str(exc)))
            print(f"{name}\n  FAILED {exc}\n", flush=True)
    for name, why in skipped:
        print(f"{name}: skipped ({why})")

    text = summary_markdown(reports, skipped, failures, dry_run=dry_run, limited=limited, owner=owner, notice=notice)
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as fh:
            fh.write(text)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
