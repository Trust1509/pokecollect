"""
#156 Nacharbeit 1: EIN Fremdwert darf nie mehr kippen als sich selbst — und
nie einen falschen Stand frisch aussehen lassen.

- USD-Stand einer Karte ist ein Ganzes (alle $-Spalten + Stempel).
- Cardmarket-Weg in `pricing.py` (`wert_eur`, Numeric(8,2)) und die Cardmarket-
  Felder im TCGdex-Modell: roh lesen, erst über die Preisroutine prüfen.
- Fremde `updated`-Werte und Texte mit Steuerzeichen (NUL) in Spalten.
- Doppelte Sealed-Kennung im selben Set; riesige Ganzzahl im tcgcsv-JSON.
- Zähler erst nach dem Commit.

Alle Eingaben erfunden, kein Netz (tcgcsv/TCGdex gemockt), echtes PostgreSQL.
"""

import asyncio
import json
from datetime import datetime, timezone
from decimal import Decimal

import httpx
import pytest

from app.database import SessionLocal
from app.models.card import PokemonCard, PreisHistorie
from app.models.pokemon_set import PokemonSet
from app.models.sealed import SealedCatalog, SealedProduct
from app.models.tcgdex_catalog import TcgdexCatalog
from app.services import catalog as catalog_svc
from app.services import pricing, set_sync, tcgcsv, tcgdex
from app.services.tcgdex import Pricing, TcgdexCard, TcgdexSetBrief

NAN = float("nan")
ALT_STAMP = "2026-01-01T00:00:00+00:00"


@pytest.fixture()
def db(client):
    session = SessionLocal()
    yield session
    try:
        session.rollback()
        session.query(PreisHistorie).filter(PreisHistorie.karte_id.in_(
            session.query(PokemonCard.id).filter(PokemonCard.kartenname.like("ZQ156N%")))
        ).delete(synchronize_session=False)
        session.query(PokemonCard).filter(PokemonCard.kartenname.like("ZQ156N%")).delete(
            synchronize_session=False)
        session.query(SealedProduct).filter(SealedProduct.name.like("ZQ156N%")).delete(
            synchronize_session=False)
        session.query(SealedCatalog).filter(
            SealedCatalog.product_id.between(15900000, 15999999)).delete(synchronize_session=False)
        session.query(TcgdexCatalog).filter(
            TcgdexCatalog.card_id.like("test156n%")).delete(synchronize_session=False)
        session.query(PokemonSet).filter(PokemonSet.code.like("ZQ156N%")).delete(synchronize_session=False)
        session.commit()
    finally:
        session.close()


def _mock_tcgplayer(monkeypatch, products, prices, gruppe="ZQ156N"):
    async def g(category, **kw):
        return [{"groupId": 15901, "name": f"{gruppe}: Testset"}]

    async def p(category, gid, **kw):
        return products

    async def pr(category, gid, **kw):
        return prices

    monkeypatch.setattr(tcgcsv, "get_groups", g)
    monkeypatch.setattr(tcgcsv, "get_products", p)
    monkeypatch.setattr(tcgcsv, "get_prices", pr)


def _karte(nummer, pid, zusatz="", bild=None):
    d = {"productId": pid, "name": f"Karte {nummer}{zusatz}",
         "extendedData": [{"name": "Number", "value": f"{nummer}/100"}]}
    if bild:
        d["imageUrl"] = bild
    return d


def _satz(pid, subtyp, preis):
    return {"productId": pid, "subTypeName": subtyp, "marketPrice": preis}


def _zeilen(db, **a_werte):
    db.add(TcgdexCatalog(card_id="test156n-a", region="west", set_id="zq156n", set_code="ZQ156N",
                         local_id="1", **a_werte))
    db.add(TcgdexCatalog(card_id="test156n-b", region="west", set_id="zq156n", set_code="ZQ156N",
                         local_id="2"))
    db.commit()


# ── Auflage 1: USD-Stand einer Karte ist ein Ganzes ──────────────────────────

