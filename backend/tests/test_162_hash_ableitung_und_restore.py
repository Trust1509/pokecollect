"""
#162: Reste aus #150 — die Hash-Ableitung, der Start-Guard und die Restore-Prüfung.

- Punkt 4: `.strip()` in `aktueller_passwort_hash` (DB-Wert und Umgebung je einzeln):
  ein gültiger Hash mit Rand-Leerraum meldet über den echten Login an.
- Punkt 5 (Owner-Entscheid): Ein nicht leerer, aber ungültiger Hash in der
  Datenbank verweigert den Start — auch bei gesetzter Umgebung. Leer und nur
  Leerraum bleiben „kein Eintrag“.
- Punkt 6: Der Start-Guard in allen Zuständen (Umgebung × Datenbank-Eintrag).
- Punkt 7: `/data/restore` lehnt Nicht-Text-Schlüssel in `app_settings` ab.

Passwörter und Hashes sind erfunden. Hilfen und Fixture kommen aus test_150.
"""

import io
import json
import zipfile

import pytest

from test_150_restore_passwort import (  # noqa: F401 — Fixture hash_sauber + Helfer
    KONTROLLE, _hash, _lesen, _login, _restore, _setzen, hash_sauber,
)

DB_PW = "datenbank-passwort-162"
ENV_PW = "umgebungs-passwort-162"
LEERRAUM = " \t\n"
ZWSP = "\u200b"  # Zero-Width-Space: kein Leerraum für str.strip, aber auch kein Hash


@pytest.fixture()
def env_hash_zurueck(monkeypatch):
    """Der Wrapper-/conftest-Hash der Umgebung wird nach dem Test wiederhergestellt
    (monkeypatch räumt auf, auch wenn der Test ihn ändert)."""
    import os

    monkeypatch.setenv("APP_PASSWORD_HASH", os.environ["APP_PASSWORD_HASH"])
    return monkeypatch


# ── Punkt 4: strip der Hash-Ableitung ────────────────────────────────────────

@pytest.mark.parametrize("rand", [" {} ", "\n{}\n", "\t{}  "], ids=["leerzeichen", "umbruch", "tab"])
def test_db_hash_mit_randleerraum_meldet_an(client, hash_sauber, test_password, rand):
    # Mutant „return zeile.value“ ohne strip: passlib bekäme den Hash samt
    # Leerraum und lehnt ihn ab — Login 401/500 statt 200.
    sauber = _hash(DB_PW)
    _setzen("app_password_hash", rand.format(sauber))
    assert _login(client, DB_PW) == 200
    assert _login(client, test_password) == 401, "die Umgebung darf neben dem DB-Hash nicht gelten"
    from app.database import SessionLocal
    from app.services.passwort import aktueller_passwort_hash

    with SessionLocal() as db:
        assert aktueller_passwort_hash(db) == sauber


@pytest.mark.parametrize("rand", [" {} ", "\n{}\n", "\t{}  "], ids=["leerzeichen", "umbruch", "tab"])
def test_umgebungs_hash_mit_randleerraum_meldet_an(client, hash_sauber, env_hash_zurueck, rand):
    # Mutant „os.getenv(...)“ ohne strip (Eintrag fehlt → Umgebung gilt).
    sauber = _hash(ENV_PW)
    env_hash_zurueck.setenv("APP_PASSWORD_HASH", rand.format(sauber))
    assert _lesen("app_password_hash") is None
    assert _login(client, ENV_PW) == 200
    from app.database import SessionLocal
    from app.services.passwort import aktueller_passwort_hash

    with SessionLocal() as db:
        assert aktueller_passwort_hash(db) == sauber


# ── Punkt 5 + 6: Start-Guard in allen Zuständen ──────────────────────────────

def _guard():
    from app import main

    main._ensure_password_configured()


UNGUELTIG = {
    "kein-hash": "kein-hash",
    "abgeschnitten": "$2b$12$kaputt",
    "zwsp": ZWSP,
}
# Formen, die nur im Rumpf kaputt sind (aus einem echten Hash gebaut, #162 NA1):
# passlib lehnt sie ab oder bcrypt kennt sie nicht, die App startete sonst.
FORMEN_KAPUTT = ["hash-mit-zwsp", "2x", "kosten-00", "kosten-03", "kosten-32", "kosten-99",
                 "vollbreite-ziffern"]


