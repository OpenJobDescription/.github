# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# The release train's write-side jobs (release_train.py): open-pr (the only PR-token code), write (the plan's bump)
# and release-bump.

from __future__ import annotations

import hashlib
import io
import json
import os
import tempfile
from pathlib import Path
from typing import Any
from unittest import TestCase, main as unittest_main, mock

from rt_helpers import commit, init_repo, sh

import release_train as rt

REPO = "OpenJobDescription/openjd-cli"
HEAD = "b" * 40
BOT = {"login": "github-actions[bot]"}
BOT_EMAIL = "41898282+github-actions[bot]@users.noreply.github.com"


def bot_commit(sha: str = HEAD, message: str = "feat!: Require openjd-model 0.19\n\nSigned-off-by: x"
               ) -> dict[str, Any]:
    return {"sha": sha, "author": BOT, "commit": {"message": message, "author": {"email": BOT_EMAIL}}}


def open_pr_state(**fields: Any) -> dict[str, Any]:
    return {"number": 12, "state": "open", "labels": [], "html_url": "https://github.com/x/pull/12",
            "head": {"ref": "bot/rt-bump", "sha": HEAD, "repo": {"full_name": REPO}}, "base": {"ref": "mainline"},
            **fields}


class Api:
    """The GitHub REST calls the jobs make, recorded; `prs` holds the repository's pull requests."""

    def __init__(self, prs: dict[int, dict[str, Any]] | None = None, commits: list[dict[str, Any]] | None = None,
                 head_repo: str = REPO, origin: Path | None = None,
                 open_prs: list[dict[str, Any]] | None = None,
                 active_runs: dict[str, int] | None = None) -> None:
        self.prs = prs if prs is not None else {12: open_pr_state()}
        self.commits = commits if commits is not None else [bot_commit()]
        self.head_repo = head_repo
        self.origin = origin
        self.open_prs = open_prs
        # Release: Bump's runs by status (queued, in_progress); none unless given.
        self.active_runs = active_runs or {}
        self.calls: list[tuple[str, str, Any]] = []
        self.comments: list[str] = []
        self.labelled_at: list[str] = []

    def writes(self) -> list[tuple[str, str, Any]]:
        return [c for c in self.calls if c[0] != "GET"]

    def __call__(self, method: str, path: str, body: Any = None) -> Any:
        self.calls.append((method, path, body))
        rest = path[len(f"/repos/{REPO}"):]
        if (method, rest) == ("GET", ""):
            return {"default_branch": "mainline"}
        if method == "GET" and rest.startswith("/pulls?"):
            if self.open_prs is not None:
                return self.open_prs
            return [open_pr_state(head={"ref": "bot/rt-bump", "sha": HEAD, "repo": {"full_name": self.head_repo}})]
        if method == "GET" and (rest.startswith("/compare/") or rest.endswith("/commits")):
            return {"commits": self.commits} if "compare" in rest else self.commits
        if rest.startswith("/pulls/"):
            pr = self.prs[int(rest.split("/")[2])]
            if method == "PATCH":
                pr.update(body)
            return pr
        if (method, rest) == ("POST", "/pulls"):
            return {"number": 40, "html_url": f"https://github.com/{REPO}/pull/40"}
        if method == "GET" and rest.endswith("/comments?per_page=100"):
            return [{"body": b} for b in self.comments]
        if method == "POST" and rest.endswith("/comments"):
            self.comments.append(body["body"])
            return {"html_url": "c"}
        if method == "GET" and rest == "/labels/agent-modified":
            raise rt.ApiError(404, "Not Found")
        if method == "POST" and rest == "/labels":
            return {}
        if method == "POST" and rest == "/issues/12/labels":
            self.labelled_at.append(sh(self.origin, "rev-parse", "refs/heads/bot/rt-bump") if self.origin else "")
            return []
        runs: str = "/actions/workflows/release_bump.yml/runs?status="
        if method == "GET" and rest.startswith(runs):
            count: int = self.active_runs.get(rest[len(runs):].split("&")[0], 0)
            return {"total_count": count, "workflow_runs": [{"id": n} for n in range(count)]}
        if method == "POST" and rest.endswith("/dispatches"):
            return None
        raise AssertionError((method, path))