_ALT = dict(price_usd=Decimal("5"), price_usd_holo=Decimal("4.5"), price_usd_reverse=Decimal("3.5"),
            price_usd_pokeball=Decimal("6"), price_usd_masterball=Decimal("7"),
            price_usd_updated=ALT_STAMP)
_SPALTEN = ["price_usd", "price_usd_holo", "price_usd_reverse", "price_usd_pokeball", "price_usd_masterball"]


def _usd_daten(stoerer_bei, wert):
    """A (001) und B (002) mit allen fünf $-Preisen; A hat bei `stoerer_bei` den Störer."""
    products, prices = [], []
    for nr, basis in (("001", 15900001), ("002", 15900002)):
        products += [_karte(nr, basis), _karte(nr, basis + 10, " (Poke Ball Pattern)"),
                     _karte(nr, basis + 20, " (Master Ball Pattern)")]
        a = nr == "001"

        def w(ort, gut):
            return wert if (a and stoerer_bei == ort) else gut
        prices += [_satz(basis, "Normal", w("price_usd", 2.5)),
                   _satz(basis, "Holofoil", w("price_usd_holo", 4.25)),
                   _satz(basis, "Reverse Holofoil", w("price_usd_reverse", 3.25)),
                   _satz(basis + 10, "Normal", w("price_usd_pokeball", 6.25)),
                   _satz(basis + 20, "Normal", w("price_usd_masterball", 7.25))]
    return products, prices


@pytest.mark.parametrize("wert", [1e9, True], ids=["1e9", "wahrheitswert"])
@pytest.mark.parametrize("ort", _SPALTEN)
def test_unbrauchbarer_usd_wert_laesst_den_alten_stand_der_karte_ganz_stehen(db, monkeypatch, ort, wert):
    _zeilen(db, **_ALT)
    products, prices = _usd_daten(ort, wert)
    _mock_tcgplayer(monkeypatch, products, prices)

    asyncio.run(catalog_svc.fill_region_from_tcgplayer(db, "west"))

    db.expire_all()
    a, b = db.get(TcgdexCatalog, "test156n-a"), db.get(TcgdexCatalog, "test156n-b")
    for spalte in _SPALTEN:                        # alter Stand: ALLE Spalten UND der Stempel
        assert getattr(a, spalte) == _ALT[spalte], spalte
    assert a.price_usd_updated == ALT_STAMP
    assert (b.price_usd, b.price_usd_holo, b.price_usd_reverse) == (
        Decimal("2.5"), Decimal("4.25"), Decimal("3.25"))      # Nachbar bekommt den neuen Stand
    assert b.price_usd_updated not in (None, ALT_STAMP)


def test_fehlender_variantenwert_bleibt_found_or_null_mit_neuem_stempel(db, monkeypatch):
    """Quelle liefert die Variante gar nicht (kein Störer): wie bisher NULL, frischer Stand."""
    _zeilen(db, **_ALT)
    products, prices = _usd_daten(None, None)
    prices = [p for p in prices if not (p["productId"] == 15900001 and p["subTypeName"] == "Holofoil")]
    _mock_tcgplayer(monkeypatch, products, prices)

    asyncio.run(catalog_svc.fill_region_from_tcgplayer(db, "west"))

    db.expire_all()
    a = db.get(TcgdexCatalog, "test156n-a")
    assert a.price_usd == Decimal("2.5") and a.price_usd_holo is None
    assert a.price_usd_updated != ALT_STAMP


# ── Auflage 2 + 3: Cardmarket-Weg (pricing.py) und lockeres Modell ───────────


def _karten_fuer_pricing(db):
    ids = []
    for nr in ("1", "2"):
        c = PokemonCard(kartenname=f"ZQ156N Karte {nr}", besessen=True, set_id="zq156n", karten_nr=nr,
                        sprache="EN")
        db.add(c)
        db.flush()
        ids.append(c.id)
    db.commit()
    return ids


def _mock_cardmarket(monkeypatch, cm1, cm2):
    daten = {"1": cm1, "2": cm2}

    async def fetch(set_id, nr, sprache):
        return TcgdexCard.model_validate({"id": f"zq156n-{nr}", "pricing": {"cardmarket": daten[nr]}})

    monkeypatch.setattr(pricing, "fetch_tcgdex_card", fetch)
    monkeypatch.setattr(pricing, "_cardmarket_oauth_fallback", lambda db_, card: None)


