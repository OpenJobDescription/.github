# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# Tests of release_train.py and release_train_plan.py against an in-memory GitHub, PyPI, crates.io and Slack.
# Each poll runs the plan job's code, then the train job's code on the plan.json it wrote.
# Run from .github/scripts with: python -m pytest
from __future__ import annotations

import ast
import base64
import contextlib
import io
import json
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).parent))
import release_train as rt  # noqa: E402
import release_train_plan as rtp  # noqa: E402

HERE: Path = Path(__file__).parent
WORKFLOW: Path = HERE.parents[1] / ".github" / "workflows" / "release_train.yml"

T: datetime = datetime(2026, 12, 16, 3, 7, tzinfo=UTC)  # a Wednesday
OLD: datetime = T - timedelta(days=10)
OWN: str = "OpenJobDescription/.github"
MODEL: str = "OpenJobDescription/openjd-model-for-python"
SESSIONS: str = "OpenJobDescription/openjd-sessions-for-python"
CLI: str = "OpenJobDescription/openjd-cli"
WA: str = "aws-deadline/deadline-cloud-worker-agent"
RS: str = "OpenJobDescription/openjd-rs"
BOT: str = "train-bot"
BASE: str = "1" * 40  # every default branch's head
CRATES_IO: str = "registry+https://github.com/rust-lang/crates.io-index"


def lock(crates: dict[str, str]) -> str:
    """A Cargo.lock with the bindings and `crates` from crates.io."""
    text: str = '[[package]]\nname = "openjd-python"\nversion = "0.9.0"\n'
    for c, v in sorted(crates.items()):
        text += f'\n[[package]]\nname = "{c}"\nversion = "{v}"\nsource = "{CRATES_IO}"\n'
    return text


CARGO: str = """[dependencies]
openjd-expr = "0.18.1"
openjd-model = "0.18.0"
openjd-sessions = "0.12.1"
"""
SESSIONS_PY: str = """[project]
dependencies = [
  "pywin32 >= 307; platform_system == 'Windows'",
  "openjd-model >= 0.15,< 0.16",
]
"""
CLI_PY: str = """[project]
dependencies = ["openjd-sessions >= 0.13,< 0.16", "openjd-model >= 0.13,< 0.16"]
"""
SESSIONS_016: str = SESSIONS_PY.replace("0.15,< 0.16", "0.16,< 0.17")
WA_PY: str = """[project]
dependencies = [
    # 0.15.0 requires openjd-model 0.15.
    "openjd-sessions == 0.15.0",
    "openjd-model >= 0.15, < 0.16",
]
"""


