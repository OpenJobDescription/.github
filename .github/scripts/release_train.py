# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# The OpenJD release train (.github/workflows/release_train.yml): one polling run moves a release through
# openjd-rs -> openjd-model -> openjd-sessions -> {openjd-cli, deadline-cloud-worker-agent}.
#
# Every run reads the whole state from GitHub, PyPI and crates.io, so every step is idempotent and nothing is
# stored between runs. A person merges every PR; Slack says what to merge or fix.
#
# This script is the workflow's train job, which holds CI_TOKEN and the webhooks. It runs no repository or registry
# code and does not import subprocess: the kickoff check (semantic-release) and the openjd-model crate bump (cargo,
# cargo-about, the license script) run in the plan job (release_train_plan.py), which has no secrets. Its results
# reach this job as plan.json, which is validated here (read_plan) and used only for the head this job reads itself.
#   notify   posts what happened in this run's window W = (S, T]: T is this run's start, S the start of the newest
#            earlier run that ran and was not a dry run, whatever its result. Each event has one fixed time, so it
#            is posted once in normal runs; after a crash or a timeout an event may be posted twice or not at all.
#   edge     opens one bump PR per child, on a fresh release-train/bump-<hash> branch, once no parent is settling.
#   merged   dispatches the child's own Release: Bump after its bump PR is merged.
#   kickoff  in the 24 hours after the weekly epoch, dispatches Release: Bump of each repository with something
#            releasable (semantic-release --print-tag), unless a parent or its own bump is still in flight.
#   announce waits (up to 5 minutes) for the Release: Bump runs it dispatched and posts the release PRs they open
#            in the same run. Those PRs are annotated on the run, so the next run does not post them again.
# A per-repository error never stops the others: it becomes a run annotation, and a Slack post only when that
# repository was not already failing in the previous run.
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import sys
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

KICKOFF_WEEKDAY = 0  # Monday
KICKOFF_HOUR_UTC = 15
KICKOFF_TTL = timedelta(hours=24)
WINDOW_CAP = timedelta(hours=24)
FIRST_WINDOW = timedelta(hours=1)
PYPI_LAG = timedelta(minutes=15)
WAIT_FOR_RUN_S = 60.0
WAIT_POLL_S = 5.0
BUMP_WAIT_S = 300.0
BUMP_POLL_S = 15.0
CLOSED_PAGES = 5  # closed PRs are read newest update first, at most this many pages of 100

BRANCH_PREFIX = "release-train/bump-"
# The only refs the train creates or deletes, and the only PR heads it opens (guard_branch).
TRAIN_BRANCH = re.compile(re.escape(BRANCH_PREFIX) + r"[A-Za-z0-9._+-]{1,200}")
BUMP_WORKFLOW = "release_bump.yml"
# Every (method, path) Train.write sends, relative to /repos/{owner}/{repo}; anything else is refused.
WRITES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("POST", re.compile(r"/git/(?:trees|commits|refs)")),
    ("DELETE", re.compile(r"/git/refs/heads/.+")),
    ("POST", re.compile(r"/pulls")),
    ("PATCH", re.compile(r"/pulls/\d+")),  # close only (Train.write checks the body)
    ("POST", re.compile(r"/issues/\d+/comments")),
    ("POST", re.compile(r"/actions/workflows/" + re.escape(BUMP_WORKFLOW) + r"/dispatches")),
)
PUBLISH_WORKFLOW = "release_publish.yml"
SELF_WORKFLOW = "release_train.yml"
DRY_SUFFIX = "(dry run)"
KICKOFF_TITLE = "Release train kickoff"
ERROR_TITLE = "release-train-error"
ANNOUNCED_TITLE = "release-train-announced"  # message: "<key> #<number> <created_at>"
ANNOUNCED = re.compile(r"(\w+) #(\d+) (\S+Z)")
TOKEN = "CI_TOKEN"  # one token for every repository, in both organizations
CRATES = ("openjd-expr", "openjd-model", "openjd-sessions")
CARGO_TOML = "rust-bindings/Cargo.toml"
PYPROJECT = "pyproject.toml"
LICENSES = "THIRD-PARTY-LICENSES.txt"
LICENSE_SCRIPT = "bash scripts/check_third_party_licenses.sh --update"
CARGO_LOCK = "Cargo.lock"
RUST_FILES = (CARGO_TOML, CARGO_LOCK, LICENSES)
ORDER = ("rs", "model", "sessions", "cli", "wa")
RELEASE_PR = re.compile(r"chore\(release\): (\d+\.\d+\.\d+)")
VERSION_TAG = re.compile(r"\d+\.\d+\.\d+")
CRATE_TAG = re.compile(r"(openjd-[a-z-]+)-v(\d+\.\d+\.\d+)")
# plan.json (written by the plan job, which runs third-party code): its limits. The largest THIRD-PARTY-LICENSES.txt
# so far is 189 KiB; a file may be 4 times that, rounded up to a MiB.
PLAN_SCHEMA = 1
PLAN_FILE_MAX = 1 << 20
PLAN_MAX = len(RUST_FILES) * PLAN_FILE_MAX + (1 << 20)
PLAN_TEXT_MAX = 300  # an error string
PLAN_VERSION = re.compile(r"\d{1,9}\.\d{1,9}\.\d{1,9}")
PLAN_SHA = re.compile(r"[0-9a-f]{40}")
PLAN_CAPPED = re.compile(r"(kickoff:(model|sessions|cli|wa)|rust:[0-9a-f]{8})")
CRATES_IO = (
    "registry+https://github.com/rust-lang/crates.io-index",
    "sparse+https://index.crates.io/",
)
# The Release: Bump step that runs `semantic-release --strict version` (in the shared reusable bump workflow), and
# what that command prints when it exits 2 because nothing is releasable.
VERSION_STEP = "NextSemver"
NO_RELEASE = re.compile(r"No release will be made, \S+ has already been released!")
ANSI = re.compile(r"\x1b\[[0-9;]*m")
# A Release: Bump or Release: Publish run that ended like this is posted (unless the Bump released nothing).
RUN_ENDS = {"failure": "failed", "cancelled": "was cancelled", "timed_out": "timed out"}
RUN_ENDS["startup_failure"] = "failed to start"
Json = dict[str, Any]

# -- config -----------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Repo:
    key: str
    owner: str
    name: str
    branch: str
    package: str
    parents: tuple[str, ...]
    ci: tuple[str, ...] = ()  # PR CI workflows whose failure on a bump PR is posted

    @property
    def full(self) -> str:
        return f"{self.owner}/{self.name}"


@dataclass(frozen=True)
class Config:
    repos: dict[str, Repo]
    prereleases: bool = False  # whether a GitHub prerelease counts as a release
    pypi: bool = True  # whether a Python parent must be on PyPI before a child bumps to it
    title_prefix: str = ""  # put before every Slack title


OJD, AWSD, ML = "OpenJobDescription", "aws-deadline", "mainline"
# key: upstream owner, name, branch, package, parents
UPSTREAM: dict[str, tuple[str, str, str, str, str]] = {
    "rs": (OJD, "openjd-rs", "main", "openjd-rs", ""),
    "model": (OJD, "openjd-model-for-python", ML, "openjd-model", "rs"),
    "sessions": (OJD, "openjd-sessions-for-python", ML, "openjd-sessions", "model"),
    "cli": (OJD, "openjd-cli", ML, "openjd-cli", "sessions,model"),
    "wa": (AWSD, "deadline-cloud-worker-agent", ML, "deadline-cloud-worker-agent", "sessions"),
}
# key: the PR CI workflows whose failure on a bump PR is posted
CQ = "Code Quality"
CI: dict[str, str] = {"model": f"{CQ},Rust Quality", "sessions": CQ, "cli": CQ, "wa": CQ}


def _repos(owner: str | None = None, branch: str | None = None) -> dict[str, Repo]:
    """The train's repositories: upstream, or every one under `owner` on `branch` (a set of forks)."""
    repos: dict[str, Repo] = {}
    for key, (up_owner, name, up_branch, package, parents) in UPSTREAM.items():
        up: tuple[str, ...] = tuple(filter(None, parents.split(",")))
        ci: tuple[str, ...] = tuple(filter(None, CI.get(key, "").split(",")))
        repos[key] = Repo(key, owner or up_owner, name, branch or up_branch, package, up, ci)
    return repos


# The train's repositories, owners and branches are code, chosen by the repository the workflow runs in. Nothing a
# repository variable or a workflow input says can point the train at other repositories.
PROFILES: dict[str, Config] = {
    "OpenJobDescription/.github": Config(_repos()),
    # The fork test: forks of every repository, on their rt-ci branches, with prereleases as releases.
    "seant-aws/openjd-dot-github": Config(
        _repos("seant-aws", "rt-ci"), prereleases=True, pypi=False, title_prefix="[fork test] "
    ),
}


def profile(repository: str) -> Config:
    """The train's config for the repository the workflow runs in (GITHUB_REPOSITORY); any other is refused."""
    if repository not in PROFILES:
        raise ValueError(f"the release train runs only in {', '.join(sorted(PROFILES))}")
    return PROFILES[repository]


