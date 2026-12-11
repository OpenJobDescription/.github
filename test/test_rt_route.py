# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# The route table of the release train (rt_route.py): what one event runs. Every answer comes from the event payload
# and the GitHub API, never from a PR's content.

from __future__ import annotations

from typing import Any
from unittest import TestCase, main as unittest_main

import rt_helpers  # noqa: F401 - puts .github/scripts on sys.path

import release_train as rt
import rt_route

REPO = "OpenJobDescription/openjd-sessions-for-python"
SHA = "a" * 40
HEAD = "b" * 40
PULLS = f"/repos/{REPO}/commits/{SHA}/pulls"
TAGS = {f"/repos/{REPO}/tags?per_page=20": [{"name": "v0.19.0", "commit": {"sha": SHA}},
                                            {"name": "0.19.0", "commit": {"sha": SHA}},
                                            {"name": "0.18.0", "commit": {"sha": "c" * 40}}]}


class Api:
    def __init__(self, responses: dict[str, Any]) -> None:
        self.responses = responses
        self.calls: list[str] = []

    def __call__(self, method: str, path: str, body: Any = None) -> Any:
        assert method == "GET", (method, path)
        self.calls.append(path)
        if path not in self.responses:
            raise rt.ApiError(404, f"GET {path}: Not Found")
        if isinstance(self.responses[path], Exception):
            raise self.responses[path]
        return self.responses[path]


def bump_pr(**fields: Any) -> dict[str, Any]:
    return {"number": 12, "state": "open", "labels": [], "base": {"ref": "mainline"},
            "head": {"ref": "bot/rt-bump", "sha": HEAD, "repo": {"full_name": REPO}}, **fields}


BUMP_PR = {f"/repos/{REPO}/pulls/12": bump_pr()}


def merged(ref: str = "bot/rt-bump", repo: str = REPO, merged_at: str | None = "2026-12-01T00:00:00Z") -> dict:
    return {"number": 12, "merged_at": merged_at, "head": {"ref": ref, "repo": {"full_name": repo}}}


def push(*pulls: dict[str, Any]) -> tuple[str, dict[str, Any], dict[str, Any]]:
    message = "feat!: Require openjd-model 0.19 (#12)"
    return "push", {"after": SHA, "head_commit": {"message": message}}, {PULLS: list(pulls)}


def publish(**fields: Any) -> tuple[str, dict[str, Any], dict[str, Any]]:
    run = {"name": "Release: Publish", "conclusion": "success", "event": "push", "head_branch": "mainline", "id": 77,
           "path": ".github/workflows/release_publish.yml", "head_repository": {"full_name": REPO}, "head_sha": SHA}
    return "workflow_run", {"workflow_run": {**run, **fields}}, TAGS


RELEASE_PRS = f"/repos/{REPO}/pulls?state=open&per_page=100"


def release_pr(ref: str = "bump/0.19.0", repo: str = REPO) -> dict[str, Any]:
    return {"number": 31, "state": "open", "head": {"ref": ref, "sha": HEAD, "repo": {"full_name": repo}}}


def bumped(prs: list[dict[str, Any]] | None = None, **fields: Any) -> tuple[str, dict[str, Any], dict[str, Any]]:
    run = {"name": "Release: Bump", "conclusion": "success", "event": "workflow_dispatch", "head_branch": "mainline",
           "id": 78, "path": ".github/workflows/release_bump.yml", "head_repository": {"full_name": REPO},
           "head_sha": SHA}
    return "workflow_run", {"workflow_run": {**run, **fields}}, {
        RELEASE_PRS: [release_pr()] if prs is None else prs}


JOBS = f"/repos/{REPO}/actions/runs/991/jobs?filter=latest&per_page=100"


def job(conclusion: str, steps: int = 3, runner: str = "GitHub Actions 7") -> dict[str, Any]:
    return {"name": "test", "conclusion": conclusion, "runner_name": runner,
            "steps": [{"name": f"s{n}", "conclusion": "success"} for n in range(steps)]}


# A macOS job no runner picked up ("The job was not acquired by Runner of type hosted"): failure, no steps, no runner.
NOT_ACQUIRED = job("failure", steps=0, runner="")


def jobs(*found: dict[str, Any]) -> dict[str, Any]:
    return {JOBS: {"total_count": len(found), "jobs": list(found)}}


