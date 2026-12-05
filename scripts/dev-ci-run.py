#!/usr/bin/env python3
"""dev-ci-run — run the project's OWN CI gates locally, before pushing.

The point is not to re-implement the gates: it is to execute the very
steps CI will execute, read from the CI definition itself. Anything
re-implemented drifts, and drift is what makes a branch green locally
and red in CI.

Discovery order (first hit wins):
  1. EVERY .github/workflows/*.yml triggered by pull_request, or by a push of any
     branch (a push restricted to tags is a release, and one restricted to named
     `branches` runs after a merge: neither is a gate), and
     holding at least one runnable step — run one after another, in file-name order,
     each with its own GITHUB_ENV/GITHUB_PATH as each gets its own runner in CI,
     one job each (the one with most runnable steps; any other that could run is named).
     A gate workflow with nothing runnable here is named, never left out in silence.
  2. Makefile target `gate`, else `ci` → `make gate` / `make ci`
  3. package.json script `ci`      → `npm run ci`

Every step is classified and reported. A step that CANNOT run locally is
reported as SKIPPED with the reason — never as passed: a check that
cannot fail is worse than no check. A step that PUBLISHES or DEPLOYS
(PUBLISH_COMMANDS) is always SKIPPED, even under --workflow.
A step the workflow marks `# not-a-gate: <reason>` is SKIPPED with that
reason (dev-quality-gates.md: every named step is a gate unless marked).

A `uses:` step is an action, SKIPPED as environment setup, except a published
one: `<owner>/<repo>/actions/<name>@<ref>` is REPLAYED from the sibling clone
`../<repo>/actions/<name>/action.yml` when that file exists and is a composite action.
Each of its steps becomes a step of the plan, run from this repository's root
with GITHUB_ACTION_PATH and GITHUB_WORKSPACE set, and its name says which
commit of the clone ran and which ref the workflow pins. No clone, a
non-composite action or a step passing `with:` inputs is SKIPPED with the reason.

Usage:
  dev-ci-run.py                 run every runnable gate, stop at first failure
  dev-ci-run.py --list          show the plan without running anything
  dev-ci-run.py --only types    run steps whose name matches a substring
  dev-ci-run.py --from build    start at the first step matching, keep going
  dev-ci-run.py --keep-going    run all steps, report every failure
  dev-ci-run.py --workflow F    run only that workflow file
  dev-ci-run.py --workflow F --job J   pick its job by id/name (default: most runnable steps)

Exit codes: 0 all runnable gates passed · 1 a gate failed · 2 nothing to run
(no gate definition found, or the definition parsed to zero steps — that is
an error, not a pass).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

GREEN, RED, YELLOW, DIM, BOLD, OFF = (
    "\033[32m", "\033[31m", "\033[33m", "\033[2m", "\033[1m", "\033[0m",
)
if not sys.stdout.isatty() or os.environ.get("NO_COLOR"):
    GREEN = RED = YELLOW = DIM = BOLD = OFF = ""

EXPR = re.compile(r"\$\{\{\s*([a-zA-Z0-9_.\-]+)\s*\}\}")
# Every expression, whatever its content. EXPR's character class has no space, quote or
# parenthesis, so `${{ a || '' }}` and `${{ hashFiles('x') }}` escape it and used to pass
# through as literal text. Deliberately broader: the gap between the two is what
# `resolvable` judges.
ANY_EXPR = re.compile(r"\$\{\{.*?\}\}", re.S)
# The only references this runner can resolve. `expand` and `resolvable` share it, so what
# one resolves the other cannot call unresolvable.
LOCAL_REFS = ("env.", "secrets.")

# Commands that publish or deploy. A step running one is SKIPPED, always, even
# under --workflow: this script runs from a laptop before a push, with the
# laptop's credentials, and a publish from there is never a gate — it is a
# release nobody cut. Matched per shell command (the text split on && || ; | &
# and newlines, with quoted strings masked so a quoted `;` does not split),
# never in an `echo`/`printf` message or a comment, so a message that QUOTES the
# command does not hide a gate. A command substitution (`$(...)`, backticks) and
# a quoted argument outside a message are scanned as commands of their own:
# `bash -c 'mvn deploy'` and `echo $(mvn deploy)` both run it. A tag-triggered
# publish workflow once listed `mvn deploy` — buried in an `if` — as runnable. A table, not
# a heuristic: a publish reached through a wrapper this table does not name
# (`./release.sh`, `$MVN deploy`) is NOT caught.
# The end of a command word: whitespace, a quote or backtick (`wrapper.py -r
# "terraform apply"`), `;`, `)`, a redirect or `&`/`|`, or the end of the text.
_END = r"(?=[\s\"'`;)<>&|]|$)"


def _tool(names: str) -> str:
    """A command word: not inside a path or a hyphenated name (`.mvn/`, `assert-no-mvn`,
    `./docker/build.sh`), but `/usr/bin/mvn`, `./mvnw` and `${MVN:-mvn}` still count."""
    return rf"(?<![\w.])(?<!\w-)(?:{names})(?=[\s}}])"


# Maven options that take the next word as their value: `-pl deploy` names a
# module, `-P deploy` a profile — neither is the deploy phase.
_MVN_ARG = r"(?<!\s-pl)(?<!\s-P)(?<!\s-f)(?<!\s-s)(?<!\s-rf)(?<!--projects)(?<!--file)(?<!--settings)"
PUBLISH_COMMANDS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("mvn deploy", re.compile(
        _tool(r"mvn[wd]?") + r".*?(?:" + _MVN_ARG + r"\s(?:deploy(?::[\w-]+)?|release:(?:perform|prepare))"
        r"|maven-deploy-plugin:(?:\S*:)?deploy[\w-]*)" + _END)),
    ("gradle publish", re.compile(_tool(r"gradlew?") + r".*?\s(?::\S*:)?publish(?!\w*ToMavenLocal)\w*" + _END)),
    ("container image push", re.compile(
        _tool(r"docker|podman|buildah") + r".*?\s(?:push|--push(?!=false)(?:=\S*)?)" + _END)),
    ("gcloud deploy/upload", re.compile(_tool(r"gcloud") + r".*?\s(?:deploy|upload)" + _END)),
    ("gh release create/upload", re.compile(_tool(r"gh") + r"\s+release\s+(?:create|upload)\b")),
    ("twine upload", re.compile(_tool(r"twine") + r".*?\supload" + _END)),
    ("npm/yarn/pnpm publish", re.compile(_tool(r"npm|yarn|pnpm") + r".*?\spublish" + _END)),
    ("terraform apply/destroy", re.compile(_tool(r"terraform|tofu") + r".*?\s(?:apply|destroy)" + _END)),
    # A tag-triggered publish workflow that runs `make deploy`: the target name is the only
    # thing visible from here, and
    # `deploy`/`publish`/`release` say it.
    ("make deploy/publish/release", re.compile(_tool(r"make") + r".*?\s(?:deploy|publish|release)" + _END)),
)
_QUOTED = re.compile(r"\"(?:[^\"\\]|\\.)*\"|'[^']*'")
_SUBSTITUTION = re.compile(r"\$\(([^()]*)\)|`([^`]*)`")
_SEPARATOR = re.compile(r"&&|\|\||[;|&\n]")
# Words that may stand before the command proper: `then echo …` is still a message.
_PREFIX = r"(?:(?:then|else|do|if|while|until|!|\{|\(|time|sudo|command|exec)\s+|[A-Za-z_]\w*=\S*\s+)*"
# A dry run publishes nothing: `npm publish --dry-run`, `make -n deploy`. `-n` only
# for make — `gh release create -n <notes>` is a real release.
_DRY_RUN = re.compile(r"\s--dry-run(?=[\s;)]|$)|" + _tool(r"make") + r".*?\s(?:-n|--just-print|--recon)(?=[\s;)]|$)")


def _is_message(cmd: str) -> bool:
    """`echo`/`printf` print text; what they print is not a command."""
    return re.match(r"\s*" + _PREFIX + r"(?:echo|printf)\b", cmd) is not None


def _segments(text: str) -> Iterator[tuple[int, str]]:
    """Each shell command of `text` with its offset."""
    start = 0
    for sep in _SEPARATOR.finditer(text):
        yield start, text[start:sep.start()]
        start = sep.end()
    yield start, text[start:]


def publishes(run: str) -> str | None:
    """The PUBLISH_COMMANDS label the shell text runs, or None."""
    text = run.replace("\\\n", " ")
    for sub in _SUBSTITUTION.finditer(text):  # runs even inside an echo
        found = publishes(sub.group(1) if sub.group(1) is not None else sub.group(2))
        if found:
            return found
    # Same length, quotes kept: offsets in `masked` are offsets in `text`, and a
    # `;`, `#` or `|` inside a quoted string no longer splits or truncates.
    masked = _QUOTED.sub(lambda q: q.group(0)[0] + "_" * (len(q.group(0)) - 2) + q.group(0)[-1], text)
    for offset, seg in _segments(masked):
        cmd = re.sub(r"(?:^|\s)#.*$", "", seg)
        if not cmd.strip() or _is_message(cmd) or _DRY_RUN.search(cmd):
            continue
        for label, pattern in PUBLISH_COMMANDS:
            if pattern.search(cmd):
                return label
        for quoted in _QUOTED.finditer(text[offset:offset + len(cmd)]):
            found = publishes(quoted.group(0)[1:-1])
            if found:
                return found
    return None


def unquote(v: str) -> str:
    """Strip quotes only when the WHOLE scalar is quoted.

    A blanket .strip("'\"") corrupts any command that merely contains a
    quote — `echo "all good"` became `echo "all good`, a broken shell line
    that the harness then reported as a failing gate. Caught by the
    positive control, which is the only reason a harness can be trusted.
    """
    v = v.strip()
    if len(v) > 1 and v[0] == v[-1] and v[0] in "'\"":
        return v[1:-1]
    return v


def _strip_comment(v: str) -> str:
    """Drop a trailing YAML comment from a scalar, the way PyYAML does.

    A plain scalar ends at the first ` #`; a quoted one at its closing quote.
    Without this the scanner kept `Install gitleaks  # not-a-gate: tool install`
    as the step's NAME, where PyYAML reads `Install gitleaks`. A quoted
    scalar the scanner cannot close is returned whole, as before.
    """
    v = v.strip()
    if v[:1] in ("'", '"'):
        end = v.find(v[0], 1)
        if end > 0 and re.fullmatch(r"\s*(#.*)?", v[end + 1:]):
            return v[:end + 1]
        return v
    m = re.search(r"\s#", v)
    return v[:m.start()].rstrip() if m else v


# ─────────────────────────────────────────────────────────────────────
# YAML: PyYAML when available, else a scanner for the GitHub subset
# ─────────────────────────────────────────────────────────────────────
def load_yaml(path: Path) -> dict[str, Any]:
    try:
        import yaml  # type: ignore
        return yaml.safe_load(path.read_text()) or {}
    except ImportError:
        return _scan_workflow(path.read_text())


def _scan_triggers(block: list[str]) -> dict[str, Any]:
    """The `on:` block as {event: {filter: value}} — a trigger's filters stay UNDER it.

    The first version promoted every indented key under `on:` to a trigger, so
    `push: tags: ["v*"]` read as `{"push": {}, "tags": {}}`: the filter that says
    "tags only" was lost and the release workflow looked like a branch gate.
    Only the direct children of
    a trigger are kept (`branches`, `tags`, `paths`, `types`, ...), with a flow or
    block list as a list and anything nested deeper as True: selection needs their
    names, and the value only of `pull_request: types:`.
    """
    def indent(s: str) -> int:
        return len(s) - len(s.lstrip(" "))

    triggers: dict[str, Any] = {}
    trig_indent: int | None = None
    current: str | None = None
    child_indent: int | None = None
    last_child: str | None = None
    for ln in block:
        if not ln.strip() or ln.lstrip().startswith("#"):
            continue
        ind = indent(ln)
        if ind == 0:
            break
        if trig_indent is None:
            trig_indent = ind
        m_list = re.match(r"^\s+-\s+([a-z_]+)\s*$", ln)
        m = re.match(r"^\s+([A-Za-z0-9_\-]+):\s*(.*)$", ln)
        if ind == trig_indent:
            if m_list:  # on:\n  - push\n  - pull_request
                triggers[m_list.group(1)] = {}
                current = None
            elif m:
                current, child_indent = m.group(1), None
                inline = m.group(2).strip()
                # `push: {tags: [v*]}` — a flow mapping carries its filters inline
                triggers[current] = ({k: True for k in re.findall(r"([A-Za-z_\-]+)\s*:", inline)}
                                     if inline.startswith("{") else {})
            continue
        m_item = re.match(r"^\s+-\s+(.+?)\s*$", ln)
        if current and last_child and m_item and child_indent is not None and ind > child_indent:
            # `types:\n  - closed` — a block list under a filter
            value = triggers[current][last_child]
            triggers[current][last_child] = [*(value if isinstance(value, list) else []),
                                             unquote(m_item.group(1))]
            continue
        if current is None or not m:
            continue
        if child_indent is None:
            child_indent = ind
        if ind == child_indent:
            last_child = m.group(1)
            triggers[current][last_child] = _inline_value(m.group(2))
    return triggers


def _inline_value(raw: str) -> Any:
    """`[a, b]` → ["a", "b"]; `a` → "a"; nothing (a block follows) → True.

    Selection needs a filter's value only for `pull_request: types:`.
    """
    raw = re.sub(r"\s+#.*$", "", raw).strip()
    if not raw:
        return True
    if raw.startswith("[") and raw.endswith("]"):
        return [unquote(v) for v in raw[1:-1].split(",") if v.strip()]
    return unquote(raw)


def _scan_workflow(text: str) -> dict[str, Any]:
    """Minimal GitHub-workflow reader: on/jobs/steps with name|run|uses|env.

    Deliberately narrow. It reads what a workflow actually contains — a
    steps list of scalars and block scalars — and nothing else. When it
    cannot find steps it returns empty, and the caller treats that as an
    error rather than a pass.
    """
    lines = text.splitlines()

    def indent(s: str) -> int:
        return len(s) - len(s.lstrip(" "))

    doc: dict[str, Any] = {"on": {}, "jobs": {}}
    # triggers: either "on: [a, b]", "on: a" or a block of keys
    for i, ln in enumerate(lines):
        if re.match(r"^on:\s*$", ln):
            doc["on"] = _scan_triggers(lines[i + 1:])
            break
        m = re.match(r"^on:\s*\[?([a-z_,\s]+)\]?\s*$", ln)
        if m:
            for name in re.split(r"[,\s]+", m.group(1).strip()):
                if name:
                    doc["on"][name] = {}
            break

    # jobs → steps
    ji = next((i for i, ln in enumerate(lines) if re.match(r"^jobs:\s*$", ln)), None)
    if ji is None:
        return doc
    job_id, steps, in_steps = None, [], False
    step: dict[str, Any] | None = None
    sub_key, sub_indent = None, 0
    block_key, block_indent, block_lines = None, 0, []

    def flush_block() -> None:
        nonlocal block_key, block_lines
        if step is not None and block_key:
            step[block_key] = "\n".join(block_lines).rstrip("\n")
        block_key, block_lines = None, []

    def flush_step() -> None:
        nonlocal step
        flush_block()
        if step:
            steps.append(step)
        step = None

    job_env: dict[str, str] = {}
    in_job_env = False
    # Job-level `defaults: run: working-directory:`, kept in the shape PyYAML
    # gives it so `job_working_directory` reads both readers alike.
    job_wd: str | None = None
    in_job_defaults = False

    def job_entry() -> dict[str, Any]:
        entry: dict[str, Any] = {"steps": list(steps), "env": dict(job_env)}
        if job_wd is not None:
            entry["defaults"] = {"run": {"working-directory": job_wd}}
        return entry

    for ln in lines[ji + 1:]:
        if not ln.strip():
            if block_key:
                block_lines.append("")
            continue
        ind = indent(ln)
        if ind == 0:  # left the jobs mapping
            break
        if block_key and ind >= block_indent:
            block_lines.append(ln[block_indent:])
            continue
        if block_key:
            flush_block()

        m = re.match(r"^  ([A-Za-z0-9_\-]+):\s*$", ln)
        if m:  # a job id
            flush_step()
            if job_id and steps:
                doc["jobs"][job_id] = job_entry()
            job_id, steps, in_steps = m.group(1), [], False
            sub_key, sub_indent = None, 0
            job_env, in_job_env = {}, False
            job_wd, in_job_defaults = None, False
            continue
        if re.match(r"^\s+steps:\s*$", ln):
            in_steps = True
            in_job_env = False
            continue
        if not in_steps:
            # Job-level `env:`, which is where Actions workflows put their
            # variables almost always. Sits between the job id and `steps:`,
            # so it has to be picked up here or not at all.
            if re.match(r"^ {4}env:\s*$", ln):
                in_job_env, in_job_defaults = True, False
                continue
            if re.match(r"^ {4}defaults:\s*$", ln):
                in_job_defaults, in_job_env = True, False
                continue
            if in_job_defaults:
                m_wd = re.match(r"^ {8}working-directory:\s*(.*)$", ln)
                if m_wd:
                    job_wd = unquote(m_wd.group(1).strip())
                    continue
                if ind > 4:  # `run:` and any other default inside the block
                    continue
                in_job_defaults = False
            if in_job_env:
                if ln.lstrip().startswith("#"):
                    # A comment inside the block is not the end of it: a workflow that
                    # explains a variable in a comment right under `env:` had the first
                    # comment line close the block, and the variable never reached the
                    # subprocess.
                    continue
                m_env = re.match(r"^ {6}([A-Za-z0-9_.\-]+):\s*(.*)$", ln)
                if m_env:
                    job_env[m_env.group(1)] = unquote(m_env.group(2).strip())
                    continue
                in_job_env = False
            continue
        m = re.match(r"^\s+-\s+([A-Za-z0-9_.\-]+):\s*(.*)$", ln)
        if m:  # new step
            flush_step()
            step, sub_key, sub_indent = {}, None, 0
            key, val = m.group(1), _strip_comment(m.group(2))
            if val in ("|", ">", "|-", ">-"):
                block_key, block_indent, block_lines = key, ind + 4, []
            else:
                step[key] = unquote(val)
            continue
        m = re.match(r"^\s+([A-Za-z0-9_.\-]+):\s*(.*)$", ln)
        if m and step is not None:
            key, val = m.group(1), _strip_comment(m.group(2))
            # a nested map closed when the indentation came back
            if sub_key and ind <= sub_indent:
                sub_key = None
            if sub_key:  # env/with entry — keys here are often UPPERCASE,
                step.setdefault(sub_key, {})[key] = unquote(val)  # which a
                continue                                          # lowercase-only
            if val in ("|", ">", "|-", ">-"):                      # regex missed
                block_key, block_indent, block_lines = key, ind + 2, []
            elif val == "":
                sub_key, sub_indent = key, ind
                step[key] = {}
            else:
                step[key] = unquote(val)
    flush_step()
    if job_id and steps:
        doc["jobs"][job_id] = job_entry()
    return doc


def load_action(path: Path) -> dict[str, Any]:
    try:
        import yaml  # type: ignore
        doc = yaml.safe_load(path.read_text())
        return doc if isinstance(doc, dict) else {}
    except ImportError:
        return _scan_action(path.read_text())


def _scan_action(text: str) -> dict[str, Any]:
    """Minimal action.yml reader: `runs.using` and `runs.steps`, nothing else.

    A composite action's `steps:` list has the shape of a job's, so it is re-indented under a
    synthetic job and read by `_scan_workflow`: one step reader for both files, not a second one.
    """
    def indent(s: str) -> int:
        return len(s) - len(s.lstrip(" "))

    lines = text.splitlines()
    ri = next((i for i, ln in enumerate(lines) if re.match(r"^runs:\s*(#.*)?$", ln)), None)
    if ri is None:
        return {}
    block: list[str] = []
    for ln in lines[ri + 1:]:
        if ln.strip() and indent(ln) == 0 and not ln.startswith("#"):
            break  # back at the top level
        block.append(ln)
    keys = [ln for ln in block if ln.strip() and not ln.lstrip().startswith("#")]
    runs: dict[str, Any] = {}
    if not keys:
        return {"runs": runs}
    key_ind = indent(keys[0])
    steps_at: int | None = None
    for i, ln in enumerate(block):
        m = re.match(rf"^ {{{key_ind}}}([A-Za-z0-9_\-]+):\s*(.*)$", ln)
        if m and m.group(1) == "using":
            runs["using"] = unquote(_strip_comment(m.group(2)))
        elif m and m.group(1) == "steps":
            steps_at = i
    if steps_at is None:
        return {"runs": runs}
    items: list[str] = []
    dash: int | None = None
    for ln in block[steps_at + 1:]:
        if not ln.strip():
            items.append("")
            continue
        ind = indent(ln)
        if ind < key_ind or (ind == key_ind and not ln.lstrip().startswith("-")):
            break  # left the steps list
        if dash is None:
            dash = ind
        if ind < dash:  # a comment outside the items
            continue
        items.append(" " * 6 + ln[dash:])
    doc = _scan_workflow("jobs:\n  action:\n    steps:\n" + "\n".join(items))
    runs["steps"] = (doc["jobs"].get("action") or {}).get("steps") or []
    return {"runs": runs}


_NOT_A_GATE = re.compile(r"\s#\s*not-a-gate:\s*(.*?)\s*$")


def _job_blocks(lines: list[str]) -> Iterator[tuple[str, list[str]]]:
    """Each job under `jobs:` with its own lines, blank and comment lines left out."""
    ji = next((i for i, ln in enumerate(lines) if re.match(r"^jobs:\s*(#.*)?$", ln)), None)
    if ji is None:
        return
    job_ind: int | None = None
    job: str | None = None
    body: list[str] = []
    for ln in lines[ji + 1:]:
        stripped = ln.strip()
        if not stripped or stripped.startswith("#"):
            continue
        ind = len(ln) - len(ln.lstrip(" "))
        if ind == 0:  # left the jobs mapping
            break
        if job_ind is None:
            job_ind = ind
        if ind == job_ind:  # a job id
            if job:
                yield job, body
            m = re.match(r"^\s*([A-Za-z0-9_\-]+):\s*(#.*)?$", ln)
            job, body = (m.group(1) if m else None), []
        else:
            body.append(ln)
    if job:
        yield job, body


def _step_marks(body: list[str]) -> dict[int, str]:
    """{position in `steps:`: reason} for the marked steps of one job's lines."""
    def indent(s: str) -> int:
        return len(s) - len(s.lstrip(" "))

    if not body:
        return {}
    child_ind = indent(body[0])
    si = next((i for i, ln in enumerate(body)
               if indent(ln) == child_ind and re.match(r"^\s*steps:\s*(#.*)?$", ln)), None)
    if si is None or si + 1 >= len(body) or not body[si + 1].strip().startswith("-"):
        return {}
    item_ind = indent(body[si + 1])
    marks: dict[int, str] = {}
    pos, key_col = -1, 0
    for ln in body[si + 1:]:
        ind, stripped = indent(ln), ln.strip()
        if ind < item_ind or (ind == item_ind and not stripped.startswith("-")):
            break  # left the steps list
        if ind == item_ind:  # a new step: its `- ` line
            pos += 1
            key_col = ind + 1 + indent(stripped[1:])
        elif not (ind == key_col and re.match(r"^\s*(name|uses):", ln)):
            continue
        m = _NOT_A_GATE.search(ln)
        if m:
            marks[pos] = m.group(1)
    return marks


