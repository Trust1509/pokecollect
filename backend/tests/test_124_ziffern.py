"""
#124: Ziffern vor int() — `str.isdigit()` ist auch für „²", „①" und andere
Unicode-Ziffern wahr, `int()` lehnt sie ab (ValueError → 500 im Scan, Abbruch
im Katalog-Lauf). Mehr als 4300 Stellen wirft ebenfalls (Pythons Grenze für
die Umwandlung von Text in Zahl), und ein Wert über der int4-Grenze der
Spalte `tcgdex_catalog.local_id_num` sprengt den INSERT.

Geprüft wird jede Stelle, die vorher `isdigit()` → `int()` machte, mit
erfundenen Eingaben. Keine Datenbank, kein Netz.
"""

import asyncio

import httpx
import pytest

from app.services import fremdbild_abruf
from app.services.catalog import _num
from app.services.scan.resolver import _denominator
from app.services.zahlen import INT4_MAX, ganzzahl_aus_text

# Zeichen, die isdigit() wahr machen, aber KEINE Dezimalziffern sind — int() warf.
UNICODE_ZIFFERN = ["²", "¹", "①", "1²", "²1"]
# Dezimalziffern anderer Schriften — int() las sie vorher, und so bleibt es
# (Blind-/Fremdprüfer: die erste Fassung las nur ASCII und änderte das still).
ANDERE_SCHRIFTEN = [("٣", 3), ("३", 3), ("１２", 12), ("١٦٥", 165)]
UEBER_STELLENGRENZE = "9" * 4301


# ── Der Helfer ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("text, erwartet", [
    ("0", 0), ("7", 7), ("007", 7), ("217", 217), ("9" * 4300, int("9" * 4300)), *ANDERE_SCHRIFTEN,
])
def test_dezimalziffern_werden_wie_von_int_gelesen(text, erwartet):
    assert ganzzahl_aus_text(text) == erwartet == int(text)


@pytest.mark.parametrize("text", [None, "", " ", "-1", "+1", "1.0", "1 2", " 7", "7 ", "1_000", "0x1F",
                                  *UNICODE_ZIFFERN, UEBER_STELLENGRENZE])
def test_alles_andere_ist_none(text):
    assert ganzzahl_aus_text(text) is None


def test_obergrenze_ist_eingeschlossen():
    assert ganzzahl_aus_text(str(INT4_MAX), max_wert=INT4_MAX) == INT4_MAX
    assert ganzzahl_aus_text(str(INT4_MAX + 1), max_wert=INT4_MAX) is None
    assert ganzzahl_aus_text("0" * 50 + "5", max_wert=INT4_MAX) == 5, "führende Nullen zählen nicht gegen die Grenze"


def test_int4_max_ist_die_postgres_grenze():
    assert INT4_MAX == 2**31 - 1


# ── Scan: Nenner der Sammelnummer ────────────────────────────────────────────


@pytest.mark.parametrize("nummer", [f"1/{z}" for z in UNICODE_ZIFFERN] + ["/²", "1¹/165x", "1/" + UEBER_STELLENGRENZE])
def test_denominator_stuerzt_nicht_ab_und_verwirft(nummer):
    assert _denominator(nummer) is None


@pytest.mark.parametrize("nummer, erwartet", [("113/217", 217), ("247/217", 217), ("001/ 091 ", 91), ("1¹/165", 165),
                                              ("1/١٦٥", 165), ("1/１６５", 165)])
def test_denominator_liest_dezimalen_nenner(nummer, erwartet):
    assert _denominator(nummer) == erwartet


# ── Katalog: numerische localId ──────────────────────────────────────────────


@pytest.mark.parametrize("local_id", [*UNICODE_ZIFFERN, UEBER_STELLENGRENZE, str(INT4_MAX + 1), "TG01", "", None])
def test_num_verwirft_was_nicht_in_die_spalte_passt(local_id):
    assert _num(local_id) is None


@pytest.mark.parametrize("local_id, erwartet", [("7", 7), ("007", 7), (str(INT4_MAX), INT4_MAX), *ANDERE_SCHRIFTEN])
def test_num_liest_dezimalziffern(local_id, erwartet):
    assert _num(local_id) == erwartet


# ── Zeitplan: Stunde des Preis-Updates ───────────────────────────────────────


