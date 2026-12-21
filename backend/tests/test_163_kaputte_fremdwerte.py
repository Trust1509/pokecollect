"""
#163: Ein KAPUTTER Fremdwert löscht keinen guten alten Preis (Reste aus #156).

Grundsatz: kaputt ≠ fehlt. Ein kaputter Wert lässt den alten Stand samt Stempel
unberührt; nur ein echtes „fehlt" darf nullen (found-or-NULL).

W1 productId als Ziffern-Text: Zahl und Text sind dieselbe Kennung
W2 verworfenes Basisprodukt neben einem Muster-Produkt sperrt den $-Stand der Nummer
W3 kaputter Holo-€-Preis weicht nicht über den $-Weg auf den Normalpreis aus
W4 `dexId` kein Array leert keinen guten alten `dex_id`
N5 `serie` als Text ist kaputt (fail-closed), nicht „fehlt"
N6 Trennschärfe-Tests (Mutanten aus dem Blindprüfer von #156 NA3)
N8 Pocket-Aufräumen mit Rand-Leerraum in der Serie-Id

Gemockt wird die Netzgrenze (httpx.MockTransport über das Netz-Fixture der NA2-
Tests), dazu der Wechselkurs `fx.usd_eur_rate` und der OAuth-Weg `_cardmarket_oauth_fallback`
(Attrappe); der echte Produktpfad läuft gegen PostgreSQL. Alle Eingaben erfunden.
"""

import asyncio
from datetime import datetime
from decimal import Decimal

import pytest

from app.models.card import PokemonCard, PreisHistorie
from app.models.pokemon_set import PokemonSet
from app.models.sealed import SealedCatalog
from app.models.tcgdex_catalog import TcgdexCatalog
from app.services import catalog as catalog_svc
from app.services import pricing, set_sync, tcgcsv
from app.services.pricing import pick_cardmarket_befund
from app.services.tcgdex import CardMarketPricing, TcgdexCard, serie_pruefen

from test_156_na2_klasse import (  # noqa: F401 — Fixtures und Helfer
    Netz, netz, db, _usd_netz, _karte, _jetzt, _trigger, _sets_sichern, _sets_zurueck,
)


def _alt_zeile(db, card_id, lid, **extra):
    kw = dict(price_usd=Decimal("7.00"), price_usd_holo=Decimal("70.00"), price_usd_updated=_jetzt(-3))
    kw.update(extra)
    db.add(TcgdexCatalog(card_id=card_id, region="west", set_id="zq156n", set_code="ZQ156R", local_id=lid, **kw))


# ══ W1: productId als Ziffern-Text ═══════════════════════════════════════════

TEXT_ZAHL = [
    pytest.param("15960001", 15960001, id="produkt_text_satz_zahl"),
    pytest.param(15960001, "15960001", id="produkt_zahl_satz_text"),
    pytest.param("15960001", "15960001", id="beide_text"),
]


@pytest.mark.parametrize("prod_id, satz_id", TEXT_ZAHL)
def test_w1_text_und_zahl_sind_dieselbe_produktkennung_der_preis_wird_gefunden(db, netz, prod_id, satz_id):
    _alt_zeile(db, "test156r-a", "1")
    _alt_zeile(db, "test156r-b", "2")
    db.commit()
    _usd_netz(netz, [_karte("001", prod_id), _karte("002", 15960002)], [
        {"productId": satz_id, "subTypeName": "Normal", "marketPrice": 2.5},
        {"productId": satz_id, "subTypeName": "Holofoil", "marketPrice": 4.0},
        {"productId": 15960002, "subTypeName": "Normal", "marketPrice": 3.5}])

    asyncio.run(catalog_svc.fill_region_from_tcgplayer(db, "west"))

    db.expire_all()
    a, b = db.get(TcgdexCatalog, "test156r-a"), db.get(TcgdexCatalog, "test156r-b")
    assert (a.price_usd, a.price_usd_holo) == (Decimal("2.5"), Decimal("4.0"))      # gefunden, nicht genullt
    assert pricing._usd_stand_frisch(a.price_usd_updated) and a.price_usd_updated[:10] != _jetzt(-3)[:10]
    assert b.price_usd == Decimal("3.5")