def not_a_gate_marks(text: str) -> dict[str, dict[int, str]]:
    """The steps a workflow marks `# not-a-gate: <reason>`, by job id and position.

    `dev-quality-gates.md` makes every named step a gate unless it carries that
    marker. It is a comment, and PyYAML drops comments, so it is read from the
    text: on the step's opening `- ` line, or on its `name:` or `uses:` line,
    never inside a block scalar. A step is identified by its position in the
    job's `steps:` list (0-based), which both YAML readers keep, so a marked
    step with no `name:` is found as well. Returns {job id: {position: reason}}.
    """
    marks: dict[str, dict[int, str]] = {}
    for job, body in _job_blocks(text.splitlines()):
        found = _step_marks(body)
        if found:
            marks[job] = found
    return marks


# ─────────────────────────────────────────────────────────────────────
# discovery
# ─────────────────────────────────────────────────────────────────────
def project_root() -> Path:
    p = Path.cwd().resolve()
    for cand in [p, *p.parents]:
        if (cand / ".git").exists():
            return cand
    return p


def is_gate_trigger(triggers: Any) -> bool:
    """True when the workflow runs on a pull request or on a push of any branch.

    Only those are pre-push gates. Everything else — `release`, `schedule`,
    `workflow_dispatch`, a `push` restricted to tags, a `pull_request` on
    `types: [closed]` alone — is a release or an operation, and this
    script runs before every push from a laptop.

    A `push` is tag-only when it filters on `tags`/`tags-ignore` and on neither
    `branches` nor `branches-ignore`: GitHub then never fires it for a branch
    (with both kinds of filter it fires for either; with neither, for both).
    A `push` that names its `branches` is not a gate either: it runs on those
    branches, the integration ones, after a merge. Once every gate workflow ran, a labelling
    workflow (`push: branches: [main]`) would have run its script against GitHub with the
    workstation's credentials. `branches-ignore` still reaches the branch being pushed, so it
    counts.

    The first version took any `push` key as a gate and scored candidates by runnable
    steps, so with no --workflow it selected a tag-triggered publish workflow (5 runnable
    steps) over a secret scan (2), and listed `mvn deploy` to the production
    artifact registry as runnable. Without --keep-going the run stopped at the tag
    guard; with it, the laptop could have published the BOM with its own
    credentials.
    """
    if isinstance(triggers, str):
        triggers = {triggers: None}
    elif isinstance(triggers, list):
        triggers = {str(t): None for t in triggers}
    if not isinstance(triggers, dict):
        return False
    if "pull_request" in triggers and not _closed_only(triggers["pull_request"]):
        return True
    if "push" not in triggers:
        return False
    push = triggers["push"]
    if not isinstance(push, dict):  # bare `push:` — every branch and every tag
        return True
    if "branches" in push:
        return False
    return "branches-ignore" in push or ("tags" not in push and "tags-ignore" not in push)


