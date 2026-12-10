# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# The check-release job of the release train (ojd_release_train.yml): whether what is merged on the default branch
# is releasable, by the repository's own semantic-release rules. Stdlib only; the job installs the caller's
# requirements-release.txt (semantic-release) before it runs this.
#
#   NEXT=$(semantic-release version --print-tag)
#   should_release = tag NEXT does not exist (an error when it exists but is not an ancestor of HEAD)
#
# With nothing releasable since the last release, semantic-release prints that release's own tag, which HEAD
# contains. A semantic-release failure fails the job (the notify job reports it) rather than releasing or skipping.
from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Callable

__all__ = ["CheckReleaseError", "Runner", "check_release", "run"]

# A release tag as semantic-release prints it (tag_format "{version}", or a v prefix), with an optional pre-release.
TAG = re.compile(r"v?[0-9]{1,9}\.[0-9]{1,9}\.[0-9]{1,9}(?:-[0-9A-Za-z.-]{1,60})?")
# (exit code, stdout, stderr) of `semantic-release version --print-tag` in the repository.
Runner = Callable[[Path], tuple[int, str, str]]


class CheckReleaseError(Exception):
    """semantic-release could not say what the next release is, or its tag is not on this branch."""


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env: dict[str, str] = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0")
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, env=env, check=False,
                          timeout=120)


def semantic_release(repo: Path) -> tuple[int, str, str]:
    proc = subprocess.run(["semantic-release", "version", "--print-tag"], cwd=repo, capture_output=True, text=True,
                          check=False, timeout=600)
    return proc.returncode, proc.stdout, proc.stderr


def check_release(repo: Path, runner: Runner = semantic_release) -> tuple[str, bool]:
    """(next tag, whether it is releasable) for the checkout at `repo` (CheckReleaseError otherwise)."""
    code, out, err = runner(repo)
    if code != 0:
        tail: list[str] = err.strip().splitlines()
        raise CheckReleaseError(f"semantic-release exited {code}: {tail[-1][:300] if tail else 'no output'}")
    lines: list[str] = [line.strip() for line in out.splitlines() if line.strip()]
    tag: str = lines[-1] if lines else ""
    if not TAG.fullmatch(tag):
        raise CheckReleaseError(f"semantic-release printed no release tag (last line {tag[:80]!r})")
    if _git(repo, "rev-parse", "--quiet", "--verify", f"refs/tags/{tag}^{{commit}}").returncode != 0:
        return tag, True
    ancestor = _git(repo, "merge-base", "--is-ancestor", f"refs/tags/{tag}", "HEAD")
    if ancestor.returncode not in (0, 1):
        raise CheckReleaseError(f"git merge-base failed: {ancestor.stderr.strip()[-300:]}")
    if ancestor.returncode == 1:
        # A tag off this branch (a release from another branch, or a moved tag): releasing would reuse the tag and
        # skipping could hide HEAD's changes, so fail closed and let the notify job report it.
        branch: str = _git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() or "HEAD"
        raise CheckReleaseError(f"tag {tag} exists but is not an ancestor of {branch}; resolve the tag by hand")
    # Released: HEAD already contains the tag.
    return tag, False


def _output(name: str, value: str) -> None:
    path: str = os.environ.get("GITHUB_OUTPUT", "")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"{name}={value}\n")


def run() -> int:
    repo: Path = Path(os.environ["RT_REPO_DIR"]).resolve()
    try:
        tag, releasable = check_release(repo)
    except (CheckReleaseError, OSError, subprocess.SubprocessError) as e:
        print(f"::error::check-release: {type(e).__name__}: {e}"[:1000])
        return 1
    _output("next_tag", tag)
    _output("should_release", "true" if releasable else "false")
    line: str = (f"Release check: {tag} is releasable" if releasable
                 else f"Release check: nothing to release ({tag} is already released)")
    print(line)
    summary: str = os.environ.get("GITHUB_STEP_SUMMARY", "")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(run())
