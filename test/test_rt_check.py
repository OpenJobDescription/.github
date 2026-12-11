# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# The release train's CheckRelease gate (rt_check.py): semantic-release's next tag, and whether it is already
# released (the tag exists and is an ancestor of HEAD).

from __future__ import annotations

import io
import os
import stat
import tempfile
from pathlib import Path
from unittest import TestCase, main as unittest_main, mock, skipUnless

from rt_helpers import commit, init_repo, sh

import rt_check


def fake_psr(out: str, code: int = 0) -> rt_check.Runner:
    def run(repo_dir: Path) -> tuple[int, str, str]:
        return code, out, "psr log line\n"
    return run


class Repo(TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.repo = init_repo(self.tmp / "repo", "mainline")
        self.first = commit(self.repo, {"a": "1\n"}, "feat: one")
        sh(self.repo, "tag", "0.1.0")


class TestCheckRelease(Repo):
    def test_the_next_tag_already_at_head_is_not_releasable(self) -> None:
        self.assertEqual(rt_check.check_release(self.repo, fake_psr("0.1.0\n")), ("0.1.0", False))

    def test_a_new_tag_is_releasable(self) -> None:
        commit(self.repo, {"a": "2\n"}, "fix: two")
        self.assertEqual(rt_check.check_release(self.repo, fake_psr("info\n0.1.1\n")), ("0.1.1", True))

    def test_an_older_released_tag_below_head_is_not_releasable(self) -> None:
        commit(self.repo, {"a": "2\n"}, "docs: two")
        self.assertEqual(rt_check.check_release(self.repo, fake_psr("0.1.0")), ("0.1.0", False))

    def test_a_tag_that_exists_off_the_branch_raises(self) -> None:
        # The tag names a commit HEAD does not contain (a release from another branch): releasing would reuse the
        # tag, so the gate fails closed and the run reports the error instead of releasing or skipping.
        sh(self.repo, "switch", "--quiet", "-c", "side")
        commit(self.repo, {"b": "1\n"}, "fix: side")
        sh(self.repo, "tag", "0.2.0")
        sh(self.repo, "switch", "--quiet", "mainline")
        commit(self.repo, {"a": "2\n"}, "fix: main")
        with self.assertRaisesRegex(rt_check.CheckReleaseError, r"tag 0\.2\.0 .*not an ancestor of mainline"):
            rt_check.check_release(self.repo, fake_psr("0.2.0"))

    def test_a_v_prefixed_tag_is_checked_like_any_other(self) -> None:
        sh(self.repo, "tag", "v0.1.0")
        self.assertEqual(rt_check.check_release(self.repo, fake_psr("v0.1.0\n")), ("v0.1.0", False))
        commit(self.repo, {"a": "2\n"}, "fix: two")
        self.assertEqual(rt_check.check_release(self.repo, fake_psr("v0.1.1\n")), ("v0.1.1", True))

    def test_a_repository_with_no_tags_is_releasable(self) -> None:
        sh(self.repo, "tag", "--delete", "0.1.0")
        self.assertEqual(rt_check.check_release(self.repo, fake_psr("0.1.0\n")), ("0.1.0", True))

    def test_a_failing_semantic_release_raises(self) -> None:
        with self.assertRaisesRegex(rt_check.CheckReleaseError, r"semantic-release exited 1"):
            rt_check.check_release(self.repo, fake_psr("", 1))

    def test_output_that_is_not_a_tag_raises(self) -> None:
        for out in ("", "\n\n", "0.1.0; rm -rf /", "-0.1.0"):
            with self.subTest(out=out), self.assertRaisesRegex(rt_check.CheckReleaseError, "no release tag"):
                rt_check.check_release(self.repo, fake_psr(out))


@skipUnless(os.name == "posix", "the fake semantic-release is a shell script")
class TestRun(Repo):
    def psr(self, body: str) -> dict[str, str]:
        bin_dir: Path = self.tmp / "bin"
        bin_dir.mkdir()
        script: Path = bin_dir / "semantic-release"
        script.write_text(f"#!/bin/sh\n{body}\n")
        script.chmod(script.stat().st_mode | stat.S_IEXEC)
        out: Path = self.tmp / "out"
        out.write_text("")
        return {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "RT_REPO_DIR": str(self.repo),
                "GITHUB_OUTPUT": str(out), "GITHUB_STEP_SUMMARY": ""}

    def run_it(self, env: dict[str, str]) -> tuple[int, str]:
        with mock.patch.dict(os.environ, env), mock.patch("sys.stdout", io.StringIO()):
            code: int = rt_check.run()
        return code, Path(env["GITHUB_OUTPUT"]).read_text()

    def test_it_runs_semantic_release_print_tag_and_writes_the_outputs(self) -> None:
        commit(self.repo, {"a": "2\n"}, "fix: two")
        # The fake checks its arguments, so the gate runs exactly `semantic-release version --print-tag`.
        env = self.psr('[ "$*" = "version --print-tag" ] || exit 9\necho 0.1.1')
        self.assertEqual(self.run_it(env), (0, "next_tag=0.1.1\nshould_release=true\n"))

    def test_a_semantic_release_failure_fails_the_job(self) -> None:
        self.assertEqual(self.run_it(self.psr("echo boom >&2\nexit 1")), (1, ""))


if __name__ == "__main__":
    unittest_main()
