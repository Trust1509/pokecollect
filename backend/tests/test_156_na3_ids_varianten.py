"""
#156 Nacharbeit 3: Fremdwerte als Schlüssel/Fallback erst nach der Typprüfung,
und „kaputt ≠ fehlt".

1 unhashbare Ids (serie.id, Karten-id) kippen den Sync nicht
2 kaputter Holo-Preis weicht nicht auf den Normalpreis aus
3 `tcgplayer.normal` kein Objekt → kein Holo-Preis in `price_usd`
4 Produkt-name/extendedData falsch typisiert → nur das Produkt fällt weg
5 unbrauchbare productId nullt keinen alten $-Stand
6 Set-Dublette nach Savepoint-Fehler auf bestehender Zeile

Gemockt wird NUR die Netzgrenze (httpx.MockTransport über das Netz-Fixture der NA2-
Tests); der echte Produktpfad läuft. Alle Eingaben erfunden.
"""

import asyncio
from decimal import Decimal

import pytest
from sqlalchemy import text

from app.models.card import PokemonCard, PreisHistorie
from app.models.pokemon_set import PokemonSet
from app.models.tcgdex_catalog import TcgdexCatalog
from app.services import catalog as catalog_svc
from app.services import pricing, set_sync
from app.services.tcgdex import Pricing

from test_156_na2_klasse import (  # noqa: F401 — Fixtures und Helfer
    Netz, netz, db, _usd_netz, _karte, _jetzt, _trigger, _sets_sichern, _sets_zurueck,
)

NAN = float("nan")


# ══ 1: unhashbare Ids ════════════════════════════════════════════════════════

UNHASHBAR = [pytest.param([], id="liste"), pytest.param({}, id="objekt"), pytest.param(["tcgp"], id="liste_tcgp"),
             pytest.param({"a": 1}, id="objekt_gefuellt")]


@pytest.mark.parametrize("serie_id", UNHASHBAR)
def test_f1_set_sync_serie_id_unhashbar_kippt_die_nachbarn_nicht(db, netz, serie_id):
    netz.routen["/sets"] = [{"id": "ZQ156RX", "name": "ZQ156R Stoerer"}, {"id": "ZQ156RY", "name": "ZQ156R Nachbar"}]
    netz.routen["sets/ZQ156RX"] = {"serie": {"id": serie_id}}
    netz.routen["sets/ZQ156RY"] = {"serie": {"id": "zq"}}
    vorher = _sets_sichern(db)
    db.rollback()
    try:
        asyncio.run(set_sync.sync_sets())
        db.expire_all()
        assert db.query(PokemonSet).filter(PokemonSet.set_id == "ZQ156RY").count() == 1      # Nachbar da
        assert db.query(PokemonSet).filter(PokemonSet.set_id == "ZQ156RX").count() == 0      # Störer übersprungen
    finally:
        _sets_zurueck(db, vorher)


def test_f1_set_sync_kontrolle_pocket_serie_bleibt_ausgeschlossen(db, netz):
    netz.routen["/sets"] = [{"id": "ZQ156RP", "name": "ZQ156R Pocket"}, {"id": "ZQ156RY", "name": "ZQ156R Nachbar"}]
    netz.routen["sets/ZQ156RP"] = {"serie": {"id": "tcgp"}}
    netz.routen["sets/ZQ156RY"] = {"serie": {"id": "zq"}}
    vorher = _sets_sichern(db)
    db.rollback()
    try:
        asyncio.run(set_sync.sync_sets())
        db.expire_all()
        assert db.query(PokemonSet).filter(PokemonSet.set_id == "ZQ156RP").count() == 0
        assert db.query(PokemonSet).filter(PokemonSet.set_id == "ZQ156RY").count() == 1
    finally:
        _sets_zurueck(db, vorher)


