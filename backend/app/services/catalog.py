"""
Lokaler TCGdex-Katalog: Spiegel aller Karten zum Durchsuchen/Browsen.
- sync_catalog(): Basisdaten (Name DE/EN, Set, Nummer, Bild) aus den Set-Details.
- enrich_catalog(): Volldetails (Illustrator, Rarity, dexId, Varianten) je Karte.
- refresh_catalog_eur(): rollierender Repass des €-Preises bereits angereicherter
  Zeilen (#66) — der €-Preis wird sonst nur einmal bei enrich_catalog geschrieben.
- add_to_wishlist()/add_to_collection(): Katalog-Karte übernehmen.

Katalog-Karten zählen NICHT zu besessenen/Pokédex-Karten.
"""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timezone
from typing import Optional

from fastapi import BackgroundTasks
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.models.card import PokemonCard
from app.models.collection import Collection, collection_cards
from app.models.pokemon_set import PokemonSet
from app.models.sealed import SealedCatalog
from app.models.tcgdex_catalog import TcgdexCatalog
from app.services import tcgcsv, tcgdex
from app.services.card_creation import create_owned_card
from app.services.collection_slots import next_free_position
from app.services.scan.resolver import _map_rarity
from app.services.settings import get_setting
from app.services.zahlen import (
    INT4_MAX, ganzzahl_aus_text, int4_aus_fremddaten, ist_nullpreis, preis_aus_fremddaten,
    text_aus_fremddaten, zeitstempel_aus_fremddaten,
)

log = logging.getLogger(__name__)

_CONC = 10


def _num(local_id: Optional[str]) -> Optional[int]:
    """
    Numerische localId für die Sortierspalte `local_id_num` (Integer). #124:
    nur Dezimalziffern und höchstens int4 — „²".isdigit() ist wahr, int("²")
    wirft, und ein Wert über 2**31-1 sprengt den INSERT; beides brach den
    Katalog-Lauf ab. Alles andere → None (die Karte bleibt im Katalog, nur
    ohne Sortierzahl).
    """
    if not local_id:
        return None
    return ganzzahl_aus_text(str(local_id), max_wert=INT4_MAX)


def _apply_full(row: TcgdexCatalog, tc) -> None:
    # #156 NA1: Fremdtexte mit Steuerzeichen (NUL …) sprengen den Schub-Commit.
    # NA3: ein vorhandener, aber kaputter Wert überschreibt den guten alten NICHT
    # (kaputt ≠ fehlt); fehlt er in der Quelle ganz, wird wie bisher geleert.
    if tc.dex_id is not None or tc.dex_id_fehlt:
        row.dex_id = tc.dex_id
    for feld in ("rarity", "illustrator", "category"):
        roh = getattr(tc, feld)
        neu = text_aus_fremddaten(roh)
        if neu is not None or roh is None:
            setattr(row, feld, neu)
    # #163: ein kaputtes Flag ("true", 1 …) schreibt kein „False" über einen guten alten
    # Wert — und lässt die übrigen, heilen Flags unberührt.
    for k, wert in tc.variants_werte().items():
        setattr(row, f"variants_{k}", wert)
    bild = text_aus_fremddaten(tc.image)
    if not row.image and bild:
        row.image = bild
        row.image_url = tcgdex.image_url(bild)
        row.image_source = None  # TCGdex übernimmt → evtl. „tcgplayer"-Fallback-Label räumen (#41)
        # #43: image_pfad (lokaler Bild-Cache) bleibt hier bewusst UNANGETASTET —
        # nur der Nachtlauf-Cache-Schritt/On-demand-Task (services/catalog_images.py)
        # dürfen ihn setzen. Ein evtl. bereits gecachtes Bild wird bei einer neuen
        # CDN-URL NICHT invalidiert (kein Auto-Invalidierungs-Mechanismus, akzeptierter
        # Trade-off — siehe Modell-Kommentar TcgdexCatalog.image_pfad).
    row.enriched = True
    # Preise lokal cachen (Epic #41 #45): € Cardmarket (+ Holo-Fallback) für alle,
    # $ TCGplayer für westliche Karten (bei JP ist tcgplayer leer → der aus TCGCSV
    # gecachte $-Wert bleibt unangetastet). Zeitstempel je Währung.
    pr = catalog_prices(tc.pricing)
    if pr["eur"] is not None:
        row.price_eur = pr["eur"]
        row.price_eur_updated = pr["eur_updated"]
    # #156 NA2 (R4): Der Stempel `price_usd_updated` gilt für ALLE $-Spalten. Diese
    # Quelle kennt nur den Basispreis — stünden daneben Varianten-Preise (aus dem
    # TCGplayer-Abgleich), hielte ein frischer Stempel sie für aktuell. Dann
    # schreibt dieser Weg KEINEN $-Wert und keinen Stempel; der Abgleich
    # (fill_region_from_tcgplayer) schreibt alle Spalten im selben Zug.
    usd_varianten = any(getattr(row, c) is not None for c in (
        "price_usd_holo", "price_usd_reverse", "price_usd_pokeball", "price_usd_masterball"))
    if pr["usd"] is not None and not usd_varianten:
        row.price_usd = pr["usd"]
        row.price_usd_updated = pr["usd_updated"]
    # #66 (Panel-Fund WICHTIG 3): price_eur_checked IMMER mitsetzen, wenn wir
    # hier waren (tc ist nie None — beide Aufrufer prüfen das vorher) — sonst
    # bliebe der Stempel für jede frisch angereicherte Zeile NULL, NULLS FIRST
    # zöge sie sofort wieder in den Repass (refresh_catalog_eur) und sie würde
    # ein zweites Mal geholt, obwohl der €-Preis gerade erst frisch war.
    row.price_eur_checked = datetime.utcnow()


def _preis_mit_ausweich(was: str, eigen, ausweich) -> Optional[float]:
    """
    Preis aus `eigen`; nur wenn `eigen` in der Quelle FEHLT (None oder ein
    Nullpreis), gilt `ausweich` (z. B. `avg` → `avg-holo`). Ist `eigen` KAPUTT
    (Text, bool, NaN, negativ, zu groß), kommt `None` — der Ausweichwert ist ein
    anderes Produkt und darf einen kaputten Wert nicht ersetzen (#156 NA2 R4).
    """
    if eigen is None or ist_nullpreis(eigen):
        eigen = ausweich
        if eigen is None or ist_nullpreis(eigen):
            return None
    return preis_aus_fremddaten(eigen, was)