def _closed_only(pull_request: Any) -> bool:
    """`pull_request: types: [closed]` runs after a merge (release-on-merge), never on a change.

    Such a workflow was once a candidate
    for auto-selection, with only the publish table between it and a publish.
    """
    types = pull_request.get("types") if isinstance(pull_request, dict) else None
    if isinstance(types, str):
        types = [types]
    return isinstance(types, list) and bool(types) and {str(t) for t in types} == {"closed"}


def find_workflows(root: Path, forced: str | None) -> tuple[list[Path], list[Path]]:
    """(the workflows to run, the gate workflows that can run nothing here), each by file name.

    Every gate workflow runs, not the one that scores highest. Picking one by runnable
    steps sent a tie to the alphabetically first file and never named the other: in a
    repository with two gate workflows, adding a third displaced the secret gate as the
    local default before a push, and a fourth displaced that in turn. No count can say which
    of two real gates matters.
    """
    if forced:
        # Resolve against the repo root: `--workflow .github/workflows/x.yml`
        # is what a person types, and the caller later does relative_to(root),
        # which raises ValueError on a relative path. The escape hatch out of
        # a vacuous plan crashed with a traceback instead of running the gate
        # it was pointed at.
        f = Path(forced)
        f = f if f.is_absolute() else (root / f)
        if not f.is_file():
            # Fail where the input is read, naming it. Returning None here sent
            # a typo'd --workflow down the auto-discovery fallback, which then
            # ran a DIFFERENT plan (`make gate`) and reported it as a normal
            # run — an explicit choice silently replaced by another one.
            sys.exit(f"{RED}--workflow {forced}: no such file{OFF}")
        return [f.resolve()], []
    wf_dir = root / ".github" / "workflows"
    if not wf_dir.is_dir():
        return [], []
    runnable: list[Path] = []
    idle: list[Path] = []
    for f in sorted(wf_dir.glob("*.y*ml")):
        doc = load_yaml(f)
        # YAML 1.1 reads a bare `on:` key as the boolean True, so a workflow
        # written `on: push` lands under doc[True] as the STRING "push" — and
        # set("push") is {"p","u","s","h"}, which intersects nothing. The
        # workflow was then skipped silently, which is indistinguishable from
        # a repo that has no gate workflow at all.
        triggers = doc.get("on") or doc.get(True) or {}
        if not is_gate_trigger(triggers):
            continue
        # Count RUNNABLE steps, not steps. Adding a two-step tracker workflow to a
        # repo whose real CI is workflow_dispatch (never eligible here) once made a
        # workflow of two third-party actions, both SKIP, the whole plan: the tool
        # reported zero gates as a normal run. A workflow that can run nothing is
        # not a gate, so it must not hide the Makefile fallback, which usually IS one.
        (runnable if runnable_steps(doc, f, default_job(doc, f)) else idle).append(f)
    return runnable, idle


