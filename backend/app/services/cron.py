"""
Tägliche Cron-Jobs:
  - Preisupdate aller besessenen Karten (Stunde aus Setting price_update_hour,
    Default 03:00; Änderung wird nach API-Neustart aktiv)
  - Katalog-Sync + Enrichment (04:00)
"""

import logging

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database import SessionLocal, run_with_session
from app.models.card import PokemonCard
from app.models.setting import AppSetting
from app.services.pricing import refresh_prices_for_cards, refresh_sealed_prices
from app.services.zahlen import einstellung_als_zahl

log = logging.getLogger(__name__)
scheduler = AsyncIOScheduler()


async def _daily_price_update(db: Session):
    enabled_row = db.get(AppSetting, "price_update_enabled")
    if enabled_row and enabled_row.value == "false":
        log.info("Preisupdate deaktiviert – übersprungen.")
        return
    log.info("Starte täglichen Preisupdate …")
    ids = list(db.scalars(
        select(PokemonCard.id).where(PokemonCard.besessen == True)  # noqa: E712
    ).all())
    if ids:
        await refresh_prices_for_cards(db, ids)
    else:
        log.info("Keine besessenen Karten – nichts zu aktualisieren.")
    # Sealed: Auto-Wert für katalog-verknüpfte Produkte (#46).
    await refresh_sealed_prices(db)


async def _daily_catalog_sync(db: Session):
    """Sets + Katalog-Basis aktualisieren, einen Schwung anreichern, die
    €-Preise bereits angereicherter Zeilen rollierend nachsehen (#66) und
    zuletzt den lokalen Bild-Cache in einer Etappe füllen (#43)."""
    from app.services.set_sync import sync_sets
    from app.services.catalog import sync_catalog, enrich_catalog, refresh_catalog_eur
    from app.services.catalog_images import run_catalog_image_cache
    log.info("Starte täglichen Katalog-Sync …")

    # Je Schritt ein eigener Fang (#75): Vorher lagen alle in EINEM try/except —
    # scheiterte die Anreicherung, lief der €-Repass in derselben Nacht gar nicht
    # mehr, obwohl er mit dem Fehler nichts zu tun hat. Gemessen an einer
    # einzelnen kaputten Karte: „€-Repass überhaupt gelaufen = False".
    async def schritt(name: str, coro) -> bool:
        try:
            await coro
            return True
        except Exception as exc:  # noqa: BLE001 — ein Schritt darf die folgenden nicht mitreißen
            log.error("Katalog-Sync, Schritt %s fehlgeschlagen: %s", name, exc)
            # Panel-Fund BLOCKER: Alle Schritte teilen SICH DIESELBE Session.
            # Ohne rollback() steht sie nach einem DB-Fehler auf „aborted", und
            # jeder Folgeschritt scheitert an InFailedSqlTransaction — der Fang
            # hülfe dann nur gegen Fehler, die die Session gar nicht berühren.
            # Schlimmer noch: Ohne rollback() schreibt das commit() des NÄCHSTEN
            # Schritts die halbfertige Arbeit des abgebrochenen mit.
            db.rollback()
            return False

    sets_ok = await schritt("Sets", sync_sets())
    if sets_ok:
        await schritt("Katalog-Basis", sync_catalog(db))
    else:
        # Die Katalog-Basis liest die Set-Metadaten; ohne frische Sets schriebe
        # sie für brandneue Sets NULL-Codes in den Katalog (Panel-Fund KLEIN).
        # Sie heilt in der nächsten Nacht, der halbe Zustand entsteht gar nicht erst.
        log.warning("Katalog-Basis übersprungen — die Sets sind nicht aktuell.")
    await schritt("Anreicherung", enrich_catalog(db, limit=2000))
    # #66: eigenes, kleineres Budget — die Erstanreicherung behält mit 2000
    # Vorrang, aber der €-Repass läuft NEBENHER mit; sonst kämen die schon
    # angereicherten ~11,8k Zeilen erst nach Abschluss der Anreicherung dran.
    await schritt("€-Repass", refresh_catalog_eur(db, limit=1000))
    # #43: eigenes, noch kleineres Budget — ein Bild-Download ist teurer als
    # ein JSON-Preis-Abruf (echter Dateidownload + Schreiben + PIL-Validierung).
    # Lädt nur, wenn die Einstellung catalog_image_cache_level das erlaubt
    # ("urls", der Default, lädt nichts). Panel-Nacharbeit #43: 60/Nacht ergäbe
    # bei Stufe "all" (voller TCGdex-Katalog, NICHT die ~1.025 eigenen Karten
    # aus CLAUDE.md — der €-Repass-Kommentar drei Zeilen weiter oben nennt
    # dafür ~11,8k bereits angereicherte Zeilen) ≈16 Monate bis zum vollen
    # Katalog; 500 ≈2 Monate, ~50 MB/Nacht sequenziell — der €-Repass hat bei
    # vergleichbarem Katalogumfang analog limit=1000, ein Bild-Download ist
    # aber teurer je Zeile (echter Dateidownload statt JSON-Abruf).
    await schritt("Bild-Cache", run_catalog_image_cache(db, limit=500))


def _price_update_hour(db: Session) -> int:
    """Stunde aus dem Setting price_update_hour (0–23), Default 3."""
    try:
        row = db.get(AppSetting, "price_update_hour")
    except Exception as exc:  # DB evtl. noch nicht bereit → Default nutzen
        log.warning("price_update_hour nicht lesbar (%s) – nutze 03:00.", exc)
        return 3
    # #139: DIESELBE Leseroutine wie die Einstellungsseite (zahlen.einstellung_als_zahl),
    # dann auf 0–23 gekappt — vorher las der Zeitplan „+7" oder „1_0" als 3, während
    # die Seite 7 bzw. 10 zeigte. Unlesbar („²", „abc") → 3 mit Warnung.
    if not row or not row.value:
        return 3
    return max(0, min(23, einstellung_als_zahl(row.value, 3)))


async def _price_update_job():
    await run_with_session(_daily_price_update)


async def _catalog_sync_job():
    await run_with_session(_daily_catalog_sync)


def start_scheduler():
    db = SessionLocal()
    try:
        hour = _price_update_hour(db)
    finally:
        db.close()
    scheduler.add_job(_price_update_job, "cron", hour=hour, minute=0)
    scheduler.add_job(_catalog_sync_job, "cron", hour=4, minute=0)
    scheduler.start()
    log.info("Cron-Scheduler gestartet (Preise %02d:00, Katalog 04:00)", hour)