def catalog_prices(pricing) -> dict:
    """Repräsentative Preise aus TCGdex-Pricing für die Katalog-Detailanzeige:
    Cardmarket € (avg/low/trend) + TCGplayer $ (marketPrice der Normal-Variante,
    sonst der ersten Variante mit Marktpreis). Fehlende Werte → None (für viele
    JP-Karten ist $ leer). Rein, netzfrei (Epic #41 Preis-Anzeige).

    #156: jeder Preis läuft durch `preis_aus_fremddaten`. Ausgewichen wird nur bei
    FEHLENDEM Wert, nie bei kaputtem (NA2). Der $-Preis gilt nur zusammen mit einem
    plausiblen Datenstand: ist `updated` da, aber unbrauchbar (Zukunft,
    unlesbar), fällt der Preis weg — der Stempel entscheidet über „frisch"."""
    out = {"eur": None, "eur_low": None, "eur_trend": None, "eur_updated": None,
           "usd": None, "usd_updated": None}
    if not pricing:
        return out
    cm = getattr(pricing, "cardmarket", None)
    if cm:
        # Holo-only-Karten führen avg/low/trend nicht (nur avg-holo/…) → darauf
        # zurückfallen, sonst zeigt eine Holo-Karte trotz Preis kein € (Panel-Fund).
        out["eur"] = _preis_mit_ausweich("cardmarket avg", cm.avg, cm.avg_holo)
        out["eur_low"] = _preis_mit_ausweich("cardmarket low", cm.low, cm.low_holo)
        out["eur_trend"] = _preis_mit_ausweich("cardmarket trend", cm.trend, cm.trend_holo)
        out["eur_updated"] = zeitstempel_aus_fremddaten(cm.updated)
    tp = getattr(pricing, "tcgplayer", None)
    if isinstance(tp, dict):
        def _hat_preis(v):
            return isinstance(v, dict) and v.get("marketPrice") is not None \
                and not ist_nullpreis(v.get("marketPrice"))

        normal = tp.get("normal")
        normal_kaputt = normal is not None and not isinstance(normal, dict)   # NA3: kein Objekt
        chosen = normal if _hat_preis(normal) else next(
            (v for k, v in tp.items() if k != "normal" and _hat_preis(v)), None)
        if normal_kaputt:
            log.warning("TCGplayer `normal` ist kein Objekt (%.50r) – kein Ausweichen auf eine Variante.", normal)
            chosen = None   # kaputt ≠ fehlt: der Normalpreis bleibt unbekannt, der $-Stand unverändert
        if chosen is not None:
            usd = preis_aus_fremddaten(chosen.get("marketPrice"), "tcgplayer marketPrice")
            stand = zeitstempel_aus_fremddaten(tp.get("updated"))
            if usd is not None and tp.get("updated") is not None and stand is None:
                log.warning("TCGplayer-Datenstand unplausibel (%.50r) – $-Preis verworfen.", tp.get("updated"))
                usd = None
            if usd is not None:
                out["usd"] = usd
                out["usd_updated"] = stand
    return out


def _liste_von_objekten(wert) -> list[dict]:
    """Die Objekte einer Fremd-Liste; alles andere (kein Array, Nicht-Objekte) fällt weg (#156 NA2)."""
    return [x for x in wert if isinstance(x, dict)] if isinstance(wert, list) else []


async def sync_catalog(db: Session) -> dict:
    """Katalog-Basis aus allen Set-Details (DE + EN) aufbauen/aktualisieren."""
    en_sets = await tcgdex.get_sets("en")
    if not en_sets:
        return {"error": "no_data"}
    set_ids = [s.id for s in en_sets if text_aus_fremddaten(s.id, 100)]   # #156 NA2: set.id mit Steuerzeichen fällt weg

    set_meta = {r.set_id: (r.code, r.name) for r in db.scalars(select(PokemonSet)).all() if r.set_id}

    sem = asyncio.Semaphore(_CONC)
    results: dict[str, dict] = {}

    async def one(sid: str):
        # #156 NA2 (R1): der Abruf EINES Sets darf nicht über `gather` alle abbrechen.
        try:
            async with sem:
                en_d = await tcgdex.get_set(sid, "en")
                de_d = await tcgdex.get_set(sid, "de")
        except Exception as exc:  # noqa: BLE001
            log.warning("Katalog-Sync: Set %r nicht abrufbar: %r", sid, exc)
            return
        # #156 NA2: nur Objekte; alles andere zählt als „keine Details".
        results[sid] = {"en": en_d if isinstance(en_d, dict) else {},
                        "de": de_d if isinstance(de_d, dict) else {}}

    await asyncio.gather(*(one(sid) for sid in set_ids))

    # Pokémon TCG Pocket (serie 'tcgp') nicht indizieren – rein digitale Karten.
    # #156 NA3: `serie.id` ist Fremdwert — als Schlüssel erst nach der Typprüfung; ein
    # Set mit kaputter Serie wird übersprungen (fail-closed) statt den Sync zu kippen.
    excluded = {
        sid for sid in set_ids
        if sid in results and tcgdex.serie_ausgeschlossen(results[sid]["en"])
    }

    # Aufräumen nur, was SICHER zu einer ausgeschlossenen Serie gehört. Ein Set mit
    # kaputter Serie wird oben übersprungen, seine bestehenden Zeilen bleiben unberührt
    # (Überspringen ≠ Löschen; sonst löscht ein einziger kaputter Fremdwert alle
    # Katalogzeilen eines echten Sets samt Preisen — Panel nach NA3).
    sicher_pocket = {
        sid for sid in excluded
        if tcgdex.serie_pruefen(results[sid]["en"])[0] in tcgdex.EXCLUDED_SERIES
    }

    created = updated = 0
    if sicher_pocket:
        # Früher evtl. indizierte Pocket-Karten entfernen (Self-Healing).
        db.query(TcgdexCatalog).filter(
            TcgdexCatalog.set_id.in_(sicher_pocket)
        ).delete(synchronize_session=False)
    existing = {r.card_id: r for r in db.scalars(select(TcgdexCatalog)).all()}
    for sid in set_ids:
        if sid in excluded:
            continue  # Pocket-Set überspringen
        res = results.get(sid, {})
        en_d, de_d = res.get("en", {}), res.get("de", {})
        de_cards = {k: c for c in _liste_von_objekten(de_d.get("cards"))
                    if (k := text_aus_fremddaten(c.get("id"), 100))}   # NA3: nur prüfbare Ids als Schlüssel
        code, sname = set_meta.get(sid, (None, None))
        for c in _liste_von_objekten(en_d.get("cards")):
            # #156 NA2 (R1/R5): Schlüssel und Texte laufen an JEDER Schreibstelle durch
            # dieselbe Prüfung; ein Wert mit Steuerzeichen zählt als fehlend, eine Karte
            # ohne brauchbare Kennung fällt weg. Je Karte ein Savepoint.
            cid = text_aus_fremddaten(c.get("id"), 100)
            if not cid:
                continue
            dec = de_cards.get(cid, {})
            name_en = text_aus_fremddaten(c.get("name"))
            name_de = text_aus_fremddaten(dec.get("name")) or name_en
            image = text_aus_fremddaten(dec.get("image")) or text_aus_fremddaten(c.get("image"))
            local_id = text_aus_fremddaten(c.get("localId"), 50) or text_aus_fremddaten(dec.get("localId"), 50)
            neu_k = existing.get(cid) is None
            try:
                with db.begin_nested():
                    row = existing.get(cid)
                    if row is None:
                        row = TcgdexCatalog(card_id=cid)
                        db.add(row)
                    row.region = "west"      # EN+DE = dieselbe Karte
                    row.set_id = sid
                    row.set_code = code
                    row.set_name = sname
                    # Ein Wert, den die Quelle liefert, der aber unbrauchbar ist (NUL …),
                    # überschreibt den guten alten NICHT (NA2); fehlt er ganz, wird wie
                    # bisher geleert.
                    if local_id is not None or (c.get("localId") is None and dec.get("localId") is None):
                        row.local_id = local_id
                        row.local_id_num = _num(local_id)
                    if name_de is not None or (c.get("name") is None and dec.get("name") is None):
                        row.name = name_de
                    if name_en is not None or c.get("name") is None:
                        row.name_en = name_en
                    if image:
                        row.image = image
                        row.image_url = tcgdex.image_url(image)
                        row.image_source = None  # TCGdex übernimmt → „tcgplayer"-Fallback-Label räumen (#41)
                        # #43: image_pfad (lokaler Bild-Cache) bewusst unangetastet — siehe
                        # Kommentar bei _apply_full() weiter oben.
                    db.flush()
            except Exception as exc:  # noqa: BLE001 — eine Karte darf den Katalog-Sync nicht kippen
                log.warning("Katalog-Sync: Karte %r fällt weg: %r", cid, exc)
                continue
            existing[cid] = row
            if neu_k:
                created += 1
            else:
                updated += 1
        db.commit()  # je Set committen (kleinere Transaktionen)

    # Nicht-westliche Regionen (JP …) additiv indizieren — eigene Karten.
    from app.services.set_sync import EXTRA_REGIONS
    for region in EXTRA_REGIONS:
        rc, ru = await _index_region_cards(db, region, existing)
        created += rc
        updated += ru

    # TCGplayer-Übernahme (Epic #41): Regionen (JP: Bilder+EN-Namen+$) UND West
    # ($-Tagesrefresh, #64 — sonst bliebe der West-$ auf dem Einmal-Enrich-Stand
    # und fiele nach 30 Tagen aus dem $→€-Fallback der Preis-Kette).
    # Externe Quelle → fehlertolerant: ein Ausfall darf den Katalog-Sync nicht kippen.
    for region in (*EXTRA_REGIONS, "west"):
        try:
            await fill_region_from_tcgplayer(db, region)
        except Exception as exc:  # noqa: BLE001 — Sync soll robust bleiben
            db.rollback()  # Session nach DB-Fehler nicht im aborted-Zustand lassen
            log.warning("TCGplayer-Übernahme %s übersprungen: %s", region, exc)

    log.info("Katalog-Sync: %d neu, %d aktualisiert (%d West-Sets + Regionen %s).",
             created, updated, len(set_ids), ",".join(EXTRA_REGIONS))
    return {"created": created, "updated": updated, "sets": len(set_ids)}


