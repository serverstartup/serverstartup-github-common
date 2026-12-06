#!/usr/bin/env python3
"""Check every Mermaid fence in a repository against the project style sheet.

The style sheet is this file's PALETTE/BAND/PIN constants, not prose: a role name
has exactly one colour triplet and a colour triplet has exactly one role name, so
`ext is terracotta here and violet there` cannot survive a run.

    doc-mermaid-check.py [PATH ...]        # default: every tracked *.md of the repository at the cwd

Exit 0 = conformant. Exit 1 = findings, one per line as `file:line  CODE  detail`.
Exit 2 = nothing was checked: the scan found no fences at all, or every fence it found is
exempt (positive control: a green run over an empty inventory certifies nothing).
Exit 3 = blind: an unknown option, a path that does not exist, or no git repository at or
above the working directory.

A diagram whose colour does not mean what the seven roles mean opts out, one fence at a time,
with a line of its own inside the fence, after the diagram-type line:

    %% doc-mermaid: exempt — the colour marks the layer, not the role

The reason is required (EXEMPT-REASON when it is missing or too short). An exempt fence is not
checked at all; the run counts them and names the pages that hold them, so an exemption is a
visible, reviewable line and never a silent pass. A marker outside a fence exempts nothing.

    doc-mermaid-check.py --self-test       # plants INIT-MISSING, INIT-PIN, EXEMPT-REASON in a throwaway repo
                                           # and runs the real entry: 1 = found, 3 = blind
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

# --- the style sheet -------------------------------------------------------
# role -> (fill, stroke, text). Seven roles, seven triplets, no synonyms.
PALETTE: dict[str, tuple[str, str, str]] = {
    "external": ("#fdf3e7", "#c2703d", "#4a2c15"),  # not ours / the far side
    "store": ("#fbf4e0", "#b8912e", "#4a3a10"),  # where the truth is declared
    "ours": ("#f3eef8", "#7a5ba6", "#33204d"),  # ours, at rest
    "runtime": ("#e8f1fb", "#3d6fa8", "#12314f"),  # ours, in motion
    "outcome": ("#eef5ec", "#4f8a52", "#1d3a1f"),  # the good end
    "fault": ("#fbeceb", "#b8474a", "#4d1417"),  # the bad end
    "inert": ("#f4f2ee", "#9a9285", "#5a5248"),  # declared, not live
}
STROKE_WIDTH = "2.4px"
BAND = "fill:#fcfcfa,stroke:#b8b2a8,stroke-dasharray:4 4,color:#5a5248"
PIN = ('"theme":"base"', '"lineColor":"#5a5248"', '"edgeLabelBackground":"#f4f2ee"')
# `classDef` is a parse error in these kinds, so their init block is the only lever.
KIND_KEYS = {"sequence": "actorBkg", "gantt": "taskBkgColor"}

# One fence opts out with this line inside it. The reason is whatever follows the keyword, minus the
# separator; it must say something (EXEMPT_MIN characters), so "x" or "-" is not a reason.
EXEMPT = re.compile(r"^\s*%%\s*doc-mermaid:\s*exempt\b(?P<why>.*)$")
EXEMPT_MIN = 10

FENCE = re.compile(r"^\s*```+\s*mermaid\s*$", re.I)
CLOSE = re.compile(r"^\s*```+\s*$")
CLASSDEF = re.compile(r"^\s*classDef\s+(\w+)\s+(.*)$")
SUBGRAPH = re.compile(r"^\s*subgraph\s+(\w+)\s*\[\s*\"(.*)\"\s*\]\s*$")
BARE_SUBGRAPH = re.compile(r"^\s*subgraph\s+(\w+)\s*$")
STYLE = re.compile(r"^\s*style\s+(\w+)\s+(.*)$")
HR_LABEL = re.compile(r"<hr\s*/?>(.*?)(?=\"|\]|$)")
# A font set inline in a label: Mermaid sizes the box with it, and a renderer that drops or
# overrides the attribute (GitHub's sanitizer, an editor's CSS) draws the text wider than the box.
INLINE_FONT = re.compile(r"<[A-Za-z]+\b[^>]*\sstyle\s*=\s*['\"][^'\"]*font", re.I)
DIRECTIVE = re.compile(r"^\s*(classDef|style|linkStyle|%%)")
FONT_TAG = re.compile(r"<(tt|code|small|span|font|sub|sup|kbd|samp)\b", re.I)

# Every way a `git ls-files` entry can be missing from the working tree, so the message never
# names one cause when the run could not tell which.
WHY_ABSENT = "sparse checkout, uninitialised submodule or dangling link"


def _tracked_markdown(root: Path) -> list[Path]:
    out = subprocess.run(
        ["git", "-C", str(root), "ls-files", "*.md"],
        capture_output=True, text=True, check=True,
    )
    return [root / p for p in out.stdout.split("\n") if p]


def _blocks(lines: list[str]):
    """Yield (start_line_1based, body_lines, legend_line_or_None)."""
    i = 0
    while i < len(lines):
        if FENCE.match(lines[i]):
            j = i + 1
            while j < len(lines) and not CLOSE.match(lines[j]):
                j += 1
            k = i - 1
            while k >= 0 and not lines[k].strip():
                k -= 1
            yield i + 1, lines[i + 1:j], (lines[k] if k >= 0 else None)
            i = j
        i += 1


def _kind(body: list[str]) -> str:
    for ln in body:
        s = ln.strip()
        if s.startswith("%%") or not s:
            continue
        if s.startswith("sequenceDiagram"):
            return "sequence"
        if s.startswith("gantt"):
            return "gantt"
        return "flowchart"
    return "flowchart"


def exemption(start: int, body: list[str]) -> tuple[int, str] | None:
    """(line, reason) of the exemption marker inside one fence, or None when it carries none."""
    for n, ln in enumerate(body, start=start + 1):
        m = EXEMPT.match(ln)
        if m:
            return n, m.group("why").strip(" \t—–-:")
    return None


def check_block(start: int, body: list[str], legend: str | None) -> list[tuple[int, str, str]]:
    f: list[tuple[int, str, str]] = []
    mark = exemption(start, body)
    if mark is not None:
        line, why = mark
        if len(why) < EXEMPT_MIN:
            return [(line, "EXEMPT-REASON", f"an exemption needs its reason, at least {EXEMPT_MIN} "
                                            "characters, after the keyword")]
        return []
    kind = _kind(body)
    text = "\n".join(body)

    init = body[0] if body and body[0].lstrip().startswith("%%{init") else None
    if init is None:
        f.append((start, "INIT-MISSING", "the fence does not open with an %%{init}%% block"))
    else:
        for key in PIN:
            if key not in init:
                f.append((start, "INIT-PIN", f"init block does not pin {key}"))
        need = KIND_KEYS.get(kind)
        if need and need not in init:
            f.append((start, "INIT-KIND", f"a {kind} diagram cannot carry classDef; its init "
                                          f"block must theme it — {need} is missing"))
    if "handDrawn" in text:
        f.append((start, "HANDDRAWN", 'look:"handDrawn" is not the house style — remove it'))

    if legend is None or legend.lstrip().startswith("#") or not legend.strip():
        f.append((start, "LEGEND", "no line above the fence saying what a node and an edge are"))

    seen: dict[str, str] = {}
    for n, ln in enumerate(body, start=start + 1):
        m = CLASSDEF.match(ln)
        if m:
            name, decl = m.group(1), m.group(2)
            if name not in PALETTE:
                f.append((n, "ROLE-UNKNOWN", f"classDef {name} — not one of {', '.join(PALETTE)}"))
                continue
            fill, stroke, color = PALETTE[name]
            want = f"fill:{fill},stroke:{stroke},stroke-width:{STROKE_WIDTH},color:{color}"
            if decl.strip() != want:
                f.append((n, "ROLE-COLOUR", f"classDef {name} must be exactly `{want}`"))
            if name in seen:
                f.append((n, "ROLE-DUP", f"classDef {name} declared twice in one diagram"))
            seen[name] = decl

        m = SUBGRAPH.match(ln)
        if m:
            sid, title = m.group(1), m.group(2)
            if not (title.startswith("&nbsp;&nbsp;&nbsp;") and title.endswith("&nbsp;&nbsp;&nbsp;")):
                f.append((n, "BAND-PAD", f"subgraph {sid} title needs three &nbsp; each side "
                                         "or the renderer clips its last character"))
            if not any(STYLE.match(s) and STYLE.match(s).group(1) == sid
                       and STYLE.match(s).group(2).strip() == BAND for s in body):
                f.append((n, "BAND-STYLE", f"subgraph {sid} has no `style {sid} {BAND}` — an "
                                           "unstyled cluster renders yellow under the default theme"))
        elif BARE_SUBGRAPH.match(ln):
            f.append((n, "BAND-PAD", f"subgraph {BARE_SUBGRAPH.match(ln).group(1)} has no "
                                     "bracketed title, so it cannot be padded or styled"))

        for tail in HR_LABEL.findall(ln):
            if FONT_TAG.match(tail.lstrip()):
                f.append((n, "LABEL-ZONE", "after <hr/> the detail is plain text — a tag that "
                                           "changes the font (<tt>, <code>, <small>, <span>) is "
                                           "measured with one font and drawn with another by "
                                           "renderers that restyle it, clipped mid-word"))
        if not DIRECTIVE.match(ln) and INLINE_FONT.search(ln):
            f.append((n, "LABEL-SIZE", "a font set inline in a label — Mermaid sizes the box with "
                                       "it and a renderer that drops the attribute draws the text "
                                       "wider than the box, clipped mid-word"))
    return f


def exempt_blocks(lines: list[str]) -> int:
    """How many fences of one page are validly exempt: a reason is given, so they were not checked."""
    return sum(1 for start, body, _legend in _blocks(lines)
               if (m := exemption(start, body)) is not None and len(m[1]) >= EXEMPT_MIN)


def check_page_lines(lines: list[str]) -> tuple[int, list[tuple[int, str, str]]]:
    """(fences found, findings) for one page's lines."""
    blocks = 0
    found: list[tuple[int, str, str]] = []
    for start, body, legend in _blocks(lines):
        blocks += 1
        found += check_block(start, body, legend)
    return blocks, found


