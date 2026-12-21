"""
Scan-Resolver: rohe Erkennung (Gemini/OCR) → konkrete TCGdex-Karte.

Eine Quelle für alle Clients. Nutzt dieselbe Offline-Brücke (code→set_id)
wie der Set-Sync und füllt den Bestätigungs-Dialog vor.
"""

from __future__ import annotations

import logging
import re
from typing import Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.pokemon_set import PokemonSet
from app.schemas.scan import ScanCandidate, ScanMatch, ScanRawRead
from app.services import tcgdex
from app.services.set_sync import PTCGO_TO_SETID
from app.services.zahlen import ganzzahl_aus_text

log = logging.getLogger(__name__)


# Karten-Suffixe (ex/GX/V/VMAX/VSTAR/V-UNION) am Wortende — nur nach einem
# Trennzeichen (Space/Bindestrich), damit „Iksbat"/„Relaxo" o. Ä. NICHT
# fälschlich beschnitten werden. Für den Namens-Fallback beim Scan (#20).
_SUFFIX_RE = re.compile(r"[\s\-]+(ex|gx|v|vmax|vstar|v-?union|vunion)\s*$", re.IGNORECASE)


def strip_card_suffix(name: Optional[str]) -> Optional[str]:
    """„Glurak-ex" → „Glurak", „Pikachu V" → „Pikachu"; sonst unverändert."""
    if not name:
        return name
    stripped = _SUFFIX_RE.sub("", name).strip()
    return stripped or name


def _denominator(karten_nr: Optional[str]) -> Optional[int]:
    """
    Nenner der Sammelnummer = offizielle Set-Größe. „113/217" → 217,
    „247/217" → 217 (Secret Rare über der offiziellen Zahl). Kein „/" oder
    nicht-numerischer Nenner → None. Für die Nummer-nur-Auflösung (#33).
    """
    if not karten_nr or "/" not in karten_nr:
        return None
    part = karten_nr.split("/", 1)[1].strip()
    # #124: nur Dezimalziffern — „²".isdigit() ist wahr, int("²") wirft (500 im Scan).
    return ganzzahl_aus_text(part)


def _norm_name(name: Optional[str]) -> str:
    """Kleinbuchstaben + nur a-z/0-9 — für einen toleranten Namensvergleich."""
    if not name:
        return ""
    return re.sub(r"[^a-z0-9]", "", name.lower())


def _name_plausibel(raw: Optional[str], *aufgeloest: Optional[str]) -> bool:
    """
    Passt der roh gelesene Name zu mindestens einem aufgelösten Namen (DE/EN)?
    Tolerant gegen Teilstrings und Karten-Suffixe (ex/GX/V…). Ohne rohen Namen
    gibt es nichts zu widersprechen → True. Nützt der #33-Erkennung: wurde die
    Karte über Set+Nummer aufgelöst, der Name passt aber gar nicht, war er
    vermutlich Label-/Attackentext → als unsicher markieren.
    """
    r = _norm_name(raw)
    if not r:
        return True
    rs = _norm_name(strip_card_suffix(raw))
    for n in aufgeloest:
        m = _norm_name(n)
        if not m:
            continue
        if r == m or r in m or m in r:
            return True
        if rs and rs == _norm_name(strip_card_suffix(n)):
            return True
    return False


def _set_by_code(db: Session, code: Optional[str]) -> Optional[PokemonSet]:
    if not code:
        return None
    return db.get(PokemonSet, code.strip().upper())


def _set_by_set_id(db: Session, set_id: Optional[str]) -> Optional[PokemonSet]:
    if not set_id:
        return None
    return db.scalars(select(PokemonSet).where(PokemonSet.set_id == set_id)).first()


