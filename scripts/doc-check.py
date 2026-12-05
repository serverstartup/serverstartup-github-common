#!/usr/bin/env python3
"""Run every documentation detector over a repository and fold their verdicts into one.

The runner holds no list of detectors. It finds them by name:

  doc-*-check.py           beside this file: the detectors the rules repository ships
  project-doc-*-check.py   in <repo>/scripts/: the detectors the repository owns

The detector contract, for both kinds:

  <detector> --self-test   plants its defects in a throwaway git repository in a temporary
                           directory (never the working tree) and runs its real entry over
                           it, discovery included; exits 1 when it finds every one of them.
                           Any other answer means the detector is blind.
  <detector>               no arguments, run from the repository root, answers with an
                           integer exit code, one of the four of a quality gate:

      0 clean   1 finding   2 nothing inspected   3 blind

  A usage error is 3, never 2: 2 claims the detector looked and found nothing to look at.

The runner asks every detector for its self-test before its real run; a detector whose
self-test does not answer 1 is blind and its real run is skipped. A detector that cannot
start, crashes (an exception other than SystemExit), exits with something other than an
integer (`sys.exit("message")`, a bare `sys.exit()`, or no exit at all), runs past its
ceiling or exits with a code outside 0-3 is blind too. The runner exits

  1  when any detector exited 1 or 3
  2  when every detector exited 2 (nothing was inspected anywhere)
  0  otherwise
  3  when the runner itself is blind: no detector found, its planted defects not
     reported as planted, --repo not a git repository, --base given and not
     resolvable, a usage error, or a crash of its own

Before anything else it plants two fake detectors in a temporary directory (never the
repository), run through the same plumbing as the real ones: one with a finding, which
must come back 1, and one that crashes, which must come back 3. Their output is captured,
so a green run shows no traceback; it is printed only when a plant comes back wrong. Its first line names
the version that ran: DOC_CHECK_VERSION from the environment when set (the composite
action passes its own ref, as it is fetched without .git), else `git describe` of this
file's repository, else "unversioned"; then the file, so every green says which runner
produced it.

Options:
  --repo PATH   repository to check (default: git toplevel of the working directory)
  --base REF    passed to every detector as DOC_CHECK_BASE, for detectors that judge
                only what a change touches; an unresolvable REF exits 3, never 0. In CI
                the base must be fetched (checkout with fetch-depth: 0, or a fetch of
                the base ref), or it does not resolve

Stdlib only, Python 3.11+.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
import traceback
from dataclasses import dataclass
from pathlib import Path

SKILL_PATTERN = "doc-*-check.py"
PROJECT_PATTERN = "project-doc-*-check.py"
BASE_ENV = "DOC_CHECK_BASE"
VERSION_ENV = "DOC_CHECK_VERSION"
SELF_TEST = "--self-test"
# Ceilings. A detector reads one repository's pages; a git query answers at once. Past these the
# process is killed and reported blind, so a hung detector names itself instead of the CI job's
# own timeout naming nothing.
DETECTOR_TIMEOUT_S = 600
GIT_TIMEOUT_S = 30

CLEAN, FINDING, NOTHING, BLIND = 0, 1, 2, 3
VERDICTS = {CLEAN: "clean", FINDING: "finding", NOTHING: "nothing inspected", BLIND: "blind"}

#: How every detector is launched. In plain Python a crash exits 1 and `sys.exit("message")`
#: exits 1 too, both reading as a finding. Here only an integer exit code passes through; a crash
#: (traceback printed), a non-integer or empty `SystemExit`, or a script that ends without exiting
#: is 3. `-I` keeps the working directory (the repository under check) off sys.path, so the
#: script's own directory is put first, as a direct run would.
LAUNCHER = """\
import os, runpy, sys, traceback
path = sys.argv[1]
sys.argv = sys.argv[1:]
sys.path.insert(0, os.path.dirname(os.path.abspath(path)))
try:
    runpy.run_path(path, run_name="__main__")