async def _index_region_cards(
    db: Session, region: str, existing: dict[str, TcgdexCatalog]
) -> tuple[int, int]:
    """
    Katalog-Basis einer nicht-westlichen Region (eigene Karten, z. B. JP)
    indizieren. Der Name kommt in der Regionssprache; `region` wird getaggt.
    dexId/Rarity/Varianten holt später enrich_catalog (regions-sprachig). Pocket
    (Serie `tcgp`) wird über die Set-Details ausgeschlossen. Generisch (#33-Folge).
    """
    sets = await tcgdex.get_sets(region)
    if not sets:
        return 0, 0
    set_meta = {r.set_id: (r.code, r.name) for r in db.scalars(select(PokemonSet)).all() if r.set_id}

    sem = asyncio.Semaphore(_CONC)
    details: dict[str, dict] = {}

    async def one(sid: str):
        try:
            async with sem:
                d = await tcgdex.get_set(sid, region)
        except Exception as exc:  # noqa: BLE001 — #156 NA2 (R1)
            log.warning("Katalog-Sync %s: Set %r nicht abrufbar: %r", region, sid, exc)
            return
        if isinstance(d, dict):
            details[sid] = d

    await asyncio.gather(*(one(s.id) for s in sets if text_aus_fremddaten(s.id, 100)))

    created = updated = 0
    for s in sets:
        sid = text_aus_fremddaten(s.id, 100)
        if not sid:
            continue
        d = details.get(sid)
        if not d:
            continue  # fail-closed: ohne Details nicht halb indizieren
        if tcgdex.serie_ausgeschlossen(d):
            continue   # Pocket (digital) oder kaputte Serie-Id: fail-closed (NA3)
        code, sname = set_meta.get(sid, (None, None))
        for c in _liste_von_objekten(d.get("cards")):
            cid = text_aus_fremddaten(c.get("id"), 100)
            if not cid:
                continue
            local_id = text_aus_fremddaten(c.get("localId"), 50)
            image = text_aus_fremddaten(c.get("image"))
            row = existing.get(cid)
            if row is not None and row.region != region:
                # Karte gehört bereits einer anderen Region — sprachübergreifend
                # GETEILTES Set (gleiche card_id, z. B. die alten Neo-Sets, die
                # West UND JP unter derselben set.id führen). NICHT überschreiben:
                # sie bleibt „west" (EN/DE), sonst ginge die westliche Zuordnung
                # verloren. JP-EXKLUSIVE Sets haben eigene card_ids → unberührt.
                continue
            neu_k = row is None
            try:
                with db.begin_nested():
                    if row is None:
                        row = TcgdexCatalog(card_id=cid)
                        db.add(row)
                    row.region = region
                    row.set_id = sid
                    row.set_code = code
                    row.set_name = sname
                    if local_id is not None or c.get("localId") is None:   # kaputt ≠ fehlt (NA2)
                        row.local_id = local_id
                        row.local_id_num = _num(local_id)
                    name_r = text_aus_fremddaten(c.get("name"))   # Regionssprache (z. B. JA)
                    if name_r is not None or c.get("name") is None:
                        row.name = name_r
                    if image:
                        row.image = image
                        row.image_url = tcgdex.image_url(image)
                        row.image_source = None  # TCGdex übernimmt → „tcgplayer"-Fallback-Label räumen (#41)
                        # #43: image_pfad (lokaler Bild-Cache) bewusst unangetastet — siehe
                        # Kommentar bei _apply_full() weiter oben.
                    db.flush()
            except Exception as exc:  # noqa: BLE001 — eine Karte darf den Katalog-Sync nicht kippen
                log.warning("Katalog-Sync %s: Karte %r fällt weg: %r", region, cid, exc)
                continue
            existing[cid] = row
            if neu_k:
                created += 1
            else:
                updated += 1
        db.commit()
    return created, updated


