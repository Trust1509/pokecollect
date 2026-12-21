"""
#163 Nacharbeit 1: dieselbe Klasse an den Nachbarstellen — kaputt wird nicht wie „fehlt"
behandelt, und kein Rückschritt gegenüber dem alten `==`-Vergleich.

K1 Preissatz-Seite: ganzzahlige Kommazahl als Kennung; unlesbare Kennung im Preissatz
K2 W2 vollständig: kaputtes extendedData/Number, beschädigter Mustername, alle fünf Spalten
K3 kaputter `subTypeName`
K4 W3 vollständig: kaputtes Preisobjekt, späterer kaputter Wert, OAuth, $ derselben Variante
K5 Variantenflags nur als echte Wahrheitswerte
K6 Kleinkram: Stempel/Tagesmodus im W3-Test, Serie in `_enrich`

Gemockt wird die Netzgrenze (httpx.MockTransport über das Netz-Fixture der NA2-Tests), dazu
der Wechselkurs `fx.usd_eur_rate` und der OAuth-Weg `pricing._cardmarket_oauth_fallback`
(Attrappe, die nur Aufrufe zählt). Der echte Produktpfad läuft gegen PostgreSQL. Alle
Eingaben erfunden.
"""

import asyncio
from datetime import datetime
from decimal import Decimal

import pytest

from app.models.card import PokemonCard, PreisHistorie
from app.models.pokemon_set import PokemonSet
from app.models.sealed import SealedCatalog
from app.models.setting import AppSetting
from app.models.tcgdex_catalog import TcgdexCatalog
from app.services import catalog as catalog_svc
from app.services import pricing, set_sync, tcgcsv
from app.services.pricing import pick_cardmarket_befund
from app.services.tcgdex import CardMarketPricing, Pricing, TcgdexCard, Variants

from test_156_na2_klasse import (  # noqa: F401 — Fixtures und Helfer
    Netz, netz, db, _usd_netz, _karte, _jetzt, _sets_sichern, _sets_zurueck,
)
from test_163_kaputte_fremdwerte import _alt_zeile, kurs  # noqa: F401

ALT = Decimal("40.00")


def _fuenf(a):
    return (a.price_usd, a.price_usd_holo, a.price_usd_reverse, a.price_usd_pokeball, a.price_usd_masterball)


FUENF_ALT = (Decimal("7.00"), Decimal("70.00"), Decimal("71.00"), Decimal("60.00"), Decimal("62.00"))


def _voll(db, card_id, lid, alt):
    """Alle fünf $-Spalten vorbelegt, alter Stempel."""
    _alt_zeile(db, card_id, lid, price_usd_reverse=Decimal("71.00"), price_usd_pokeball=Decimal("60.00"),
               price_usd_masterball=Decimal("62.00"), price_usd_updated=alt)


def _muster(nr, pid, was="Poke Ball"):
    return dict(_karte(nr, pid), name=f"Karte {nr} ({was} Pattern)")


# ══ K1: Preissatz-Seite ═══════════════════════════════════════════════════════


@pytest.mark.parametrize("prod_id, satz_id", [pytest.param(15960001, 15960001.0, id="satz_kommazahl"),
                                              pytest.param(15960001.0, 15960001, id="produkt_kommazahl"),
                                              pytest.param(15960001.0, "15960001", id="kommazahl_gegen_text")])
def test_k1_ganzzahlige_kommazahl_als_kennung_trifft_wie_vor_der_aenderung(db, netz, prod_id, satz_id):
    """Rückschritt-Wächter: `15960001.0 == 15960001` traf vorher; nullen darf es nicht."""
    _alt_zeile(db, "test156r-a", "1")
    db.commit()
    _usd_netz(netz, [_karte("001", prod_id)], [{"productId": satz_id, "subTypeName": "Normal", "marketPrice": 2.5}])

    asyncio.run(catalog_svc.fill_region_from_tcgplayer(db, "west"))

    db.expire_all()
    assert db.get(TcgdexCatalog, "test156r-a").price_usd == Decimal("2.5")


def test_k1_produkt_id_liest_nur_echte_ganzzahlen():
    for wert in (15960001, "15960001", 15960001.0):
        assert tcgcsv.produkt_id(wert) == 15960001
    for wert in (None, 1.5, True, "1.0", " 15960001", "15960001 ", [15960001], "abc", -1.0, 3e9, float("nan"),
                 float("inf"), 2**31):
        assert tcgcsv.produkt_id(wert) is None


UNLESBAR = [pytest.param(" 15960001", id="leerraum_vorn"), pytest.param("15960001 ", id="leerraum_hinten"),
            pytest.param(["15960001"], id="liste"), pytest.param("abc", id="text"), pytest.param(True, id="bool"),
            pytest.param(1.5, id="kommazahl"), pytest.param(None, id="null")]


@pytest.mark.parametrize("satz_id", UNLESBAR)
def test_k1_unlesbare_kennung_im_preissatz_laesst_karten_ohne_treffer_ihren_stand(db, netz, satz_id):
    alt = _jetzt(-3)
    _voll(db, "test156r-a", "1", alt)
    _alt_zeile(db, "test156r-b", "2", price_usd_updated=alt)
    db.commit()
    _usd_netz(netz, [_karte("001", 15960001), _karte("002", 15960002)], [
        {"productId": satz_id, "subTypeName": "Normal", "marketPrice": 2.5},          # gehört vielleicht zu 001
        {"productId": 15960002, "subTypeName": "Normal", "marketPrice": 3.5}])

    asyncio.run(catalog_svc.fill_region_from_tcgplayer(db, "west"))

    db.expire_all()
    a, b = db.get(TcgdexCatalog, "test156r-a"), db.get(TcgdexCatalog, "test156r-b")
    assert (_fuenf(a), a.price_usd_updated) == (FUENF_ALT, alt)                         # kein Treffer → Stand bleibt
    assert b.price_usd == Decimal("3.5") and b.price_usd_updated != alt                 # eindeutiger Treffer schreibt


