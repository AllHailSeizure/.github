"""Unit tests for tools/update_prs.py. No GitHub API calls."""

from __future__ import annotations

import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import update_prs as up  # noqa: E402

REPO = "o/r"


def _pull(number=1, *, fork=False, draft=False, labels=(), state="open", sha="aaa"):
    return {
        "number": number,
        "state": state,
        "draft": draft,
        "labels": [{"name": n} for n in labels],
        "head": {"sha": sha, "repo": None if fork == "deleted" else {"full_name": "x/r" if fork else REPO}},
    }


class PreSkip(unittest.TestCase):
    def test_same_repo_open_pr_is_kept(self):
        self.assertEqual(up.pre_skip_reason(_pull(), REPO, ["automerge"], True), "")

    def test_fork_and_deleted_fork_skipped(self):
        self.assertEqual(up.pre_skip_reason(_pull(fork=True), REPO, [], True), "fork")
        self.assertEqual(up.pre_skip_reason(_pull(fork="deleted"), REPO, [], True), "fork")

    def test_drafts_follow_the_input(self):
        self.assertEqual(up.pre_skip_reason(_pull(draft=True), REPO, [], True), "")
        self.assertEqual(up.pre_skip_reason(_pull(draft=True), REPO, [], False), "draft")

    def test_automerge_label_left_to_gate(self):
        reason = up.pre_skip_reason(_pull(labels=["automerge", "bug"]), REPO, ["automerge"], True)
        self.assertIn("automerge gate", reason)

    def test_other_skip_label(self):
        self.assertEqual(up.pre_skip_reason(_pull(labels=["hold"]), REPO, ["hold"], True), "label hold")

    def test_not_open(self):
        self.assertEqual(up.pre_skip_reason(_pull(state="closed"), REPO, [], True), "not open")


class Conflicts(unittest.TestCase):
    def test_conflict_states(self):
        self.assertEqual(up.conflict_reason(False, "dirty"), "merge conflict")
        self.assertEqual(up.conflict_reason(True, "dirty"), "merge conflict")
        self.assertEqual(up.conflict_reason(None, "unknown"), "mergeability unknown")
        self.assertEqual(up.conflict_reason(True, "behind"), "")
        self.assertEqual(up.conflict_reason(True, "blocked"), "")


class Helpers(unittest.TestCase):
    def test_split_list(self):
        self.assertEqual(up.split_list("a, b;c\nd,,"), ["a", "b", "c", "d"])

    def test_held_run_ids(self):
        runs = [
            {"id": 1, "event": "pull_request", "status": "completed", "conclusion": "action_required"},
            {"id": 2, "event": "pull_request", "status": "queued", "conclusion": None},
            {"id": 3, "event": "push", "status": "completed", "conclusion": "action_required"},
        ]
        self.assertEqual(up.held_run_ids(runs), [1])
        self.assertTrue(up.has_pull_request_run(runs))
        self.assertFalse(up.has_pull_request_run([{"event": "push"}]))

    def test_error_classifiers(self):
        self.assertTrue(up.is_stale_head_error("expected head sha didn't match current head ref"))
        self.assertTrue(up.is_conflict_error("merge conflict between base and head"))
        self.assertTrue(up.is_workflow_refusal("refusing to allow a GitHub App to create or update workflow"))


def _done(stdout="", rc=0, stderr=""):
    return subprocess.CompletedProcess([], rc, stdout, stderr)


class UpdateOne(unittest.TestCase):
    def setUp(self):
        up.time.sleep = lambda s: None  # type: ignore[assignment]

    def test_up_to_date_is_skipped_without_update(self):
        with mock.patch.object(up, "behind_by", return_value=0), mock.patch.object(up, "_run") as run:
            r = up.update_one(_pull(), REPO, "master", {}, {})
        self.assertEqual((r.status, r.detail), ("skipped", "up to date"))
        run.assert_not_called()

    def test_conflict_is_left_alone(self):
        fresh = {"head": {"sha": "aaa"}, "mergeable": False, "mergeable_state": "dirty"}
        with mock.patch.object(up, "behind_by", return_value=2), \
             mock.patch.object(up, "poll_mergeable", return_value=fresh), \
             mock.patch.object(up, "_run") as run:
            r = up.update_one(_pull(), REPO, "master", {}, {})
        self.assertEqual((r.status, r.detail), ("skipped", "merge conflict"))
        run.assert_not_called()

    def test_behind_pr_is_updated_pinned_to_head(self):
        fresh = {"head": {"sha": "aaa"}, "mergeable": True, "mergeable_state": "behind"}
        with mock.patch.object(up, "behind_by", return_value=2), \
             mock.patch.object(up, "poll_mergeable", return_value=fresh), \
             mock.patch.object(up, "head_sha", return_value="bbb"), \
             mock.patch.object(up, "_run", return_value=_done("{}")) as run:
            r = up.update_one(_pull(), REPO, "master", {}, {"GH_TOKEN": "u"})
        self.assertEqual((r.status, r.new_sha), ("updated", "bbb"))
        cmd = run.call_args.args[0]
        self.assertIn("repos/o/r/pulls/1/update-branch", cmd)
        self.assertIn("expected_head_sha=aaa", cmd)
        self.assertEqual(run.call_args.args[1], {"GH_TOKEN": "u"})

    def test_stale_head_is_skipped(self):
        fresh = {"head": {"sha": "aaa"}, "mergeable": True}
        with mock.patch.object(up, "behind_by", return_value=1), \
             mock.patch.object(up, "poll_mergeable", return_value=fresh), \
             mock.patch.object(up, "_run", return_value=_done(rc=1, stderr="expected head sha didn't match")):
            r = up.update_one(_pull(), REPO, "master", {}, {})
        self.assertEqual(r.status, "skipped")

    def test_refused_update_fails(self):
        fresh = {"head": {"sha": "aaa"}, "mergeable": True}
        with mock.patch.object(up, "behind_by", return_value=1), \
             mock.patch.object(up, "poll_mergeable", return_value=fresh), \
             mock.patch.object(up, "_run", return_value=_done(rc=1, stderr="HTTP 403")):
            r = up.update_one(_pull(), REPO, "master", {}, {})
        self.assertEqual(r.status, "failed")