class _Zeile:
    def __init__(self, wert):
        self.value = wert


class _Db:
    def __init__(self, wert):
        self.wert = wert

    def get(self, _modell, _schluessel):
        return _Zeile(self.wert)


@pytest.mark.parametrize("wert, erwartet", [("7", 7), (" 07 ", 7), ("23", 23), ("99", 23), ("0", 0), ("١٢", 12)])
def test_preis_stunde_liest_dezimalziffern(wert, erwartet):
    from app.services.cron import _price_update_hour

    assert _price_update_hour(_Db(wert)) == erwartet


def test_preis_stunde_ohne_zeile_ist_3():
    from app.services.cron import _price_update_hour

    class _Leer:
        def get(self, _modell, _schluessel):
            return None

    assert _price_update_hour(_Leer()) == 3


def test_preis_stunde_db_nicht_bereit_ist_3_mit_warnung(caplog):
    # Der Fehlerzweig (DB noch nicht bereit) muss 3 liefern, nicht mit einer
    # unbelegten Zeile weiterlaufen (Blindprüfer: Mutant `return 3` → `pass`).
    from app.services.cron import _price_update_hour

    class _Kaputt:
        def get(self, _modell, _schluessel):
            raise RuntimeError("simuliert: DB nicht bereit")

    with caplog.at_level("WARNING"):
        assert _price_update_hour(_Kaputt()) == 3
    assert "nicht lesbar" in caplog.text


# ── Scan: Tageslimit für Gemini ──────────────────────────────────────────────


@pytest.mark.parametrize("wert, erwartet", [("0", 0), ("25", 25), (" 25 ", 25), ("+25", 25), ("1_000", 1000), ("²", 0), ("abc", 0), ("-5", 0),
                                            (UEBER_STELLENGRENZE, 0), ("", 0)])
def test_gemini_tageslimit_wirft_nie(wert, erwartet):
    # Vorher int(...) ohne Fang: ein Wert aus einem Alt-Backup gab 500 bei jedem
    # Scan (Fremdprüfer). Unlesbar → 0 = unbegrenzt, wie die Einstellungsseite.
    from app.api.v1.scan import gemini_tageslimit

    assert gemini_tageslimit(_Db(wert)) == erwartet


@pytest.mark.parametrize("wert", ["²", "①", UEBER_STELLENGRENZE, "abc", ""])
def test_preis_stunde_unlesbar_faellt_auf_3_ohne_ausnahme(wert, caplog):
    # Vorher: „²".isdigit() war wahr, int() warf, der breite Fang mit dem
    # Kommentar „DB evtl. noch nicht bereit" griff — irreführend (#134 Punkt 2).
    from app.services.cron import _price_update_hour

    with caplog.at_level("WARNING"):
        assert _price_update_hour(_Db(wert)) == 3
    assert "nicht lesbar" not in caplog.text, "unlesbarer Wert lief durch den Fang für eine nicht bereite DB"


# ── Fremdbild: Content-Length aus fremder Antwort ────────────────────────────


@pytest.fixture()
def antwort(monkeypatch):
    """Eine einzige gefälschte Antwort für bild_holen, ohne Netz."""
    echt = httpx.AsyncClient
    zustand = {}

    def client(**optionen):
        return echt(transport=httpx.MockTransport(lambda request: zustand["antwort"]), **optionen)

    monkeypatch.setattr(fremdbild_abruf.httpx, "AsyncClient", client)

    def setzen(r):
        zustand["antwort"] = r

    return setzen


def _holen():
    return asyncio.run(fremdbild_abruf.bild_holen("https://beispiel.invalid/bild.png", erlaubt=lambda _url: True))