def test_k1_muster_ohne_treffer_neben_unlesbarem_satz_sperrt_den_stand(db, netz):
    alt = _jetzt(-3)
    _voll(db, "test156r-a", "1", alt)
    db.commit()
    # Basis trifft, das Muster-Produkt nicht (sein Satz hat eine unlesbare Kennung)
    _usd_netz(netz, [_karte("001", 15960001), _muster("001", 15960011)], [
        {"productId": 15960001, "subTypeName": "Normal", "marketPrice": 2.5},
        {"productId": " 15960011", "subTypeName": "Normal", "marketPrice": 61.0}])

    asyncio.run(catalog_svc.fill_region_from_tcgplayer(db, "west"))

    db.expire_all()
    a = db.get(TcgdexCatalog, "test156r-a")
    assert (_fuenf(a), a.price_usd_updated) == (FUENF_ALT, alt)


def test_k1_kontrolle_unlesbarer_satz_ohne_preis_aendert_nichts_an_found_or_null(db, netz):
    alt = _jetzt(-3)
    _voll(db, "test156r-a", "1", alt)
    db.commit()
    _usd_netz(netz, [_karte("001", 15960001)], [
        {"productId": " 15960099", "subTypeName": "Normal", "marketPrice": None},         # unlesbar, aber ohne Preis
        {"productId": 15960002, "subTypeName": "Normal", "marketPrice": 3.5}])

    asyncio.run(catalog_svc.fill_region_from_tcgplayer(db, "west"))

    db.expire_all()
    a = db.get(TcgdexCatalog, "test156r-a")
    assert _fuenf(a) == (None, None, None, None, None) and a.price_usd_updated != alt   # echtes „fehlt" nullt wie vorher


# ══ K2: W2 vollständig ════════════════════════════════════════════════════════


@pytest.mark.parametrize("basis", [
    pytest.param({"productId": 15960001, "name": "Karte 001", "extendedData": {"name": "Number", "value": "001/100"}},
                 id="extdata_objekt"),
    pytest.param({"productId": 15960001, "name": "Karte 001", "extendedData": "x"}, id="extdata_text"),
    pytest.param({"productId": 15960001, "name": "Karte 001",
                  "extendedData": [{"name": "Number", "value": ["001/100"]}]}, id="number_liste"),
    pytest.param({"productId": 15960001, "name": "Karte 001",
                  "extendedData": [{"name": "Number", "value": {"a": 1}}]}, id="number_objekt"),
])
def test_k2_basis_mit_unlesbarer_nummer_neben_muster_sperrt_alle_fuenf_spalten(db, netz, basis):
    alt = _jetzt(-3)
    _voll(db, "test156r-a", "1", alt)
    _voll(db, "test156r-b", "2", alt)
    db.commit()
    _usd_netz(netz, [basis, _muster("001", 15960011), _muster("001", 15960012, "Master Ball"), _karte("002", 15960002)], [
        {"productId": 15960001, "subTypeName": "Normal", "marketPrice": 2.5},
        {"productId": 15960011, "subTypeName": "Normal", "marketPrice": 61.0},
        {"productId": 15960012, "subTypeName": "Normal", "marketPrice": 63.0},
        {"productId": 15960002, "subTypeName": "Normal", "marketPrice": 3.5}])

    asyncio.run(catalog_svc.fill_region_from_tcgplayer(db, "west"))

    db.expire_all()
    a, b = db.get(TcgdexCatalog, "test156r-a"), db.get(TcgdexCatalog, "test156r-b")
    assert (_fuenf(a), a.price_usd_updated) == (FUENF_ALT, alt)                         # Nummer ohne heile Basis
    assert b.price_usd == Decimal("3.5") and pricing._usd_stand_frisch(b.price_usd_updated)   # heile Basis läuft


def test_k2_kontrolle_verworfenes_sealed_ohne_number_sperrt_keine_karte(db, netz):
    """Ein Produkt mit kaputtem Namen, das nur KEINE Number hat (Sealed), kann zu keiner Karte gehören."""
    alt = _jetzt(-3)
    _alt_zeile(db, "test156r-a", "1", price_usd_updated=alt)
    db.commit()
    _usd_netz(netz, [_muster("001", 15960011), {"productId": 15960031, "name": 7, "extendedData": []}],
              [{"productId": 15960011, "subTypeName": "Normal", "marketPrice": 61.0}])

    asyncio.run(catalog_svc.fill_region_from_tcgplayer(db, "west"))

    db.expire_all()
    a = db.get(TcgdexCatalog, "test156r-a")
    assert (a.price_usd, a.price_usd_holo, a.price_usd_pokeball) == (None, None, Decimal("61.0"))   # wie bisher


@pytest.mark.parametrize("muster_name", ["Karte 001 (Poke\u0000 Ball Pattern)", "Karte 001 (Poke Ball Pattern)\x07",
                                          "Karte 001 (Poke\x1f Ball Pattern)"],
                         ids=["nul_im_muster", "steuerzeichen_am_ende", "us_im_muster"])
