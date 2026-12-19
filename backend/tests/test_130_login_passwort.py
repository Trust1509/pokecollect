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
import os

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

# Markanter Wert für die Echo-Tests: kommt in keiner Meldung von selbst vor.
# Der Wert wiederholt die Marke lückenlos, also enthält jedes Stück ab 23
# Zeichen sie ganz, ebenso Anfang und Ende ab 12 Zeichen — ein gekürztes Echo
# (`v[:20]`, `v[-20:]`) fällt genauso auf wie das ganze Passwort.
MARKE = "Echo130" + EURO + "Kz7Q"                # 12 Zeichen, 14 Bytes
MARKE_BYTES_ZU_LANG = MARKE * 293                # 3516 Zeichen, 4102 Bytes: require_passwort
MARKE_ZEICHEN_ZU_LANG = MARKE * 342              # 4104 Zeichen: max_length
MARKE_FALSCH = MARKE + "-falsch"                 # gültig, nur falsch

# Meldungen der API, die zu Recht in einer Antwort stehen: Fenster, die darin
# vorkommen, sind kein Echo (MARKE_FALSCH endet auf "-falsch", die Antwort
# "Aktuelles Passwort falsch" trägt das Wort selbst).
ERLAUBTE_MELDUNGEN = ("Aktuelles Passwort falsch",)
MIN_ECHO_TEIL = 6                             # #131: kürzestes Teilstück, das _kein_echo noch sucht


def _post_json(c, pfad, daten):
    # Körper selbst kodieren: so geht genau dieser Text über die Leitung.
    return c.post(pfad, content=json.dumps(daten), headers={"Content-Type": "application/json"})


def _kein_echo(r, abgelehnt, probe=None):
    """
    Die Antwort enthält den abgelehnten Wert nicht (Panel #135). Ohne diese
    Prüfung bliebe grün, wenn `require_passwort` den Wert in die Meldung
    schriebe oder der 422-Handler in `main.py` `input` wieder durchließe.
    `probe` ist das gesuchte Stück, sonst die ersten 16 Zeichen des Werts.
    Geprüft wird der Rohtext UND der dekodierte Körper: Ein `\\u`-Escape im
    JSON versteckte Nicht-ASCII-Zeichen sonst vor der Suche im Rohtext.
    Gesucht wird die Probe UND jedes Fenster von MIN_ECHO_TEIL Zeichen aus dem
    tatsächlich GESENDETEN Wert `abgelehnt` (#131, Nacharbeit 1): Ein gekürztes
    Echo (etwa `v[:11]` gegen die zwölf Zeichen der Marke) wird rot, ebenso
    eines über die Wiederholungsnaht der gesendeten Marke (`(MARKE*293)[8:14]`).
    Fenster werden dedupliziert (eine periodische Probe hat nur wenige). GRENZE: Stücke unter MIN_ECHO_TEIL Zeichen bleiben ungeprüft —
    kürzere Treffer wären von Zufallstext (Fehlermeldungen) nicht zu trennen.
    """
    probe = abgelehnt[:16] if probe is None else probe
    teile = {probe}
    for quelle in (abgelehnt, probe):
        n = min(MIN_ECHO_TEIL, len(quelle))
        teile.update(quelle[i:i + n] for i in range(len(quelle) - n + 1))
    teile = {t for t in teile if t == probe or not any(t in m for m in ERLAUBTE_MELDUNGEN)}
    dekodiert = json.dumps(r.json(), ensure_ascii=False)
    for teil in sorted(teile):
        assert teil not in r.text, f"abgelehnter Wert steht in der Antwort (Status {r.status_code})"
        assert teil not in dekodiert, f"abgelehnter Wert steht im Antwortkörper (Status {r.status_code})"


def _feld_abgelehnt(r, feld, abgelehnt):
    """422 aus dem SCHEMA für genau dieses Feld — ohne den abgelehnten Wert in der Antwort."""
    assert r.status_code == 422, r.text
    detail = r.json()["detail"]
    assert isinstance(detail, list), r.text
    assert ["body", feld] in [f["loc"] for f in detail], r.text
    _kein_echo(r, abgelehnt)


# --- Passwortwechsel ----------------------------------------------------------