@pytest.mark.parametrize("wert", [
    pytest.param(1e9, id="1e9"), pytest.param(NAN, id="nan"), pytest.param(-5, id="negativ"),
    pytest.param(True, id="wahrheitswert"), pytest.param("abc", id="text"),
    pytest.param(1000000, id="ueber_numeric_8_2"),
])
def test_cardmarket_stoerer_kippt_den_preislauf_nicht(db, monkeypatch, wert):
    k1, k2 = _karten_fuer_pricing(db)
    _mock_cardmarket(monkeypatch, {"avg30": wert, "updated": "2026-12-01"}, {"avg30": 2.5})

    asyncio.run(pricing.refresh_prices_for_cards(db, [k1, k2]))

    db.expire_all()
    assert db.get(PokemonCard, k2).wert_eur == Decimal("2.50")     # übrige Karte läuft durch
    assert db.get(PokemonCard, k1).wert_eur is None                # weder NaN noch -5 noch 1.00
    assert db.query(PreisHistorie).filter(PreisHistorie.karte_id == k1).count() == 0
    assert db.query(PreisHistorie).filter(PreisHistorie.karte_id == k2).count() == 1


def test_cardmarket_kette_nimmt_den_ersten_gueltigen_nicht_den_ersten_vorhandenen(db, monkeypatch):
    k1, k2 = _karten_fuer_pricing(db)
    _mock_cardmarket(monkeypatch, {"avg30": 1e9, "avg7": "x", "avg": 3.5}, {"avg30": True, "avg7": 2.0})

    asyncio.run(pricing.refresh_prices_for_cards(db, [k1, k2]))

    db.expire_all()
    assert db.get(PokemonCard, k1).wert_eur == Decimal("3.50")
    assert db.get(PokemonCard, k2).wert_eur == Decimal("2.00")


def test_nan_preis_aus_altdaten_im_katalog_kippt_den_dollar_fallback_nicht(db, monkeypatch):
    """Vor #156 konnte NaN in price_usd stehen; `usd <= 0` wirft darauf und rollte
    den ganzen Lauf zurück."""
    async def kein_eur(db_, card, price_source="30d_avg"):
        return None, True

    async def kurs():
        return Decimal("0.90")

    monkeypatch.setattr(pricing, "_price_for_card", kein_eur)
    monkeypatch.setattr(pricing, "_cardmarket_oauth_fallback", lambda db_, card: None)
    monkeypatch.setattr(pricing.fx, "usd_eur_rate", kurs)
    jetzt = datetime.now(timezone.utc).isoformat()
    db.add(TcgdexCatalog(card_id="test156n-nan", region="west", price_usd=Decimal("NaN"), price_usd_updated=jetzt))
    db.add(TcgdexCatalog(card_id="test156n-gut", region="west", price_usd=Decimal("10"), price_usd_updated=jetzt))
    ids = []
    for cid in ("test156n-nan", "test156n-gut"):
        c = PokemonCard(kartenname=f"ZQ156N {cid}", besessen=True, tcgdex_card_id=cid)
        db.add(c)
        db.flush()
        ids.append(c.id)
    db.add(SealedCatalog(product_id=15900801, region="west", name="ZQ156N NaN", price_usd=Decimal("NaN"),
                         price_usd_updated=jetzt))
    db.add(SealedCatalog(product_id=15900802, region="west", name="ZQ156N Gut", price_usd=Decimal("10"),
                         price_usd_updated=jetzt))
    db.add(SealedProduct(name="ZQ156N S1", tcgplayer_product_id=15900801))
    db.add(SealedProduct(name="ZQ156N S2", tcgplayer_product_id=15900802))
    db.commit()

    asyncio.run(pricing.refresh_prices_for_cards(db, ids))
    asyncio.run(pricing.refresh_sealed_prices(db))

    db.expire_all()
    assert db.get(PokemonCard, ids[0]).wert_eur is None
    assert db.get(PokemonCard, ids[1]).wert_eur == Decimal("9.00")
    assert db.query(SealedProduct).filter(SealedProduct.name == "ZQ156N S1").one().wert_eur is None
    assert db.query(SealedProduct).filter(SealedProduct.name == "ZQ156N S2").one().wert_eur == Decimal("9.00")