def test_k2_beschaedigter_mustername_wird_als_muster_erkannt_nicht_als_basis(db, netz, muster_name):
    """Ohne die Steuerzeichen-Behandlung in `product_pattern` gälte das Muster-Produkt als
    zweites Basisprodukt und schriebe 61,00 als Normalpreis (oder die Basis würde verdrängt)."""
    _alt_zeile(db, "test156r-a", "1", price_usd_pokeball=Decimal("60.00"))
    db.commit()
    _usd_netz(netz, [_karte("001", 15960001), dict(_karte("001", 15960011), name=muster_name)], [
        {"productId": 15960001, "subTypeName": "Normal", "marketPrice": 2.5},
        {"productId": 15960011, "subTypeName": "Normal", "marketPrice": 61.0}])

    asyncio.run(catalog_svc.fill_region_from_tcgplayer(db, "west"))

    db.expire_all()
    a = db.get(TcgdexCatalog, "test156r-a")
    assert (a.price_usd, a.price_usd_pokeball) == (Decimal("2.5"), Decimal("61.0"))


def test_k2_muster_mit_beschaedigtem_namen_allein_wird_nicht_zur_basis(db, netz):
    _alt_zeile(db, "test156r-a", "1")
    db.commit()
    _usd_netz(netz, [dict(_karte("001", 15960011), name="Karte 001 (Poke\u0000 Ball Pattern)")],
              [{"productId": 15960011, "subTypeName": "Normal", "marketPrice": 61.0}])

    asyncio.run(catalog_svc.fill_region_from_tcgplayer(db, "west"))

    db.expire_all()
    a = db.get(TcgdexCatalog, "test156r-a")
    assert a.price_usd is None and a.price_usd_pokeball == Decimal("61.0")             # nie 61 als Normalpreis


@pytest.mark.parametrize("name", [123, ["x"]], ids=["zahl", "liste"])
def test_k2_heile_basis_neben_verworfenem_produkt_derselben_nummer_sperrt_ebenfalls(db, netz, name):
    """Mutant `if key in gesperrte_nummern and p is None`: das verworfene Produkt ist in
    Wahrheit das Muster — `price_usd_pokeball` darf nicht genullt werden."""
    alt = _jetzt(-3)
    _voll(db, "test156r-a", "1", alt)
    db.commit()
    _usd_netz(netz, [_karte("001", 15960001), dict(_karte("001", 15960011), name=name)], [
        {"productId": 15960001, "subTypeName": "Normal", "marketPrice": 2.5},
        {"productId": 15960011, "subTypeName": "Normal", "marketPrice": 61.0}])

    asyncio.run(catalog_svc.fill_region_from_tcgplayer(db, "west"))

    db.expire_all()
    a = db.get(TcgdexCatalog, "test156r-a")
    assert (_fuenf(a), a.price_usd_updated) == (FUENF_ALT, alt)


def test_k2_alle_fuenf_spalten_bleiben_beim_verworfenen_basisprodukt(db, netz):
    alt = _jetzt(-3)
    _voll(db, "test156r-a", "1", alt)
    db.commit()
    _usd_netz(netz, [dict(_karte("001", 15960001), name=123), _muster("001", 15960011), _muster("001", 15960012, "Master Ball")], [
        {"productId": 15960001, "subTypeName": "Normal", "marketPrice": 2.5},
        {"productId": 15960011, "subTypeName": "Normal", "marketPrice": 61.0},
        {"productId": 15960012, "subTypeName": "Normal", "marketPrice": 63.0}])

    asyncio.run(catalog_svc.fill_region_from_tcgplayer(db, "west"))

    db.expire_all()
    a = db.get(TcgdexCatalog, "test156r-a")
    assert (_fuenf(a), a.price_usd_updated) == (FUENF_ALT, alt)


# ══ K3: kaputter subTypeName ═════════════════════════════════════════════════


@pytest.mark.parametrize("saetze", [
    pytest.param([{"productId": 15960001, "subTypeName": "Holofoil", "marketPrice": 40.0},
                  {"productId": 15960001, "subTypeName": ["Normal"], "marketPrice": 2.5}], id="normal_liste"),
    pytest.param([{"productId": 15960001, "subTypeName": "Normal", "marketPrice": 2.5},
                  {"productId": 15960001, "subTypeName": 7, "marketPrice": 71.0}], id="holo_zahl"),
])
def test_k3_kaputter_subtyp_laesst_den_stand_der_karte_stehen(db, netz, saetze):
    alt = _jetzt(-3)
    _voll(db, "test156r-a", "1", alt)
    _alt_zeile(db, "test156r-b", "2", price_usd_updated=alt)
    db.commit()
    _usd_netz(netz, [_karte("001", 15960001), _karte("002", 15960002)],
              saetze + [{"productId": 15960002, "subTypeName": "Normal", "marketPrice": 3.5}])

    asyncio.run(catalog_svc.fill_region_from_tcgplayer(db, "west"))

    db.expire_all()
    a, b = db.get(TcgdexCatalog, "test156r-a"), db.get(TcgdexCatalog, "test156r-b")
    assert (_fuenf(a), a.price_usd_updated) == (FUENF_ALT, alt)                         # nie der Holo-Preis als Normalpreis
    assert b.price_usd == Decimal("3.5")                                                # Nachbar mit heilen Sätzen