async def fill_region_from_tcgplayer(db: Session, region: str = "ja") -> dict:
    """
    Übernimmt für eine Region Daten aus TCGplayer/tcgcsv: fehlendes Kartenbild
    (nur wo keins steht), fehlenden englischen Namen und den $-Marktpreis
    (täglich aufgefrischt). Match: Set-Code ↔ TCGplayer-Gruppe + Kartennummer.
    - „ja"   (Kat. 85): Bilder + EN-Namen + $ — TCGdex lässt JP hier Lücken.
    - „west" (Kat. 3, #64): faktisch nur der $-Tagesrefresh — Bild/EN-Name
      existieren aus TCGdex und werden nicht überschrieben (IS NULL/COALESCE).
    Fehlertolerant vom Aufrufer zu umschließen (externe Quelle).
    (Epic #41: Slice 1 = Bilder, #45 = Preise/Namen, #64 = West-$.)
    """
    # TCGplayer-Kategorie je Region. NUR Regionen mit Mapping werden verarbeitet —
    # sonst würde eine künftige Region (z. B. „ko") gegen JAPANISCHE Gruppen
    # gematcht (Erweiterbarkeit, #41). „west" = englische Kategorie 3 (#64:
    # hält den West-$-Preis täglich frisch statt nur beim Einmal-Enrich).
    region_category = {"ja": tcgcsv.CATEGORY_POKEMON_JP,
                       "west": tcgcsv.CATEGORY_POKEMON}
    category = region_category.get(region)
    if category is None:
        return {"images": 0, "prices": 0, "sets": 0}

    # ALLE Region-Karten (nicht nur bildlose): Preise frischen wir täglich auf,
    # den EN-Namen füllen wir einmalig, das Bild nur wo keins steht. Bewusst
    # TUPEL statt ORM-Objekte: nach jedem Set-Commit würden ~25k gemanagte
    # Objekte expiren und jeder Attributzugriff ein Einzel-SELECT auslösen
    # (Panel-Fund N+1); die Updates unten laufen ohnehin als atomare UPDATEs.
    rows_all = db.execute(
        select(TcgdexCatalog.card_id, TcgdexCatalog.set_code,
               TcgdexCatalog.set_id, TcgdexCatalog.local_id)
        .where(TcgdexCatalog.region == region)
    ).all()
    by_set: dict[tuple[Optional[str], Optional[str]], list[tuple[str, Optional[str]]]] = {}
    for card_id, set_code, set_id, local_id in rows_all:
        if not set_code and not set_id:
            continue
        key = (set_code.upper() if set_code else None,
               set_id.upper() if set_id else None)
        by_set.setdefault(key, []).append((card_id, local_id))
    if not by_set:
        return {"images": 0, "prices": 0, "sets": 0}

    # TCGplayer-Gruppen → Schlüssel-Maps in GETRENNTEN Namensräumen (eine
    # Namens-Präfix-Kollision wie „SWSH12:" von Hauptset UND Trainer Gallery
    # darf den je Gruppe eindeutigen abbreviation-Schlüssel nicht auslöschen).
    # Mehrdeutige Schlüssel werden je Namensraum verworfen — lieber nichts als
    # das falsche Set (#41).
    groups = await tcgcsv.get_groups(category)
    abbr_map: dict[str, int] = {}
    name_map: dict[str, int] = {}

    def _add_key(mapping: dict[str, int], amb: set[str], code: Optional[str], gid: int) -> None:
        if not code:
            return
        if code in mapping and mapping[code] != gid:
            amb.add(code)
        elif code not in mapping:
            mapping[code] = gid

    abbr_amb: set[str] = set()
    name_amb: set[str] = set()
    for g in groups:
        gid = g.get("groupId")
        if gid is None:
            continue
        abbr = g.get("abbreviation")
        _add_key(abbr_map, abbr_amb,
                 abbr.strip().upper() if isinstance(abbr, str) and abbr.strip() else None, gid)
        _add_key(name_map, name_amb, tcgcsv.set_code_from_group(g.get("name")), gid)
    for code in abbr_amb:
        abbr_map.pop(code, None)
    for code in name_amb:
        name_map.pop(code, None)

    # ── Zweistufiges Match (#64, Panel-BLOCKER empirisch verifiziert) ─────────
    # VERTRAUT sind Treffer innerhalb derselben Vokabular-Familie:
    #   - unsere set_id gegen beide Maps (TCGplayers eigenes Set-Schema
    #     „SV04"/„SWSH05"/„M1S"; einstellig zusätzlich 0-gepolstert), und
    #   - unser Set-Code gegen den NAMENS-Präfix (JP-Muster „M1S: …" — dort ist
    #     der Präfix der gedruckte Code, dieselbe Familie).
    # VERIFIKATIONSPFLICHTIG ist nur: unser PTCGO-Code gegen TCGplayers
    #   `abbreviation` — das ist ein ANDERES Vokabular („TR" meint dort Team
    #   Rocket 1999, bei uns Team Rocket Returns 2004; „BST" dort EX Battle
    #   Stadium 2005, bei uns Battle Styles). Ein blinder Match schriebe die
    #   Preise des falschen Sets bis in wert_eur. Solche Treffer werden erst
    #   übernommen, wenn die NENNER der Produktnummern („004/082") mehrheitlich
    #   unserer offiziellen Set-Größe entsprechen.
    def _padded(sid: Optional[str]) -> Optional[str]:
        if not sid:
            return None
        m = re.match(r"^([A-Z]+)(\d)((?:\.\d+)?)$", sid)
        return f"{m.group(1)}0{m.group(2)}{m.group(3)}" if m else None

    def _lookup(*codes: Optional[str]) -> Optional[int]:
        for mapping in (abbr_map, name_map):
            for code in codes:
                if code and code in mapping:
                    return mapping[code]
        return None

    # Offizielle Set-Größen (für die Stufe-2-Verifikation) aus pokemon_sets.
    official_by_key: dict[str, int] = {}
    for ps in db.scalars(select(PokemonSet)).all():
        if ps.card_count_official:
            if ps.code:
                official_by_key[ps.code.upper()] = ps.card_count_official
            if ps.set_id:
                official_by_key[ps.set_id.upper()] = ps.card_count_official

    def _denominators_plausibel(products: list[dict], official: Optional[int]) -> bool:
        if not official:
            return False  # ohne Vergleichsgröße keinen Fremd-Vokabular-Match riskieren
        denoms = [d for d in (tcgcsv.product_denominator(p) for p in products) if d]
        if len(denoms) < 3:
            return False
        hits = sum(1 for d in denoms if d == official)
        return hits / len(denoms) >= 0.5

    # Timezone-aware UTC („+00:00") — sonst liest JS den Zeitstempel als Lokalzeit
    # und der angezeigte „Stand" kann um einen Tag danebenliegen (Panel-Fund).
    stamp = datetime.now(timezone.utc).isoformat()
    images = prices = sets_done = rejected = sealed_neu = 0
    for (set_code, set_id), rows in by_set.items():
        # Ein kaputtes Set (Netz/Datenmüll) darf die übrigen nicht abbrechen
        # (Panel-Fund M3) — je Set isolieren, Zähler laufen weiter.
        try:
            gid = _lookup(set_id, _padded(set_id))
            verified = gid is not None  # set_id-Familie: vertraut
            if gid is None and set_code:
                if set_code in name_map:
                    gid = name_map[set_code]
                    verified = True     # Namens-Präfix = gleiche Vokabular-Familie
                elif set_code in abbr_map:
                    gid = abbr_map[set_code]  # Fremd-Vokabular → verifizieren
            if gid is None:
                continue  # kein passendes TCGplayer-Set
            products = await tcgcsv.get_products(category, gid)
            if not verified and not _denominators_plausibel(
                    products, official_by_key.get(set_code or "")):
                rejected += 1
                log.info("TCGplayer-Übernahme %s: Set %s/%s nicht plausibel "
                         "(Fremd-Vokabular?) – übersprungen.", region, set_code, set_id)
                continue
            # Je Nummer die Produkt-SLOTS sammeln (#63): Grundform (Dubletten →
            # Klammerzusatz verliert, Panel-Fund) + Muster-Produkte separat
            # („(Poke Ball Pattern)"/„(Master Ball Pattern)" = eigene Produkte).
            # Produkte OHNE Nummer sind SEALED (#46) → in den Sealed-Katalog.
            num_to_slots: dict[str, dict[str, dict]] = {}
            # #163: Nummern, zu denen ein Produkt verworfen wurde (kaputter Typ). Es ist
            # nicht „kein Produkt", sondern „Quelle unbrauchbar" — der $-Stand dieser
            # Nummer bleibt ganz stehen (siehe `gesperrt` unten).
            gesperrte_nummern: set[str] = set()
            # #163: ein verworfenes Produkt mit UNLESBARER Nummer — es kann zu jeder Nummer
            # gehören; Nummern ohne heile Basis behalten dann ihren $-Stand.
            nummer_unlesbar_verworfen = False
            sealed_products: list[dict] = []
            for p in products:
                # #156 NA3: Ein Produkt mit falsch typisiertem `name`/`extendedData` fällt
                # weg (nicht das Set, und nicht als „Sealed" durchgewunken).
                try:
                    if not tcgcsv.product_brauchbar(p):
                        log.warning("TCGplayer-Übernahme %s: Produkt %.80r unbrauchbar – übersprungen.",
                                    region, p.get("productId"))
                        # Ist die Nummer noch lesbar (`name` kaputt, `extendedData` heil),
                        # sperrt das Produkt seine Nummer. Ob es Basis- oder Muster-Produkt
                        # war, sagt der kaputte Name nicht — also die ganze Nummer.
                        sperr_num = tcgcsv.product_number(p)
                        if sperr_num:
                            gesperrte_nummern.add(sperr_num)
                        elif tcgcsv.nummer_unlesbar(p):
                            nummer_unlesbar_verworfen = True
                        continue
                    num = tcgcsv.product_number(p)
                    if not num and tcgcsv.nummer_unlesbar(p):
                        # #163: ein Produkt MIT Number-Eintrag, aus dem keine Nummer wird
                        # (true, 1.0, "", Leerraum …; nicht null, nicht Text wie TG01): kein Sealed, kein Fund
                        # für irgendeine Nummer — wie ein verworfenes Produkt mit unlesbarer
                        # Nummer behandeln und nicht als Sealed durchwinken.
                        nummer_unlesbar_verworfen = True
                        continue
                    if not num:
                        # NUR echte Sealed (Number-Feld fehlt ganz) — Karten mit
                        # nicht-numerischer Nummer (TG01/…, SVP001) sind KEINE
                        # Sealed-Produkte (Panel-Fund #46).
                        if (tcgcsv.is_sealed_product(p)
                                and p.get("productId") is not None and p.get("name")):
                            sealed_products.append(p)
                        continue
                    slots = num_to_slots.setdefault(num, {})
                    pattern = tcgcsv.product_pattern(p)
                    if pattern:
                        slots.setdefault(pattern, p)
                        continue
                    prev = slots.get("base")
                    if prev is None or ("(" in str(prev.get("name") or "")
                                        and "(" not in str(p.get("name") or "")):
                        slots["base"] = p
                except Exception as exc:  # noqa: BLE001 — ein Produkt darf das Set nicht kippen
                    log.warning("TCGplayer-Übernahme %s: Produkt fällt weg: %r", region, exc)
            price_rows = await tcgcsv.get_prices(category, gid)
            # #163: ein Preissatz mit unlesbarer Kennung macht „kein Treffer" unbelegt.
            preise_unleserlich = tcgcsv.preissatz_unleserlich(price_rows)
            touched = False
            # #156: Zähler erst nach dem Commit zu den Läufen addiert.
            set_prices = set_images = set_sealed_neu = 0
            sealed_im_set: dict[int, SealedCatalog] = {}
            for card_id, local_id in rows:
                lid = local_id or ""
                # Führende Nullen weg, wie product_number es tut („009" → „9",
                # „000" → „0"). Nur echte ASCII-Ziffern: „²".isdigit() ist True.
                # #137: ohne int() — das warf ab 4301 Stellen, und das Set fiel
                # bei jedem Lauf aus dem Preis-Abgleich.
                key = (lid.lstrip("0") or "0") if (lid.isascii() and lid.isdigit()) else lid
                slots = num_to_slots.get(key)
                if not slots:
                    continue
                # NUR das Basisprodukt liefert Bild/Name/Basispreis — ein
                # Muster-only-Treffer darf nicht zur Basis werden (sonst landet
                # das Pokéball-BILD als Kartenbild und der Muster-$ als
                # Normalpreis, Panel-Fund). Muster-Spalten laufen separat.
                p = slots.get("base")
                pid = p.get("productId") if p else None
                # #156 NA2 (R1): EINE Karte ist ein Savepoint — scheitert ihr Schreiben
                # (aus welchem Grund auch immer), fällt sie weg, nicht das Set.
                k_images = k_prices = 0
                k_touched = False
                try:
                    with db.begin_nested():
                        if p is not None:
                            # Bild: atomar NUR wo noch keins steht (Race-Schutz gegen ein
                            # zwischenzeitlich geschriebenes TCGdex-Bild, #41 Slice 1).
                            img = tcgcsv.hires_image_url(p)
                            if img:
                                res = db.execute(
                                    update(TcgdexCatalog)
                                    .where(TcgdexCatalog.card_id == card_id,
                                           TcgdexCatalog.image_url.is_(None))
                                    .values(image_url=img, image_source="tcgplayer")
                                    .execution_options(synchronize_session=False)
                                )
                                if res.rowcount:
                                    k_images += 1
                                    k_touched = True
                        vals: dict = {}
                        if p is not None:
                            # EN-Name (nur falls fehlend, via COALESCE) + Basispreis.
                            # Nummern-Suffix („… - 032/063") aus dem Produktnamen
                            # schneiden — landet sonst als Kartenname im UI (v1.7.3).
                            name = text_aus_fremddaten(tcgcsv.clean_card_name(p.get("name")))
                            if name:
                                vals["name_en"] = func.coalesce(TcgdexCatalog.name_en, name)
                        # $-Stand der Karte als GANZES (#156 NA1/NA2): Ein Stempel deckt nur,
                        # was im selben Zug geschrieben wird — bei vorhandenen Preisdaten der
                        # Gruppe werden ALLE fünf $-Spalten aus derselben Quelle geschrieben
                        # (found-or-NULL, #63). Ist irgendein $-Wert, den die Quelle liefert,
                        # unbrauchbar (kaputt, nicht „fehlt"), bleibt der alte Stand der Karte
                        # vollständig (alle $-Spalten UND der Stempel). Ein Nullpreis (0,
                        # unter einem Cent) heißt „kein Preis" = fehlt, nicht kaputt.
                        usd_vals: dict = {}
                        usd_kaputt = False

                        def _usd(spalte, roh):
                            nonlocal usd_kaputt
                            if roh is not None and ist_nullpreis(roh):
                                roh = None
                            if roh is not None:
                                wert = preis_aus_fremddaten(roh, f"{card_id} {spalte}")
                                if wert is None:
                                    usd_kaputt = True
                                roh = wert
                            usd_vals[spalte] = roh

                        # Liegen Preisdaten der Gruppe vor, sind die $-Spalten AUTHORITATIV
                        # (found-or-NULL) — sonst hielte der gemeinsame Zeitstempel einen
                        # verschwundenen Preis ewig frisch (Panel-Fund). Ohne Preisdaten
                        # (Ausfall) nichts anfassen.
                        # #156 NA3: Eine productId, die kein brauchbarer Schlüssel ist (NaN,
                        # Liste, über int4, bool, fehlend), trifft keinen Preissatz — das ist
                        # NICHT „kein Preis", sondern „Quelle unbrauchbar": der alte $-Stand
                        # bleibt samt Stempel (kaputt ≠ fehlt).
                        if p is not None and tcgcsv.produkt_id(pid) is None:
                            usd_kaputt = True
                        # #163: Ein verworfenes Produkt dieser Nummer sperrt den $-Stand
                        # der Karte als GANZES (alle fünf Spalten + Stempel). Der Stempel
                        # gilt für alle $-Spalten zugleich (NA2 R4) — schriebe ein heiles
                        # Muster-Produkt allein seinen Preis, hielte der frische Stempel die
                        # alten Basis-/Holo-Preise für aktuell. Das Muster-Produkt schreibt
                        # wieder, sobald das verworfene Produkt der Nummer wieder heil ist.
                        if key in gesperrte_nummern:
                            usd_kaputt = True
                        # Verworfenes Produkt mit unlesbarer Nummer: nur Nummern mit heiler
                        # Basis schreiben normal (ein Muster-Produkt allein reicht nicht).
                        if nummer_unlesbar_verworfen and p is None:
                            usd_kaputt = True
                        sp_pid_kaputt = any(
                            slots.get(n_) is not None and tcgcsv.produkt_id(slots[n_].get("productId")) is None
                            for n_ in ("pokeball", "masterball"))
                        if sp_pid_kaputt:
                            usd_kaputt = True
                        if price_rows:
                            # #163: kaputter `subTypeName` → die Zuordnung Normal/Holo/Reverse
                            # ist unsicher („sonst der erste Satz" nähme den Holo-Preis als
                            # Normalpreis): der $-Stand der Karte bleibt ganz stehen. Ebenso
                            # eine Karte OHNE Treffer neben einem unlesbaren Preissatz.
                            slot_pids = [pid] + [slots[n_].get("productId") for n_ in ("pokeball", "masterball")
                                                 if slots.get(n_) is not None]
                            if any(tcgcsv.subtyp_unsicher(price_rows, x) for x in slot_pids):
                                usd_kaputt = True
                            if preise_unleserlich:
                                if p is not None and tcgcsv.market_usd_for(price_rows, pid) is None:
                                    usd_kaputt = True
                                for n_ in ("pokeball", "masterball"):
                                    sp_ = slots.get(n_)
                                    if sp_ is not None and tcgcsv.market_usd_for(
                                            price_rows, sp_.get("productId")) is None:
                                        usd_kaputt = True
                            _usd("price_usd", tcgcsv.market_usd_for(price_rows, pid)
                                 if p is not None else None)
                            _usd("price_usd_holo", tcgcsv.usd_for_subtype(
                                price_rows, pid, "Holofoil") if pid is not None else None)
                            _usd("price_usd_reverse", tcgcsv.usd_for_subtype(
                                price_rows, pid, "Reverse Holofoil") if pid is not None else None)
                            for slot_name, col in (("pokeball", "price_usd_pokeball"),
                                                   ("masterball", "price_usd_masterball")):
                                sp = slots.get(slot_name)
                                _usd(col, tcgcsv.market_usd_for(price_rows, sp.get("productId"))
                                     if sp is not None else None)
                        if not usd_kaputt:
                            vals.update(usd_vals)
                        if any(k.startswith("price_usd") for k in vals):
                            vals["price_usd_updated"] = stamp  # Stand gilt für alle $-Spalten
                        if vals:
                            res_k = db.execute(
                                update(TcgdexCatalog)
                                .where(TcgdexCatalog.card_id == card_id)
                                .values(**vals)
                                .execution_options(synchronize_session=False)
                            )
                            if "price_usd" in vals and vals["price_usd"] is not None and res_k.rowcount:
                                k_prices += 1  # nur, wenn das Update eine Zeile mit Preis traf
                            k_touched = True
                except Exception as exc:  # noqa: BLE001 — eine Karte darf das Set nicht kippen
                    log.warning("TCGplayer-Übernahme %s: Karte %r fällt weg: %r", region, card_id, exc)
                    continue
                set_images += k_images
                set_prices += k_prices
                touched = touched or k_touched
            karten_touched = touched
            # Sealed-Katalog (#46): Produkte ohne Nummer upserten — echte
            # Produkte für den Picker, mit CDN-Bild + täglichem Marktpreis.
            for sp in sealed_products:
                # #137: productId füllt den Primärschlüssel (integer) — ein Wert
                # über int4 (oder kein Ganzzahlwert) sprengte das Schreiben und
                # mit dem Rollback die Preise des ganzen Sets. Solche Produkte
                # überspringen; 0 ist kein verknüpfbares Produkt (sealed.py).
                roh_id = sp.get("productId")
                spid = int4_aus_fremddaten(roh_id)
                if not spid:
                    continue
                # #156 NA1: Name ist Fremdtext (NUL sprengt den Commit des Sets) —
                # dieses Produkt fällt weg, nicht das Set.
                name_s = text_aus_fremddaten(str(sp["name"]).strip())
                if not name_s:
                    continue
                # Dieselbe Kennung zweimal im Set („15900031" und 15900031): EIN
                # Eintrag — `db.get` sieht die noch nicht geschriebene Zeile nicht
                # (autoflush aus), das zweite `add` gäbe eine UniqueViolation.
                # #156 NA2 (R1): ein Sealed-Produkt ist ein Savepoint.
                neu_s = False
                try:
                    with db.begin_nested():
                        row_s = sealed_im_set.get(spid) or db.get(SealedCatalog, spid)
                        if row_s is None:
                            row_s = SealedCatalog(product_id=spid, region=region, name=name_s)
                            db.add(row_s)
                            neu_s = True
                        row_s.region = region
                        row_s.set_code = set_code
                        row_s.set_id = set_id
                        row_s.name = name_s
                        img_s = tcgcsv.hires_image_url(sp)
                        if img_s:
                            row_s.image_url = img_s
                        # Preissätze mit der Kennung suchen, auf beiden Seiten als Ganzzahl
                        # gelesen (#163: Text „123" und Zahl 123 sind dieselbe Kennung).
                        # Nullpreis = kein Preis; kaputt (auch ein kaputter `subTypeName`)
                        # = alter Preis und Stempel bleiben.
                        roh_s = (None if tcgcsv.subtyp_unsicher(price_rows, roh_id)
                                 else tcgcsv.market_usd_for(price_rows, roh_id))
                        usd_s = (None if ist_nullpreis(roh_s)
                                 else preis_aus_fremddaten(roh_s, f"sealed {spid}"))
                        if usd_s is not None:
                            row_s.price_usd = usd_s
                            row_s.price_usd_updated = stamp
                        db.flush()
                except Exception as exc:  # noqa: BLE001 — ein Produkt darf das Set nicht kippen
                    log.warning("TCGplayer-Übernahme %s: Sealed %r fällt weg: %r", region, spid, exc)
                    sealed_im_set.pop(spid, None)
                    continue
                sealed_im_set[spid] = row_s
                set_sealed_neu += 1 if neu_s else 0
                touched = True
            if touched:
                db.commit()
                # nur, was auch geschrieben wurde (#156)
                prices += set_prices
                images += set_images
                sealed_neu += set_sealed_neu
            if karten_touched:
                # Abdeckungs-Kennzahl zählt nur KARTEN-Treffer — reine
                # Sealed-Schreiber würden sie sonst aufblähen (Panel-Fund).
                sets_done += 1
        except Exception as exc:  # noqa: BLE001 — ein Set darf den Lauf nicht kippen
            db.rollback()
            log.warning("TCGplayer-Übernahme %s: Set %s/%s fehlgeschlagen: %s",
                        region, set_code, set_id, exc)

    # Abdeckung sichtbar machen (Panel-Fund M1): ungematchte Sets sind sonst
    # eine unsichtbare Lücke.
    log.info("TCGplayer-Übernahme %s: %d Bilder, %d Preise, %d neue Sealed — "
             "%d/%d Sets gematcht, %d als unplausibel verworfen.",
             region, images, prices, sealed_neu, sets_done, len(by_set), rejected)
    return {"images": images, "prices": prices, "sets": sets_done}