@pytest.mark.parametrize("karten_id", [[ "zq156r-2" ], {"x": 1}], ids=["liste", "objekt"])
def test_f1_sync_catalog_karten_id_unhashbar(db, netz, karten_id):
    db.add(PokemonSet(code="ZQ156R", name="ZQ156R Testset", set_id="zq156n"))
    db.commit()
    netz.routen["/sets"] = [{"id": "zq156n", "name": "ZQ156R Testset"}]
    netz.routen["sets/zq156n"] = {"id": "zq156n", "serie": {"id": "zq"}, "cards": [
        {"id": "zq156r-1", "name": "Gut", "localId": "1"},
        {"id": karten_id, "name": "Stoerer", "localId": "2"}]}

    asyncio.run(catalog_svc.sync_catalog(db))

    db.expire_all()
    assert db.get(TcgdexCatalog, "zq156r-1").name == "Gut"
    assert db.query(TcgdexCatalog).filter(TcgdexCatalog.name == "Stoerer").count() == 0


@pytest.mark.parametrize("serie_id", UNHASHBAR)
def test_f1_sync_catalog_serie_id_unhashbar_im_west_set(db, netz, serie_id):
    netz.routen["/sets"] = [{"id": "zq156x", "name": "Stoerer"}, {"id": "zq156n", "name": "Gut"}]
    netz.routen["sets/zq156x"] = {"id": "zq156x", "serie": {"id": serie_id},
                                  "cards": [{"id": "zq156r-9", "name": "Stoerer", "localId": "9"}]}
    netz.routen["sets/zq156n"] = {"id": "zq156n", "serie": {"id": "zq"}, "cards": [
        {"id": "zq156r-1", "name": "Gut", "localId": "1"}]}

    asyncio.run(catalog_svc.sync_catalog(db))

    db.expire_all()
    assert db.get(TcgdexCatalog, "zq156r-1").name == "Gut"
    assert db.get(TcgdexCatalog, "zq156r-9") is None                  # fail-closed: Serie nicht prüfbar


@pytest.mark.parametrize("serie_id", UNHASHBAR)
def test_f1_region_serie_id_unhashbar(db, netz, serie_id):
    netz.routen["/sets"] = [{"id": "ZQ156RJX", "name": "Stoerer"}, {"id": "ZQ156RJ", "name": "Gut"}]
    netz.routen["sets/ZQ156RJX"] = {"id": "ZQ156RJX", "serie": {"id": serie_id}, "cards": [
        {"id": "zq156rj-9", "name": "Stoerer", "localId": "9"}]}
    netz.routen["sets/ZQ156RJ"] = {"id": "ZQ156RJ", "serie": {"id": "zq"}, "cards": [
        {"id": "zq156rj-1", "name": "Gut", "localId": "1"}]}

    asyncio.run(catalog_svc._index_region_cards(db, "ja", {}))
    db.commit()

    db.expire_all()
    assert db.get(TcgdexCatalog, "zq156rj-1").name == "Gut"
    assert db.get(TcgdexCatalog, "zq156rj-9") is None


@pytest.mark.parametrize("serie_id", UNHASHBAR)
def test_f1_region_set_sync_serie_id_unhashbar(db, netz, serie_id):
    netz.routen["/sets"] = [{"id": "ZQ156RJX", "name": "Stoerer"}, {"id": "ZQ156RJY", "name": "Gut"}]
    netz.routen["sets/ZQ156RJX"] = {"serie": {"id": serie_id}}
    netz.routen["sets/ZQ156RJY"] = {"serie": {"id": "zq"}}

    created = asyncio.run(set_sync._sync_region_sets(db, "ja", {}, set()))
    db.commit()

    assert created == 1
    assert db.get(PokemonSet, "ZQ156RJY") is not None and db.get(PokemonSet, "ZQ156RJX") is None


# ══ 2: kaputter Holo-Preis weicht nicht auf den Normalpreis aus ═══════════════

KAPUTT = [pytest.param("kaputt", id="text"), pytest.param(NAN, id="nan"), pytest.param(-3.0, id="negativ"),
          pytest.param(True, id="bool"), pytest.param(5e9, id="zu_gross")]


def _holo_karte(db, folierung, alt):
    c = PokemonCard(kartenname="ZQ156R Holo", besessen=True, set_id="zq156n", karten_nr="1", sprache="EN",
                    folierung=folierung, wert_eur=alt)
    db.add(c)
    db.flush()
    cid = c.id
    db.commit()
    return cid