@pytest.mark.parametrize("zu_lang", ZU_LANG, ids=ZU_LANG_IDS)
def test_passwortwechsel_zu_langes_aktuelles_passwort_422(client, zu_lang):
    r = _post_json(client, "/api/v1/settings/change-password",
                   {"current_password": zu_lang, "new_password": "neues-passwort-130"})
    _feld_abgelehnt(r, "current_password", zu_lang)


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


def _hash_setzen(wert):
    from app.database import SessionLocal
    from app.models.setting import AppSetting

    with SessionLocal() as db:
        zeile = db.get(AppSetting, "app_password_hash")
        if zeile is None:
            db.add(AppSetting(key="app_password_hash", value=wert))
        else:
            zeile.value = wert
        db.commit()


@pytest.mark.parametrize("zu_lang", ZU_LANG, ids=ZU_LANG_IDS)
def test_passwortwechsel_zu_langes_neues_passwort_bei_richtigem_alten(client, test_password, zu_lang):
    # Mit dem RICHTIGEN alten Passwort, sonst endete der Aufruf schon an dessen
    # Prüfung (400), und das Hashen des neuen bliebe unbewacht (#119-Muster).
    vorher = _gespeicherter_hash()
    try:
        r = _post_json(client, "/api/v1/settings/change-password",
                       {"current_password": test_password, "new_password": zu_lang})
        _feld_abgelehnt(r, "new_password", zu_lang)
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
    _feld_abgelehnt(r, "password", zu_lang)


@pytest.mark.parametrize(
    "passwort, status",
    [(ZU_LANG_ASCII, 422), (ZU_LANG_MEHRBYTE, 422), ("falsch-130", 401), (AN_DER_GRENZE_MEHRBYTE, 401)],
    ids=["ascii-4097", "ae-4098-bytes", "falsch-normal", "ae-4096-bytes"],
)
def test_login_status_und_koerper_verraten_den_namen_nicht(anon_client, passwort, status):
    # Vorher: 401 bei falschem, 500 bei richtigem Namen. Jetzt muss die Antwort
    # für beide Namen dieselbe sein — Status UND Körper, für übergroße wie für
    # gewöhnlich falsche Passwörter. Zum dritten Kanal, der Antwortzeit, zeigen
    # die Spion-Tests weiter unten nur, dass auch bei falschem Namen bcrypt gegen
    # den gespeicherten Hash prüft und der Name über compare_digest entscheidet;
    # gemessen wird die Zeit nicht.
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
    # Zählen allein reicht nicht (Panel #135): Prüfte der Login bei falschem
    # Namen gegen einen billigen Platzhalter-Hash (etwa bcrypt mit rounds=4),
    # liefe verify genau einmal, und der Zeitunterschied wäre trotzdem da.
    # Deshalb hält der Spion das Hash-Argument fest: Bei falschem und bei
    # richtigem Namen muss es derselbe GESPEICHERTE Hash sein — er trägt auch
    # den Kostenfaktor ($2b$12$…).
    # Der Test setzt dafür einen eigenen Hash in die Datenbank, verschieden vom
    # Hash aus der Umgebung: So hängt das Ergebnis nicht am Zustand, den
    # frühere Tests hinterlassen, und ein Login, der die Datenbank übergeht,
    # fällt ebenfalls auf.
    # GRENZE: Der Test zeigt, DASS und WOGEGEN geprüft wird, nicht, dass die
    # Zeiten gleich sind (eine Zeitmessung wäre auf einem geteilten Rechner
    # unzuverlässig).
    gespeichert = CryptContext(schemes=["bcrypt"]).hash("db-passwort-130")
    assert gespeichert != os.environ["APP_PASSWORD_HASH"]
    hash_argumente = []
    original = CryptContext.verify

    def merkend(self, secret, hash, *args, **kwargs):
        hash_argumente.append(hash)
        return original(self, secret, hash, *args, **kwargs)

    vorher = _gespeicherter_hash()
    _hash_setzen(gespeichert)
    try:
        monkeypatch.setattr(CryptContext, "verify", merkend)
        je_name = {}
        for name in ("niemand-130", "admin"):
            hash_argumente.clear()
            r = _post_json(anon_client, "/api/v1/auth/login", {"username": name, "password": "falsch-130"})
            assert r.status_code == 401, r.text
            je_name[name] = list(hash_argumente)
    finally:
        _hash_zuruecksetzen(vorher)
    assert len(je_name["niemand-130"]) == 1, "Passwort wurde bei falschem Namen nicht genau einmal geprüft"
    assert je_name["niemand-130"] == je_name["admin"] == [gespeichert], (
        "bei falschem Namen nicht gegen den gespeicherten Hash geprüft"
    )