def _catalog_lang(region: Optional[str]) -> str:
    """Regionssprache für den TCGdex-Kartenabruf: west → „en", sonst die
    Region selbst (z. B. „ja"). So werden JP-Karten korrekt japanisch geladen."""
    return "en" if (region or "west") == "west" else region


async def enrich_catalog(db: Session, limit: int = 500) -> dict:
    """Holt Volldetails (Illustrator/Rarity/dexId/Varianten) für N noch nicht
    angereicherte Karten — je Karte in ihrer Regionssprache (#33-Folge)."""
    rows = db.scalars(
        select(TcgdexCatalog).where(TcgdexCatalog.enriched == False).limit(limit)  # noqa: E712
    ).all()
    if not rows:
        # `failed` MUSS auch hier stehen: Wer den Schlüssel liest, bekäme sonst
        # ausgerechnet auf dem haeufigsten Pfad einen KeyError (Panel-Fund).
        return {"enriched": 0, "failed": 0, "remaining": 0}

    sem = asyncio.Semaphore(_CONC)
    data: dict[str, object] = {}

    fehler: list[str] = []

    async def one(cid: str, region: Optional[str]):
        async with sem:
            try:
                tc = await tcgdex.get_card(cid, _catalog_lang(region))
            except Exception as exc:  # noqa: BLE001 — #75: eine kaputte Karte darf den Schwung nicht kippen
                # tcgdex.get_card fängt HTTP/404/Nicht-200/kaputtes JSON ab, aber
                # NICHT die Schema-Prüfung dahinter: Eine 200-Antwort, die nicht
                # zum Modell passt, wirft. Ohne diesen Fang reißt sie über
                # asyncio.gather den GANZEN Schwung mit, bevor irgendetwas
                # geschrieben ist — und der nächste Lauf zieht dieselben Zeilen.
                log.warning("Katalog-Enrichment: %s fehlgeschlagen: %s", cid, exc)
                fehler.append(cid)
                return
        if tc:
            data[cid] = tc

    await asyncio.gather(*(one(r.card_id, r.region) for r in rows))

    n = 0
    for cid, tc in data.items():
        row = db.get(TcgdexCatalog, cid)
        if row:
            # #156 NA2 (R1): eine Zeile ist ein Savepoint — scheitert sie beim
            # Schreiben, bleibt sie `enriched=False` (nächster Lauf holt sie
            # wieder), der Schub läuft weiter.
            try:
                with db.begin_nested():
                    _apply_full(row, tc)
                    db.flush()
            except Exception as exc:  # noqa: BLE001
                log.warning("Katalog-Enrichment: %s fällt beim Schreiben weg: %r", cid, exc)
                fehler.append(cid)
                continue
            n += 1
    db.commit()
    remaining = db.scalar(
        select(func.count()).select_from(TcgdexCatalog).where(TcgdexCatalog.enriched == False)  # noqa: E712
    ) or 0
    # Fehlzahl mitloggen und zurückgeben: Ein systematischer Schema-Bruch der
    # Quelle wäre sonst unsichtbar — der Lauf meldete brav „0 angereichert".
    log.info("Katalog-Enrichment: %d angereichert, %d fehlgeschlagen, %d verbleibend.",
             n, len(fehler), remaining)
    return {"enriched": n, "failed": len(fehler), "remaining": int(remaining)}