@pytest.mark.parametrize("cm, erwartet", [
    ({"avg": True, "low": 1.0}, None),
    ({"avg": "2.5"}, None),                                  # Text ist keine Zahl (einheitlich)
    ({"avg": "abc", "avg-holo": 3.0}, None),                 # Karte kommt an; kaputt ≠ fehlt: kein Ausweichen (NA2)
    ({"avg": 1e9, "avg-holo": 3.0}, None),
    ({"avg-holo": 3.0}, 3.0),                                # fehlt → ausweichen wie bisher
    ({"avg": 2.0, "avg-holo": 3.0}, 2.0),
    ({"avg": None, "avg-holo": True}, None),
])
def test_cardmarket_felder_sind_roh_und_werden_erst_in_catalog_prices_geprueft(cm, erwartet):
    karte = TcgdexCard.model_validate({"id": "x", "pricing": {"cardmarket": cm}})   # scheitert nie am Preis
    assert catalog_svc.catalog_prices(karte.pricing)["eur"] == erwartet


def test_tcgplayer_kaputter_preis_weicht_nicht_auf_eine_andere_variante_aus():
    pr = Pricing.model_validate({"tcgplayer": {
        "updated": "2026-12-01", "normal": {"marketPrice": 1e9}, "holofoil": {"marketPrice": 4.0}}})
    assert catalog_svc.catalog_prices(pr)["usd"] is None
    pr = Pricing.model_validate({"tcgplayer": {"updated": "2026-12-01", "holofoil": {"marketPrice": 4.0}}})
    assert catalog_svc.catalog_prices(pr)["usd"] == 4.0                 # Normal fehlt → erste Variante


def test_anreicherung_nimmt_karten_mit_text_im_cardmarket_preis_mit(db, monkeypatch):
    db.add(TcgdexCatalog(card_id="test156n-e1", region="west", local_id="1"))
    db.add(TcgdexCatalog(card_id="test156n-e2", region="west", local_id="2"))
    db.commit()

    async def get_card(cid, lang="en"):
        return TcgdexCard.model_validate({"id": cid, "pricing": {"cardmarket": (
            {"avg": "abc", "avg-holo": 3.0} if cid.endswith("e1") else {"avg": 2.5})}})

    monkeypatch.setattr(tcgdex, "get_card", get_card)

    ergebnis = asyncio.run(catalog_svc.enrich_catalog(db, limit=100000))

    db.expire_all()
    e1, e2 = db.get(TcgdexCatalog, "test156n-e1"), db.get(TcgdexCatalog, "test156n-e2")
    assert (e1.enriched, e2.enriched) == (True, True)
    assert (e1.price_eur, e2.price_eur) == (None, Decimal("2.50"))   # „abc" ist kaputt, nicht fehlend (NA2)
    assert ergebnis["failed"] == 0


# ── Auflage 4 + 5: fremde Zeitstempel und Texte mit Steuerzeichen ────────────


