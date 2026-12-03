"""
Ganzzahlen aus fremdem Text lesen (#124) — an EINER Stelle.

`str.isdigit()` ist auch für „²", „①" und Ziffern anderer Schriften wahr;
`int()` lehnt manche davon ab (ValueError) und nimmt andere an („٣" → 3).
Dazu wirft `int()` ab 4301 Stellen (Pythons Grenze
`sys.get_int_max_str_digits()`, Standard 4300). Wo eine Zahl aus Texterkennung,
Katalogdaten, Einstellungen oder einem fremden HTTP-Kopf kommt, soll keins
davon einen Absturz auslösen: Gelesen wird nur, was aus ASCII-Ziffern besteht
und in den erlaubten Bereich passt, alles andere ist `None`.
"""

from typing import Optional

# Größter Wert einer PostgreSQL-Spalte vom Typ integer (int4).
INT4_MAX = 2**31 - 1

_ASCII_ZIFFERN = frozenset("0123456789")


def ascii_ganzzahl(text: Optional[str], max_wert: Optional[int] = None) -> Optional[int]:
    """
    `text` als nicht-negative Ganzzahl, wenn er nur aus ASCII-Ziffern besteht
    (keine Leerzeichen, kein Vorzeichen, kein Unterstrich), sonst `None`.
    Mit `max_wert`: auch `None`, wenn der Wert darüber liegt (Grenze
    eingeschlossen). Wirft nie.
    """
    if not text or not _ASCII_ZIFFERN.issuperset(text):
        return None
    try:
        wert = int(text)
    except ValueError:  # über Pythons Stellengrenze
        return None
    if max_wert is not None and wert > max_wert:
        return None
    return wert
