"""
#150: Ein Restore behält das aktuell gültige Passwort (Owner-Entscheid 18.12.2026).

Vorher spielte `/data/restore` `app_settings` samt `app_password_hash` ein: Ein
älteres Backup machte ein älteres Passwort wieder gültig, und fehlte der Eintrag
im Backup, galt wieder das Passwort aus der Umgebung. Jetzt:
- ein Hash im Backup wird verworfen, der aktuelle Eintrag (oder sein Fehlen)
  bleibt genau wie vor dem Restore;
- das Backup enthält den Hash gar nicht mehr (Export);
- alle übrigen Einstellungen kommen weiter aus dem Backup;
- Login und Passwortwechsel leiten den gültigen Hash gleich ab (leerer Eintrag
  oder nur Leerraum = kein Eintrag → Umgebung).

Alles über die echten Endpunkte (`/data/backup`, `/data/restore`, Login).
Passwörter sind erfunden; das Umgebungs-Passwort ist `test_password` (conftest).

Testdaten erfunden.
"""

import io
import json
import zipfile

import pytest

ALT = "aktuelles-passwort-150"
BACKUP_PW = "backup-passwort-150"
NEU = "neues-passwort-150"
FALSCH = "falsch-150"
KONTROLLE = "kontrolle_150"


# ── Hilfen ───────────────────────────────────────────────────────────────────

def _hash(klartext: str) -> str:
    from app.services.passwort import passwort_hashen

    return passwort_hashen(klartext)


def _lesen(key):
    from app.database import SessionLocal
    from app.models.setting import AppSetting

    with SessionLocal() as db:
        zeile = db.get(AppSetting, key)
        return None if zeile is None else zeile.value


def _setzen(key, wert):
    """wert=None löscht die Zeile."""
    from app.database import SessionLocal
    from app.models.setting import AppSetting

    with SessionLocal() as db:
        zeile = db.get(AppSetting, key)
        if wert is None:
            if zeile is not None:
                db.delete(zeile)
        elif zeile is None:
            db.add(AppSetting(key=key, value=wert))
        else:
            zeile.value = wert
        db.commit()


def _login(client, passwort):
    return client.post("/api/v1/auth/login", json={"username": "admin", "password": passwort}).status_code


def _backup_bauen(client, hash_im_backup, kontrolle="aus-dem-backup", doppelt=False) -> bytes:
    """Echtes Backup holen, dann `app_settings` darin selbst festlegen."""
    r = client.get("/api/v1/data/backup")
    assert r.status_code == 200
    buf = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(r.content)) as zin, zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zout:
        for info in zin.infolist():
            daten = zin.read(info.filename)
            if info.filename == "data.json":
                payload = json.loads(daten)
                zeilen = [{"key": KONTROLLE, "value": kontrolle}]
                if doppelt:
                    zeilen.append({"key": KONTROLLE, "value": "doppelt"})
                if hash_im_backup is not None:
                    zeilen.append({"key": "app_password_hash", "value": hash_im_backup})
                payload["tables"]["app_settings"] = zeilen
                daten = json.dumps(payload).encode("utf-8")
            zout.writestr(info.filename, daten)
    return buf.getvalue()


def _restore(client, zip_bytes):
    return client.post(
        "/api/v1/data/restore",
        files={"file": ("backup.zip", zip_bytes, "application/zip")},
        data={"confirm": "JA_WIRKLICH"},
    )


@pytest.fixture()
def hash_sauber(client):
    """Hash-Eintrag nach dem Test wieder weg (test_auth_enforcement erwartet keinen)."""
    _setzen("app_password_hash", None)
    _setzen(KONTROLLE, None)
    yield
    _setzen("app_password_hash", None)
    _setzen(KONTROLLE, None)


# ── Restore: Matrix Ausgangszustand × Backup ─────────────────────────────────

AUSGANG = {
    # id: (gespeicherter Wert vor dem Restore oder None = Eintrag fehlt, gilt ein eigener Hash?)
    "vorhanden": (lambda: _hash(ALT), True),
    "fehlt": (lambda: None, False),
    "leer": (lambda: "", False),
    "leerraum": (lambda: "  \t ", False),
}


@pytest.mark.parametrize("backup_mit_hash", [True, False], ids=["backup-mit-hash", "backup-ohne-hash"])
@pytest.mark.parametrize("ausgang", list(AUSGANG), ids=list(AUSGANG))
def test_restore_behaelt_das_aktuelle_passwort(client, hash_sauber, test_password, ausgang, backup_mit_hash):
    erzeuger, eigener_hash = AUSGANG[ausgang]
    vorher = erzeuger()
    _setzen("app_password_hash", vorher)
    backup = _backup_bauen(client, _hash(BACKUP_PW) if backup_mit_hash else None)
    _setzen(KONTROLLE, "geaendert-nach-dem-backup")

    r = _restore(client, backup)
    assert r.status_code == 200, r.text

    # Der Eintrag ist genau wie vorher (auch „fehlt“ und „leer“).
    assert _lesen("app_password_hash") == vorher
    # Was wahr bleiben MUSS: das bisher gültige Passwort gilt weiter ...
    if eigener_hash:
        assert _login(client, ALT) == 200
        assert _login(client, test_password) == 401, "Umgebungs-Passwort darf neben dem eigenen Hash nicht gelten"
    else:
        assert _login(client, test_password) == 200
    # ... und das Passwort des Backups gilt nie.
    assert _login(client, BACKUP_PW) == 401
    # Übrige Einstellungen kommen aus dem Backup.
    assert _lesen(KONTROLLE) == "aus-dem-backup"