def test_w1_muster_produkt_mit_text_kennung_findet_seinen_preis(db, netz):
    _alt_zeile(db, "test156r-a", "1", price_usd_pokeball=Decimal("60.00"))
    db.commit()
    _usd_netz(netz, [_karte("001", 15960001),
                     dict(_karte("001", "15960011"), name="Karte 001 (Poke Ball Pattern)")],
              [{"productId": 15960001, "subTypeName": "Normal", "marketPrice": 2.5},
               {"productId": 15960011, "subTypeName": "Normal", "marketPrice": 61.0}])

    asyncio.run(catalog_svc.fill_region_from_tcgplayer(db, "west"))

    db.expire_all()
    a = db.get(TcgdexCatalog, "test156r-a")
    assert (a.price_usd, a.price_usd_pokeball) == (Decimal("2.5"), Decimal("61.0"))


KAPUTTE_ID = [pytest.param("abc", id="text"), pytest.param(1.5, id="kommazahl"), pytest.param(True, id="bool"),
              pytest.param(3_000_000_000, id="ueber_int4"), pytest.param(-5, id="negativ"),
              pytest.param("1596 0001", id="leerraum")]


@pytest.mark.parametrize("pid", KAPUTTE_ID)
def test_w1_kaputte_produktkennung_laesst_den_alten_stand_samt_stempel_stehen(db, netz, pid):
    alt = _jetzt(-3)
    _alt_zeile(db, "test156r-a", "1", price_usd_updated=alt)
    _alt_zeile(db, "test156r-b", "2", price_usd_updated=alt)
    db.commit()
    _usd_netz(netz, [_karte("001", pid), _karte("002", 15960002)], [
        {"productId": pid, "subTypeName": "Normal", "marketPrice": 2.5},
        {"productId": 15960002, "subTypeName": "Normal", "marketPrice": 3.5}])

    asyncio.run(catalog_svc.fill_region_from_tcgplayer(db, "west"))

    db.expire_all()
    a, b = db.get(TcgdexCatalog, "test156r-a"), db.get(TcgdexCatalog, "test156r-b")
    assert (a.price_usd, a.price_usd_holo, a.price_usd_updated) == (Decimal("7.00"), Decimal("70.00"), alt)
    assert b.price_usd == Decimal("3.5") and b.price_usd_holo is None        # Nachbar: found-or-NULL wie vorher


def test_w1_kontrolle_echtes_fehlen_nullt_wie_vorher(db, netz):
    """Das Produkt hat in der Gruppe keinen Preissatz: KEIN Fehler der Quelle — der Preis
    ist weg (found-or-NULL), der Stempel wird erneuert."""
    alt = _jetzt(-3)
    _alt_zeile(db, "test156r-a", "1", price_usd_updated=alt)
    db.commit()
    _usd_netz(netz, [_karte("001", "15960001"), _karte("002", 15960002)],
              [{"productId": 15960002, "subTypeName": "Normal", "marketPrice": 3.5}])

    asyncio.run(catalog_svc.fill_region_from_tcgplayer(db, "west"))

    db.expire_all()
    a = db.get(TcgdexCatalog, "test156r-a")
    assert (a.price_usd, a.price_usd_holo) == (None, None)
    assert a.price_usd_updated != alt and pricing._usd_stand_frisch(a.price_usd_updated)


def test_w1_markt_und_subtyp_suche_normalisieren_beide_seiten():
    saetze = [{"productId": "15960001", "subTypeName": "Normal", "marketPrice": 2.5},
              {"productId": 15960001, "subTypeName": "Holofoil", "marketPrice": 4.0},
              {"subTypeName": "Normal", "marketPrice": 99.0}]                      # ohne productId
    for pid in (15960001, "15960001"):
        assert tcgcsv.market_usd_for(saetze, pid) == 2.5
        assert tcgcsv.usd_for_subtype(saetze, pid, "Holofoil") == 4.0
    for pid in (None, "abc", 1.5, True, 3_000_000_000, -1, float("nan")):
        assert tcgcsv.market_usd_for(saetze, pid) is None                          # trifft nie den Satz ohne productId
        assert tcgcsv.usd_for_subtype(saetze, pid, "Normal") is None