def _db_wert(zustand):
    if zustand == "gueltig":
        return _hash(DB_PW)
    if zustand == "fehlt":
        return None
    if zustand == "leer":
        return ""
    if zustand == "leerraum":
        return LEERRAUM
    rumpf = _hash(DB_PW)[7:]  # nach `$2b$12$`: Salz + Prüfsumme (53 Zeichen)
    return {
        "hash-mit-zwsp": _hash(DB_PW) + ZWSP,
        "2x": "$2x$12$" + rumpf,
        "kosten-00": "$2b$00$" + rumpf,
        "kosten-03": "$2b$03$" + rumpf,
        "kosten-32": "$2b$32$" + rumpf,
        "kosten-99": "$2b$99$" + rumpf,
        "vollbreite-ziffern": "$2b$\uff11\uff12$" + rumpf,  # „１２“ als Kosten
    }.get(zustand) or UNGUELTIG[zustand]


@pytest.mark.parametrize("umgebung", ["gesetzt", "leer", "leerraum"])
@pytest.mark.parametrize("zustand", ["gueltig", "fehlt", "leer", "leerraum"])
def test_start_guard_zustaende_ohne_kaputten_eintrag(client, hash_sauber, env_hash_zurueck,
                                                      umgebung, zustand):
    # Wie bisher (Verhalten festgehalten, #162 Punkt 6): Startet, wenn die
    # Umgebung ODER ein gültiger DB-Eintrag einen Hash liefert. Leer/Leerraum in
    # der Datenbank ist „kein Eintrag“.
    if umgebung == "leer":
        env_hash_zurueck.setenv("APP_PASSWORD_HASH", "")
    elif umgebung == "leerraum":
        env_hash_zurueck.setenv("APP_PASSWORD_HASH", LEERRAUM)
    _setzen("app_password_hash", _db_wert(zustand))
    if umgebung == "gesetzt" or zustand == "gueltig":
        _guard()
    else:
        with pytest.raises(RuntimeError, match="APP_PASSWORD_HASH ist nicht gesetzt"):
            _guard()


@pytest.mark.parametrize("umgebung", ["gesetzt", "leer"])
@pytest.mark.parametrize("zustand", ["kein-hash", "abgeschnitten", "zwsp", *FORMEN_KAPUTT])
def test_start_guard_verweigert_bei_kaputtem_db_hash(client, hash_sauber, env_hash_zurueck,
                                                      umgebung, zustand):
    # Owner-Entscheid (#162 Punkt 5): ein nicht leerer, aber ungültiger Eintrag
    # verweigert den Start — AUCH bei gesetzter Umgebung (der Frühpfad übersprang
    # früher die Datenbank) — mit deutlicher Meldung ohne den Wert.
    if umgebung == "leer":
        env_hash_zurueck.setenv("APP_PASSWORD_HASH", "")
    wert = _db_wert(zustand)
    _setzen("app_password_hash", wert)
    with pytest.raises(RuntimeError, match="Passwort-Hash in der Datenbank ungültig") as fehler:
        _guard()
    text = str(fehler.value)
    assert "app_password_hash" in text
    assert wert.strip() not in text, "der Wert darf nicht in der Meldung stehen"


@pytest.mark.parametrize("rand", [" {} ", "{}\n", "\n\t{}  "], ids=["leerzeichen", "umbruch", "beides"])
def test_start_guard_laesst_gueltigen_hash_mit_randleerraum_starten(client, hash_sauber, env_hash_zurueck,
                                                                     rand):
    # #162 NA1: `strip` im Guard — ohne ihn sperrte der Start eine App aus, deren
    # gültiger DB-Hash Rand-Leerraum trägt. Login mit dem DB-Passwort gelingt.
    env_hash_zurueck.setenv("APP_PASSWORD_HASH", "")
    _setzen("app_password_hash", rand.format(_hash(DB_PW)))
    _guard()
    assert _login(client, DB_PW) == 200


@pytest.mark.parametrize("ident, kosten", [("2a", 4), ("2b", 4), ("2y", 4)])
def test_echte_hashes_in_den_grenzen_starten_und_melden_an(client, hash_sauber, env_hash_zurueck,
                                                             ident, kosten):
    # Kontrolle zur Formprüfung: echte passlib-Hashes aller drei Kennungen mit der
    # kleinsten Kostenstufe (04) starten und melden an.
    from passlib.context import CryptContext

    wert = CryptContext(schemes=["bcrypt"], bcrypt__rounds=kosten, bcrypt__ident=ident).hash(DB_PW)
    assert wert.startswith(f"${ident}$04$")
    env_hash_zurueck.setenv("APP_PASSWORD_HASH", "")
    _setzen("app_password_hash", wert)
    _guard()
    assert _login(client, DB_PW) == 200