@pytest.mark.parametrize("tp_updated, cm_updated", [
    pytest.param({"x": 1}, "2026\x0012", id="objekt_und_nul"),
    pytest.param(["a"], "x" * 100, id="liste_und_zu_lang"),
    pytest.param(12345, "", id="zahl_und_leer"),
])
def test_fremde_updated_werte_kippen_schub_und_repass_nicht(db, monkeypatch, tp_updated, cm_updated):
    for i in (1, 2):
        db.add(TcgdexCatalog(card_id=f"test156n-u{i}", region="west", local_id=str(i)))
    db.commit()

    def karten():
        return {
            "test156n-u1": {"id": "test156n-u1", "pricing": {
                "cardmarket": {"avg": 1.5, "updated": cm_updated},
                "tcgplayer": {"updated": tp_updated, "normal": {"marketPrice": 2.5}}}},
            "test156n-u2": {"id": "test156n-u2", "pricing": {
                "cardmarket": {"avg": 2.5, "updated": "2026-12-01T10:00:00.000Z"}}},
        }

    async def get_card(cid, lang="en"):
        return TcgdexCard.model_validate(karten()[cid])

    monkeypatch.setattr(tcgdex, "get_card", get_card)

    asyncio.run(catalog_svc.enrich_catalog(db, limit=100000))
    db.expire_all()
    u1, u2 = db.get(TcgdexCatalog, "test156n-u1"), db.get(TcgdexCatalog, "test156n-u2")
    assert (u1.enriched, u2.enriched) == (True, True)
    # €-Preis bleibt (sein Stand ist nur Anzeige); der $-Preis fällt mit seinem
    # unbrauchbaren Stand weg (NA2: der Stempel entscheidet über „frisch")
    assert (u1.price_eur, u1.price_usd) == (Decimal("1.50"), None)
    assert u1.price_eur_updated is None and u1.price_usd_updated is None
    assert (u2.price_eur, u2.price_eur_updated) == (Decimal("2.50"), "2026-12-01T10:00:00.000Z")

    # €-Repass: derselbe Stand, derselbe Weg
    u1.price_eur_checked = None
    u2.price_eur_checked = None
    db.commit()
    asyncio.run(catalog_svc.refresh_catalog_eur(db, limit=100000))
    db.expire_all()
    assert db.get(TcgdexCatalog, "test156n-u1").price_eur_checked is not None
    assert db.get(TcgdexCatalog, "test156n-u2").price_eur_updated == "2026-12-01T10:00:00.000Z"


def test_anreicherung_text_mit_nul_kippt_den_schub_nicht(db, monkeypatch):
    for i in (1, 2):
        db.add(TcgdexCatalog(card_id=f"test156n-t{i}", region="west", local_id=str(i)))
    db.commit()

    async def get_card(cid, lang="en"):
        if cid.endswith("t1"):
            return TcgdexCard.model_validate({"id": cid, "rarity": "Ra\x00re", "illustrator": "Zeichner\x00",
                                              "category": "Pok\x00mon", "image": "https://assets.tcgdex.net/x\x00y"})
        return TcgdexCard.model_validate({"id": cid, "rarity": "Rare", "illustrator": "Zeichner"})

    monkeypatch.setattr(tcgdex, "get_card", get_card)

    asyncio.run(catalog_svc.enrich_catalog(db, limit=100000))

    db.expire_all()
    t1, t2 = db.get(TcgdexCatalog, "test156n-t1"), db.get(TcgdexCatalog, "test156n-t2")
    assert (t1.enriched, t2.enriched) == (True, True)
    assert (t1.rarity, t1.illustrator, t1.category, t1.image) == (None, None, None, None)
    assert (t2.rarity, t2.illustrator) == ("Rare", "Zeichner")