@pytest.mark.parametrize("alt", [Decimal("40.00"), None], ids=["alter_wert", "ohne_wert"])
@pytest.mark.parametrize("folierung, variants, feld", [
    ("Holo", {"holo": True, "normal": True}, "avg30-holo"),
    ("Reverse Holo", {"holo": False, "reverse": True}, "avg30-holo"),
], ids=["holo", "reverse"])
@pytest.mark.parametrize("holo", KAPUTT)
def test_f2_kaputter_holo_preis_weicht_nicht_auf_den_normalpreis_aus(db, netz, monkeypatch, holo, folierung,
                                                                    variants, feld, alt):
    monkeypatch.setattr(pricing, "_cardmarket_oauth_fallback", lambda d, c: None)
    cid = _holo_karte(db, folierung, alt)
    nachbar = _holo_karte(db, folierung, None)
    netz.routen["sets/zq156n/1"] = {"id": "zq156n-1", "variants": variants, "pricing": {"cardmarket": {
        "avg30": 0.10, feld: holo}}}

    asyncio.run(pricing.refresh_prices_for_cards(db, [cid]))

    db.expire_all()
    assert db.get(PokemonCard, cid).wert_eur == alt                      # kein 0,10 €
    assert db.query(PreisHistorie).filter(PreisHistorie.karte_id == cid).count() == 0
    # Kontrolle: derselbe Lauf mit sauberen Daten bepreist den Nachbarn
    netz.routen["sets/zq156n/1"] = {"id": "zq156n-1", "variants": variants, "pricing": {"cardmarket": {
        "avg30": 0.10, feld: 12.5}}}
    asyncio.run(pricing.refresh_prices_for_cards(db, [nachbar]))
    db.expire_all()
    assert db.get(PokemonCard, nachbar).wert_eur == Decimal("12.50")


def test_f2_fehlender_holo_preis_darf_auf_normal_ausweichen_und_gleiches_produkt_bleibt_erlaubt(db, netz, monkeypatch):
    monkeypatch.setattr(pricing, "_cardmarket_oauth_fallback", lambda d, c: None)
    a = _holo_karte(db, "Holo", None)
    netz.routen["sets/zq156n/1"] = {"id": "x", "variants": {"holo": True}, "pricing": {"cardmarket": {"avg30": 0.10}}}
    asyncio.run(pricing.refresh_prices_for_cards(db, [a]))
    db.expire_all()
    assert db.get(PokemonCard, a).wert_eur == Decimal("0.10")          # fehlt → wie bisher
    # kaputter avg30-holo, aber gültiger avg7-holo DESSELBEN Produkts
    netz.routen["sets/zq156n/1"] = {"id": "x", "variants": {"holo": True}, "pricing": {"cardmarket": {
        "avg30": 0.10, "avg30-holo": "kaputt", "avg7-holo": 12.5}}}
    asyncio.run(pricing.refresh_prices_for_cards(db, [a]))
    db.expire_all()
    assert db.get(PokemonCard, a).wert_eur == Decimal("12.50")


# ══ 3: tcgplayer.normal kein Objekt ═══════════════════════════════════════════


@pytest.mark.parametrize("normal", ["kaputt", 5, [1]], ids=["text", "zahl", "liste"])
@pytest.mark.parametrize("alt", [Decimal("7"), None], ids=["alter_preis", "ohne_preis"])
def test_f3_normal_kein_objekt_weicht_nicht_auf_den_holo_preis_aus(db, netz, normal, alt):
    db.add(TcgdexCatalog(card_id="test156r-a", region="west", local_id="1", price_usd=alt,
                         price_usd_updated=_jetzt(-3) if alt else None))
    db.add(TcgdexCatalog(card_id="test156r-b", region="west", local_id="2"))
    db.commit()
    stand = _jetzt(-1)
    netz.routen["cards/test156r-a"] = {"id": "test156r-a", "pricing": {"tcgplayer": {
        "updated": stand, "normal": normal, "holofoil": {"marketPrice": 50.0}}}}
    netz.routen["cards/test156r-b"] = {"id": "test156r-b", "pricing": {"tcgplayer": {
        "updated": stand, "normal": {"marketPrice": 2.5}, "holofoil": {"marketPrice": 50.0}}}}

    asyncio.run(catalog_svc.enrich_catalog(db, limit=100000))

    db.expire_all()
    a, b = db.get(TcgdexCatalog, "test156r-a"), db.get(TcgdexCatalog, "test156r-b")
    assert a.enriched is True and a.price_usd == alt                     # nie 50
    assert b.price_usd == Decimal("2.5")                                 # Nachbar hat seinen Wert