def _resolve_set_id(db: Session, code: Optional[str]) -> tuple[Optional[str], Optional[PokemonSet]]:
    """code → set_id (DB-Set bevorzugt, sonst Brücke)."""
    row = _set_by_code(db, code)
    if row and row.set_id:
        return row.set_id, row
    if code:
        mapped = PTCGO_TO_SETID.get(code.strip().upper())
        if mapped:
            return mapped, (row or _set_by_set_id(db, mapped))
    return (row.set_id if row else None), row


def _sets_matching_count(db: Session, denom: Optional[int]) -> list[PokemonSet]:
    """
    Lokale Sets, deren OFFIZIELLE Kartenzahl dem Nenner gleicht. Der auf einer
    Karte gedruckte Nenner („009/080") ist immer die offizielle Set-Größe —
    NICHT die Gesamtzahl inkl. Secret Rares. Früher matchte hier auch
    `card_count_total`, wodurch eine JP-Karte 009/080 (M3, offiziell 80) am
    West-Set „Weg des Champs" (CPA, offiziell 73 / total 80) hängenblieb und
    selbstsicher falsch aufgelöst wurde (#33).
    """
    if not denom:
        return []
    return list(db.scalars(select(PokemonSet).where(
        PokemonSet.card_count_official == denom
    )).all())


async def _resolve_by_number_only(
    db: Session, local_id: Optional[str], denom: Optional[int], tcg_lang: str
) -> tuple[Optional[object], Optional[PokemonSet]]:
    """
    Set unlesbar, aber Sammelnummer da (#33): über den Nenner (offizielle
    Set-Größe) Kandidaten-Sets bestimmen und je Kandidat per Set+Nummer
    verifizieren. Nur wenn GENAU EIN Set eine Karte mit dieser localId liefert,
    gilt der Treffer als eindeutig; sonst (None, None) → bleibt unsicher.
    """
    if not local_id or not denom:
        return None, None
    hit: Optional[tuple] = None
    for row in _sets_matching_count(db, denom):
        if not row.set_id:
            continue
        card = await tcgdex.fetch_card_by_set_multilang(row.set_id, local_id, tcg_lang)
        if card:
            if hit is not None:
                return None, None  # mehr als ein plausibles Set → nicht eindeutig
            hit = (card, row)
    return hit if hit else (None, None)


def _foil_options(tc) -> list[str]:
    opts: list[str] = []
    # #163: nur heile Flags; ein kaputtes zählt als „nicht angeboten" (Grenze, keine Sperre)
    w = tc.variants_werte() if tc else {}
    if not w:
        return ["Normal"]
    if w.get("normal"):
        opts.append("Normal")
    if w.get("holo"):
        opts.append("Holo")
    if w.get("reverse"):
        opts.append("Reverse Holo")
    return opts or ["Normal"]


def _set_edition(db: Session, set_id: Optional[str], fallback_code: Optional[str]) -> Optional[str]:
    row = _set_by_set_id(db, set_id)
    if row:
        return f"{row.name} ({row.code})"
    if fallback_code:
        return fallback_code
    return None


def _karten_nr(local_id: Optional[str], official: Optional[int], raw_number: Optional[str]) -> Optional[str]:
    if local_id and local_id.isdigit() and official:
        return f"{local_id.zfill(3)}/{str(official).zfill(3)}"
    return raw_number


# TCGdex-Seltenheit (englisch) → unser Seltenheits-Enum
_RARITY_MAP = {
    "common": "Common",
    "uncommon": "Uncommon",
    "rare": "Rare",
    "rare holo": "Rare",
    "holo rare": "Rare",
    # Schwert & Schild V-Ära — beide Wortstellungen, die TCGdex je nach
    # Locale/Feld liefert ("Rare Holo V" / "Holo Rare V").
    "rare holo v": "Holo Rare V",
    "holo rare v": "Holo Rare V",
    "rare holo vmax": "Holo Rare VMAX",
    "holo rare vmax": "Holo Rare VMAX",
    "rare holo vstar": "Holo Rare VSTAR",
    "holo rare vstar": "Holo Rare VSTAR",
    "double rare": "Double Rare",
    "ultra rare": "Ultra Rare",
    "secret rare": "Secret Rare",
    "illustration rare": "Illustration Rare",
    "special illustration rare": "Special Illustration Rare",
    "hyper rare": "Hyper Rare",
    "shiny rare": "Shiny Rare",
    "shiny ultra rare": "Shiny Ultra Rare",
    "rainbow rare": "Rainbow Rare",
    "ace spec rare": "ACE SPEC Rare",
    "promo": "Promo",
}