def default_job(doc: dict[str, Any], wf: Path) -> str:
    """The job that runs when none is named: the one with most runnable steps, the first on a tie."""
    jobs = list(doc.get("jobs") or {})
    return max(jobs, key=lambda j: runnable_steps(doc, wf, j)) if jobs else ""


def runnable_steps(doc: dict[str, Any], wf: Path, jid: str) -> int:
    """How many steps of job `jid` can run here."""
    _, raw, raw_env = pick_job(doc, jid)
    marks = not_a_gate_marks(wf.read_text()).get(jid, {})
    return sum(1 for s in expand_replays([Step(0, st, raw_env, not_a_gate=marks.get(i))
                                          for i, st in enumerate(raw) if isinstance(st, dict)])
               if not s.skip_reason)


def pick_job(doc: dict[str, Any],
             wanted: str | None) -> tuple[str, list[dict], dict[str, str]]:
    """The job's steps AND its `env:` block — the steps are unreadable without it."""
    jobs = doc.get("jobs") or {}
    if wanted:
        for jid, job in jobs.items():
            if wanted in (jid, (job or {}).get("name", "")):
                return jid, (job or {}).get("steps") or [], (job or {}).get("env") or {}
        return wanted, [], {}
    best = ("", [], {})
    for jid, job in jobs.items():
        steps = (job or {}).get("steps") or []
        if len(steps) > len(best[1]):
            best = (jid, steps, (job or {}).get("env") or {})
    return best


