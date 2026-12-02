"""
#130: Login und Passwortwechsel — übergroßes Passwort 422 statt 500, Name nicht
erratbar.

Befund (aufgefallen im wöchentlichen Security-Scan, #105; nachgestellt mit
Schemathesis 4.34.4, Coverage-Phase): Ein Passwort mit rund 65 000 Zeichen
brachte `POST /settings/change-password` auf 500.
passlib lehnt jedes Passwort über 4096 Bytes (UTF-8) mit `PasswordSizeError`
ab — auch beim bloßen Prüfen —, und nichts fing das ab. Beim Login dieselbe
Klasse, nur versteckt hinter dem Benutzernamen: Der Server antwortete 401 bei
falschem Namen und 500 bei richtigem — ein Orakel für den Namen.

Die Grenze zählt BYTES, nicht Zeichen: 2049 × „ä" sind 2049 Zeichen, aber
4098 Bytes. Eine reine Zeichengrenze im Schema ließe das durch.

Testdaten erfunden; kein Wert stammt aus einem echten Bestand.
"""

import json

import pytest
from passlib.context import CryptContext

# Mehrbyte-Zeichen als Escape geschrieben: So steht am Quelltext eindeutig, welches
# Zeichen gemeint ist und wie viele Bytes es hat — ein Editor oder eine Kopie kann
# es nicht unbemerkt in eine andere Kodierung (oder ein ASCII-Ersatzzeichen) drehen.
AE = "\u00e4"        # „ä", 2 Bytes in UTF-8
EURO = "\u20ac"      # „€", 3 Bytes
GRENZE = 4096        # passlib MAX_PASSWORD_SIZE, in Bytes