except SystemExit as exc:
    if isinstance(exc.code, int):
        raise
    print(f"doc-check: {path}: exited with {exc.code!r}, not an exit code: blind (3)", file=sys.stderr)
    sys.exit(3)
except Exception:
    traceback.print_exc()
    sys.exit(3)
print(f"doc-check: {path}: ended without an exit code: blind (3)", file=sys.stderr)
sys.exit(3)
"""

PLANTED_FINDING = "import sys\nraise SystemExit(1)\n"
PLANTED_CRASH = ("import sys\nif sys.argv[1:] == ['--self-test']:\n    raise SystemExit(1)\n"
                 "raise RuntimeError('planted crash')\n")


@dataclass(frozen=True)
class Detector:
    name: str
    path: Path


def runner_version(here: Path) -> str:
    """DOC_CHECK_VERSION when set, else `git describe` of the runner's repository, else "unversioned"."""
    declared = os.environ.get(VERSION_ENV, "").strip()
    if declared:
        return declared
    try:
        out = subprocess.run(
            ["git", "-C", str(here), "describe", "--tags", "--match", "v[0-9]*", "--dirty"],
            capture_output=True, text=True, timeout=GIT_TIMEOUT_S, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "unversioned"
    described = out.stdout.strip()
    return described if out.returncode == 0 and described else "unversioned"


def discover(runner_dir: Path, repo: Path) -> list[Detector]:
    """Skill-owned detectors beside the runner, then project-owned ones in <repo>/scripts/."""
    me = Path(__file__).resolve()
    # Never itself: a runner that ran itself would fork without end.
    found: list[Path] = sorted(p for p in runner_dir.glob(SKILL_PATTERN) if p.is_file() and p.resolve() != me)
    scripts = repo / "scripts"
    if scripts.is_dir():
        found += sorted(p for p in scripts.glob(PROJECT_PATTERN) if p.is_file())
    return [Detector(p.name, p) for p in found]


def command(detector: Detector, *args: str) -> list[str]:
    return [sys.executable, "-I", "-c", LAUNCHER, str(detector.path), *args]


def run(detector: Detector, repo: Path, env: dict[str, str], *args: str, log: list[str] | None = None) -> int:
    """Run one detector from the repository root; an exit outside 0-3 is blind.

    With `log`, the detector's output is captured into it instead of reaching the terminal: the
    runner's own planted detectors print a traceback by design, and a green log must show none.
    """
    capture = log is not None
    try:
        done = subprocess.run(command(detector, *args), cwd=repo, env=env, check=False,
                              timeout=DETECTOR_TIMEOUT_S, capture_output=capture, text=capture)
    except OSError as exc:
        print(f"doc-check: {detector.name}: cannot start: {exc}", file=sys.stderr)
        return BLIND
    except subprocess.TimeoutExpired:
        print(f"doc-check: {detector.name}: timed out after {DETECTOR_TIMEOUT_S} s, killed", file=sys.stderr)
        return BLIND
    if log is not None:
        log.append(f"{detector.name} {' '.join(args)} -> {done.returncode}\n{done.stdout}{done.stderr}")
    return done.returncode if done.returncode in VERDICTS else BLIND


def judge(detector: Detector, repo: Path, env: dict[str, str], log: list[str] | None = None) -> int:
    """Its self-test first (must answer 1), then its real run."""
    answer = run(detector, repo, env, SELF_TEST, log=log)
    if answer != FINDING:
        print(f"doc-check: {detector.name}: {SELF_TEST} answered {answer}, expected 1: blind", file=sys.stderr)
        return BLIND
    return run(detector, repo, env, log=log)


def fold(codes: list[int]) -> int:
    """The runner's verdict over its detectors' verdicts (never called with an empty list)."""
    if any(c in (FINDING, BLIND) for c in codes):
        return FINDING
    if all(c == NOTHING for c in codes):
        return NOTHING
    return CLEAN


def planted_defects_found(repo: Path, env: dict[str, str]) -> bool:
    """A finding and a crash, planted outside the repository, through the same judge and fold."""
    with tempfile.TemporaryDirectory() as tmp:
        finding = Path(tmp) / "doc-planted-finding-check.py"
        finding.write_text(PLANTED_FINDING)
        crash = Path(tmp) / "doc-planted-crash-check.py"
        crash.write_text(PLANTED_CRASH)
        log: list[str] = []
        found = judge(Detector(finding.name, finding), repo, env, log)
        crashed = judge(Detector(crash.name, crash), repo, env, log)
    healthy = found == FINDING and crashed == BLIND and fold([CLEAN, found]) == FINDING
    if not healthy:  # the captured output is the evidence of what went wrong
        sys.stderr.write("".join(log))
    return healthy


def git_toplevel(path: Path) -> Path | None:
    """The repository holding `path`; None outside one (or when git does not answer)."""
    try:
        out = subprocess.run(["git", "-C", str(path), "rev-parse", "--show-toplevel"],
                             capture_output=True, text=True, check=False, timeout=GIT_TIMEOUT_S)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return Path(out.stdout.strip()) if out.returncode == 0 and out.stdout.strip() else None


def resolves(repo: Path, ref: str) -> bool:
    """True only when git answered that `ref` names a commit; any other answer is False."""
    try:
        out = subprocess.run(["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
                             capture_output=True, text=True, check=False, timeout=GIT_TIMEOUT_S)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return out.returncode == 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="doc-check.py", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repo", type=Path, help="repository to check (default: git toplevel of the cwd)")
    parser.add_argument("--base", help=f"base ref, passed to detectors as {BASE_ENV}")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:  # argparse exits 2 on a usage error; 2 means "nothing inspected" here
        return CLEAN if exc.code == 0 else BLIND

    here = Path(__file__).resolve().parent
    print(f"doc-check {runner_version(here)} ({Path(__file__).resolve()})", flush=True)

    repo = git_toplevel(args.repo if args.repo else Path.cwd())
    if repo is None:
        print(f"doc-check: BLIND: {args.repo or Path.cwd()} is not inside a git repository", file=sys.stderr)
        return BLIND

    env = dict(os.environ)
    env.pop(BASE_ENV, None)  # a base the caller did not pass must not leak in from the environment
    if args.base is not None:
        if not resolves(repo, args.base):
            print(f"doc-check: BLIND: --base {args.base} does not resolve to a commit in {repo} "
                  "(in CI: fetch it, or check out with fetch-depth: 0)", file=sys.stderr)
            return BLIND
        env[BASE_ENV] = args.base

    if not planted_defects_found(repo, env):
        print("doc-check: BLIND: the planted defects did not come back as planted "
              "(a finding as 1, a crash as 3)", file=sys.stderr)
        return BLIND

    detectors = discover(here, repo)
    if not detectors:
        print(f"doc-check: BLIND: no {SKILL_PATTERN} beside {here} and no {PROJECT_PATTERN} "
              f"in {repo / 'scripts'}", file=sys.stderr)
        return BLIND

    codes: list[int] = []
    for detector in detectors:
        code = judge(detector, repo, env)
        codes.append(code)
        print(f"doc-check: {detector.name}: {VERDICTS[code]} ({code})", flush=True)

    verdict = fold(codes)
    print(f"doc-check: {len(detectors)} detector(s) in {repo}: {VERDICTS[verdict]} ({verdict})")
    return verdict


def entry(argv: list[str] | None = None) -> int:
    """`main` with the launcher's rule: a crash of the runner is blind (3), never a finding (1)."""
    try:
        return main(argv)
    except SystemExit:
        raise
    except Exception:  # noqa: BLE001 -- by contract any crash of the runner is blind, whatever it is
        traceback.print_exc()
        return BLIND


if __name__ == "__main__":
    sys.exit(entry())
