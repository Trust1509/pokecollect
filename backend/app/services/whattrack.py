"""
Britische Preise in Pfund von WhatTrack — optional, nur zur Anzeige.

Aus, bis in den Einstellungen ein eigener API-Key steht. Gefragt wird erst, wenn
eine Karte geöffnet wird; dabei gehen Set-Kürzel, Nummer, Sprache und notfalls der
Name dieser einen Karte raus, sonst nichts. Die Antwort bleibt im Speicher des Prozesses: Sie steht
weder in `wert_eur` noch im Preisverlauf noch in einer Statistik.

Grundsatz der Zuordnung: lieber kein Preis als ein falscher. Set, Nummer UND Name
müssen auf genau eine Karte zeigen.

Doku der API: https://whattrack.io/api/
"""

from __future__ import annotations

import logging
import re
import time
import unicodedata
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Optional

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.card import PokemonCard
from app.models.pokemon_set import PokemonSet
from app.services.card_image_service import resolve_set_id
from app.services.catalog_lookup import catalog_row_for
from app.services.zahlen import ganzzahl_aus_text, preis_aus_fremddaten, text_aus_fremddaten

log = logging.getLogger(__name__)

API_BASE = "https://api.whattrack.io/v2"
KEY_EINSTELLUNG = "whattrack_api_key"

_KEY_MUSTER = re.compile(r"[A-Za-z0-9_-]{8,200}")

# App-Sprachkürzel → WhatTrack-Sprache. Deutsche, französische, spanische und
# italienische Karten führt WhatTrack nicht: für sie gibt es keinen Preis statt
# des Preises der englischen Karte.
SPRACHEN: dict[str, str] = {"EN": "en", "JP": "ja", "CN": "zh-Hant"}
_REGION: dict[str, str] = {"EN": "west", "JP": "ja", "CN": "zh-tw"}

# WhatTrack-Ausführung → Anzeigename. Alles andere (z. B. besondere Muster) hat hier
# keine Entsprechung und fällt weg.
AUSFUEHRUNGEN: dict[str, str] = {
    "normal": "Normal",
    "holo": "Holo",
    "reverse_holo": "Reverse Holo",
    "first_edition": "1st Edition",
    "first_edition_holo": "1st Edition",
}
GRUNDLAGEN = ("uk_sales", "estimate")

# Der kostenlose Plan erlaubt 100 Anfragen am Tag, und seine Preise sind einen Tag
# alt — früher noch einmal zu fragen verbraucht nur das Kontingent.
_PREIS_TTL = 12 * 3600.0
_SETS_TTL = 24 * 3600.0
_MAX_EINTRAEGE = 5000
_SEITE = 50
_MAX_PAUSE = 24 * 3600


class WhatTrackFehler(Exception):
    """Fehlgeschlagene Abfrage; `grund` ist unbedenklich für die Antwort an die Seite."""

    def __init__(self, grund: str, warten: int = 0):
        super().__init__(grund)
        self.grund = grund
        self.warten = warten


@dataclass(frozen=True)
class KartenSchluessel:
    """Was für die Zuordnung zählt. Teil des Cache-Schlüssels: Eine bearbeitete Karte
    findet ihren alten Preis nicht wieder."""
    sprache: str
    set_id: str
    set_name: Optional[str]
    set_kuerzel: Optional[str]
    nummer: str
    namen: tuple[str, ...]
    suchname: str


# Cache-Schlüssel enthält den API-Key: Ein neuer Key beginnt mit leerem Cache.
_preise: OrderedDict[tuple[str, KartenSchluessel], tuple[float, dict]] = OrderedDict()
_sets: Optional[tuple[float, list[dict]]] = None
_pause: Optional[tuple[str, float]] = None


def reset_cache() -> None:
    """Nur für Tests: alles Gemerkte leeren."""
    global _sets, _pause
    _preise.clear()
    _sets = None
    _pause = None


# ── Vergleichsformen ─────────────────────────────────────────────────────────

def _klein(wert: Any) -> str:
    zerlegt = unicodedata.normalize("NFD", str(wert or ""))
    return re.sub("[\u0300-\u036f]", "", zerlegt).lower()


