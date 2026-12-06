# serverstartup-github-common

> [!TIP]
> **TL;DR:** CI checks as reusable GitHub Actions, pinned by commit from the workflows that use
> them. The same scripts run on a developer's machine from a clone placed beside their repository.

## What is here

| Path | What it is |
| :--- | :--- |
| **`actions/<check>/action.yml`** | One [composite action](https://docs.github.com/en/actions/sharing-automations/creating-actions/creating-a-composite-action) per check. Each calls a script in `scripts/` |
| **`scripts/`** | The scripts the actions run. A setup script in the rules repository writes them; they are never edited here |
| **`.github/workflows/ci.yml`** | Runs every action of this commit over this repository, so a version that does not work is never tagged |

> [!WARNING]
> A change made by hand in `scripts/` is lost at the next export, and the export reports it as a
> conflict. A script is changed in the rules repository, with its test, and exported again.

## The checks

**`doc-check`** runs the documentation detectors over the calling repository: the shape of a
layered how-to page, values written into a page that go stale (words such as *currently*, a
version restated by hand, a measurement without its date), and the Mermaid style sheet. Each
detector first proves it still finds a defect planted for it; one that does not is reported as
blind. The action:

- fails when a detector reports a finding, or when one is blind;
- passes with a warning when no detector had anything to inspect: no page carries a detector's
  marker and no Mermaid diagram was checked, because none is present or every one is exempt.
  The day such a page is added, it is checked.

A Mermaid diagram whose colour does not mean what the style sheet's seven roles mean (the layer of
an architecture, the kind of a model) opts out on its own, with a line inside the fence:
`%% doc-mermaid: exempt — <reason>`. The reason is required, the run counts the exempt diagrams and
names their pages, and every other diagram is still checked.

A repository can add a check of its own as `scripts/project-doc-<name>-check.py`. The runner
finds it by name and runs it with the others.

## Use it in a workflow

Pin the action to a commit, with its tag as a comment:

```yaml
- uses: actions/checkout@11d5960a326750d5838078e36cf38b85af677262  # v4.4.0
- uses: serverstartup/serverstartup-github-common/actions/doc-check@<40-hex commit>  # vX.Y.Z
```

The repository is public, so any repository can call its actions.

## Run it locally

Clone this repository beside yours, then run the scripts from your repository's root:

```bash
git clone git@github.com:serverstartup/serverstartup-github-common.git ../serverstartup-github-common
python3 ../serverstartup-github-common/scripts/doc-check.py --repo .
python3 ../serverstartup-github-common/scripts/dev-ci-run.py --list
```

`dev-ci-run.py` runs your repository's CI steps on your machine. A step that calls an action of
this repository is run from the clone, so keep it at the commit your workflow pins
(`git -C ../serverstartup-github-common switch --detach <commit>`) to run what CI runs.

## Cut a version

1. The script changes in the rules repository, with its test, through a pull request there.
2. After it merges, the export writes `scripts/` here.
3. A pull request here carries the export and any change under `actions/`.
4. After that one merges, tag `main` as `vX.Y.Z` and move the pins in the repositories that use
   it.

## Licence

[Apache-2.0](LICENSE).
