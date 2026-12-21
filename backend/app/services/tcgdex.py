"""
TCGdex API-Integration – zentrale Datenquelle für Kartendaten, Bilder und Preise.

TCGdex ist eine kostenlose, offene REST-API ohne API-Key.
Doku: https://tcgdex.dev   Basis: https://api.tcgdex.net/v2/{lang}

Ersetzt die alte pokemon.com-URL-Logik vollständig:
  - Bild-URL kommt direkt aus dem `image`-Feld (+ /{quality}.{format})
  - Set-IDs (z.B. "sv04.5") sind sprachunabhängig und stabil
  - localId = aufgedruckte Kartennummer → kein Nummern-Probing nötig
  - Preise (Cardmarket EUR) kommen im Card-Objekt gratis mit

Eigenimplementierung (MIT). Kein Code aus Drittprojekten übernommen.
"""

from __future__ import annotations

import logging
import unicodedata
from typing import Any, Optional
from urllib.parse import quote, urlparse

import httpx
from pydantic import BaseModel, Field, field_validator, model_validator

from app.services.zahlen import int4_aus_fremddaten, text_aus_fremddaten

log = logging.getLogger(__name__)

API_BASE = "https://api.tcgdex.net/v2"

# Hosts, von denen wir Bilder akzeptieren / als <img src> ausliefern.
# Schützt davor, dass über manipulierte API-/OCR-Daten eine fremde URL
# eingeschleust wird. Immer https.
# tcgplayer-cdn: JP-Bild-Fallback für neue Sets, die TCGdex fehlen (Epic #41).
ALLOWED_IMAGE_HOSTS = {"assets.tcgdex.net", "tcgplayer-cdn.tcgplayer.com"}

# Serien, die NICHT übernommen werden. 'tcgp' = „Pokémon TCG Pocket": ein reines
# Handy-Spiel, dessen Karten nicht physisch existieren. PokéCollect verfolgt echte
# Karten – Pocket-Sets (~15 Sets, tausende Karten) würden sonst Katalog und
# Set-Filter zumüllen und die DB aufblähen.
EXCLUDED_SERIES = {"tcgp"}

# App-Sprachkürzel (DB-Feld `sprache`) → TCGdex-Sprachpfad.
# CN = Chinesisch (traditionell) → zh-tw, JP → ja.
LANG_MAP: dict[str, str] = {
    "DE": "de",
    "EN": "en",
    "FR": "fr",
    "ES": "es",
    "IT": "it",
    "JP": "ja",
    "CN": "zh-tw",
}

# Reihenfolge der Sprach-Fallbacks bei der Auflösung (EN ist am vollständigsten).
FALLBACK_LANGS = ["en", "de"]

DEFAULT_TIMEOUT = 10.0


# ── Pydantic-Modelle (nur relevante Felder, extra=ignore) ────────────────────

class CardMarketPricing(BaseModel):
    # #156 NA1: ALLE Felder roh (Any), nicht pydantic-lax als float — sonst nähme
    # das Modell `true` als 1.0 und "2.5" als Zahl an, und ein Wert wie "abc"
    # ließe die ganze Karte scheitern. Geprüft wird erst beim Lesen
    # (catalog.catalog_prices, pricing.pick_cardmarket_price) über
    # zahlen.preis_aus_fremddaten; `updated` über zeitstempel_aus_fremddaten.
    model_config = {"extra": "ignore", "populate_by_name": True}

    unit: Any = None
    updated: Any = None
    avg: Any = None
    low: Any = None
    trend: Any = None
    avg1: Any = None
    avg7: Any = None
    avg30: Any = None
    avg_holo: Any = Field(default=None, alias="avg-holo")
    low_holo: Any = Field(default=None, alias="low-holo")
    trend_holo: Any = Field(default=None, alias="trend-holo")
    avg1_holo: Any = Field(default=None, alias="avg1-holo")
    avg7_holo: Any = Field(default=None, alias="avg7-holo")
    avg30_holo: Any = Field(default=None, alias="avg30-holo")