def doc(**fields: Any) -> dict[str, Any]:
    return {"action": "reopen", "repo": REPO, "head": "bot/rt-bump", "head_sha": HEAD, "base": "mainline",
            "number": 12, "title": "", "body": "", **fields}


class TestOpenPr(TestCase):
    def test_an_updated_bot_pr_is_closed_and_reopened_with_the_pr_token_so_ci_runs(self) -> None:
        api = Api()
        self.assertEqual(rt.open_pr(doc(), api, REPO), {"action": "reopen", "number": 12,
                                                        "url": "https://github.com/x/pull/12"})
        self.assertEqual([b for _, _, b in api.writes()], [{"state": "closed"}, {"state": "open"}])

    def test_it_refuses_a_pr_the_train_does_not_own_alone(self) -> None:
        agent = bot_commit(HEAD, "fix: rename\n\nAgent-Session: s-1")
        person = {"sha": HEAD, "author": {"login": "someone"},
                  "commit": {"message": "fix: x", "author": {"email": "s@example.com"}}}
        foreign = {"ref": "bot/rt-bump", "sha": HEAD, "repo": {"full_name": "x/y"}}
        cases: list[tuple[str, dict[str, Any], Api]] = [
            ("agent-modified", doc(), Api({12: open_pr_state(labels=[{"name": "agent-modified"}])})),
            ("needs-human", doc(), Api({12: open_pr_state(labels=[{"name": "needs-human"}])})),
            ("Agent-Session", doc(), Api(commits=[bot_commit("c" * 40), agent])),
            ("not the train's", doc(), Api(commits=[person])),
            ("Agent-Session", doc(action="create", number=0, title="t"), Api({}, commits=[agent], open_prs=[])),
            ("not this repository's bot/rt-bump PR", doc(), Api({12: open_pr_state(head=foreign)})),
            ("not this repository", doc(repo="OpenJobDescription/openjd-model-for-python"), Api()),
            ("not the default branch", doc(base="release"), Api()),
        ]
        for error, d, api in cases:
            with self.subTest(error), self.assertRaisesRegex(rt.Refused, error):
                rt.open_pr(d, api, REPO, sleep=lambda s: None)
            self.assertEqual(api.writes(), [])

    def test_a_malformed_doc_is_refused_and_the_token_is_never_printed(self) -> None:
        for bad in ({**doc(), "labels": []}, doc(head="bot/other"), doc(head_sha="abc"), doc(number=True)):
            with self.subTest(bad=bad), self.assertRaises(rt.OpenPrInputError):
                rt.parse_open_pr_doc(json.dumps(bad))
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"GITHUB_REPOSITORY": REPO, "RT_OPEN_PR_DOC": "{bad",
                                          "RT_PR_TOKEN": "tok-123"}), mock.patch("sys.stdout", out):
            self.assertEqual(rt.run_open_pr(), 1)
        self.assertNotIn("tok-123", out.getvalue())


    def test_the_opened_pr_is_an_output_for_the_notify_job(self) -> None:
        for name, d, api, want in (
                ("reopened", doc(), Api(), "pr_number=12\npr_action=reopen\n"),
                ("created", doc(action="create", number=0, title="t"), Api({}, open_prs=[]),
                 "pr_number=40\npr_action=create\n")):
            with self.subTest(name), tempfile.TemporaryDirectory() as tmp:
                out = Path(tmp) / "out"
                out.write_text("")
                with mock.patch.dict(os.environ, {"GITHUB_REPOSITORY": REPO, "RT_OPEN_PR_DOC": json.dumps(d),
                                                  "RT_PR_TOKEN": "tok", "GITHUB_OUTPUT": str(out),
                                                  "GITHUB_STEP_SUMMARY": ""}), \
                        mock.patch.object(rt, "github_api", lambda token, base="": api), \
                        mock.patch.object(rt.time, "sleep", lambda s: None), mock.patch("builtins.print"):
                    self.assertEqual(rt.run_open_pr(), 0)
                self.assertEqual(out.read_text(), want)

