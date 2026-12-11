# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# Shared by the release-train tests: puts .github/scripts on sys.path so the rt_* modules (and the
# release_train module they share helpers with) import the way the workflow runs them, plus git helpers and a small
# reader for the reusable workflow's YAML (the tests use only the standard library).

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

SCRIPTS: Path = Path(__file__).parents[1] / ".github" / "scripts"
WORKFLOWS: Path = Path(__file__).parents[1] / ".github" / "workflows"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

GIT_ENV: dict[str, str] = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_AUTHOR_NAME": "t",
                           "GIT_AUTHOR_EMAIL": "t@x", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@x",
                           "PATH": os.environ["PATH"], "HOME": os.devnull}


def sh(cwd: Path, *args: str, env: dict[str, str] | None = None) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True,
                          env={**GIT_ENV, **(env or {})}).stdout.strip()


def init_repo(path: Path, branch: str = "trunk") -> Path:
    path.mkdir(parents=True, exist_ok=True)
    sh(path, "init", "--quiet", "-b", branch)
    return path


BOT_IDENTITY: dict[str, str] = {"GIT_AUTHOR_NAME": "github-actions[bot]",
                                "GIT_AUTHOR_EMAIL": "41898282+github-actions[bot]@users.noreply.github.com",
                                "GIT_COMMITTER_NAME": "github-actions[bot]",
                                "GIT_COMMITTER_EMAIL": "41898282+github-actions[bot]@users.noreply.github.com"}