def _map_rarity(rarity_en: Optional[str]) -> Optional[str]:
    if not rarity_en:
        return None
    return _RARITY_MAP.get(rarity_en.strip().lower(), rarity_en)


def _confidence(
    raw_confidence: Optional[float],
    *,
    matched: bool,
    via_search: bool,
    via_number: bool,
    uncertain_count: int,
    via_suffix: bool = False,
) -> float:
    """
    Confidence-Formel (pur, unit-testbar): Roh-Sicherheit der Engine,
    angehoben je nach Match-Qualität und gedämpft durch unsichere Felder.
    """
    base = raw_confidence if raw_confidence is not None else 0.3
    if matched and not via_search:
        confidence = max(base, 0.85)
    elif matched and via_number:
        confidence = max(base, 0.8)        # Name + Nummer eindeutig
    elif matched and via_search:
        confidence = min(max(base, 0.6), 0.75)
    else:
        confidence = min(base, 0.35)
    # Suffix-Fallback (#20): unschärferer Treffer (Name ohne ex/GX/V…) → dämpfen.
    if matched and via_suffix:
        confidence = min(confidence, 0.6)
    confidence = round(confidence * (1 - 0.1 * uncertain_count), 2)
    return max(0.0, min(1.0, confidence))


def _is_promo_set(name: Optional[str]) -> bool:
    """Erkennt Promo-Sets am Namen (z.B. 'SVP Black Star Promos')."""
    return bool(name) and "promo" in name.lower()


async def _english_card(tc, lang: str):
    """Liefert die englische Variante (für englischen Namen + Seltenheit)."""
    if lang == "en":
        return tc
    return await tcgdex.get_card(tc.id, "en")


async def _dex_from_results(results: list[dict]) -> tuple[Optional[int], Optional[str]]:
    """
    National-Dex-Nr. + EN-Name aus der ersten Schwesterkarte gleichen Namens, die
    eine dexId trägt. Nötig, weil manche (neue) Sets – z.B. die Mega-Evolution-
    Reihe – an der Karte selbst keine dexId führen (TCGdex liefert dort null).
    """
    for r in results[:6]:
        cid = r.get("id")
        if not cid:
            continue
        sib = await tcgdex.get_card(cid, "en")
        if sib and sib.dex_id is not None:
            return sib.dex_id, sib.name
    return None, None