def job_working_directory(doc: dict[str, Any], jid: str) -> str | None:
    """The job's `defaults.run.working-directory`, which every step inherits."""
    job = (doc.get("jobs") or {}).get(jid) or {}
    run = ((job.get("defaults") or {}).get("run")) or {}
    value = run.get("working-directory")
    return str(value) if value else None


# ─────────────────────────────────────────────────────────────────────
# planning
# ─────────────────────────────────────────────────────────────────────
# `<owner>/<repo>/actions/<name>@<ref>`: a gate a repository publishes under `actions/`.
# `actions/checkout@v4`, `actions/cache/restore@v4`, `./local-action` and `docker://...` do not
# have this shape and stay environment setup.
_PUBLISHED_ACTION = re.compile(r"([\w-][\w.-]*)/([\w-][\w.-]*)/(actions/[\w.-]+)@(\S+)")


def published_action(uses: str) -> tuple[str, str, str, str] | None:
    """(owner, repo, path, ref) of a published action's `uses:`, or None for any other shape."""
    m = _PUBLISHED_ACTION.fullmatch(uses.strip())
    return (m.group(1), m.group(2), m.group(3), m.group(4)) if m else None


def short_head(clone: Path) -> str:
    """The clone's `git rev-parse --short HEAD`, or a phrase saying there is none."""
    out = subprocess.run(["git", "-C", str(clone), "rev-parse", "--short", "HEAD"],
                         capture_output=True, text=True, timeout=10)
    return out.stdout.strip() if out.returncode == 0 else "no git HEAD"


def expand_replays(steps: list[Step]) -> list[Step]:
    """The plan: every step, a replayed action replaced by its own steps."""
    return [part for s in steps for part in (s.replay or [s])]


