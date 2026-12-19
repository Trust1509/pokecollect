"""
#156: fremde Preiswerte und Set-Kürzel (Rest aus #137).

Ein einzelner kaputter Fremdwert darf nicht ein ganzes Set (Preis-Abgleich),
einen ganzen Anreicherungs-Schub oder den ganzen Set-Sync kippen:

- Preisspalten sind Numeric(10,2): ein Wert über 99999999.99 (oder Text,
  Infinity, ein Wahrheitswert) sprengte den Commit — das ganze Set rollte
  zurück; NaN und negative Werte wurden dagegen STILL geschrieben.
- `abbreviation.official` als Zahl warf einen AttributeError im Set-Sync.
- pydantic las `true`/`12.0` lax als Ganzzahl.

Je Schreibpfad ein Test durch die echte Funktion (`fill_region_from_tcgplayer`,
`enrich_catalog`, `refresh_catalog_eur`, `sync_sets`) mit gemocktem Netz. Der
Störer sitzt bei EINER Karte; die Nachbarkarte muss ihren Preis BEKOMMEN.
Alle Eingaben erfunden; geschrieben wird gegen das echte PostgreSQL der Suite.
"""

import asyncio
from decimal import Decimal

import pytest

from app.database import SessionLocal
from app.models.pokemon_set import PokemonSet
from app.models.sealed import SealedCatalog
from app.models.tcgdex_catalog import TcgdexCatalog
from app.services import catalog as catalog_svc
from app.services import set_sync, tcgcsv, tcgdex
from app.services.tcgdex import CardCount, TcgdexCard, TcgdexSetBrief
from app.services.zahlen import preis_aus_fremddaten

NAN = float("nan")
INF = float("inf")

# Alles, was Numeric(10,2) sprengt oder (NaN, negativ) still falsch geschrieben würde.
STOERER = [
    pytest.param(1e9, id="1e9"),
    pytest.param(123456789.0, id="123456789"),
    pytest.param("abc", id="text"),
    pytest.param(NAN, id="nan"),
    pytest.param(INF, id="infinity"),
    pytest.param(-5, id="negativ"),
    pytest.param(True, id="wahrheitswert"),
]


# ── Prüf-Routine ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize("wert, erwartet", [
    (0.01, 0.01), (2.5, 2.5), (7, 7.0), (99999999.99, 99999999.99),
    (1.004, 1.0), (1.005, 1.01),   # Halbwerte wie PostgreSQL: auf
    (99999999.994, 99999999.99),                              # zwei Stellen, dann die Grenze
])
def test_preis_aus_fremddaten_liest_gueltige_preise(wert, erwartet):
    assert preis_aus_fremddaten(wert) == erwartet


@pytest.mark.parametrize("wert", [
    None, 1e9, 100000000, 100000000.0, 99999999.995, 99999999.999, 123456789.0, pytest.param(10**5000, id="riesig"),
    -0.01, -5, NAN, INF, -INF, True, False, "abc", "2.5", "", [2.5], {"p": 1}, (1,),
])
def test_preis_aus_fremddaten_verwirft_alles_andere(wert):
    assert preis_aus_fremddaten(wert) is None


def test_gerundeter_grenzwert_laeuft_in_postgres_wirklich_ueber(client):
    """Messung zur Annahme aus dem Brief: 99999999.995 wird in PG zu
    100000000.00 und sprengt Numeric(10,2) — deshalb wird VOR der Grenze gerundet."""
    from sqlalchemy import text
    db = SessionLocal()
    try:
        assert db.execute(text("select 99999999.994::numeric(10,2)")).scalar() == Decimal("99999999.99")
        with pytest.raises(Exception) as exc:
            db.execute(text("select 99999999.995::numeric(10,2)"))
        assert "overflow" in str(exc.value)
    finally:
        db.rollback()
        db.close()


# ── Lesehilfen ───────────────────────────────────────────────────────────────