def test_k3_sealed_mit_kaputtem_subtyp_bekommt_keinen_preis(db, netz):
    _usd_netz(netz, [{"productId": 15960031, "name": "Booster Box", "extendedData": []}],
              [{"productId": 15960031, "subTypeName": 5, "marketPrice": 90.0}])
    db.add(TcgdexCatalog(card_id="test156r-a", region="west", set_id="zq156n", set_code="ZQ156R", local_id="1"))
    db.commit()

    asyncio.run(catalog_svc.fill_region_from_tcgplayer(db, "west"))

    db.expire_all()
    s = db.get(SealedCatalog, 15960031)
    assert s is not None and s.price_usd is None


# ══ K4: W3 vollständig ════════════════════════════════════════════════════════

REVERSE = {"holo": False, "reverse": True}


def _karte_mit_wert(db, cid="zq156r-n1", folierung="Reverse Holo", alt=ALT, **katalog):
    kw = dict(price_usd=Decimal("0.12"), price_usd_updated=_jetzt(-1))
    kw.update(katalog)
    db.add(TcgdexCatalog(card_id=cid, region="west", set_id="zq156n", local_id="1", **kw))
    c = PokemonCard(kartenname="ZQ156R K4", besessen=True, set_id="zq156n", karten_nr="1", sprache="EN",
                    folierung=folierung, wert_eur=alt, wert_aktualisiert=datetime(2026, 1, 1), tcgdex_card_id=cid)
    db.add(c)
    db.flush()
    karte = c.id
    db.commit()
    return karte


def _unveraendert(db, karte, alt=ALT):
    db.expire_all()
    c = db.get(PokemonCard, karte)
    assert c.wert_eur == alt
    assert c.wert_aktualisiert == datetime(2026, 1, 1)                                  # Bewertungsstempel unberührt
    assert db.query(PreisHistorie).filter(PreisHistorie.karte_id == karte).count() == 0


@pytest.mark.parametrize("cm", [pytest.param("kaputt", id="text"), pytest.param([], id="liste"),
                                pytest.param(5, id="zahl"), pytest.param(True, id="bool")])
def test_k4_kaputtes_preisobjekt_ist_kaputt_nicht_fehlt(db, netz, kurs, cm):
    karte = _karte_mit_wert(db)
    netz.routen["sets/zq156n/1"] = {"id": "zq156n-1", "variants": REVERSE, "pricing": {"cardmarket": cm}}

    asyncio.run(pricing.refresh_prices_for_cards(db, [karte]))

    _unveraendert(db, karte)                                                            # nicht 0,11 (Normal-$)


def test_k4_kontrolle_preisobjekt_fehlt_geht_wie_vorher_auf_den_dollar_weg(db, netz, kurs):
    karte = _karte_mit_wert(db)
    netz.routen["sets/zq156n/1"] = {"id": "zq156n-1", "variants": REVERSE, "pricing": {"cardmarket": None}}

    asyncio.run(pricing.refresh_prices_for_cards(db, [karte]))

    db.expire_all()
    assert db.get(PokemonCard, karte).wert_eur == Decimal("0.11")


@pytest.mark.parametrize("modus", ["30d_avg", "daily"])
def test_k4_spaeter_kaputter_wert_der_eigenen_variante_in_der_kette(db, netz, kurs, modus):
    """avg30-holo fehlt, avg30 (Normal) ist gültig, avg7-holo ist kaputt: der Normalpreis darf
    nicht früh gewinnen — unabhängig von der Reihenfolge der Kette."""
    db.add(AppSetting(key="price_source", value=modus))
    karte = _karte_mit_wert(db)
    netz.routen["sets/zq156n/1"] = {"id": "zq156n-1", "variants": REVERSE, "pricing": {"cardmarket": {
        "avg30-holo": None, "avg30": 0.10, "avg7-holo": "kaputt", "avg1": 0.10}}}
    try:
        asyncio.run(pricing.refresh_prices_for_cards(db, [karte]))
        _unveraendert(db, karte)
    finally:
        db.rollback()
        db.query(AppSetting).filter(AppSetting.key == "price_source").delete()
        db.commit()


def test_k4_befund_reihenfolgeunabhaengig_und_gueltiger_eigener_wert_gewinnt():
    cm = CardMarketPricing.model_validate
    assert pick_cardmarket_befund(cm({"avg30": 0.10, "avg7-holo": "x"}), "Holo") == (None, True)
    assert pick_cardmarket_befund(cm({"avg30-holo": 12.5, "avg7-holo": "x", "avg30": 0.10}), "Holo") == (Decimal("12.5"), False)
    assert pick_cardmarket_befund(cm({"avg30-holo": "x", "avg7-holo": 8.0, "avg30": 0.10}), "Holo") == (Decimal("8.0"), False)
    assert pick_cardmarket_befund(cm({"avg1-holo": None, "avg1": 0.10, "trend-holo": "x"}), "Holo", "daily") == (None, True)


def test_k4_kein_oauth_bei_kaputt_aber_bei_fehlt(db, netz, kurs, monkeypatch):
    aufrufe = []
    monkeypatch.setattr(pricing, "_cardmarket_oauth_fallback",
                        lambda d, c: aufrufe.append(c.id) or Decimal("3.33"))
    karte = _karte_mit_wert(db)
    netz.routen["sets/zq156n/1"] = {"id": "zq156n-1", "variants": REVERSE, "pricing": {"cardmarket": {
        "avg30": 0.10, "avg30-holo": "kaputt"}}}
    asyncio.run(pricing.refresh_prices_for_cards(db, [karte]))
    assert aufrufe == []                                                                # kaputt: kein unfolierter Ersatz
    _unveraendert(db, karte)

    netz.routen["sets/zq156n/1"] = {"id": "zq156n-1", "variants": REVERSE, "pricing": {"cardmarket": {
        "avg30-holo": None}}}                                                           # nur „fehlt"
    asyncio.run(pricing.refresh_prices_for_cards(db, [karte]))
    assert aufrufe == [karte]                                                           # wie bisher
    db.expire_all()
    assert db.get(PokemonCard, karte).wert_eur == Decimal("3.33")