class Pricing(BaseModel):
    model_config = {"extra": "ignore"}
    cardmarket: Optional[CardMarketPricing] = None
    # #163: „fehlt" (null/kein Schlüssel) und „kaputt" (da, aber kein Objekt: Text, Zahl,
    # Liste) sind zwei Befunde — das Feld `cardmarket` allein sagt es nicht, beides ist None.
    cardmarket_kaputt: bool = False

    @model_validator(mode="before")
    @classmethod
    def _cardmarket_kaputt_merken(cls, data):
        if isinstance(data, dict):
            roh = data.get("cardmarket")
            if roh is not None and not isinstance(roh, (dict, CardMarketPricing)):
                return {**data, "cardmarket_kaputt": True}
            return {k: v for k, v in data.items() if k != "cardmarket_kaputt"}
        return data
    # tcgplayer ist nach Variante verschachtelt ({unit, updated, normal:{marketPrice…},
    # reverse-holofoil:{…}}) und für viele JP-Karten leer — als Rohdict führen und
    # in catalog.catalog_prices robust auslesen (Epic #41, Preis-Anzeige im Katalog).
    tcgplayer: Optional[dict] = None

    @field_validator("cardmarket", mode="before")
    @classmethod
    def _cardmarket_objekt_oder_none(cls, v):
        return v if isinstance(v, (dict, CardMarketPricing)) else None

    @field_validator("tcgplayer", mode="before")
    @classmethod
    def _tcgplayer_objekt_oder_none(cls, v):
        return v if isinstance(v, dict) else None


class Variants(BaseModel):
    model_config = {"extra": "ignore"}
    normal: bool = False
    reverse: bool = False
    holo: bool = False
    firstEdition: bool = False
    # #163: ein Flag, das da, aber kein echter Wahrheitswert ist ("true", 1, 0, Liste), ist
    # KAPUTT, nicht „False": pydantic-lax nähme "true"/1/0 als Wahrheitswert an. Das Flag
    # zählt dann als False im Modell, `kaputt_flags` hält fest, WELCHE Flags kaputt sind.
    # Ein kaputtes Flag betrifft nur seine eigene Information: Aufrufer lesen die Flags
    # über `TcgdexCard.variants_werte` (nur die heilen) und schreiben kein „False" über
    # einen guten alten Wert; der Preislauf fragt nur das Flag, das seine Wahl steuert.
    kaputt_flags: list[str] = []

    @property
    def kaputt(self) -> bool:
        return bool(self.kaputt_flags)

    @model_validator(mode="before")
    @classmethod
    def _flags_streng(cls, data):
        if not isinstance(data, dict):
            return data
        neu = {k: v for k, v in data.items() if k not in ("kaputt", "kaputt_flags")}   # nie von außen
        kaputt = []
        for flag in ("normal", "reverse", "holo", "firstEdition"):
            if flag in neu and neu[flag] is None:
                del neu[flag]            # null = fehlt → Standardwert False
            elif flag in neu and not isinstance(neu[flag], bool):
                neu[flag] = False
                kaputt.append(flag)
        neu["kaputt_flags"] = kaputt
        return neu


class CardCount(BaseModel):
    model_config = {"extra": "ignore"}
    official: Optional[int] = None
    total: Optional[int] = None

    @field_validator("official", "total", mode="before")
    @classmethod
    def _int4_oder_none(cls, v):
        # #156: pydantic-lax nähme `true` und `12.0` als Ganzzahl an, und ein
        # Wert, der gar keine Zahl ist, ließe die ganze Karte scheitern. Die
        # strenge Fremddaten-Prüfung (#137) entscheidet: sonst None — auch Text mit
        # Leerzeichen („ 12 ", ganzzahl_aus_text liest nur reine Ziffern), Kommazahlen
        # und Wahrheitswerte; Text aus ASCII-Ziffern („117") wird weiter gelesen.
        return int4_aus_fremddaten(v)