def iso(t: datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def release(tag: str, published: datetime) -> dict[str, Any]:
    return {"tag_name": tag, "published_at": iso(published), "draft": False, "prerelease": False}


def pr(
    number: int,
    ref: str,
    full: str,
    created: datetime,
    title: str = "t",
    sha: str = "head1",
    merged: datetime | None = None,
) -> dict[str, Any]:
    return {
        "number": number,
        "title": title,
        "state": "closed" if merged else "open",
        "created_at": iso(created),
        "merged_at": iso(merged) if merged else None,
        "merge_commit_sha": f"m{number}",
        "head": {"ref": ref, "sha": sha, "repo": {"full_name": full}},
        "user": {"login": BOT},
    }


def run(rid: int, created: datetime, conclusion: str = "success", **more: Any) -> dict[str, Any]:
    status: str = "completed" if conclusion else "in_progress"
    return {
        "id": rid,
        "name": "Release: Bump",
        "created_at": iso(created),
        "updated_at": iso(created + timedelta(minutes=2)),
        "run_started_at": iso(created),
        "status": status,
        "conclusion": conclusion,
        "run_attempt": 1,
        "display_title": "Release train poll",
        **more,
    }


class Hub:
    """An in-memory GitHub REST API: the reads the train makes and the writes it records."""

    def __init__(self) -> None:
        self.data: dict[str, dict[str, Any]] = {}
        for full, files, tag in (
            (MODEL, {rt.CARGO_TOML: CARGO}, "0.15.0"),
            (SESSIONS, {"pyproject.toml": SESSIONS_PY}, "0.15.0"),
            (CLI, {"pyproject.toml": CLI_PY}, "0.14.0"),
            (WA, {"pyproject.toml": WA_PY}, "0.33.0"),
            (RS, {}, ""),
        ):
            self.data[full] = {
                "releases": [release(tag, OLD)] if tag else [],
                "pulls": [],
                "runs": {},
                "files": {(b, p): t for p, t in files.items() for b in ("mainline", BASE, "head1")},
                "refs": {"mainline": BASE, "main": BASE},
            }
        self.data[SESSIONS]["files"][("0.15.0", "pyproject.toml")] = SESSIONS_PY
        # this workflow's runs, newest first: the current run, then the previous one
        self.own_runs: list[dict[str, Any]] = [run(100, T, ""), run(99, T - timedelta(minutes=10))]
        self.annotations: dict[int, list[dict[str, str]]] = (
            {}
        )  # by job id: run id * 10 + 1 (plan), + 2 (train)
        self.plan_out: str = ""  # what the current run's plan job printed
        self.plan_result: str = "success"
        self.commits: dict[int, list[dict[str, Any]]] = {}  # by PR number; default one bot commit
        self.bump_opens: dict[str, dict[str, Any]] = {}  # the release PR a dispatched Bump opens
        self.fail: dict[str, int] = {}  # path regex -> HTTP status raised for a GET
        self.writes: list[tuple[str, str, Any]] = []

    def repo(self, full: str) -> dict[str, Any]:
        return self.data[full]

    def api(self, token: str) -> rt.Api:
        return lambda method, path, body=None: self.request(method, path, body)

    def request(self, method: str, path: str, body: Any = None) -> Any:
        for pattern, status in self.fail.items():
            if method == "GET" and re.search(pattern, path):
                raise rt.ApiError(status, f"{method} {path}: HTTP {status}")
        if method != "GET":
            self.writes.append((method, path, body))
        if path == "/user":
            return {"login": BOT, "id": 7}
        m = re.fullmatch(r"/repos/([^/]+/[^/]+)(/.*)", path)
        assert m, path
        full, rest = m.group(1), m.group(2)
        if full == OWN:
            return self.own(rest)
        d: dict[str, Any] = self.data[full]
        if rest.startswith("/releases"):
            return d["releases"]
        if rest.startswith("/pulls?"):
            q: dict[str, str] = dict(x.split("=", 1) for x in rest.split("?", 1)[1].split("&"))
            head: str | None = q.get("head")
            return [  # one page holds every PR
                p
                for p in d["pulls"]
                if p["state"] == q["state"] and q.get("page", "1") == "1"
                if head in (None, f"{full.split('/')[0]}:{p['head']['ref']}")
            ]
        if w := re.fullmatch(r"/actions/workflows/([^/]+)/runs.*", rest):
            runs: list[dict[str, Any]] = d["runs"].setdefault(w.group(1), [])
            if "per_page=10" in rest and not any(r["id"] == 5000 for r in runs):
                runs.append(run(5000, T))  # the run a dispatch started, already done
                if full in self.bump_opens:
                    d["pulls"].append(self.bump_opens.pop(full))
            return {"workflow_runs": runs}
        if c := re.fullmatch(r"/actions/runs/(\d+)/jobs.*", rest):
            return {"jobs": d["jobs"][int(c.group(1))]}
        if c := re.fullmatch(r"/actions/jobs/(\d+)/logs", rest):
            return d["logs"][int(c.group(1))]
        if c := re.fullmatch(r"/actions/runs\?head_sha=(\w+).*", rest):
            return {"workflow_runs": [r for r in d.get("ci", []) if r["head_sha"] == c.group(1)]}
        if c := re.fullmatch(r"/contents/(.+)\?ref=(.+)", rest):
            text: str = d["files"][c.group(2), c.group(1)]
            return {"content": base64.b64encode(text.encode()).decode()}
        if c := re.fullmatch(r"/pulls/(\d+)/commits.*", rest):
            bot: dict[str, Any] = {"author": {"login": BOT}, "committer": {"login": BOT}}
            return self.commits.get(int(c.group(1)), [bot])
        if c := re.fullmatch(r"/git/ref/heads/(.+)", rest):
            if c.group(1) not in d["refs"]:
                raise rt.ApiError(404, "no ref")
            return {"object": {"sha": d["refs"][c.group(1)]}}
        if re.fullmatch(r"/git/commits/\w+", rest):
            return {"tree": {"sha": "tree1"}}
        if rest in ("/git/trees", "/git/commits"):
            return {"sha": "commit2"}
        if rest == "/pulls":
            number: int = 200 + len(self.wrote("POST", "/pulls"))
            d["pulls"].append(pr(number, body["head"], full, T, body["title"], sha="commit2"))
            return d["pulls"][-1]
        if (c := re.fullmatch(r"/pulls/(\d+)", rest)) and method == "PATCH":
            for p in d["pulls"]:
                if p["number"] == int(c.group(1)):
                    p.update(body)
        return None

    def own(self, rest: str) -> Any:
        if c := re.fullmatch(r"/actions/runs/(\d+)/jobs.*", rest):
            rid: int = int(c.group(1))
            return {
                "jobs": [
                    {"id": rid * 10 + 1, "name": "plan"},
                    {"id": rid * 10 + 2, "name": "train"},
                ]
            }
        if c := re.fullmatch(r"/check-runs/(\d+)/annotations.*", rest):
            return self.annotations.get(int(c.group(1)), [])
        return {"workflow_runs": self.own_runs}

    def wrote(self, method: str, suffix: str) -> list[Any]:
        return [b for m, p, b in self.writes if m == method and p.endswith(suffix)]


class Reg(rt.Registry):
    def __init__(self) -> None:
        self.crates: dict[str, str] = dict(re.findall(r'(\S+) = "(\S+)"', CARGO))

    def newest_crate(self, crate: str) -> tuple[str, datetime]:
        return self.crates[crate], OLD

    def pypi_upload(self, package: str, version: str) -> datetime | None:
        return OLD


class Resp(io.BytesIO):
    status: int = 200


class SlackServer:
    """Webhooks by URL: each answers a status, records the URLs it was posted to."""

    def __init__(self, answers: dict[str, int] | None = None) -> None:
        self.answers: dict[str, int] = answers or {}
        self.urls: list[str] = []

    def __call__(self, req: Any, timeout: float) -> Any:
        self.urls.append(req.full_url)
        status: int = self.answers.get(req.full_url, 200)
        if status >= 400:
            raise urllib.error.HTTPError(req.full_url, status, "no", {}, io.BytesIO(b"bad"))  # type: ignore[arg-type]
        return Resp()


DEFAULT_HOOK: str = "https://hooks.example/default-secret"
ACTION_HOOK: str = "https://hooks.example/action-secret"


class Killed(BaseException):
    """The plan job's tool ran past the job's timeout: the job dies there."""


def fake_rust(r: rt.Repo, crates: dict[str, str], head: str) -> tuple[dict[str, str], str | None]:
    """What cargo would write for the Hub's Cargo.toml."""
    cargo: str = CARGO
    for crate, version in crates.items():
        cargo = rt.set_cargo(cargo, crate, version)
    return {rt.CARGO_TOML: cargo, rt.CARGO_LOCK: lock(crates), rt.LICENSES: "licenses"}, None


def train(hub: Hub, reg: Reg | None = None, **kw: Any) -> rt.Train:
    """The train job's Train, with no plan."""
    return rt.Train(
        rt.PROFILES[OWN],
        hub.api,
        reg or Reg(),
        own_repo=OWN,
        run_id=int(hub.own_runs[0]["id"]),
        now=lambda: T,
        sleep=lambda s: None,
        **kw,
    )


def make(
    hub: Hub,
    reg: Reg | None = None,
    *,
    dry: bool = False,
    kickoff: bool = False,
    check: Callable[[rt.Repo], bool] = lambda r: False,
    bump: rtp.Bump = fake_rust,
    retry: bool = False,
    server: SlackServer | None = None,
) -> rt.Train:
    """One poll's train job, after its plan job ran (with `check` and `bump` as the tools) and wrote plan.json.
    A plan that dies (Killed) leaves the plan.json it had written, as the upload step does."""
    side: rt.Train = train(hub, reg, dry=dry, kickoff_now=kickoff, plan_side=True)
    result: str = "success"
    with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stdout(io.StringIO()) as out:
        path: Path = Path(tmp) / "plan.json"
        try:
            rtp.plan(side, retry, lambda r, head: check(r), bump, path)
        except Killed:
            result = "cancelled"
        planned, error = rt.read_plan(str(path), result, rt.PROFILES[OWN], OWN, side.run_id)
    hub.plan_out, hub.plan_result = out.getvalue(), result
    hooks: rt.Webhooks = rt.Webhooks(DEFAULT_HOOK, ACTION_HOOK, opener=server or SlackServer())
    return train(
        hub, reg, dry=dry, kickoff_now=kickoff, hooks=hooks, planned=planned, plan_error=error
    )


def events(train: rt.Train) -> list[tuple[str, str]]:
    return [(b["event"], b["repo"]) for b in train.sent]


def notes_of(out: str) -> list[dict[str, str]]:
    return [
        {"title": t, "message": m}
        for t, m in re.findall(r"^::\w+ title=([\w-]+)::(.*)$", out, re.M)
    ]


def next_run(hub: Hub, out: str, minutes: int, conclusion: str = "success") -> None:
    """The current run ended with the annotations its train job printed in `out` (and its plan job in
    hub.plan_out); the next starts `minutes` after T."""
    done: dict[str, Any] = {**hub.own_runs[0], "status": "completed", "conclusion": conclusion}
    hub.annotations[done["id"] * 10 + 1] = notes_of(hub.plan_out)
    hub.annotations[done["id"] * 10 + 2] = notes_of(out)
    hub.own_runs = [
        run(done["id"] + 1, T + timedelta(minutes=minutes), ""),
        done,
        *hub.own_runs[1:],
    ]


def polls(
    hub: Hub, capsys: pytest.CaptureFixture[str], n: int, start: int = 1, **kw: Any
) -> list[rt.Train]:
    """`n` polls 10 minutes apart; a poll whose train job raised ends failed."""
    out: list[rt.Train] = []
    for i in range(n):
        t: rt.Train = make(hub, **kw)
        try:
            t.run()
            ended: str = "success" if hub.plan_result == "success" else "failure"
        except (RuntimeError, rt.ApiError):
            ended = "failure"
        out.append(t)
        next_run(hub, capsys.readouterr().out, 10 * (start + i), ended)
    return out


# -- pins -------------------------------------------------------------------------------------------------------


def test_sessions_moves_both_bounds_on_a_new_model_minor_in_a_breaking_pr() -> None:
    assert rt.sessions_pin(">= 0.15,< 0.16", "0.15.3") == ">= 0.15,< 0.16"
    hub = Hub()
    hub.repo(MODEL)["releases"].append(release("0.16.0", T - timedelta(days=2)))
    make(hub).run()
    pulls = hub.wrote("POST", f"{SESSIONS}/pulls")
    assert [p["title"] for p in pulls] == ["feat!: Require openjd-model 0.16"]
    tree = hub.wrote("POST", f"{SESSIONS}/git/trees")[0]["tree"]
    assert tree[0]["content"] == SESSIONS_016


def test_cli_raises_only_the_upper_bound() -> None:
    assert rt.cli_pin(">= 0.13,< 0.15", "0.15.2") == ">= 0.13,< 0.16"
    assert rt.cli_pin(">= 0.13,< 0.15", "0.14.9") == ">= 0.13,< 0.15"


def test_wa_pins_sessions_exactly_and_copies_the_model_range_from_the_sessions_tag() -> None:
    hub = Hub()
    hub.repo(SESSIONS)["releases"].append(release("0.16.1", T - timedelta(days=2)))
    hub.repo(SESSIONS)["files"][("0.16.1", "pyproject.toml")] = SESSIONS_016
    make(hub).run()
    pulls = hub.wrote("POST", f"{WA}/pulls")
    assert [p["title"] for p in pulls] == [
        "chore(deps): bump openjd-sessions to 0.16.1 and openjd-model to 0.16"
    ]
    tree = hub.wrote("POST", f"{WA}/git/trees")[0]["tree"][0]["content"]
    assert '"openjd-sessions == 0.16.1"' in tree and '"openjd-model >= 0.16,< 0.17"' in tree


def test_every_repository_in_both_organizations_is_called_with_ci_token() -> None:
    hub = Hub()
    hub.repo(SESSIONS)["releases"].append(release("0.16.1", T - timedelta(days=2)))
    hub.repo(SESSIONS)["files"][("0.16.1", "pyproject.toml")] = SESSIONS_016
    calls: list[tuple[str, str]] = []
    api: Callable[[str], rt.Api] = hub.api

    def recording(token: str) -> rt.Api:
        call: rt.Api = api(token)

        def wrapped(method: str, path: str, body: Any = None) -> Any:
            calls.append((token, path))
            return call(method, path, body)

        return wrapped

    hub.api = recording  # type: ignore[method-assign]
    make(hub).run()
    others: set[str] = {t for t, p in calls if not p.startswith(f"/repos/{OWN}/")}
    assert others == {"CI_TOKEN"}
    assert ("CI_TOKEN", "/user") in calls
    assert hub.wrote("POST", f"{WA}/pulls") and WA.startswith("aws-deadline/")


def test_model_bump_pr_opens_with_cargo_files_when_the_licenses_cannot_be_regenerated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def clone(repo: rt.Repo, into: Path, full_history: bool, head: str) -> Path:
        (into / "rust-bindings").mkdir(parents=True)
        (into / rt.CARGO_TOML).write_text(CARGO, encoding="utf-8")
        (into / "Cargo.lock").write_text("lock", encoding="utf-8")
        return into

    def tool(args: list[str], cwd: Path | None = None, check: bool = True) -> Any:
        if args[0] == "bash":
            raise RuntimeError("bash scripts/check_third_party_licenses.sh failed: wheel build")
        if args[:2] == ["cargo", "update"] and cwd:
            (cwd / "Cargo.lock").write_text(lock({"openjd-sessions": "0.13.0"}), encoding="utf-8")
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(rtp, "_clone", clone)
    monkeypatch.setattr(rtp, "_run", tool)
    monkeypatch.setattr(shutil, "which", lambda name: "/bin/cargo-about")
    hub, reg = Hub(), Reg()
    reg.crates["openjd-sessions"] = "0.13.0"
    make(hub, reg, bump=rtp.rust_bump).run()
    pulls = hub.wrote("POST", f"{MODEL}/pulls")
    assert [p["title"] for p in pulls] == [
        "chore(deps): bump openjd-rs crates (openjd-sessions 0.13.0)"
    ]
    assert "`bash scripts/check_third_party_licenses.sh --update`" in pulls[0]["body"]
    tree = {e["path"]: e["content"] for e in hub.wrote("POST", f"{MODEL}/git/trees")[0]["tree"]}
    assert tree == {
        "Cargo.lock": lock({"openjd-sessions": "0.13.0"}),
        rt.CARGO_TOML: CARGO.replace('sessions = "0.12.1"', 'sessions = "0.13.0"'),
    }
    assert "::warning title=release-train-licenses::" in hub.plan_out


# -- bump PRs ---------------------------------------------------------------------------------------------------


def test_a_superseded_untouched_pr_is_closed_and_a_rerun_opens_no_duplicate() -> None:
    hub = Hub()
    hub.repo(MODEL)["releases"].append(release("0.17.0", T - timedelta(days=2)))
    old = pr(7, "release-train/bump-0000aaaa", SESSIONS, T - timedelta(days=1), sha="old")
    hub.repo(SESSIONS)["pulls"].append(old)
    hub.repo(SESSIONS)["files"][("old", "pyproject.toml")] = SESSIONS_016
    make(hub).run()
    assert [p["title"] for p in hub.wrote("POST", f"{SESSIONS}/pulls")] == [
        "feat!: Require openjd-model 0.17"
    ]
    assert hub.wrote("PATCH", f"{SESSIONS}/pulls/7") == [{"state": "closed"}]
    content: str = hub.wrote("POST", f"{SESSIONS}/git/trees")[0]["tree"][0]["content"]
    hub.repo(SESSIONS)["files"][("commit2", "pyproject.toml")] = content
    hub.writes.clear()
    make(hub).run()
    assert hub.wrote("POST", "/pulls") == []


# -- config -----------------------------------------------------------------------------------------------------


def test_the_profile_comes_from_the_workflows_repository_and_any_other_is_refused() -> None:
    assert rt.profile(OWN).repos["wa"].full == WA
    fork: rt.Config = rt.profile("seant-aws/openjd-dot-github")
    assert (fork.repos["model"].full, fork.repos["model"].branch) == (
        "seant-aws/openjd-model-for-python",
        "rt-ci",
    )
    with pytest.raises(ValueError, match="runs only in OpenJobDescription/.github"):
        rt.profile("someone/.github")
    assert "RELEASE_TRAIN_CONFIG" not in WORKFLOW.read_text()


# -- releases ---------------------------------------------------------------------------------------------------


def test_kickoff_is_held_while_a_parent_settles_or_the_repos_own_bump_is_pending() -> None:
    reg = Reg()
    reg.crates["openjd-model"] = "0.18.1"
    train = make(Hub(), reg, kickoff=True, check=lambda r: True, dry=True)
    train.run()
    assert "model: dry run, would open" in "\n".join(train.log)
    assert any(
        x.startswith("model:") and x.endswith("kickoff held (own bump pending)") for x in train.log
    )
    assert any(x.startswith("sessions:") and x.endswith("kickoff held (model)") for x in train.log)
    assert not any("would dispatch" in x for x in train.log)


def _merged_pr(hub: Hub, full: str) -> None:
    merged: datetime = T - timedelta(hours=2)
    hub.repo(full)["pulls"].append(
        pr(9, "release-train/bump-1111bbbb", full, merged, merged=merged)
    )


def test_a_merged_bump_pr_dispatches_release_bump_once() -> None:
    hub = Hub()
    _merged_pr(hub, MODEL)
    make(hub).run()
    assert hub.wrote("POST", f"{MODEL}/actions/workflows/release_bump.yml/dispatches") == [
        {"ref": "mainline"}
    ]
    hub.writes.clear()
    make(hub).run()
    assert hub.wrote("POST", "/dispatches") == []


@pytest.mark.parametrize(
    ("log", "noop"),
    [
        pytest.param(
            "No release will be made, 0.15.0 has already been released!\n", True, id="noop"
        ),
        pytest.param("error: push rejected\n", False, id="other-error"),
    ],
)
def test_a_bump_that_released_nothing_settles_the_parent_and_another_failure_does_not(
    log: str, noop: bool
) -> None:
    hub = Hub()
    _merged_pr(hub, MODEL)
    hub.repo(MODEL)["releases"].append(release("0.16.0", T - timedelta(days=2)))
    hub.repo(MODEL)["runs"][rt.BUMP_WORKFLOW] = [run(5100, T - timedelta(minutes=6), "failure")]
    steps = [{"name": "NextSemver", "conclusion": "failure"}]
    hub.repo(MODEL)["jobs"] = {5100: [{"id": 510, "conclusion": "failure", "steps": steps}]}
    hub.repo(MODEL)["logs"] = {510: log}
    make(hub).run()
    assert len(hub.wrote("POST", f"{SESSIONS}/pulls")) == (1 if noop else 0)


# -- Slack ------------------------------------------------------------------------------------------------------


def test_an_event_is_posted_exactly_once_across_two_runs(
    capsys: pytest.CaptureFixture[str],
) -> None:
    hub = Hub()
    hub.repo(CLI)["releases"].append(release("0.14.1", T - timedelta(minutes=5)))
    _merged_pr(hub, SESSIONS)
    hub.bump_opens[SESSIONS] = pr(
        12, "bump/0.16.0", SESSIONS, T + timedelta(minutes=3), "chore(release): 0.16.0"
    )
    first = make(hub)
    first.run()
    assert events(first) == [("released", CLI), ("release_pr_opened", SESSIONS)]
    next_run(hub, capsys.readouterr().out, 10)
    second = make(hub)
    second.run()
    assert events(second) == []


@pytest.mark.parametrize(
    ("attempt", "steps", "posted"),
    [
        pytest.param(1, [{"name": "Run Linting"}], True, id="first-attempt"),
        pytest.param(2, [{"name": "Run Linting"}], False, id="rerun"),
        pytest.param(1, [], False, id="runner-only"),
    ],
)
def test_bump_ci_failed_is_posted_for_a_first_attempt_failure_with_steps_only(
    attempt: int, steps: list[dict[str, str]], posted: bool
) -> None:
    hub = Hub()
    hub.repo(SESSIONS)["pulls"].append(pr(7, "release-train/bump-0000aaaa", SESSIONS, OLD))
    ci = run(31, T - timedelta(minutes=6), "failure", name="Code Quality", head_sha="head1")
    hub.repo(SESSIONS)["ci"] = [{**ci, "run_attempt": attempt}]
    hub.repo(SESSIONS)["jobs"] = {31: [{"conclusion": "failure", "steps": steps}]}
    train = make(hub)
    train.run()
    assert events(train) == ([("bump_ci_failed", SESSIONS)] if posted else [])


@pytest.mark.parametrize(
    ("status", "urls"),
    [
        pytest.param(400, [ACTION_HOOK, DEFAULT_HOOK], id="4xx-falls-back"),
        pytest.param(503, [ACTION_HOOK], id="5xx-not-repeated"),
    ],
)
def test_an_action_post_falls_back_to_the_default_webhook_only_on_a_4xx_and_never_prints_a_url(
    status: int, urls: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    server = SlackServer({ACTION_HOOK: status})
    make(Hub(), server=server).post("bump_ci_failed", SESSIONS, "x", "", "", "", "", "fix x 7")
    assert server.urls == urls
    out: str = capsys.readouterr().out
    assert f"not sent: HTTP {status}" in out and "hooks.example" not in out


# -- errors, schedule -------------------------------------------------------------------------------------------


def test_a_failing_repo_does_not_stop_the_others_and_alerts_once(
    capsys: pytest.CaptureFixture[str],
) -> None:
    hub, reg = Hub(), Reg()
    reg.crates["openjd-expr"] = "0.18.2"
    hub.fail[rf"^/repos/{WA}/"] = 401
    first = make(hub, reg)
    assert first.run() == 0
    assert len(hub.wrote("POST", f"{MODEL}/pulls")) == 1
    assert events(first) == [("workflow_error", WA)]
    next_run(hub, capsys.readouterr().out, 10)
    second = make(hub, reg)
    second.run()
    assert ("workflow_error", WA) not in events(second)


def test_a_disabled_run_is_skipped_so_it_never_starts_the_next_window() -> None:
    jobs: dict[str, Any] = yaml.safe_load(WORKFLOW.read_text())["jobs"]
    enabled: str = "vars.RELEASE_TRAIN_ENABLED == 'true' || inputs.dry_run"
    assert (jobs["plan"]["if"], jobs["train"]["if"]) == (enabled, f"always() && ({enabled})")
    runs = [run(1, T - timedelta(minutes=30)), run(2, T - timedelta(minutes=10), "skipped")]
    assert rt.window(runs, 9, T) == (T - timedelta(minutes=30), 1)


# -- the job split: what runs where (P1, P2, P9, P13) ------------------------------------------------------------

THIRD_PARTY = re.compile(r"pip|cargo|maturin|npx|npm|\buv\b|git clone|semantic-release|_plan\.py")
TRUSTED = ("actions/checkout@", "actions/setup-python@", "actions/download-artifact@")


def test_jobs_with_secrets_run_no_third_party_tools() -> None:
    jobs: dict[str, Any] = yaml.safe_load(WORKFLOW.read_text())["jobs"]
    held: list[str] = [n for n, j in jobs.items() if "environment" in j or "secrets." in str(j)]
    assert held == ["train"]
    for step in jobs["train"]["steps"]:
        if "uses" in step:
            assert step["uses"].startswith(TRUSTED) and re.search(r"@[0-9a-f]{40}$", step["uses"])
        else:
            assert step["run"].startswith("python .github/scripts/release_train.py")
            assert not THIRD_PARTY.search(step["run"])


def test_the_plan_job_has_no_secrets_environment_or_write_permissions() -> None:
    doc: dict[str, Any] = yaml.safe_load(WORKFLOW.read_text())
    plan: dict[str, Any] = doc["jobs"]["plan"]
    assert doc["permissions"] == {} and "environment" not in plan and "secrets." not in str(plan)
    assert set(plan["permissions"].values()) == {"read"}
    assert "github.token" in str(plan["steps"])  # the only credential it gets


def test_the_train_script_imports_only_the_standard_library_and_not_subprocess() -> None:
    tree: ast.Module = ast.parse((HERE / "release_train.py").read_text())
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module.split(".")[0])
    assert names <= set(sys.stdlib_module_names)
    assert "subprocess" not in names and "release_train_plan" not in names


def test_every_token_write_goes_through_write_and_none_merges_or_approves() -> None:
    source: str = (HERE / "release_train.py").read_text()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.FunctionDef):
            for call in ast.walk(node):
                api: bool = (
                    isinstance(call, ast.Call)
                    and isinstance(call.func, ast.Call)
                    and ast.unparse(call.func) == "self.api(TOKEN)"
                )
                if api and node.name != "write":
                    assert isinstance(call, ast.Call)
                    assert ast.unparse(call.args[0]) == "'GET'", node.name
    assert not re.search(r"/merge\b|/reviews\b|auto_merge|graphql", source, re.I)