@pytest.fixture()
def db(client):
    session = SessionLocal()
    yield session
    try:
        session.rollback()
        session.query(SealedCatalog).filter(
            SealedCatalog.product_id.between(15600000, 15699999)).delete(synchronize_session=False)
        session.query(TcgdexCatalog).filter(
            TcgdexCatalog.card_id.like("test156%")).delete(synchronize_session=False)
        session.query(PokemonSet).filter(
            PokemonSet.code.like("ZQ156%")).delete(synchronize_session=False)
        session.commit()
    finally:
        session.close()


def _mock_tcgplayer(monkeypatch, groups, products, prices):
    async def g(category, **kw):
        return groups

    async def p(category, gid, **kw):
        return products

    async def pr(category, gid, **kw):
        return prices

    monkeypatch.setattr(tcgcsv, "get_groups", g)
    monkeypatch.setattr(tcgcsv, "get_products", p)
    monkeypatch.setattr(tcgcsv, "get_prices", pr)


def _karte(nummer, pid, zusatz=""):
    return {"productId": pid, "name": f"Karte {nummer}{zusatz}",
            "extendedData": [{"name": "Number", "value": f"{nummer}/100"}]}


def _satz(pid, subtyp, preis):
    return {"productId": pid, "subTypeName": subtyp, "marketPrice": preis}


# ── Preis-Abgleich (fill_region_from_tcgplayer) ──────────────────────────────

ORTE = ["karte", "holo", "reverse", "pokeball", "masterball", "sealed"]
_SPALTE = {"karte": "price_usd", "holo": "price_usd_holo", "reverse": "price_usd_reverse",
           "pokeball": "price_usd_pokeball", "masterball": "price_usd_masterball"}
# Gültige Preise je Spalte (Karte B immer, Karte A außer am Störer-Ort).
_GUT = {"price_usd": Decimal("2.5"), "price_usd_holo": Decimal("4.5"),
        "price_usd_reverse": Decimal("3.5"), "price_usd_pokeball": Decimal("6"),
        "price_usd_masterball": Decimal("7")}


def _abgleich_daten(ort, wert):
    """Karten 1 (A, Störer am Ort `ort`) und 2 (B, alles gültig) mit allen
    Preisarten, dazu zwei Sealed-Produkte (das zweite ist der Störer-Ort „sealed")."""
    def w(spalte_ort, gut):
        return wert if ort == spalte_ort else gut

    products, prices = [], []
    for nr, basis, ist_a in (("001", 15600001, True), ("002", 15600002, False)):
        products += [_karte(nr, basis), _karte(nr, basis + 10, " (Poke Ball Pattern)"),
                     _karte(nr, basis + 20, " (Master Ball Pattern)")]
        prices += [
            _satz(basis, "Normal", w("karte", 2.5) if ist_a else 2.5),
            _satz(basis, "Holofoil", w("holo", 4.5) if ist_a else 4.5),
            _satz(basis, "Reverse Holofoil", w("reverse", 3.5) if ist_a else 3.5),
            _satz(basis + 10, "Normal", w("pokeball", 6.0) if ist_a else 6.0),
            _satz(basis + 20, "Normal", w("masterball", 7.0) if ist_a else 7.0),
        ]
    products += [{"productId": 15600031, "name": "ZQ156 Box A"},
                 {"productId": 15600032, "name": "ZQ156 Box B"}]
    prices += [_satz(15600031, "Normal", 99.0), _satz(15600032, "Normal", w("sealed", 50.0))]
    return products, prices


def _zwei_karten(db, a_vorher=None):
    db.add(TcgdexCatalog(card_id="test156-a", region="west", set_id="zq156s", set_code="ZQ156S",
                         local_id="1", price_usd=a_vorher))
    db.add(TcgdexCatalog(card_id="test156-b", region="west", set_id="zq156s", set_code="ZQ156S",
                         local_id="2"))
    db.commit()