@pytest.mark.parametrize("abbr", [
    pytest.param({"official": "ZQ\x00156"}, id="nul"),
    pytest.param({"official": "ZQ\n156"}, id="zeilenumbruch"),
])
def test_set_sync_kuerzel_mit_steuerzeichen_kippt_die_uebrigen_sets_nicht(db, monkeypatch, abbr):
    en = [TcgdexSetBrief(id="ZQ156NA", name="ZQ156N Kaputt\x00"), TcgdexSetBrief(id="ZQ156NB", name="ZQ156N Gut"),
          TcgdexSetBrief(id="ZQ156N\x00C", name="ZQ156N Kaputte Kennung")]

    async def get_sets(region):
        return en if region == "en" else []

    async def get_set(sid, lang):
        if sid == "ZQ156NA":
            return {"abbreviation": abbr, "symbol": "https://assets.tcgdex.net/a\x00b"}
        if sid == "ZQ156NB":
            return {"abbreviation": {"official": "zq156ng"}}
        return {}

    monkeypatch.setattr(tcgdex, "get_sets", get_sets)
    monkeypatch.setattr(tcgdex, "get_set", get_set)
    spalten = [c.key for c in PokemonSet.__table__.columns]
    vorher = [{k: getattr(r, k) for k in spalten} for r in db.query(PokemonSet)]
    db.rollback()
    try:
        asyncio.run(set_sync.sync_sets())
        db.expire_all()
        kaputt = db.query(PokemonSet).filter(PokemonSet.set_id == "ZQ156NA").one()
        gut = db.query(PokemonSet).filter(PokemonSet.set_id == "ZQ156NB").one()
        assert kaputt.code == "ZQ156NA" and kaputt.name == "ZQ156NA"     # ohne Kürzel/Name-Fremdtext
        assert gut.code == "ZQ156NG"
        assert db.query(PokemonSet).filter(PokemonSet.set_id.like("ZQ156N%C")).count() == 0
    finally:
        db.rollback()
        codes = {z["code"] for z in vorher}
        db.query(PokemonSet).filter(~PokemonSet.code.in_(codes)).delete(synchronize_session=False)
        for z in vorher:
            db.merge(PokemonSet(**z))
        db.commit()


def test_sealed_name_mit_nul_laesst_nur_das_produkt_weg_nicht_das_set(db, monkeypatch):
    _zeilen(db)
    db.add(TcgdexCatalog(card_id="test156n-c", region="west", set_id="zq156n", set_code="ZQ156N", local_id="3"))
    db.commit()
    products = [_karte("001", 15900001), _karte("002", 15900002),
                {"productId": 15900031, "name": "ZQ156N Box\x00 kaputt"},
                {"productId": 15900032, "name": "ZQ156N Box gut"},
                _karte("003", 15900003) | {"name": "Karte\x00 3"}]
    prices = [_satz(15900001, "Normal", 1.5), _satz(15900002, "Normal", 2.5), _satz(15900031, "Normal", 9.0),
              _satz(15900032, "Normal", 8.0), _satz(15900003, "Normal", 3.5)]
    _mock_tcgplayer(monkeypatch, products, prices)

    asyncio.run(catalog_svc.fill_region_from_tcgplayer(db, "west"))

    db.expire_all()
    assert db.get(TcgdexCatalog, "test156n-a").price_usd == Decimal("1.5")        # Kartenpreise des Sets bleiben
    assert db.get(TcgdexCatalog, "test156n-b").price_usd == Decimal("2.5")
    assert db.get(SealedCatalog, 15900031) is None
    assert db.get(SealedCatalog, 15900032).price_usd == Decimal("8")
    c = db.get(TcgdexCatalog, "test156n-c")          # Kartenname mit NUL: nur der Name fällt weg
    assert c.name_en is None and c.price_usd == Decimal("3.5")


# ── Auflage 6: doppelte Sealed-Kennung im selben Set ─────────────────────────


@pytest.mark.parametrize("zweite", [15900031, "15900031"], ids=["zahl_zweimal", "zahl_und_text"])
def test_doppelte_sealed_kennung_im_set_gibt_einen_eintrag_und_laesst_die_kartenpreise_stehen(
        db, monkeypatch, zweite):
    _zeilen(db)
    products = [_karte("001", 15900001), _karte("002", 15900002),
                {"productId": 15900031, "name": "ZQ156N Box"}, {"productId": zweite, "name": "ZQ156N Box Zwilling"}]
    prices = [_satz(15900001, "Normal", 1.5), _satz(15900002, "Normal", 2.5), _satz(15900031, "Normal", 8.0)]
    _mock_tcgplayer(monkeypatch, products, prices)

    asyncio.run(catalog_svc.fill_region_from_tcgplayer(db, "west"))

    db.expire_all()
    assert db.get(TcgdexCatalog, "test156n-a").price_usd == Decimal("1.5")
    assert db.get(TcgdexCatalog, "test156n-b").price_usd == Decimal("2.5")
    assert db.query(SealedCatalog).filter(SealedCatalog.product_id == 15900031).count() == 1


# ── Auflage 7: riesige Ganzzahl im tcgcsv-JSON, durch die echte Tür ──────────


