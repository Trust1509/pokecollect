from pydantic import BaseModel, Field, field_validator

from app.schemas._validators import require_passwort, require_utf8
from app.services.passwort import PASSWORT_MAX_BYTES


class LoginRequest(BaseModel):
    username: str
    # #130: Grenze wie passlib (4096 Bytes); max_length zählt Zeichen und macht
    # sie im OpenAPI-Schema sichtbar, die Bytes prüft require_passwort. Die
    # Ablehnung kommt aus dem Schema, also VOR dem Namensvergleich — sie
    # verrät nicht, ob der Name stimmt.
    password: str = Field(max_length=PASSWORT_MAX_BYTES)

    # #117: nicht kodierbares Passwort → 422 statt 500 aus bcrypt
    _v_utf8 = field_validator("*", mode="before")(require_utf8)
    # #130: zu langes Passwort → 422 statt 500 aus passlib (PasswordSizeError)
    _v_passwort = field_validator("password")(require_passwort)


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int