def commit(repo: Path, files: dict[str, str], message: str, date: str = "", bot: bool = False) -> str:
    for rel, text in files.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text)
        sh(repo, "add", "--", rel)
    env: dict[str, str] = {"GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date} if date else {}
    if bot:
        env.update(BOT_IDENTITY)
    sh(repo, "commit", "--quiet", "--allow-empty", "-m", message, env=env)
    return sh(repo, "rev-parse", "HEAD")


# -- the workflow reader: block mappings and step lists only (no flow collections or anchors beyond `{}`) ----------


def _lines(text: str) -> list[str]:
    return [line for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")]


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _children(lines: list[str]) -> dict[str, list[str]]:
    """The keys of a block mapping, each with the lines below it (its value's block)."""
    if not lines:
        return {}
    base: int = _indent(lines[0])
    out: dict[str, list[str]] = {}
    key: str = ""
    for line in lines:
        if _indent(line) == base and not line.lstrip().startswith("- "):
            key, _, rest = line.strip().partition(":")
            out[key] = [rest.strip()] if rest.strip() else []
        elif key:
            out[key].append(line)
    return out


def _scalar(value: list[str]) -> str:
    """A key's scalar value, with a `|` block joined by newlines and a quoted string unquoted."""
    if value and value[0][:1] in ("|", ">"):
        body: list[str] = value[1:]
        cut: int = min(_indent(line) for line in body)
        if value[0].startswith(">"):
            return " ".join(line.strip() for line in body)
        return "\n".join(line[cut:] for line in body) + "\n"
    (text,) = value
    text = text.split(" #", 1)[0].strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        text = text[1:-1]
    return text


def _items(lines: list[str]) -> list[list[str]]:
    """The items of a block sequence, each re-indented as a block mapping."""
    items: list[list[str]] = []
    for line in lines:
        stripped: str = line.lstrip(" ")
        if stripped.startswith("- "):
            items.append([" " * (_indent(line) + 2) + stripped[2:]])
        elif items:
            items[-1].append(line)
    return items


def _expression(value: str) -> str:
    """The body of a `${{ ... }}` expression, whitespace collapsed."""
    text: str = value.strip()
    if text.startswith("${{") and text.endswith("}}"):
        text = text[3:-2]
    return " ".join(text.split())


def _body(job: dict[str, list[str]]) -> str:
    return "\n".join(f"{k}: {line}" for k, v in job.items() for line in v)


class Workflow:
    def __init__(self, text: str) -> None:
        self.text = text
        self.top: dict[str, list[str]] = _children(_lines(text))

    def job(self, name: str) -> dict[str, list[str]]:
        return _children(_children(self.top["jobs"])[name])

    def jobs(self) -> list[str]:
        return list(_children(self.top["jobs"]))

    def steps(self, job: str) -> list[dict[str, list[str]]]:
        return [_children(item) for item in _items(self.job(job)["steps"])]

    def step(self, job: str, name: str) -> dict[str, list[str]]:
        (found,) = [s for s in self.steps(job) if _scalar(s["name"]) == name]
        return found

    def inputs(self) -> dict[str, dict[str, list[str]]]:
        call: dict[str, list[str]] = _children(_children(self.top["on"])["workflow_call"])
        return {k: _children(v) for k, v in _children(call["inputs"]).items()}


# -- the job graph: a workflow's jobs and notify steps, evaluated from its own `if:` expressions --------------------

_TOKEN = re.compile(r"\s*('(?:[^']|'')*'|==|!=|&&|\|\||!|\(|\)|,|[A-Za-z_][A-Za-z0-9_.*-]*)")
_STATUS_FUNCTIONS = ("always(", "cancelled(", "success(", "failure(")


def _lookup(ctx: dict[str, Any], name: str) -> Any:
    if name in ("true", "false"):
        return name == "true"
    value: Any = ctx
    for part in name.split("."):
        value = value.get(part, "") if isinstance(value, dict) else ""
    return value


def evaluate(expression: str, ctx: dict[str, Any]) -> Any:
    """A GitHub Actions expression, for the operators and functions the release train's conditions use."""
    out: list[str] = []
    text: str = _expression(expression)
    pos: int = 0
    while pos < len(text):
        match = _TOKEN.match(text, pos)
        assert match, text[pos:]
        token: str = match.group(1)
        pos = match.end()
        if token.startswith("'"):
            out.append(repr(token[1:-1].replace("''", "'")))
        elif token in ("&&", "||", "!"):
            out.append({"&&": " and ", "||": " or ", "!": " not "}[token])
        elif token in ("==", "!=", "(", ")", ","):
            out.append(token)
        elif text[pos:pos + 1] == "(":
            out.append(f"fn_{token}")
        else:
            out.append(f"look({token!r})")
    results: list[str] = [str(job.get("result", "")) for job in ctx.get("needs", {}).values()]
    functions: dict[str, Any] = {
        "look": lambda name: results if name == "needs.*.result" else _lookup(ctx, name),
        "fn_always": lambda: True, "fn_cancelled": lambda: False,
        "fn_success": lambda: all(r == "success" for r in results),
        "fn_failure": lambda: any(r == "failure" for r in results),
        "fn_contains": lambda haystack, needle: needle in haystack,
        "fn_endsWith": lambda value, suffix: str(value).endswith(suffix)}
    return eval("".join(out), {"__builtins__": {}}, functions)  # noqa: S307 - the workflow's own text, tokenized


def _rendered(value: Any) -> str:
    """An expression's value as the runner puts it in an environment variable."""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def simulate(gh: Workflow, inputs: dict[str, str], outputs: dict[str, dict[str, str]],
             repository: str = "OpenJobDescription/openjd-cli") -> tuple[dict[str, str], list[dict[str, str]]]:
    """(each job's result, the env of each notify step that posts) when each job that runs gives `outputs[job]`."""

    def needs(job: str) -> list[str]:
        raw: str = _scalar(gh.job(job)["needs"]) if "needs" in gh.job(job) else ""
        return [n.strip() for n in raw.strip("[]").split(",") if n.strip()]

    def ancestors(job: str) -> set[str]:
        found: set[str] = set()
        todo: list[str] = needs(job)
        while todo:
            need: str = todo.pop()
            if need not in found:
                found.add(need)
                todo.extend(needs(need))
        return found

    jobs: dict[str, dict[str, Any]] = {}
    pending: list[str] = gh.jobs()
    while pending:
        # A job runs after everything it needs, wherever the file declares it.
        job: str = next(j for j in pending if all(n in jobs for n in needs(j)))
        pending.remove(job)
        ctx: dict[str, Any] = {"inputs": inputs, "github": {"repository": repository},
                               "needs": {n: jobs[n] for n in needs(job)}}
        condition: str = _scalar(gh.job(job)["if"]) if "if" in gh.job(job) else ""
        runs: bool = bool(evaluate(condition, ctx)) if condition else True
        # Without a status function a job has an implicit success() over every job it depends on, directly or
        # through its needs: one skipped ancestor skips it.
        if not any(f in condition for f in _STATUS_FUNCTIONS):
            runs = runs and all(jobs[a]["result"] == "success" for a in ancestors(job))
        jobs[job] = {"result": "success" if runs else "skipped", "outputs": outputs.get(job, {}) if runs else {}}
    posts: list[dict[str, str]] = []
    if jobs["notify"]["result"] == "success":
        ctx = {"inputs": inputs, "github": {"repository": repository}, "secrets": {},
               "needs": {n: jobs[n] for n in needs("notify")}}
        for step in gh.steps("notify"):
            if "run" in step and "rt_notify.py" in _scalar(step["run"]):
                if "if" not in step or evaluate(_scalar(step["if"]), ctx):
                    posts.append({k: _rendered(evaluate(_scalar(v), ctx)) if "${{" in _scalar(v) else _scalar(v)
                                  for k, v in _children(step["env"]).items()})
    return {job: str(state["result"]) for job, state in jobs.items()}, posts