@pytest.mark.parametrize("wert", STOERER)
@pytest.mark.parametrize("ort", ORTE)
def test_ein_preisstoerer_kippt_den_preis_abgleich_des_sets_nicht(db, monkeypatch, ort, wert):
    _zwei_karten(db)
    products, prices = _abgleich_daten(ort, wert)
    _mock_tcgplayer(monkeypatch, [{"groupId": 15601, "name": "ZQ156S: Testset"}], products, prices)

    ergebnis = asyncio.run(catalog_svc.fill_region_from_tcgplayer(db, "west"))

    db.expire_all()
    a, b = db.get(TcgdexCatalog, "test156-a"), db.get(TcgdexCatalog, "test156-b")
    # Die Nachbarkarte BEKOMMT alle ihre Preise (wahr bleiben, nicht nur „kein Absturz").
    for spalte, gut in _GUT.items():
        assert getattr(b, spalte) == gut, spalte
    # Karte A: ist IRGENDEIN $-Wert der Karte unbrauchbar, schreibt der Abgleich
    # für sie keine $-Spalte (NA1: der $-Stand einer Karte ist ein Ganzes).
    for o, spalte in _SPALTE.items():
        assert getattr(a, spalte) == (None if ort in _SPALTE else _GUT[spalte]), (o, spalte)
    assert (a.price_usd_updated is None) == (ort in _SPALTE)
    s1, s2 = db.get(SealedCatalog, 15600031), db.get(SealedCatalog, 15600032)
    assert s1.price_usd == Decimal("99")
    assert s2 is not None and s2.name == "ZQ156 Box B"          # Produkt selbst bleibt
    assert s2.price_usd == (None if ort == "sealed" else Decimal("50"))
    # Zähler `prices`: nur Karten, deren Basispreis geschrieben wurde.
    assert ergebnis["prices"] == (2 if ort == "sealed" else 1)
    assert ergebnis["sets"] == 1


def test_verworfener_neuer_preis_loescht_keinen_alten_basispreis_und_kein_sealed(db, monkeypatch):
    _zwei_karten(db, a_vorher=Decimal("5"))
    db.add(SealedCatalog(product_id=15600032, region="west", name="ZQ156 Alt", price_usd=Decimal("40"),
                         price_usd_updated="2026-01-01T00:00:00+00:00"))
    db.commit()
    products, prices = _abgleich_daten("karte", 1e9)
    prices = [p for p in prices if p["productId"] != 15600032] + [_satz(15600032, "Normal", 1e9)]
    _mock_tcgplayer(monkeypatch, [{"groupId": 15601, "name": "ZQ156S: Testset"}], products, prices)

    asyncio.run(catalog_svc.fill_region_from_tcgplayer(db, "west"))

    db.expire_all()
    assert db.get(TcgdexCatalog, "test156-a").price_usd == Decimal("5")        # alt bleibt
    assert db.get(TcgdexCatalog, "test156-b").price_usd == Decimal("2.5")      # Nachbar neu
    alt = db.get(SealedCatalog, 15600032)
    assert alt.price_usd == Decimal("40")
    assert alt.price_usd_updated == "2026-01-01T00:00:00+00:00"                # kein frischer Stempel


def test_grenzwerte_werden_geschrieben_und_halbcent_ueber_der_grenze_nicht(db, monkeypatch):
    """Gegenprobe: 0.01 und 99999999.99 sind gültig; 99999999.995 rundet in PG
    auf 100000000.00 und fällt weg — die Kontrollkarte bekommt ihren Preis."""
    for i, nr in enumerate(("1", "2", "3", "4")):
        db.add(TcgdexCatalog(card_id=f"test156-g{i}", region="west", set_id="zq156s", set_code="ZQ156S",
                             local_id=nr))
    db.commit()
    products = [_karte(f"00{n}", 15600100 + n) for n in (1, 2, 3, 4)]
    prices = [_satz(15600101, "Normal", 0.01), _satz(15600102, "Normal", 99999999.99),
              _satz(15600103, "Normal", 99999999.995), _satz(15600104, "Normal", 1.5)]
    _mock_tcgplayer(monkeypatch, [{"groupId": 15601, "name": "ZQ156S: Testset"}], products, prices)

    ergebnis = asyncio.run(catalog_svc.fill_region_from_tcgplayer(db, "west"))

    db.expire_all()
    werte = [db.get(TcgdexCatalog, f"test156-g{i}").price_usd for i in range(4)]
    assert werte == [Decimal("0.01"), Decimal("99999999.99"), None, Decimal("1.5")]
    assert ergebnis["prices"] == 3


