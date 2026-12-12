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

import logging
from typing import Optional


log = logging.getLogger(__name__)

# Größter Wert einer PostgreSQL-Spalte vom Typ integer (int4) — EINE Fassung im
# Repo: `schemas/_grenzen.py::PG_INTEGER_MAX` liest sie von hier (#138). Dieses
# Modul importiert bewusst nichts aus `app` — sonst zieht `app.schemas` über
# card → bild_spiegel → fremdbild_abruf einen Zyklus zurück hierher (Blindprüfer).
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


def int4_aus_fremddaten(wert) -> Optional[int]:
    """
    Ganzzahl aus fremden JSON-Daten (TCGdex, TCGplayer) für eine Spalte vom
    Typ integer (#137): der Wert, wenn er eine Ganzzahl von 0 bis `INT4_MAX`
    ist oder ein Text aus ASCII-Ziffern in diesem Bereich; sonst `None`
    (Wahrheitswerte, Kommazahlen, negative Werte, Listen, über int4, Ziffern
    anderer Schriften). Ein Wert über int4 sprengt sonst den Schreibvorgang
    (SQLSTATE 22003) und mit ihm die Transaktion des ganzen Laufs. Ziffern
    anderer Schriften („١٢") nahm PostgreSQL beim Schreiben nie an — als
    Schlüssel gelesen, träfen sie ein anderes Produkt (Gegenprüfer). Wirft nie.
    """
    if isinstance(wert, bool):  # bool ist eine Unterklasse von int
        return None
    if isinstance(wert, int):
        return wert if 0 <= wert <= INT4_MAX else None
    if isinstance(wert, str) and wert.isascii():
        return ganzzahl_aus_text(wert, max_wert=INT4_MAX)
    return None


def einstellung_als_zahl(value, default: int) -> int:
    """
    Zahl aus einer Einstellung (Tabelle `app_settings`, alles Text) — EINE
    Leseroutine für alle Leser desselben Werts (#124 NA2; vorher
    `settings.py::_int_or`, #55). Liest wie `int(str(value).strip())`, also
    auch Vorzeichen und Unterstriche („+25", „1_000"), wie die Einstellungsseite
    sie schon immer anzeigte; unlesbare Werte (Restore eines Alt-Backups,
    manueller DB-Eingriff: „None", „²", über 4300 Stellen) fallen mit Warnung
    auf den Default zurück, statt einen 500 auszulösen.
    """
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        log.warning("Einstellung unlesbar (%r) – nutze Default %s", str(value)[:40], default)
        return default