def test_f3_kontrolle_normal_fehlt_weicht_auf_die_variante_aus():
    pr = Pricing.model_validate({"tcgplayer": {"updated": _jetzt(-1), "holofoil": {"marketPrice": 4.0}}})
    assert catalog_svc.catalog_prices(pr)["usd"] == 4.0
    pr = Pricing.model_validate({"tcgplayer": {"updated": _jetzt(-1), "normal": None, "holofoil": {"marketPrice": 4.0}}})
    assert catalog_svc.catalog_prices(pr)["usd"] == 4.0


# ══ 4: Produkt-name / extendedData falsch typisiert ═══════════════════════════

STOERER_PRODUKT = [
    pytest.param({"productId": 15960003, "name": 123, "extendedData": [{"name": "Number", "value": "003/100"}]},
                 id="name_zahl"),
    pytest.param({"productId": 15960003, "name": ["x"], "extendedData": [{"name": "Number", "value": "003/100"}]},
                 id="name_liste"),
    pytest.param({"productId": 15960003, "name": "Karte 003", "extendedData": 5}, id="extdata_zahl"),
    pytest.param({"productId": 15960003, "name": "Box", "extendedData": True}, id="extdata_bool"),
    pytest.param({"productId": 15960003, "name": "Box", "extendedData": "x"}, id="extdata_text"),
]


@pytest.mark.parametrize("stoerer", STOERER_PRODUKT)
def test_f4_ein_produkt_mit_falschem_typ_kippt_das_set_nicht(db, netz, stoerer):
    db.add(TcgdexCatalog(card_id="test156r-ok", region="west", set_id="zq156n", set_code="ZQ156R", local_id="1",
                         price_usd=Decimal("1.00"), price_usd_updated="2020-01-01T00:00:00+00:00"))
    db.commit()
    _usd_netz(netz, [_karte("001", 15960001), stoerer],
              [{"productId": 15960001, "subTypeName": "Normal", "marketPrice": 2.5}])

    ergebnis = asyncio.run(catalog_svc.fill_region_from_tcgplayer(db, "west"))

    db.expire_all()
    assert db.get(TcgdexCatalog, "test156r-ok").price_usd == Decimal("2.5")
    assert ergebnis["prices"] == 1
    from app.models.sealed import SealedCatalog
    assert db.get(SealedCatalog, 15960003) is None          # nicht als „Sealed" durchgewunken


# ══ 5: unbrauchbare productId nullt keinen alten Stand ════════════════════════

RIESE = "9" * 5000


@pytest.mark.parametrize("pid", [RIESE, "[15960001]", '"abc"', "true", "NaN"],
                         ids=["riesig", "liste", "text", "bool", "nan"])
