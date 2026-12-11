# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# The release train's Slack notifier (rt_notify.py): neutral event fields to a Slack Workflow webhook. A notify
# failure never fails the train, and the webhook URL is never printed.

from __future__ import annotations

import io
import json
import os
import socket
import urllib.error
from typing import Any
from unittest import TestCase, main as unittest_main, mock

import rt_helpers  # noqa: F401 - puts .github/scripts on sys.path

import rt_notify

REPO = "OpenJobDescription/openjd-sessions-for-python"
HOOK = "https://hooks.slack.example/triggers/T1/secret-default"
ACTION_HOOK = "https://hooks.slack.example/triggers/T1/secret-action"


class Opener:
    """urlopen, recorded; `error` is raised instead of answering."""

    def __init__(self, status: int = 200, error: BaseException | None = None) -> None:
        self.status = status
        self.error = error
        self.sent: list[tuple[str, dict[str, Any], float]] = []

    def __call__(self, req: Any, timeout: float) -> Any:
        self.sent.append((req.full_url, json.loads(req.data), timeout))
        if self.error is not None:
            raise self.error
        answer = mock.MagicMock()
        answer.__enter__.return_value.status = self.status
        return answer


def env(event: str, **extra: str) -> dict[str, str]:
    return {"RT_EVENT": event, "GITHUB_REPOSITORY": REPO, "GITHUB_REPOSITORY_OWNER": "OpenJobDescription",
            "GITHUB_SERVER_URL": "https://github.com", "RT_SLACK_WEBHOOK": HOOK, **extra}


def notify(values: dict[str, str], opener: Opener) -> tuple[int, str]:
    out = io.StringIO()
    with mock.patch.dict(os.environ, values, clear=True), mock.patch("sys.stdout", out):
        code: int = rt_notify.main(opener=opener, sleep=lambda s: None)
    return code, out.getvalue()