def test_k4_dollar_derselben_variante_bewertet_weiter_aber_keine_andere(db, netz, kurs):
    # Holo-Karte: Holofoil-$ vorhanden → bewertet mit diesem
    holo = _karte_mit_wert(db, cid="zq156r-n2", folierung="Holo", price_usd_holo=Decimal("50.00"))
    netz.routen["sets/zq156n/1"] = {"id": "zq156n-1", "variants": {"holo": True, "normal": True}, "pricing": {
        "cardmarket": {"avg30": 0.10, "avg30-holo": "kaputt"}}}
    asyncio.run(pricing.refresh_prices_for_cards(db, [holo]))
    db.expire_all()
    assert db.get(PokemonCard, holo).wert_eur == Decimal("45.00")                       # 50 $ × 0,90
    assert [h.quelle for h in db.query(PreisHistorie).filter(PreisHistorie.karte_id == holo)] == [
        "tcgplayer-usd@0.90/holo"]
    # Reverse-Karte mit Reverse-$ → dieser; ohne Reverse-$ → alter Wert (nie der Normal-$)
    rev = _karte_mit_wert(db, cid="zq156r-n3", price_usd_reverse=Decimal("20.00"))
    netz.routen["sets/zq156n/1"] = {"id": "zq156n-1", "variants": REVERSE, "pricing": {"cardmarket": {
        "avg30": 0.10, "avg30-holo": "kaputt"}}}
    asyncio.run(pricing.refresh_prices_for_cards(db, [rev]))
    db.expire_all()
    assert db.get(PokemonCard, rev).wert_eur == Decimal("18.00")
    ohne = _karte_mit_wert(db, cid="zq156r-n4")
    asyncio.run(pricing.refresh_prices_for_cards(db, [ohne]))
    _unveraendert(db, ohne)


# ══ K5: Variantenflags ════════════════════════════════════════════════════════

KAPUTTE_FLAGS = [pytest.param({"holo": "true"}, id="text_true"), pytest.param({"holo": "false"}, id="text_false"),
                 pytest.param({"holo": 1}, id="eins"), pytest.param({"holo": 0}, id="null_zahl"),
                 pytest.param({"normal": [True]}, id="liste"), pytest.param({"firstEdition": "false"}, id="first_text"),
                 pytest.param({"reverse": 1}, id="reverse_eins")]


def _spalte(flag):
    return "firstedition" if flag == "firstEdition" else flag


@pytest.mark.parametrize("flags", KAPUTTE_FLAGS)
def test_k5_flags_nur_als_echte_wahrheitswerte(flags):
    v = Variants.model_validate(flags)
    assert v.kaputt is True and v.kaputt_flags == list(flags)
    werte = TcgdexCard.model_validate({"id": "x", "variants": flags}).variants_werte()
    for flag in flags:
        assert _spalte(flag) not in werte                                               # nur das kaputte Flag fehlt
    assert len(werte) == 3                                                              # die anderen sind heil
    heil = Variants.model_validate({"holo": True, "normal": None})                      # null = fehlt = False
    assert (heil.kaputt, heil.holo, heil.normal) == (False, True, False)
    assert TcgdexCard.model_validate({"id": "x", "variants": {"holo": True}}).variants_werte()["holo"] is True
    assert TcgdexCard.model_validate({"id": "x"}).variants_werte() == {}


def test_k5_kaputt_markierung_kommt_nie_von_aussen():
    """Fremddaten dürfen den Befund nicht steuern (Mutant: Schlüssel nicht entfernt)."""
    assert Variants.model_validate({"holo": True, "kaputt_flags": ["holo"], "kaputt": True}).kaputt_flags == []
    assert Variants.model_validate({"holo": "x", "kaputt_flags": []}).kaputt_flags == ["holo"]
    pr = Pricing.model_validate({"cardmarket": {"avg30": 1.0}, "cardmarket_kaputt": True})
    assert pr.cardmarket_kaputt is False and pr.cardmarket is not None
    assert Pricing.model_validate({"cardmarket": "x", "cardmarket_kaputt": False}).cardmarket_kaputt is True


@pytest.mark.parametrize("flags", KAPUTTE_FLAGS)
def test_k5_kaputtes_flag_ueberschreibt_nur_seine_eigene_spalte_nicht(db, netz, flags):
    db.add(TcgdexCatalog(card_id="test156r-a", region="west", local_id="1", variants_holo=True, variants_normal=True,
                         variants_reverse=True, variants_firstedition=True))
    db.add(TcgdexCatalog(card_id="test156r-b", region="west", local_id="2", variants_holo=True))
    db.commit()
    heile = {"holo": True, "normal": True, "reverse": False, "firstEdition": False}
    netz.routen["cards/test156r-a"] = {"id": "test156r-a", "variants": {**heile, **flags}}
    netz.routen["cards/test156r-b"] = {"id": "test156r-b", "variants": {"holo": False, "normal": True}}  # sauber

    asyncio.run(catalog_svc.enrich_catalog(db, limit=100000))

    db.expire_all()
    a, b = db.get(TcgdexCatalog, "test156r-a"), db.get(TcgdexCatalog, "test156r-b")
    kaputt = {_spalte(f) for f in flags}
    for spalte in ("holo", "normal", "reverse", "firstedition"):
        wert = getattr(a, f"variants_{spalte}")
        erwartet = True if spalte in kaputt else {"holo": True, "normal": True, "reverse": False, "firstedition": False}[spalte]
        assert wert is erwartet, spalte                                                 # kaputt: alt; heil: neu (auch False)
    assert a.enriched is True
    assert (b.variants_holo, b.variants_normal) == (False, True)                       # Kontrolle: heil schreibt (auch False)