def test_w1_sealed_mit_text_kennung_findet_den_zahl_preissatz(db, netz):
    """Konsument: der Sealed-Zweig ruft dieselbe Suche mit der rohen Kennung auf."""
    _usd_netz(netz, [{"productId": "15960031", "name": "Booster Box", "extendedData": []}],
              [{"productId": 15960031, "subTypeName": "Normal", "marketPrice": 90.0}])
    db.add(TcgdexCatalog(card_id="test156r-a", region="west", set_id="zq156n", set_code="ZQ156R", local_id="1"))
    db.commit()

    asyncio.run(catalog_svc.fill_region_from_tcgplayer(db, "west"))

    db.expire_all()
    s = db.get(SealedCatalog, 15960031)
    assert s is not None and s.price_usd == Decimal("90.0")


# ══ W2: verworfenes Basisprodukt neben Muster-Produkt ═════════════════════════

STOERER_NAME = [pytest.param(123, id="name_zahl"), pytest.param(["x"], id="name_liste"),
                pytest.param({"a": 1}, id="name_objekt")]


def _w2_netz(netz, basis_name):
    basis = dict(_karte("001", 15960001), name=basis_name)
    muster = dict(_karte("001", 15960011), name="Karte 001 (Poke Ball Pattern)")
    _usd_netz(netz, [basis, muster, _karte("002", 15960002)], [
        {"productId": 15960001, "subTypeName": "Normal", "marketPrice": 2.5},
        {"productId": 15960011, "subTypeName": "Normal", "marketPrice": 61.0},
        {"productId": 15960002, "subTypeName": "Normal", "marketPrice": 3.5}])


@pytest.mark.parametrize("name", STOERER_NAME)
def test_w2_verworfenes_basisprodukt_sperrt_den_stand_der_nummer(db, netz, name):
    alt = _jetzt(-3)
    _alt_zeile(db, "test156r-a", "1", price_usd_pokeball=Decimal("60.00"), price_usd_updated=alt)
    _alt_zeile(db, "test156r-b", "2", price_usd_updated=alt)
    db.commit()
    _w2_netz(netz, name)

    ergebnis = asyncio.run(catalog_svc.fill_region_from_tcgplayer(db, "west"))

    db.expire_all()
    a, b = db.get(TcgdexCatalog, "test156r-a"), db.get(TcgdexCatalog, "test156r-b")
    # ALLE $-Spalten und der Stempel bleiben: der Stempel gilt für alle zugleich — das heile
    # Muster-Produkt schreibt seinen Preis nicht allein unter frischem Stempel.
    assert (a.price_usd, a.price_usd_holo, a.price_usd_pokeball, a.price_usd_updated) == (
        Decimal("7.00"), Decimal("70.00"), Decimal("60.00"), alt)
    assert b.price_usd == Decimal("3.5") and pricing._usd_stand_frisch(b.price_usd_updated)   # Nachbar läuft weiter
    assert ergebnis["prices"] == 1


def test_w2_kontrolle_heiles_basisprodukt_schreibt_alle_spalten(db, netz):
    _alt_zeile(db, "test156r-a", "1", price_usd_pokeball=Decimal("60.00"))
    db.commit()
    _w2_netz(netz, "Karte 001")

    asyncio.run(catalog_svc.fill_region_from_tcgplayer(db, "west"))

    db.expire_all()
    a = db.get(TcgdexCatalog, "test156r-a")
    assert (a.price_usd, a.price_usd_holo, a.price_usd_pokeball) == (Decimal("2.5"), None, Decimal("61.0"))
    assert pricing._usd_stand_frisch(a.price_usd_updated)