class TestPayload(TestCase):
    def test_each_event_sends_its_neutral_fields(self) -> None:
        base = {"repo": REPO, "version": "", "status": "", "reason": "", "link": "", "action": ""}
        cases: list[tuple[dict[str, str], dict[str, str]]] = [
            (env("release_pr_opened", RT_PR="31", RT_VERSION="0.19.0"),
             {**base, "event": "release_pr_opened", "title": f"📦 {REPO} release PR ready to approve",
              "version": "0.19.0", "status": "awaiting approval", "reason": "Release: Bump opened release PR #31",
              "link": f"https://github.com/{REPO}/pull/31"}),
            (env("bump_pr_opened", RT_PR="12", RT_PR_ACTION="create"),
             {**base, "event": "bump_pr_opened", "title": f"⬆️ {REPO} bump PR ready to approve",
              "status": "awaiting approval", "reason": "the release train opened bump PR #12",
              "link": f"https://github.com/{REPO}/pull/12"}),
            (env("bump_pr_opened", RT_PR="12", RT_PR_ACTION="reopen"),
             {**base, "event": "bump_pr_opened", "title": f"⬆️ {REPO} bump PR ready to approve",
              "status": "awaiting approval", "reason": "the release train updated bump PR #12",
              "link": f"https://github.com/{REPO}/pull/12"}),
            # No PR token: the write job opened (or updated) the PR with GITHUB_TOKEN, so its CI waits for a maintainer.
            (env("bump_pr_opened", RT_PR="40", RT_PR_ACTION="create", RT_PR_DEFAULT_TOKEN="true"),
             {**base, "event": "bump_pr_opened", "title": f"⬆️ {REPO} bump PR ready to approve",
              "status": "awaiting approval",
              "reason": "the release train opened bump PR #40 with the default token; CI needs Approve and run",
              "link": f"https://github.com/{REPO}/pull/40"}),
            (env("bump_pr_opened", RT_PR="40", RT_PR_ACTION="update", RT_PR_DEFAULT_TOKEN="true"),
             {**base, "event": "bump_pr_opened", "title": f"⬆️ {REPO} bump PR ready to approve",
              "status": "awaiting approval",
              "reason": "the release train updated bump PR #40 with the default token; CI needs Approve and run",
              "link": f"https://github.com/{REPO}/pull/40"}),
            (env("released", RT_VERSION="0.19.0"),
             {**base, "event": "released", "title": "🚀 Released openjd-sessions-for-python 0.19.0", "version": "0.19.0",
              "status": "released", "reason": "Release: Publish succeeded",
              "link": f"https://github.com/{REPO}/releases/tag/0.19.0"}),
            (env("bump_ci_failed", RT_PR="12", RT_WORKFLOW="Code Quality"),
             {**base, "event": "bump_ci_failed", "title": f"🛠️ {REPO} bump PR broke CI", "status": "CI failed",
              "reason": "Code Quality failed on bump PR #12", "action": "fix openjd-sessions-for-python 12", "link": f"https://github.com/{REPO}/pull/12"}),
            (env("workflow_error", RT_RUN_ID="991", RT_WORKFLOW="Release: Publish"),
             {**base, "event": "workflow_error", "title": f"🚨 {REPO}: Release: Publish failed", "status": "failed",
              "reason": "Release: Publish failed", "link": f"https://github.com/{REPO}/actions/runs/991"}),
            (env("workflow_error", RT_RUN_ID="992"),
             {**base, "event": "workflow_error", "title": f"🚨 {REPO}: Release train failed", "status": "failed",
              "reason": "Release train failed", "link": f"https://github.com/{REPO}/actions/runs/992"}),
        ]
        for values, want in cases:
            with self.subTest(event=values["RT_EVENT"], extra=values.get("RT_PR_ACTION", ""),
                              default_token=values.get("RT_PR_DEFAULT_TOKEN", "")):
                opener = Opener()
                self.assertEqual(notify(values, opener)[0], 0)
                self.assertEqual([(url, body) for url, body, _ in opener.sent], [(HOOK, want)])

    def test_a_new_openjd_model_waits_for_pypi(self) -> None:
        model = "OpenJobDescription/openjd-model-for-python"
        base = env("new_model_on_pypi", GITHUB_REPOSITORY=model, RT_VERSION="0.15.0")
        want = {"event": "new_model_on_pypi", "repo": model, "version": "0.15.0", "reason": "openjd-model 0.15.0",
                "link": "https://pypi.org/project/openjd-model/0.15.0/", "action": "import openjd-model 0.15.0"}
        for found, title, status in ((True, "📥 openjd-model 0.15.0 is on PyPI", "on PyPI"),
                                     (False, "📥 openjd-model 0.15.0 is not yet on PyPI", "not yet on PyPI")):
            with self.subTest(found=found), mock.patch.object(rt_notify, "on_pypi", return_value=found):
                opener = Opener()
                notify(base, opener)
                self.assertEqual(opener.sent[0][1], {**want, "title": title, "status": status})

    def test_a_fork_run_is_marked_fork_test(self) -> None:
        opener = Opener()
        notify(env("released", RT_VERSION="0.19.0", GITHUB_REPOSITORY="someone/openjd-sessions-for-python",
                   GITHUB_REPOSITORY_OWNER="someone"), opener)
        self.assertEqual(opener.sent[0][1]["title"], "[fork test] 🚀 Released openjd-sessions-for-python 0.19.0")
        opener = Opener()
        notify(env("released", RT_VERSION="0.19.0", GITHUB_REPOSITORY="aws-deadline/deadline-cloud-worker-agent",
                   GITHUB_REPOSITORY_OWNER="aws-deadline"), opener)
        self.assertEqual(opener.sent[0][1]["title"], "🚀 Released deadline-cloud-worker-agent 0.19.0")
        # The action names the repository without its owner, on a fork too.
        opener = Opener()
        notify(env("bump_ci_failed", RT_PR="40", GITHUB_REPOSITORY="someone/openjd-sessions-for-python",
                   GITHUB_REPOSITORY_OWNER="someone"), opener)
        self.assertEqual((opener.sent[0][1]["title"], opener.sent[0][1]["action"]),
                         ("[fork test] 🛠️ someone/openjd-sessions-for-python bump PR broke CI",
                          "fix openjd-sessions-for-python 40"))

    def test_the_action_webhook_takes_only_the_action_events(self) -> None:
        for event, extra, want in (("bump_ci_failed", {"RT_PR": "12"}, ACTION_HOOK),
                                   ("new_model_on_pypi", {"RT_VERSION": "0.15.0"}, ACTION_HOOK),
                                   ("released", {"RT_VERSION": "0.19.0"}, HOOK),
                                   ("workflow_error", {"RT_RUN_ID": "9"}, HOOK)):
            with self.subTest(event=event), mock.patch.object(rt_notify, "on_pypi", return_value=True):
                opener = Opener()
                notify(env(event, RT_SLACK_WEBHOOK_ACTION=ACTION_HOOK, **extra), opener)
                self.assertEqual(opener.sent[0][0], want)
        opener = Opener()
        notify(env("bump_ci_failed", RT_PR="12"), opener)
        self.assertEqual(opener.sent[0][0], HOOK)

    def test_a_malformed_field_sends_nothing(self) -> None:
        for values in (env("fixed_it", RT_PR="12"), env("released", RT_VERSION="0.19.0\nhi"),
                       env("bump_pr_opened", RT_PR="12; x"), env("workflow_error", RT_RUN_ID="abc"),
                       env("released", RT_VERSION="0.19.0", GITHUB_SERVER_URL="http://evil.example"),
                       env("released", RT_VERSION="0.19.0", GITHUB_REPOSITORY="../x")):
            with self.subTest(values=values):
                opener = Opener()
                code, out = notify(values, opener)
                self.assertEqual((code, opener.sent), (0, []))
                self.assertIn("not sent", out)