#: The files the self-test plants in its throwaway repository: a page with the defects the style sheet
#: names (a fence with no init block, one whose init block pins nothing), an exemption with no
#: reason, and a fence validly exempt that would otherwise fail, which must stay quiet. Never
#: written to the working tree.
SELF_TEST_FILES = {"docs/planted.md": """# Planted

```mermaid
flowchart LR
  A --> B
```

```mermaid
%%{init: {}}%%
flowchart LR
  A --> B
```

```mermaid
flowchart LR
  %% doc-mermaid: exempt
  A --> B
```

```mermaid
flowchart LR
  %% doc-mermaid: exempt — planted: a reason, so this fence is not checked
  A --> B
```
"""}
SELF_TEST_CODES = {"INIT-MISSING", "INIT-PIN", "EXEMPT-REASON"}
#: The planted fence that is validly exempt: it carries no init block, so it would be an INIT-MISSING
#: if the exemption were not honoured. The self-test requires it to produce nothing.
SELF_TEST_QUIET = "docs/planted.md"

def self_test() -> int:
    """Plant SELF_TEST_FILES in a throwaway git repository and run the real entry over it.

    The repository lives in a temporary directory, never the working tree. The run goes through
    discovery (`git ls-files`), reading and checking exactly as a real run does, so a detector
    whose discovery stopped matching goes blind here instead of answering 2 over a real corpus.
    Exit 1 when the real entry answers 1 and names every planted code (the contract), else 3.
    """
    import contextlib
    import io
    import os
    import tempfile

    out, err = io.StringIO(), io.StringIO()
    clean_env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    saved_cwd, saved_env = os.getcwd(), dict(os.environ)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            for name, text in SELF_TEST_FILES.items():
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                (root / name).write_text(text, encoding="utf-8")
            for cmd in (["git", "init", "-q"], ["git", "add", "-A"]):
                subprocess.run(cmd, cwd=root, env=clean_env, check=True, capture_output=True, timeout=30)
            os.chdir(root)
            os.environ.clear()
            os.environ.update(clean_env)
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = main(["doc-mermaid-check.py"])
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"doc-mermaid-check: self-test: could not build its repository: {exc} (blind)", file=sys.stderr)
        return 3
    finally:
        os.chdir(saved_cwd)
        os.environ.clear()
        os.environ.update(saved_env)
    found = {m.group(1) for m in re.finditer(r"(?m)^\S+:\d+  (\S+)  ", out.getvalue())}
    missed = SELF_TEST_CODES - found
    # The validly exempt fence is the last one planted: any finding on a line at or after it means the
    # exemption was not honoured and the detector would flag what it was told to leave alone.
    page = SELF_TEST_FILES[SELF_TEST_QUIET].split("\n")
    quiet_from = max(i for i, ln in enumerate(page, 1) if ln.startswith("```mermaid"))
    leaked = [int(m.group(1)) for m in re.finditer(r"(?m)^\S*planted\.md:(\d+)  ", out.getvalue())
              if int(m.group(1)) >= quiet_from]
    if code != 1 or missed or leaked:
        print(f"doc-mermaid-check: self-test: planted {sorted(SELF_TEST_CODES)}, real entry answered {code}, "
              f"missed {sorted(missed)}"
              + (f", flagged the exempt fence at line(s) {leaked}" if leaked else "")
              + " (blind)", file=sys.stderr)
        sys.stderr.write(err.getvalue())
        return 3
    print(f"doc-mermaid-check: self-test: planted {sorted(SELF_TEST_CODES)}, found all", file=sys.stderr)
    return 1


