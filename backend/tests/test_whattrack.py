"""
Britische Preise von WhatTrack (services/whattrack.py): nur Anzeige, ohne Key aus,
und lieber kein Preis als ein falscher.

Ohne Netz: MockTransport liefert Antworten in der Form der echten API. Werte erfunden.
"""

import asyncio

import httpx
import pytest

from app.database import SessionLocal
from app.models.card import PokemonCard, PreisHistorie
from app.models.pokemon_set import PokemonSet
from app.models.tcgdex_catalog import TcgdexCatalog
from app.services import whattrack as wt

KEY = "test-test-test"
SETS = [
    {"code": "SIT", "name": "Silver Tempest", "lang": "en"},
    {"code": "SV8A", "name": "Terastal Festival ex", "lang": "ja"},
    {"code": "XX1", "name": "Doppelt", "lang": "en"},
    {"code": "XX2", "name": "Doppelt", "lang": "en"},
]


def _karte(nummer="138", name="Lugia V", set_name="Silver Tempest", preise=None, **mehr):
    return {"number": nummer, "name": name, "set": {"name": set_name},
            "prices": preise if preise is not None else [
                {"finish": "holo", "price": 1234, "basis": "uk_sales"}], **mehr}


def _k(**mehr):
    return wt.KartenSchluessel(**{**dict(
        sprache="en", set_id="swsh12", set_name="Silver Tempest", set_kuerzel="SIT",
        nummer="138", namen=("lugiav",), suchname="Lugia V"), **mehr})


class _Api:
    """Merkt sich jede Anfrage und antwortet wie die API."""

    def __init__(self, karten=(), status=200, kopf=None):
        self.karten, self.status, self.kopf, self.anfragen = list(karten), status, kopf, []

    def __call__(self, request: httpx.Request):
        self.anfragen.append(request)
        if self.status != 200:
            return httpx.Response(self.status, headers=self.kopf, json={"error": "x"})
        if request.url.path.endswith("/sets"):
            return httpx.Response(200, json={"sets": SETS})
        p = request.url.params
        # Wie die echte Suche: weitere Wörter grenzen ein.
        namen = p["q"].split(" ", 1)[1:]
        treffer = [c for c in self.karten if not namen or c["name"] == namen[0]]
        return httpx.Response(200, json={"as_of": "2026-12-29T12:00:00Z", "cards": treffer[:int(p["limit"])]})

    def frage(self, k, key=KEY):
        return asyncio.run(wt.preise_fuer(k, key, transport=httpx.MockTransport(self)))


@pytest.fixture(autouse=True)
def _frischer_cache():
    wt.reset_cache()
    yield
    wt.reset_cache()


def test_treffer_liefert_pfund_grundlage_und_stand():
    api = _Api([_karte(preise=[
        {"finish": "holo", "price": 1234, "basis": "uk_sales"},
        {"finish": "reverse_holo", "price": 250, "basis": "estimate"},
        {"finish": "holo", "price": 99900, "basis": "uk_sales", "grader": "PSA", "grade": "10"},
        {"finish": "cosmos_holo", "price": 500, "basis": "uk_sales"},
        {"finish": "normal", "price": 0, "basis": "uk_sales"},
        {"finish": "normal", "price": True, "basis": "uk_sales"},
    ])])
    assert api.frage(_k()) == {"stand": "2026-12-29T12:00:00Z", "preise": [
        {"ausfuehrung": "Holo", "wert_gbp": 12.34, "grundlage": "uk_sales"},
        {"ausfuehrung": "Reverse Holo", "wert_gbp": 2.5, "grundlage": "estimate"},
    ]}
    suche = api.anfragen[-1]
    # Nur Set, Nummer und Sprache dieser Karte gehen raus.
    assert dict(suche.url.params) == {
        "q": "138", "set": "SIT", "lang": "en", "game": "pokemon", "limit": "50"}
    assert suche.headers["authorization"] == f"Bearer {KEY}"