@pytest.mark.parametrize("alt", [True, False], ids=["alter_stand", "ohne_stand"])
def test_f5_unbrauchbare_productid_laesst_den_alten_stand_stehen(db, netz, pid, alt):
    kw = dict(price_usd=Decimal("7.00"), price_usd_holo=Decimal("70.00"), price_usd_updated=_jetzt(-3)) if alt else {}
    db.add(TcgdexCatalog(card_id="test156r-a", region="west", set_id="zq156n", set_code="ZQ156R", local_id="1", **kw))
    db.add(TcgdexCatalog(card_id="test156r-b", region="west", set_id="zq156n", set_code="ZQ156R", local_id="2"))
    db.commit()
    stand_vorher = _jetzt(-3)
    netz.routen["3/groups"] = {"success": True, "results": [{"groupId": 15961, "name": "ZQ156R: Testset"}]}
    netz.routen["3/15961/products"] = (
        '{"success": true, "results": ['
        '{"productId": %s, "name": "Karte 001", "extendedData": [{"name": "Number", "value": "001/100"}]},'
        '{"productId": 15960002, "name": "Karte 002", "extendedData": [{"name": "Number", "value": "002/100"}]}]}'
        % pid).encode()
    netz.routen["3/15961/prices"] = (
        '{"success": true, "results": ['
        '{"productId": %s, "subTypeName": "Normal", "marketPrice": 2.5},'
        '{"productId": 15960002, "subTypeName": "Normal", "marketPrice": 3.5}]}' % pid).encode()

    asyncio.run(catalog_svc.fill_region_from_tcgplayer(db, "west"))

    db.expire_all()
    a, b = db.get(TcgdexCatalog, "test156r-a"), db.get(TcgdexCatalog, "test156r-b")
    if alt:
        assert (a.price_usd, a.price_usd_holo) == (Decimal("7.00"), Decimal("70.00"))
        assert a.price_usd_updated[:10] == stand_vorher[:10]            # alter Stempel
    else:
        assert a.price_usd is None and a.price_usd_updated is None      # nie ein Stempel über „nichts"
    assert b.price_usd == Decimal("3.5")                                 # Nachbar hat seinen Preis


def test_f5_unbrauchbare_productid_eines_muster_produkts_laesst_den_stand_stehen(db, netz):
    db.add(TcgdexCatalog(card_id="test156r-a", region="west", set_id="zq156n", set_code="ZQ156R", local_id="1",
                         price_usd=Decimal("7.00"), price_usd_pokeball=Decimal("60.00"), price_usd_updated=_jetzt(-3)))
    db.commit()
    netz.routen["3/groups"] = {"success": True, "results": [{"groupId": 15961, "name": "ZQ156R: Testset"}]}
    netz.routen["3/15961/products"] = (
        '{"success": true, "results": ['
        '{"productId": 15960001, "name": "Karte 001", "extendedData": [{"name": "Number", "value": "001/100"}]},'
        '{"productId": [1], "name": "Karte 001 (Poke Ball Pattern)", '
        '"extendedData": [{"name": "Number", "value": "001/100"}]}]}').encode()
    netz.routen["3/15961/prices"] = ('{"success": true, "results": ['
                                     '{"productId": 15960001, "subTypeName": "Normal", "marketPrice": 2.5}]}').encode()

    asyncio.run(catalog_svc.fill_region_from_tcgplayer(db, "west"))

    db.expire_all()
    a = db.get(TcgdexCatalog, "test156r-a")
    assert (a.price_usd, a.price_usd_pokeball) == (Decimal("7.00"), Decimal("60.00"))


# ══ 6: Set-Dublette nach Savepoint-Fehler ═════════════════════════════════════


def test_f6_scheitert_eine_bestehende_zeile_wird_das_set_nicht_neu_angelegt(db, netz):
    db.add(PokemonSet(code="ZQ156RE", name="ZQ156R Bestehend", set_id="ZQ156RE1"))
    db.commit()
    _trigger(db, "pokemon_sets", "code", "ZQ156RE")                  # UPDATE der bestehenden Zeile scheitert
    netz.routen["/sets"] = [{"id": "ZQ156RE1", "name": "ZQ156R Neu-Name"}, {"id": "ZQ156RG", "name": "ZQ156R Gut"}]
    netz.routen["sets/ZQ156RE1"] = {"name": "ZQ156R Neu-Name", "serie": {"id": "zq"}}
    netz.routen["sets/ZQ156RG"] = {"serie": {"id": "zq"}}
    vorher = _sets_sichern(db)
    db.rollback()
    try:
        asyncio.run(set_sync.sync_sets())
        db.expire_all()
        zeilen = [(r.code, r.set_id) for r in db.query(PokemonSet).filter(PokemonSet.set_id == "ZQ156RE1")]
        assert len(zeilen) == 1 and zeilen[0][0] == "ZQ156RE"            # genau eine Zeile je set_id
        assert db.query(PokemonSet).filter(PokemonSet.set_id == "ZQ156RG").count() == 1   # Nachbar angelegt
    finally:
        db.rollback()
        db.execute(text("DROP TRIGGER IF EXISTS zq156_stoerer ON pokemon_sets"))
        db.commit()
        _sets_zurueck(db, vorher)


