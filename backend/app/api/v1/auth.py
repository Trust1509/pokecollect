import hmac
import logging
import os
from datetime import datetime, timedelta

from fastapi import APIRouter, HTTPException, status
import jwt
from sqlalchemy.exc import SQLAlchemyError

from app.config import settings
from app.schemas.auth import LoginRequest, TokenResponse
from app.services.passwort import passwort_passt

router = APIRouter(prefix="/auth", tags=["auth"])
logger = logging.getLogger(__name__)

# Single-User: Zugangsdaten aus Env (APP_USERNAME + APP_PASSWORD_HASH, bcrypt).
# Es gibt KEINEN Default-Hash mehr — ohne konfiguriertes Passwort verweigert
# die App den Start (main.py::_ensure_password_configured, Issue #1).
_USERNAME = os.getenv("APP_USERNAME", "admin")


def _get_password_hash() -> str:
    """
    DB-Hash hat Vorrang vor der Env-Var (In-App-Passwortwechsel). Die Env-Var
    gilt nur, wenn in der Datenbank KEIN Hash steht.

    #147: Scheitert die Abfrage, wirft die Funktion — sie fällt NICHT auf die
    Env-Var zurück. Bis #147 tat sie das still: Nach einem Passwortwechsel in
    der App steht dort das ALTE Passwort, und ein kurzer Datenbankfehler machte
    es wieder gültig. Die Session wird auch bei einem Fehler geschlossen (vorher
    blieb ihre Verbindung ausgeliehen, wenn `db.get` warf).
    """
    from app.database import SessionLocal
    from app.models.setting import AppSetting
    db = SessionLocal()
    try:
        row = db.get(AppSetting, "app_password_hash")
    finally:
        db.close()
    if row and row.value:
        return row.value
    return os.getenv("APP_PASSWORD_HASH", "")


@router.post("/login", response_model=TokenResponse)
def login(data: LoginRequest):
    try:
        stored_hash = _get_password_hash()
    except SQLAlchemyError as exc:
        # #147: geschlossen fehlschlagen — ohne den gültigen Hash keine Anmeldung.
        # Für beide Namen gleich, verrät also nichts über den Namen.
        logger.warning("Login: Passwort-Hash nicht lesbar (%s) — 503.", type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Anmeldung gerade nicht möglich — die Datenbank antwortet nicht. Bitte gleich erneut versuchen.",
        ) from None
    # #130: Das Passwort wird IMMER geprüft, auch bei falschem Namen. Vorher
    # erreichte nur der richtige Name passlib — ein übergroßes Passwort gab dann
    # 500 statt 401, und ein falscher Name sparte das bcrypt (~0,2 s): Beides
    # verriet, ob der Name stimmt. Den Namen vergleicht compare_digest aus
    # demselben Grund. surrogatepass: kodieren darf hier nie werfen (das Schema
    # lehnt nicht kodierbare Namen ohnehin ab, require_utf8).
    name_passt = hmac.compare_digest(
        data.username.encode("utf-8", "surrogatepass"),
        _USERNAME.encode("utf-8", "surrogatepass"),
    )
    passwort_ok = passwort_passt(data.password, stored_hash)
    if not (name_passt and passwort_ok):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Ungültige Anmeldedaten",
        )
    expire = datetime.utcnow() + timedelta(minutes=settings.jwt_expire_minutes)
    token = jwt.encode(
        {"sub": data.username, "exp": expire},
        settings.jwt_secret,
        algorithm=settings.jwt_algorithm,
    )
    return TokenResponse(
        access_token=token,
        expires_in=settings.jwt_expire_minutes * 60,
    )