def test_riesige_ganzzahl_im_preis_json_leert_die_preisliste_des_sets_nicht(db, monkeypatch):
    """Rohtext über httpx-Mocktransport: `resp.json()` wirft ab 4301 Stellen und
    ließ ALLE Preise der Gruppe scheitern. Jetzt wird nur die riesige Zahl zu NaN
    (trifft weder einen Preissatz noch eine andere Kennung)."""
    _zeilen(db)
    db.add(TcgdexCatalog(card_id="test156n-c", region="west", set_id="zq156n", set_code="ZQ156N", local_id="3"))
    db.commit()
    riesig = "9" * 4400
    produkte = json.dumps({"success": True, "results": [
        {"productId": 15900001, "name": "Karte 001", "extendedData": [{"name": "Number", "value": "001/100"}]},
        {"productId": 15900002, "name": "Karte 002", "extendedData": [{"name": "Number", "value": "002/100"}]},
        {"productId": 15900003, "name": "Karte 003", "extendedData": [{"name": "Number", "value": "003/100"}]},
    ]})
    preise = ('{"success": true, "results": ['
              '{"productId": 15900001, "subTypeName": "Normal", "marketPrice": ' + riesig + '},'
              '{"productId": 15900002, "subTypeName": "Normal", "marketPrice": 2.5},'
              '{"productId": 15900003, "subTypeName": "Normal", "marketPrice": 3.5}]}')
    # Eine riesige Kennung im Produkt UND im Preissatz darf einander nicht treffen:
    produkte = produkte.replace("15900003", riesig, 1)
    preise = preise.replace('"productId": 15900003', '"productId": ' + riesig, 1)
    gruppen = json.dumps({"success": True, "results": [{"groupId": 15901, "name": "ZQ156N: Testset"}]})

    def handler(request: httpx.Request) -> httpx.Response:
        pfad = request.url.path
        text = gruppen if pfad.endswith("/groups") else produkte if pfad.endswith("/products") else preise
        return httpx.Response(200, content=text.encode())

    echte_klasse = httpx.AsyncClient
    monkeypatch.setattr(tcgcsv.httpx, "AsyncClient",
                        lambda **kw: echte_klasse(transport=httpx.MockTransport(handler), **kw))

    asyncio.run(catalog_svc.fill_region_from_tcgplayer(db, "west"))

    db.expire_all()
    assert db.get(TcgdexCatalog, "test156n-a").price_usd is None          # Störer fällt weg
    assert db.get(TcgdexCatalog, "test156n-b").price_usd == Decimal("2.5")   # Nachbar bekommt seinen Preis
    assert db.get(TcgdexCatalog, "test156n-c").price_usd is None          # riesige Kennung trifft nichts


def test_riesige_ganzzahl_wird_zu_nan_nicht_zu_einer_kennung():
    daten = tcgcsv.json.loads('{"a": %s, "b": 12}' % ("9" * 4400), parse_int=tcgcsv._ganzzahl_oder_nan)
    assert daten["a"] != daten["a"] and daten["b"] == 12


# ── Auflage 8: Zähler erst nach dem Commit ───────────────────────────────────


def test_bilder_und_sealed_zaehlen_nichts_wenn_der_commit_scheitert(db, monkeypatch):
    _zeilen(db)
    cdn = "https://tcgplayer-cdn.tcgplayer.com/product/%d_200w.jpg"
    products = [_karte("001", 15900001, bild=cdn % 15900001), _karte("002", 15900002),
                {"productId": 15900031, "name": "ZQ156N Box"}]
    prices = [_satz(15900001, "Normal", 1.5), _satz(15900002, "Normal", 2.5)]
    _mock_tcgplayer(monkeypatch, products, prices)
    echt = db.commit
    zaehler = {"n": 0}

    def commit_scheitert_einmal():
        zaehler["n"] += 1
        if zaehler["n"] == 1:
            raise RuntimeError("Commit scheitert (Test)")
        echt()

    monkeypatch.setattr(db, "commit", commit_scheitert_einmal)

    ergebnis = asyncio.run(catalog_svc.fill_region_from_tcgplayer(db, "west"))

    assert (ergebnis["images"], ergebnis["prices"], ergebnis["sets"]) == (0, 0, 0)