async def refresh_catalog_eur(db: Session, limit: int = 500) -> dict:
    """Rollierender €-Repass (#66): _apply_full schreibt price_eur/price_eur_updated
    bei der Erstanreicherung (enrich_catalog/on-demand) — diese Funktion sieht bei
    bereits angereicherten Zeilen rollierend erneut nach.

    NUR der €-Preis (Panel-Fund BLOCKER 1): $ hat mit dem TCGCSV-Weg
    (fill_region_from_tcgplayer) einen eigenen, reicheren täglichen Auffrischer,
    der zusätzlich die Varianten-Spalten (price_usd_holo/_reverse/_pokeball/
    _masterball) pflegt und price_usd_updated als GEMEINSAMEN Datenstand für
    alle $-Spalten führt (Kommentar „Stand gilt für alle $-Spalten" weiter
    unten in dieser Datei). Dieser Repass sieht die Varianten nie — würde er
    price_usd/price_usd_updated mitschreiben, verbürgte er Werte, die er nie
    geprüft hat, und der Frische-Riegel _usd_stand_frisch (pricing.py) hielte
    eingefrorene TCGCSV-Varianten nach einem TCGCSV-Ausfall fälschlich für
    frisch — genau der Schutz, den der Panel-Fund bei #63 dort dokumentiert.

    Sortiert nach dem EIGENEN price_eur_checked-Stempel (NICHT price_eur_updated —
    das ist der Quell-Stand und würde bei unveränderten Quellwerten denselben
    Wert zurückschreiben, die Zeile stünde beim nächsten Lauf wieder vorne:
    Hunger-Effekt für alle anderen). NULLS FIRST, dann card_id als stabiler
    Tiebreaker.

    Zwei kurze Transaktionen statt einer langen (Panel-Fund WICHTIG 5): Die
    Auswahl liest nur card_id+region und schließt ihre Transaktion sofort. Die
    TCGdex-Abrufe (bis zu `limit` Karten, ~10 parallel) können Minuten dauern —
    eine währenddessen offene Transaktion hielte einer zeitgleich startenden
    Light-Migration (ACCESS EXCLUSIVE) den Weg zu, dieselbe Lock-Klasse wie in
    docs/agents/lehren.md §2, nur diesmal in Produktion statt im Test.

    Schreibt ausschließlich price_eur/price_eur_updated + den Stempel — enriched,
    Bild, Rarity, Illustrator, Varianten, $-Preise bleiben unangetastet. Bei
    Quellenausfall/leerem Ergebnis bleibt ein vorhandener Preis stehen (lieber
    kein Update als ein stiller Wechsel der Bezugsgröße); liefert die Quelle
    einen Preis OHNE Datenstand, bleibt der vorhandene Stempel stehen statt auf
    NULL zu fallen (Panel-Fund WICHTIG 4 — ein Preis ohne Datum darf den
    Datenstand nicht löschen). price_eur_checked rückt für JEDE tatsächlich
    besuchte Zeile vor — auch bei Ausfall, leerem Ergebnis oder wenn eine
    einzelne Karte beim Parsen wirft (abgefangen und wie ein Ausfall behandelt,
    Panel-Fund BLOCKER 2 — sonst reißt eine einzige kaputte Karte den ganzen
    Schwung mit, bevor gestempelt wird, und die deterministische Auswahl zieht
    beim nächsten Lauf dieselbe Karte wieder: Dauerstillstand).

    Zwischen Auswahl und Schreiben liegen die Netzabrufe (Sekunden bis
    Minuten) — in dieser Zeit kann ein anderer Schreiber die Zeile löschen
    oder ihr `enriched` auf False setzen (z. B. ein Reset). Die Schreibschleife
    liest deshalb jede Zeile per PK neu und überspringt sie in beiden Fällen,
    ohne den fremden (ggf. frischeren) Stand zu überschreiben; `visited`/
    `updated` zählen nur, was WIRKLICH geschrieben wurde, nicht die
    ursprüngliche Auswahlgröße. `updated` heißt „Preis aus der Quelle
    übernommen", nicht zwingend „Preis hat sich geändert" — liefert die Quelle
    denselben Wert erneut, zählt das mit.

    Die Aufruferin muss ihre eigene, noch nicht committete Arbeit auf `db` VOR
    diesem Aufruf abgeschlossen haben: Das frühe commit() nach der Auswahl
    committet sie mit. Das ist AUSLÖSBAR — die frühere Entwarnung („enrich_catalog
    läuft davor und committet selbst") gilt nicht, weil enrich_catalog auf dem
    Leerpfad gar nicht committet, also gerade im angestrebten Dauerzustand des
    Katalogs. Der Nachtlauf rollt deshalb nach einem gescheiterten Schritt
    ausdrücklich zurück (cron.py)."""
    auswahl = db.execute(
        select(TcgdexCatalog.card_id, TcgdexCatalog.region)
        .where(TcgdexCatalog.enriched == True)  # noqa: E712
        .order_by(TcgdexCatalog.price_eur_checked.nulls_first(), TcgdexCatalog.card_id)
        .limit(limit)
    ).all()
    db.commit()  # Lese-Transaktion sofort schließen (Panel-Fund WICHTIG 5, s. Docstring)
    if not auswahl:
        return {"visited": 0, "updated": 0, "never_checked": 0, "oldest_checked": None}

    sem = asyncio.Semaphore(_CONC)
    data: dict[str, object] = {}

    async def one(cid: str, region: Optional[str]):
        async with sem:
            try:
                tc = await tcgdex.get_card(cid, _catalog_lang(region))
            except Exception as exc:  # noqa: BLE001 — eine kaputte Karte darf den Lauf nicht kippen (Panel-Fund BLOCKER 2)
                log.warning("Katalog-€-Repass: %s fehlgeschlagen: %s", cid, exc)
                tc = None
        data[cid] = tc  # auch None (Ausfall/404/Parse-Fehler) — jede besuchte Zeile bekommt den Stempel

    await asyncio.gather(*(one(cid, region) for cid, region in auswahl))

    now = datetime.utcnow()
    updated = 0
    visited = 0
    for cid, _region in auswahl:
        row = db.get(TcgdexCatalog, cid)  # neue, kurze Schreib-Transaktion (Panel-Fund WICHTIG 5)
        # Panel-Fund (Nacharbeit-Runde 3): zwischen Auswahl und Schreiben liegen
        # die Netzabrufe — ein anderer Schreiber kann die Zeile in dieser Zeit
        # gelöscht oder ihr enriched auf False gesetzt haben (z. B. ein Reset).
        # Beides übergehen wir, statt einen fremden (ggf. frischeren) Stand zu
        # überschreiben — und zählen es NICHT als besucht/aktualisiert.
        if row is None or not row.enriched:
            continue
        visited += 1
        tc = data.get(cid)
        try:
            with db.begin_nested():   # #156 NA2 (R1): eine Zeile ist ein Savepoint
                if tc is not None:
                    pr = catalog_prices(tc.pricing)
                    if pr["eur"] is not None:
                        row.price_eur = pr["eur"]
                        if pr["eur_updated"] is not None:
                            row.price_eur_updated = pr["eur_updated"]
                        updated += 1
                row.price_eur_checked = now
                db.flush()
        except Exception as exc:  # noqa: BLE001
            log.warning("Katalog-€-Repass: %s fällt beim Schreiben weg: %r", cid, exc)

    # SessionLocal läuft mit autoflush=False (Panel-Fund KLEIN 6, database.py) —
    # ohne den expliziten flush sähen die folgenden Abfragen die obigen
    # Zuweisungen noch nicht. VOR dem commit, damit die Funktion nie mit einer
    # offenen Transaktion zurückkehrt (dieselbe Lehre wie oben, nur am Ende).
    db.flush()
    never_checked = db.scalar(
        select(func.count()).select_from(TcgdexCatalog)
        .where(TcgdexCatalog.enriched == True, TcgdexCatalog.price_eur_checked.is_(None))  # noqa: E712
    ) or 0
    oldest = db.scalar(
        select(func.min(TcgdexCatalog.price_eur_checked))
        .where(TcgdexCatalog.enriched == True)  # noqa: E712
    )
    db.commit()

    log.info("Katalog-€-Repass: %d besucht, %d mit €-Preis aus der Quelle, %d noch nie geprüft, "
              "ältester verbleibender Stempel %s.",
              visited, updated, never_checked, oldest)
    return {
        "visited": visited,
        "updated": updated,
        "never_checked": int(never_checked),
        "oldest_checked": oldest.isoformat() if oldest else None,
    }