class Step:
    def __init__(self, idx: int, raw: dict[str, Any],
                 job_env: dict[str, str] | None = None,
                 job_working_directory: str | None = None,
                 not_a_gate: str | None = None,
                 replayable: bool = True):
        self.idx = idx
        self.name = raw.get("name") or raw.get("uses") or f"step {idx}"
        self.run = raw.get("run")
        self.uses = raw.get("uses")
        # Job-level `env:` first, the step's own on top -- the precedence
        # GitHub applies. Dropping the job block used to report FAIL locally on
        # a workflow that is green in CI, because that is where the variables
        # almost always live.
        self.env = {**(job_env or {}), **(raw.get("env") or {})}
        # Where GitHub runs the step: its own `working-directory`, else the job's
        # default, else the repository root. Ignoring it ran `npm test` from the
        # root and reported FAIL on a step CI runs green.
        self.working_directory = raw.get("working-directory") or job_working_directory
        # The reason after `# not-a-gate:` on the step's line, None when unmarked.
        self.not_a_gate = not_a_gate
        self.label = raw.get("name")
        self.inputs = raw.get("with")
        # A step of a replayed action is not replayed again: only the workflow's own `uses:` is.
        self.replayable = replayable
        # The steps of a published action replayed from its sibling clone, in its place.
        self.replay: list[Step] = []
        self.skip_reason: str | None = None
        self._classify()

    def _classify(self) -> None:
        # First, so it is the reason shown: a deploy step named "Deploy to ..."
        # was SKIP only for an unresolved expression — an accident, not a guard.
        published = publishes(self.run) if self.run else None
        if published:
            self.skip_reason = (f"publishes ({published}) — step '{self.name}' is a release, "
                                "never run locally: it would publish with this machine's credentials")
            return
        # The workflow says this step is not a gate (dev-quality-gates.md): a tool install
        # that reached `sudo tar` on a workstation was run as one.
        if self.not_a_gate is not None:
            self.skip_reason = f"not-a-gate: {self.not_a_gate}" if self.not_a_gate else "not-a-gate"
            return
        if not self.run:
            action = published_action(str(self.uses)) if self.uses and self.replayable else None
            if action:
                self._replay(*action)
                return
            self.skip_reason = (
                f"action step (`{self.uses}`) — environment setup, not a gate"
                if self.uses else "no shell command"
            )
            return
        # Only the entries env_overlay() keeps: one it leaves out never reaches the step, so
        # demanding its secret would skip a step for a value that is thrown away.
        missing = [
            ref.split(".", 1)[1]
            for ref in EXPR.findall(" ".join(str(v) for v in self.env.values() if resolvable(str(v))))
            if ref.startswith("secrets.") and not os.environ.get(ref.split(".", 1)[1])
        ]
        if missing:
            self.skip_reason = f"needs secret(s) {', '.join(missing)} — export them to run it"
            return
        unresolved = [r for r in EXPR.findall(self.run) if not r.startswith(("env.", "github."))]
        # What EXPR cannot read at all (`||`, a function call) reached bash as literal text.
        unresolved += [w for w in ANY_EXPR.findall(self.run) if not EXPR.fullmatch(w)]
        if unresolved:
            self.skip_reason = f"unresolved CI expression(s): {', '.join(sorted(set(unresolved)))}"
            return
        # Blanked, `${{ steps.a.outputs.dir }}` became Path(""), the repository root — the
        # place #993 says a step with a working-directory must never run from.
        if self.working_directory and not resolvable(str(self.working_directory)):
            self.skip_reason = (f"unresolved CI expression in working-directory "
                                f"'{self.working_directory}'")
            return
        # Runner-only reporting files (job summary, step outputs): CI plumbing,
        # not gates. Locally the variable is empty and the redirect fails,
        # which would report a green pipeline as broken. GITHUB_ENV and
        # GITHUB_PATH are NOT reporting: they change every later step's
        # environment, so main() gives each run its own and carries what a
        # step writes there into the next steps.
        runner_files = [v for v in ("GITHUB_STEP_SUMMARY", "GITHUB_OUTPUT")
                        if v in self.run and not os.environ.get(v)]
        if runner_files:
            self.skip_reason = (f"writes to {', '.join(runner_files)} — GitHub runner "
                                "reporting, not a gate")

    def _replay(self, owner: str, repo: str, path: str, ref: str) -> None:
        """Plan the published action `uses:` names from its sibling clone, or say why not.

        The clone is `../<repo>` of the repository root, which main() makes the working directory.
        """
        where = f"action step (`{self.uses}`)"
        if self.inputs:
            self.skip_reason = f"{where} passes `with:` inputs, which a replay does not pass"
            return
        root = Path.cwd()
        clone = root.parent / repo
        action_dir = clone / path
        if not (action_dir / "action.yml").is_file():
            self.skip_reason = f"{where} — clone {owner}/{repo} beside this repository to replay it"
            return
        head = short_head(clone)
        runs = load_action(action_dir / "action.yml").get("runs")
        using = runs.get("using") if isinstance(runs, dict) else None
        if using != "composite":
            self.skip_reason = (f"{where} — ../{repo}/{path} is `using: {using}`; "
                                "only a composite action is replayed")
            return
        label = (f"{self.label}: " if self.label else "") + (
            f"replay of {owner}/{repo}/{path} from ../{repo} at {head} (pinned {ref})")
        # The caller's `env:` reaches an action's steps on GitHub as well; the runner's two
        # variables win over both.
        runner = {"GITHUB_ACTION_PATH": str(action_dir.resolve()), "GITHUB_WORKSPACE": str(root)}
        for n, st in enumerate(runs.get("steps") or [], 1):
            name = f"{label}: {st.get('name') or st.get('uses') or f'step {n}'}"
            raw = {"name": name, "run": st.get("run"), "uses": st.get("uses"),
                   "env": {**(st.get("env") or {}), **runner}}
            self.replay.append(Step(self.idx, raw, self.env, replayable=False))
        if not self.replay:
            self.skip_reason = f"{where} — ../{repo}/{path} is a composite action with no steps"

    def command(self) -> str:
        return expand(self.run or "")

    def cwd(self) -> Path | None:
        """The step's working directory relative to the project root, or None for the root."""
        return Path(expand(str(self.working_directory))) if self.working_directory else None

    def env_overlay(self) -> dict[str, str]:
        """The step's `env:` as this runner can know it — an entry it cannot resolve is left out.

        The overlay is applied over the parent environment, so an entry blanked to "" hid the
        value the shell exported and defeated a tool's own unset-only default (Make's `?=`):
        `GCLOUD_TOKEN: ${{ steps.auth.outputs.access_token }}` failed the gate with the token
        exported. Left out, the parent's value passes through, or nothing does.

        A value only PARTLY resolvable is left out whole, the way `_classify` refuses a `run:`
        holding one unresolved reference instead of running it half-expanded: `Bearer ` is not
        the token, and it would override the parent just the same.
        """
        return {k: expand(str(v)) for k, v in self.env.items() if resolvable(str(v))}


