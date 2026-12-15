"""Tests for caller sync: templates, per-repo plans, policies, and sync PRs."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import sync_callers as sc  # noqa: E402

CONFIG = sc.load_config(ROOT / "callers.yml")
CALLERS = sc.load_callers(ROOT / "callers")
AUTOMERGE = next(c for c in CALLERS if c.file == "automerge.yml")
REVIEW = next(c for c in CALLERS if c.file == "codex-review.yml")
UPDATE = next(c for c in CALLERS if c.file == "update-prs.yml")
UPDATE_TEXT = sc.render(UPDATE.template, {"default_branch": ["master"]})
UPDATE_ROLLOUT = """name: Update PRs

on:
  push:
    branches: [master]   # the repo's default branch
  workflow_run:
    workflows: [Automerge]
    types: [completed]

permissions:
  contents: write
  pull-requests: write
  actions: write

concurrency:
  group: update-prs
  cancel-in-progress: false

jobs:
  update-prs:
    uses: AllHailSeizure/.github/.github/workflows/update-prs.yml@master
    # with:
    #   include_drafts: false    # default true
    #   skip_labels: automerge   # default
"""
CHECKS = ["Lint", "Tests (ubuntu-latest, Python 3.10)", "Wheel"]


def _automerge(checks=CHECKS, workflows=("CI",)) -> str:
    return sc.render(AUTOMERGE.template, {"ci_workflows": list(workflows), "required_checks": list(checks)})


def _state(name="sidereel", *, private=False, files=None, checks=CHECKS, policies=None, **kw) -> sc.RepoState:
    state = sc.RepoState(name, private, "master", files if files is not None else {}, **kw)
    state.detected["required_checks"] = list(checks)
    state.detected.setdefault("ci_workflows", ["CI"])
    state.policies = policies if policies is not None else []
    return state


def _policy(paths, pid=29485, events=("pull_request_target", "workflow_run", "workflow_call")) -> dict:
    return {
        "id": pid,
        "name": "Allow pull_request_target",
        "target": "actions",
        "enforcement": "active",
        "conditions": {"workflow_path": {"include": list(paths), "exclude": []}},
        "rules": [{"type": "restrict_action_events", "parameters": {"allowed_events": list(events)}}],
    }


def _status(plans, caller):
    return next(p for p in plans if p.caller == caller)


class TemplateTests(unittest.TestCase):
    def test_callers_found_from_directory(self) -> None:
        self.assertEqual({c.file for c in CALLERS}, {"automerge.yml", "codex-review.yml", "update-prs.yml"})
        self.assertEqual(AUTOMERGE.params, ["ci_workflows", "required_checks"])
        self.assertEqual(REVIEW.params, [])
        self.assertTrue(AUTOMERGE.pull_request_target and REVIEW.pull_request_target)
        self.assertEqual(UPDATE.params, ["default_branch"])
        self.assertFalse(UPDATE.pull_request_target)

    def test_update_prs_renders_the_rollout_caller(self) -> None:
        self.assertEqual(UPDATE_TEXT, UPDATE_ROLLOUT)

    def test_update_prs_uses_the_repo_default_branch(self) -> None:
        plans = sc.plan_files(CALLERS, CONFIG, sc.RepoState("x", False, "main", {}))
        self.assertIn("    branches: [main]   # the repo's default branch\n", _status(plans, "update-prs.yml").desired)
        plans = sc.plan_files(CALLERS, CONFIG, _state(files={UPDATE.path: UPDATE_ROLLOUT}))
        self.assertEqual(_status(plans, "update-prs.yml").status, "ok")

    def test_render_line_and_inline_placeholders(self) -> None:
        text = _automerge()
        self.assertIn('    workflows: ["CI"]\n', text)
        self.assertIn("      required_checks: |\n        Lint\n        Tests (ubuntu-latest, Python 3.10)\n        Wheel\n", text)
        self.assertNotIn("{{ci_workflows}}", text)
        self.assertNotIn("{{required_checks}}", text)
        self.assertIn("${{ github.event_name }}", text)

    def test_actions_expressions_are_not_placeholders(self) -> None:
        self.assertEqual(sc.render("a: ${{ inputs }}\n", {}), "a: ${{ inputs }}\n")

    def test_extract_round_trips(self) -> None:
        text = _automerge()
        self.assertEqual(sc.extract_ci_workflows(text), ["CI"])
        self.assertEqual(sc.extract_required_checks(text), CHECKS)

    def test_split_checks_keeps_commas_in_parentheses(self) -> None:
        self.assertEqual(sc.split_checks("A, Tests (ubuntu, 3.10);B\nC"), ["A", "Tests (ubuntu, 3.10)", "B", "C"])

    def test_new_template_file_is_a_new_caller(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "update-prs.yml").write_text("name: Update PRs\non:\n  push:\n    branches: [master]\n")
            callers = sc.load_callers(Path(tmp))
        self.assertEqual([c.file for c in callers], ["update-prs.yml"])
        self.assertFalse(callers[0].pull_request_target)


class PlanFilesTests(unittest.TestCase):
    def test_missing_ok_and_outdated(self) -> None:
        files = {AUTOMERGE.path: None, REVIEW.path: REVIEW.template}
        plans = sc.plan_files(CALLERS, CONFIG, _state(files=files))
        self.assertEqual(_status(plans, "automerge.yml").status, "missing")
        self.assertEqual(_status(plans, "codex-review.yml").status, "ok")
        files = {AUTOMERGE.path: _automerge(), REVIEW.path: REVIEW.template.replace("review", "codex-review", 1)}
        plans = sc.plan_files(CALLERS, CONFIG, _state(files=files))
        self.assertEqual(_status(plans, "automerge.yml").status, "ok")
        self.assertEqual(_status(plans, "codex-review.yml").status, "outdated")

    def test_crlf_and_trailing_newlines_are_not_drift(self) -> None:
        files = {AUTOMERGE.path: _automerge().replace("\n", "\r\n") + "\n\n", REVIEW.path: REVIEW.template}
        plans = sc.plan_files(CALLERS, CONFIG, _state(files=files))
        self.assertEqual(_status(plans, "automerge.yml").status, "ok")

    def test_existing_repo_values_are_kept(self) -> None:
        custom = _automerge(checks=["Build and test"], workflows=["Build"])
        drifted = custom.replace("  checks: read\n", "")
        plans = sc.plan_files(CALLERS, CONFIG, _state(files={AUTOMERGE.path: drifted, REVIEW.path: REVIEW.template}, checks=["Build and test"]))
        plan = _status(plans, "automerge.yml")
        self.assertEqual(plan.status, "outdated")
        self.assertEqual(plan.desired, custom)

    def test_hotel_kline_game_never_gets_shared_automerge(self) -> None:
        plans = sc.plan_files(CALLERS, CONFIG, _state("hotel-kline-game", private=True, files={AUTOMERGE.path: "custom", REVIEW.path: None}))
        self.assertEqual(_status(plans, "automerge.yml").status, "excluded")
        self.assertEqual(_status(plans, "codex-review.yml").status, "missing")
        self.assertEqual(_status(plans, "update-prs.yml").status, "missing")

    def test_generic_exclude(self) -> None:
        config = dict(CONFIG, repos={"weedeat": {"exclude": ["codex-review.yml"], "params": {}}})
        plans = sc.plan_files(CALLERS, config, _state("weedeat", files={}))
        self.assertEqual(_status(plans, "codex-review.yml").status, "excluded")

    def test_no_required_checks_skips_automerge(self) -> None:
        plans = sc.plan_files(CALLERS, CONFIG, _state("weedeat", files={AUTOMERGE.path: None, REVIEW.path: None}, checks=[]))
        plan = _status(plans, "automerge.yml")
        self.assertEqual(plan.status, "skipped")
        self.assertIn("no required status checks", plan.reason)
        self.assertEqual(_status(plans, "codex-review.yml").status, "missing")

    def test_no_required_checks_skips_even_with_an_existing_caller(self) -> None:
        plans = sc.plan_files(CALLERS, CONFIG, _state("weedeat", files={AUTOMERGE.path: _automerge(), REVIEW.path: REVIEW.template, UPDATE.path: UPDATE_TEXT}, checks=[]))
        self.assertEqual(_status(plans, "automerge.yml").status, "skipped")

    def test_config_params_override(self) -> None:
        config = dict(CONFIG, repos={"x": {"exclude": [], "params": {"automerge.yml": {"ci_workflows": ["Build"], "required_checks": ["Build"]}}}})
        plans = sc.plan_files(CALLERS, config, _state("x", files={}, checks=[]))
        plan = _status(plans, "automerge.yml")
        self.assertEqual(plan.status, "missing")
        self.assertIn('workflows: ["Build"]', plan.desired)

    def test_another_open_pr_on_the_file_is_left_alone(self) -> None:
        state = _state("pixelorama-ezgradient", files={UPDATE.path: UPDATE_TEXT}, other_prs={REVIEW.path: 6})
        plans = sc.plan_files(CALLERS, CONFIG, state)
        self.assertEqual(_status(plans, "codex-review.yml").status, "pending")
        self.assertEqual(_status(plans, "automerge.yml").status, "excluded")
        self.assertEqual(sc.plan_pr(plans, state, "automerge").action, "none")


class PlanPolicyTests(unittest.TestCase):
    def _plan(self, state):
        files = sc.plan_files(CALLERS, CONFIG, state)
        return sc.plan_policy(CALLERS, files, state, CONFIG["policy_events"])

    def test_private_repos_need_no_policy(self) -> None:
        self.assertEqual(self._plan(_state(private=True, files={})).action, "not-needed")

    def test_update_prs_needs_no_policy(self) -> None:
        state = _state(files={}, policies=[_policy([AUTOMERGE.path, REVIEW.path])])
        self.assertEqual(self._plan(state).action, "none")
        files = sc.plan_files(CALLERS, CONFIG, _state("weedeat", files={}, checks=[]))
        files = [f for f in files if f.caller == "update-prs.yml"]
        self.assertEqual(sc.plan_policy(CALLERS, files, _state("weedeat", files={}), CONFIG["policy_events"]).action, "not-needed")

    def test_covered(self) -> None:
        state = _state(files={}, policies=[_policy([AUTOMERGE.path, REVIEW.path])])
        self.assertEqual(self._plan(state).action, "none")

    def test_create_when_missing(self) -> None:
        plan = self._plan(_state(files={}, policies=[]))
        self.assertEqual(plan.action, "create")
        self.assertEqual(plan.body["conditions"]["workflow_path"]["include"], sorted([AUTOMERGE.path, REVIEW.path]))
        self.assertEqual(plan.body["rules"][0]["parameters"]["allowed_events"], ["pull_request_target", "workflow_run", "workflow_call"])

    def test_extend_narrow_policy_with_shared_files_only(self) -> None:
        state = _state(files={}, policies=[_policy([AUTOMERGE.path, ".github/workflows/other.yml"], pid=7)])
        plan = self._plan(state)
        self.assertEqual(plan.action, "update")
        self.assertEqual(plan.policy_id, 7)
        self.assertEqual(plan.body["conditions"]["workflow_path"]["include"], [AUTOMERGE.path, ".github/workflows/other.yml", REVIEW.path])

    def test_only_needed_callers(self) -> None:
        state = _state("weedeat", files={}, checks=[], policies=[_policy([REVIEW.path])])
        self.assertEqual(self._plan(state).action, "none")

    def test_unreadable_policies(self) -> None:
        state = _state(files={})
        state.policies = None
        self.assertEqual(self._plan(state).action, "unknown")

    def test_inactive_or_other_policies_do_not_count(self) -> None:
        off = dict(_policy([AUTOMERGE.path, REVIEW.path]), enforcement="disabled")
        self.assertEqual(self._plan(_state(files={}, policies=[off])).action, "create")


class PlanPrTests(unittest.TestCase):
    def _files(self):
        return sc.plan_files(CALLERS, CONFIG, _state(files={AUTOMERGE.path: _automerge(), REVIEW.path: None, UPDATE.path: UPDATE_TEXT}))

    def test_open_when_needed(self) -> None:
        plan = sc.plan_pr(self._files(), _state(), "automerge")
        self.assertEqual(plan.action, "open")
        self.assertEqual(list(plan.changes), [REVIEW.path])

    def test_nothing_when_up_to_date(self) -> None:
        files = sc.plan_files(CALLERS, CONFIG, _state(files={AUTOMERGE.path: _automerge(), REVIEW.path: REVIEW.template, UPDATE.path: UPDATE_TEXT}))
        self.assertEqual(sc.plan_pr(files, _state(), "automerge").action, "none")

    def test_existing_correct_pr_is_left_alone(self) -> None:
        pr = {"number": 12, "labels": [{"name": "automerge"}]}
        state = _state(open_pr=pr, pr_paths=[REVIEW.path], pr_files={REVIEW.path: REVIEW.template})
        self.assertEqual(sc.plan_pr(self._files(), state, "automerge").action, "none")

    def test_existing_correct_pr_missing_label(self) -> None:
        state = _state(open_pr={"number": 12, "labels": []}, pr_paths=[REVIEW.path], pr_files={REVIEW.path: REVIEW.template})
        self.assertEqual(sc.plan_pr(self._files(), state, "automerge").action, "label")

    def test_existing_wrong_pr_is_updated_not_duplicated(self) -> None:
        state = _state(open_pr={"number": 12, "labels": []}, pr_paths=[REVIEW.path, "README.md"], pr_files={REVIEW.path: REVIEW.template})
        self.assertEqual(sc.plan_pr(self._files(), state, "automerge").action, "update")

    def test_stale_pr_is_reported_not_closed(self) -> None:
        files = sc.plan_files(CALLERS, CONFIG, _state(files={AUTOMERGE.path: _automerge(), REVIEW.path: REVIEW.template, UPDATE.path: UPDATE_TEXT}))
        self.assertEqual(sc.plan_pr(files, _state(open_pr={"number": 3}), "automerge").action, "stale")


class DiscoveryAndModeTests(unittest.TestCase):
    def test_discovery(self) -> None:
        payload = [
            {"name": "sidereel", "size": 10, "owner": {"login": "AllHailSeizure"}},
            {"name": "Nestor", "size": 10, "fork": True},
            {"name": "old", "size": 10, "archived": True},
            {"name": "simularity-astar", "size": 0},
            {"name": ".github", "size": 10},
            {"name": "theirs", "size": 10, "owner": {"login": "someone"}},
        ]
        targets, skipped = sc.discover_repos("AllHailSeizure", payload)
        self.assertEqual([t["name"] for t in targets], ["sidereel"])
        self.assertEqual(skipped, [("Nestor", "fork"), ("old", "archived"), ("simularity-astar", "empty")])

    def test_missing_secret_turns_apply_into_a_clean_plan(self) -> None:
        dry, notice = sc.resolve_access(True, False)
        self.assertTrue(dry)
        self.assertIn("CALLER_SYNC_TOKEN is not set", notice)
        self.assertIn("nothing was applied", notice)
        self.assertEqual(sc.resolve_access(True, True), (True, ""))
        self.assertEqual(sc.resolve_access(False, False), (False, ""))

    def test_main_without_secret_applies_nothing_and_succeeds(self) -> None:
        from unittest.mock import patch
        import io, contextlib, os
        env = {"CALLER_SYNC_LIMITED": "true", "DRY_RUN": "false", "GITHUB_EVENT_NAME": "schedule", "REPOS": ""}
        buf = io.StringIO()
        with patch.dict(os.environ, env), patch.object(sc, "list_repos", return_value=[]), \
                patch.object(sc, "apply_report", side_effect=AssertionError("applied")), contextlib.redirect_stdout(buf):
            self.assertEqual(sc.main([]), 0)
        self.assertIn("::notice::CALLER_SYNC_TOKEN is not set", buf.getvalue())
        self.assertIn("DRY-RUN", buf.getvalue())

    def test_schedule_always_applies(self) -> None:
        self.assertFalse(sc.resolve_dry_run("schedule", True))
        self.assertTrue(sc.resolve_dry_run("workflow_dispatch", True))

    def test_manual_default_is_dry_run(self) -> None:
        self.assertTrue(sc.parse_args([]).dry_run)

    def test_ci_workflow_detection(self) -> None:
        workflows = {
            ".github/workflows/ci.yml": "name: CI\non: [pull_request]\njobs:\n  tests:\n    name: Tests\n    runs-on: x\n",
            ".github/workflows/pages.yml": "name: Pages\non: [push]\njobs:\n  deploy:\n    runs-on: x\n",
        }
        self.assertEqual(sc.pick_ci_workflows(workflows, ["Tests (ubuntu-latest, Python 3.10)"], set()), ["CI"])


if __name__ == "__main__":
    unittest.main()