@pytest.mark.parametrize("karten", [
    [_karte(name="Lugia VSTAR")],                        # Name passt nicht
    [_karte(nummer="139")],                              # Nummer passt nicht
    [_karte(set_name="Silver Tempest Trainer Gallery")],  # anderes Set, gleiches Kürzel
    [_karte(variant="Stempel")],                         # Sonderdruck
    [_karte(), _karte()],                                # zwei Treffer
    [],
])
def test_unsicher_heisst_kein_preis(karten):
    assert _Api(karten).frage(_k())["preise"] == []


def test_mehrdeutiges_set_wird_nicht_geraten():
    api = _Api([_karte(set_name="Doppelt")])
    assert api.frage(_k(set_name="Doppelt", set_kuerzel=None))["preise"] == []
    assert len(api.anfragen) == 1, "ohne sicheres Set keine Kartensuche"


@pytest.mark.parametrize("gedruckt, bei_whattrack", [
    ("004/165", "4"), ("4", "004"), ("TG01", "tg1"), ("BW04", "BW04"),
])
def test_schreibweisen_derselben_nummer(gedruckt, bei_whattrack):
    assert _Api([_karte(nummer=bei_whattrack)]).frage(_k(nummer=gedruckt))["preise"]


def test_nummern_mit_buchstaben_sind_eigene_karten():
    assert _Api([_karte(nummer="28")]).frage(_k(nummer="28a"))["preise"] == []


def test_japanisch_ueber_set_id_und_ortsnamen():
    k = _k(sprache="ja", set_id="SV8a", set_name=None, set_kuerzel="SV8a", nummer="001",
           namen=(wt._name_form("ナゾノクサ"),))
    api = _Api([_karte(nummer="1", name="Oddish", name_local="ナゾノクサ", set_name="Terastal Festival ex")])
    assert api.frage(k)["preise"]
    assert api.anfragen[-1].url.params["set"] == "SV8A"


def test_zu_viele_treffer_grenzt_der_name_ein():
    """„151" findet das ganze Set „151"; mehr als zwei Suchen braucht es nie."""
    api = _Api([_karte(nummer=str(n), name=f"Karte {n}") for n in range(1, 60)] + [_karte()])
    assert api.frage(_k())["preise"]
    assert [a.url.params["q"] for a in api.anfragen[1:]] == ["138", "138 Lugia V"]


def test_cache_auch_ohne_treffer_aber_je_key():
    api = _Api([])
    api.frage(_k())
    n = len(api.anfragen)
    api.frage(_k())
    assert len(api.anfragen) == n
    api.frage(_k(), key=KEY + "x")
    assert len(api.anfragen) > n


def test_limit_pausiert_nur_diesen_key():
    api = _Api(status=429, kopf={"retry-after": "3600"})
    for _ in range(3):
        with pytest.raises(wt.WhatTrackFehler) as e:
            api.frage(_k())
        assert e.value.grund == "limit_reached"
    assert len(api.anfragen) == 1, "während der Pause keine weitere Anfrage"
    with pytest.raises(wt.WhatTrackFehler):
        api.frage(_k(), key=KEY + "x")
    assert len(api.anfragen) == 2


@pytest.mark.parametrize("status, grund", [(401, "invalid_key"), (500, "unavailable"), (302, "unavailable")])
def test_fehler_werden_nicht_gemerkt(status, grund):
    api = _Api([_karte()], status=status)
    with pytest.raises(wt.WhatTrackFehler) as e:
        api.frage(_k())
    assert e.value.grund == grund
    api.status = 200
    assert api.frage(_k())["preise"]


@pytest.mark.parametrize("key", ["kurz", "schlüssel-mit-umlaut", "zwei wörter hier"])
def test_unmoeglicher_key_geht_nicht_raus(key):
    api = _Api([_karte()])
    with pytest.raises(wt.WhatTrackFehler) as e:
        api.frage(_k(), key=key)
    assert e.value.grund == "invalid_key" and not api.anfragen