def ci(api: dict[str, Any] | None = None, **fields: Any) -> tuple[str, dict[str, Any], dict[str, Any]]:
    run = {"name": "Code Quality", "conclusion": "failure", "event": "pull_request", "id": 991, "run_attempt": 1,
           "head_branch": "bot/rt-bump", "head_sha": HEAD, "head_repository": {"full_name": REPO},
           "pull_requests": [{"number": 12}]}
    return "workflow_run", {"workflow_run": {**run, **fields}}, {
        **BUMP_PR, **jobs(job("success"), job("failure")), **(api or {})}


def route(event_name: str, event: dict[str, Any], api: Api, **kw: Any) -> rt_route.Route:
    args: dict[str, Any] = {"repo": REPO, "default_branch": "mainline", "ref": "refs/heads/mainline", "mode": "live",
                            "release_input": "false", "check_input": "false", "ci_workflow": "Code Quality",
                            "release_branch": "mainline", **kw}
    return rt_route.route(event_name, event, api=api, **args)


# (name, (event, payload, API answers), route keywords, expected kind, whether the API may be read at all)
CASES: list[tuple[str, tuple[str, dict[str, Any], dict[str, Any]], dict[str, Any], str, bool]] = [
    ("a schedule bumps and checks", ("schedule", {}, {}), {}, "bump", False),
    ("a dispatch bumps", ("workflow_dispatch", {}, {}), {}, "bump", False),
    ("a check dispatch bumps and checks", ("workflow_dispatch", {}, {}), {"check_input": "true"}, "bump", False),
    ("a release dispatch releases", ("workflow_dispatch", {}, {}), {"release_input": "true"}, "release", False),
    ("off the default branch", ("workflow_dispatch", {}, {}), {"ref": "refs/heads/feature"}, "none", False),
    ("an unknown mode", ("schedule", {}, {}), {"mode": "Live"}, "none", False),
    ("the bump PR's merge releases", push(merged()), {}, "release", True),
    ("an unmerged bump PR replans", push(merged(merged_at=None)), {}, "bump", True),
    ("a fork's bump PR replans", push(merged(repo="someone/fork")), {}, "bump", True),
    ("another branch replans", push(merged(ref="bot/rt-bump-2")), {}, "bump", True),
    ("Release: Bump's merge replans", push(merged(ref="bump/0.19.0")), {}, "bump", True),
    ("a publish dispatches the children", publish(), {}, "publish", True),
    ("a dispatched publish too", publish(event="workflow_dispatch"), {}, "publish", True),
    ("another workflow file", publish(path=".github/workflows/evil.yml"), {}, "none", False),
    ("a pull_request publish", publish(event="pull_request"), {}, "none", False),
    ("a fork's publish", publish(head_repository={"full_name": "someone/fork"}), {}, "none", False),
    ("a failed publish is an error", publish(conclusion="failure"), {}, "error", False),
    ("a cancelled publish", publish(conclusion="cancelled"), {}, "none", False),
    ("a fork's failed publish", publish(conclusion="failure", head_repository={"full_name": "someone/fork"}), {},
     "none", False),
    ("a publish off the release branch", publish(), {"release_branch": "release"}, "none", False),
    ("Release: Bump opened the release PR", bumped(), {}, "release-pr-opened", True),
    ("Release: Bump opened no PR", bumped([]), {}, "none", True),
    ("only a fork's release PR", bumped([release_pr(repo="someone/fork")]), {}, "none", True),
    ("a failed Release: Bump is an error", bumped(conclusion="failure"), {}, "error", False),
    ("another file named Release: Bump", bumped(path=".github/workflows/evil.yml"), {}, "none", False),
    ("a fork's Release: Bump", bumped(head_repository={"full_name": "someone/fork"}), {}, "none", False),
    ("a failed bump CI", ci(), {}, "ci-failed", True),
    ("a re-run of a failed bump CI", ci(run_attempt=2), {}, "none", False),
    ("a passing CI run", ci(conclusion="success"), {}, "none", False),
    ("a fork's CI run", ci(head_repository={"full_name": "someone/fork"}), {}, "none", False),
    ("another branch's CI run", ci(head_branch="bot/release-0.19.0"), {}, "none", False),
    ("another workflow's run", ci(name="CodeQL"), {}, "none", False),
    ("a push CI run", ci(event="push"), {}, "none", False),
    ("a foreign head on the PR", ci({f"/repos/{REPO}/pulls/12": bump_pr(
        head={"ref": "bot/rt-bump", "sha": HEAD, "repo": {"full_name": "someone/fork"}})}), {}, "none", True),
    ("a closed bump PR", ci({f"/repos/{REPO}/pulls/12": bump_pr(state="closed")}), {}, "none", True),
    ("a moved head", ci({f"/repos/{REPO}/pulls/12": bump_pr(
        head={"ref": "bot/rt-bump", "sha": "f" * 40, "repo": {"full_name": REPO}})}), {}, "none", True),
    ("only a job no runner picked up failed", ci(jobs(job("success"), NOT_ACQUIRED, job("cancelled"))), {}, "none",
     True),
    ("only runner-side conclusions", ci(jobs(job("startup_failure", 0, ""), job("cancelled", 1))), {}, "none", True),
    # Steps ran, so the job failed after starting: posted even when the runner name is missing.
    ("a failure with steps and no runner name", ci(jobs(job("failure", steps=2, runner=""))), {}, "ci-failed", True),
    ("an unknown job conclusion", ci(jobs(job("success"), job("action_required"))), {}, "ci-failed", True),
    ("a real failure beside a runner failure", ci(jobs(NOT_ACQUIRED, job("failure"), job("cancelled"))), {},
     "ci-failed", True),
    ("a timed-out job with steps", ci(jobs(job("timed_out"))), {}, "ci-failed", True),
    ("a malformed jobs answer", ci({JOBS: None}), {}, "ci-failed", True),
    ("a failed run with no failed job", ci(jobs(job("success"), job("skipped", 0, ""))), {}, "ci-failed", True),
    ("the jobs cannot be read", ci({JOBS: rt.ApiError(403, "Forbidden")}), {}, "ci-failed", True),
    ("more jobs than one page", ci({JOBS: {"total_count": 150, "jobs": [NOT_ACQUIRED]}}), {}, "ci-failed", True),
]