def test_the_keepalive_uses_github_token() -> None:
    hub, tokens = Hub(), []
    api: Callable[[str], rt.Api] = hub.api

    def recording(token: str) -> rt.Api:
        tokens.append(token)
        return api(token)

    hub.api = recording  # type: ignore[method-assign]
    train(hub).keepalive()
    assert tokens == ["GITHUB_TOKEN"] and len(hub.wrote("PUT", "/release_train.yml/enable")) == 1


# -- plan.json is untrusted (P2) ---------------------------------------------------------------------------------


def _doc() -> dict[str, Any]:
    files: dict[str, str] = fake_rust(
        rt.PROFILES[OWN].repos["model"], {"openjd-sessions": "0.13.0"}, BASE
    )[0]
    kickoff: dict[str, Any] = {"repo": "cli", "head": BASE, "releasable": True, "error": None}
    rust: dict[str, Any] = {"repo": "model", "head": BASE, "crates": {"openjd-sessions": "0.13.0"}}
    rust |= {"files": files, "licenses_error": None, "error": None}
    doc: dict[str, Any] = {"schema": 1, "run_id": 100, "profile": OWN, "epoch": iso(T)}
    return doc | {"kickoff": [kickoff], "rust": rust, "capped": []}


def _set(path: str, value: Any) -> Callable[[dict[str, Any]], None]:
    """Set the value at `path` (keys joined by " > ")."""

    def change(doc: dict[str, Any]) -> None:
        *parents, last = path.split(" > ")
        node: Any = doc
        for p in parents:
            node = node[int(p)] if p.isdigit() else node[p]
        node[last] = value

    return change