HOLO_KAPUTT = [pytest.param({"holo": "true"}, id="text_true"), pytest.param({"holo": "false"}, id="text_false"),
               pytest.param({"holo": 1}, id="eins"), pytest.param({"holo": 0}, id="null_zahl")]


@pytest.mark.parametrize("flags", HOLO_KAPUTT)
def test_k5_reverse_mit_kaputtem_holo_flag_bleibt_unsicher(db, netz, kurs, flags):
    karte = _karte_mit_wert(db)
    netz.routen["sets/zq156n/1"] = {"id": "zq156n-1", "variants": {"reverse": True, **flags},
                                    "pricing": {"cardmarket": {"avg30": 0.10, "avg30-holo": 12.5}}}

    asyncio.run(pricing.refresh_prices_for_cards(db, [karte]))

    _unveraendert(db, karte)                                                            # Kettenwahl unsicher → nichts


@pytest.mark.parametrize("folierung, variants, cm, erwartet", [
    pytest.param(None, {"normal": True, "firstEdition": "false"}, {"avg30": 5.0}, "5.00", id="normal_first_kaputt"),
    pytest.param(None, {"normal": 1, "holo": False}, {"avg30": 5.0}, "5.00", id="normal_selbst_kaputt"),
    pytest.param("Holo", {"holo": True, "normal": 1}, {"avg30": 0.10, "avg30-holo": 12.5}, "12.50", id="holo_normal_kaputt"),
    pytest.param("Holo", {"holo": "true", "normal": True}, {"avg30": 0.10, "avg30-holo": 12.5}, "12.50",
                 id="holo_karte_holo_flag_kaputt_nur_reverse_haengt_daran"),
    pytest.param("Reverse Holo", {"holo": False, "reverse": True, "firstEdition": "false"},
                 {"avg30": 0.10, "avg30-holo": 12.5}, "12.50", id="reverse_heiles_holo_first_kaputt"),
    pytest.param("Reverse Holo", {"holo": True, "reverse": [1]}, {"avg30": 0.10, "avg30-holo": 12.5}, "0.10",
                 id="reverse_flag_selbst_kaputt_echtes_holo_basiskette"),
])
def test_k5_irrelevantes_kaputtes_flag_sperrt_den_euro_nicht(db, netz, kurs, folierung, variants, cm, erwartet):
    """Rückschritt-Wächter (NA2/M1): ein Flag, das die Kettenwahl dieser Karte nicht steuert,
    darf den gültigen Cardmarket-€ nicht durch den $-Weg ersetzen."""
    karte = _karte_mit_wert(db, folierung=folierung)
    netz.routen["sets/zq156n/1"] = {"id": "zq156n-1", "variants": variants, "pricing": {"cardmarket": cm}}

    asyncio.run(pricing.refresh_prices_for_cards(db, [karte]))

    db.expire_all()
    assert db.get(PokemonCard, karte).wert_eur == Decimal(erwartet)
    assert [h.quelle for h in db.query(PreisHistorie).filter(PreisHistorie.karte_id == karte)] == ["tcgdex-cardmarket"]


# ══ NA2 ═══════════════════════════════════════════════════════════════════════

SKALAR_NUMBER = [pytest.param(True, id="bool"), pytest.param(1.0, id="float"), pytest.param(1.5, id="kommazahl"),
                 pytest.param("", id="leer"), pytest.param("  ", id="leerraum")]


@pytest.mark.parametrize("nummer", SKALAR_NUMBER)
def test_m2_basis_mit_unlesbarem_skalar_number_neben_muster_sperrt_den_stand(db, netz, nummer):
    alt = _jetzt(-3)
    _voll(db, "test156r-a", "1", alt)
    _voll(db, "test156r-b", "2", alt)
    db.commit()
    basis = {"productId": 15960001, "name": "Karte 001", "extendedData": [{"name": "Number", "value": nummer}]}
    _usd_netz(netz, [basis, _muster("001", 15960011), _karte("002", 15960002)], [
        {"productId": 15960001, "subTypeName": "Normal", "marketPrice": 2.5},
        {"productId": 15960011, "subTypeName": "Normal", "marketPrice": 61.0},
        {"productId": 15960002, "subTypeName": "Normal", "marketPrice": 3.5}])

    asyncio.run(catalog_svc.fill_region_from_tcgplayer(db, "west"))

    db.expire_all()
    a, b = db.get(TcgdexCatalog, "test156r-a"), db.get(TcgdexCatalog, "test156r-b")
    assert (_fuenf(a), a.price_usd_updated) == (FUENF_ALT, alt)
    assert b.price_usd == Decimal("3.5") and pricing._usd_stand_frisch(b.price_usd_updated)   # heile Basis schreibt


def test_m2_kontrolle_sealed_ohne_number_eintrag_bleibt_sealed(db, netz):
    _usd_netz(netz, [{"productId": 15960031, "name": "Booster Box", "extendedData": [{"name": "Rarity", "value": "x"}]}],
              [{"productId": 15960031, "subTypeName": "Normal", "marketPrice": 90.0}])
    db.add(TcgdexCatalog(card_id="test156r-a", region="west", set_id="zq156n", set_code="ZQ156R", local_id="1"))
    db.commit()

    asyncio.run(catalog_svc.fill_region_from_tcgplayer(db, "west"))

    db.expire_all()
    s = db.get(SealedCatalog, 15960031)
    assert s is not None and s.price_usd == Decimal("90.0")


