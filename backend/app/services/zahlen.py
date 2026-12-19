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
import unicodedata
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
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


# Größter Betrag einer Preisspalte vom Typ Numeric(10,2) (#156).
PREIS_MAX = Decimal("99999999.99")
_CENT = Decimal("0.01")


def preis_aus_fremddaten(wert, was: str = "", max_wert: Decimal = PREIS_MAX,
                         min_wert: Decimal = _CENT) -> Optional[float]:
    """
    Preis aus fremden JSON-Daten (tcgcsv, TCGdex) für eine Spalte vom Typ
    Numeric(10,2) (#156): der Wert auf zwei Stellen gerundet, wenn er eine
    endliche Zahl von `min_wert` (Standard ein Cent) bis `max_wert` (Standard
    `PREIS_MAX`) ist; sonst `None` (Wahrheitswerte, Text, NaN/Infinity, negative
    Werte, 0 und alles, was auf unter einen Cent rundet — NA2: nie 0 schreiben —,
    Beträge über der Spalte, Listen).
    Ein Wert außerhalb der Spalte sprengt sonst den Schreibvorgang
    (SQLSTATE 22003) und mit ihm die Transaktion des ganzen Sets bzw. Schubs.
    Gerundet wird vor der Grenzprüfung, wie PostgreSQL beim Schreiben
    (99999999.995 wird dort zu 100000000.00 und liefe über). Ein verworfener
    Wert (nicht `None`) wird mit `was` als Hinweis gewarnt. Wirft nie.
    """
    if wert is None:
        return None
    ergebnis: Optional[float] = None
    if isinstance(wert, (int, float)) and not isinstance(wert, bool):
        try:
            d = Decimal(wert) if isinstance(wert, int) else Decimal(repr(wert))
            # NaN: der Größenvergleich unten wirft InvalidOperation (ein
            # ArithmeticError) → None; Infinity liegt über PREIS_MAX.
            if 0 <= d <= max_wert + 1:  # grob vorab: quantize() läuft nie mit Riesenwerten
                q = d.quantize(_CENT, rounding=ROUND_HALF_UP)
                if min_wert <= q <= max_wert:
                    ergebnis = float(q)
        except (ValueError, ArithmeticError):
            ergebnis = None
    if ergebnis is None:
        # repr() eines riesigen int wirft (Stellengrenze) — dann nur die Größe nennen.
        if isinstance(wert, int) and wert.bit_length() > 100:
            roh = f"<int, {wert.bit_length()} Bit>"
        else:
            roh = repr(wert)[:50]
        log.warning("Fremdpreis verworfen (%s): %s", was or "?", roh)
    return ergebnis


def text_aus_fremddaten(wert, max_laenge: int = 500) -> Optional[str]:
    """
    Fremder Text für eine Textspalte (#156 NA1): der Text, wenn er ein `str`
    nach dem Trimmen ohne Steuerzeichen (Kategorie Cc, z. B. NUL) und ohne einzelne
    Ersatzzeichen (Cs) ist und höchstens `max_laenge` Zeichen hat; zurück kommt
    der getrimmte Text, sonst `None`.
    PostgreSQL lehnt NUL in Text ab — der Commit des ganzen Sets/Schubs scheiterte.
    Wirft nie.
    """
    if not isinstance(wert, str):
        return None
    # NA2: erst den äußeren Leerraum abschneiden (\t, \n, \r am Rand sind kein
    # Fund), DANN auf Steuerzeichen im Inneren prüfen.
    wert = wert.strip()
    if len(wert) > max_laenge:
        return None
    if any(unicodedata.category(c) in ("Cc", "Cs") for c in wert):
        return None
    return wert


# Plausibles Fenster für einen fremden Datenstand (#156 NA2): nicht in der
# Zukunft (ein Tag Toleranz für Zeitzonen und Uhrversatz) und nicht vor 2000
# (Pokémon-Preisdaten gibt es nicht vorher — alles davor ist ein Datenfehler).
_ZEIT_MIN = datetime(2000, 1, 1, tzinfo=timezone.utc)
_ZEIT_TOLERANZ = timedelta(days=1)


def zeitstempel_aus_fremddaten(wert, jetzt: Optional[datetime] = None) -> Optional[str]:
    """
    Fremder Datenstand (`updated`) für eine Textspalte (#156 NA2): ein Text bis
    64 Zeichen ohne Steuerzeichen, der als Datum/Zeit lesbar ist und im
    plausiblen Fenster liegt (nicht später als jetzt + 1 Tag, nicht vor 2000);
    sonst `None`. Ein Stand in der Zukunft hielte einen Preis für immer „frisch"
    (`pricing._usd_stand_frisch`). Wirft nie.
    """
    t = text_aus_fremddaten(wert, 64)
    if not t:
        return None
    try:
        dt = datetime.fromisoformat(t.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        jetzt = jetzt or datetime.now(timezone.utc)
        if dt > jetzt + _ZEIT_TOLERANZ or dt < _ZEIT_MIN:
            return None
    except (ValueError, OverflowError):
        return None
    return t


def ist_nullpreis(wert) -> bool:
    """
    Ein Fremdwert, der „kein Preis" meint (#156 NA2): eine endliche Zahl, die auf
    0,00 rundet (0, -0.0, 0.004, 5e-324). Kein Fehler der Quelle, sondern ein
    fehlender Preis — er löscht nichts und friert den Stand nicht ein.
    """
    if isinstance(wert, bool) or not isinstance(wert, (int, float)):
        return False
    try:
        return 0 <= Decimal(repr(wert) if isinstance(wert, float) else wert) < Decimal("0.005")
    except (ValueError, ArithmeticError):
        return False