@pytest.mark.parametrize(
    ("change", "message"),
    [
        pytest.param(_set("extra", 1), "exactly the keys", id="unknown-key"),
        pytest.param(_set("kickoff > 0 > extra", 1), "exactly the keys", id="unknown-kickoff-key"),
        pytest.param(_set("kickoff > 0 > repo", "rs"), "outside this profile", id="repo-outside"),
        pytest.param(_set("rust > files > setup.py", "x"), "rust files", id="other-file"),
        pytest.param(
            _set("rust > files > Cargo.lock", "x" * (rt.PLAN_FILE_MAX + 1)), "at most", id="big"
        ),
        pytest.param(_set("rust > files > Cargo.lock", "\ud800"), "not UTF-8", id="not-utf8"),
        pytest.param(
            _set("rust > crates > openjd-sessions", "0.13.0-rc1"), "version", id="version"
        ),
        pytest.param(_set("kickoff > 0 > head", "HEAD"), "head must match", id="sha"),
        pytest.param(_set("run_id", 99), "another run", id="run-id"),
        pytest.param(_set("kickoff > 0 > error", "x" * 301), "printable", id="long-error"),
        pytest.param(_set("rust > error", "a\n::warning::b"), "printable", id="newline-error"),
        pytest.param(_set("capped", ["rust:../x"]), "capped entry", id="capped"),
        pytest.param(_set("kickoff > 0 > releasable", 1), "releasable", id="releasable-int"),
    ],
)
def test_a_plan_artifact_that_breaks_a_rule_is_refused_whole(
    change: Callable[[dict[str, Any]], None], message: str
) -> None:
    good: dict[str, Any] = _doc()
    assert rt.validate_plan(json.dumps(good), rt.PROFILES[OWN], OWN, 100) == good
    change(good)
    with pytest.raises(rt.PlanError, match=re.escape(message)):
        rt.validate_plan(json.dumps(good), rt.PROFILES[OWN], OWN, 100)


