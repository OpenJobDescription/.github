# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# The release train's plan job (.github/workflows/release_train.yml). It runs the repositories' own code, which the
# train job (release_train.py, which holds CI_TOKEN and the webhooks) never does:
#   kickoff  each repository's semantic-release --print-tag, for every repository the train job's kickoff could
#            dispatch in this run (more rather than fewer: it cannot see this run's own dispatches).
#   rust     the openjd-model crate bump (cargo update, cargo-about, the license script), whenever the train job
#            would open the model bump PR in this run.
# This job has no secrets and only read permissions. It writes plan.json, which the train job validates and uses
# only for the heads it reads itself.
#
# The memo bounds how often third-party code runs. It is a notice annotation of this job, carried from the newest
# memo in the last MEMO_RUNS runs, whatever their result. An attempt is counted (and the memo printed) before the
# tool starts, so a crash or a timeout still counts. A kickoff check is run at most KICKOFF_CAP times per kickoff
# and repository, and its result is reused while the head stays; the Rust bump at most RUST_HEAD_CAP times per
# target set and head and RUST_SET_CAP times per target set. Past a cap the train job posts once and the train
# waits for a run dispatched with retry, which ignores the memo once. The memo is untrusted (this job's code may be
# hostile): it only bounds cost, and the train job never reads this job's annotations.
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

import release_train as rt
from release_train import (
    CARGO_TOML,
    LICENSE_SCRIPT,
    LICENSES,
    ORDER,
    RUST_FILES,
    Json,
    Repo,
    Train,
    branch_name,
    set_cargo,
)

CARGO_ABOUT = "0.9.3"
PRINT_TAG = re.compile(r"v?\d{1,9}\.\d{1,9}\.\d{1,9}(?:-[0-9A-Za-z.-]{1,60})?")
MEMO_TITLE = "release-train-memo"
MEMO_MAX = 2048  # a notice keeps 4,096 characters; half of it
MEMO_RUNS = 10
KICKOFF_CAP = 3
RUST_HEAD_CAP = 3
RUST_SET_CAP = 6
RUST_SETS = 2  # target sets the memo keeps
Check = Callable[[Repo, str], bool]  # (repository, head) -> releasable
Bump = Callable[[Repo, dict[str, str], str], tuple[dict[str, str], str | None]]


def releasable(
    code: int, out: str, err: str, exists: Callable[[str], bool], on_branch: Callable[[str], bool]
) -> bool:
    """`semantic-release version --print-tag`'s answer: releasable when the printed tag does not exist yet. A tag
    that exists off this branch fails closed (releasing would reuse it, skipping could hide HEAD's changes).
    """
    if code != 0:
        lines: list[str] = err.strip().splitlines()
        raise RuntimeError(
            f"semantic-release exited {code}: {lines[-1][:300] if lines else 'no output'}"
        )
    printed: list[str] = [line.strip() for line in out.splitlines() if line.strip()]
    tag: str = printed[-1] if printed else ""
    if not PRINT_TAG.fullmatch(tag):
        raise RuntimeError(f"semantic-release printed no release tag ({tag[:80]!r})")
    if exists(tag) and not on_branch(tag):
        raise RuntimeError(
            f"tag {tag} exists but is not on the release branch; resolve the tag by hand"
        )
    return not exists(tag)


# -- tools run on a repository's code ---------------------------------------------------------------------------


def _run(
    args: list[str], cwd: Path | None = None, check: bool = True
) -> subprocess.CompletedProcess[str]:
    # Tools run on the repositories' own code without any token or webhook.
    env: dict[str, str] = {
        k: v for k, v in os.environ.items() if not re.search("TOKEN|WEBHOOK|^GIT_", k)
    }
    env["GIT_TERMINAL_PROMPT"] = "0"
    proc = subprocess.run(
        args, cwd=cwd, env=env, capture_output=True, text=True, check=False, timeout=900
    )
    if check and proc.returncode != 0:
        tail: list[str] = proc.stderr.strip().splitlines()
        raise RuntimeError(
            f"{Path(args[0]).name} {args[1]} failed: {tail[-1][:300] if tail else proc.returncode}"
        )
    return proc