class Origin(TestCase):
    """A bare origin with mainline and the train's bot/rt-bump on top of it."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.origin = self.tmp / "origin.git"
        sh(self.tmp, "init", "--quiet", "--bare", "-b", "mainline", str(self.origin))
        self.work = init_repo(self.tmp / "work", "mainline")
        self.base = commit(self.work, {"pyproject.toml": "x\n", "src.py": "a\n"}, "init")
        sh(self.work, "push", "--quiet", str(self.origin), "mainline")
        sh(self.work, "switch", "--quiet", "-c", "bot/rt-bump")

    def bundle(self) -> tuple[str, bytes]:
        tip = sh(self.work, "rev-parse", "HEAD")
        out = self.tmp / f"{tip}.bundle"
        sh(self.work, "bundle", "create", "--quiet", str(out), "refs/heads/bot/rt-bump", f"^{self.base}")
        return tip, out.read_bytes()

    def ctx(self, api: Any, data: bytes = b"") -> rt.Context:
        (self.tmp / "wd").mkdir(exist_ok=True)
        return rt.Context(repo=REPO, default_branch="mainline", token="", mode="live", workdir=self.tmp / "wd",
                          api=api, remote_url=str(self.origin))

    def remote(self) -> str:
        return sh(self.origin, "rev-parse", "--verify", "-q", "refs/heads/bot/rt-bump")


class TestWrite(Origin):
    def plan(self, tip: str, data: bytes, **fields: Any) -> dict[str, Any]:
        return rt.parse_plan(json.dumps({
            "kind": "bump", "action": "create", "branch": "bot/rt-bump", "base_sha": self.base, "tip": tip,
            "lease": "", "number": 0, "title": "feat!: Require openjd-model 0.19", "body": "body", "comment": "",
            "bundle_sha256": hashlib.sha256(data).hexdigest(), "bundle_bytes": len(data), **fields}))

    def test_a_bump_is_pushed_and_its_pr_left_to_the_pr_token(self) -> None:
        commit(self.work, {"pyproject.toml": "y\n"}, "feat!: Require openjd-model 0.19", bot=True)
        tip, data = self.bundle()
        api = Api()
        self.assertEqual(rt.write(self.plan(tip, data), data, self.ctx(api), has_pr_token=True)["head_sha"], tip)
        self.assertEqual((self.remote(), api.writes()), (tip, []))

    def test_without_a_pr_token_the_write_job_opens_the_pr_and_reports_it(self) -> None:
        commit(self.work, {"pyproject.toml": "y\n"}, "feat!: Require openjd-model 0.19", bot=True)
        tip, data = self.bundle()
        api = Api({12: open_pr_state()})
        made = {"number": 40, "html_url": f"https://github.com/{REPO}/pull/40",
                "head": {"ref": "bot/rt-bump", "sha": tip, "repo": {"full_name": REPO}}}


        def answer(method: str, path: str, body: Any = None) -> Any:
            return made if (method, path) == ("POST", f"/repos/{REPO}/pulls") else api(method, path, body)

        ctx = self.ctx(answer)
        with mock.patch("builtins.print"):
            self.assertIsNone(rt.write(self.plan(tip, data), data, ctx, has_pr_token=False))
        self.assertEqual(ctx.opened, {"number": 40, "action": "create"})

    def test_without_a_pr_token_an_updated_pr_is_reported(self) -> None:
        commit(self.work, {"pyproject.toml": "y\n"}, "feat!: Require openjd-model 0.19", bot=True)
        tip, data = self.bundle()
        ctx = self.ctx(Api())
        with mock.patch("builtins.print"):
            self.assertIsNone(rt.write(self.plan(tip, data, action="update", number=12), data, ctx,
                                       has_pr_token=False))
        self.assertEqual(ctx.opened, {"number": 12, "action": "update"})

    def test_with_a_pr_token_the_write_job_reports_no_pr(self) -> None:
        commit(self.work, {"pyproject.toml": "y\n"}, "feat!: Require openjd-model 0.19", bot=True)
        tip, data = self.bundle()
        ctx = self.ctx(Api())
        rt.write(self.plan(tip, data), data, ctx, has_pr_token=True)
        self.assertEqual(ctx.opened, {})

    def test_a_bump_may_change_only_the_pin_files(self) -> None:
        commit(self.work, {"src.py": "evil\n"}, "feat!: Require openjd-model 0.19", bot=True)
        tip, data = self.bundle()
        with self.assertRaisesRegex(rt.Refused, "may not change"):
            rt.write(self.plan(tip, data), data, self.ctx(Api()), True)
        self.assertEqual(sh(self.origin, "branch", "--list", "bot/*"), "")


    def test_a_bad_bundle_is_refused_before_anything_is_pushed(self) -> None:
        commit(self.work, {"pyproject.toml": "y\n"}, "feat!: Require openjd-model 0.19", bot=True)
        tip, data = self.bundle()
        changed: bytes = data[:-1] + bytes([data[-1] ^ 0xFF])
        cases: list[tuple[str, dict[str, Any], bytes, str]] = [
            ("a changed byte", {}, changed, "bundle sha256 mismatch"),
            ("a wrong size", {"bundle_bytes": len(data) + 1}, data, "not the .* the train wrote"),
            ("another tip", {"tip": "f" * 40}, data, "not the plan's tip"),
            ("a base off mainline", {"base_sha": tip}, data, "not below both the tip and mainline"),
            ("a moved branch", {"lease": "c" * 40}, data, "changed since the plan read it"),
        ]
        for name, fields, sent, error in cases:
            with self.subTest(name), self.assertRaisesRegex(rt.Refused, error):
                plan = self.plan(fields.pop("tip", tip), data, **fields)
                rt.write(plan, sent, self.ctx(Api()), True)
            self.assertEqual(sh(self.origin, "branch", "--list", "bot/*"), "")

class TestReleaseBump(TestCase):
    """release-bump: the repository's own Release: Bump, live only, unless its PR is open or a run of it is under way."""

    def run_it(self, open_prs: list[dict[str, Any]], mode: str = "live",
               active_runs: dict[str, int] | None = None) -> tuple[int, list[tuple[str, str, Any]]]:
        api = Api(open_prs=open_prs, active_runs=active_runs)
        with mock.patch.dict(os.environ, {"GITHUB_REPOSITORY": REPO, "GITHUB_TOKEN": "t", "RT_MODE": mode,
                                          "GITHUB_STEP_SUMMARY": ""}), \
                mock.patch.object(rt, "github_api", lambda token, base="": api), mock.patch("builtins.print"):
            return rt.run_release_bump(), [c for c in api.calls if c[0] == "POST"]

    def test_it_dispatches_release_bump_yml_once_and_only_in_live_mode(self) -> None:
        dispatch = ("POST", f"/repos/{REPO}/actions/workflows/release_bump.yml/dispatches",
                    {"ref": "mainline", "inputs": {}})
        own = {"head": {"ref": "bump/0.19.0", "repo": {"full_name": REPO}}}
        forks = {"head": {"ref": "bump/0.19.0", "repo": {"full_name": "someone/fork"}}}
        for name, prs, mode, want in (("no open PR", [], "live", (0, [dispatch])),
                                      ("a fork's bump PR", [forks], "live", (0, [dispatch])),
                                      ("its own bump PR", [own], "live", (0, [])),
                                      ("not live", [], "staging", (1, []))):
            with self.subTest(name):
                self.assertEqual(self.run_it(prs, mode), want)

    def test_it_dispatches_nothing_while_a_release_bump_run_is_queued_or_in_progress(self) -> None:
        # Release: Bump opens its PR only when it finishes, so a run still going is a release already under way.
        for status in ("queued", "in_progress"):
            with self.subTest(status):
                self.assertEqual(self.run_it([], active_runs={status: 1}), (0, []))


if __name__ == "__main__":
    unittest_main()
