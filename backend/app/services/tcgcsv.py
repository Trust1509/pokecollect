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

from app.services.zahlen import ganzzahl_aus_text, int4_aus_fremddaten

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
    name = product.get("name")
    ed = product.get("extendedData")
    if name is not None and not isinstance(name, str):
        return False
    if ed is not None and not isinstance(ed, list):
        return False
    # #163: eine Nummer, die kein Skalar ist (Liste/Objekt), ist kaputt — nicht „keine numerische Nummer"
    return not any(isinstance(e, dict) and e.get("name") == "Number"
                   and isinstance(e.get("value"), (list, dict)) for e in (ed or []))


def nummer_unlesbar(product: dict) -> bool:
    """
    Die Sammelnummer eines (verworfenen) Produkts ist nicht lesbar (#163), obwohl es
    eine haben könnte: `extendedData` ist kein Array, oder ein `Number`-Eintrag hat
    einen Wert, der kein Text ist und keine numerische Nummer ergibt (true, 1.0, 1.5),
    oder leeren Text / nur Leerraum. Nicht unlesbar sind: ein Produkt ganz ohne
    `Number` (Sealed), `Number: null` (fehlt — wie vor #163 Sealed) und jeder nicht
    leere Text (TG01/TG30, SVP001, 177a: eine gültige Sondernummer, nur nicht „unsere"
    — sie darf die Nummern ohne heile Basis nicht dauerhaft einfrieren).
    """
    ed = product.get("extendedData")
    if ed is None:
        return False
    if not isinstance(ed, list):
        return True
    # Jeder Number-Eintrag wird geprüft, nicht nur der erste (Codex-Funde zum Arbiter-Fix):
    # ein kaputter Wert an späterer Stelle macht die Nummer ebenso unlesbar.
    return any(_number_wert_kaputt(e.get("value")) for e in ed
               if isinstance(e, dict) and e.get("name") == "Number")


def _number_wert_kaputt(v) -> bool:
    """Ein einzelner Number-Wert ist kaputt (#163): Liste/Objekt; leerer Text oder nur
    Leerraum; ein Nicht-Text (true, 1.0, 1.5), aus dem keine numerische Nummer wird.
    Nicht kaputt: null (fehlt) und jeder nicht leere Text (Sondernummer TG01, SVP001)."""
    if v is None:
        return False
    if isinstance(v, (list, dict)):
        return True
    if isinstance(v, str):
        return not v.strip()
    return re.match(r"^0*(\d+)$", str(v).split("/", 1)[0].strip()) is None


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
    # #163: Steuerzeichen (NUL …) im Namen verdecken das Muster-Suffix („Poke\x00 Ball Pattern"):
    # ohne sie lesen — sonst gälte das Muster-Produkt als Basisprodukt und schriebe seinen
    # Preis als Normalpreis. (Der Name selbst als Text fällt weiter an `text_aus_fremddaten`
    # weg; der Preis des Produkts ist davon unberührt, #156 NA1.)
    n = "".join(c for c in (name if isinstance(name, str) else "") if unicodedata.category(c) != "Cc")
    n = n.lower().replace("é", "e").replace(" ", "")
    if "masterballpattern" in n:
        return "masterball"
    if "pokeballpattern" in n:
        return "pokeball"
    return None


def produkt_id(wert) -> Optional[int]:
    """
    Produktkennung als Ganzzahl (#163): TCGplayer liefert sie mal als Zahl, mal als
    Ziffern-Text („15960001") oder als ganzzahlige Kommazahl (15960001.0 — vor #163 traf
    sie per `==`, das darf kein Rückschritt werden). `int4_aus_fremddaten` ist dieselbe
    Prüfung wie beim Anlegen der Sealed-Zeile; sie lehnt Kommazahlen bewusst ab, daher
    hier die Kommazahl vorab auf ihre Ganzzahl abbilden. Alles andere (Text mit
    Buchstaben oder Leerraum, echte Kommazahl, bool, negativ, über int4, NaN, Liste) ist
    `None` und trifft nie einen Satz.
    """
    if isinstance(wert, float):
        if wert != wert or wert in (float("inf"), float("-inf")) or wert != int(wert):
            return None
        wert = int(wert)
    return int4_aus_fremddaten(wert)


def preissatz_unleserlich(prices: list[dict]) -> bool:
    """
    Enthält die Preisgruppe einen Satz mit Preis, dessen Kennung nicht lesbar ist
    (#163: Leerraum, Liste, Text, bool, fehlt)? Dann ist die Zuordnung unsicher: ein
    Produkt OHNE Treffer kann dieser Satz sein — „kein Preis" ist dort nicht belegt.
    """
    return any(p.get("marketPrice") is not None and produkt_id(p.get("productId")) is None
               for p in prices)


def subtyp_unsicher(prices: list[dict], product_id) -> bool:
    """
    Hat ein Preissatz des Produkts einen vorhandenen `subTypeName`, der kein Text ist (#163)? Dann
    ist nicht zu sagen, ob es der Normal-, Holo- oder Reverse-Preis ist: „sonst der
    erste Satz" (market_usd_for) schriebe womöglich den Holo-Preis als Normalpreis.
    """
    pid = produkt_id(product_id)
    if pid is None:
        return False
    # nur ein VORHANDENER Nicht-Text-Wert ist kaputt; fehlt der Schlüssel oder ist er null,
    # gilt „fehlt" wie vor dem Slice
    return any(produkt_id(p.get("productId")) == pid and p.get("marketPrice") is not None
               and p.get("subTypeName") is not None and not isinstance(p.get("subTypeName"), str)
               for p in prices)


def usd_for_subtype(prices: list[dict], product_id: int, subtype: str) -> Optional[float]:
    """Marktpreis ($) eines Produkts für GENAU einen Subtyp (z. B. 'Holofoil',
    'Reverse Holofoil'); None ohne passenden Satz (#63). Die Kennung wird auf beiden
    Seiten als Ganzzahl gelesen (#163)."""
    pid = produkt_id(product_id)
    if pid is None:
        return None
    for p in prices:
        if (produkt_id(p.get("productId")) == pid and p.get("subTypeName") == subtype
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
    # #163: Kennung auf BEIDEN Seiten als Ganzzahl lesen — „15960001" (Text) und
    # 15960001 (Zahl) sind dasselbe Produkt; vorher traf der Text-Vergleich nicht und
    # found-or-NULL nullte einen guten Preis. Unbrauchbare Kennung (None, „abc", 1.5,
    # bool, über int4) trifft nie einen Satz — auch keinen ohne productId.
    pid = produkt_id(product_id)
    if pid is None:
        return None
    rows = [p for p in prices
            if produkt_id(p.get("productId")) == pid and p.get("marketPrice") is not None]
    if not rows:
        return None
    for prefer in ("Normal", "Unlimited"):
        hit = next((p for p in rows if p.get("subTypeName") == prefer), None)
        if hit is not None:
            return hit.get("marketPrice")
    return rows[0].get("marketPrice")