@pytest.mark.parametrize("kennung, kosten", [("2a", "31"), ("2b", "31"), ("2y", "31"), ("2b", "04")])
def test_obere_und_untere_kostengrenze_bestehen_die_formpruefung(client, hash_sauber, env_hash_zurueck,
                                                                  kennung, kosten):
    # Kosten 31 rechnet kein Test (2^31 Runden): nur die FORM, der Start prüft nicht `verify`.
    env_hash_zurueck.setenv("APP_PASSWORD_HASH", "")
    _setzen("app_password_hash", f"${kennung}${kosten}$" + _hash(DB_PW)[7:])
    _guard()


def test_start_guard_prueft_den_db_eintrag_auch_bei_gueltigem_eintrag_und_env(client, hash_sauber):
    # Gegenprobe: gültiger Eintrag + gesetzte Umgebung → startet.
    _setzen("app_password_hash", _hash(DB_PW))
    _guard()


@pytest.mark.parametrize("kaputt", ["$2b$12$kaputt", "kein-hash", "$2x$12$" + "a" * 53], ids=["abgeschnitten", "kein-hash", "2x"])
def test_kaputter_eintrag_zur_laufzeit_umgebung_greift_nicht(client, hash_sauber, test_password, caplog, kaputt):
    # Läuft die App trotzdem (Eintrag zur Laufzeit kaputt geschrieben), antwortet
    # der Login 401 wie bei einem falschen Passwort und der Wechsel lehnt wie bei
    # falschem aktuellen Passwort ab (#162 NA1) — KEIN 500 und NIE ein Ausweichen
    # auf die Umgebung (ihr Passwort wird nicht angenommen). Der Wert steht nicht im Log.
    import logging

    caplog.set_level(logging.WARNING)
    _setzen("app_password_hash", kaputt)
    assert _login(client, test_password) == 401
    assert _login(client, DB_PW) == 401
    r = client.post("/api/v1/settings/change-password",
                    json={"current_password": test_password, "new_password": "neu-162-x"})
    assert r.status_code == 400, r.text
    assert _lesen("app_password_hash") == kaputt
    assert any("nicht lesbar" in x.getMessage() for x in caplog.records), "Warnung fehlt"
    assert kaputt not in caplog.text


# ── Punkt 7: Nicht-Text-Schlüssel im Backup ──────────────────────────────────

FESTER_TEXT = "Tabelle 'app_settings' in data.json hat einen Schlüssel, der kein nicht leerer Text ist"


def _backup_mit_einstellungen(client, zeilen) -> bytes:
    r = client.get("/api/v1/data/backup")
    assert r.status_code == 200
    buf = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(r.content)) as zin, zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zout:
        for info in zin.infolist():
            daten = zin.read(info.filename)
            if info.filename == "data.json":
                payload = json.loads(daten)
                payload["tables"]["app_settings"] = zeilen
                daten = json.dumps(payload).encode("utf-8")
            zout.writestr(info.filename, daten)
    return buf.getvalue()


@pytest.mark.parametrize("schluessel", [["x"], 5, True, None, {"a": 1}, ""],
                         ids=["liste", "zahl", "wahrheitswert", "null", "objekt", "leer"])
def test_restore_lehnt_nicht_text_schluessel_ab(client, hash_sauber, schluessel):
    _setzen(KONTROLLE, "vor-dem-restore")
    backup = _backup_mit_einstellungen(client, [
        {"key": KONTROLLE, "value": "aus-dem-backup"},
        {"key": schluessel, "value": "v"},
    ])
    r = _restore(client, backup)
    assert r.status_code == 400, r.text
    assert r.json()["detail"] == FESTER_TEXT
    # Die Prüfung läuft VOR dem Leeren: die Datenbank ist unverändert.
    assert _lesen(KONTROLLE) == "vor-dem-restore"


def test_restore_mit_gueltigem_backup_laeuft_weiter(client, hash_sauber):
    # Kontrolle: nur Text-Schlüssel → Restore läuft, Einstellungen kommen aus dem Backup.
    _setzen(KONTROLLE, "vor-dem-restore")
    backup = _backup_mit_einstellungen(client, [{"key": KONTROLLE, "value": "aus-dem-backup"}])
    r = _restore(client, backup)
    assert r.status_code == 200, r.text
    assert _lesen(KONTROLLE) == "aus-dem-backup"
