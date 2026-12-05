"""Spanish data of doc-timeless-check.py: the verbs that anchor a date (see doc-timeless-terms-en.py).

A Spanish page cannot say "Enmendado el 2026-11-02" under an English-only list: the date does say
what happened on it, and the detector would reject it only for the language.
"""

# No Spanish list of words that age: there is no published source to transcribe, and the English
# list is Google's style guide, not a guess. Invented terms would fire hundreds of findings on the
# pages already marked; a source-backed list is added here when there is one.
TERMS: tuple[str, ...] = ()

# The Spanish counterparts of the English verbs of doc-timeless-terms-en.py, plus the two a
# decision record needs: a change (enmendado) and a request (pedido), both of which say what
# happened on the date. Participles in both genders and numbers are written out: the match is
# whole words.
ANCHOR_VERBS: tuple[str, ...] = (
    "enmendado",
    "enmendada",
    "medido",
    "midió",
    "verificado",
    "auditado",
    "transcrito",
    "observado",
    "comprobado",
    "probado",
    "leído",
    "leídas",
    "leídos",
    "publicado",
    "etiquetado",
    "limpiado",
    "decidido",
    "pedido",
    "pidió",
)