def _clone(repo: Repo, into: Path, full_history: bool, head: str) -> Path:
    """`repo`'s default branch, refused unless its head is still `head` (the head the plan is for)."""
    depth: list[str] = ["--filter=blob:none"] if full_history else ["--depth", "1"]
    url: str = f"https://github.com/{repo.full}.git"
    _run(["git", "clone", "--quiet", *depth, "--branch", repo.branch, url, str(into)])
    if (got := _run(["git", "rev-parse", "HEAD"], into).stdout.strip()) != head:
        raise RuntimeError(f"{repo.branch} moved from {head[:12]} to {got[:12]} during the plan")
    return into


def check_release(repo: Repo, head: str) -> bool:
    """Whether the default branch holds a release by the repository's own semantic-release."""
    with tempfile.TemporaryDirectory(prefix="release-train-") as tmp:
        work: Path = _clone(repo, Path(tmp) / "repo", True, head)
        venv: Path = Path(tmp) / "venv"
        _run([sys.executable, "-m", "venv", str(venv)])
        pip, release = str(venv / "bin" / "pip"), str(venv / "bin" / "semantic-release")
        _run([pip, "install", "--quiet", "-r", str(work / "requirements-release.txt")])
        proc = _run([release, "version", "--print-tag"], work, check=False)

        def git(*args: str) -> bool:
            return _run(["git", *args], work, check=False).returncode == 0

        return releasable(
            proc.returncode,
            proc.stdout,
            proc.stderr,
            lambda t: git("rev-parse", "--quiet", "--verify", f"refs/tags/{t}^{{commit}}"),
            lambda t: git("merge-base", "--is-ancestor", f"refs/tags/{t}", "HEAD"),
        )


def rust_bump(repo: Repo, crates: dict[str, str], head: str) -> tuple[dict[str, str], str | None]:
    """The bindings' Cargo.toml, Cargo.lock and THIRD-PARTY-LICENSES.txt with `crates` (name -> version) moved:
    each requirement set, `cargo update -p` per crate, then the license file regenerated. The license script
    builds the wheel, so bindings that do not compile against the new crates leave the license file out (with
    a warning and its error): the bump PR still opens and shows the break in its CI."""
    with tempfile.TemporaryDirectory(prefix="release-train-") as tmp:
        work: Path = _clone(repo, Path(tmp) / "repo", False, head)
        text: str = (work / CARGO_TOML).read_text(encoding="utf-8")
        for crate, version in crates.items():
            text = set_cargo(text, crate, version)
        (work / CARGO_TOML).write_text(text, encoding="utf-8")
        for crate in crates:
            _run(["cargo", "update", "--quiet", "-p", crate], work)
        if shutil.which("cargo-about") is None:
            # The cargo-about binary needs the cli feature.
            _run(
                [
                    "cargo",
                    "install",
                    "--quiet",
                    "cargo-about",
                    "--version",
                    CARGO_ABOUT,
                    "--locked",
                    "--features",
                    "cli",
                ]
            )
        files: tuple[str, ...] = RUST_FILES
        failed: str | None = None
        try:
            _run(LICENSE_SCRIPT.split(), work)
        except RuntimeError as e:
            print(
                f"::warning title=release-train-licenses::{repo.name}: {LICENSES} not regenerated: {e}"
            )
            files, failed = (CARGO_TOML, rt.CARGO_LOCK), _short(e)
        return {rel: (work / rel).read_text(encoding="utf-8") for rel in files}, failed


# -- the memo ---------------------------------------------------------------------------------------------------


def _short(e: BaseException | str) -> str:
    """An error as plan.json carries it: printable, at most rt.PLAN_TEXT_MAX characters."""
    text: str = str(e) if isinstance(e, str) else f"{type(e).__name__}: {e}"
    return "".join(c if c.isprintable() else " " for c in text)[: rt.PLAN_TEXT_MAX]