def resolvable(text: str) -> bool:
    """True when every `${{ … }}` in *text* is a plain `env.X` or `secrets.X` reference.

    An unset `env.X` or `secrets.X` still counts: it resolves, to "" — what `expand` gives it.
    """
    for whole in ANY_EXPR.findall(text):
        m = EXPR.fullmatch(whole)
        if not m or not m.group(1).startswith(LOCAL_REFS):
            return False
    return True


def expand(text: str) -> str:
    """Resolve `${{ ... }}` against the environment; blank out what we cannot.

    Only `env.` and `secrets.` refs resolve — everything else GitHub would
    expand (`github.*`, `runner.*`, bare literals) has no local meaning and
    becomes empty. That suits a command, which `_classify` has already vetted;
    it does not suit a step's `env:` entry, where an empty string overrides the
    parent's value — so `env_overlay` drops what `resolvable` refuses instead
    of expanding it here.

    The guard on the prefix is not cosmetic: EXPR's character class matches
    bare identifiers too, so `${{ RUNNER_TEMP }}` captures `RUNNER_TEMP`, and
    splitting that on "." yields one element. Indexing [1] then raises
    IndexError and takes the whole harness down with a traceback instead of a
    verdict — the failure this tool exists to prevent. Both call sites go
    through here so the guard cannot go missing from one of them again.
    """
    def sub(m: "re.Match[str]") -> str:
        ref = m.group(1)
        if ref.startswith(LOCAL_REFS):
            return os.environ.get(ref.split(".", 1)[1], "")
        return ""

    return EXPR.sub(sub, text)


CARRIED = ("GITHUB_ENV", "GITHUB_PATH")


def carry(files: dict[str, Path], env: dict[str, str]) -> None:
    """Apply what a step wrote to GITHUB_PATH and GITHUB_ENV to *env*, as the runner does.

    GITHUB_PATH: one directory per line, each prepended to PATH. GITHUB_ENV: `NAME=value` lines,
    or `NAME<<DELIMITER` followed by lines up to DELIMITER for a multi-line value. Both files are
    emptied after reading, so each step's writes are applied once.
    """
    path_file, env_file = files["GITHUB_PATH"], files["GITHUB_ENV"]
    for line in path_file.read_text(encoding="utf-8").splitlines():
        if line.strip():
            env["PATH"] = f"{line.strip()}{os.pathsep}{env.get('PATH', '')}"
    lines = iter(env_file.read_text(encoding="utf-8").splitlines())
    for line in lines:
        if "<<" in line and ("=" not in line or line.index("<<") < line.index("=")):
            name, delimiter = line.split("<<", 1)
            value = []
            for body in lines:
                if body == delimiter:
                    break
                value.append(body)
            env[name] = "\n".join(value)
        elif "=" in line:
            name, value = line.split("=", 1)
            env[name] = value
    path_file.write_text("", encoding="utf-8")
    env_file.write_text("", encoding="utf-8")


def run_steps(steps: list[Step], *, keep_going: bool) -> tuple[list[str], int, list[Step]]:
    """Run the runnable steps in order; return the failed step names, how many ran, and the skipped steps."""
    failures: list[str] = []
    skipped: list[Step] = []
    ran = 0
    # The runner gives every step a GITHUB_ENV and a GITHUB_PATH file and applies what one step
    # writes there to the steps after it; without it, a step that puts the project's venv on
    # PATH was skipped and the next step's tool was not found. Ours, even inside CI:
    # the runner applies its own only after this whole step ends.
    runner_dir = Path(tempfile.mkdtemp(prefix="dev-ci-run-"))
    files = {v: runner_dir / v.lower() for v in CARRIED}
    for f in files.values():
        f.touch()
    carried: dict[str, str] = dict(os.environ)
    try:
        for s in steps:
            if s.skip_reason:
                skipped.append(s)
                print(f"{YELLOW}SKIP{OFF}  {s.name}  {DIM}({s.skip_reason}){OFF}")
                continue
            print(f"{DIM}····{OFF}  {s.name}", flush=True)
            env = {**carried, **{v: str(f) for v, f in files.items()}, **s.env_overlay()}
            cwd = s.cwd()
            if cwd is not None and not cwd.is_dir():
                # CI fails here too; running from the root instead would test something else.
                failures.append(s.name)
                ran += 1
                print(f"{RED}FAIL{OFF}  {s.name} {DIM}(working-directory {cwd} does not exist){OFF}")
                if not keep_going:
                    break
                continue
            t0 = time.time()
            proc = subprocess.run(["bash", "-eo", "pipefail", "-c", s.command()], env=env, cwd=cwd)
            carry(files, carried)
            dt = f"{time.time() - t0:.0f}s"
            ran += 1
            if proc.returncode == 0:
                print(f"{GREEN}PASS{OFF}  {s.name} {DIM}({dt}){OFF}")
            else:
                failures.append(s.name)
                print(f"{RED}FAIL{OFF}  {s.name} {DIM}({dt}, exit {proc.returncode}){OFF}")
                if not keep_going:
                    break
    finally:
        shutil.rmtree(runner_dir, ignore_errors=True)
    return failures, ran, skipped


def refuse_vacuous(source: str) -> int:
    """A plan whose every step is skipped verified NOTHING.

    Seen once: adding a two-step tracker workflow to a repo whose
    real CI is `workflow_dispatch` (and therefore not eligible here) made this
    script select the tracker, classify both of its third-party action steps as
    SKIP, print "0 gate(s) passed" and exit 0. Green, before every push, having
    run nothing. A check that finds no problems and one that CANNOT find
    problems are indistinguishable from outside — so this one says which it is.
    """
    print(f"{RED}Nothing runnable in {source}.{OFF}\n"
          "Every step was skipped, so this run verified NOTHING — it is not a pass.\n"
          "Point it at the real gate:  dev-ci-run.py --workflow <file> [--job <id>]\n"
          "List what it can see:       dev-ci-run.py --list", file=sys.stderr)
    return 2


Plan = list[tuple[str, list[Step]]]


def workflow_plan(root: Path, workflows: list[Path], job: str | None) -> tuple[Plan, list[str]] | None:
    """One group per workflow, each run on its own as each gets its own runner in CI, and the
    other jobs that could run. None, said on stderr, when a workflow parsed to zero steps."""
    plan: Plan = []
    others: list[str] = []
    for wf in workflows:
        doc = load_yaml(wf)
        jid, raw_steps, job_env = pick_job(doc, job or default_job(doc, wf))
        job_wd = job_working_directory(doc, jid)
        marks = not_a_gate_marks(wf.read_text()).get(jid, {})
        steps = expand_replays([Step(i, s, job_env, job_wd, marks.get(i - 1))
                                for i, s in enumerate(raw_steps, 1) if isinstance(s, dict)])
        if not steps:
            print(f"{RED}Found {wf} but parsed zero steps.{OFF} "
                  "Refusing to report success on an empty plan — check the file "
                  "or pass --job.", file=sys.stderr)
            return None
        plan.append((f"{wf.relative_to(root)} · job {jid}", steps))
        if not job:
            # One job per workflow runs, the one with most runnable steps; any other that could is named.
            others += [f"{wf.relative_to(root)} · job {other}" for other in (doc.get("jobs") or {})
                       if other != jid and runnable_steps(doc, wf, other)]
    return plan, others