@pytest.mark.parametrize("laenge", ["²", "①", UEBER_STELLENGRENZE])
def test_content_length_mit_fremden_ziffern_wird_ignoriert(antwort, laenge):
    # EINHEITSTEST der Kopfprüfung in bild_holen — NICHT der Weg eines echten
    # Servers: Dort lehnt h11 (httpx/httpcore) einen solchen Kopf schon vorher
    # mit RemoteProtocolError ab (vom Blindprüfer mit einem echten TCP-Server
    # gemessen, h11 0.16.0). h11 ist seit #146 in der Sperrdatei fest (h11==0.16.0,
    # requirements.txt); diese Prüfung hält auch ohne h11s Schutz (#134 Punkt 3).
    # Vorher: isdigit() wahr, int() warf ValueError statt AbrufFehler. Jetzt:
    # unlesbarer Kopf → ignoriert, die Daten kommen; die Größe begrenzt der Strom.
    # Kopf als Bytes (UTF-8) — httpx nimmt einen str-Kopf nur in ASCII an.
    kopf = [(b"content-type", b"image/png"), (b"content-length", laenge.encode("utf-8"))]
    assert httpx.Response(200, headers=kopf).headers.get("content-length") == laenge, \
        "der Kopf kommt nicht als derselbe Text beim Abruf an — Test prüfte sonst etwas anderes"
    antwort(httpx.Response(200, headers=kopf, content=b"\x89PNG-129"))
    assert _holen() == b"\x89PNG-129"


def test_content_length_genau_an_der_grenze_wird_angenommen(antwort):
    # Grenze eingeschlossen (Blindprüfer: `>` → `>=` blieb sonst in test_124 grün).
    from app.services.card_images import _MAX_UPLOAD_BYTES

    antwort(httpx.Response(200, headers={"content-type": "image/png", "content-length": str(_MAX_UPLOAD_BYTES)},
                           content=b"\x89PNG-129"))
    assert _holen() == b"\x89PNG-129"


def test_content_length_eins_ueber_der_grenze_wird_abgelehnt(antwort):
    from app.services.card_images import _MAX_UPLOAD_BYTES

    antwort(httpx.Response(200, headers={"content-type": "image/png", "content-length": str(_MAX_UPLOAD_BYTES + 1)},
                           content=b"\x89PNG-129"))
    with pytest.raises(fremdbild_abruf.AbrufFehler, match="laut Kopf"):
        _holen()


# ── Eigenschaft: _num liefert nie etwas, das die Spalte sprengt ──────────────

from hypothesis import given, strategies as st  # noqa: E402


@given(text=st.text(max_size=40))
def test_num_bleibt_immer_im_spaltenbereich(text):
    wert = _num(text)
    assert wert is None or (isinstance(wert, int) and 0 <= wert <= INT4_MAX)


# ── Verdrahtung: Scan-Route und Einstellungsseite lesen denselben Wert ───────


@pytest.mark.parametrize("roh, rpd_ueberschrieben, seite", [("²", None, 0), ("+25", 25, 25), ("1_000", 1000, 1000),
                                                             ("-5", None, -5), (UEBER_STELLENGRENZE, None, 0)])
def test_scan_usage_und_einstellungen_mit_wert_aus_alt_backup(client, roh, rpd_ueberschrieben, seite):
    # NA2 (Blindprüfer): Der Helfer allein war getestet, die beiden Aufrufstellen
    # in scan.py nicht — ein Rückbau auf int(...) blieb grün. Hier geht der Wert
    # über die Datenbank in die echten Routen, wie nach einem Restore.
    from app.database import SessionLocal
    from app.models.setting import AppSetting

    def setzen(wert):
        db = SessionLocal()
        try:
            row = db.get(AppSetting, "gemini_daily_limit")
            alt = row.value if row else None
            if row:
                row.value = wert
            else:
                db.add(AppSetting(key="gemini_daily_limit", value=wert))
            db.commit()
            return alt
        finally:
            db.close()

    alt = setzen(roh)
    try:
        ohne = client.get("/api/v1/scan/usage")
        assert ohne.status_code == 200, ohne.text  # vorher: 500 bei „²"
        r = client.get("/api/v1/settings")
        assert r.status_code == 200, r.text
        assert r.json()["gemini_daily_limit"] == seite
        rpd = ohne.json()["limits"]["rpd"]
        if rpd_ueberschrieben is None:
            # #139: das Freikontingent des Modells, nicht ein überschriebener Wert.
            from app.api.v1.scan import _GEMINI_FREE_LIMITS
            frei = {stufe["rpd"] for stufe in _GEMINI_FREE_LIMITS.values()}
            assert rpd in frei, f"Freikontingent statt Überschreibung erwartet, war {rpd}"
        else:
            assert rpd == rpd_ueberschrieben, "Scan setzt einen anderen Wert durch, als die Seite anzeigt"
    finally:
        setzen(alt if alt is not None else "0")