@pytest.mark.parametrize(
    ("change", "outcome"),
    [
        pytest.param(lambda d: None, "opened #", id="valid"),
        pytest.param(_set("rust > head", "2" * 40), "waiting", id="other-head"),
        pytest.param(
            _set("rust > crates", {"openjd-expr": "0.18.2"}), "waiting", id="other-crates"
        ),
        pytest.param(
            _set("rust > files > rust-bindings/Cargo.toml", CARGO + 'evil = "1"\n'),
            "ERROR RuntimeError: the plan job's rust-bindings/Cargo.toml is not the pin change alone",
            id="cargo-toml",
        ),
        pytest.param(
            _set("rust > files > Cargo.lock", lock({"openjd-sessions": "0.12.9"})),
            "does not hold openjd-sessions 0.13.0",
            id="lock-version",
        ),
        pytest.param(
            _set(
                "rust > files > Cargo.lock",
                lock({"openjd-sessions": "0.13.0"}).replace(CRATES_IO, "git+https://x.example/y"),
            ),
            "a source other than crates.io",
            id="lock-source",
        ),
    ],
)
def test_the_rust_bump_is_used_only_for_the_head_and_crates_this_job_reads(
    change: Callable[[dict[str, Any]], None], outcome: str
) -> None:
    hub, reg = Hub(), Reg()
    reg.crates["openjd-sessions"] = "0.13.0"
    doc: dict[str, Any] = _doc()
    doc["kickoff"], doc["epoch"] = [], iso(rt.epoch(hub.own_runs, T, False))
    change(doc)
    t: rt.Train = train(
        hub, reg, planned=rt.validate_plan(json.dumps(doc), rt.PROFILES[OWN], OWN, 100)
    )
    t.run()
    model: str = next(
        x for x in t.log if x.startswith("model: ") and ("ERROR" in x or "#" in x or "wait" in x)
    )
    assert outcome in model
    assert len(hub.wrote("POST", f"{MODEL}/pulls")) == (1 if outcome.startswith("opened") else 0)