# ── Endpunkt ─────────────────────────────────────────────────────────────────

@pytest.fixture()
def karte(client):
    """Englische Karte mit Katalogzeile; räumt Karte, Katalog, Set und Key wieder ab."""
    db = SessionLocal()
    neues_set = db.query(PokemonSet).filter_by(set_id="wtset").first() is None
    if neues_set:
        db.add(PokemonSet(code="WTTEST", name="Test DE", name_en="Silver Tempest", set_id="wtset"))
    db.merge(TcgdexCatalog(card_id="wtset-138", region="west", set_id="wtset", local_id="138",
                           name="Lugia-V", name_en="Lugia V"))
    c = PokemonCard(kartenname="Lugia-V", sprache="EN", besessen=True, wert_eur=9,
                    tcgdex_card_id="wtset-138")
    db.add(c)
    db.commit()
    yield c.id
    client.put("/api/v1/settings", json={"whattrack_api_key": ""})
    db.rollback()
    db.delete(db.get(PokemonCard, c.id))
    db.delete(db.get(TcgdexCatalog, "wtset-138"))
    if neues_set:
        db.delete(db.get(PokemonSet, "WTTEST"))
    db.commit()
    db.close()


@pytest.fixture()
def api(monkeypatch):
    a = _Api([_karte()])
    echt = wt.preise_fuer
    monkeypatch.setattr(wt, "preise_fuer",
                        lambda k, key: echt(k, key, transport=httpx.MockTransport(a)))
    return a


def _aendern(card_id, **werte):
    with SessionLocal() as db:
        c = db.get(PokemonCard, card_id)
        for feld, wert in werte.items():
            setattr(c, feld, wert)
        db.commit()


def test_ohne_key_aus_und_keine_anfrage(client, karte, api):
    assert client.get(f"/api/v1/prices/uk/{karte}").json() == {"status": "off", "stand": None, "preise": []}
    assert not api.anfragen


def test_mit_key_nur_anzeige(client, karte, api):
    client.put("/api/v1/settings", json={"whattrack_api_key": KEY})
    r = client.get(f"/api/v1/prices/uk/{karte}")
    assert r.json()["preise"] == [{"ausfuehrung": "Holo", "wert_gbp": 12.34, "grundlage": "uk_sales"}]
    assert KEY not in r.text
    with SessionLocal() as db:
        assert db.get(PokemonCard, karte).wert_eur == 9
        assert db.query(PreisHistorie).filter_by(karte_id=karte).count() == 0


@pytest.mark.parametrize("werte", [
    {"sprache": "DE"},                                       # nicht der Preis der englischen Karte
    {"sprache": "JP"},                                       # Katalogzeile meint die westliche Karte
    {"folierung": "Reverse Holo", "muster": "Pokéball"},     # eigenes Produkt
    {"tcgdex_card_id": None},                                # weder Set noch Nummer bekannt
])
def test_karte_ohne_sichere_kennung_fragt_nicht(client, karte, api, werte):
    client.put("/api/v1/settings", json={"whattrack_api_key": KEY})
    _aendern(karte, **werte)
    assert client.get(f"/api/v1/prices/uk/{karte}").json() == {"status": "ok", "stand": None, "preise": []}
    assert not api.anfragen


def test_fehler_ist_antwort_kein_500(client, karte, api):
    client.put("/api/v1/settings", json={"whattrack_api_key": KEY})
    api.status = 401
    r = client.get(f"/api/v1/prices/uk/{karte}")
    assert r.status_code == 200 and r.json()["status"] == "invalid_key"


def test_unbekannte_karte_und_ohne_anmeldung(client, anon_client, karte):
    assert client.get("/api/v1/prices/uk/2147483647").status_code == 404
    assert anon_client.get(f"/api/v1/prices/uk/{karte}").status_code == 401
