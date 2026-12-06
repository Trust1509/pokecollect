import hmac
import os
from datetime import datetime, timedelta

from fastapi import APIRouter, HTTPException, status
import jwt

from app.config import settings
from app.schemas.auth import LoginRequest, TokenResponse
from app.services.passwort import passwort_passt

router = APIRouter(prefix="/auth", tags=["auth"])

# Single-User: Zugangsdaten aus Env (APP_USERNAME + APP_PASSWORD_HASH, bcrypt).
# Es gibt KEINEN Default-Hash mehr — ohne konfiguriertes Passwort verweigert
# die App den Start (main.py::_ensure_password_configured, Issue #1).
_USERNAME = os.getenv("APP_USERNAME", "admin")


def _get_password_hash() -> str:
    """DB-Hash hat Vorrang vor der Env-Var (In-App-Passwortwechsel)."""
    try:
        from app.database import SessionLocal
        from app.models.setting import AppSetting
        db = SessionLocal()
        row = db.get(AppSetting, "app_password_hash")
        db.close()
        if row and row.value:
            return row.value
    except Exception:
        pass
    return os.getenv("APP_PASSWORD_HASH", "")


@router.post("/login", response_model=TokenResponse)
def login(data: LoginRequest):
    stored_hash = _get_password_hash()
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

