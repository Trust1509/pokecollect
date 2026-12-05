import logging
import os

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.database import get_db
from app.models.setting import AppSetting
from app.schemas.setting import DEFAULTS, SECRET_KEYS, PasswordChange, SettingsResponse, SettingsUpdate
from app.services.passwort import UngueltigesPasswort, passwort_hashen, passwort_passt
from app.services.zahlen import einstellung_als_zahl

log = logging.getLogger(__name__)
router = APIRouter(prefix="/settings", tags=["settings"])


def _get_all(db: Session) -> dict[str, str]:
    rows = {r.key: r.value for r in db.query(AppSetting).all()}
    return {k: rows.get(k, v) for k, v in DEFAULTS.items()}


def _set(db: Session, key: str, value: str):
    row = db.get(AppSetting, key)
    if row:
        row.value = value
    else:
        db.add(AppSetting(key=key, value=value))


def _int_or(value: str, default: int) -> int:
    """
    Zahl aus einer Einstellung lesen — unlesbare Werte fallen auf den Default
    zurück (#55). Die Tabelle hält alles als Text; lag dort je Müll (Restore
    eines Alt-Backups, manueller DB-Eingriff, ein früherer 500er-Pfad), starb
    sonst JEDER Settings-Aufruf inklusive der Einstellungs-Seite.
    Seit #124 NA2 dieselbe Routine wie der Scan (`zahlen.einstellung_als_zahl`),
    damit Seite und Durchsetzung denselben Wert lesen.
    """
    return einstellung_als_zahl(value, default)


def _mask(value: str) -> str:
    """Maske für Secrets: "•••• " + letzte 4 Zeichen, leer wenn nicht gesetzt."""
    return f"•••• {value[-4:]}" if value else ""


def _to_response(raw: dict[str, str]) -> SettingsResponse:
    # Secrets nie im Klartext ausliefern (Issue #1) — nur gesetzt-Flag + Maske.
    secret_fields: dict[str, bool | str] = {}
    for key in SECRET_KEYS:
        value = raw[key] or ""
        secret_fields[f"{key}_set"] = bool(value)
        secret_fields[f"{key}_masked"] = _mask(value)
    return SettingsResponse(
        placeholder_images_enabled=raw["placeholder_images_enabled"] == "true",
        cards_per_page=_int_or(raw["cards_per_page"], 48),
        default_sort=raw["default_sort"] or "pokedex_nr",
        price_update_enabled=raw["price_update_enabled"] == "true",
        price_update_hour=_int_or(raw["price_update_hour"], 3),
        price_source=raw["price_source"] or "30d_avg",
        default_language=raw["default_language"] or "DE",
        default_condition=raw["default_condition"] or "",
        gemini_model=raw["gemini_model"] or "gemini-2.5-flash",
        gemini_daily_limit=_int_or(raw["gemini_daily_limit"], 0),
        scan_reader_provider=raw["scan_reader_provider"] or "gemini",
        openai_model=raw["openai_model"] or "gpt-4o-mini",
        openrouter_model=raw["openrouter_model"] or "google/gemini-2.5-flash",
        catalog_image_cache_level=raw["catalog_image_cache_level"] or "urls",
        **secret_fields,
    )


@router.get("", response_model=SettingsResponse)
def get_settings(db: Session = Depends(get_db)):
    return _to_response(_get_all(db))


@router.put("", response_model=SettingsResponse)
def update_settings(data: SettingsUpdate, db: Session = Depends(get_db)):
    updates = data.model_dump(exclude_unset=True)
    for key, value in updates.items():
        _set(db, key, str(value).lower() if isinstance(value, bool) else str(value))
    db.commit()
    return _to_response(_get_all(db))


@router.post("/change-password")
def change_password(data: PasswordChange, db: Session = Depends(get_db)):
    stored_hash_row = db.get(AppSetting, "app_password_hash")
    current_hash = (
        stored_hash_row.value if stored_hash_row
        else os.getenv("APP_PASSWORD_HASH", "")
    )
    # #130: passwort_passt/passwort_hashen werfen nie wegen des Klartexts
    # (vorher: PasswordSizeError aus passlib → 500).
    if not passwort_passt(data.current_password, current_hash):
        raise HTTPException(status_code=400, detail="Aktuelles Passwort falsch")
    try:
        new_hash = passwort_hashen(data.new_password)
    except UngueltigesPasswort as exc:
        # Netz hinter dem Schema (PasswordChange lehnt solche Werte schon mit
        # 422 ab). Die Meldung enthält das Passwort nicht.
        raise HTTPException(status_code=422, detail=f"Neues Passwort ungültig: {exc}") from None
    _set(db, "app_password_hash", new_hash)
    db.commit()
    return {"detail": "Passwort geändert"}