async def _build_card_from_catalog(db: Session, row: TcgdexCatalog) -> dict:
    """Karten-Felder aus einem Katalog-Eintrag (lädt bei Bedarf Volldetails nach)."""
    if not row.enriched:
        tc = await tcgdex.get_card(row.card_id, _catalog_lang(row.region))
        if tc:
            _apply_full(row, tc)
            db.commit()
    set_edition = None
    if row.set_name and row.set_code:
        set_edition = f"{row.set_name} ({row.set_code})"
    elif row.set_code:
        set_edition = row.set_code
    return {
        "kartenname": row.name or row.name_en or row.card_id,
        "englischer_name": row.name_en,
        "pokedex_nr": row.dex_id,
        "set_edition": set_edition,
        "karten_nr": row.local_id,
        "seltenheit": _map_rarity(row.rarity),
        "tcgdex_card_id": row.card_id,
        "set_id": row.set_id,
        "dex_id": row.dex_id,
        "illustrator": row.illustrator,
        "bild_karte_url": row.image_url if tcgdex.is_allowed_image_url(row.image_url) else None,
    }


def _resolve_card_attrs(
    db: Session,
    *,
    sprache: Optional[str] = None,
    zustand: Optional[str] = None,
    folierung: Optional[str] = None,
    erste_edition: Optional[bool] = None,
) -> dict:
    """Anlege-Attribute einer Katalog-Übernahme. Nicht mitgegebene Felder fallen
    auf die Einstellungs-Defaults (default_language/default_condition) zurück
    statt hart „DE" (#27). Folierung/1st Edition haben keine Einstellung — sie
    kommen aus dem Formular (Default „Normal"/false), sonst leer."""
    lang = sprache or get_setting(db, "default_language") or "DE"
    cond = zustand if zustand not in (None, "") else get_setting(db, "default_condition")
    return {
        "sprache": lang,
        "zustand": cond or None,
        "folierung": folierung or None,
        "erste_edition": bool(erste_edition),
    }


