"""
Ganzzahlen aus fremdem Text lesen (#124) — an EINER Stelle.

`str.isdigit()` ist auch für „²", „①" und ähnliche Zeichen wahr, die keine
Dezimalziffern sind; `int()` lehnt sie ab (ValueError). Dezimalziffern
ANDERER Schriften („٣", „३", Vollbreite „１２") nimmt `int()` dagegen an — und
so wurden sie vorher auch gelesen. Dazu wirft `int()` ab 4301 Stellen
(Pythons Grenze `sys.get_int_max_str_digits()`, Standard 4300).

Wo eine Zahl aus Texterkennung, Katalogdaten, Einstellungen oder einem
fremden HTTP-Kopf kommt, soll nichts davon einen Absturz auslösen: Gelesen
wird genau das, was `int()` vorher auch gelesen hat, solange es nur aus
Dezimalziffern besteht (`str.isdecimal()`) und in den erlaubten Bereich passt;
alles andere ist `None`.
"""

from typing import Optional

# Größter Wert einer PostgreSQL-Spalte vom Typ integer (int4).
INT4_MAX = 2**31 - 1


def ganzzahl_aus_text(text: Optional[str], max_wert: Optional[int] = None) -> Optional[int]:
    """
    `text` als nicht-negative Ganzzahl, wenn er nur aus Dezimalziffern besteht
    (`isdecimal()`: keine Leerzeichen, kein Vorzeichen, kein Unterstrich, kein
    „²"), sonst `None`. Mit `max_wert`: auch `None`, wenn der Wert darüber
    liegt (Grenze eingeschlossen). Wirft nie.
    """
    if not text or not text.isdecimal():
        return None
    try:
        wert = int(text)
    except ValueError:  # über Pythons Stellengrenze
        return None
    if max_wert is not None and wert > max_wert:
        return None
    return wert