def test_prices_zaehlt_keine_karte_die_zwischen_auswahl_und_update_verschwand(db, monkeypatch):
    """`prices` zählt nur Zeilen, die das UPDATE wirklich traf (`rowcount`)."""
    _zeilen(db)
    products = [_karte("001", 15900001), _karte("002", 15900002)]
    prices = [_satz(15900001, "Normal", 1.5), _satz(15900002, "Normal", 2.5)]
    _mock_tcgplayer(monkeypatch, products, prices)

    async def preise_und_loeschen(category, gid, **kw):
        fremd = SessionLocal()            # anderer Schreiber löscht A nach der Auswahl der Zeilen
        try:
            fremd.query(TcgdexCatalog).filter(TcgdexCatalog.card_id == "test156n-a").delete()
            fremd.commit()
        finally:
            fremd.close()
        return prices

    monkeypatch.setattr(tcgcsv, "get_prices", preise_und_loeschen)

    ergebnis = asyncio.run(catalog_svc.fill_region_from_tcgplayer(db, "west"))

    db.expire_all()
    assert db.get(TcgdexCatalog, "test156n-a") is None
    assert db.get(TcgdexCatalog, "test156n-b").price_usd == Decimal("2.5")
    assert ergebnis["prices"] == 1


def test_bild_urls_mit_steuerzeichen_sind_nicht_erlaubt():
    assert tcgdex.is_allowed_image_url("https://assets.tcgdex.net/swsh3/136") is True
    assert tcgdex.is_allowed_image_url("https://assets.tcgdex.net/swsh3/1\x0036") is False
    assert tcgcsv.hires_image_url({"imageUrl": "https://tcgplayer-cdn.tcgplayer.com/p/1_200w.jpg"}) is not None
    assert tcgcsv.hires_image_url({"imageUrl": "https://tcgplayer-cdn.tcgplayer.com/p/1\x00_200w.jpg"}) is None


@pytest.mark.parametrize("pricing", [{"cardmarket": ["x"]}, {"cardmarket": 5}, {"tcgplayer": "kaputt"}])
def test_pricing_das_kein_objekt_ist_laesst_die_karte_an_kommen(pricing):
    karte = TcgdexCard.model_validate({"id": "x", "rarity": "Rare", "pricing": pricing})
    assert karte.rarity == "Rare"
    assert catalog_svc.catalog_prices(karte.pricing)["eur"] is None


def test_region_sync_text_mit_steuerzeichen_laesst_nur_das_set_weg(db, monkeypatch):
    """`_sync_region_sets` (JP …): kaputte set.id fällt weg, kaputte Namen/Logos
    zählen als fehlend; das gute Set wird angelegt."""
    sets = [TcgdexSetBrief(id="ZQ156N\x00R", name="ZQ156N Kaputt"),
            TcgdexSetBrief(id="ZQ156NR1", name="ZQ156N\x00 Name", logo="https://assets.tcgdex.net/l\x00x"),
            TcgdexSetBrief(id="ZQ156NR2", name="ZQ156N Gut")]

    async def get_sets(region):
        return sets

    async def get_set(sid, lang):
        return {"serie": {"id": "zq"}, "name": "ZQ156N Detail\x00" if sid == "ZQ156NR1" else None}

    monkeypatch.setattr(tcgdex, "get_sets", get_sets)
    monkeypatch.setattr(tcgdex, "get_set", get_set)

    created = asyncio.run(set_sync._sync_region_sets(db, "ja", {}, set()))
    db.commit()

    assert created == 2
    db.expire_all()
    assert db.get(PokemonSet, "ZQ156NR1").name == "ZQ156NR1"      # Name fiel auf die Kennung zurück
    assert db.get(PokemonSet, "ZQ156NR2").name == "ZQ156N Gut"
    assert db.query(PokemonSet).filter(PokemonSet.code.like("ZQ156N%")).count() == 2