class SetRef(BaseModel):
    model_config = {"extra": "ignore"}
    id: Optional[str] = None
    name: Optional[str] = None
    logo: Optional[str] = None
    symbol: Optional[str] = None
    cardCount: Optional[CardCount] = None


class TcgdexCard(BaseModel):
    """Voll-Kartendaten von /cards/{id} bzw. /sets/{setId}/{localId}."""
    model_config = {"extra": "ignore"}

    id: str
    localId: Optional[str] = None
    name: Optional[str] = None
    image: Optional[str] = None         # Basis-URL OHNE Qualität/Endung
    category: Optional[str] = None
    rarity: Optional[str] = None
    illustrator: Optional[str] = None
    # roh (#163): `dex_id` prüft (#156: nicht lax als int lesen), `dex_id_fehlt` trennt
    # „fehlt" von „kaputt" — ein Validator, der Nicht-Listen zu None machte, ließ beides
    # gleich aussehen, und der gute alte Wert wurde geleert.
    dexId: Any = None
    set: Optional[SetRef] = None
    variants: Optional[Variants] = None
    pricing: Optional[Pricing] = None

    def variants_werte(self) -> dict[str, bool]:
        """Die HEILEN Variantenflags, benannt wie die Spaltenendungen (`normal`, `reverse`,
        `holo`, `firstedition`) (#163). Ein kaputtes Flag fehlt hier — es betrifft nur
        seine eigene Information; ohne `variants` ist das Ergebnis leer."""
        v = self.variants
        if v is None:
            return {}
        werte = {"normal": v.normal, "reverse": v.reverse, "holo": v.holo, "firstedition": v.firstEdition}
        kaputt = {"firstEdition": "firstedition"}
        return {k: w for k, w in werte.items()
                if not any(kaputt.get(f, f) == k for f in v.kaputt_flags)}

    @property
    def dex_id(self) -> Optional[int]:
        # #137: füllt Integer-Spalten (Katalog, Karte) — außerhalb von
        # 0..INT4_MAX → None statt eines gesprengten Schreibvorgangs.
        if isinstance(self.dexId, list) and self.dexId:
            return int4_aus_fremddaten(self.dexId[0])
        return None

    @property
    def dex_id_fehlt(self) -> bool:
        """
        Die Quelle nennt KEINE Pokédex-Nummer (#163): `dexId` fehlt, ist null oder eine
        leere Liste. Alles andere ohne brauchbare Zahl (Zahl, Text, Objekt, `false`,
        `[true]` …) ist KAPUTT, nicht „fehlt" — es leert keinen guten alten Wert.
        """
        return self.dexId is None or (isinstance(self.dexId, list) and not self.dexId)


class TcgdexSetBrief(BaseModel):
    """Set aus der Liste /sets (ohne serie/symbol)."""
    model_config = {"extra": "ignore"}

    id: str
    name: Optional[str] = None
    logo: Optional[str] = None
    symbol: Optional[str] = None
    cardCount: Optional[CardCount] = None


# ── Bild-URL-Helfer ──────────────────────────────────────────────────────────

def serie_pruefen(detail) -> tuple[Optional[str], bool]:
    """
    `serie.id` eines Set-Details (#156 NA3): (id, kaputt). Fehlt die Serie ganz (null,
    kein Schlüssel oder ein Objekt ohne `id`), ist es (None, False). Ist sie da, aber
    kein Objekt (#163: `"serie": "tcgp"`) oder ihre Id keine brauchbare Zeichenkette
    (Liste, Objekt, Steuerzeichen), ist es (None, True) — das Set lässt sich dann nicht
    sicher als „Pocket" (digital) ausschließen und wird übersprungen (fail-closed),
    seine bestehenden Zeilen bleiben unberührt. Vorher wurde die rohe Id als Schlüssel
    (`in EXCLUDED_SERIES`) benutzt: unhashbar → TypeError kippte den ganzen Sync.
    """
    serie = detail.get("serie") if isinstance(detail, dict) else None
    if serie is None:
        return None, False
    if not isinstance(serie, dict):
        return None, True   # #163: „serie": "tcgp" (Text statt Objekt) ist kaputt, nicht „fehlt"
    if serie.get("id") is None:
        return None, False
    sid = text_aus_fremddaten(serie.get("id"), 100)
    return (sid, False) if sid else (None, True)