def test_prices_zaehlt_nicht_was_ein_rollback_verworfen_hat(db, monkeypatch):
    """Schlägt der Commit des Sets aus anderem Grund fehl, steht `prices` auf 0
    (vorher zählte der Zähler schon vor dem Commit)."""
    _zwei_karten(db)
    products, prices = _abgleich_daten("sealed", 50.0)
    _mock_tcgplayer(monkeypatch, [{"groupId": 15601, "name": "ZQ156S: Testset"}], products, prices)
    echt = db.commit
    zaehler = {"n": 0}

    def commit_scheitert_einmal():
        zaehler["n"] += 1
        if zaehler["n"] == 1:
            raise RuntimeError("Commit scheitert (Test)")
        echt()

    monkeypatch.setattr(db, "commit", commit_scheitert_einmal)

    ergebnis = asyncio.run(catalog_svc.fill_region_from_tcgplayer(db, "west"))

    assert ergebnis["prices"] == 0 and ergebnis["sets"] == 0
    db.expire_all()
    assert db.get(TcgdexCatalog, "test156-b").price_usd is None


# ── Anreicherung (enrich_catalog → _apply_full) und €-Repass ─────────────────


def _mock_tcgdex_karten(monkeypatch, karten):
    async def get_card(cid, lang="en"):
        d = karten.get(cid)
        return TcgdexCard.model_validate(d) if d else None

    monkeypatch.setattr(tcgdex, "get_card", get_card)


def _katalog_zeilen(db, ids, enriched=False, **kw):
    for cid in ids:
        db.add(TcgdexCatalog(card_id=cid, region="west", set_id="zq156e", set_code="ZQ156E",
                             local_id="1", enriched=enriched, **kw))
    db.commit()


@pytest.mark.parametrize("vorher", [None, Decimal("5")], ids=["ohne_preis", "alter_preis"])
@pytest.mark.parametrize("wert", [
    pytest.param(1e9, id="1e9"), pytest.param(-5, id="negativ"), pytest.param(NAN, id="nan"),
    pytest.param(INF, id="infinity"),
])
def test_cardmarket_stoerer_kippt_den_anreicherungsschub_nicht(db, monkeypatch, wert, vorher):
    _katalog_zeilen(db, ["test156-e1", "test156-e2", "test156-e3"])
    if vorher is not None:
        db.get(TcgdexCatalog, "test156-e1").price_eur = vorher
        db.commit()
    _mock_tcgdex_karten(monkeypatch, {
        "test156-e1": {"id": "test156-e1", "pricing": {"cardmarket": {"avg": wert, "low": wert, "trend": 1.0}}},
        "test156-e2": {"id": "test156-e2", "pricing": {"cardmarket": {"avg": 2.5, "updated": "2026-12-01"}}},
        "test156-e3": {"id": "test156-e3", "rarity": "Rare"},
    })

    ergebnis = asyncio.run(catalog_svc.enrich_catalog(db, limit=100000))

    db.expire_all()
    e1, e2, e3 = (db.get(TcgdexCatalog, f"test156-e{i}") for i in (1, 2, 3))
    assert (e1.enriched, e2.enriched, e3.enriched) == (True, True, True)   # der Schub lief durch
    assert e1.price_eur == vorher                                          # Störer: nichts / alter bleibt
    assert e2.price_eur == Decimal("2.5")                                  # Nachbar bekommt ihren Preis
    assert e3.rarity == "Rare" and e3.price_eur is None
    assert ergebnis["enriched"] >= 3


@pytest.mark.parametrize("wert", STOERER)
def test_tcgplayer_stoerer_kippt_den_anreicherungsschub_nicht(db, monkeypatch, wert):
    _katalog_zeilen(db, ["test156-e1", "test156-e2"])
    _mock_tcgdex_karten(monkeypatch, {
        "test156-e1": {"id": "test156-e1", "pricing": {"tcgplayer": {
            "updated": "2026-12-01", "normal": {"marketPrice": wert}}}},
        "test156-e2": {"id": "test156-e2", "pricing": {"tcgplayer": {
            "updated": "2026-12-01", "normal": {"marketPrice": 3.5}}}},
    })

    ergebnis = asyncio.run(catalog_svc.enrich_catalog(db, limit=100000))

    db.expire_all()
    e1, e2 = db.get(TcgdexCatalog, "test156-e1"), db.get(TcgdexCatalog, "test156-e2")
    assert e1.enriched is True and e2.enriched is True
    assert e1.price_usd is None
    assert e2.price_usd == Decimal("3.5")
    assert ergebnis["enriched"] >= 2


