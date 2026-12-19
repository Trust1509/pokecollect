"""
Passwörter prüfen und hashen — an EINER Stelle (#130).

passlib liefert für manche Klartexte nicht `False`, sondern wirft — beim
Prüfen genauso wie beim Hashen:

- mehr als 4096 Bytes in UTF-8 (`PasswordSizeError`; die Grenze zählt BYTES,
  nicht Zeichen: 2049 × „ä" sind 4098 Bytes),
- ein NUL-Zeichen (bcrypt),
- nicht als UTF-8 kodierbar (einzelnes Surrogat → `UnicodeEncodeError`).

Ungefangen wurde daraus ein 500 (aufgefallen im wöchentlichen Security-Scan,
#105: rund 65 000 Zeichen an `change-password`; beim Login dieselbe Lücke, nur
hinter dem richtigen Benutzernamen). Die Schemas lehnen solche Eingaben vorher
mit 422 ab (`schemas/_validators.py::require_passwort`, dieselbe Prüfung).
Dieser Helfer ist das Netz dahinter: Ein solcher Klartext kann zu keinem
gespeicherten Hash passen (`passwort_passt` → False), und hashen lässt er sich
nicht (`passwort_hashen` → `UngueltigesPasswort`).

GRENZE: Ein kaputter GESPEICHERTER Hash wirft weiter (`ValueError` aus
passlib). Das ist ein Fehler im Serverzustand, keine ungültige Eingabe, und
bleibt ein 500 mit Traceback im Log.
GRENZE: bcrypt wertet nur die ersten 72 Bytes aus (bcrypt 4.0.1 kürzt still).
Ein längeres Passwort wird angenommen, zählt aber nur bis Byte 72. Bekannt,
nicht Teil von #130; ein Bibliothekstausch (bcrypt 5 wirft ab 73 Bytes) macht
`test_helfer_grenze_passt_zur_bibliothek` rot.
"""

from passlib.context import CryptContext

# Bytes in UTF-8 — der Standardwert von passlib (`passlib.utils.MAX_PASSWORD_SIZE`).
# Fest eingetragen, weil das OpenAPI-Schema daran hängt; der Test
# `test_helfer_grenze_passt_zur_bibliothek` hält ihn an der Bibliothek.
PASSWORT_MAX_BYTES = 4096

_kontext = CryptContext(schemes=["bcrypt"], deprecated="auto")


class UngueltigesPasswort(ValueError):
    """Klartext, den passlib/bcrypt nicht verarbeiten kann. Die Meldung enthält ihn nie."""


def passwort_fehler(klartext: str) -> str | None:
    """Grund, aus dem passlib diesen Klartext ablehnen würde, sonst None."""
    try:
        roh = klartext.encode("utf-8")
    except UnicodeEncodeError:
        return "Passwort enthält ungültige Zeichen (nicht als UTF-8 kodierbar)"
    if b"\x00" in roh:
        return "Passwort enthält ein NUL-Zeichen"
    if len(roh) > PASSWORT_MAX_BYTES:
        return f"Passwort zu lang (höchstens {PASSWORT_MAX_BYTES} Bytes in UTF-8)"
    return None


def passwort_passt(klartext: str, gespeicherter_hash: str) -> bool:
    """True, wenn der Klartext zum gespeicherten Hash passt. Wirft nie wegen des Klartexts."""
    if not gespeicherter_hash or passwort_fehler(klartext) is not None:
        return False
    return _kontext.verify(klartext, gespeicherter_hash)


def passwort_hashen(klartext: str) -> str:
    """bcrypt-Hash des Klartexts; `UngueltigesPasswort`, wenn passlib ihn ablehnen würde."""
    grund = passwort_fehler(klartext)
    if grund is not None:
        raise UngueltigesPasswort(grund)
    return _kontext.hash(klartext)


# Schlüssel der Zeile in `app_settings`, die den per In-App-Wechsel gesetzten
# Hash hält. Backup, Restore, Login und Passwortwechsel benennen sie hierüber.
PASSWORT_HASH_SCHLUESSEL = "app_password_hash"


def aktueller_passwort_hash(db) -> str:
    """
    Der gültige Hash — EINE Ableitung für Login, Passwortwechsel und Start-Guard
    (#150; vorher leitete jede Stelle ihn selbst ab, und ein leerer Eintrag galt
    beim Login als „nicht vorhanden“, beim Wechsel als Hash): ein gespeicherter
    Hash aus der Datenbank, sofern er mehr als Leerraum enthält, sonst die
    Umgebung (APP_PASSWORD_HASH). Leer oder nur Leerraum = kein gültiger Eintrag.
    Liefert "" nur, wenn auch die Umgebung nichts hat; `passwort_passt` lehnt
    dann jedes Passwort ab. Wirft, wenn die Abfrage scheitert (kein stiller
    Rückfall auf die Umgebung, #147).
    """
    import os

    from app.models.setting import AppSetting

    zeile = db.get(AppSetting, PASSWORT_HASH_SCHLUESSEL)
    if zeile is not None and zeile.value and zeile.value.strip():
        return zeile.value.strip()
    return os.getenv("APP_PASSWORD_HASH", "").strip()
