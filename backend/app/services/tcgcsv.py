"""
TCGCSV-Client (Epic #41): kostenloser TCGplayer-Spiegel (tcgcsv.com, kein Key).

Nur lesend. Wird v. a. genutzt, um japanische Kartenbilder zu ergänzen, die
TCGdex (noch) fehlen — TCGplayer führt „Pokemon Japan" als eigene Kategorie (85)
mit CDN-Bildern auch für brandneue Sets. Etikette: ~250 ms zwischen Requests
(tcgcsv-FAQ). Kein Gesamt-Archiv → wir iterieren Gruppen/Produkte inkrementell.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import unicodedata
from typing import Optional
from urllib.parse import urlparse

import httpx

from app.services.zahlen import ganzzahl_aus_text

log = logging.getLogger(__name__)

BASE = "https://tcgcsv.com/tcgplayer"
CATEGORY_POKEMON = 3        # englische Karten + Sealed
CATEGORY_POKEMON_JP = 85    # japanische Karten + Sealed

# TCGplayer-Bild-CDN (in die Allowlist von tcgdex.is_allowed_image_url aufnehmen).
IMAGE_HOST = "tcgplayer-cdn.tcgplayer.com"

_TIMEOUT = httpx.Timeout(30.0)
_ETIQUETTE_SECONDS = 0.25   # tcgcsv-FAQ: ~250 ms zwischen Requests
# tcgcsv/CloudFront weist den py-httpx-Default-UA mit 401 ab → eigenen, höflichen
# User-Agent setzen (identifiziert die App, jeder echte UA wird akzeptiert).
_HEADERS = {"User-Agent": "PokeCollect/1.0 (self-hosted collection app)"}


def _ganzzahl_oder_nan(text: str):
    """
    `parse_int` für `json.loads` (#156 NA1): `int()` wirft ab 4301 Stellen und
    ließ die ganze Antwort (alle Preise eines Sets) scheitern. Eine überlange
    Ganzzahl wird zu NaN: nie gleich einer anderen Kennung (NaN != NaN, also
    trifft sie auch keinen Preissatz), und von der Preis- und der int4-Prüfung
    verworfen.
    """
    try:
        return int(text)
    except ValueError:
        return float("nan")


async def _get_json(path: str, *, sleep=asyncio.sleep) -> Optional[object]:
    """Ein GET auf tcgcsv (mit Etikette-Pause davor). None bei Fehler/kein JSON."""
    await sleep(_ETIQUETTE_SECONDS)
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT, headers=_HEADERS) as client:
            resp = await client.get(f"{BASE}/{path}")
        if resp.status_code != 200:
            log.warning("tcgcsv %s → Status %s", path, resp.status_code)
            return None
        return json.loads(resp.content, parse_int=_ganzzahl_oder_nan)
    except (httpx.HTTPError, ValueError) as exc:
        log.warning("tcgcsv %s fehlgeschlagen: %s", path, exc)
        return None


def _results(data: object) -> list[dict]:
    """tcgcsv liefert {success, results:[…]} — die Ergebnisliste rausziehen."""
    if isinstance(data, dict):
        r = data.get("results")
        return [x for x in r if isinstance(x, dict)] if isinstance(r, list) else []
    return [x for x in data if isinstance(x, dict)] if isinstance(data, list) else []


async def get_groups(category: int, *, sleep=asyncio.sleep) -> list[dict]:
    """Alle Gruppen (≈ Sets) einer Kategorie: {groupId, name, …}."""
    return _results(await _get_json(f"{category}/groups", sleep=sleep))


async def get_products(category: int, group_id: int, *, sleep=asyncio.sleep) -> list[dict]:
    """Produkte einer Gruppe: Karten UND Sealed. {productId, name, imageUrl, extendedData}."""
    return _results(await _get_json(f"{category}/{group_id}/products", sleep=sleep))


# ── Helfer fürs Matching (Set-Code + Nummer) ─────────────────────────────────

def set_code_from_group(name: Optional[str]) -> Optional[str]:
    """
    TCGplayer-Gruppenname → aufgedruckter Set-Code. Für JP-Sets steht er vorn,
    z. B. „M3: Nihil Zero" → „M3", „m1S: Mega Symphonia" → „M1S". Ohne Doppelpunkt
    None (dann kein sicheres Set-Match).
    """
    if not isinstance(name, str) or ":" not in name:
        return None
    code = name.split(":", 1)[0].strip().upper()
    return code or None


def _ext(product: dict, field: str) -> Optional[str]:
    """Wert aus TCGplayers extendedData-Liste [{name,value},…] lesen."""
    ed = product.get("extendedData")
    for e in (ed if isinstance(ed, list) else []):   # #156 NA3: bool/Zahl iterieren nicht
        if isinstance(e, dict) and e.get("name") == field:
            v = e.get("value")
            return str(v).strip() if v is not None else None
    return None


def product_brauchbar(product: dict) -> bool:
    """
    Ein Produkt, dessen Felder ihren Typ haben (#156 NA3): `name` fehlt oder ist Text,
    `extendedData` fehlt oder ist eine Liste. Sonst ist das Produkt kaputt und fällt
    weg — es darf weder das Set kippen noch (ohne extendedData) als Sealed durchgehen.
    """
    return (product.get("name") is None or isinstance(product.get("name"), str)) and (
        product.get("extendedData") is None or isinstance(product.get("extendedData"), list))


def product_number(product: dict) -> Optional[str]:
    """
    Normierte Sammelnummer eines Produkts für den Abgleich: der Zähler ohne
    führende Nullen, z. B. „009/080" → „9". None, wenn keine numerische Nummer
    (Sealed-Produkte haben keine).
    """
    raw = _ext(product, "Number")
    if not raw:
        return None
    head = raw.split("/", 1)[0].strip()
    m = re.match(r"^0*(\d+)$", head)
    return m.group(1) if m else None


def product_denominator(product: dict) -> Optional[int]:
    """
    Nenner der aufgedruckten Nummer („009/080" → 80) = offizielle Set-Größe.
    Dient der Set-Plausibilitätsprüfung beim PTCGO-Code-Match (#64): Produkte
    eines FALSCHEN Sets tragen (fast immer) einen anderen Nenner. None ohne
    numerischen Nenner (Promos, Sealed).
    """
    raw = _ext(product, "Number")
    if not raw or "/" not in raw:
        return None
    tail = raw.split("/", 1)[1].strip()
    m = re.match(r"^0*(\d+)$", tail)
    # #137: über Pythons Stellengrenze → None statt ValueError (das kippte den
    # Preis-Abgleich des ganzen Sets).
    return ganzzahl_aus_text(m.group(1)) if m else None


def product_pattern(product: dict) -> Optional[str]:
    """
    Muster-Produkt erkennen (#63): TCGplayer führt Pokéball-/Masterball-
    Varianten als EIGENE Produkte mit Suffix im Namen — z. B.
    „Gothitelle (Poke Ball Pattern)". Tolerant gegen Schreibvarianten
    (é, mit/ohne Leerzeichen — Panel-Fund). Rückgabe "pokeball"/"masterball"/None.
    """
    name = product.get("name")
    n = (name if isinstance(name, str) else "").lower().replace("é", "e").replace(" ", "")
    if "masterballpattern" in n:
        return "masterball"
    if "pokeballpattern" in n:
        return "pokeball"
    return None


def usd_for_subtype(prices: list[dict], product_id: int, subtype: str) -> Optional[float]:
    """Marktpreis ($) eines Produkts für GENAU einen Subtyp (z. B. 'Holofoil',
    'Reverse Holofoil'); None ohne passenden Satz (#63)."""
    if product_id is None:
        return None
    for p in prices:
        if (p.get("productId") == product_id and p.get("subTypeName") == subtype
                and p.get("marketPrice") is not None):
            return p.get("marketPrice")
    return None


def clean_card_name(name: Optional[str]) -> Optional[str]:
    """
    TCGplayer-Produktname → Kartenname: hängt oft „ - 032/063" (+ ggf.
    Klammerzusatz) an — fürs Namensfeld abschneiden (v1.7.3). Nie leeren:
    unerwartete Formen bleiben unverändert.
    """
    if not isinstance(name, str) or not name.strip():
        return None
    cleaned = re.sub(r"\s*-\s*[0-9A-Za-z]+/[0-9A-Za-z]+.*$", "", name).strip()
    return cleaned or name.strip()


def hires_image_url(product: dict) -> Optional[str]:
    """
    Hochauflösende Bild-URL eines Produkts (`_200w` → `_in_1000x1000`). Nur wenn
    die URL auf das erwartete TCGplayer-CDN zeigt (Absicherung).
    """
    url = product.get("imageUrl")
    if not isinstance(url, str):
        return None
    # EXAKTE Host-Prüfung (kein Substring!) — sonst würde
    # https://tcgplayer-cdn.tcgplayer.com.evil.example/… akzeptiert.
    try:
        parsed = urlparse(url)
    except ValueError:
        return None
    if parsed.scheme != "https" or parsed.hostname != IMAGE_HOST:
        return None
    if any(unicodedata.category(c) in ("Cc", "Cs") for c in url):
        return None  # #156 NA1
    return url.replace("_200w", "_in_1000x1000")


def is_card_product(product: dict) -> bool:
    """Kartenprodukt (hat eine Sammelnummer) vs. Sealed (keine)."""
    return product_number(product) is not None


def is_sealed_product(product: dict) -> bool:
    """
    Sealed = das Number-Feld FEHLT ganz (#46, Panel-Fund): eine Karte mit
    nicht-numerischer Nummer („TG01/TG30", „SVP001") liefert product_number
    None, ist aber KEIN Sealed-Produkt — nur das rohe extendedData zählt.
    """
    return _ext(product, "Number") is None


async def get_prices(category: int, group_id: int, *, sleep=asyncio.sleep) -> list[dict]:
    """Preis-Sätze einer Gruppe: {productId, subTypeName, marketPrice, lowPrice, …}.
    Ein Produkt kann mehrere Sätze haben (Normal / 1st Edition / Holofoil …)."""
    return _results(await _get_json(f"{category}/{group_id}/prices", sleep=sleep))


def market_usd_for(prices: list[dict], product_id: int) -> Optional[float]:
    """Repräsentativer TCGplayer-Marktpreis ($) eines Produkts aus den Preissätzen
    seiner Gruppe: bevorzugt „Normal", dann „Unlimited" (alte WotC-Sets führen
    Unlimited/1st-Edition getrennt — Unlimited ist die Normalform), sonst der
    erste Satz mit marketPrice (JP-Karten sind oft nur als „1st Edition"
    gelistet). None, wenn kein Preis."""
    if product_id is None:
        return None  # sonst würde ein Preissatz ohne productId (== None) matchen
    rows = [p for p in prices
            if p.get("productId") == product_id and p.get("marketPrice") is not None]
    if not rows:
        return None
    for prefer in ("Normal", "Unlimited"):
        hit = next((p for p in rows if p.get("subTypeName") == prefer), None)
        if hit is not None:
            return hit.get("marketPrice")
    return rows[0].get("marketPrice")