def _kuerzel_form(wert: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", _klein(wert))


def _set_name_form(wert: Any) -> str:
    """„HS—Undaunted" und „Undaunted" sind dasselbe Set."""
    return _kuerzel_form(re.sub("^HS\\s*[\u2014\u2013-]\\s*", "", str(wert or "")))


def _nummer_form(wert: Any) -> str:
    """„004/165" und „4", „TG01" und „tg1" sind dieselbe Nummer; „28a" ist nicht 28."""
    nummer = re.sub(r"[\s_.#-]+", "", _klein(wert).split("/")[0])
    nummer = re.sub(r"^0+(?=[0-9])", "", nummer)
    return re.sub(r"([a-z])0+(?=[0-9])", r"\1", nummer)


def _such_nummern(wert: Any) -> list[str]:
    """Die Suche kennt ganze Wörter: 138 für „0138", und „BW04" wie „bw4", weil bei
    Nummern mit Buchstaben beide Schreibweisen vorkommen."""
    gedruckt = str(wert or "").split("/")[0].strip()
    kurz = _nummer_form(gedruckt)
    if ganzzahl_aus_text(gedruckt) is not None:
        return [kurz]
    return list(dict.fromkeys(n for n in (gedruckt, kurz) if n))


def _name_form(wert: Any) -> str:
    """Name in beliebiger Schrift, ohne Groß/klein, Akzente, Satzzeichen und ohne
    angehängte Kartennummer („Mew ex - 151/165")."""
    name = re.sub("[\u2606\u2605]", " Star", str(wert or ""))
    name = re.sub(r"\s-\s[a-z]*[0-9]+(/[a-z]*[0-9]+)?$", "", name, flags=re.IGNORECASE)
    return "".join(z for z in _klein(name) if unicodedata.category(z)[0] in "LMNS")


# ── Zuordnung ────────────────────────────────────────────────────────────────

def schluessel_fuer(db: Session, card: PokemonCard) -> Optional[KartenSchluessel]:
    """Woran WhatTrack die Karte erkennt, oder None, wenn das nicht sicher geht."""
    if card.sprache not in SPRACHEN:
        return None
    # Ein Muster (Pokéball, Masterball …) ist ein eigenes Produkt; der Preis der
    # Grundform wäre für diese Karte falsch.
    if card.muster:
        return None
    # Der Katalog kennt die Karte genauer als die von Hand änderbaren Felder. Er zählt
    # nur, wenn er dieselbe Sprachregion meint.
    row = catalog_row_for(db, card.tcgdex_card_id)
    if row is not None and row.region != _REGION[card.sprache]:
        return None
    if row is not None:
        set_id, nummer = row.set_id, row.local_id
        namen = (row.name_en,) if row.region == "west" else (row.name, row.name_en)
    else:
        set_id, nummer = card.set_id or resolve_set_id(db, card.set_edition), card.karten_nr
        namen = (card.kartenname, card.englischer_name)
    suchname = next((n for n in namen if n), "")
    namen = tuple(dict.fromkeys(n for n in map(_name_form, namen) if n))
    if not set_id or not _nummer_form(nummer) or not namen:
        return None
    pset = db.scalars(select(PokemonSet).where(PokemonSet.set_id == set_id)).first()
    return KartenSchluessel(
        sprache=SPRACHEN[card.sprache],
        set_id=set_id,
        set_name=pset.name_en if pset else None,
        set_kuerzel=pset.code if pset else None,
        nummer=str(nummer),
        namen=namen,
        suchname=suchname,
    )


def finde_set(k: KartenSchluessel, sets: list[dict]) -> Optional[dict]:
    """WhatTracks Set zu dieser Karte — oder None, wenn nicht genau eines passt."""
    kandidaten = [s for s in sets if isinstance(s, dict) and s.get("lang") == k.sprache]
    if k.sprache != "en":
        # Hier ist die TCGdex-Set-ID das aufgedruckte Kürzel. Namen taugen nicht zum
        # Vergleich, WhatTrack schreibt sie englisch. Teile eines Sets teilen sich das
        # Kürzel; dann entscheidet die Kartennummer.
        form = _kuerzel_form(k.set_id)
        treffer = [s for s in kandidaten if form and _kuerzel_form(s.get("code")) == form]
        return {"code": treffer[0]["code"], "name": None} if treffer else None
    for feld, form_von, wert in (
        ("name", _set_name_form, k.set_name),
        ("code", _kuerzel_form, k.set_kuerzel),
    ):
        form = form_von(wert)
        treffer = [s for s in kandidaten if form and form_von(s.get(feld)) == form]
        if treffer:
            return {"code": treffer[0]["code"], "name": treffer[0]["name"]} if len(treffer) == 1 else None
    return None


def finde_karte(k: KartenSchluessel, karten: list[dict]) -> Optional[dict]:
    """Die eine Karte mit dieser Nummer und diesem Namen. `variant` kennzeichnet einen
    Sonderdruck unter derselben Nummer (z. B. mit Stempel) — der ist es nicht."""
    nummer = _nummer_form(k.nummer)
    treffer = [
        c for c in karten
        if not c.get("variant")
        and _nummer_form(c.get("number")) == nummer
        and {_name_form(c.get("name")), _name_form(c.get("name_local"))} & set(k.namen)
    ]
    return treffer[0] if len(treffer) == 1 else None


def preise_ohne_grading(karte: dict) -> list[dict]:
    """Höchstens ein Preis in Pfund je Ausführung, ohne gegradete Karten."""
    gefunden: dict[str, list[dict]] = {}
    for p in karte.get("prices") or []:
        if not isinstance(p, dict) or p.get("grader") or p.get("basis") not in GRUNDLAGEN:
            continue
        ausfuehrung = AUSFUEHRUNGEN.get(str(p.get("finish")))
        pence = preis_aus_fremddaten(p.get("price"), "WhatTrack")
        if ausfuehrung is None or pence is None:
            continue
        gefunden.setdefault(ausfuehrung, []).append(
            {"ausfuehrung": ausfuehrung, "wert_gbp": round(pence / 100, 2), "grundlage": p["basis"]})
    # Zwei „1st Edition" zu einer Karte: Welche es ist, lässt sich hier nicht sagen.
    return [liste[0] for liste in gefunden.values() if len(liste) == 1]


# ── Abfrage ──────────────────────────────────────────────────────────────────

async def _get(api_key: str, pfad: str, params: dict, transport) -> dict:
    try:
        async with httpx.AsyncClient(timeout=10.0, transport=transport) as client:
            resp = await client.get(f"{API_BASE}{pfad}", params=params,
                                    headers={"Authorization": f"Bearer {api_key}"})
    except httpx.HTTPError as exc:
        # Nur der Typ: Der Key steht im Kopf der Anfrage und gehört in kein Log.
        log.info("WhatTrack nicht erreichbar: %s", type(exc).__name__)
        raise WhatTrackFehler("unavailable") from None
    if resp.status_code == 401:
        raise WhatTrackFehler("invalid_key")
    if resp.status_code == 429:
        warten = ganzzahl_aus_text(resp.headers.get("retry-after"))
        raise WhatTrackFehler("limit_reached", min(max(warten or 60, 1), _MAX_PAUSE))
    try:
        daten = resp.json() if resp.status_code == 200 else None
    except ValueError:
        daten = None
    if not isinstance(daten, dict):
        log.info("WhatTrack: unbrauchbare Antwort (Status %s)", resp.status_code)
        raise WhatTrackFehler("unavailable")
    return daten


async def _alle_sets(api_key: str, transport) -> list[dict]:
    global _sets
    if _sets and _sets[0] > time.monotonic():
        return _sets[1]
    sets = (await _get(api_key, "/sets", {"game": "pokemon"}, transport)).get("sets")
    if not isinstance(sets, list) or not sets:
        raise WhatTrackFehler("unavailable")
    _sets = (time.monotonic() + _SETS_TTL, sets)
    return sets


async def _suche(api_key: str, wt_set: dict, nummer: str, k: KartenSchluessel, transport) -> tuple[list[dict], Optional[str]]:
    karten: list[dict] = []
    stand = None
    # Die Suche liest auch Set-Namen: „151" findet das ganze Set „151". Passt das
    # Ergebnis nicht auf eine Seite, grenzt der Kartenname es ein.
    for frage in (nummer, f"{nummer} {k.suchname}"):
        daten = await _get(api_key, "/cards", {
            "q": frage, "set": wt_set["code"], "lang": k.sprache, "game": "pokemon",
            "limit": _SEITE,
        }, transport)
        stand = text_aus_fremddaten(daten.get("as_of"), 40)
        seite = daten.get("cards")
        karten = [c for c in seite if isinstance(c, dict)] if isinstance(seite, list) else []
        if len(karten) < _SEITE:
            break
    return [c for c in karten
            if wt_set["name"] is None or (c.get("set") or {}).get("name") == wt_set["name"]], stand


async def preise_fuer(k: KartenSchluessel, api_key: str, *, transport=None) -> dict:
    """
    Preise zu einer Karte, 12 h gemerkt — auch „kein Treffer". Wirft WhatTrackFehler;
    nach einem erreichten Limit fragt diese Routine erst wieder, wenn die Wartezeit
    um ist. `transport` für Tests.
    """
    global _pause
    if not _KEY_MUSTER.fullmatch(api_key):
        raise WhatTrackFehler("invalid_key")
    jetzt = time.monotonic()
    gemerkt = _preise.get((api_key, k))
    if gemerkt and gemerkt[0] > jetzt:
        return gemerkt[1]
    if _pause and _pause[0] == api_key and _pause[1] > jetzt:
        raise WhatTrackFehler("limit_reached")

    ergebnis: dict = {"stand": None, "preise": []}
    try:
        wt_set = finde_set(k, await _alle_sets(api_key, transport))
        for nummer in _such_nummern(k.nummer) if wt_set else []:
            karten, stand = await _suche(api_key, wt_set, nummer, k, transport)
            karte = finde_karte(k, karten)
            if karte is not None:
                ergebnis = {"stand": stand, "preise": preise_ohne_grading(karte)}
                break
    except WhatTrackFehler as fehler:
        if fehler.grund == "limit_reached":
            _pause = (api_key, time.monotonic() + fehler.warten)
        raise
    _preise[(api_key, k)] = (time.monotonic() + _PREIS_TTL, ergebnis)
    _preise.move_to_end((api_key, k))
    while len(_preise) > _MAX_EINTRAEGE:
        _preise.popitem(last=False)
    return ergebnis