def test_w2_kontrolle_fehlendes_basisprodukt_nullt_wie_vorher(db, netz):
    """Das Basisprodukt GIBT es nicht (nicht verworfen): found-or-NULL wie bisher."""
    alt = _jetzt(-3)
    _alt_zeile(db, "test156r-a", "1", price_usd_updated=alt)
    db.commit()
    _usd_netz(netz, [dict(_karte("001", 15960011), name="Karte 001 (Poke Ball Pattern)")],
              [{"productId": 15960011, "subTypeName": "Normal", "marketPrice": 61.0}])

    asyncio.run(catalog_svc.fill_region_from_tcgplayer(db, "west"))

    db.expire_all()
    a = db.get(TcgdexCatalog, "test156r-a")
    assert (a.price_usd, a.price_usd_holo, a.price_usd_pokeball) == (None, None, Decimal("61.0"))
    assert a.price_usd_updated != alt


def test_w2_verworfenes_produkt_ohne_lesbare_nummer_sperrt_keine_andere_karte(db, netz):
    """Grenze (Absicht): ist auch `extendedData` kaputt, kennt niemand die Nummer — das
    Produkt fällt weg, die übrigen Karten des Sets laufen weiter (#156 NA3, f4)."""
    _alt_zeile(db, "test156r-a", "1")
    db.commit()
    _usd_netz(netz, [_karte("001", 15960001), {"productId": 15960003, "name": "Box", "extendedData": 5}],
              [{"productId": 15960001, "subTypeName": "Normal", "marketPrice": 2.5}])

    asyncio.run(catalog_svc.fill_region_from_tcgplayer(db, "west"))

    db.expire_all()
    assert db.get(TcgdexCatalog, "test156r-a").price_usd == Decimal("2.5")


# ══ W3: kaputter Holo-€-Preis weicht nicht über den $-Weg aus ═════════════════


@pytest.fixture()
def kurs(monkeypatch):
    async def rate():
        return Decimal("0.90")
    monkeypatch.setattr(pricing.fx, "usd_eur_rate", rate)
    monkeypatch.setattr(pricing, "_cardmarket_oauth_fallback", lambda d, c: None)


def _reverse_karte(db, alt, folierung="Reverse Holo", cid="zq156r-w3"):
    db.add(TcgdexCatalog(card_id=cid, region="west", set_id="zq156n", local_id="1",
                         price_usd=Decimal("0.12"), price_usd_updated=_jetzt(-1)))   # nur Normal-$, kein Reverse-$
    c = PokemonCard(kartenname="ZQ156R Reverse", besessen=True, set_id="zq156n", karten_nr="1", sprache="EN",
                    folierung=folierung, wert_eur=alt, wert_aktualisiert=datetime(2026, 1, 1),
                    tcgdex_card_id=cid)
    db.add(c)
    db.flush()
    karte = c.id
    db.commit()
    return karte


REVERSE_VARIANTEN = {"holo": False, "reverse": True}
HOLO_KAPUTT = [pytest.param("kaputt", id="text"), pytest.param(float("nan"), id="nan"),
               pytest.param(-3.0, id="negativ"), pytest.param(True, id="bool"), pytest.param(5e9, id="zu_gross")]


@pytest.mark.parametrize("alt", [Decimal("40.00"), None], ids=["alter_wert", "ohne_wert"])
@pytest.mark.parametrize("holo", HOLO_KAPUTT)
def test_w3_kaputter_holo_preis_geht_nicht_auf_den_normal_dollar_weg(db, netz, kurs, holo, alt):
    karte = _reverse_karte(db, alt)
    netz.routen["sets/zq156n/1"] = {"id": "zq156n-1", "variants": REVERSE_VARIANTEN, "pricing": {"cardmarket": {
        "avg30": 0.10, "avg30-holo": holo}}}

    asyncio.run(pricing.refresh_prices_for_cards(db, [karte]))

    db.expire_all()
    c = db.get(PokemonCard, karte)
    assert c.wert_eur == alt                                                  # nicht 0,11 (Normal-$ × Kurs)
    assert c.wert_aktualisiert == datetime(2026, 1, 1)                        # Bewertungsstempel unberührt
    assert db.query(PreisHistorie).filter(PreisHistorie.karte_id == karte).count() == 0