def test_a_failed_plan_still_opens_python_bumps_dispatches_and_posts() -> None:
    hub = Hub()
    hub.repo(MODEL)["releases"].append(release("0.16.0", T - timedelta(minutes=5)))
    _merged_pr(hub, CLI)
    t: rt.Train = make(hub, check=lambda r: True)  # the plan would dispatch nothing: no kickoff
    t.planned, t.plan_error = rt.read_plan("/nonexistent", "failure", rt.PROFILES[OWN], OWN, 100)
    t.run()
    assert [p["title"] for p in hub.wrote("POST", f"{SESSIONS}/pulls")] == [
        "feat!: Require openjd-model 0.16"
    ]
    assert hub.wrote("POST", f"{CLI}/actions/workflows/release_bump.yml/dispatches")
    assert ("released", MODEL) in events(t) and ("workflow_error", OWN) in events(t)
    assert t.sent[-1]["reason"] == "RuntimeError: the plan job ended failure"


def _unhashable_repo() -> str:
    doc: dict[str, Any] = _doc()
    doc["kickoff"][0]["repo"] = []
    return json.dumps(doc)


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("[" * 100_000, id="nested"),
        pytest.param(json.dumps(_doc() | {"epoch": "2026-13-45T00:00:00Z"}), id="bad-date"),
        pytest.param(
            json.dumps(_doc()).replace('"run_id": 100', '"run_id": ' + "1" * 5000), id="long-int"
        ),
        pytest.param(_unhashable_repo(), id="unhashable-repo"),
    ],
)
def test_a_plan_that_crashes_the_validator_is_refused_and_the_train_goes_on(text: str) -> None:
    hub = Hub()
    hub.repo(MODEL)["releases"].append(release("0.16.0", T - timedelta(minutes=5)))
    with tempfile.TemporaryDirectory() as tmp:
        path: Path = Path(tmp) / "plan.json"
        path.write_text(text, encoding="utf-8")
        planned, error = rt.read_plan(str(path), "success", rt.PROFILES[OWN], OWN, 100)
    assert planned is None and error.startswith("plan.json refused: ")
    t: rt.Train = train(hub, planned=planned, plan_error=error)
    t.run()
    assert [p["title"] for p in hub.wrote("POST", f"{SESSIONS}/pulls")] == [
        "feat!: Require openjd-model 0.16"
    ]
    assert t.sent[-1]["reason"].startswith("RuntimeError: plan.json refused: ")