def parse_memo(text: str) -> Json | None:
    """A printed memo, or None when it is not one: {seq, epoch, kickoff: {key: {head, attempts, outcome}}, rust:
    {target hash: {total, heads: {head: attempts}}}}."""
    try:
        memo: Any = json.loads(text) if len(text) <= MEMO_MAX else None
    except json.JSONDecodeError:
        return None
    ok: bool = (
        isinstance(memo, dict)
        and type(memo.get("seq")) is int
        and isinstance(memo.get("epoch"), str)
        and isinstance(memo.get("kickoff"), dict)
        and all(
            isinstance(k, dict)
            and isinstance(k.get("head"), str)
            and type(k.get("attempts")) is int
            and k.get("outcome") in (True, False, None)
            for k in memo["kickoff"].values()
        )
        and isinstance(memo.get("rust"), dict)
        and all(
            isinstance(r, dict)
            and type(r.get("total")) is int
            and isinstance(r.get("heads"), dict)
            and all(type(n) is int for n in r["heads"].values())
            for r in memo["rust"].values()
        )
    )
    return memo if ok else None


def read_memo(train: Train, runs: list[Json]) -> Json | None:
    """The memo with the highest seq printed by the plan job of the newest MEMO_RUNS earlier runs, dry runs and
    failed runs included (a plan that printed nothing ran no tool)."""
    best: Json | None = None
    earlier: list[Json] = [r for r in runs if int(r["id"]) != train.run_id][:MEMO_RUNS]
    for r in earlier:
        for note in train.notes(int(r["id"]), job="plan"):
            if note.get("title") == MEMO_TITLE:
                memo: Json | None = parse_memo(str(note.get("message", "")))
                if memo and (best is None or memo["seq"] > best["seq"]):
                    best = memo
    return best


def print_memo(memo: Json) -> None:
    """Print the memo with the newest RUST_SETS target sets (the oldest goes first). A set gains a head only by an
    attempt, so it holds at most RUST_SET_CAP heads, and a memo this job wrote is about 1,000 bytes: 4 kickoff
    entries of about 80 and 2 sets of about 300. Only a forged memo is cut for size, and never its newest set, the
    one in use, so a trim cannot reset that set's caps."""
    memo["seq"] += 1
    while len(memo["rust"]) > RUST_SETS:
        del memo["rust"][next(iter(memo["rust"]))]
    text: str = json.dumps(memo, separators=(",", ":"), sort_keys=True)
    while len(text) > MEMO_MAX and len(memo["rust"]) > 1:
        del memo["rust"][next(iter(memo["rust"]))]
        text = json.dumps(memo, separators=(",", ":"), sort_keys=True)
    print(f"::notice title={MEMO_TITLE}::{text}", flush=True)


# -- the plan ---------------------------------------------------------------------------------------------------


def rust_wanted(train: Train) -> dict[str, str] | None:
    """The model's target pins when the train job's edge() would open its bump PR in this run: the pins are not
    current, and no PR for them is open, current, declined, or changed by a person."""
    tgt: dict[str, str] | None = train.targets("model")
    if tgt is None:
        return None
    branch: str = branch_name(tgt)
    pr: Json | None = train.open_train_pr("model")
    if pr is not None and (
        str(pr["head"]["ref"]) == branch
        or train.pins("model", str(pr["head"]["sha"])) == tgt
        or train.human_touched("model", pr)
    ):
        return None
    owner: str = train.repo("model").owner
    closed: list[Json] = train.get(
        "model", f"/pulls?state=closed&head={owner}:{branch}&per_page=100"
    )
    if any(train._own_pr("model", p) for p in closed):
        return None
    return tgt