def test_w3_kontrolle_echtes_eur_fehlen_geht_wie_vorher_auf_den_dollar_weg(db, netz, kurs):
    karte = _reverse_karte(db, Decimal("40.00"))
    netz.routen["sets/zq156n/1"] = {"id": "zq156n-1", "variants": REVERSE_VARIANTEN,
                                    "pricing": {"cardmarket": {"avg30-holo": None}}}      # Quelle da, kein €-Wert

    asyncio.run(pricing.refresh_prices_for_cards(db, [karte]))

    db.expire_all()
    assert db.get(PokemonCard, karte).wert_eur == Decimal("0.11")             # 0,12 $ × 0,90
    historie = db.query(PreisHistorie).filter(PreisHistorie.karte_id == karte).all()
    assert [h.quelle for h in historie] == ["tcgplayer-usd@0.90/normal"]


def test_w3_kontrolle_guter_holo_preis_wird_geschrieben(db, netz, kurs):
    karte = _reverse_karte(db, Decimal("40.00"))
    netz.routen["sets/zq156n/1"] = {"id": "zq156n-1", "variants": REVERSE_VARIANTEN, "pricing": {"cardmarket": {
        "avg30": 0.10, "avg30-holo": 12.5}}}

    asyncio.run(pricing.refresh_prices_for_cards(db, [karte]))

    db.expire_all()
    assert db.get(PokemonCard, karte).wert_eur == Decimal("12.50")


def test_w3_befund_unterscheidet_kaputt_von_fehlt():
    kaputt = CardMarketPricing.model_validate({"avg30": 0.10, "avg30-holo": "kaputt"})
    fehlt = CardMarketPricing.model_validate({"avg30-holo": None})
    gut = CardMarketPricing.model_validate({"avg30": 0.10, "avg30-holo": 12.5})
    assert pick_cardmarket_befund(kaputt, "Holo") == (None, True)
    assert pick_cardmarket_befund(kaputt, "Reverse Holo", hat_echtes_holo=False) == (None, True)
    assert pick_cardmarket_befund(fehlt, "Holo") == (None, False)
    assert pick_cardmarket_befund(gut, "Holo") == (Decimal("12.5"), False)
    # kaputter Wert eines ANDEREN Produkts (Normal) ist für eine Holo-Karte kein Befund
    assert pick_cardmarket_befund(CardMarketPricing.model_validate({"avg30": "kaputt"}), "Holo") == (None, False)


# ══ W4: dexId kein Array ══════════════════════════════════════════════════════

DEX_KAPUTT = [pytest.param(25, id="zahl"), pytest.param("25", id="text"), pytest.param({"0": 25}, id="objekt"),
              pytest.param(False, id="false"), pytest.param(0, id="null_zahl"), pytest.param("", id="leerer_text"),
              pytest.param({}, id="leeres_objekt"), pytest.param([True], id="liste_bool"),
              pytest.param(["x"], id="liste_text"), pytest.param([None], id="liste_none")]


@pytest.mark.parametrize("dex", DEX_KAPUTT)
def test_w4_kaputte_dexid_leert_den_alten_dex_id_nicht(db, netz, dex):
    db.add(TcgdexCatalog(card_id="test156r-a", region="west", local_id="1", rarity="Rare", dex_id=25))
    db.commit()
    netz.routen["cards/test156r-a"] = {"id": "test156r-a", "rarity": "Common", "dexId": dex}

    asyncio.run(catalog_svc.enrich_catalog(db, limit=100000))

    db.expire_all()
    a = db.get(TcgdexCatalog, "test156r-a")
    assert a.enriched is True and a.rarity == "Common"          # der Rest der Zeile wird angereichert
    assert a.dex_id == 25