@pytest.mark.parametrize("sondernummer", [pytest.param("TG01/TG30", id="tg"), pytest.param("SVP001", id="svp"),
                                          pytest.param("177a/165", id="buchstabe"), pytest.param("abc", id="text")])
def test_m2_gueltige_sondernummer_friert_muster_nummern_nicht_ein(db, netz, sondernummer):
    """Arbiter #163: ein heiles Produkt mit Sondernummer (Text, nicht „unsere" Nummer) ist
    keine unlesbare Quelle — eine Nummer mit nur einem Muster-Produkt schreibt frisch wie auf main."""
    alt = _jetzt(-3)
    _voll(db, "test156r-a", "1", alt)
    _voll(db, "test156r-b", "2", alt)
    db.commit()
    sonder = {"productId": 15960041, "name": "Sonderkarte", "extendedData": [{"name": "Number", "value": sondernummer}]}
    _usd_netz(netz, [sonder, _muster("001", 15960011), _karte("002", 15960002)], [
        {"productId": 15960041, "subTypeName": "Holofoil", "marketPrice": 9.0},
        {"productId": 15960011, "subTypeName": "Normal", "marketPrice": 61.0},
        {"productId": 15960002, "subTypeName": "Normal", "marketPrice": 3.5}])

    asyncio.run(catalog_svc.fill_region_from_tcgplayer(db, "west"))

    db.expire_all()
    a, b = db.get(TcgdexCatalog, "test156r-a"), db.get(TcgdexCatalog, "test156r-b")
    assert a.price_usd_pokeball == Decimal("61.0")
    assert a.price_usd_updated != alt and pricing._usd_stand_frisch(a.price_usd_updated)
    assert b.price_usd == Decimal("3.5") and pricing._usd_stand_frisch(b.price_usd_updated)
    assert db.get(SealedCatalog, 15960041) is None                                     # Sondernummer ist kein Sealed


def test_m2_number_null_bleibt_sealed_und_sperrt_nichts(db, netz):
    """Arbiter #163: `Number: null` heißt „fehlt" (wie subTypeName/Flags/dexId) — Sealed mit Preis wie auf main."""
    alt = _jetzt(-3)
    _voll(db, "test156r-a", "1", alt)
    db.commit()
    box = {"productId": 15960031, "name": "Booster Box", "extendedData": [{"name": "Number", "value": None}]}
    _usd_netz(netz, [box, _muster("001", 15960011)], [
        {"productId": 15960031, "subTypeName": "Normal", "marketPrice": 90.0},
        {"productId": 15960011, "subTypeName": "Normal", "marketPrice": 61.0}])

    asyncio.run(catalog_svc.fill_region_from_tcgplayer(db, "west"))

    db.expire_all()
    s = db.get(SealedCatalog, 15960031)
    assert s is not None and s.price_usd == Decimal("90.0")
    a = db.get(TcgdexCatalog, "test156r-a")
    assert a.price_usd_pokeball == Decimal("61.0") and a.price_usd_updated != alt


@pytest.mark.parametrize("erster, kaputt, name", [
    pytest.param(None, ["001/100"], "Karte 001", id="null_liste"),
    pytest.param("TG01/TG30", ["001/100"], "Karte 001", id="tg_liste"),
    pytest.param(None, True, "Karte 001", id="null_bool"),
    pytest.param("TG01/TG30", "", "Karte 001", id="tg_leer"),
    pytest.param(None, True, 7, id="null_bool_name_kaputt"),
    pytest.param("TG01/TG30", "", 7, id="tg_leer_name_kaputt")])
def test_m2_spaeterer_kaputter_number_eintrag_sperrt_weiter(db, netz, erster, kaputt, name):
    """Codex-Fund zum Arbiter-Fix: verworfenes Produkt mit [null|TG01, Liste] neben einem Muster-Produkt —
    die Nummer ist unlesbar, der alte $-Stand bleibt ganz stehen."""
    alt = _jetzt(-3)
    _voll(db, "test156r-a", "1", alt)
    db.commit()
    produkt = {"productId": 15960001, "name": name,
               "extendedData": [{"name": "Number", "value": erster}, {"name": "Number", "value": kaputt}]}
    _usd_netz(netz, [produkt, _muster("001", 15960011)], [
        {"productId": 15960001, "subTypeName": "Normal", "marketPrice": 2.5},
        {"productId": 15960011, "subTypeName": "Normal", "marketPrice": 61.0}])

    asyncio.run(catalog_svc.fill_region_from_tcgplayer(db, "west"))

    db.expire_all()
    a = db.get(TcgdexCatalog, "test156r-a")
    assert (_fuenf(a), a.price_usd_updated) == (FUENF_ALT, alt)


@pytest.mark.parametrize("nummer, gesperrt", [pytest.param("TG01/TG30", False, id="sondertext"),
                                              pytest.param(None, False, id="null"),
                                              pytest.param(True, True, id="bool")])