@pytest.mark.parametrize("wert", [pytest.param(1e9, id="1e9"), pytest.param(NAN, id="nan"),
                                  pytest.param(-5, id="negativ")])
def test_euro_repass_uebernimmt_keinen_stoerer_und_laeuft_durch(db, monkeypatch, wert):
    """Rollierender €-Repass: derselbe `catalog_prices` — Störer fällt weg, der
    Nachbar bekommt seinen Preis, beide bekommen den Prüfstempel."""
    _katalog_zeilen(db, ["test156-r1", "test156-r2"], enriched=True)
    db.get(TcgdexCatalog, "test156-r1").price_eur = Decimal("5")
    db.commit()
    _mock_tcgdex_karten(monkeypatch, {
        "test156-r1": {"id": "test156-r1", "pricing": {"cardmarket": {"avg": wert}}},
        "test156-r2": {"id": "test156-r2", "pricing": {"cardmarket": {"avg": 2.5, "updated": "2026-12-02"}}},
    })

    ergebnis = asyncio.run(catalog_svc.refresh_catalog_eur(db, limit=100000))

    db.expire_all()
    r1, r2 = db.get(TcgdexCatalog, "test156-r1"), db.get(TcgdexCatalog, "test156-r2")
    assert r1.price_eur == Decimal("5")            # alter Preis bleibt
    assert r2.price_eur == Decimal("2.5")
    assert r1.price_eur_checked is not None and r2.price_eur_checked is not None
    assert ergebnis["visited"] >= 2 and ergebnis["updated"] >= 1


def test_catalog_prices_verwirft_stoerer_je_feld():
    pr = catalog_svc.catalog_prices(tcgdex.Pricing.model_validate({
        "cardmarket": {"avg": 1.5, "low": 1e9, "trend": -2.0},
        "tcgplayer": {"normal": {"marketPrice": "abc"}}}))
    assert (pr["eur"], pr["eur_low"], pr["eur_trend"], pr["usd"]) == (1.5, None, None, None)


# ── Pydantic-lax (TCGdex-Modelle) ────────────────────────────────────────────


def test_dexid_und_kartenzahl_true_und_kommazahl_sind_keine_ganzzahl_aber_die_karte_kommt_an():
    karte = TcgdexCard.model_validate({
        "id": "test156-p", "rarity": "Common",
        "dexId": [True], "set": {"id": "zq", "cardCount": {"official": 12.0, "total": True}}})
    assert karte.rarity == "Common"
    assert karte.dex_id is None
    assert karte.set.cardCount.official is None and karte.set.cardCount.total is None


@pytest.mark.parametrize("dex, erwartet", [
    ([12.0], None), ([True], None), (["x"], None), ([[1]], None), ("kaputt", None), ({"a": 1}, None),
    ([25], 25), (["25"], 25),
])
def test_dexid_liest_nur_echte_ganzzahlen(dex, erwartet):
    assert TcgdexCard.model_validate({"id": "x", "dexId": dex}).dex_id == erwartet


@pytest.mark.parametrize("zahl, erwartet", [(80, 80), ("117", 117), (12.0, None), (True, None),
                                            ("abc", None), (-1, None), (2**40, None), ([1], None)])
def test_kartenzahl_nur_echte_ganzzahlen(zahl, erwartet):
    brief = TcgdexSetBrief.model_validate({"id": "x", "cardCount": {"official": zahl, "total": zahl}})
    assert (brief.cardCount.official, brief.cardCount.total) == (erwartet, erwartet)


# ── Set-Sync: Kürzel ─────────────────────────────────────────────────────────