def serie_ausgeschlossen(detail) -> bool:
    """True, wenn das Set zu einer ausgeschlossenen Serie gehört ODER seine Serie kaputt ist."""
    sid, kaputt = serie_pruefen(detail)
    return kaputt or sid in EXCLUDED_SERIES


def is_allowed_image_url(url: Optional[str]) -> bool:
    """True nur für https-URLs auf einem erlaubten Bild-Host."""
    if not url or not isinstance(url, str):
        return False
    if any(unicodedata.category(c) in ("Cc", "Cs") for c in url):
        return False  # #156 NA1: Steuerzeichen (NUL …) sprengen den Schreibvorgang
    try:
        p = urlparse(url)
    except Exception:
        return False
    return p.scheme == "https" and p.hostname in ALLOWED_IMAGE_HOSTS


def image_url(base: Optional[str], quality: str = "high", fmt: str = "webp") -> Optional[str]:
    """
    Baut die vollständige Bild-URL aus dem `image`-Basisfeld.
    {base}/{quality}.{format}  →  …/swsh3/136/high.webp
    Gibt None zurück, wenn keine Basis vorhanden oder Host nicht erlaubt ist.
    """
    if not base:
        return None
    base = base.rstrip("/")
    if not is_allowed_image_url(base):
        log.warning("TCGdex-Bild-Host nicht erlaubt, ignoriert: %s", base)
        return None
    return f"{base}/{quality}.{fmt}"


def normalize_lang(sprache: Optional[str]) -> str:
    """App-Sprachkürzel → TCGdex-Sprachpfad. Default 'en'."""
    if not sprache:
        return "en"
    return LANG_MAP.get(sprache.upper(), "en")


# ── HTTP-Aufrufe ─────────────────────────────────────────────────────────────

async def _get_json(client: httpx.AsyncClient, path: str, params: Optional[dict] = None) -> Optional[Any]:
    try:
        resp = await client.get(path, params=params)
    except httpx.HTTPError as exc:
        log.warning("TCGdex-Request fehlgeschlagen (%s): %s", path, exc)
        return None
    if resp.status_code == 404:
        return None
    if resp.status_code != 200:
        log.warning("TCGdex unerwarteter Status %s für %s", resp.status_code, path)
        return None
    try:
        return resp.json()
    except ValueError:
        log.warning("TCGdex lieferte kein JSON für %s", path)
        return None


def _pfad(*teile: Any) -> Optional[str]:
    """#131: Pfad aus Kennungen — jedes Segment einzeln prozentkodiert, auch
    "/" (safe=""). TCGdex antwortet auf rohes "+" und "%" mit 404 (gemessen:
    /sets/SM5+ → 404, /sets/SM5%2B → 200; /cards/exu-%3F → 404,
    /cards/exu-%253F → 200). Gewöhnliche Kennungen ('swsh3-136', 'sv04.5')
    bleiben byte-gleich. Kennungen kommen roh aus TCGdex-Antworten, der
    eigenen DB oder (localId) aus einer Scan-Nummer — nie vorkodiert, also
    keine Doppelkodierung.
    None (nichts senden, Aufrufer meldet „nicht gefunden“) für ein Segment,
    das kein str, leer, "." oder ".." ist: quote() lässt Punkte stehen, und
    httpx löst Punkt-Segmente auf — "/cards/.." ginge als "/v2/en" hinaus,
    "/sets/sv01/." als das Set statt einer Karte (Panel #131)."""
    for t in teile:
        if not isinstance(t, str) or t in ("", ".", ".."):
            log.warning("TCGdex-Kennung unbrauchbar, kein Request: %r", t)
            return None
    return "".join("/" + quote(t, safe="") for t in teile)