def test_restore_scheitert_mittendrin_hash_und_einstellungen_unveraendert(client, hash_sauber):
    # Das Backup hat den Schlüssel KONTROLLE doppelt: Der INSERT scheitert NACH dem
    # Leeren von app_settings (IntegrityError → 400). Die Transaktion rollt zurück:
    # Hash und Kontrollwert wie vorher.
    alt_hash = _hash(ALT)
    _setzen("app_password_hash", alt_hash)
    _setzen(KONTROLLE, "vor-dem-restore")
    backup = _backup_bauen(client, _hash(BACKUP_PW), doppelt=True)

    r = _restore(client, backup)
    assert r.status_code == 400, r.text
    assert _lesen("app_password_hash") == alt_hash
    assert _lesen(KONTROLLE) == "vor-dem-restore"
    assert _login(client, ALT) == 200
    assert _login(client, BACKUP_PW) == 401


def test_commit_scheitert_hash_und_einstellungen_unveraendert(client, hash_sauber, monkeypatch):
    # Der Fehler kommt erst beim COMMIT (Muster aus test_129): alles war schon
    # gelöscht und eingespielt — der Rollback muss auch den Hash-Eintrag halten.
    import psycopg2

    from app.database import engine

    class _DeadlockBeimCommit(psycopg2.OperationalError):
        pgcode = "40P01"

    alt_hash = _hash(ALT)
    _setzen("app_password_hash", alt_hash)
    _setzen(KONTROLLE, "vor-dem-restore")
    backup = _backup_bauen(client, _hash(BACKUP_PW))
    original = engine.dialect.do_commit
    gescheitert = []

    def commit_scheitert(dbapi_connection):
        if not gescheitert:
            gescheitert.append(1)
            raise _DeadlockBeimCommit("simuliert: Deadlock beim Commit")
        return original(dbapi_connection)

    monkeypatch.setattr(engine.dialect, "do_commit", commit_scheitert)
    try:
        r = _restore(client, backup)
    finally:
        monkeypatch.setattr(engine.dialect, "do_commit", original)
    assert gescheitert, "Commit-Simulation griff nicht"
    assert r.status_code == 503, r.text
    assert _lesen("app_password_hash") == alt_hash
    assert _lesen(KONTROLLE) == "vor-dem-restore"
    assert _login(client, ALT) == 200


# ── Export ───────────────────────────────────────────────────────────────────

def test_backup_enthaelt_den_hash_nicht(client, hash_sauber):
    # Entscheidung: Der Hash kommt beim Erstellen NICHT ins Backup — in einer
    # Datei, die der Owner herumträgt, hat er nichts verloren, und ein Restore
    # würde ihn ohnehin verwerfen. Andere Einstellungen bleiben drin.
    geheim = _hash(ALT)
    _setzen("app_password_hash", geheim)
    _setzen(KONTROLLE, "im-export")
    r = client.get("/api/v1/data/backup")
    assert r.status_code == 200
    with zipfile.ZipFile(io.BytesIO(r.content)) as z:
        rohtext = z.read("data.json").decode("utf-8")
        zeilen = json.loads(rohtext)["tables"]["app_settings"]
    assert KONTROLLE in [z["key"] for z in zeilen], "übrige Einstellungen müssen im Backup bleiben"
    assert "app_password_hash" not in [z["key"] for z in zeilen]
    assert geheim not in rohtext


# ── Login und Passwortwechsel leiten den Hash gleich ab ──────────────────────

@pytest.mark.parametrize("wert", ["", "   ", "\n\t"], ids=["leer", "leerraum", "tab-umbruch"])
def test_leerer_hash_login_und_wechsel_sind_einig(client, hash_sauber, test_password, wert):
    # Leer / nur Leerraum = kein gültiger Eintrag → die Umgebung gilt, für BEIDE
    # Wege. Vorher: Login 200, Wechsel 400 (leer) bzw. 500 beim Login (Leerraum).
    _setzen("app_password_hash", wert)
    assert _login(client, test_password) == 200
    r = client.post("/api/v1/settings/change-password",
                    json={"current_password": FALSCH, "new_password": NEU})
    assert r.status_code == 400, r.text
    r = client.post("/api/v1/settings/change-password",
                    json={"current_password": test_password, "new_password": NEU})
    assert r.status_code == 200, r.text
    # Danach gilt der neue Hash für beide Wege.
    assert _login(client, NEU) == 200
    assert _login(client, test_password) == 401


def test_gueltiger_hash_hat_vorrang_vor_der_umgebung(client, hash_sauber, test_password):
    # Gegenprobe: ein echter Eintrag gilt für beide Wege, die Umgebung nicht mehr.
    _setzen("app_password_hash", _hash(ALT))
    assert _login(client, ALT) == 200
    assert _login(client, test_password) == 401
    r = client.post("/api/v1/settings/change-password",
                    json={"current_password": test_password, "new_password": NEU})
    assert r.status_code == 400, r.text
    r = client.post("/api/v1/settings/change-password",
                    json={"current_password": ALT, "new_password": NEU})
    assert r.status_code == 200, r.text