class TestNeverFails(TestCase):
    def test_a_failed_post_exits_zero_and_never_prints_the_webhook(self) -> None:
        errors: list[tuple[str, Opener, str]] = [
            ("HTTP 500", Opener(error=urllib.error.HTTPError(HOOK, 500, "boom", {}, None)),  # type: ignore[arg-type]
             "HTTP 500"),
            ("a 4xx answer", Opener(status=404), "HTTP 404"),
            ("a timeout", Opener(error=socket.timeout("timed out")), "timeout"),
            ("no route", Opener(error=urllib.error.URLError(f"cannot reach {HOOK}")), "URLError"),
        ]
        for name, opener, shown in errors:
            with self.subTest(name):
                code, out = notify(env("released", RT_VERSION="0.19.0"), opener)
                self.assertEqual((code, len(opener.sent)), (0, 1))
                self.assertEqual(opener.sent[0][2], rt_notify.TIMEOUT_S)
                self.assertIn(shown, out)
                self.assertNotIn("secret-default", out)
                self.assertNotIn("hooks.slack", out)

    def test_a_rejected_post_names_slacks_error_but_nothing_else(self) -> None:
        for body, shown in ((b'{"ok":false,"error":"invalid_workflow_input"}', "HTTP 400 (invalid_workflow_input)"),
                            (b"no_text", "HTTP 400 (no_text)"),
                            (b"<html>secret-default hooks.slack</html>", "HTTP 400\n")):
            with self.subTest(body=body):
                opener = Opener(error=urllib.error.HTTPError(HOOK, 400, "Bad Request", {},  # type: ignore[arg-type]
                                                             io.BytesIO(body)))
                code, out = notify(env("released", RT_VERSION="0.19.0"), opener)
                self.assertEqual(code, 0)
                self.assertIn(shown, out)
                self.assertNotIn("secret-default", out)
                self.assertNotIn("hooks.slack", out)

    def test_an_action_post_the_action_webhook_rejects_goes_to_the_default_webhook(self) -> None:
        class Rejects(Opener):
            def __call__(self, req: Any, timeout: float) -> Any:
                if req.full_url == ACTION_HOOK:
                    self.sent.append((req.full_url, json.loads(req.data), timeout))
                    raise urllib.error.HTTPError(ACTION_HOOK, 400, "Bad Request", {},  # type: ignore[arg-type]
                                                 io.BytesIO(b"invalid_workflow_input"))
                return super().__call__(req, timeout)

        opener = Rejects()
        code, out = notify(env("bump_ci_failed", RT_PR="44", RT_SLACK_WEBHOOK_ACTION=ACTION_HOOK), opener)
        self.assertEqual(code, 0)
        self.assertEqual([u for u, _, _ in opener.sent], [ACTION_HOOK, HOOK])
        self.assertEqual(opener.sent[0][1], opener.sent[1][1])
        self.assertEqual(out.strip(), "Slack notification bump_ci_failed: not sent to the action webhook: "
                                      "HTTP 400 (invalid_workflow_input); sent to the default webhook (HTTP 200)")
        self.assertNotIn("secret", out)

    def test_an_action_post_answered_4xx_without_raising_goes_to_the_default_webhook(self) -> None:
        class Answers404(Opener):
            def __call__(self, req: Any, timeout: float) -> Any:
                self.status = 404 if req.full_url == ACTION_HOOK else 200
                return super().__call__(req, timeout)

        opener = Answers404()
        code, out = notify(env("bump_ci_failed", RT_PR="44", RT_SLACK_WEBHOOK_ACTION=ACTION_HOOK), opener)
        self.assertEqual(([u for u, _, _ in opener.sent], out.strip()),
                         ([ACTION_HOOK, HOOK], "Slack notification bump_ci_failed: not sent to the action webhook: "
                                               "HTTP 404; sent to the default webhook (HTTP 200)"))

    def test_an_action_post_that_may_have_been_delivered_is_not_sent_again(self) -> None:
        # A timeout, a 5xx or a dropped connection may follow a delivered post: a second post could duplicate it.
        errors: list[tuple[str, BaseException, str]] = [
            ("a timeout", socket.timeout("timed out"), "not sent: timeout"),
            ("HTTP 500", urllib.error.HTTPError(ACTION_HOOK, 500, "boom", {}, None),  # type: ignore[arg-type]
             "not sent: HTTP 500"),
            ("HTTP 503 answered", urllib.error.HTTPError(ACTION_HOOK, 503, "busy", {}, None),  # type: ignore[arg-type]
             "not sent: HTTP 503"),
            ("no route", urllib.error.URLError("connection reset"), "not sent: URLError"),
        ]
        for name, error, outcome in errors:
            with self.subTest(name):
                opener = Opener(error=error)
                code, out = notify(env("bump_ci_failed", RT_PR="44", RT_SLACK_WEBHOOK_ACTION=ACTION_HOOK), opener)
                self.assertEqual((code, [u for u, _, _ in opener.sent], out.strip()),
                                 (0, [ACTION_HOOK], f"Slack notification bump_ci_failed: {outcome}"))

    def test_an_action_post_the_action_webhook_takes_is_sent_once(self) -> None:
        opener = Opener()
        code, out = notify(env("bump_ci_failed", RT_PR="44", RT_SLACK_WEBHOOK_ACTION=ACTION_HOOK), opener)
        self.assertEqual(([u for u, _, _ in opener.sent], out.strip()),
                         ([ACTION_HOOK], "Slack notification bump_ci_failed: sent (HTTP 200)"))

    def test_no_webhook_sends_nothing(self) -> None:
        values = env("released", RT_VERSION="0.19.0")
        del values["RT_SLACK_WEBHOOK"]
        opener = Opener()
        code, out = notify(values, opener)
        self.assertEqual((code, opener.sent), (0, []))
        self.assertIn("no Slack webhook", out)

    def test_a_webhook_that_is_not_https_sends_nothing(self) -> None:
        opener = Opener()
        code, out = notify(env("released", RT_VERSION="0.19.0", RT_SLACK_WEBHOOK="http://x.example/secret-default"),
                           opener)
        self.assertEqual((code, opener.sent), (0, []))
        self.assertNotIn("secret-default", out)


class TestOnPypi(TestCase):
    def test_it_polls_until_the_version_shows_or_the_limit(self) -> None:
        answers: list[bool] = [False, False, True]
        clock: list[float] = [0.0]

        def fetch(url: str) -> bool:
            self.assertEqual(url, "https://pypi.org/pypi/openjd-model/0.15.0/json")
            return answers.pop(0)

        def sleep(s: float) -> None:
            clock[0] += s

        self.assertTrue(rt_notify.on_pypi("openjd-model", "0.15.0", fetch=fetch, sleep=sleep, now=lambda: clock[0]))
        self.assertEqual(clock[0], 2 * rt_notify.PYPI_POLL_S)
        clock[0] = 0.0
        self.assertFalse(rt_notify.on_pypi("openjd-model", "0.15.0", fetch=lambda u: False, sleep=sleep,
                                           now=lambda: clock[0]))
        self.assertGreaterEqual(clock[0], rt_notify.PYPI_WAIT_S)
        self.assertLess(clock[0], rt_notify.PYPI_WAIT_S + rt_notify.PYPI_POLL_S)


if __name__ == "__main__":
    unittest_main()