async def add_to_wishlist(
    db: Session,
    card_id: str,
    prioritaet: Optional[str] = None,
    *,
    sprache: Optional[str] = None,
    zustand: Optional[str] = None,
    folierung: Optional[str] = None,
    erste_edition: Optional[bool] = None,
) -> Optional[int]:
    row = db.get(TcgdexCatalog, card_id)
    if not row:
        return None
    fields = await _build_card_from_catalog(db, row)
    attrs = _resolve_card_attrs(
        db, sprache=sprache, zustand=zustand, folierung=folierung, erste_edition=erste_edition,
    )
    card = PokemonCard(**fields, **attrs, besessen=False, wunschliste=True, prioritaet=prioritaet)
    db.add(card)
    db.commit()
    db.refresh(card)
    return card.id


async def add_to_collection(
    db: Session,
    card_id: str,
    collection_id: int,
    *,
    sprache: Optional[str] = None,
    zustand: Optional[str] = None,
    folierung: Optional[str] = None,
    erste_edition: Optional[bool] = None,
    background_tasks: Optional[BackgroundTasks] = None,
) -> Optional[int]:
    row = db.get(TcgdexCatalog, card_id)
    if not row:
        return None
    coll = db.get(Collection, collection_id)
    if not coll:
        return None
    fields = await _build_card_from_catalog(db, row)
    attrs = _resolve_card_attrs(
        db, sprache=sprache, zustand=zustand, folierung=folierung, erste_edition=erste_edition,
    )
    # Domain-Service: Platzhalter-Adoption + Auto-im_pokedex + Bild-Fetch (Issue #4)
    card = create_owned_card(
        db, {**fields, **attrs},
        background_tasks=background_tasks, commit=False,
    )
    # Echten freien Slot vergeben statt None — sonst würde die Binder-Anzeige
    # beim nächsten Laden kompaktieren und bestehende Karten verschieben (#30).
    position = next_free_position(db, collection_id)
    db.execute(collection_cards.insert().values(collection_id=collection_id, card_id=card.id, position=position))
    db.commit()
    db.refresh(card)
    return card.id