class TestRoute(TestCase):
    def test_each_event_routes_to_one_path(self) -> None:
        for name, (event_name, payload, answers), kw, kind, may_read in CASES:
            with self.subTest(name):
                api = Api(answers)
                got = route(event_name, payload, api, **kw)
                self.assertEqual(got.kind, kind)
                if kind == "none":
                    self.assertTrue(got.notice)
                if not may_read:
                    self.assertEqual(api.calls, [])

    def test_a_schedule_and_a_check_dispatch_ask_for_the_release_check(self) -> None:
        # The weekly cron: the bump runs and, when it has nothing to do, check-release decides whether to release.
        self.assertEqual(rt_route.outputs(route("schedule", {}, Api({})))["check"], "true")
        self.assertEqual(rt_route.outputs(route("workflow_dispatch", {}, Api({}), check_input="true"))["check"],
                         "true")
        # A parent's dispatch (no inputs) and a push only bump.
        self.assertEqual(rt_route.outputs(route("workflow_dispatch", {}, Api({})))["check"], "false")
        self.assertEqual(rt_route.outputs(route(*push(merged(merged_at=None))[:2],
                                                Api(push(merged(merged_at=None))[2])))["check"], "false")

    def test_the_routes_carry_their_identifiers(self) -> None:
        empty: dict[str, str] = {"route": "", "check": "false", "version": "", "sha": "", "pr": "", "head_sha": "",
                                 "run_id": "", "workflow": ""}
        self.assertEqual(rt_route.outputs(route(*ci()[:2], Api(ci()[2]))),
                         {**empty, "route": "ci-failed", "pr": "12", "head_sha": HEAD, "run_id": "991",
                          "workflow": "Code Quality"})
        self.assertEqual(rt_route.outputs(route(*bumped()[:2], Api(bumped()[2]))),
                         {**empty, "route": "release-pr-opened", "version": "0.19.0", "pr": "31", "run_id": "78",
                          "workflow": "Release: Bump"})
        self.assertEqual(rt_route.outputs(route(*publish(conclusion="failure")[:2], Api({}))),
                         {**empty, "route": "error", "run_id": "77", "workflow": "Release: Publish"})
        got = route(*publish()[:2], Api(TAGS))
        self.assertEqual((got.version, got.sha), ("0.19.0", SHA))

    def test_a_runner_only_failure_says_why_it_is_not_posted(self) -> None:
        got = route(*ci()[:2], Api(ci(jobs(NOT_ACQUIRED, job("cancelled")))[2]))
        self.assertEqual(got.kind, "none")
        self.assertIn("runner", got.notice)
        self.assertIn("PR #12", got.notice)

    def test_the_fix_route_is_gone(self) -> None:
        self.assertEqual(rt_route.KINDS, frozenset({"bump", "release", "publish", "release-pr-opened", "ci-failed",
                                                    "error", "none"}))


if __name__ == "__main__":
    unittest_main()