def plan(train: Train, retry: bool, check: Check, bump: Bump, out: Path) -> Json:
    """Decide, count, print the memo, run the tools, write plan.json (after each tool, so a crash leaves what was
    done), print the memo with the outcomes."""
    runs, _ = train.start()
    epoch: str = rt._iso(train.E)
    carried: Json | None = read_memo(train, runs)
    seq: int = carried["seq"] if carried else 0
    memo: Json = {"seq": seq, "epoch": epoch, "kickoff": {}, "rust": {}}
    if carried and not retry:
        memo["rust"] = carried["rust"]
        if carried["epoch"] == epoch:
            memo["kickoff"] = carried["kickoff"]
    doc: Json = {"schema": rt.PLAN_SCHEMA, "run_id": train.run_id, "profile": train.own_repo}
    doc |= {"epoch": epoch, "kickoff": [], "rust": None, "capped": []}

    def save() -> None:
        out.write_text(json.dumps(doc), encoding="utf-8")

    checks: list[tuple[str, str]] = []
    for key in ORDER[1:]:
        try:
            if not train.kickoff_due(key) or train.kickoff_hold(key):
                continue
            head: str = train.head(key)
        except Exception as e:  # noqa: BLE001 - the train job reads and reports the same state
            train.say(f"{key}: cannot decide the kickoff check: {_short(e)}")
            continue
        m: Json | None = memo["kickoff"].get(key)
        if m and m["head"] == head and m["outcome"] is not None:
            train.say(f"{key}: kickoff check of {head[:12]} remembered: {m['outcome']}")
            entry: Json = {"repo": key, "head": head, "releasable": m["outcome"], "error": None}
            doc["kickoff"].append(entry)
        elif m and m["attempts"] >= KICKOFF_CAP:
            doc["capped"].append(f"kickoff:{key}")
        else:
            checks.append((key, head))
            memo["kickoff"][key] = {"head": head, "attempts": (m or {}).get("attempts", 0) + 1}
            memo["kickoff"][key]["outcome"] = None
    wanted: tuple[str, dict[str, str]] | None = None
    try:
        if (tgt := rust_wanted(train)) is not None:
            head = train.head("model")
            current: dict[str, str] = train.pins("model", head)
            changed: dict[str, str] = {n: v for n, v in tgt.items() if v != current.get(n)}
            h8: str = branch_name(tgt)[-8:]
            r: Json = memo["rust"].pop(h8, None) or {"total": 0, "heads": {}}
            memo["rust"][h8] = r  # newest last
            if r["heads"].get(head, 0) >= RUST_HEAD_CAP or r["total"] >= RUST_SET_CAP:
                doc["capped"].append(f"rust:{h8}")
            else:
                r["total"] += 1
                r["heads"][head] = r["heads"].get(head, 0) + 1
                wanted = head, changed
    except Exception as e:  # noqa: BLE001 - the train job reads and reports the same state
        train.say(f"model: cannot decide the Rust bump: {_short(e)}")
    save()
    print_memo(memo)  # the attempts about to start are counted, even if the job dies in a tool
    for key, head in checks:
        try:
            ok: bool | None = check(train.repo(key), head)
            error: str | None = None
        except Exception as e:  # noqa: BLE001 - the error goes to the train job, which posts it
            ok, error = None, _short(e)
        memo["kickoff"][key]["outcome"] = ok
        doc["kickoff"].append({"repo": key, "head": head, "releasable": ok, "error": error})
        save()
    if wanted is not None:
        head, changed = wanted
        rust: Json = {"repo": "model", "head": head, "crates": changed, "files": {}}
        rust |= {"licenses_error": None, "error": None}
        try:
            rust["files"], rust["licenses_error"] = bump(train.repo("model"), changed, head)
        except Exception as e:  # noqa: BLE001 - the error goes to the train job, which posts it
            rust["error"] = _short(e)
        doc["rust"] = rust
        save()
    if checks or wanted:
        print_memo(memo)
    return doc


def main(argv: list[str]) -> int:
    env: os._Environ[str] = os.environ
    gh: rt.Api = rt.github(env["GITHUB_TOKEN"])
    cfg: rt.Config = rt.profile(env["GITHUB_REPOSITORY"])
    train: Train = Train(cfg, lambda token_env: gh, rt.Registry(), env.get("RT_DRY_RUN") == "true")
    train.plan_side = True
    train.own_repo, train.run_id = env["GITHUB_REPOSITORY"], int(env["GITHUB_RUN_ID"])
    train.kickoff_now = env.get("RT_KICKOFF") == "true"
    out: Path = Path(env.get("RT_PLAN_FILE", "plan.json"))
    plan(train, env.get("RT_RETRY") == "true", check_release, rust_bump, out)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