def test_m2_verworfenes_produkt_mit_kaputtem_namen(db, netz, nummer, gesperrt):
    """Codex-NIT: `name` kaputt (Produkt verworfen) — Sondertext/null sperren nicht, true sperrt."""
    alt = _jetzt(-3)
    _voll(db, "test156r-a", "1", alt)
    db.commit()
    verworfen = {"productId": 15960041, "name": 7, "extendedData": [{"name": "Number", "value": nummer}]}
    _usd_netz(netz, [verworfen, _muster("001", 15960011)], [
        {"productId": 15960011, "subTypeName": "Normal", "marketPrice": 61.0}])

    asyncio.run(catalog_svc.fill_region_from_tcgplayer(db, "west"))

    db.expire_all()
    a = db.get(TcgdexCatalog, "test156r-a")
    if gesperrt:
        assert (_fuenf(a), a.price_usd_updated) == (FUENF_ALT, alt)
    else:
        assert a.price_usd_pokeball == Decimal("61.0") and a.price_usd_updated != alt


def test_m2_nummer_unlesbar_einheit():
    def prod(v):
        return {"extendedData": [{"name": "Number", "value": v}]}
    for v in (True, 1.0, 1.5, "", "  ", "\t"):
        assert tcgcsv.nummer_unlesbar(prod(v)) is True, v
    for v in (None, "TG01/TG30", "SVP001", "177a", "abc", "001/100", 5):
        assert tcgcsv.nummer_unlesbar(prod(v)) is False, v
    assert tcgcsv.nummer_unlesbar({"extendedData": {"name": "Number"}}) is True
    # Codex-Funde: mehrere Number-Einträge — ein kaputter Wert an späterer Stelle zählt
    for erster in (None, "TG01/TG30", "001/100"):
        for kaputt in (["001/100"], {"a": 1}, True, 1.0, 1.5, "", "  "):
            ed = [{"name": "Number", "value": erster}, {"name": "Number", "value": kaputt}]
            assert tcgcsv.nummer_unlesbar({"extendedData": ed}) is True, (erster, kaputt)
    for zweiter in (None, "TG01/TG30", "001/100", 5):
        ed = [{"name": "Number", "value": "SVP001"}, {"name": "Number", "value": zweiter}]
        assert tcgcsv.nummer_unlesbar({"extendedData": ed}) is False, zweiter
    assert tcgcsv.nummer_unlesbar({"extendedData": [{"name": "Rarity", "value": "x"}]}) is False
    assert tcgcsv.nummer_unlesbar({}) is False


def test_m3_fehlender_oder_null_subtyp_ist_fehlt_nicht_kaputt(db, netz):
    for satz in ({"productId": 15960001, "marketPrice": 2.5}, {"productId": 15960001, "subTypeName": None, "marketPrice": 2.5}):
        db.query(TcgdexCatalog).filter(TcgdexCatalog.card_id == "test156r-a").delete()
        _alt_zeile(db, "test156r-a", "1")
        db.commit()
        _usd_netz(netz, [_karte("001", 15960001)], [satz])

        asyncio.run(catalog_svc.fill_region_from_tcgplayer(db, "west"))

        db.expire_all()
        a = db.get(TcgdexCatalog, "test156r-a")
        assert a.price_usd == Decimal("2.5")                                            # „sonst der erste Satz" wie vorher
    assert tcgcsv.subtyp_unsicher([{"productId": 1, "marketPrice": 2.5}], 1) is False


def test_m4_kaputter_subtyp_im_satz_eines_muster_produkts_sperrt(db, netz):
    alt = _jetzt(-3)
    _voll(db, "test156r-a", "1", alt)
    db.commit()
    _usd_netz(netz, [_karte("001", 15960001), _muster("001", 15960011)], [
        {"productId": 15960001, "subTypeName": "Normal", "marketPrice": 2.5},
        {"productId": 15960011, "subTypeName": ["Normal"], "marketPrice": 61.0}])

    asyncio.run(catalog_svc.fill_region_from_tcgplayer(db, "west"))

    db.expire_all()
    a = db.get(TcgdexCatalog, "test156r-a")
    assert (_fuenf(a), a.price_usd_updated) == (FUENF_ALT, alt)


def test_m4_kaputter_subtyp_ohne_preis_ist_kein_hindernis(db, netz):
    """Mutant: Bedingung `marketPrice is not None` gestrichen — ein Satz ohne Preis kann nichts verfälschen."""
    _alt_zeile(db, "test156r-a", "1")
    db.commit()
    _usd_netz(netz, [_karte("001", 15960001)], [
        {"productId": 15960001, "subTypeName": "Normal", "marketPrice": 2.5},
        {"productId": 15960001, "subTypeName": 7, "marketPrice": None}])

    asyncio.run(catalog_svc.fill_region_from_tcgplayer(db, "west"))

    db.expire_all()
    assert db.get(TcgdexCatalog, "test156r-a").price_usd == Decimal("2.5")


# ══ K6: Kleinkram ═════════════════════════════════════════════════════════════


def test_k6_kaputte_serie_im_enrich_faellt_nicht_auf_den_logo_pfad_zurueck(db, netz):
    db.add(PokemonSet(code="ZQ156RE", name="ZQ156R Bestehend", set_id="ZQ156RE1", series_id="alt"))
    db.commit()
    netz.routen["/sets"] = [{"id": "ZQ156RE1", "name": "ZQ156R Neu", "logo": "https://assets.tcgdex.net/en/sv/zq156/logo"}]
    netz.routen["sets/ZQ156RE1"] = {"name": "ZQ156R Neu", "serie": "tcgp"}
    vorher = _sets_sichern(db)
    db.rollback()
    try:
        asyncio.run(set_sync.sync_sets())
        db.expire_all()
        assert db.get(PokemonSet, "ZQ156RE").series_id == "alt"                          # nicht „sv" aus dem Logo
    finally:
        _sets_zurueck(db, vorher)