# ══ Klasse (d): ein kaputter Wert löscht keinen guten alten ═══════════════════


def test_klasse_d_kaputte_texte_und_dexid_ueberschreiben_alte_werte_nicht(db, netz):
    db.add(TcgdexCatalog(card_id="test156r-a", region="west", local_id="1", rarity="Rare", illustrator="Alt",
                         category="Pokemon", dex_id=25))
    db.add(TcgdexCatalog(card_id="test156r-b", region="west", local_id="2", rarity="Rare", dex_id=25))
    db.commit()
    netz.routen["cards/test156r-a"] = {"id": "test156r-a", "rarity": "Ra\x00re", "illustrator": "Z\x00",
                                       "category": "P\x00", "dexId": [True]}
    netz.routen["cards/test156r-b"] = {"id": "test156r-b", "rarity": None, "dexId": None}     # fehlt → leeren wie bisher

    asyncio.run(catalog_svc.enrich_catalog(db, limit=100000))

    db.expire_all()
    a, b = db.get(TcgdexCatalog, "test156r-a"), db.get(TcgdexCatalog, "test156r-b")
    assert (a.rarity, a.illustrator, a.category, a.dex_id) == ("Rare", "Alt", "Pokemon", 25)
    assert (b.rarity, b.dex_id) == (None, None)


# ── Arbiter nach NA3: Überspringen ≠ Aufräumen ───────────────────────────────
# Eine kaputte Serie lässt das Set fail-closed weg (oben), darf aber NICHT in die
# Pocket-Selbstheilung laufen: Die löscht alle Katalogzeilen des Sets samt Preisen.
# Gelöscht wird nur, was sicher als ausgeschlossene Serie erkannt ist.

@pytest.mark.parametrize("serie_id", [[], {}, 123, "", "s\x00v", "x" * 101],
                         ids=["liste", "objekt", "zahl", "leer", "nul", "ueberlang"])
def test_kaputte_serie_loescht_bestehende_katalogzeilen_nicht(db, netz, serie_id):
    db.add(TcgdexCatalog(card_id="zq156r-9", region="west", set_id="zq156x", local_id="9", name="Alt",
                         price_usd=Decimal("7.00"), price_eur=Decimal("5.00"), rarity="Rare", enriched=True,
                         price_usd_updated=_jetzt(-3)))
    db.commit()
    netz.routen["/sets"] = [{"id": "zq156x", "name": "Stoerer"}]
    netz.routen["sets/zq156x"] = {"id": "zq156x", "serie": {"id": serie_id},
                                  "cards": [{"id": "zq156r-9", "name": "Neu", "localId": "9"}]}

    asyncio.run(catalog_svc.sync_catalog(db))

    db.expire_all()
    row = db.get(TcgdexCatalog, "zq156r-9")
    assert row is not None, "kaputte Serie hat die bestehende Katalogzeile gelöscht"
    assert (row.price_usd, row.price_eur, row.rarity, row.enriched, row.name) == (
        Decimal("7.00"), Decimal("5.00"), "Rare", True, "Alt")       # übersprungen, nicht angefasst


def test_pocket_serie_raeumt_bestehende_katalogzeilen_weiter_auf(db, netz):
    from app.services.tcgdex import EXCLUDED_SERIES
    pocket = sorted(EXCLUDED_SERIES)[0]
    db.add(TcgdexCatalog(card_id="zq156r-8", region="west", set_id="zq156p", local_id="8", name="Digital",
                         price_eur=Decimal("1.00")))
    db.commit()
    netz.routen["/sets"] = [{"id": "zq156p", "name": "Pocket"}]
    netz.routen["sets/zq156p"] = {"id": "zq156p", "serie": {"id": pocket},
                                  "cards": [{"id": "zq156r-8", "name": "Digital", "localId": "8"}]}

    asyncio.run(catalog_svc.sync_catalog(db))

    db.expire_all()
    assert db.get(TcgdexCatalog, "zq156r-8") is None                  # Selbstheilung bleibt