def guard_branch(branch: str) -> str:
    """`branch` when it is a train branch (release-train/bump-*); a ValueError for anything else. Every ref the
    train writes and every PR head it opens goes through here (Train.write), so a mistake in later code cannot
    touch a default or release branch. It does not limit what a stolen token can do."""
    if not TRAIN_BRANCH.fullmatch(branch) or ".." in branch:
        raise ValueError(f"refused to write ref {branch!r}: not a {BRANCH_PREFIX}* branch")
    return branch


def parse_time(text: Any) -> datetime:
    return datetime.fromisoformat(str(text).replace("Z", "+00:00")).astimezone(UTC)


def _iso(t: datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


# -- HTTP: GitHub, crates.io, PyPI ------------------------------------------------------------------------------


class ApiError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None  # fetch() follows a redirect itself, so a token never goes to another host


_OPEN: Callable[..., Any] = urllib.request.build_opener(_NoRedirect()).open
Api = Callable[..., Any]  # (method, path, body=None) -> the JSON answer, or the text of a job log


def fetch(
    method: str,
    url: str,
    headers: dict[str, str] | None = None,
    body: Any = None,
    opener: Callable[..., Any] = _OPEN,
    hops: int = 3,
) -> str:
    """One HTTPS request; the answer as text. A GET is retried 3 times on a 5xx, 429 or connection error, and
    follows a redirect without the headers when it leaves the host (a job log is served from a signed storage
    URL). A write is sent once: one answered with an error may still have landed, and a second dispatch would
    start a second Release: Bump."""
    sent: dict[str, str] = {"User-Agent": "openjd-release-train", **(headers or {})}
    data: bytes | None = json.dumps(body).encode() if body is not None else None
    shown: str = f"{method} {urllib.parse.urlsplit(url).path}"
    attempts: int = 3 if method == "GET" else 1
    for attempt in range(1, attempts + 1):
        try:
            req = urllib.request.Request(url, data=data, method=method, headers=sent)
            with opener(req, timeout=30) as resp:
                return str(resp.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as e:
            to: str | None = e.headers.get("Location") if e.headers else None
            if method == "GET" and e.code in (301, 302, 303, 307, 308) and to and hops > 0:
                nxt: str = urllib.parse.urljoin(url, to)
                same: bool = urllib.parse.urlsplit(nxt).netloc == urllib.parse.urlsplit(url).netloc
                return fetch("GET", nxt, headers if same else {}, None, opener, hops - 1)
            if (e.code < 500 and e.code != 429) or attempt == attempts:
                raise ApiError(e.code, f"{shown}: HTTP {e.code}") from None
        except (urllib.error.URLError, OSError) as e:
            if attempt == attempts:
                raise ApiError(0, f"{shown}: {type(e).__name__}") from None
        time.sleep(2.0 * attempt)
    raise AssertionError("unreachable")


def github(token: str, opener: Callable[..., Any] = _OPEN) -> Api:
    """The GitHub REST API with one token."""
    auth: dict[str, str] = {
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    auth["Accept"] = "application/vnd.github+json"

    def call(method: str, path: str, body: Any = None) -> Any:
        text: str = fetch(method, f"https://api.github.com{path}", auth, body, opener)
        return text if path.endswith("/logs") else json.loads(text) if text.strip() else None

    return call


class Registry:
    """crates.io and PyPI, read anonymously."""

    def newest_crate(self, crate: str) -> tuple[str, datetime]:
        url: str = f"https://crates.io/api/v1/crates/{crate}"
        doc: Json = json.loads(fetch("GET", url, {"Accept": "application/json"}))
        version: str = str(doc["crate"]["max_stable_version"])
        made: list[str] = [
            v["created_at"] for v in doc.get("versions") or [] if v.get("num") == version
        ]
        return version, parse_time(made[0]) if made else datetime.now(UTC)

    def pypi_upload(self, package: str, version: str) -> datetime | None:
        """The earliest upload time of `package` `version` on PyPI, None while PyPI does not serve it."""
        try:
            url: str = f"https://pypi.org/pypi/{package}/{version}/json"
            doc: Json = json.loads(fetch("GET", url, {"Accept": "application/json"}))
        except ApiError as e:
            if e.status == 404:
                return None
            raise
        return min(
            (parse_time(u["upload_time_iso_8601"]) for u in doc.get("urls") or []), default=None
        )


# -- pins: located by requirement name, rewritten on their own line -------------------------------------------

_CLAUSE = re.compile(r"(===|==|~=|!=|<=|>=|<|>)(\s*)([^\s,;]+)")
_REQUIREMENT = re.compile(
    r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*(?:\[[^\]]*\])?\s*([^;]*?)\s*(?:;.*)?"
)


def _norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def ver(text: str) -> tuple[int, ...]:
    """A release version X.Y.Z (or X.Y, X) as a comparable tuple."""
    parts: list[int] = [int(p) for p in text.strip().split(".")]
    return tuple(parts + [0] * (3 - len(parts)))


def find_python(text: str, name: str) -> tuple[str, str] | None:
    """`name`'s requirement in pyproject.toml's [project] dependencies: (the requirement, its version spec)."""
    for req in tomllib.loads(text).get("project", {}).get("dependencies", []):
        match = _REQUIREMENT.fullmatch(req)
        if match and _norm(match.group(1)) == _norm(name):
            return req, match.group(2)
    return None


def set_python(text: str, name: str, spec: str) -> str:
    """`text` with `name`'s version spec replaced on the one line holding its requirement; nothing else changes."""
    req: str = (find_python(text, name) or ("", ""))[0]
    match = _REQUIREMENT.fullmatch(req)
    lines: list[str] = text.splitlines(keepends=True)
    hits: list[int] = [
        i
        for i, line in enumerate(lines)
        if not line.lstrip().startswith("#") and (f'"{req}"' in line or f"'{req}'" in line)
    ]
    if not req or match is None or len(hits) != 1:
        raise RuntimeError(f"cannot find the one line of the {name} requirement in {PYPROJECT}")
    lines[hits[0]] = lines[hits[0]].replace(
        req, req[: match.start(2)] + spec + req[match.end(2) :], 1
    )
    return "".join(lines)


def find_cargo(text: str, crate: str) -> str | None:
    """A `crate = "x.y.z"` requirement in Cargo.toml's [dependencies] (caret semantics)."""
    dep: Any = tomllib.loads(text).get("dependencies", {}).get(crate)
    return dep if isinstance(dep, str) else None


def set_cargo(text: str, crate: str, version: str) -> str:
    line = re.compile(r"^(" + re.escape(crate) + r'[ \t]*=[ \t]*")[^"]*(")', re.MULTILINE)
    if find_cargo(text, crate) is None or len(line.findall(text)) != 1:
        raise RuntimeError(f"{crate} is not one plain dependency line in {CARGO_TOML}")
    return line.sub(lambda m: m.group(1) + version + m.group(2), text)


def _clause(spec: str, op: str, new: str | None = None) -> str:
    """The version of `spec`'s `op` clause, or with `new`: `spec` with only that version replaced."""
    for c in _CLAUSE.finditer(spec):
        if c.group(1) == op:
            return c.group(3) if new is None else spec[: c.start(3)] + new + spec[c.end(3) :]
    raise ValueError(f"{spec!r} has no {op} clause")


def model_pins(current: dict[str, str], newest: dict[str, str]) -> dict[str, str]:
    """The bindings' crate requirements: each moves to the newest crates.io release, a patch included."""
    return {
        c: newest[c] if c in newest and ver(newest[c]) > ver(s) else s for c, s in current.items()
    }


def sessions_pin(spec: str, newest: str) -> str:
    """`>= A.B,< A.B+1`: on a newer openjd-model minor, both bounds move to it."""
    n: tuple[int, ...] = ver(newest)
    if n[:2] <= ver(_clause(spec, ">="))[:2]:
        return spec
    return _clause(_clause(spec, ">=", f"{n[0]}.{n[1]}"), "<", f"{n[0]}.{n[1] + 1}")


def cli_pin(spec: str, newest: str) -> str:
    """Only the upper bound moves, to `< newest.minor + 1`, once it excludes the newest release."""
    n: tuple[int, ...] = ver(newest)
    return spec if n < ver(_clause(spec, "<")) else _clause(spec, "<", f"{n[0]}.{n[1] + 1}")


def wa_pins(
    sessions_spec: str, model_spec: str, newest_sessions: str, model_at_tag: str
) -> tuple[str, str]:
    """`openjd-sessions == X.Y.Z` on any newer sessions release; the openjd-model range is the one sessions X.Y.Z
    itself requires (kept as written when the two ranges are equal)."""
    newer: bool = ver(newest_sessions) > ver(_clause(sessions_spec, "=="))
    same: bool = _clauses(model_spec) == _clauses(model_at_tag)
    sessions: str = _clause(sessions_spec, "==", newest_sessions) if newer else sessions_spec
    return sessions, model_spec if same else model_at_tag


def _clauses(spec: str) -> set[str]:
    return {re.sub(r"\s", "", c) for c in spec.split(",")}


def branch_name(targets: dict[str, str]) -> str:
    text: str = "\n".join(sorted(f"{name}={req}" for name, req in targets.items()))
    return BRANCH_PREFIX + hashlib.sha256(text.encode()).hexdigest()[:8]


# -- notify: neutral Slack posts --------------------------------------------------------------------------------

EMOJI = {
    "bump_pr_opened": "\u2b06\ufe0f",
    "bump_ci_failed": "\U0001f6e0\ufe0f",
    "release_pr_opened": "\U0001f4e6",
    "released": "\U0001f680",
    "new_model_on_pypi": "\U0001f4e5",
    "workflow_error": "\U0001f6a8",
    "kickoff_idle": "\U0001f4a4",
}
ACTION_EVENTS = frozenset({"bump_ci_failed", "new_model_on_pypi"})
PAYLOAD = ("event", "title", "repo", "version", "status", "reason", "link", "action")
PR_TITLES = {
    "bump_pr_opened": "bump PR #{} ready to review",
    "bump_ci_failed": "bump PR #{} needs a fix",
}
RS_REMINDER = "release-plz PR; close and reopen it to run CI"
WAIT_RUST = "waiting for the plan job's Rust bump"


@dataclass(frozen=True)
class Webhooks:
    """Slack Workflow webhooks. Action events go to the action webhook; one it rejects with a 4xx goes to the
    default webhook (a timeout or 5xx may follow a delivered post, so it is not repeated). Never raises, and never
    prints a webhook URL."""

    default: str
    action: str
    opener: Callable[..., Any] = urllib.request.urlopen

    def _send(self, url: str, body: dict[str, str]) -> tuple[int, str]:
        if not url.strip().startswith("https://"):
            return 0, "not sent: no https webhook is configured"
        req = urllib.request.Request(
            url.strip(), json.dumps(body).encode(), {"Content-Type": "application/json"}
        )
        try:
            with self.opener(req, timeout=10) as resp:
                status: int = int(getattr(resp, "status", 0) or 0)
        except urllib.error.HTTPError as e:
            return e.code, f"not sent: HTTP {e.code}"
        except Exception as e:  # noqa: BLE001 - a post never fails the run
            return 0, f"not sent: {type(e).__name__}"
        return status, (
            f"sent (HTTP {status})" if 200 <= status < 300 else f"not sent: HTTP {status}"
        )

    def deliver(self, body: dict[str, str]) -> str:
        action: bool = body["event"] in ACTION_EVENTS and bool(self.action.strip())
        status, outcome = self._send(self.action if action else self.default, body)
        if action and 400 <= status < 500 and self.default.strip():
            outcome += f"; default webhook: {self._send(self.default, body)[1]}"
        return outcome


# -- poll helpers -----------------------------------------------------------------------------------------------


def _dry(run: Json) -> bool:
    return str(run.get("display_title", "")).endswith(DRY_SUFFIX)


def window(runs: list[Json], current_id: int, now: datetime) -> tuple[datetime, int | None]:
    """S of W = (S, T]: the start of the newest earlier run that ran (not skipped while the train was disabled,
    not cancelled) and was not a dry run, whatever its result (capped at T-24h; T-1h when there is none), and that
    run's id. A run that failed does not hold the window back: events it missed are not posted again.
    """
    done: list[Json] = [
        r
        for r in runs
        if int(r["id"]) != current_id
        and r.get("conclusion") not in (None, "skipped", "cancelled")
        and not _dry(r)
        and parse_time(r["run_started_at"]) < now
    ]
    if not done:
        return now - FIRST_WINDOW, None
    last: Json = max(done, key=lambda r: parse_time(r["run_started_at"]))
    return max(parse_time(last["run_started_at"]), now - WINDOW_CAP), int(last["id"])


def crash_should_post(runs: list[Json], run_id: int) -> bool:
    """A crash is posted once: when the newest earlier run that ran (not a dry run, not skipped while the train was
    disabled) succeeded, or there is none. `runs` is newest first."""
    ran: list[Json] = [
        r
        for r in runs
        if int(r["id"]) != run_id and r.get("conclusion") != "skipped" and not _dry(r)
    ]
    return not ran or ran[0].get("conclusion") == "success"


def epoch(runs: list[Json], now: datetime, kickoff_now: bool) -> datetime:
    """E: the latest weekly kickoff time, or the start of a later (non-dry) kickoff run; this run's own start when
    it is a kickoff run."""
    slot: datetime = (now - timedelta(days=(now.weekday() - KICKOFF_WEEKDAY) % 7)).replace(
        hour=KICKOFF_HOUR_UTC, minute=0, second=0, microsecond=0
    )
    if slot > now:
        slot -= timedelta(days=7)
    starts: list[datetime] = [
        parse_time(r["run_started_at"]) for r in runs if r.get("display_title") == KICKOFF_TITLE
    ]
    return max([slot, *[s for s in starts if s <= now], *([now] if kickoff_now else [])])


def runner_only(jobs: list[Json]) -> bool:
    """Whether a failed CI run failed only on the runner side: every job that did not pass was cancelled, did not
    start, or failed before running any step (a job never acquired by a runner has no steps)."""
    seen: bool = False
    for job in jobs:
        conclusion: Any = job.get("conclusion")
        if conclusion in ("success", "skipped", "neutral"):
            continue
        if conclusion in ("failure", "timed_out") and job.get("steps"):
            return False
        if conclusion not in ("failure", "timed_out", "cancelled", "startup_failure"):
            return False
        seen = True
    return seen


# -- plan.json: the plan job's results, untrusted -------------------------------------------------------------
#
# {schema, run_id, profile, epoch, kickoff: [{repo, head, releasable, error}], capped: [...],
#  rust: {repo, head, crates: {crate: version}, files: {path: text}, licenses_error, error} | null}
# The plan job runs repository and crates.io code, so this file may be written by hostile code: any violation
# refuses all of it. A valid file is still only a claim about one head, used only when this job reads that head.

PLAN_KEYS = {"schema", "run_id", "profile", "epoch", "kickoff", "rust", "capped"}
KICKOFF_KEYS = {"repo", "head", "releasable", "error"}
RUST_KEYS = {"repo", "head", "crates", "files", "licenses_error", "error"}


class PlanError(ValueError):
    pass


def _keys(doc: Any, keys: set[str], what: str) -> Json:
    if not isinstance(doc, dict) or set(doc) != keys:
        raise PlanError(f"{what} must be an object with exactly the keys {sorted(keys)}")
    return doc


def _text(value: Any, what: str) -> str | None:
    """An error string: None, or at most PLAN_TEXT_MAX printable characters."""
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > PLAN_TEXT_MAX or not value.isprintable():
        raise PlanError(f"{what} must be null or at most {PLAN_TEXT_MAX} printable characters")
    return value


def _match(value: Any, pattern: re.Pattern[str], what: str) -> str:
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise PlanError(f"{what} must match {pattern.pattern}")
    return value


def validate_plan(text: str, cfg: Config, profile_name: str, run_id: int) -> Json:
    """plan.json when every rule holds, else a PlanError: the schema and keys, this run and profile, only this
    profile's repositories, only the model's three Rust files within the size caps, plain versions and SHAs.
    """
    if len(text.encode("utf-8", "replace")) > PLAN_MAX:
        raise PlanError(f"plan.json is larger than {PLAN_MAX} bytes")
    try:
        doc: Json = _keys(json.loads(text), PLAN_KEYS, "plan.json")
    except json.JSONDecodeError as e:
        raise PlanError(f"plan.json is not JSON: {e.msg}") from None
    if doc["schema"] != PLAN_SCHEMA or doc["profile"] != profile_name:
        raise PlanError("plan.json is for another schema or profile")
    if type(doc["run_id"]) is not int or doc["run_id"] != run_id:
        raise PlanError("plan.json is from another run")
    parse_time(_match(doc["epoch"], re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ"), "epoch"))
    if not isinstance(doc["kickoff"], list) or len(doc["kickoff"]) > len(ORDER):
        raise PlanError("kickoff must be a list of at most one entry per repository")
    for k in doc["kickoff"]:
        _keys(k, KICKOFF_KEYS, "a kickoff entry")
        if k["repo"] not in cfg.repos or k["repo"] == "rs":
            raise PlanError("a kickoff entry names a repository outside this profile")
        _match(k["head"], PLAN_SHA, "kickoff head")
        if not (type(k["releasable"]) is bool or k["releasable"] is None):
            raise PlanError("kickoff releasable must be true, false or null")
        _text(k["error"], "kickoff error")
    capped: Any = doc["capped"]
    if not isinstance(capped, list) or len(capped) > len(ORDER) + 1:
        raise PlanError("capped must be a short list")
    for c in capped:
        _match(c, PLAN_CAPPED, "a capped entry")
    if (rust := doc["rust"]) is not None:
        _keys(rust, RUST_KEYS, "rust")
        if rust["repo"] != "model":
            raise PlanError("rust names a repository other than model")
        _match(rust["head"], PLAN_SHA, "rust head")
        crates: Any = rust["crates"]
        if not isinstance(crates, dict) or not crates or set(crates) - set(CRATES):
            raise PlanError(f"rust crates must be some of {list(CRATES)}")
        for v in crates.values():
            _match(v, PLAN_VERSION, "a crate version")
        files: Any = rust["files"]
        if not isinstance(files, dict) or set(files) - set(RUST_FILES):
            raise PlanError(f"rust files must be some of {list(RUST_FILES)}")
        for path, body in files.items():
            if not isinstance(body, str) or len(body.encode("utf-8", "replace")) > PLAN_FILE_MAX:
                raise PlanError(f"{path} must be text of at most {PLAN_FILE_MAX} bytes")
            try:
                body.encode("utf-8")
            except UnicodeEncodeError:
                raise PlanError(f"{path} is not UTF-8") from None
        _text(rust["licenses_error"], "licenses_error")
        _text(rust["error"], "rust error")
    return doc


def read_plan(
    path: str, result: str, cfg: Config, profile_name: str, run_id: int
) -> tuple[Json | None, str]:
    """(plan.json, the plan job's error or ""). A plan job that failed but wrote a valid file still has its entries
    used; a file that breaks any rule, or that makes the validator raise anything at all, is refused whole.
    """
    error: str = "" if result == "success" else f"the plan job ended {result or 'without a result'}"
    try:
        with open(path, "rb") as f:
            raw: bytes = f.read(PLAN_MAX + 1)
    except OSError:
        return None, error or "the plan job uploaded no plan.json"
    try:
        return validate_plan(raw.decode("utf-8"), cfg, profile_name, run_id), error
    # Any exception on untrusted input (deep nesting, a bad date, a huge number, a wrong type) refuses the plan,
    # so a crafted plan.json can never stop the rest of the train.
    except Exception as e:  # noqa: BLE001
        why: str = str(e) if isinstance(e, PlanError) else f"{type(e).__name__}: {e}"
        text: str = "".join(c if c.isprintable() else " " for c in f"plan.json refused: {why}")
        return None, text[:PLAN_TEXT_MAX]


def check_lock(text: str, changed: dict[str, str]) -> None:
    """The plan's Cargo.lock: TOML, each changed crate at its target version, every package from crates.io (or the
    workspace itself). The rest of the lock diff is left to the person who reviews the bump PR."""
    try:
        packages: Any = tomllib.loads(text).get("package", [])
    except tomllib.TOMLDecodeError:
        raise RuntimeError(f"the plan job's {CARGO_LOCK} is not TOML") from None
    if not isinstance(packages, list) or not all(isinstance(p, dict) for p in packages):
        raise RuntimeError(f"the plan job's {CARGO_LOCK} has no package list")
    for crate, version in changed.items():
        if not any(p.get("name") == crate and p.get("version") == version for p in packages):
            raise RuntimeError(f"the plan job's {CARGO_LOCK} does not hold {crate} {version}")
    if bad := sorted(
        {str(p["source"]) for p in packages if p.get("source", CRATES_IO[0]) not in CRATES_IO}
    ):
        raise RuntimeError(
            f"the plan job's {CARGO_LOCK} has a source other than crates.io: {bad[0][:80]}"
        )


# -- the train --------------------------------------------------------------------------------------------------


@dataclass
class State:
    """What one repository looks like this run (fetched once; updated by this run's own actions)."""

    releases: list[Json]
    open_prs: list[Json]
    closed_prs: list[Json]
    bump_runs: list[Json]
    publish_runs: list[Json]
    busy: bool = False  # this run dispatched Release: Bump or opened a train PR


def _now() -> datetime:
    return datetime.now(UTC)


@dataclass
class Train:
    cfg: Config
    api: Callable[[str], Api]  # the GitHub API with the token in this environment variable
    registry: Registry
    dry: bool = False
    own_repo: str = ""  # this workflow's repository and run
    run_id: int = 0
    hooks: Webhooks = Webhooks("", "")
    kickoff_now: bool = False
    now: Callable[[], datetime] = _now
    sleep: Callable[[float], None] = time.sleep
    # The plan job's view (release_train_plan.py): it only reads, with this workflow's GITHUB_TOKEN, and decides
    # what to check or build for the train job. Where it cannot know (another repository's job log, the token's
    # user) it guesses the way that checks more, never less, so the train job is never a poll late.
    plan_side: bool = False
    planned: Json | None = None  # the train job's validated plan.json
    plan_error: str = ""
    T: datetime = field(default_factory=_now)
    S: datetime = field(default_factory=_now)
    E: datetime = field(default_factory=_now)
    log: list[str] = field(default_factory=list)
    sent: list[dict[str, str]] = field(default_factory=list)
    held: set[str] = field(default_factory=set)
    _st: dict[str, State] = field(default_factory=dict)
    _targets: dict[str, dict[str, str] | None] = field(default_factory=dict)
    _user: Json = field(default_factory=dict)
    _noop: dict[tuple[str, int], bool] = field(default_factory=dict)
    # release PRs posted when their Release: Bump ran, by (key, number): created_at
    announced: dict[tuple[str, int], datetime] = field(default_factory=dict)
    _dispatched: dict[str, set[int]] = field(default_factory=dict)  # key: the Bump run ids before

    # -- reads --

    def repo(self, key: str) -> Repo:
        return self.cfg.repos[key]

    def get(self, key: str, path: str) -> Any:
        return self.api(TOKEN)("GET", f"/repos/{self.repo(key).full}{path}")

    def in_w(self, t: datetime) -> bool:
        return self.S < t <= self.T

    def say(self, text: str) -> None:
        self.log.append(text)
        print(text)

    def st(self, key: str) -> State:
        if key not in self._st:

            def runs(wf: str) -> list[Json]:
                path: str = f"/actions/workflows/{wf}/runs?per_page=30"
                return [] if key == "rs" else list(self.get(key, path)["workflow_runs"])

            self._st[key] = State(
                [x for x in self.get(key, "/releases?per_page=50") if self._admitted(x)],
                list(self.get(key, "/pulls?state=open&per_page=100")),
                self._closed_prs(key),
                runs(BUMP_WORKFLOW),
                runs(PUBLISH_WORKFLOW),
            )
        return self._st[key]

    def _closed_prs(self, key: str) -> list[Json]:
        """Closed PRs, newest update first, until the page is older than both the window and the newest merged
        train PR seen (a train PR merged later was updated later, so it cannot be further down)."""
        out: list[Json] = []
        query: str = "state=closed&sort=updated&direction=desc&per_page=100"
        for page in range(1, CLOSED_PAGES + 1):
            prs: list[Json] = self.get(key, f"/pulls?{query}&page={page}")
            out += prs
            merged: list[datetime] = [parse_time(p["merged_at"]) for p in out if _merged_train(p)]
            if len(prs) < 100:
                break
            last: datetime = parse_time(prs[-1].get("updated_at") or prs[-1]["created_at"])
            if last < self.S and merged and last < max(merged):
                break
        return out

    def _admitted(self, rel: Json) -> bool:
        return (
            not rel.get("draft")
            and bool(rel.get("published_at"))
            and (self.cfg.prereleases or not rel.get("prerelease"))
        )

    def _own_pr(self, key: str, pr: Json) -> bool:
        return (
            str(((pr.get("head") or {}).get("repo") or {}).get("full_name", "")).lower()
            == self.repo(key).full.lower()
        )

    def train_prs(self, key: str, state: str) -> list[Json]:
        prs: list[Json] = self.st(key).open_prs if state == "open" else self.st(key).closed_prs
        return [p for p in prs if _train_ref(p) and self._own_pr(key, p)]

    def open_train_pr(self, key: str) -> Json | None:
        return max(self.train_prs(key, "open"), key=lambda p: int(p["number"]), default=None)

    def is_release_pr(self, key: str, pr: Json) -> bool:
        if key == "rs":
            return str(pr["head"]["ref"]).startswith("release-plz-") and self._own_pr(key, pr)
        return bool(RELEASE_PR.fullmatch(str(pr["title"]))) and self._own_pr(key, pr)

    def release_pr_open(self, key: str) -> bool:
        return any(self.is_release_pr(key, p) for p in self.st(key).open_prs)

    def newest_merged_train_pr(self, key: str) -> Json | None:
        merged: list[Json] = [p for p in self.train_prs(key, "closed") if p.get("merged_at")]
        return max(merged, key=lambda p: parse_time(p["merged_at"]), default=None)

    def newest(self, key: str) -> tuple[str, datetime] | None:
        """A parent's newest release (version, release time): crates.io for openjd-rs, else as GitHub shows it."""
        if key == "rs":
            return max((self.registry.newest_crate(c) for c in CRATES), key=lambda x: x[1])
        found: list[tuple[tuple[int, ...], str, datetime]] = [
            (ver(r["tag_name"]), str(r["tag_name"]), parse_time(r["published_at"]))
            for r in self.st(key).releases
            if VERSION_TAG.fullmatch(str(r["tag_name"]))
        ]
        return max(found)[1:] if found else None

    def content(self, key: str, path: str, ref: str) -> str:
        doc: Json = self.get(key, f"/contents/{path}?ref={urllib.parse.quote(ref, safe='')}")
        return base64.b64decode(str(doc["content"])).decode("utf-8")

    def pins(self, key: str, ref: str) -> dict[str, str]:
        """Every openjd pin of `key` at `ref`, by requirement name."""
        if key == "model":
            text: str = self.content(key, CARGO_TOML, ref)
            found: dict[str, str | None] = {c: find_cargo(text, c) for c in CRATES}
        else:
            text = self.content(key, PYPROJECT, ref)
            names: list[str] = (
                ["openjd-sessions", "openjd-model"] if key in ("cli", "wa") else ["openjd-model"]
            )
            found = {n: (find_python(text, n) or (None, None))[1] for n in names}
        if missing := [n for n, spec in found.items() if spec is None]:
            raise RuntimeError(f"{self.repo(key).name} pins no {', '.join(missing)}")
        return {n: str(spec) for n, spec in found.items()}

    def wanted(self, key: str, current: dict[str, str]) -> dict[str, str]:
        if key == "model":
            return model_pins(current, {c: self.registry.newest_crate(c)[0] for c in CRATES})
        out: dict[str, str] = dict(current)
        sessions: tuple[str, datetime] | None = (
            self.newest("sessions") if key != "sessions" else None
        )
        model: tuple[str, datetime] | None = self.newest("model")
        if key == "sessions" and model:
            out["openjd-model"] = sessions_pin(current["openjd-model"], model[0])
        elif key == "cli":
            if sessions:
                out["openjd-sessions"] = cli_pin(current["openjd-sessions"], sessions[0])
            if model:
                out["openjd-model"] = cli_pin(current["openjd-model"], model[0])
        elif key == "wa" and sessions:
            at_tag: tuple[str, str] | None = find_python(
                self.content("sessions", PYPROJECT, sessions[0]), "openjd-model"
            )
            if at_tag is None:
                raise RuntimeError(f"openjd-sessions {sessions[0]} pins no openjd-model")
            out["openjd-sessions"], out["openjd-model"] = wa_pins(
                current["openjd-sessions"], current["openjd-model"], sessions[0], at_tag[1]
            )
        return out

    def targets(self, key: str) -> dict[str, str] | None:
        """The child's full openjd pin set the train wants, or None when its default branch already has it."""
        if key not in self._targets:
            current: dict[str, str] = self.pins(key, self.repo(key).branch)
            want: dict[str, str] = self.wanted(key, current)
            self._targets[key] = want if want != current else None
        return self._targets[key]

    def released_after(self, key: str, pr: Json) -> bool:
        for rel in self.st(key).releases:
            if parse_time(rel["published_at"]) >= parse_time(pr["merged_at"]):
                cmp: Json = self.get(key, f"/compare/{pr['merge_commit_sha']}...{rel['tag_name']}")
                if cmp.get("status") in ("ahead", "identical"):
                    return True
        return False

    def noop_bump(self, key: str, run: Json) -> bool:
        """Whether a completed Release: Bump run released nothing: it succeeded without opening a release PR, or
        `semantic-release --strict version` failed it with "No release will be made" (exit 2). Any other end, or
        a log that cannot be read, is not a no-op."""
        cache: tuple[str, int] = (key, int(run["id"]))
        if cache not in self._noop:
            st: State = self.st(key)
            if run.get("conclusion") == "success":
                self._noop[cache] = not any(
                    self.is_release_pr(key, p)
                    and parse_time(p["created_at"]) >= parse_time(run["created_at"])
                    for p in st.open_prs + st.closed_prs
                )
            else:
                self._noop[cache] = run.get("conclusion") == "failure" and self._no_release(
                    key, int(run["id"])
                )
        return self._noop[cache]

    def _no_release(self, key: str, run_id: int) -> bool:
        try:
            jobs: list[Json] = self.get(
                key, f"/actions/runs/{run_id}/jobs?filter=latest&per_page=100"
            )["jobs"]
            failed: list[Json] = [
                j for j in jobs if j.get("conclusion") not in ("success", "skipped")
            ]
            for job in failed:
                steps: list[Any] = [
                    s.get("name")
                    for s in job.get("steps") or []
                    if s.get("conclusion") == "failure"
                ]
                if len(steps) != 1 or steps[0] != VERSION_STEP:
                    return False
                if not NO_RELEASE.search(
                    ANSI.sub("", str(self.get(key, f"/actions/jobs/{job['id']}/logs")))
                ):
                    return False
            return bool(failed)
        except ApiError as e:
            # The plan job cannot read other repositories' job logs: it guesses a no-op, which holds less.
            self.say(f"{key}: cannot read Release: Bump run {run_id} ({e}); treated as not a no-op")
            return self.plan_side

    def settling(self, key: str) -> bool:
        if key == "rs":
            return False  # crates are read from crates.io; its always-open release-plz PR holds nothing
        st: State = self.st(key)
        if st.busy or self.release_pr_open(key) or self.open_train_pr(key):
            return True
        if any(r.get("status") != "completed" for r in st.bump_runs + st.publish_runs):
            return True
        if self.repo(key).parents and self.targets(key) is not None:
            return True
        if (m := self.newest_merged_train_pr(key)) is None:
            return False
        return not self.released_after(key, m) and not self.noop_bump_after(key, m)

    def noop_bump_after(self, key: str, merged: Json) -> bool:
        """A completed Release: Bump run after `merged` was merged released nothing (see noop_bump)."""
        return any(
            parse_time(r["created_at"]) > parse_time(merged["merged_at"])
            and r.get("status") == "completed"
            and self.noop_bump(key, r)
            for r in self.st(key).bump_runs
        )

    def ancestors(self, key: str) -> set[str]:
        return {a for p in self.repo(key).parents for a in {p} | self.ancestors(p)}

    def user(self, key: str) -> Json:
        """The token's user (read once)."""
        if not self._user:
            self._user = dict(self.api(TOKEN)("GET", "/user"))
        return self._user

    def human_touched(self, key: str, pr: Json) -> bool:
        """Whether anyone but the train changed `pr`: anything except exactly one commit whose author and committer
        are both the train's user (an amend or rebase keeps the author but changes the committer).
        """
        # The plan job has no token user; the PR's opener stands in (the train opened its own PRs).
        login: Any = (
            (pr.get("user") or {}).get("login") if self.plan_side else self.user(key)["login"]
        )
        commits: list[Json] = self.get(key, f"/pulls/{pr['number']}/commits?per_page=100")
        return (
            not login
            or len(commits) != 1
            or any(
                (commits[0].get(who) or {}).get("login") != login for who in ("author", "committer")
            )
        )

    # -- writes --

    def write(self, key: str, what: str, method: str, path: str, body: Any = None) -> Any:
        """Every write the train sends to a repository. A write not in WRITES, a PR update other than a close, and
        a ref (create, delete) or new PR head that is not a train branch (guard_branch) are refused before anything
        is sent."""
        if not any(method == m and p.fullmatch(path) for m, p in WRITES):
            raise ValueError(
                f"refused to write {method} {path}: not a write the release train makes"
            )
        if method == "PATCH" and body != {"state": "closed"}:
            raise ValueError(f"refused to write {method} {path}: the train only closes PRs")
        if path.startswith("/git/refs"):
            ref: str = (
                str((body or {}).get("ref", "")) if method == "POST" else path[len("/git/") :]
            )
            if not ref.startswith("refs/heads/"):
                raise ValueError(f"refused to write {ref!r}: not a branch")
            guard_branch(ref[len("refs/heads/") :])
        if method == "POST" and path == "/pulls":
            guard_branch(str(body["head"]))
        if self.dry:
            return self.say(f"{key}: dry run, would {what}")
        self.say(f"{key}: {what}")
        r: Repo = self.repo(key)
        return self.api(TOKEN)(method, f"/repos/{r.full}{path}", body)

    def close(self, key: str, pr: Json, why: str) -> None:
        n: int = int(pr["number"])
        comment: Json = {"body": f"Closed by the release train: {why}."}
        self.write(key, f"comment on #{n}: {why}", "POST", f"/issues/{n}/comments", comment)
        self.write(key, f"close #{n}", "PATCH", f"/pulls/{n}", {"state": "closed"})
        self.delete_branch(key, str(pr["head"]["ref"]))

    def delete_branch(self, key: str, branch: str) -> None:
        try:
            self.write(key, f"delete branch {branch}", "DELETE", f"/git/refs/heads/{branch}")
        except ApiError as e:
            if e.status not in (404, 422):  # already gone
                raise

    def branch_exists(self, key: str, branch: str) -> bool:
        try:
            self.get(key, f"/git/ref/heads/{branch}")
        except ApiError as e:
            if e.status == 404:
                return False
            raise
        return True

    def title(self, key: str, tgt: dict[str, str], changed: list[str]) -> str:
        if key == "model":
            return f"chore(deps): bump openjd-rs crates ({', '.join(f'{c} {tgt[c]}' for c in changed)})"
        if key == "sessions":
            return f"feat!: Require openjd-model {_clause(tgt['openjd-model'], '>=')}"
        if key == "cli":
            caps: list[str] = [f"{n} < {_clause(tgt[n], '<')}" for n in tgt if n in changed]
            return f"chore(deps): allow {' and '.join(caps)}"
        sessions, model = _clause(tgt["openjd-sessions"], "=="), _clause(tgt["openjd-model"], ">=")
        return f"chore(deps): bump openjd-sessions to {sessions} and openjd-model to {model}"

    def head(self, key: str) -> str:
        """The default branch's head commit now."""
        return str(self.get(key, f"/git/ref/heads/{self.repo(key).branch}")["object"]["sha"])

    def rust_files(self, head: str, changed: dict[str, str]) -> dict[str, str] | None:
        """The plan job's Cargo.toml, Cargo.lock and THIRD-PARTY-LICENSES.txt for `changed` at `head`, checked
        against what this job reads at `head`; None when the plan has none for exactly these (wait a poll).
        """
        rust: Json | None = (self.planned or {}).get("rust")
        if rust is None or rust["head"] != head or rust["crates"] != changed:
            self.say("model: no Rust bump from the plan job for this head and these crates")
            return None
        if rust["error"]:
            raise RuntimeError(f"the plan job's Rust bump failed: {rust['error']}")
        files: dict[str, str] = dict(rust["files"])
        cargo: str = self.content("model", CARGO_TOML, head)
        for crate, version in changed.items():
            cargo = set_cargo(cargo, crate, version)
        if files.get(CARGO_TOML) != cargo:
            raise RuntimeError(f"the plan job's {CARGO_TOML} is not the pin change alone")
        check_lock(files.get(CARGO_LOCK, ""), changed)
        if rust["licenses_error"]:
            self.say(f"model: {LICENSES} not regenerated: {rust['licenses_error']}")
            files.pop(LICENSES, None)
        return files

    def open_bump_pr(self, key: str, tgt: dict[str, str]) -> Json | None:
        """A fresh branch from the base head with one commit of only the pin files, and its PR. The head is read
        first and used for the pins, the files and the parent, so a concurrent merge is never reverted. None when
        the model's Rust files are not ready (the plan job has not built them for this head)."""
        r: Repo = self.repo(key)
        branch: str = branch_name(tgt)
        head: str = self.head(key)
        current: dict[str, str] = self.pins(key, head)
        changed: dict[str, str] = {n: v for n, v in tgt.items() if v != current.get(n)}
        if key == "model":
            if (rust := self.rust_files(head, changed)) is None:
                return None
            files: dict[str, str] = rust
        else:
            text: str = self.content(key, PYPROJECT, head)
            for name, spec in changed.items():
                text = set_python(text, name, spec)
            files = {PYPROJECT: text}
        if self.branch_exists(key, branch):
            self.delete_branch(key, branch)  # a partial step of an earlier run
        title: str = self.title(key, tgt, list(changed))
        body: str = "The release train moves these pins to the newest parent releases:\n\n"
        body += "\n".join(f"- `{n}`: `{current.get(n, '')}` -> `{v}`" for n, v in changed.items())
        if key == "wa":
            body += "\n\nThe comment above the openjd-sessions pin is not updated by the train."
        if key == "model" and LICENSES not in files:
            body += f"\n\n{LICENSES} is not updated: regenerating it failed (the bindings do not build against"
            body += f" these crates). After the bindings are fixed, run `{LICENSE_SCRIPT}` and commit the result."
        body += "\n\nMerge with this title as the squash subject; the train then runs this repository's Release: Bump."
        if self.dry:
            paths: str = ", ".join(sorted(files))
            self.say(f"{key}: dry run, would open {branch} from {r.branch}: {title} ({paths})")
            return {"number": 0, "head": {"ref": branch}}
        login: str = str(self.user(key)["login"])
        email: str = f"{self.user(key)['id']}+{login}@users.noreply.github.com"
        tree: Json = {"base_tree": self.get(key, f"/git/commits/{head}")["tree"]["sha"]}
        tree["tree"] = [
            {"path": p, "mode": "100644", "type": "blob", "content": files[p]}
            for p in sorted(files)
        ]
        message: str = f"{title}\n\n{body}\n\nSigned-off-by: {login} <{email}>"
        commit: Json = {
            "message": message,
            "parents": [head],
            "author": {"name": login, "email": email},
        }
        commit["tree"] = self.write(key, "create the tree", "POST", "/git/trees", tree)["sha"]
        sha: str = self.write(key, f"commit on {head[:12]}", "POST", "/git/commits", commit)["sha"]
        ref: Json = {"ref": f"refs/heads/{branch}", "sha": sha}
        self.write(key, f"create branch {branch}", "POST", "/git/refs", ref)
        pr: Json = {"title": title, "head": branch, "base": r.branch, "body": body}
        pr = self.write(key, f"open a PR from {branch}", "POST", "/pulls", pr)
        self.say(f"{key}: opened #{pr['number']} {title}")
        self.st(key).open_prs.append(pr)  # so the rest of this run sees its branch in use
        self.st(key).busy = True
        return pr

    def dispatch(self, key: str) -> None:
        before: set[int] = {int(x["id"]) for x in self.st(key).bump_runs}
        branch: str = self.repo(key).branch
        path: str = f"/actions/workflows/{BUMP_WORKFLOW}/dispatches"
        self.write(key, f"dispatch Release: Bump on {branch}", "POST", path, {"ref": branch})
        self.st(key).busy = True
        if not self.dry:
            if self.wait_for_run(key, before):
                self._dispatched[key] = before

    def wait_for_run(self, key: str, before: set[int]) -> bool:
        """Poll the run list until the dispatched run shows up (up to 60 s), so the next run sees it."""
        waited: float = 0.0
        while True:
            runs: Json = self.get(key, f"/actions/workflows/{BUMP_WORKFLOW}/runs?per_page=10")
            if any(int(x["id"]) not in before for x in runs["workflow_runs"]):
                return True
            if waited >= WAIT_FOR_RUN_S:
                self.say(f"{key}: the dispatched Release: Bump run did not show up within 60 s")
                return False
            self.sleep(WAIT_POLL_S)
            waited += WAIT_POLL_S

    # -- the steps --

    def edge(self, key: str) -> str:
        if waiting := [p for p in self.repo(key).parents if self.settling(p)]:
            return f"waiting for {', '.join(waiting)}"
        tgt: dict[str, str] | None = self.targets(key)
        pr: Json | None = self.open_train_pr(key)
        if tgt is None:
            if pr is not None and not self.human_touched(key, pr):
                self.close(key, pr, "the pins are already updated")
                self.close_others(key, pr, "the pins are already updated")
                return f"closed #{pr['number']}"
            return "pins current"
        if self.cfg.pypi:
            missing: list[str] = []
            for p in self.repo(key).parents:
                n: tuple[str, datetime] | None = None if p == "rs" else self.newest(p)
                if n and self.registry.pypi_upload(self.repo(p).package, n[0]) is None:
                    missing.append(p)
            if missing:
                return f"waiting for {', '.join(missing)} on PyPI"
        branch: str = branch_name(tgt)
        if pr is None:
            path: str = f"/pulls?state=closed&head={self.repo(key).owner}:{branch}&per_page=100"
            if any(not p.get("merged_at") and self._own_pr(key, p) for p in self.get(key, path)):
                return f"{branch} was declined by a human"
            if (new := self.open_bump_pr(key, tgt)) is None:
                return WAIT_RUST
            return "dry run" if self.dry else f"opened #{new['number']}"
        if self.pins(key, str(pr["head"]["sha"])) == tgt:
            self.close_others(key, pr, f"superseded by #{pr['number']}")
            return f"#{pr['number']} is current"
        if not self.human_touched(key, pr):
            if (new := self.open_bump_pr(key, tgt)) is None:
                return WAIT_RUST
            self.close(key, pr, f"superseded by #{new['number']}")
            self.close_others(key, pr, f"superseded by #{new['number']}")
            return f"superseded #{pr['number']} by #{new['number']}"
        self.close_others(key, pr, f"superseded by #{pr['number']}")
        latest: list[datetime] = [n[1] for p in self.repo(key).parents if (n := self.newest(p))]
        if latest and self.in_w(max(latest)):
            why: str = f"newer parent releases are out and a person changed bump PR #{pr['number']}"
            self.post_pr("bump_ci_failed", key, pr, "stale", why)
        return f"#{pr['number']} is stale and human-touched"

    def close_others(self, key: str, keep: Json, why: str) -> None:
        """Close every open train PR older than `keep` that no person has changed."""
        for other in self.train_prs(key, "open"):
            if int(other["number"]) < int(keep["number"]) and not self.human_touched(key, other):
                self.close(key, other, why)

    def release_merged(self, key: str) -> str:
        """After a train PR is merged: delete its branch (the repository may not delete head branches on merge)
        unless an open PR uses it, then dispatch Release: Bump once."""
        if (m := self.newest_merged_train_pr(key)) is None:
            return ""
        st, branch = self.st(key), str(m["head"]["ref"])
        if all(p["head"]["ref"] != branch for p in st.open_prs) and self.branch_exists(key, branch):
            self.delete_branch(key, branch)
        if self.release_pr_open(key) or st.busy or self.released_after(key, m):
            return ""
        if any(parse_time(x["created_at"]) > parse_time(m["merged_at"]) for x in st.bump_runs):
            return ""
        self.dispatch(key)
        return f"dispatched Release: Bump for merged #{m['number']}"

    def kickoff_due(self, key: str) -> bool:
        """Within 24 hours of the epoch, nothing released or bumped since it, and not busy in this run."""
        st: State = self.st(key)
        return not (
            key == "rs"
            or self.T > self.E + KICKOFF_TTL
            or st.busy
            or any(parse_time(x["published_at"]) >= self.E for x in st.releases)
            or any(parse_time(x["created_at"]) >= self.E for x in st.bump_runs)
        )

    def kickoff_hold(self, key: str) -> str:
        """Why the kickoff waits for `key` ("" when it does not): a parent settles or its own bump is pending."""
        waiting: list[str] = sorted(a for a in self.ancestors(key) - {"rs"} if self.settling(a))
        own: bool = bool(self.repo(key).parents) and (
            self.targets(key) is not None or self.open_train_pr(key) is not None
        )
        return ", ".join(waiting) or ("own bump pending" if own else "")

    def check(self, key: str) -> bool | None:
        """The plan job's kickoff check for the head `key` has now: releasable or not, None when it has no answer
        for this head (wait a poll); a check that failed raises its error."""
        head: str = self.head(key)
        for k in (self.planned or {}).get("kickoff", []):
            if k["repo"] == key and k["head"] == head:
                if k["error"]:
                    raise RuntimeError(f"kickoff check: {k['error']}")
                return bool(k["releasable"])
        return None

    def kickoff(self, key: str) -> str:
        st: State = self.st(key)
        if key == "rs":
            pr: Json | None = next((p for p in st.open_prs if self.is_release_pr("rs", p)), None)
            if self.in_w(self.E) and pr is not None:
                self.post_pr("release_pr_opened", "rs", pr, "", RS_REMINDER)
            return ""
        if not self.kickoff_due(key):
            return ""
        if hold := self.kickoff_hold(key):
            self.held.add(key)
            return f"kickoff held ({hold})"
        if (ok := self.check(key)) is None:
            return "kickoff: waiting for the plan job's check"
        if not ok:
            return "kickoff: nothing releasable"
        self.dispatch(key)
        return "kickoff dispatched Release: Bump"

    # -- notify --

    def post(
        self, event: str, repo: str, title: str, version: str = "", status: str = "", *more: str
    ) -> None:
        """Post {event,title,repo,version,status,reason,link,action}; `more` is reason, link, action."""
        title = f"{self.cfg.title_prefix}{EMOJI[event]} {title}"
        values: tuple[str, ...] = (event, title, repo, version, status, *more, "", "", "")
        body: dict[str, str] = dict(zip(PAYLOAD, values[: len(PAYLOAD)], strict=True))
        self.sent.append(body)
        dry: str = f"dry run, not sent: {json.dumps(body, ensure_ascii=False)}"
        print(f"Slack {event} ({repo}): {dry if self.dry else self.hooks.deliver(body)}")

    def post_pr(self, event: str, key: str, pr: Json, status: str, reason: str) -> None:
        r, n = self.repo(key), pr["number"]
        what: str = PR_TITLES.get(event, "release PR #{} ready to merge").format(n)
        version: str = m.group(1) if (m := RELEASE_PR.fullmatch(str(pr.get("title", "")))) else ""
        link: str = str(pr.get("html_url", f"https://github.com/{r.full}/pull/{n}"))
        action: str = f"fix {r.name} {n}" if event == "bump_ci_failed" else ""
        self.post(event, r.full, f"{r.full} {what}", version, status, reason, link, action)

    def notify_observed(self, key: str) -> None:
        r, st = self.repo(key), self.st(key)
        for rel in st.releases:
            published, tag = parse_time(rel["published_at"]), str(rel["tag_name"])
            crate: re.Match[str] | None = CRATE_TAG.fullmatch(tag)
            name, version = (crate.group(1), crate.group(2)) if crate else (r.package, tag)
            if self.in_w(published):
                link: str = str(rel.get("html_url", ""))
                self.post(
                    "released", r.full, f"Released {name} {version}", version, "released", "", link
                )
            if (
                key == "model"
                and VERSION_TAG.fullmatch(tag)
                and self.T - published < timedelta(days=3)
            ):
                self._new_model(rel, published)
        train: list[Json] = self.train_prs(key, "open") + self.train_prs(key, "closed")
        for pr in st.open_prs + st.closed_prs:
            if not self.in_w(parse_time(pr["created_at"])):
                continue
            if self.is_release_pr(key, pr):
                if (key, int(pr["number"])) in self.announced:
                    self.say(
                        f"{key}: release PR #{pr['number']} was posted when its Release: Bump ran"
                    )
                    continue
                why: str = RS_REMINDER if key == "rs" else "Release: Bump opened the release PR"
                self.post_pr("release_pr_opened", key, pr, "awaiting merge", why)
            elif pr in train:
                why = "the release train opened a bump PR"
                self.post_pr("bump_pr_opened", key, pr, "awaiting review", why)
        if key != "rs" and (pr0 := self.open_train_pr(key)) is not None:
            self._ci_failed(key, pr0)
        for run in st.bump_runs + st.publish_runs:
            ended: str = RUN_ENDS.get(str(run.get("conclusion")), "")
            if not ended or not self.in_w(parse_time(run["updated_at"])):
                continue
            if run in st.bump_runs and self.noop_bump(key, run):
                self.say(f"{key}: {run['name']} released nothing; not posted")
                continue
            what: str = f"{run['name']} {ended}"
            link = str(run.get("html_url", ""))
            self.post("workflow_error", r.full, f"{r.full}: {what}", "", "failed", what, link)

    def _new_model(self, rel: Json, published: datetime) -> None:
        version: str = str(rel["tag_name"])
        assets: list[datetime] = [parse_time(a["created_at"]) for a in rel.get("assets") or []]
        if self.cfg.pypi:
            uploaded: datetime | None = self.registry.pypi_upload("openjd-model", version)
        else:
            uploaded = min(assets, default=None)  # a prerelease's first asset stands in for PyPI
        # Not on PyPI yet: the event time is the upload time, in a later window.
        if uploaded is not None and self.in_w(max(published + PYPI_LAG, uploaded)):
            title: str = f"Import openjd-model {version}"
            if self.cfg.pypi:
                reason: str = f"openjd-model {version} is on PyPI and ready to import"
                link: str = f"https://pypi.org/project/openjd-model/{version}/"
            else:
                title += " (fork test: not on PyPI)"
                reason = (
                    f"openjd-model {version} is a fork prerelease on GitHub, not on PyPI;"
                    " ready to import for the fork test"
                )
                link = str(rel.get("html_url", ""))
            status: str = "on PyPI" if self.cfg.pypi else "prerelease"
            self.post(
                "new_model_on_pypi",
                self.repo("model").full,
                title,
                version,
                status,
                reason,
                link,
                f"import openjd-model {version}",
            )

    def _ci_failed(self, key: str, pr: Json) -> None:
        path: str = f"/actions/runs?head_sha={pr['head']['sha']}&event=pull_request&per_page=50"
        for run in self.get(key, path)["workflow_runs"]:
            if (
                run.get("name") not in self.repo(key).ci
                or int(run.get("run_attempt", 1)) != 1
                or run.get("conclusion") != "failure"
                or not self.in_w(parse_time(run["updated_at"]))
            ):
                continue
            name, n = run["name"], pr["number"]
            if runner_only(
                self.get(key, f"/actions/runs/{run['id']}/jobs?filter=latest&per_page=100")["jobs"]
            ):
                self.say(f"{key}: {name} on #{n} failed on the runners only; not posted")
                continue
            self.post_pr("bump_ci_failed", key, pr, "ci_failed", f"{name} failed on bump PR #{n}")

    def announce(self) -> None:
        """Wait for the Release: Bump runs this run dispatched (up to 5 minutes), then post the release PRs they
        opened now rather than one poll later."""
        pending: dict[str, set[int]] = dict(self._dispatched)
        waited: float = 0.0
        while pending:
            for key, before in list(pending.items()):
                runs: Json = self.get(key, f"/actions/workflows/{BUMP_WORKFLOW}/runs?per_page=10")
                new: list[Json] = [x for x in runs["workflow_runs"] if int(x["id"]) not in before]
                if new and all(x.get("status") == "completed" for x in new):
                    del pending[key]
                    self._announce(key)
            if pending and waited >= BUMP_WAIT_S:
                self.say(
                    f"{', '.join(pending)}: Release: Bump still running; the next run posts its PR"
                )
                return
            if pending:
                self.sleep(BUMP_POLL_S)
                waited += BUMP_POLL_S

    def _announce(self, key: str) -> None:
        path: str = "/pulls?state=open&sort=created&direction=desc&per_page=30"
        for pr in self.get(key, path):
            created: datetime = parse_time(pr["created_at"])
            if created > self.T and self.is_release_pr(key, pr):
                why: str = "Release: Bump opened the release PR"
                self.post_pr("release_pr_opened", key, pr, "awaiting merge", why)
                self.announced[(key, int(pr["number"]))] = created

    def prev_announced(self, notes: list[Json]) -> dict[tuple[str, int], datetime]:
        out: dict[tuple[str, int], datetime] = {}
        for note in notes:
            m: re.Match[str] | None = ANNOUNCED.fullmatch(str(note.get("message", "")))
            if note.get("title") == ANNOUNCED_TITLE and m:
                out[(m.group(1), int(m.group(2)))] = parse_time(m.group(3))
        return out

    def carry_announced(self) -> None:
        """Annotate the announced release PRs created after T: the next run's window holds them."""
        for (key, n), created in sorted(self.announced.items()):
            if created > self.T:
                print(f"::notice title={ANNOUNCED_TITLE}::{key} #{n} {_iso(created)}")

    def acted(self) -> bool:
        """Whether any repository released, opened a release PR or was held since the epoch (💤 is then moot)."""
        if any(s.busy for s in self._st.values()) or self.held:
            return True
        sts: list[State] = [self.st(k) for k in ORDER[1:]]
        return any(parse_time(x["published_at"]) >= self.E for s in sts for x in s.releases) or any(
            self.is_release_pr(k, p) and parse_time(p["created_at"]) >= self.E
            for k, s in zip(ORDER[1:], sts, strict=True)
            for p in s.open_prs + s.closed_prs
        )

    # -- errors --

    def prev_errors(self, notes: list[Json]) -> set[str]:
        """The error keys (repositories, plan, plan:capped) the S run's train job annotated as failing."""
        return {
            str(note.get("message", "")).partition(": ")[0]
            for note in notes
            if note.get("title") == ERROR_TITLE
        }

    def error(self, errors: dict[str, str], key: str, e: Exception) -> None:
        """Annotate the run with `key`'s error; the annotation is how the next run knows it was failing."""
        errors[key] = f"{type(e).__name__}: {e}".replace("\n", " ")[:500]
        print(f"::warning title={ERROR_TITLE}::{key}: {errors[key]}")
        self.log.append(f"{key}: ERROR {errors[key]}")

    def keepalive(self) -> None:
        """Re-enable this workflow (a no-op while it is enabled): GitHub disables a scheduled workflow after 60 days
        without repository activity. The job's GITHUB_TOKEN has actions: write for it, so CI_TOKEN needs no access
        to this repository. A token that may not do it gets a warning, never a Slack post.
        """
        if self.dry:
            return self.say(f"dry run, would re-enable {SELF_WORKFLOW}")
        try:
            self.api("GITHUB_TOKEN")(
                "PUT", f"/repos/{self.own_repo}/actions/workflows/{SELF_WORKFLOW}/enable"
            )
            self.say(f"re-enabled {SELF_WORKFLOW} (keepalive)")
        except (ApiError, RuntimeError) as e:
            print(f"::warning title=release-train-keepalive::cannot re-enable {SELF_WORKFLOW}: {e}")
            self.log.append(f"keepalive: {e}")

    # -- one run --

    def notes(self, run_id: int | None, job: str = "train") -> list[Json]:
        """The annotations of one job of one of this workflow's runs (none for no run). The train job reads only its
        own job's: the plan job runs third-party code, which can print any annotation."""
        if run_id is None:
            return []
        own, base = self.api("GITHUB_TOKEN"), f"/repos/{self.own_repo}"
        out: list[Json] = []
        for j in own("GET", f"{base}/actions/runs/{run_id}/jobs?per_page=100")["jobs"]:
            if j.get("name") == job:
                out += own("GET", f"{base}/check-runs/{j['id']}/annotations?per_page=100")
        return out

    def own_runs(self, query: str) -> list[Json]:
        path: str = f"/repos/{self.own_repo}/actions/workflows/{SELF_WORKFLOW}/runs?{query}"
        return list(self.api("GITHUB_TOKEN")("GET", path)["workflow_runs"])

    def start(self) -> tuple[list[Json], int | None]:
        """Read this workflow's runs and set T, S and E; the runs and the S run's id."""
        runs: list[Json] = self.own_runs("per_page=100")
        own: list[Json] = [r for r in runs if int(r["id"]) == self.run_id]
        self.T = parse_time(own[0]["run_started_at"]) if own else self.now()
        self.S, s_run = window(runs, self.run_id, self.T)
        self.E = epoch(runs, self.T, self.kickoff_now)
        return runs, s_run

    def run(self) -> int:
        """One poll. Only a failure to read this workflow's own runs fails the run (the window then stays put)."""
        _, s_run = self.start()
        self.say(
            f"Window ({_iso(self.S)}, {_iso(self.T)}], epoch {_iso(self.E)}{', dry run' if self.dry else ''}"
        )
        notes: list[Json] = self.notes(s_run)
        self.announced = self.prev_announced(notes)
        prev: set[str] = self.prev_errors(notes)
        self.say(f"Previously failing: {', '.join(sorted(prev)) or 'none'}")
        errors: dict[str, str] = {}
        if self.planned and self.planned["epoch"] != _iso(self.E):
            self.plan_error = self.plan_error or "plan.json is for another epoch"
            self.planned = None
        if self.plan_error:  # the model Rust bump and the kickoff dispatches wait for a good plan
            self.error(errors, "plan", RuntimeError(self.plan_error))
        if capped := (self.planned or {}).get("capped"):
            why: str = (
                f"{', '.join(capped)} reached the attempt cap; dispatch the workflow with retry"
            )
            self.error(errors, "plan:capped", RuntimeError(why))
        for key in ORDER:
            try:
                self.notify_observed(key)
            except Exception as e:  # noqa: BLE001 - one repository's error never stops the others
                self.error(errors, key, e)
        for key in ORDER:
            if key in errors:
                continue  # its state could not be read
            try:
                self.act(key)
            except Exception as e:  # noqa: BLE001 - one repository's error never stops the others
                self.error(errors, key, e)
        try:
            self.announce()
        except Exception as e:  # noqa: BLE001 - the next run posts what this one could not
            keys: str = ", ".join(self._dispatched)
            print(f"::warning title=release-train-announce::{keys}: {type(e).__name__}: {e}")
        self.carry_announced()
        link: str = f"https://github.com/{self.own_repo}/actions/runs/{self.run_id}"
        for key in sorted(errors.keys() - prev):
            full: str = self.repo(key).full if key in self.cfg.repos else self.own_repo
            why = errors[key][:300]
            title: str = f"{full}: the release train failed"
            self.post("workflow_error", full, title, "", "failed", why, link)
        if self.in_w(self.E) and self.T <= self.E + KICKOFF_TTL and not errors and not self.acted():
            self.post("kickoff_idle", self.own_repo, "kickoff ran: nothing releasable", "", "idle")
        if self.in_w(self.E):
            self.keepalive()
        return 0

    def act(self, key: str) -> None:
        steps: list[str] = (
            [self.edge(key), self.release_merged(key)] if self.repo(key).parents else []
        )
        steps.append(self.kickoff(key))
        self.say(f"{key}: {'; '.join(s for s in steps if s) or 'nothing to do'}")

    def crash(self) -> int:
        """The script failed before or while posting: post once, when the previous run that ran succeeded."""
        if crash_should_post(self.own_runs("status=completed&per_page=20"), self.run_id):
            link: str = f"https://github.com/{self.own_repo}/actions/runs/{self.run_id}"
            title, why = f"{self.own_repo}: Release train failed", "the release train run failed"
            self.post("workflow_error", self.own_repo, title, "", "failed", why, link)
        return 0


def _train_ref(pr: Json) -> bool:
    return str(pr["head"]["ref"]).startswith(BRANCH_PREFIX)


def _merged_train(pr: Json) -> bool:
    return bool(pr.get("merged_at")) and _train_ref(pr)


# -- entry point ------------------------------------------------------------------------------------------------


def summary_block(lines: list[str]) -> str:
    """The step summary's code block. Backticks become quotes, so no line (a plan error from the plan job, an
    API message) can close the fence and write Markdown into the summary."""
    return "```\n" + "\n".join(lines).replace("`", "'") + "\n```\n"


def main(argv: list[str]) -> int:
    env: os._Environ[str] = os.environ

    def api(token_env: str) -> Api:
        if not (token := env.get(token_env, "").strip()):
            where: str = " (a secret of the release environment)" if token_env == TOKEN else ""
            raise RuntimeError(f"the {token_env} secret is not set{where}")
        return github(token)

    dry: bool = env.get("RT_DRY_RUN") == "true"
    crash: bool = argv[1:] == ["crash"]
    cfg: Config = profile(env["GITHUB_REPOSITORY"])
    train: Train = Train(cfg, api, Registry(), dry)
    train.own_repo, train.run_id = env["GITHUB_REPOSITORY"], int(env["GITHUB_RUN_ID"])
    if not crash:
        train.planned, train.plan_error = read_plan(
            env.get("RT_PLAN_FILE", "plan.json"),
            env.get("RT_PLAN_RESULT", ""),
            cfg,
            train.own_repo,
            train.run_id,
        )
    train.kickoff_now = env.get("RT_KICKOFF") == "true"
    hook, action_hook = env.get("SLACK_WEBHOOK_URL", ""), env.get("SLACK_WEBHOOK_URL_ACTION", "")
    train.hooks = Webhooks(hook, action_hook)
    try:
        return train.crash() if crash else train.run()
    finally:
        if summary := env.get("GITHUB_STEP_SUMMARY", ""):
            lines: list[str] = train.log + [f"Slack: {b['title']}" for b in train.sent]
            with open(summary, "a", encoding="utf-8") as f:
                f.write(summary_block(lines))


if __name__ == "__main__":
    sys.exit(main(sys.argv))
