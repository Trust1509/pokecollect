from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database import get_db, run_with_session
from app.models.card import PokemonCard, PreisHistorie
from app.schemas._grenzen import PG_INTEGER_MAX
from app.schemas.card import PreisHistorieResponse, UkPreiseResponse
from app.services import whattrack
from app.services.pricing import refresh_prices_for_cards, refresh_sealed_prices
from app.services.settings import get_setting

router = APIRouter(prefix="/prices", tags=["prices"])


@router.post("/refresh")
async def trigger_price_refresh(
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
):
    ids = list(db.scalars(
        select(PokemonCard.id).where(PokemonCard.besessen == True)  # noqa: E712
    ).all())
    # Eigene Session für den Hintergrund-Job — die Request-Session ist beim
    # Ausführen der BackgroundTask bereits geschlossen.
    background_tasks.add_task(run_with_session, refresh_prices_for_cards, ids)
    # Sealed: Auto-Wert für katalog-verknüpfte Produkte (#46).
    background_tasks.add_task(run_with_session, refresh_sealed_prices)
    return {"message": f"Preisupdate für {len(ids)} Karten gestartet"}


@router.get("/history/{card_id}", response_model=list[PreisHistorieResponse])
def get_price_history(
    card_id: int,
    # #117: negatives oder übergroßes LIMIT scheiterte erst in der Datenbank (500).
    # LIMIT ist in Postgres bigint; die Obergrenze 2^31-1 ist gewählt, nicht
    # vom Spaltentyp erzwungen — mehr Einträge hat keine Karte.
    limit: int = Query(90, ge=0, le=PG_INTEGER_MAX),
    db: Session = Depends(get_db),
):
    if not db.get(PokemonCard, card_id):
        raise HTTPException(status_code=404, detail="Karte nicht gefunden")
    rows = db.scalars(
        select(PreisHistorie)
        .where(PreisHistorie.karte_id == card_id)
        # id als Tiebreak (gleicher Zeitstempel) — sonst könnten Chart und
        # Wert-Label auf verschiedene Einträge zeigen (Panel-Fund v1.8.2).
        .order_by(PreisHistorie.erfasst_am.desc(), PreisHistorie.id.desc())
        .limit(limit)
    ).all()
    return list(reversed(rows))


@router.get("/uk/{card_id}", response_model=UkPreiseResponse)
async def get_uk_prices(card_id: int, db: Session = Depends(get_db)):
    """Britische Preise von WhatTrack zu einer Karte — nur Anzeige, ohne Key aus."""
    card = db.get(PokemonCard, card_id)
    if not card:
        raise HTTPException(status_code=404, detail="Karte nicht gefunden")
    api_key = get_setting(db, whattrack.KEY_EINSTELLUNG).strip()
    if not api_key:
        return UkPreiseResponse(status="off")
    schluessel = whattrack.schluessel_fuer(db, card)
    # Nur gelesen: Verbindung freigeben, bevor auf die fremde Seite gewartet wird.
    db.rollback()
    if schluessel is None:
        return UkPreiseResponse(status="ok")
    try:
        return UkPreiseResponse(status="ok", **await whattrack.preise_fuer(schluessel, api_key))
    except whattrack.WhatTrackFehler as fehler:
        return UkPreiseResponse(status=fehler.grund)