def _client(lang: str) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        base_url=f"{API_BASE}/{lang}",
        timeout=DEFAULT_TIMEOUT,
        follow_redirects=True,
        headers={"User-Agent": "PokeCollect/0.7 (+self-hosted)"},
    )


async def get_card(card_id: str, lang: str = "en") -> Optional[TcgdexCard]:
    """Vollständige Kartendaten über die TCGdex-Karten-ID (z.B. 'swsh3-136')."""
    pfad = _pfad("cards", card_id)
    if pfad is None:
        return None
    async with _client(lang) as client:
        data = await _get_json(client, pfad)
    if not isinstance(data, dict):
        return None
    return TcgdexCard.model_validate(data)


async def get_card_by_set(set_id: str, local_id: str, lang: str = "en") -> Optional[TcgdexCard]:
    """Karte über Set-ID + aufgedruckte Nummer (z.B. 'sv04.5', '7')."""
    pfad = _pfad("sets", set_id, local_id)
    if pfad is None:
        return None
    async with _client(lang) as client:
        data = await _get_json(client, pfad)
    if not isinstance(data, dict):
        return None
    try:
        return TcgdexCard.model_validate(data)
    except Exception as exc:  # noqa: BLE001 — #156 NA2 (R1): ein falsch typisiertes Feld
        # macht diese Karte unbrauchbar (None = nicht auffindbar), nicht den Preislauf
        # der Nachbarn: `pricing.refresh_prices_for_cards` rollte sonst ALLES zurück.
        log.warning("TCGdex-Karte %s/%s (%s) unbrauchbar: %.200r", set_id, local_id, lang, exc)
        return None


async def fetch_card_by_set_multilang(
    set_id: str, local_id: str, primary_lang: str = "en"
) -> Optional[TcgdexCard]:
    """
    Wie get_card_by_set, probiert aber zuerst die gewünschte Sprache und dann
    die Fallback-Sprachen (Bild/Preise sind dort i.d.R. vollständiger).
    """
    langs = [primary_lang] + [l for l in FALLBACK_LANGS if l != primary_lang]
    for lang in langs:
        card = await get_card_by_set(set_id, local_id, lang)
        if card:
            return card
    return None


async def get_sets(lang: str = "en") -> list[TcgdexSetBrief]:
    """Alle Sets einer Sprache (Liste)."""
    async with _client(lang) as client:
        data = await _get_json(client, "/sets")
    if not isinstance(data, list):
        return []
    out: list[TcgdexSetBrief] = []
    for item in data:
        try:
            out.append(TcgdexSetBrief.model_validate(item))
        except Exception:
            continue
    return out


async def get_set(set_id: str, lang: str = "en") -> Optional[dict]:
    """Rohes Set-Detail-JSON (inkl. cards, serie, symbol, abbreviation)."""
    pfad = _pfad("sets", set_id)
    if pfad is None:
        return None
    async with _client(lang) as client:
        return await _get_json(client, pfad)


async def search_cards(params: dict, lang: str = "en") -> list[dict]:
    """Kartensuche, z.B. {'name': 'Glurak'}. Liefert die rohe Trefferliste."""
    async with _client(lang) as client:
        data = await _get_json(client, "/cards", params=params)
    return data if isinstance(data, list) else []


# ── Hochsprachige Auflösung ──────────────────────────────────────────────────

def local_id_from_card_nr(karten_nr: Optional[str]) -> Optional[str]:
    """
    '007/091' → '7', '195/091' → '195', 'TG01/TG30' → 'TG01'.
    localId entspricht der aufgedruckten Nummer (führende Nullen entfernt,
    sofern rein numerisch).
    """
    if not karten_nr:
        return None
    part = karten_nr.split("/")[0].strip()
    if not part:
        return None
    if part.isdigit():
        return part.lstrip("0") or "0"
    return part  # alphanumerisch (TG-, GG-Präfixe) unverändert lassen