def narrow(plan: Plan, from_: str | None, only: str | None) -> Plan | None:
    """--from and --only, judged over the whole plan, never per workflow. None, said on stderr, on no match."""
    if from_:
        hit = next(((g, k) for g, (_, steps) in enumerate(plan)
                    for k, s in enumerate(steps) if from_.lower() in s.name.lower()), None)
        if hit is None:
            print(f"{RED}--from {from_!r} matched no step{OFF}", file=sys.stderr)
            return None
        g, k = hit
        plan = [(plan[g][0], plan[g][1][k:])] + plan[g + 1:]
    if only:
        plan = [(src, [s for s in steps if only.lower() in s.name.lower()]) for src, steps in plan]
        plan = [(src, steps) for src, steps in plan if steps]
        if not plan:
            print(f"{RED}--only {only!r} matched no step{OFF}", file=sys.stderr)
            return None
    return plan


def list_plan(plan: Plan, sources: str) -> int:
    """--list: the plan, run nothing."""
    runnable = total = 0
    for src, steps in plan:
        print(f"\n{BOLD}{src}{OFF}")
        for s in steps:
            mark = f"{YELLOW}SKIP{OFF}" if s.skip_reason else f"{DIM}run {OFF}"
            print(f"  {mark}  {s.name}" + (f"  {DIM}({s.skip_reason}){OFF}" if s.skip_reason else ""))
        runnable += sum(1 for s in steps if not s.skip_reason)
        total += len(steps)
    print(f"\n{runnable} runnable · {total - runnable} skipped")
    return 0 if runnable else refuse_vacuous(sources)


def run_plan(plan: Plan, sources: str, *, keep_going: bool) -> int:
    """Run each workflow's steps on their own; stop at the first failure unless keep_going."""
    failures: list[str] = []
    skipped: list[Step] = []
    ran = 0
    for src, steps in plan:
        print(f"\n{BOLD}{src}{OFF}")
        f, r, sk = run_steps(steps, keep_going=keep_going)
        # Step names repeat across workflows; the failure names its workflow.
        failures += [f"{name} ({src})" if len(plan) > 1 else name for name in f]
        ran += r
        skipped += sk
        if f and not keep_going:
            break

    print()
    if not ran and not failures:
        return refuse_vacuous(sources)
    if failures:
        print(f"{RED}{BOLD}{len(failures)} gate(s) failed:{OFF} " + ", ".join(failures))
        print("Fix locally and re-run — CI runs the same steps.")
        return 1
    print(f"{GREEN}{BOLD}{ran} gate(s) passed{OFF}"
          + (f" · {len(skipped)} skipped (see reasons above)" if skipped else ""))
    if skipped:
        print(f"{DIM}Skipped gates were NOT verified — name them in the PR body.{OFF}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(add_help=True, description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--list", action="store_true", help="show the plan, run nothing")
    ap.add_argument("--only", metavar="TEXT", help="run only steps whose name matches")
    ap.add_argument("--from", dest="from_", metavar="TEXT", help="start at the matching step")
    ap.add_argument("--keep-going", action="store_true", help="do not stop at the first failure")
    ap.add_argument("--workflow", metavar="FILE", help="run only this workflow file")
    ap.add_argument("--job", metavar="JOB", help="with --workflow, pick its job by id or name")
    args = ap.parse_args()

    root = project_root()
    os.chdir(root)

    if args.job and not args.workflow:
        # A job id belongs to one workflow; over every workflow it would empty all the others.
        print(f"{RED}--job picks a job of one workflow: pass --workflow too{OFF}", file=sys.stderr)
        return 2
    workflows, idle = find_workflows(root, args.workflow)
    built = workflow_plan(root, workflows, args.job)
    if built is None:
        return 2
    plan, other_jobs = built
    # Named even when the plan ends up elsewhere, or nowhere: an idle gate workflow is never silent.
    not_run = [f"{wf.relative_to(root)}  {DIM}(a gate workflow with no step that can run here){OFF}"
               for wf in idle] + [f"{job}  {DIM}(another job of that workflow: --workflow <file> --job <id>){OFF}"
                                  for job in other_jobs]
    if not plan:  # fallbacks
        mk = root / "Makefile"
        pkg = root / "package.json"
        # `gate` before `ci`, deliberately. This script is meant to run before
        # EVERY push, and in a project where `ci`
        # ends in a publish step that would push images to a registry on
        # every pre-push check. Where both exist, `gate` is by convention
        # the same battery minus the publish; where only `ci` exists it is
        # still the right answer. The asymmetry is what decides: picking
        # `gate` when `ci` was meant costs one missing publish the operator
        # runs on purpose, picking `ci` when `gate` was meant publishes
        # artifacts nobody asked for.
        mk_text = mk.read_text() if mk.is_file() else ""
        mk_target = next((t for t in ("gate", "ci")
                          if re.search(rf"^{t}:", mk_text, re.M)), None)
        if mk_target:
            plan = [(f"Makefile target `{mk_target}`",
                     [Step(1, {"name": f"make {mk_target}", "run": f"make {mk_target}"})])]
        elif pkg.is_file() and "ci" in (json.loads(pkg.read_text()).get("scripts") or {}):
            plan = [("package.json script `ci`", [Step(1, {"name": "npm run ci", "run": "npm run ci"})])]
        else:
            for line in not_run:
                print(f"{YELLOW}not run{OFF}  {line}", file=sys.stderr)  # before the error, piped or not
            print(f"{RED}No CI definition found{OFF} (.github/workflows on pull_request or a push "
                  "not limited to named branches, Makefile `gate`/`ci`, or package.json `ci`).",
                  file=sys.stderr)
            return 2

    narrowed = narrow(plan, args.from_, args.only)
    if narrowed is None:
        return 2
    plan = narrowed

    sources = ", ".join(src for src, _ in plan)
    print(f"{BOLD}local CI gates{OFF} — {sources}")
    for line in not_run:
        print(f"{YELLOW}not run{OFF}  {line}")
    return list_plan(plan, sources) if args.list else run_plan(plan, sources, keep_going=args.keep_going)


if __name__ == "__main__":
    sys.exit(main())