async def resolve_one(db: Session, read: ScanRawRead, default_lang: str = "DE") -> ScanCandidate:
    app_lang = (read.language or default_lang or "DE").upper()
    tcg_lang = tcgdex.normalize_lang(app_lang)

    set_id, set_row = _resolve_set_id(db, read.set_code)
    local_id = tcgdex.local_id_from_card_nr(read.number)

    # Priorität 1 — Set + Nummer sind der eindeutige Schlüssel; der (fehler-
    # anfällige) Name ist nur Fallback. Sind beide lesbar, IMMER zuerst darüber.
    tc = None
    via_number = False
    via_number_only = False  # nur der geratene Nummer-nur-Pfad (Priorität 2)
    if set_id and local_id:
        tc = await tcgdex.fetch_card_by_set_multilang(set_id, local_id, tcg_lang)
        if tc is not None:
            via_number = True

    # Priorität 2 — Set unlesbar, aber Nummer da: über den Nenner (offizielle
    # Set-Größe) genau EIN Set bestimmen und per Set+Nummer verifizieren. So
    # scheitert ein guter Nummern-Treffer nicht am unbrauchbaren Namen (#33).
    if tc is None and local_id and not set_id:
        tc, num_row = await _resolve_by_number_only(
            db, local_id, _denominator(read.number), tcg_lang)
        if tc is not None:
            via_number = True
            via_number_only = True
            set_id = tc.set.id if (tc.set and tc.set.id) else set_id
            set_row = num_row or set_row

    # Priorität 3 — Fallback: Kartensuche per Name. Wenn die Nummer bekannt ist,
    # über die localId eindeutig machen (robust gegen falsch erkannte Kürzel).
    via_search = False
    via_suffix = False
    results: list[dict] = []
    if tc is None and read.name:
        results = await tcgdex.search_cards({"name": read.name}, tcg_lang)

        # Suffix-Fallback (#20): kein Treffer + Name trägt ein Karten-Suffix
        # (ex/GX/V/…) → einmal ohne Suffix breiter suchen. Die localId macht
        # danach wie gehabt eindeutig.
        if not results:
            base = strip_card_suffix(read.name)
            if base and base != read.name:
                results = await tcgdex.search_cards({"name": base}, tcg_lang)
                via_suffix = bool(results)

        def _norm(x: object) -> str:
            return str(x).lstrip("0") or "0"

        chosen = None
        if local_id:
            matches = [r for r in results if r.get("localId") and _norm(r["localId"]) == local_id]
            if matches:
                chosen = matches[0]
                via_number = True
        if chosen is None and len(results) == 1:
            chosen = results[0]
        if chosen and chosen.get("id"):
            tc = await tcgdex.get_card(chosen["id"], tcg_lang)
            via_search = True
            if tc and tc.set and tc.set.id:
                set_id = tc.set.id

    # Auch ohne exakten Treffer: National-Pokédex-Nr. + EN-Name aus dem ersten
    # Namens-Suchergebnis ableiten (gleiche Spezies → gleiche dexId). So bekommt
    # die Karte trotzdem eine Pokédex-Nr. und taucht im Pokédex auf.
    fallback_dex: Optional[int] = None
    fallback_en: Optional[str] = None
    if tc is None and results:
        fallback_dex, fallback_en = await _dex_from_results(results)

    uncertain: list[str] = []
    if not read.name:
        uncertain.append("name")
    if not set_id:
        uncertain.append("set")
    if not local_id:
        uncertain.append("number")
    if not read.language:
        uncertain.append("language")

    match: Optional[ScanMatch] = None
    suggested: dict = {}
    foil_options: list[str] = []

    if tc:
        official = tc.set.cardCount.official if (tc.set and tc.set.cardCount) else None
        set_id = (tc.set.id if tc.set else set_id)
        en_card = await _english_card(tc, tcg_lang)
        eng = en_card.name if (en_card and tcg_lang != "en") else None
        rarity_en = (en_card.rarity if en_card else None) or tc.rarity
        seltenheit = _map_rarity(rarity_en)

        # Der roh gelesene Name passt NICHT zur über Nummer/Set aufgelösten Karte
        # (typischer #33-Fehlerfall: Gemini las Label-/Attackentext als Namen) →
        # „name" als unsicher markieren; die Karte selbst steht dennoch.
        if read.name and "name" not in uncertain \
                and not _name_plausibel(read.name, tc.name, eng):
            uncertain.append("name")

        # Nummer-nur-Heuristik (Set nur über den Nenner geraten) UND der roh
        # gelesene Name ist nicht lateinisch vergleichbar (z. B. Katakana) → wir
        # konnten ihn nicht gegen die Karte prüfen. Als unsicher markieren, damit
        # ein zufälliger Nenner-Treffer nicht selbstsicher wirkt (#33). Trifft NUR
        # den geratenen Pfad — Namenssuche-Treffer (Priorität 3) sind hiervon
        # unberührt und bleiben sicher.
        if via_number_only and read.name and "name" not in uncertain \
                and not _norm_name(read.name):
            uncertain.append("name")

        set_edition = _set_edition(db, set_id, read.set_code)
        knr = _karten_nr(tc.localId, official, read.number)
        foil_options = _foil_options(tc)

        # Promo-Karten (z.B. SVP Black Star Promos): Seltenheit = Promo und die
        # aufgedruckte Nummer ohne Nenner (Promos haben kein "x/y").
        set_name = tc.set.name if tc.set else None
        if _is_promo_set(set_name) or _is_promo_set(set_edition):
            seltenheit = "Promo"
            if tc.localId:
                knr = tc.localId

        # Dex-Nr.: bevorzugt von der Karte; fehlt sie (z.B. Mega-Reihe), über
        # Schwesterkarten gleichen Namens nachschlagen (Spezies-Ebene).
        dex_id = tc.dex_id
        if dex_id is None:
            sib_results = results or await tcgdex.search_cards(
                {"name": read.name or tc.name or ""}, tcg_lang)
            dex_id, sib_en = await _dex_from_results(sib_results)
            if not eng:
                eng = sib_en

        match = ScanMatch(
            tcgdex_card_id=tc.id,
            name=tc.name,
            englischer_name=eng,
            set_id=set_id,
            set_code=(set_row.code if set_row else read.set_code),
            set_name=(tc.set.name if tc.set else None),
            local_id=tc.localId,
            rarity=tc.rarity,
            dex_id=dex_id,
            image_url=tcgdex.image_url(tc.image),
            variants_normal=tc.variants_werte().get("normal"),
            variants_reverse=tc.variants_werte().get("reverse"),
            variants_holo=tc.variants_werte().get("holo"),
            variants_firstedition=tc.variants_werte().get("firstedition"),
        )
        suggested = {
            "kartenname": tc.name or read.name,
            "englischer_name": eng,
            "pokedex_nr": dex_id,
            "set_edition": set_edition,
            "karten_nr": knr,
            "seltenheit": seltenheit,
            "sprache": app_lang,
            "folierung": foil_options[0] if foil_options else "Normal",
            "besessen": True,
            "tcgdex_card_id": tc.id,
            "set_id": set_id,
            "dex_id": dex_id,
        }
    else:
        # Kein Treffer – Rohgelesenes + (falls ermittelbar) Pokédex-Nr./EN-Name
        suggested = {
            "kartenname": read.name or "",
            "englischer_name": fallback_en,
            "pokedex_nr": fallback_dex,
            "dex_id": fallback_dex,
            "set_edition": _set_edition(db, set_id, read.set_code),
            "karten_nr": read.number,
            "sprache": app_lang,
            "besessen": True,
        }
        if "name" not in uncertain:
            uncertain.append("match")

    # Confidence: Roh-Sicherheit der Engine, gedämpft durch fehlende Felder/Match
    confidence = _confidence(
        read.confidence,
        matched=tc is not None,
        via_search=via_search,
        via_number=via_number,
        via_suffix=via_suffix,
        uncertain_count=len(uncertain),
    )

    return ScanCandidate(
        position=read.position,
        confidence=confidence,
        uncertain_fields=uncertain,
        raw=read,
        match=match,
        suggested=suggested,
        foil_options=foil_options,
    )


async def resolve_reads(db: Session, reads: list[ScanRawRead], default_lang: str = "DE") -> list[ScanCandidate]:
    candidates: list[ScanCandidate] = []
    for read in reads:
        try:
            candidates.append(await resolve_one(db, read, default_lang))
        except Exception as exc:  # ein fehlerhafter Treffer darf den Rest nicht killen
            log.warning("Resolver-Fehler für %s: %s", read, exc)
            candidates.append(ScanCandidate(
                position=read.position, confidence=0.0,
                uncertain_fields=["match"], raw=read, suggested={"kartenname": read.name or ""},
            ))
    candidates.sort(key=lambda c: (c.position if c.position is not None else 0))
    return candidates