@pytest.mark.parametrize("quelle", [pytest.param({"dexId": None}, id="null"), pytest.param({}, id="kein_schluessel"),
                                    pytest.param({"dexId": []}, id="leere_liste")])
def test_w4_kontrolle_fehlende_dexid_leert_wie_vorher(db, netz, quelle):
    db.add(TcgdexCatalog(card_id="test156r-a", region="west", local_id="1", dex_id=25))
    db.commit()
    netz.routen["cards/test156r-a"] = {"id": "test156r-a", **quelle}

    asyncio.run(catalog_svc.enrich_catalog(db, limit=100000))

    db.expire_all()
    assert db.get(TcgdexCatalog, "test156r-a").dex_id is None


def test_w4_kontrolle_brauchbare_dexid_wird_geschrieben(db, netz):
    db.add(TcgdexCatalog(card_id="test156r-a", region="west", local_id="1", dex_id=25))
    db.commit()
    netz.routen["cards/test156r-a"] = {"id": "test156r-a", "dexId": [7, 8]}

    asyncio.run(catalog_svc.enrich_catalog(db, limit=100000))

    db.expire_all()
    assert db.get(TcgdexCatalog, "test156r-a").dex_id == 7


def test_w4_dex_id_property_bleibt_bei_nicht_listen_none():
    for dex in (25, "25", {"0": 25}, False, [True], ["x"], [12.0]):
        karte = TcgdexCard.model_validate({"id": "x", "dexId": dex})
        assert karte.dex_id is None and karte.dex_id_fehlt is False
    for dex in (None, []):
        assert TcgdexCard.model_validate({"id": "x", "dexId": dex}).dex_id_fehlt is True
    assert TcgdexCard.model_validate({"id": "x"}).dex_id_fehlt is True
    assert TcgdexCard.model_validate({"id": "x", "dexId": [25]}).dex_id == 25


# ══ N5: serie als Text ═══════════════════════════════════════════════════════

SERIE_KEIN_OBJEKT = [pytest.param("tcgp", id="text_tcgp"), pytest.param("zq", id="text"), pytest.param(123, id="zahl"),
                     pytest.param([], id="liste"), pytest.param(False, id="false"), pytest.param("", id="leer")]


def test_n5_serie_pruefen_text_ist_kaputt_null_und_objekt_ohne_id_fehlen():
    for serie in ("tcgp", "", 0, False, [], ["tcgp"]):
        assert serie_pruefen({"serie": serie}) == (None, True)
    for detail in ({}, {"serie": None}, {"serie": {}}, {"serie": {"id": None}}, None, "x"):
        assert serie_pruefen(detail) == (None, False)
    assert serie_pruefen({"serie": {"id": " tcgp\t"}}) == ("tcgp", False)


@pytest.mark.parametrize("serie", SERIE_KEIN_OBJEKT)
def test_n5_sync_catalog_serie_als_text_uebergeht_das_set_und_raeumt_nicht_auf(db, netz, serie):
    db.add(TcgdexCatalog(card_id="zq156r-9", region="west", set_id="zq156x", local_id="9", name="Alt",
                         price_usd=Decimal("7.00"), price_usd_updated=_jetzt(-3)))
    db.commit()
    netz.routen["/sets"] = [{"id": "zq156x", "name": "Stoerer"}, {"id": "zq156n", "name": "Gut"}]
    netz.routen["sets/zq156x"] = {"id": "zq156x", "serie": serie, "cards": [
        {"id": "zq156r-9", "name": "Neu", "localId": "9"}, {"id": "zq156r-8", "name": "Neu8", "localId": "8"}]}
    netz.routen["sets/zq156n"] = {"id": "zq156n", "serie": {"id": "zq"}, "cards": [
        {"id": "zq156r-1", "name": "Gut", "localId": "1"}]}

    asyncio.run(catalog_svc.sync_catalog(db))

    db.expire_all()
    row = db.get(TcgdexCatalog, "zq156r-9")
    assert row is not None and (row.name, row.price_usd) == ("Alt", Decimal("7.00"))   # nicht gelöscht, nicht angefasst
    assert db.get(TcgdexCatalog, "zq156r-8") is None                                    # nichts Neues aus dem Störer
    assert db.get(TcgdexCatalog, "zq156r-1").name == "Gut"                              # Nachbar läuft


