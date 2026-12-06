"""
#147: Login, wenn der Passwort-Hash nicht aus der Datenbank lesbar ist.

Befund (beim Bau von #147 am Code gelesen): `_get_password_hash` fing JEDE
Ausnahme und fiel auf `APP_PASSWORD_HASH` aus der Umgebung zurück. Nach einem
Passwortwechsel in der App steht dort das ALTE Passwort — ein kurzer
Datenbankfehler machte es wieder gültig. Dazu blieb die Verbindung der Session
ausgeliehen, wenn `db.get` warf (Rest aus #143).

Jetzt: Fehler beim Lesen → 503 für jeden Namen, kein Token; die Session wird
geschlossen. Steht in der Datenbank KEIN Hash, gilt weiter die Umgebung.

Testdaten erfunden.
"""

import pytest
from sqlalchemy.exc import OperationalError


class _Sitzung:
    """Session-Ersatz: `get` wirft wie bei einer verlorenen Verbindung."""

    geschlossen = 0

    def get(self, *args, **kwargs):
        raise OperationalError("SELECT app_settings", {}, Exception("simuliert: Verbindung verloren"))

    def close(self):
        type(self).geschlossen += 1


@pytest.fixture
def datenbank_kaputt(monkeypatch):
    import app.database as database

    _Sitzung.geschlossen = 0
    monkeypatch.setattr(database, "SessionLocal", _Sitzung)
    yield _Sitzung


@pytest.mark.parametrize("name", ["admin", "nicht-admin"])
def test_datenbankfehler_gibt_503_statt_auf_die_umgebung_zurueckzufallen(
        anon_client, test_password, datenbank_kaputt, name):
    # Das Passwort der Umgebung (conftest) würde beim Rückfall passen: vorher 200.
    r = anon_client.post("/api/v1/auth/login", json={"username": name, "password": test_password})
    assert r.status_code == 503, r.text
    assert "access_token" not in r.text
    assert datenbank_kaputt.geschlossen == 1, "Session nach dem Fehler nicht geschlossen"


def test_ohne_hash_in_der_datenbank_gilt_die_umgebung(anon_client, test_password, monkeypatch):
    # Gegenprobe: Kein Eintrag in der Datenbank (frische Installation) → die
    # Umgebung gilt weiter, Anmeldung gelingt.
    import app.database as database

    class _LeereSitzung:
        def get(self, *args, **kwargs):
            return None

        def close(self):
            pass

    monkeypatch.setattr(database, "SessionLocal", _LeereSitzung)
    r = anon_client.post("/api/v1/auth/login", json={"username": "admin", "password": test_password})
    assert r.status_code == 200, r.text