def test_the_train_ignores_annotations_from_the_plan_job(
    capsys: pytest.CaptureFixture[str],
) -> None:
    hub = Hub()
    make(hub).run()
    hub.plan_out = f"::warning title={rt.ERROR_TITLE}::wa: forged\n"  # hostile code in the plan job
    next_run(hub, capsys.readouterr().out, 10)
    hub.fail[rf"^/repos/{WA}/"] = 401
    t: rt.Train = make(hub)
    t.run()
    assert ("workflow_error", WA) in events(t)


def test_no_line_can_close_the_step_summary_code_block() -> None:
    lines: list[str] = [
        "plan: plan.json refused: x\n```\n# Approve [here](https://x.example)",
        "ok `y`",
    ]
    block: str = rt.summary_block(lines)
    assert block.count("`") == 6 and block.startswith("```\n") and block.endswith("\n```\n")
    assert "\n'''\n# Approve" in block


# -- the ref guard (P3) and bump PRs (P6-P8) -------------------------------------------------------------------


@pytest.mark.parametrize(
    "branch",
    [
        "main",
        "mainline",
        "refs/heads/x",
        "release-train/bump-../a",
        "release-train/bumpx",
        "release-train/bump-",
    ],
)
def test_every_ref_write_and_pr_head_goes_through_guard_branch(branch: str) -> None:
    hub = Hub()
    t: rt.Train = train(hub)
    assert rt.guard_branch("release-train/bump-0a1b2c3d") == "release-train/bump-0a1b2c3d"
    with pytest.raises(ValueError, match="refused to write"):
        t.delete_branch("model", branch)
    with pytest.raises(ValueError, match="refused to write"):
        t.write("model", "x", "POST", "/git/refs", {"ref": f"refs/heads/{branch}", "sha": BASE})
    with pytest.raises(ValueError, match="refused to write"):
        t.write("model", "x", "PATCH", f"/git/refs/heads/{branch}", {"sha": BASE})
    with pytest.raises(ValueError, match="refused to write"):
        t.write("model", "x", "POST", "/pulls", {"head": branch, "base": "mainline"})
    with pytest.raises(ValueError, match="refused to write PUT /contents/x"):
        t.write("model", "x", "PUT", "/contents/x", {"content": ""})
    assert hub.writes == []


@pytest.mark.parametrize(
    ("commits", "touched"),
    [
        pytest.param([{"author": {"login": BOT}, "committer": {"login": BOT}}], False, id="bot"),
        pytest.param(
            [{"author": {"login": BOT}, "committer": {"login": "ann"}}], True, id="committer"
        ),
        pytest.param([{"author": {"login": BOT}, "committer": None}], True, id="login-missing"),
        pytest.param([{"author": {"login": BOT}, "committer": {"login": BOT}}] * 2, True, id="two"),
    ],
)
def test_human_touched_unless_one_commit_by_the_bot_as_author_and_committer(
    commits: list[dict[str, Any]], touched: bool
) -> None:
    hub = Hub()
    hub.commits[7] = commits
    assert (
        train(hub).human_touched("sessions", pr(7, "release-train/bump-0000aaaa", SESSIONS, OLD))
        is touched
    )


@pytest.mark.parametrize(("full", "posted"), [(RS, True), ("someone/openjd-rs", False)])
def test_a_release_plz_pr_from_a_fork_is_not_announced(full: str, posted: bool) -> None:
    hub = Hub()
    hub.repo(RS)["pulls"].append(pr(5, "release-plz-2026-12-16", full, T - timedelta(minutes=5)))
    t: rt.Train = make(hub)
    t.run()
    assert (("release_pr_opened", RS) in events(t)) is posted


def test_the_bump_pr_uses_the_head_read_first_when_mainline_moves() -> None:
    hub = Hub()
    hub.repo(MODEL)["releases"].append(release("0.16.0", T - timedelta(days=2)))
    moved: str = "2" * 40
    hub.repo(SESSIONS)["refs"][
        "mainline"
    ] = moved  # a merge landed after the pins were read at mainline
    hub.repo(SESSIONS)["files"][moved, "pyproject.toml"] = SESSIONS_PY + "# merged meanwhile\n"
    make(hub).run()
    tree = hub.wrote("POST", f"{SESSIONS}/git/trees")[0]["tree"][0]["content"]
    assert tree == SESSIONS_016 + "# merged meanwhile\n"
    assert hub.wrote("POST", f"{SESSIONS}/git/commits")[0]["parents"] == [moved]


# -- the memo bounds third-party runs (P5) and survives a failed poll (P10) --------------------------------------


def _kickoff_hub() -> Hub:
    hub = Hub()
    hub.own_runs[0]["display_title"] = rt.KICKOFF_TITLE
    return hub


def test_kickoff_attempts_are_capped_at_3_per_kickoff_and_repo(
    capsys: pytest.CaptureFixture[str],
) -> None:
    hub, checked = _kickoff_hub(), []

    def check(r: rt.Repo) -> bool:
        checked.append(r.key)
        raise RuntimeError("semantic-release exited 1")

    trains: list[rt.Train] = polls(hub, capsys, 144, check=check)
    assert sorted(checked) == sorted(["model", "sessions", "cli", "wa"] * 3)
    capped: list[str] = [
        b["reason"] for t in trains for b in t.sent if "attempt cap" in b["reason"]
    ]
    assert len(capped) == 1 and "kickoff:model" in capped[0]


