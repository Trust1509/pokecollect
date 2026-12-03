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
from app.services.zahlen import INT4_MAX, ascii_ganzzahl

UNICODE_ZIFFERN = ["²", "¹", "①", "٣", "३", "１２", "1²", "²1"]
UEBER_STELLENGRENZE = "9" * 4301


# ── Der Helfer ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("text, erwartet", [
    ("0", 0), ("7", 7), ("007", 7), ("217", 217), ("9" * 4300, int("9" * 4300)),
])
def test_ascii_ziffern_werden_gelesen(text, erwartet):
    assert ascii_ganzzahl(text) == erwartet


@pytest.mark.parametrize("text", [None, "", " ", "-1", "+1", "1.0", "1 2", " 7", "7 ", "1_000", "0x1F",
                                  *UNICODE_ZIFFERN, UEBER_STELLENGRENZE])
def test_alles_andere_ist_none(text):
    assert ascii_ganzzahl(text) is None


def test_obergrenze_ist_eingeschlossen():
    assert ascii_ganzzahl(str(INT4_MAX), max_wert=INT4_MAX) == INT4_MAX
    assert ascii_ganzzahl(str(INT4_MAX + 1), max_wert=INT4_MAX) is None
    assert ascii_ganzzahl("0" * 50 + "5", max_wert=INT4_MAX) == 5, "führende Nullen zählen nicht gegen die Grenze"


def test_int4_max_ist_die_postgres_grenze():
    assert INT4_MAX == 2**31 - 1


# ── Scan: Nenner der Sammelnummer ────────────────────────────────────────────


@pytest.mark.parametrize("nummer", [f"1/{z}" for z in UNICODE_ZIFFERN] + ["/²", "1¹/165x", "1/" + UEBER_STELLENGRENZE])
def test_denominator_stuerzt_nicht_ab_und_verwirft(nummer):
    assert _denominator(nummer) is None


@pytest.mark.parametrize("nummer, erwartet", [("113/217", 217), ("247/217", 217), ("001/ 091 ", 91), ("1¹/165", 165)])
def test_denominator_liest_ascii_nenner(nummer, erwartet):
    assert _denominator(nummer) == erwartet


# ── Katalog: numerische localId ──────────────────────────────────────────────


@pytest.mark.parametrize("local_id", [*UNICODE_ZIFFERN, UEBER_STELLENGRENZE, str(INT4_MAX + 1), "TG01", "", None])
def test_num_verwirft_was_nicht_in_die_spalte_passt(local_id):
    assert _num(local_id) is None


@pytest.mark.parametrize("local_id, erwartet", [("7", 7), ("007", 7), (str(INT4_MAX), INT4_MAX)])
def test_num_liest_ascii(local_id, erwartet):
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


@pytest.mark.parametrize("wert, erwartet", [("7", 7), (" 07 ", 7), ("23", 23), ("99", 23), ("0", 0)])
def test_preis_stunde_liest_ascii(wert, erwartet):
    from app.services.cron import _price_update_hour

    assert _price_update_hour(_Db(wert)) == erwartet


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


@pytest.mark.parametrize("laenge", ["²", "①", UEBER_STELLENGRENZE])
def test_content_length_mit_fremden_ziffern_wirft_keinen_valueerror(antwort, laenge):
    # Ein fremder Bild-Server bestimmt den Kopf. Vorher: isdigit() wahr, int()
    # warf ValueError statt AbrufFehler (#134 Punkt 3). Jetzt: Kopf wird als
    # unlesbar ignoriert, der Strom selbst begrenzt die Größe.
    # Kopf als Bytes (UTF-8), wie ihn ein Server schickt — httpx nimmt einen
    # str-Kopf nur in ASCII an. Gelesen wird er beim Abruf wieder als str.
    kopf = [(b"content-type", b"image/png"), (b"content-length", laenge.encode("utf-8"))]
    antwort(httpx.Response(200, headers=kopf, content=b"\x89PNG"))
    assert fremdbild_abruf.httpx.Response(200, headers=kopf).headers.get("content-length") == laenge, \
        "der Kopf kommt nicht als derselbe Text beim Abruf an — Test prüfte sonst etwas anderes"

    def erlaubt(_url):
        return True

    try:
        daten = asyncio.run(fremdbild_abruf.bild_holen("https://beispiel.invalid/bild.png", erlaubt=erlaubt))
    except fremdbild_abruf.AbrufFehler:
        return  # sauber abgelehnt ist auch in Ordnung
    assert daten == b"\x89PNG"


# ── Eigenschaft: _num liefert nie etwas, das die Spalte sprengt ──────────────

from hypothesis import given, strategies as st  # noqa: E402


@given(text=st.text(max_size=40))
def test_num_bleibt_immer_im_spaltenbereich(text):
    wert = _num(text)
    assert wert is None or (isinstance(wert, int) and 0 <= wert <= INT4_MAX)