class Main(unittest.TestCase):
    def setUp(self):
        up.time.sleep = lambda s: None  # type: ignore[assignment]

    def _env(self, **extra):
        env = {"GITHUB_REPOSITORY": REPO, "GITHUB_REF": "refs/heads/master", "GH_TOKEN": "w"}
        env.update(extra)
        return env

    def test_one_failure_does_not_stop_the_rest(self):
        pulls = [_pull(1), _pull(2, sha="ccc"), _pull(3, labels=["automerge"])]

        def fake_update(pull, *a):
            if pull["number"] == 1:
                raise RuntimeError("boom")
            return up.Result(2, "updated", "ccc -> ddd", "ddd")

        approved = [up.Result(2, "updated", "ccc -> ddd; released 1 held CI run(s)", "ddd")]
        with mock.patch.dict(up.os.environ, self._env(), clear=True), \
             mock.patch.object(up, "open_pulls", return_value=pulls), \
             mock.patch.object(up, "update_one", side_effect=fake_update) as upd, \
             mock.patch.object(up, "approve_held_runs", return_value=approved) as appr:
            rc = up.main()
        self.assertEqual(rc, 1)
        self.assertEqual(upd.call_count, 2)
        appr.assert_called_once()

    def test_user_token_skips_approval(self):
        with mock.patch.dict(up.os.environ, self._env(UPDATE_AS_USER="true", UPDATE_TOKEN="p"), clear=True), \
             mock.patch.object(up, "open_pulls", return_value=[_pull(1)]), \
             mock.patch.object(up, "update_one", return_value=up.Result(1, "updated", "a -> b", "b")) as upd, \
             mock.patch.object(up, "approve_held_runs") as appr:
            rc = up.main()
        self.assertEqual(rc, 0)
        self.assertEqual(upd.call_args.args[4]["GH_TOKEN"], "p")
        appr.assert_not_called()

    def test_empty_user_token_falls_back_to_workflow(self):
        with mock.patch.dict(up.os.environ, self._env(UPDATE_AS_USER="false", UPDATE_TOKEN=""), clear=True), \
             mock.patch.object(up, "open_pulls", return_value=[_pull(1)]), \
             mock.patch.object(up, "update_one", return_value=up.Result(1, "updated", "a -> b", "b")) as upd, \
             mock.patch.object(up, "approve_held_runs", side_effect=lambda u, *a: u) as appr:
            rc = up.main()
        self.assertEqual(rc, 0)
        self.assertEqual(upd.call_args.args[4]["GH_TOKEN"], "w")
        appr.assert_called_once()


class Base(unittest.TestCase):
    def test_explicit_input_wins(self):
        env = {"UPDATE_BASE_BRANCH": "dev", "GITHUB_EVENT_NAME": "push", "GITHUB_REF": "refs/heads/master"}
        self.assertEqual(up.resolve_base(env, {}), "dev")

    def test_push_uses_pushed_branch(self):
        env = {"GITHUB_EVENT_NAME": "push", "GITHUB_REF": "refs/heads/master"}
        self.assertEqual(up.resolve_base(env, {"repository": {"default_branch": "other"}}), "master")

    def test_workflow_run_uses_default_branch(self):
        env = {"GITHUB_EVENT_NAME": "workflow_run", "GITHUB_REF": "refs/heads/trunk"}
        event = {"repository": {"default_branch": "master"}, "workflow_run": {"head_branch": "feature"}}
        self.assertEqual(up.resolve_base(env, event), "master")

    def test_workflow_run_without_payload_falls_back_to_ref(self):
        env = {"GITHUB_EVENT_NAME": "workflow_run", "GITHUB_REF": "refs/heads/master"}
        self.assertEqual(up.resolve_base(env, {}), "master")

    def test_read_event_missing_file(self):
        self.assertEqual(up.read_event("/nonexistent/event.json"), {})
        self.assertEqual(up.read_event(""), {})


class Approve(unittest.TestCase):
    def setUp(self):
        up.time.sleep = lambda s: None  # type: ignore[assignment]

    def test_held_run_is_approved(self):
        runs = [{"id": 9, "event": "pull_request", "status": "completed", "conclusion": "action_required"}]
        with mock.patch.object(up, "runs_for_head", return_value=runs), \
             mock.patch.object(up, "_run", return_value=_done()) as run:
            out = up.approve_held_runs([up.Result(1, "updated", "a -> b", "b")], REPO, {})
        self.assertIn("released 1", out[0].detail)
        self.assertIn("repos/o/r/actions/runs/9/approve", run.call_args.args[0])

    def test_failed_approval_fails_that_pr(self):
        runs = [{"id": 9, "event": "pull_request", "status": "completed", "conclusion": "action_required"}]
        with mock.patch.object(up, "runs_for_head", return_value=runs), \
             mock.patch.object(up, "_run", return_value=_done(rc=1, stderr="403")):
            out = up.approve_held_runs([up.Result(1, "updated", "a -> b", "b")], REPO, {})
        self.assertEqual(out[0].status, "failed")


if __name__ == "__main__":
    unittest.main()