def test_a_plan_that_times_out_still_counts_its_attempts(
    capsys: pytest.CaptureFixture[str],
) -> None:
    hub, checked = _kickoff_hub(), []

    def check(r: rt.Repo) -> bool:
        checked.append(r.key)
        raise Killed  # the job timed out in the tool

    polls(hub, capsys, 4, check=check)
    assert checked == ["model"] * 3


def test_retry_ignores_the_memo_once(capsys: pytest.CaptureFixture[str]) -> None:
    hub, checked = _kickoff_hub(), []

    def check(r: rt.Repo) -> bool:
        checked.append(r.key)
        raise RuntimeError("semantic-release exited 1")

    polls(hub, capsys, 4, check=check)
    assert len(checked) == 12
    polls(hub, capsys, 1, start=5, check=check, retry=True)
    assert len(checked) == 16


def test_rust_bump_attempts_are_capped_per_head_and_per_target_set(
    capsys: pytest.CaptureFixture[str],
) -> None:
    hub, reg, heads = Hub(), Reg(), []
    reg.crates["openjd-sessions"] = "0.13.0"

    def bump(r: rt.Repo, crates: dict[str, str], head: str) -> tuple[dict[str, str], str | None]:
        heads.append(head)
        raise RuntimeError("cargo update failed")

    for i, head in enumerate(("2" * 40, "3" * 40, "4" * 40)):
        hub.repo(MODEL)["refs"]["mainline"] = head
        hub.repo(MODEL)["files"][head, rt.CARGO_TOML] = CARGO
        polls(hub, capsys, 4, start=1 + 4 * i, reg=reg, bump=bump)
    assert heads == ["2" * 40] * 3 + ["3" * 40] * 3


def _printed_memo(memo: dict[str, Any], capsys: pytest.CaptureFixture[str]) -> dict[str, Any]:
    rtp.print_memo(memo)
    text: str = capsys.readouterr().out.split("::", 2)[2].strip()
    assert len(text) <= rtp.MEMO_MAX
    printed: dict[str, Any] | None = rtp.parse_memo(text)
    assert printed is not None
    return printed


def test_the_memo_keeps_the_newest_target_sets_and_never_trims_the_set_in_use(
    capsys: pytest.CaptureFixture[str],
) -> None:
    def full(digit: str) -> dict[str, Any]:  # a set at its caps: RUST_SET_CAP heads
        heads: dict[str, int] = {f"{digit}{i}".ljust(40, "0"): 1 for i in range(rtp.RUST_SET_CAP)}
        return {"total": rtp.RUST_SET_CAP, "heads": heads}

    kickoff: dict[str, Any] = {
        k: {"head": "f" * 40, "attempts": rtp.KICKOFF_CAP, "outcome": None} for k in rt.ORDER[1:]
    }
    memo: dict[str, Any] = {"seq": 1, "epoch": iso(T), "kickoff": kickoff}
    memo["rust"] = {"aaaaaaaa": full("a"), "bbbbbbbb": full("b"), "cccccccc": full("c")}
    printed: dict[str, Any] = _printed_memo(memo, capsys)
    assert printed["rust"] == {"bbbbbbbb": full("b"), "cccccccc": full("c")}
    assert printed["kickoff"] == kickoff
    big: dict[str, Any] = {"total": 6, "heads": {f"{i:040d}": 1 for i in range(60)}}  # forged
    memo = {
        "seq": 1,
        "epoch": iso(T),
        "kickoff": {},
        "rust": {"aaaaaaaa": full("a"), "dddddddd": big},
    }
    rtp.print_memo(memo)
    assert list(memo["rust"]) == ["dddddddd"]


@pytest.mark.parametrize("which", ["kickoff", "rust"])
def test_the_train_fails_one_poll_and_succeeds_the_next(
    which: str, capsys: pytest.CaptureFixture[str]
) -> None:
    hub, reg, checked, bumped = _kickoff_hub(), Reg(), [], []
    if which == "rust":
        reg.crates["openjd-sessions"] = "0.13.0"

    def check(r: rt.Repo) -> bool:
        checked.append(r.key)
        return r.key == "model"

    def bump(r: rt.Repo, crates: dict[str, str], head: str) -> tuple[dict[str, str], str | None]:
        bumped.append(head)
        return fake_rust(r, crates, head)

    hub.fail[r"/check-runs/\d*2/annotations"] = (
        500  # the train job fails; the plan job reads its own
    )
    polls(hub, capsys, 1, reg=reg, check=check, bump=bump)
    hub.fail.clear()
    polls(hub, capsys, 2, start=2, reg=reg, check=check, bump=bump)
    dispatched = hub.wrote("POST", f"{MODEL}/actions/workflows/release_bump.yml/dispatches")
    if which == "kickoff":
        assert (checked.count("model"), len(dispatched)) == (1, 1)
    else:
        assert (len(bumped), len(hub.wrote("POST", f"{MODEL}/pulls"))) == (2, 1)


# -- latency (P11) and the window (P12) --------------------------------------------------------------------------


@pytest.mark.parametrize("which", ["rust", "kickoff"])
def test_one_poll_has_no_added_delay(which: str) -> None:
    hub, reg = Hub(), Reg()
    if which == "rust":
        reg.crates["openjd-sessions"] = "0.13.0"
    hub.bump_opens[MODEL] = pr(
        12, "bump/0.16.0", MODEL, T + timedelta(minutes=3), "chore(release): 0.16.0"
    )
    t: rt.Train = make(hub, reg, kickoff=which == "kickoff", check=lambda r: r.key == "model")
    t.run()
    if which == "rust":
        assert [p["title"] for p in hub.wrote("POST", f"{MODEL}/pulls")] == [
            "chore(deps): bump openjd-rs crates (openjd-sessions 0.13.0)"
        ]
    else:
        assert hub.wrote("POST", f"{MODEL}/actions/workflows/release_bump.yml/dispatches")
        assert ("release_pr_opened", MODEL) in events(t)


def test_the_window_starts_at_the_previous_run_whatever_its_result() -> None:
    runs = [
        run(1, T - timedelta(minutes=30)),
        run(2, T - timedelta(minutes=20), "failure"),
        run(3, T - timedelta(minutes=10), "cancelled"),
    ]
    assert rt.window(runs, 9, T) == (T - timedelta(minutes=20), 2)