def test_login_vergleicht_den_namen_ueber_compare_digest(anon_client, monkeypatch):
    # Ein gewöhnliches `==` bricht beim ersten abweichenden Zeichen ab; seine
    # Laufzeit verrät, wie lang das gemeinsame Anfangsstück mit dem echten Namen
    # ist. Ohne diesen Test ließe es sich zurücktauschen, und alles bliebe grün.
    # Der Spion sitzt auf beiden Schreibweisen (`hmac.compare_digest(...)` und
    # `from hmac import compare_digest` im Login-Modul) und nimmt den Namen in
    # jeder Argument-Reihenfolge — eine gleichwertige Umformulierung soll keinen
    # falschen Alarm geben.
    # GRENZEN: Der Test zeigt, DASS der Name über compare_digest läuft. Dass
    # dessen Ergebnis die Entscheidung trägt, zeigt
    # test_login_entscheidet_mit_dem_ergebnis_von_compare_digest. Ein
    # zusätzliches `==`, das nur mitläuft und die Entscheidung nicht beeinflusst,
    # bleibt in beiden Tests grün, obwohl seine Laufzeit dasselbe verriete. Dass die
    # Laufzeit von compare_digest nicht vom Inhalt abhängt, ist eine Zusage der
    # Bibliothek, keine Messung hier. Ein anderer Weg zum selben Vergleich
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


@pytest.mark.parametrize(
    "name, gefaelscht, erwartet",
    [("admin", False, 401), ("niemand-130", True, 200)],
    ids=["richtiger-name-gilt-als-ungleich", "falscher-name-gilt-als-gleich"],
)
def test_login_entscheidet_mit_dem_ergebnis_von_compare_digest(
    anon_client, test_password, monkeypatch, name, gefaelscht, erwartet,
):
    # Panel #135: Der Spion oben belegt den Aufruf, nicht die Entscheidung. Hier
    # liefert compare_digest für GENAU den Namensvergleich (Name aus der Anfrage
    # gegen den eingestellten Namen, in beiden Reihenfolgen) ein gefälschtes
    # Ergebnis; jeder andere Aufruf bekommt das echte. Mit richtigem Passwort
    # muss die Antwort dem gefälschten Ergebnis folgen:
    # - richtiger Name gilt als ungleich → 401. Rot bei `compare_digest(...) or
    #   ==` und bei einem Aufruf, dessen Ergebnis niemand liest.
    # - falscher Name gilt als gleich → 200. Rot bei `compare_digest(...) and
    #   ==` und bei `==` neben einem Vergleich, der den Anfrage-Namen nicht sieht.
    # Die Gegenprobe ohne Fälschung zeigt, dass die Zugangsdaten selbst stimmen.
    import hmac

    import app.api.v1.auth as auth_api

    gegenprobe = _post_json(anon_client, "/api/v1/auth/login", {"username": "admin", "password": test_password})
    assert gegenprobe.status_code == 200, gegenprobe.text

    original = hmac.compare_digest
    namenspaar = sorted([name.encode("utf-8"), b"admin"])
    namensvergleiche = []

    def _als_bytes(wert):
        return wert.encode("utf-8") if isinstance(wert, str) else bytes(wert)

    def faelschend(a, b):
        if sorted([_als_bytes(a), _als_bytes(b)]) == namenspaar:
            namensvergleiche.append((a, b))
            return gefaelscht
        return original(a, b)

    monkeypatch.setattr(hmac, "compare_digest", faelschend)
    monkeypatch.setattr(auth_api, "compare_digest", faelschend, raising=False)
    r = _post_json(anon_client, "/api/v1/auth/login", {"username": name, "password": test_password})
    assert namensvergleiche, "Name nicht über compare_digest verglichen"
    assert r.status_code == erwartet, r.text
    if erwartet == 401:
        assert r.json() == {"detail": "Ungültige Anmeldedaten"}


# --- Kein Passwort-Echo ---------------------------------------------------------
# Panel #135: Der 422-Handler in main.py nimmt `input` und `ctx` aus der Antwort
# (#117); dass auch keine MELDUNG den Wert enthält, sagte bisher nur der Code.
# `_feld_abgelehnt` prüft das für die gleichförmigen Werte oben; hier mit einem
# markanten Wert, auch für die Antworten 401 und 400.


