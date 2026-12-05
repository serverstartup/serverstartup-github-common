"""Spanish data of doc-timeless-check.py: the verbs that anchor a date (see doc-timeless-terms-en.py).

A Spanish page cannot say "Enmendado el 2026-11-02" under an English-only list: the date does say
what happened on it, and the detector would reject it only for the language.
"""

# No Spanish list of words that age: there is no published source to transcribe, and the English
# list is Google's style guide, not a guess. Invented terms would fire hundreds of findings on the
# pages already marked; a source-backed list is added here when there is one.
TERMS: tuple[str, ...] = ()

# The Spanish counterparts of the English verbs of doc-timeless-terms-en.py, plus the three a
# decision record needs: a change (enmendado), a request (pedido) and a statement (dijo), each of
# which says what happened on the date. The forms a page uses are written out (participle in the
# genders and numbers it needs, third person of the past): the match is whole words, and a form
# that is also a common noun (`medida`) is left out.
ANCHOR_VERBS: tuple[str, ...] = (
    "enmendado",
    "enmendada",
    "enmendados",
    "enmendadas",
    "enmendó",
    "medido",
    "midió",
    "verificado",
    "verificó",
    "auditado",
    "auditó",
    "transcrito",
    "observado",
    "observados",
    "observadas",
    "observó",
    "comprobado",
    "comprobó",
    "probado",
    "probó",
    "leído",
    "leídas",
    "leídos",
    "leyó",
    "publicado",
    "publicó",
    "etiquetado",
    "etiquetó",
    "limpiado",
    "limpió",
    "decidido",
    "decidió",
    "pedido",
    "pedidas",
    "pidió",
    "dijo",
)