def main(argv: list[str]) -> int:
    if argv[1:] == ["--self-test"]:
        return self_test()
    # Exit 2 means "nothing inspected"; a usage error is 3 (blind), never 2.
    bad = [a for a in argv[1:] if a.startswith("-")] + [
        a for a in argv[1:] if not a.startswith("-") and not Path(a).exists() and not Path(a).is_symlink()]
    if bad:
        for a in bad:
            reason = "unknown option" if a.startswith("-") else "no such file or directory"
            print(f"doc-mermaid-check: {a}: {reason}", file=sys.stderr)
        return 3
    # The repository is the one the caller stands in, as doc-howto-check and doc-timeless-check
    # read it. Walking up from this FILE scanned whatever repository held the copy: from a shared
    # runner's checkout that was the wrong one, outside any it was exit 2 over a full corpus.
    root = Path.cwd().resolve()
    args = [Path(a) for a in argv[1:]]
    if args:
        files = [p for t in args for p in ([t] if t.is_file() else sorted(t.rglob("*.md")))]
        # No git was asked: a page `rglob` found but `is_file` rejects is a dangling link.
        missing = "page(s) not on disk (dangling link)"
    else:
        for up in (root, *root.parents):
            if (up / ".git").exists():
                # Already a list of pages: never expanded, so an entry missing from disk
                # reaches the loop below and is counted instead of vanishing.
                files = _tracked_markdown(up)
                missing = f"tracked page(s) not on disk ({WHY_ABSENT})"
                break
        else:
            print(f"no git repository at or above {root}", file=sys.stderr)
            return 3

    findings: list[str] = []
    blocks = 0
    exempt = 0
    exempt_in: dict[Path, int] = {}
    read = 0
    absent = 0
    unreadable = 0
    for path in files:
        if not path.is_file():
            # Tracked but not on disk: a sparse checkout hides paths `git ls-files` still
            # lists, and a tracked link into an uninitialised submodule dangles. Counted and
            # reported, never skipped in silence — a green over a corpus half of which was
            # never read is not a green.
            absent += 1
            continue
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").split("\n")
        except OSError:
            unreadable += 1
            continue
        read += 1
        page_blocks, page_findings = check_page_lines(lines)
        blocks += page_blocks
        page_exempt = exempt_blocks(lines)
        if page_exempt:
            exempt += page_exempt
            exempt_in[path] = page_exempt
        findings += [f"{path}:{line}  {code}  {detail}" for line, code, detail in page_findings]

    if not blocks:
        detail = f" ({absent} {missing})" if absent else ""
        if unreadable:
            detail += f" ({unreadable} page(s) unreadable)"
        print(f"scanned {read} files and found NO mermaid fence — the scan is the "
              f"suspect, not the corpus{detail}", file=sys.stderr)
        return 2
    for line in findings:
        print(line)
    # The exemptions are named, never only counted: a page that opted out of the style sheet is a
    # line a reviewer can read. Printed on stderr, beside the totals, so a CI log shows them.
    note = ""
    if exempt:
        where = ", ".join(f"{p} ({n})" for p, n in exempt_in.items())
        print(f"exempt: {exempt} diagram(s) opted out with `%% doc-mermaid: exempt — <reason>`: {where}",
              file=sys.stderr)
        note = f"; {exempt} exempt"
    if blocks == exempt and not findings:
        print(f"every one of the {blocks} fence(s) is exempt — nothing was checked, so nothing "
              "is certified", file=sys.stderr)
        return 2
    unread = f"; {absent} {missing}, not read" if absent else ""
    if unreadable:
        unread += f"; {unreadable} page(s) unreadable, not read"
    print(f"\n{blocks} diagrams in {read} files · {len(findings)} findings{note}{unread}",
          file=sys.stderr)
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