@pytest.mark.parametrize("serie", [pytest.param(None, id="null"), pytest.param({}, id="objekt_ohne_id")])
def test_n5_kontrolle_fehlende_serie_legt_das_set_weiter_an(db, netz, serie):
    netz.routen["/sets"] = [{"id": "zq156n", "name": "Gut"}]
    netz.routen["sets/zq156n"] = {"id": "zq156n", "serie": serie, "cards": [
        {"id": "zq156r-1", "name": "Gut", "localId": "1"}]}

    asyncio.run(catalog_svc.sync_catalog(db))

    db.expire_all()
    assert db.get(TcgdexCatalog, "zq156r-1").name == "Gut"


@pytest.mark.parametrize("serie", SERIE_KEIN_OBJEKT)
def test_n5_set_sync_serie_als_text_legt_kein_set_an(db, netz, serie):
    netz.routen["/sets"] = [{"id": "ZQ156RX", "name": "ZQ156R Stoerer"}, {"id": "ZQ156RY", "name": "ZQ156R Nachbar"}]
    netz.routen["sets/ZQ156RX"] = {"serie": serie}
    netz.routen["sets/ZQ156RY"] = {"serie": {"id": "zq"}}
    vorher = _sets_sichern(db)
    db.rollback()
    try:
        asyncio.run(set_sync.sync_sets())
        db.expire_all()
        assert db.query(PokemonSet).filter(PokemonSet.set_id == "ZQ156RX").count() == 0     # fail-closed
        assert db.query(PokemonSet).filter(PokemonSet.set_id == "ZQ156RY").count() == 1
    finally:
        _sets_zurueck(db, vorher)


# ══ N6: Trennschärfe ══════════════════════════════════════════════════════════
# Mutant A: pricing._kette_befund `if produkt == eigen` → `if True`
# Mutant B: set_sync.sync_sets `ziel = row.set_id` (ohne Brücken-Auflösung)
# Mutant C: tcgcsv.product_brauchbar → immer True


def test_n6_kaputter_normalwert_sperrt_den_holo_kette_nicht(db, netz, kurs):
    """Mutant A: Für eine Holo-Karte ist ein kaputter NORMAL-Wert kein Fehler des eigenen
    Produkts — der nächste gültige Normal-Wert (avg7) gilt wie bisher."""
    karte = _reverse_karte(db, None, folierung="Holo", cid="zq156r-w3n")
    netz.routen["sets/zq156n/1"] = {"id": "zq156n-1", "variants": {"holo": True, "normal": True}, "pricing": {
        "cardmarket": {"avg30": "kaputt", "avg7": 0.10}}}

    asyncio.run(pricing.refresh_prices_for_cards(db, [karte]))

    db.expire_all()
    assert db.get(PokemonCard, karte).wert_eur == Decimal("0.10")
    assert pick_cardmarket_befund(CardMarketPricing.model_validate({"avg30": "kaputt", "avg7": 0.10}), "Holo") == (
        Decimal("0.1"), False)