@pytest.mark.parametrize("abbr", [
    pytest.param({"official": 151}, id="zahl"),
    pytest.param(["x"], id="liste"),
    pytest.param({}, id="leer"),
    pytest.param("ZQ", id="text"),
    pytest.param({"official": ["a"]}, id="liste_im_feld"),
    pytest.param({"official": True}, id="wahrheitswert"),
])
def test_set_sync_kippt_an_einem_unbrauchbaren_kuerzel_nicht(db, monkeypatch, abbr):
    """Beide Stellen (Auflösung vorhandener Sets, Anlage neuer Sets) sehen das
    Kürzel von ZQ156A; die übrigen Sets synchronisieren, das Kürzel des Sets
    fällt auf die set_id zurück."""
    en = [TcgdexSetBrief(id="ZQ156A", name="ZQ156 Kaputt"), TcgdexSetBrief(id="ZQ156B", name="ZQ156 Gut")]

    async def get_sets(region):
        return en if region == "en" else []

    async def get_set(sid, lang):
        if sid == "ZQ156A":
            return {"abbreviation": abbr}
        if sid == "ZQ156B":
            return {"abbreviation": {"official": " zq156g "}}
        return {}

    monkeypatch.setattr(tcgdex, "get_sets", get_sets)
    monkeypatch.setattr(tcgdex, "get_set", get_set)

    spalten = [c.key for c in PokemonSet.__table__.columns]
    vorher = [{k: getattr(r, k) for k in spalten} for r in db.query(PokemonSet)]
    db.rollback()
    try:
        ergebnis = asyncio.run(set_sync.sync_sets())

        assert ergebnis.get("created", 0) >= 2
        db.expire_all()
        kaputt = db.query(PokemonSet).filter(PokemonSet.set_id == "ZQ156A").one()
        gut = db.query(PokemonSet).filter(PokemonSet.set_id == "ZQ156B").one()
        assert kaputt.code == "ZQ156A"           # ohne Kürzel-Auflösung: Fallback set_id
        assert gut.code == "ZQ156G"              # Nachbar: Kürzel wie bisher gelesen
    finally:
        db.rollback()
        codes = {z["code"] for z in vorher}
        db.query(PokemonSet).filter(~PokemonSet.code.in_(codes)).delete(synchronize_session=False)
        for z in vorher:
            db.merge(PokemonSet(**z))
        db.commit()


def test_set_sync_loest_vorhandenes_set_ueber_kuerzel_auf_wie_bisher(db, monkeypatch):
    """Gegenprobe zu Stelle 1 (abbr_to_id): eine vorhandene Zeile mit dem Code
    des Kürzels bekommt ihre set_id; ein Nachbar mit Zahl als Kürzel stört nicht."""
    db.add(PokemonSet(code="ZQ156K", name="ZQ156 Alt"))
    db.commit()
    en = [TcgdexSetBrief(id="zq156-neu", name="ZQ156 Neu"), TcgdexSetBrief(id="zq156-zahl", name="ZQ156 Zahl")]

    async def get_sets(region):
        return en if region == "en" else []

    async def get_set(sid, lang):
        if sid == "zq156-neu":
            return {"abbreviation": {"official": "zq156k"}}
        if sid == "zq156-zahl":
            return {"abbreviation": {"official": 151}}
        return {}

    monkeypatch.setattr(tcgdex, "get_sets", get_sets)
    monkeypatch.setattr(tcgdex, "get_set", get_set)
    spalten = [c.key for c in PokemonSet.__table__.columns]
    vorher = [{k: getattr(r, k) for k in spalten} for r in db.query(PokemonSet)]
    db.rollback()
    try:
        asyncio.run(set_sync.sync_sets())
        db.expire_all()
        assert db.get(PokemonSet, "ZQ156K").set_id == "zq156-neu"
        assert db.query(PokemonSet).filter(PokemonSet.set_id == "zq156-zahl").one().code == "zq156-zahl"
    finally:
        db.rollback()
        codes = {z["code"] for z in vorher}
        db.query(PokemonSet).filter(~PokemonSet.code.in_(codes)).delete(synchronize_session=False)
        for z in vorher:
            db.merge(PokemonSet(**z))
        db.commit()