@pytest.mark.parametrize("name", ["admin", "niemand-130"], ids=["richtiger-name", "falscher-name"])
@pytest.mark.parametrize(
    "passwort, status",
    [(MARKE_BYTES_ZU_LANG, 422), (MARKE_ZEICHEN_ZU_LANG, 422), (MARKE_FALSCH, 401)],
    ids=["bytes-zu-lang", "zeichen-zu-lang", "falsch"],
)
def test_login_antwort_enthaelt_das_passwort_nicht(anon_client, name, passwort, status):
    r = _post_json(anon_client, "/api/v1/auth/login", {"username": name, "password": passwort})
    assert r.status_code == status, r.text
    _kein_echo(r, passwort, probe=MARKE)


@pytest.mark.parametrize(
    "passwort, status",
    [(MARKE_BYTES_ZU_LANG, 422), (MARKE_ZEICHEN_ZU_LANG, 422), (MARKE_FALSCH, 400)],
    ids=["bytes-zu-lang", "zeichen-zu-lang", "falsch"],
)
def test_passwortwechsel_antwort_enthaelt_das_aktuelle_passwort_nicht(client, passwort, status):
    # Aufräumen auch hier: Prüfte eine Regression das aktuelle Passwort nicht
    # mehr, wäre sonst das neue gespeichert, und spätere Tests fielen als
    # Folgefehler an der falschen Stelle rot.
    vorher = _gespeicherter_hash()
    try:
        r = _post_json(client, "/api/v1/settings/change-password",
                       {"current_password": passwort, "new_password": "neues-passwort-130"})
        assert r.status_code == status, r.text
        _kein_echo(r, passwort, probe=MARKE)
    finally:
        if _gespeicherter_hash() != vorher:
            _hash_zuruecksetzen(vorher)


@pytest.mark.parametrize("passwort", [MARKE_BYTES_ZU_LANG, MARKE_ZEICHEN_ZU_LANG],
                         ids=["bytes-zu-lang", "zeichen-zu-lang"])
def test_passwortwechsel_antwort_enthaelt_das_neue_passwort_nicht(client, test_password, passwort):
    # Mit dem RICHTIGEN alten Passwort — sonst endete der Aufruf schon an dessen
    # Prüfung, und der Weg des neuen Passworts bliebe ungeprüft.
    vorher = _gespeicherter_hash()
    try:
        r = _post_json(client, "/api/v1/settings/change-password",
                       {"current_password": test_password, "new_password": passwort})
        assert r.status_code == 422, r.text
        _kein_echo(r, passwort, probe=MARKE)
    finally:
        if _gespeicherter_hash() != vorher:
            _hash_zuruecksetzen(vorher)


class _Antwort:
    """Minimale Antwort-Attrappe für die Selbstprobe von `_kein_echo`."""

    status_code = 422

    def __init__(self, text):
        self.text = text

    def json(self):
        return {"detail": [{"msg": self.text}]}


@pytest.mark.parametrize("laenge", [len(MARKE), len(MARKE) - 1, MIN_ECHO_TEIL])
def test_kein_echo_erkennt_auch_ein_gekuerztes_echo(laenge):
    # #131: Vor der Schärfung blieb ein Echo kürzer als die Probe grün.
    with pytest.raises(AssertionError):
        _kein_echo(_Antwort("Fehler: " + MARKE[:laenge] + "…"), MARKE, probe=MARKE)
    with pytest.raises(AssertionError):
        _kein_echo(_Antwort("Fehler: " + MARKE[-laenge:]), MARKE, probe=MARKE)


@pytest.mark.parametrize("von", [8, 9, 11])
def test_kein_echo_erkennt_ein_echo_ueber_die_wiederholungsnaht(von):
    # Gesendet wird MARKE * 293; ein Stück über die Naht (Zeichen 12) liegt in
    # keiner einzelnen Marke. Nach Nacharbeit 1 aus dem GESENDETEN Wert gebildet.
    gesendet = MARKE * 293
    with pytest.raises(AssertionError):
        _kein_echo(_Antwort("Fehler: " + gesendet[von:von + MIN_ECHO_TEIL]), gesendet, probe=MARKE)


def test_kein_echo_laesst_eine_saubere_antwort_durch():
    _kein_echo(_Antwort("String should have at most 4096 characters"), MARKE, probe=MARKE)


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
