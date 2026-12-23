# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# Tests of release_train.py against an in-memory GitHub, PyPI, crates.io and Slack.
# Run from .github/scripts with: python -m pytest
from __future__ import annotations

import base64
import io
import re
import shutil
import subprocess
import sys
import urllib.error
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import release_train as rt  # noqa: E402

T: datetime = datetime(2026, 12, 16, 3, 7, tzinfo=UTC)  # a Wednesday
OLD: datetime = T - timedelta(days=10)
OWN: str = "OpenJobDescription/.github"
MODEL: str = "OpenJobDescription/openjd-model-for-python"
SESSIONS: str = "OpenJobDescription/openjd-sessions-for-python"
CLI: str = "OpenJobDescription/openjd-cli"
WA: str = "aws-deadline/deadline-cloud-worker-agent"
RS: str = "OpenJobDescription/openjd-rs"
BOT: str = "train-bot"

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
                "files": {(b, p): t for p, t in files.items() for b in ("mainline", "head1")},
                "refs": {"mainline": "base1", "main": "base1"},
            }
        self.data[SESSIONS]["files"][("0.15.0", "pyproject.toml")] = SESSIONS_PY
        # this workflow's runs, newest first: the current run, then the previous one
        self.own_runs: list[dict[str, Any]] = [run(100, T, ""), run(99, T - timedelta(minutes=10))]
        self.annotations: dict[int, list[dict[str, str]]] = {}  # by run id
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
            return [{"author": {"login": BOT}}]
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
            return {"jobs": [{"id": int(c.group(1))}]}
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


def make(
    hub: Hub,
    reg: Reg | None = None,
    *,
    dry: bool = False,
    kickoff: bool = False,
    check: Callable[[rt.Repo], bool] = lambda r: False,
    server: SlackServer | None = None,
) -> rt.Train:
    def rust(r: rt.Repo, c: dict[str, str]) -> dict[str, str]:
        return {f: f"{f} {c}" for f in rt.RUST_FILES}

    return rt.Train(
        rt.config(),
        hub.api,
        reg or Reg(),
        dry=dry,
        bump_rust=rust,
        own_repo=OWN,
        run_id=int(hub.own_runs[0]["id"]),
        kickoff_now=kickoff,
        now=lambda: T,
        sleep=lambda s: None,
        check=check,
        hooks=rt.Webhooks(DEFAULT_HOOK, ACTION_HOOK, opener=server or SlackServer()),
    )


def events(train: rt.Train) -> list[tuple[str, str]]:
    return [(b["event"], b["repo"]) for b in train.sent]


def next_run(hub: Hub, out: str, minutes: int) -> None:
    """The current run succeeded with the annotations it printed in `out`; the next starts `minutes` after T."""
    done: dict[str, Any] = {**hub.own_runs[0], "status": "completed", "conclusion": "success"}
    notes = re.findall(r"^::\w+ title=([\w-]+)::(.*)$", out, re.M)
    hub.annotations[done["id"]] = [{"title": t, "message": m} for t, m in notes]
    hub.own_runs = [run(done["id"] + 1, T + timedelta(minutes=minutes), ""), done]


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
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def clone(repo: rt.Repo, into: Path, full_history: bool) -> Path:
        (into / "rust-bindings").mkdir(parents=True)
        (into / rt.CARGO_TOML).write_text(CARGO, encoding="utf-8")
        (into / "Cargo.lock").write_text("lock", encoding="utf-8")
        return into

    def tool(args: list[str], cwd: Path | None = None, check: bool = True) -> Any:
        if args[0] == "bash":
            raise RuntimeError("bash scripts/check_third_party_licenses.sh failed: wheel build")
        if args[:2] == ["cargo", "update"] and cwd:
            (cwd / "Cargo.lock").write_text("updated lock", encoding="utf-8")
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(rt, "_clone", clone)
    monkeypatch.setattr(rt, "_run", tool)
    monkeypatch.setattr(shutil, "which", lambda name: "/bin/cargo-about")
    hub, reg = Hub(), Reg()
    reg.crates["openjd-sessions"] = "0.13.0"
    train = make(hub, reg)
    train.bump_rust = rt.rust_bump
    train.run()
    pulls = hub.wrote("POST", f"{MODEL}/pulls")
    assert [p["title"] for p in pulls] == [
        "chore(deps): bump openjd-rs crates (openjd-sessions 0.13.0)"
    ]
    assert "`bash scripts/check_third_party_licenses.sh --update`" in pulls[0]["body"]
    tree = {e["path"]: e["content"] for e in hub.wrote("POST", f"{MODEL}/git/trees")[0]["tree"]}
    assert tree == {
        "Cargo.lock": "updated lock",
        rt.CARGO_TOML: CARGO.replace('sessions = "0.12.1"', 'sessions = "0.13.0"'),
    }
    assert "::warning title=release-train-licenses::" in capsys.readouterr().out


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


@pytest.mark.parametrize(
    ("text", "message"),
    [
        pytest.param(
            '{"owners": {"someone": "x"}}', "owners has unknown key 'someone'", id="owner"
        ),
        pytest.param('{"branches": {"openjd-cli": "a..b"}}', "branches.openjd-cli", id="branch"),
    ],
)
def test_a_malformed_config_is_refused(text: str, message: str) -> None:
    with pytest.raises(ValueError, match=re.escape(message)):
        rt.config(text)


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


def test_a_failing_repo_does_not_stop_the_others_alerts_once_and_posts_what_it_owes_on_recovery(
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
    next_run(hub, capsys.readouterr().out, 20)
    hub.fail.clear()
    hub.repo(WA)["releases"].append(release("0.33.1", T - timedelta(minutes=5)))
    third = make(hub, reg)
    third.run()
    assert events(third) == [("released", WA)]


def test_a_disabled_run_is_skipped_so_it_never_starts_the_next_window() -> None:
    workflow: str = (Path(__file__).parents[1] / "workflows" / "release_train.yml").read_text()
    job: str = workflow.split("\n  train:\n", 1)[1].split("\n    steps:", 1)[0]
    assert "    if: vars.RELEASE_TRAIN_ENABLED == 'true' || inputs.dry_run\n" in job + "\n"
    runs = [run(1, T - timedelta(minutes=30)), run(2, T - timedelta(minutes=10), "skipped")]
    assert rt.window(runs, 9, T) == (T - timedelta(minutes=30), 1)