def test_n6_bestehende_zeile_ueber_die_bruecke_wird_nach_schreibfehler_nicht_doppelt_angelegt(db, netz):
    """Mutant B: Die Zeile hat KEINE set_id; ihr Ziel löst sich erst über das Kürzel auf
    (`abbreviation.official`). Scheitert ihr Schreiben, darf die Neuanlage dieselbe set_id
    nicht ein zweites Mal anlegen."""
    db.add(PokemonSet(code="ZQ156RE", name="ZQ156R Bestehend"))           # ohne set_id
    db.commit()
    _trigger(db, "pokemon_sets", "code", "ZQ156RE")                         # UPDATE dieser Zeile scheitert
    netz.routen["/sets"] = [{"id": "ZQ156RE1", "name": "ZQ156R Neu-Name"}, {"id": "ZQ156RG", "name": "ZQ156R Gut"}]
    netz.routen["sets/ZQ156RE1"] = {"name": "ZQ156R Neu-Name", "serie": {"id": "zq"},
                                    "abbreviation": {"official": "ZQ156RE"}}
    netz.routen["sets/ZQ156RG"] = {"serie": {"id": "zq"}}
    vorher = _sets_sichern(db)
    db.rollback()
    try:
        asyncio.run(set_sync.sync_sets())
        db.expire_all()
        assert db.query(PokemonSet).filter(PokemonSet.set_id == "ZQ156RE1").count() == 0     # keine Dublette
        assert db.query(PokemonSet).filter(PokemonSet.code == "ZQ156RE").count() == 1
        assert db.query(PokemonSet).filter(PokemonSet.set_id == "ZQ156RG").count() == 1       # Nachbar angelegt
    finally:
        db.rollback()
        db.execute(__import__("sqlalchemy").text("DROP TRIGGER IF EXISTS zq156_stoerer ON pokemon_sets"))
        db.commit()
        _sets_zurueck(db, vorher)


@pytest.mark.parametrize("name", [123, ["x"], {"a": 1}, 1.5, True], ids=["zahl", "liste", "objekt", "float", "bool"])
def test_n6_product_brauchbar_lehnt_falsche_namenstypen_ab(name):
    """Mutant C: nur die `extendedData`-Fälle fielen; `name` als Zahl/Liste blieb grün."""
    produkt = {"productId": 1, "name": name, "extendedData": [{"name": "Number", "value": "001/100"}]}
    assert tcgcsv.product_brauchbar(produkt) is False
    assert tcgcsv.product_brauchbar(dict(produkt, name="Karte 001")) is True
    assert tcgcsv.product_brauchbar({"productId": 1}) is True               # fehlend ist brauchbar


@pytest.mark.parametrize("name", [123, ["x"]], ids=["zahl", "liste"])
def test_n6_falscher_name_wird_vom_preis_abgleich_verworfen_nicht_als_basis_gelesen(db, netz, name):
    """Mutant C durch die echte Tür: Wäre das Produkt `brauchbar`, würde es zum Basisprodukt
    (`name` → Muster-Erkennung ohne Text) und schriebe seinen Preis."""
    _alt_zeile(db, "test156r-a", "1")
    db.commit()
    _usd_netz(netz, [dict(_karte("001", 15960001), name=name)],
              [{"productId": 15960001, "subTypeName": "Normal", "marketPrice": 2.5}])

    asyncio.run(catalog_svc.fill_region_from_tcgplayer(db, "west"))

    db.expire_all()
    a = db.get(TcgdexCatalog, "test156r-a")
    assert (a.price_usd, a.price_usd_holo) == (Decimal("7.00"), Decimal("70.00"))


# ══ N8: Pocket-Aufräumen mit Rand-Leerraum ════════════════════════════════════


@pytest.mark.parametrize("serie_id", ["tcgp", " tcgp\t", "tcgp\n", "  tcgp"], ids=["glatt", "leer_tab", "newline", "leer"])
def test_n8_pocket_serie_raeumt_bestehende_katalogzeilen_auch_mit_rand_leerraum_auf(db, netz, serie_id):
    db.add(TcgdexCatalog(card_id="zq156r-8", region="west", set_id="zq156p", local_id="8", name="Digital",
                         price_eur=Decimal("1.00")))
    db.commit()
    netz.routen["/sets"] = [{"id": "zq156p", "name": "Pocket"}]
    netz.routen["sets/zq156p"] = {"id": "zq156p", "serie": {"id": serie_id},
                                  "cards": [{"id": "zq156r-8", "name": "Digital", "localId": "8"}]}

    asyncio.run(catalog_svc.sync_catalog(db))

    db.expire_all()
    assert db.get(TcgdexCatalog, "zq156r-8") is None                  # Selbstheilung auch bei " tcgp\t"
