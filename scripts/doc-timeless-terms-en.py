"""English data of doc-timeless-check.py: the words that age and the verbs that anchor a date.

Language data lives apart from the detector, one file per language: `doc-timeless-check.py`
loads every `doc-timeless-terms-<code>.py` beside it and uses the union. A language is added by
adding a file with the two constants below, each with the source it came from; the detector does
not change. This file is data, not a detector: the runner finds detectors by `doc-*-check.py`.
"""

# Google developer documentation style guide, "Timeless documentation", transcribed from
# that page. Each entry is one term; the multi-word ones are written as they are read.
TERMS: tuple[str, ...] = (
    "as of this writing",
    "currently",
    "does not yet",
    "eventually",
    "existing",
    "in the future",
    "future",
    "latest",
    "newer",
    "new",
    "now",
    "older",
    "old",
    "presently",
    "at present",
    "soon",
)

# A date earns its place by saying what happened on it. These are the verbs that do that.
ANCHOR_VERBS: tuple[str, ...] = (
    "measured",
    "verified",
    "audited",
    "transcribed",
    "observed",
    "checked",
    "tested",
    "read",
    "released",
    "tagged",
    "cleaned",
)