ZU_LANG_ASCII = "a" * (GRENZE + 1)            # 4097 Zeichen, 4097 Bytes
ZU_LANG_MEHRBYTE = AE * (GRENZE // 2 + 1)     # 2049 Zeichen, 4098 Bytes
ZU_LANG_EURO = EURO * 1366                    # 1366 Zeichen, 4098 Bytes
RIESIG = "a" * 65_000                         # Größenordnung des Scan-Funds
AN_DER_GRENZE_ASCII = "a" * GRENZE            # 4096 Bytes — noch erlaubt
AN_DER_GRENZE_MEHRBYTE = AE * (GRENZE // 2)   # 4096 Bytes — noch erlaubt

ZU_LANG = [ZU_LANG_ASCII, ZU_LANG_MEHRBYTE, ZU_LANG_EURO, RIESIG]
ZU_LANG_IDS = ["ascii-4097", "ae-4098-bytes", "euro-4098-bytes", "65000"]


def _post_json(c, pfad, daten):
    # Körper selbst kodieren: so geht genau dieser Text über die Leitung.
    return c.post(pfad, content=json.dumps(daten), headers={"Content-Type": "application/json"})


def _feld_abgelehnt(r, feld):
    """422 aus dem SCHEMA für genau dieses Feld — nicht aus einer anderen Ursache."""
    assert r.status_code == 422, r.text
    detail = r.json()["detail"]
    assert isinstance(detail, list), r.text
    assert ["body", feld] in [f["loc"] for f in detail], r.text


# --- Passwortwechsel ----------------------------------------------------------


@pytest.mark.parametrize("zu_lang", ZU_LANG, ids=ZU_LANG_IDS)
def test_passwortwechsel_zu_langes_aktuelles_passwort_422(client, zu_lang):
    r = _post_json(client, "/api/v1/settings/change-password",
                   {"current_password": zu_lang, "new_password": "neues-passwort-130"})
    _feld_abgelehnt(r, "current_password")


@pytest.mark.parametrize("grenzfall", [AN_DER_GRENZE_ASCII, AN_DER_GRENZE_MEHRBYTE],
                         ids=["ascii-4096", "ae-4096-bytes"])
def test_passwortwechsel_aktuelles_an_der_grenze_ist_nur_falsch(client, grenzfall):
    # Gegenprobe: genau 4096 Bytes sind gültig — die Antwort ist das normale
    # „Aktuelles Passwort falsch", keine Schema-Ablehnung.
    r = _post_json(client, "/api/v1/settings/change-password",
                   {"current_password": grenzfall, "new_password": "neues-passwort-130"})
    assert r.status_code == 400, r.text
    assert r.json()["detail"] == "Aktuelles Passwort falsch"


def _gespeicherter_hash():
    from app.database import SessionLocal
    from app.models.setting import AppSetting

    with SessionLocal() as db:
        zeile = db.get(AppSetting, "app_password_hash")
        return zeile.value if zeile else None


def _hash_zuruecksetzen(vorher):
    from app.database import SessionLocal
    from app.models.setting import AppSetting

    with SessionLocal() as db:
        zeile = db.get(AppSetting, "app_password_hash")
        if vorher is None:
            if zeile is not None:
                db.delete(zeile)
        else:
            zeile.value = vorher
        db.commit()


@pytest.mark.parametrize("zu_lang", ZU_LANG, ids=ZU_LANG_IDS)
def test_passwortwechsel_zu_langes_neues_passwort_bei_richtigem_alten(client, test_password, zu_lang):
    # Mit dem RICHTIGEN alten Passwort, sonst endete der Aufruf schon an dessen
    # Prüfung (400), und das Hashen des neuen bliebe unbewacht (#119-Muster).
    vorher = _gespeicherter_hash()
    try:
        r = _post_json(client, "/api/v1/settings/change-password",
                       {"current_password": test_password, "new_password": zu_lang})
        _feld_abgelehnt(r, "new_password")
        assert _gespeicherter_hash() == vorher, "abgelehnter Wechsel darf nichts speichern"
    finally:
        # Gelingt der Wechsel unerwartet, liefen alle späteren Tests mit
        # fremdem Passwort — alten Zustand wiederherstellen.
        if _gespeicherter_hash() != vorher:
            _hash_zuruecksetzen(vorher)


def test_passwortwechsel_netz_hinter_dem_schema_422(client, test_password, monkeypatch):
    # Kommt ein ungültiges neues Passwort am Schema vorbei (künftiges Feld,
    # geänderte Grenze), antwortet der Endpunkt trotzdem 422 und speichert
    # nichts. Der Hasher wird dafür ersetzt — das Schema lässt den Fall sonst
    # nicht durch.
    import app.api.v1.settings as settings_api
    from app.services.passwort import UngueltigesPasswort

    def _lehnt_ab(klartext):
        raise UngueltigesPasswort("Passwort zu lang (Testfall)")

    monkeypatch.setattr(settings_api, "passwort_hashen", _lehnt_ab)
    vorher = _gespeicherter_hash()
    try:
        r = _post_json(client, "/api/v1/settings/change-password",
                       {"current_password": test_password, "new_password": "neues-passwort-130"})
        assert r.status_code == 422, r.text
        assert r.json()["detail"].startswith("Neues Passwort ungültig")
        assert _gespeicherter_hash() == vorher
    finally:
        if _gespeicherter_hash() != vorher:
            _hash_zuruecksetzen(vorher)


def test_openapi_nennt_die_grenze(client):
    # Die Grenze steht im Schema, damit Clients und der wöchentliche Fuzzer sie
    # sehen (Schemathesis erzeugt dann Grenzwerte statt nur Zufallslängen).
    schemas = client.get("/openapi.json").json()["components"]["schemas"]
    assert schemas["LoginRequest"]["properties"]["password"]["maxLength"] == GRENZE
    for feld in ("current_password", "new_password"):
        assert schemas["PasswordChange"]["properties"][feld]["maxLength"] == GRENZE


# --- Login ---------------------------------------------------------------------


@pytest.mark.parametrize("zu_lang", ZU_LANG, ids=ZU_LANG_IDS)
def test_login_zu_langes_passwort_mit_richtigem_namen_422(anon_client, zu_lang):
    # Der versteckte Fall: Nur mit dem richtigen Namen erreichte die Anfrage
    # passlib — Schemathesis riet den Namen nie und sah den 500er deshalb nicht.
    r = _post_json(anon_client, "/api/v1/auth/login", {"username": "admin", "password": zu_lang})
    _feld_abgelehnt(r, "password")


@pytest.mark.parametrize(
    "passwort, status",
    [(ZU_LANG_ASCII, 422), (ZU_LANG_MEHRBYTE, 422), ("falsch-130", 401), (AN_DER_GRENZE_MEHRBYTE, 401)],
    ids=["ascii-4097", "ae-4098-bytes", "falsch-normal", "ae-4096-bytes"],
)
def test_login_status_und_koerper_verraten_den_namen_nicht(anon_client, passwort, status):
    # Vorher: 401 bei falschem, 500 bei richtigem Namen. Jetzt muss die Antwort
    # für beide Namen dieselbe sein — Status UND Körper, für übergroße wie für
    # gewöhnlich falsche Passwörter. Zum dritten Kanal, der Antwortzeit, zeigen
    # die beiden Zähl-Tests weiter unten nur, dass auch bei falschem Namen bcrypt
    # prüft und der Name über compare_digest läuft; gemessen wird die Zeit nicht.
    richtig = _post_json(anon_client, "/api/v1/auth/login", {"username": "admin", "password": passwort})
    falsch = _post_json(anon_client, "/api/v1/auth/login", {"username": "niemand-130", "password": passwort})
    assert (richtig.status_code, richtig.json()) == (falsch.status_code, falsch.json())
    assert richtig.status_code == status, richtig.text


@pytest.mark.parametrize("fremder_name", ["niemand-130", "Admin", "admin ", "adm"],
                         ids=["fremd", "gross", "leerzeichen", "praefix"])
def test_login_falscher_name_mit_richtigem_passwort_401(anon_client, test_password, fremder_name):
    # Der Login entscheidet über BEIDE Teile. Ohne diesen Test ließe sich die
    # Namensbedingung aus der Entscheidung streichen, und die übrigen Tests
    # blieben grün. Die Gegenprobe mit dem richtigen Namen zeigt, dass das
    # Passwort selbst stimmt.
    gegenprobe = _post_json(anon_client, "/api/v1/auth/login", {"username": "admin", "password": test_password})
    assert gegenprobe.status_code == 200, gegenprobe.text
    r = _post_json(anon_client, "/api/v1/auth/login", {"username": fremder_name, "password": test_password})
    assert r.status_code == 401, r.text
    assert r.json() == {"detail": "Ungültige Anmeldedaten"}


@pytest.mark.parametrize("grenzfall", [AN_DER_GRENZE_ASCII, AN_DER_GRENZE_MEHRBYTE],
                         ids=["ascii-4096", "ae-4096-bytes"])
def test_login_an_der_grenze_ist_nur_falsch(anon_client, grenzfall):
    r = _post_json(anon_client, "/api/v1/auth/login", {"username": "admin", "password": grenzfall})
    assert r.status_code == 401, r.text


def test_login_prueft_das_passwort_auch_bei_falschem_namen(anon_client, monkeypatch):
    # Antwortzeit als Rückkanal: Prüfte der Login das Passwort nur bei richtigem
    # Namen, kostete ein falscher Name kein bcrypt (~0,2 s) und wäre an der
    # Antwortzeit erkennbar. Gemessen wird an der Klasse, nicht an einer
    # Instanz — so zählt jeder CryptContext, egal welches Modul ihn hält.
    # GRENZE: Der Test zeigt, DASS geprüft wird, nicht, dass die Zeiten gleich
    # sind (eine Zeitmessung wäre auf einem geteilten Rechner unzuverlässig).
    aufrufe = []
    original = CryptContext.verify

    def zaehlend(self, *args, **kwargs):
        aufrufe.append(1)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(CryptContext, "verify", zaehlend)
    r = _post_json(anon_client, "/api/v1/auth/login", {"username": "niemand-130", "password": "falsch-130"})
    assert r.status_code == 401, r.text
    assert len(aufrufe) == 1, "Passwort wurde bei falschem Namen nicht geprüft"


def test_login_vergleicht_den_namen_ueber_compare_digest(anon_client, monkeypatch):
    # Ein gewöhnliches `==` bricht beim ersten abweichenden Zeichen ab; seine
    # Laufzeit verrät, wie lang das gemeinsame Anfangsstück mit dem echten Namen
    # ist. Ohne diesen Test ließe es sich zurücktauschen, und alles bliebe grün.
    # Der Spion sitzt auf beiden Schreibweisen (`hmac.compare_digest(...)` und
    # `from hmac import compare_digest` im Login-Modul) und nimmt den Namen in
    # jeder Argument-Reihenfolge — eine gleichwertige Umformulierung soll keinen
    # falschen Alarm geben.
    # GRENZEN: Der Test zeigt, DASS der Name über compare_digest läuft, nicht,
    # dass dessen Ergebnis die Entscheidung trägt (ein zusätzliches `==` neben
    # dem Aufruf bliebe hier grün; die Entscheidung selbst prüft
    # test_login_falscher_name_mit_richtigem_passwort_401). Dass die Laufzeit von
    # compare_digest nicht vom Inhalt abhängt, ist eine Zusage der Bibliothek,
    # keine Messung hier. Ein anderer Weg zum selben Vergleich
    # (`secrets.compare_digest`, ein Import unter anderem Namen) macht ihn rot:
    # dann den Spion nachziehen, nicht den Test löschen.
    import hmac

    import app.api.v1.auth as auth_api

    aufrufe = []
    original = hmac.compare_digest

    def zaehlend(a, b):
        aufrufe.append((a, b))
        return original(a, b)

    monkeypatch.setattr(hmac, "compare_digest", zaehlend)
    monkeypatch.setattr(auth_api, "compare_digest", zaehlend, raising=False)
    r = _post_json(anon_client, "/api/v1/auth/login", {"username": "niemand-130", "password": "falsch-130"})
    assert r.status_code == 401, r.text
    assert any(b"niemand-130" in paar for paar in aufrufe), f"Name nicht über compare_digest verglichen: {aufrufe}"


# --- Der gemeinsame Helfer ------------------------------------------------------
# Netz HINTER dem Schema: Auch ein künftiger Aufrufer ohne Schema-Grenze darf
# keinen 500er bekommen. Der Import steht in den Tests, damit die API-Tests oben
# auch ohne den Helfer laufen (Rot-Beweis gegen den alten Stand).


@pytest.mark.parametrize(
    "klartext, gueltig",
    [
        (AN_DER_GRENZE_ASCII, True),
        (AN_DER_GRENZE_MEHRBYTE, True),
        ("", True),
        (ZU_LANG_ASCII, False),
        (ZU_LANG_MEHRBYTE, False),
        (ZU_LANG_EURO, False),
        ("a" + chr(0) + "b", False),
        ("a" + chr(0xD800), False),      # einzelnes Surrogat: nicht kodierbar
    ],
    ids=["ascii-4096", "ae-4096", "leer", "ascii-4097", "ae-4098", "euro-4098", "nul", "surrogat"],
)
def test_helfer_passwort_fehler_kennt_die_grenzen(klartext, gueltig):
    from app.services.passwort import passwort_fehler

    assert (passwort_fehler(klartext) is None) is gueltig


@pytest.mark.parametrize(
    "klartext",
    [ZU_LANG_ASCII, ZU_LANG_MEHRBYTE, RIESIG, "a" + chr(0) + "b", "a" + chr(0xD800)],
    ids=["ascii-4097", "ae-4098", "65000", "nul", "surrogat"],
)
def test_helfer_wirft_nie_bei_ungueltigem_klartext(klartext):
    from app.services.passwort import UngueltigesPasswort, passwort_hashen, passwort_passt

    gespeichert = CryptContext(schemes=["bcrypt"]).hash("irgendein-passwort-130")
    assert passwort_passt(klartext, gespeichert) is False
    with pytest.raises(UngueltigesPasswort):
        passwort_hashen(klartext)


def test_helfer_ohne_gespeicherten_hash_passt_nichts():
    from app.services.passwort import passwort_passt

    assert passwort_passt("egal-130", "") is False


def test_helfer_grenze_passt_zur_bibliothek():
    # Die Grenze des Helfers darf nie über der von passlib liegen — sonst käme
    # der 500er zurück. Und genau an der Grenze muss Hashen UND Prüfen gehen:
    # Wird die Bibliothek getauscht (bcrypt 5 lehnt alles über 72 Bytes ab),
    # wird dieser Test rot, statt dass Passwörter still 500 liefern.
    from passlib.utils import MAX_PASSWORD_SIZE

    from app.services.passwort import PASSWORT_MAX_BYTES, passwort_hashen, passwort_passt

    assert PASSWORT_MAX_BYTES == GRENZE
    assert PASSWORT_MAX_BYTES <= MAX_PASSWORD_SIZE
    for grenzfall in (AN_DER_GRENZE_ASCII, AN_DER_GRENZE_MEHRBYTE):
        gespeichert = passwort_hashen(grenzfall)
        assert passwort_passt(grenzfall, gespeichert) is True
