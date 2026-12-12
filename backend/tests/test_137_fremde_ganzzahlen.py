"""
#137: Zahlen aus fremden Daten (TCGdex, TCGplayer) ohne Grenze.

- Preis-Abgleich (`fill_region_from_tcgplayer`): eine localId mit über 4300
  Ziffern (`int()` wirft), ein Nenner mit über 4300 Ziffern
  (`tcgcsv.product_denominator`) und eine Sealed-`productId` über int4 bzw.
  ohne Ganzzahlwert kippten je den Abgleich des GANZEN Sets (Rollback, keine
  Preise). Erwartet: der Störer fällt weg, die übrigen Karten des Sets
  bekommen ihren Preis.
- Integer-Spalten aus TCGdex: `dex_id` (dexId[0]) und die Kartenzahlen eines
  Sets (`card_count_official`/`card_count_total`, roh aus dem JSON). Ein Wert
  über 2**31-1 sprengte den Schreibvorgang (22003) — beim Set-Sync den Commit
  ALLER Sets. Erwartet: solche Werte zählen als fehlend.

Alle Eingaben erfunden, kein Netz; geschrieben wird gegen das echte
PostgreSQL der Suite (SQLite kennt die int4-Grenze nicht).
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
from app.services.zahlen import INT4_MAX, int4_aus_fremddaten

UEBER_STELLENGRENZE = "9" * 4301        # int() wirft ValueError
UEBER_INT4 = INT4_MAX + 1


# ── Lesehilfe ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("wert, erwartet", [
    (0, 0), (25, 25), (INT4_MAX, INT4_MAX), ("120", 120), ("007", 7),
])
def test_int4_aus_fremddaten_liest_ganzzahlen_im_spaltenbereich(wert, erwartet):
    assert int4_aus_fremddaten(wert) == erwartet


@pytest.mark.parametrize("wert", [
    UEBER_INT4, pytest.param(10**5000, id="riesig"), -1, True, False, 12.0, float("inf"), None, "", "abc", "-5", "1_000",
    " 12", "²", str(UEBER_INT4), UEBER_STELLENGRENZE, [12], {"official": 12},
    "١٢", "１２",                     # Ziffern anderer Schriften: PG las sie nie
])
def test_int4_aus_fremddaten_verwirft_alles_andere(wert):
    assert int4_aus_fremddaten(wert) is None


# ── tcgcsv: Nenner ───────────────────────────────────────────────────────────


@pytest.mark.parametrize("nummer", ["001/" + UEBER_STELLENGRENZE, "1/00" + UEBER_STELLENGRENZE])
def test_denominator_ueber_der_stellengrenze_ist_none(nummer):
    p = {"extendedData": [{"name": "Number", "value": nummer}]}
    assert tcgcsv.product_denominator(p) is None


@pytest.mark.parametrize("nummer, erwartet", [("009/080", 80), ("1/ 100 ", 100), ("1/٣", 3)])
def test_denominator_liest_wie_bisher(nummer, erwartet):
    p = {"extendedData": [{"name": "Number", "value": nummer}]}
    assert tcgcsv.product_denominator(p) == erwartet


# ── TCGdex: dexId ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("dex, erwartet", [
    ([25], 25), ([0], 0), ([INT4_MAX, 1], INT4_MAX), ([UEBER_INT4], None), ([-1], None), ([], None), (None, None),
])
def test_dex_id_nur_im_spaltenbereich(dex, erwartet):
    assert TcgdexCard(id="x", dexId=dex).dex_id == erwartet


@pytest.fixture()
def db(client):
    session = SessionLocal()
    yield session
    try:
        session.rollback()
        session.query(SealedCatalog).filter(
            SealedCatalog.product_id.between(13700000, 13799999)).delete(synchronize_session=False)
        session.query(SealedCatalog).filter(
            SealedCatalog.product_id.in_([-7, 0])).delete(synchronize_session=False)
        session.query(TcgdexCatalog).filter(
            TcgdexCatalog.card_id.like("test137%")).delete(synchronize_session=False)
        session.query(PokemonSet).filter(
            PokemonSet.code.like("ZQ137%")).delete(synchronize_session=False)
        session.commit()
    finally:
        session.close()


def test_dex_id_ueber_int4_sprengt_den_katalog_nicht(db):
    """Durch `_apply_full` (Anreicherung) in die echte Spalte geschrieben."""
    db.add(TcgdexCatalog(card_id="test137-dex", region="west", set_id="zq137", set_code="ZQ137D", local_id="1"))
    db.commit()
    row = db.get(TcgdexCatalog, "test137-dex")
    catalog_svc._apply_full(row, TcgdexCard(id="test137-dex", dexId=[UEBER_INT4], rarity="Common"))
    db.commit()                      # vorher: 22003, der Anreicherungslauf brach ab
    db.expire_all()
    row = db.get(TcgdexCatalog, "test137-dex")
    assert row.dex_id is None
    assert row.rarity == "Common"    # der Rest der Karte ist übernommen


# ── Preis-Abgleich: Probe an der Tür (TCGplayer gemockt) ─────────────────────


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


def _karte(nummer, pid):
    return {"productId": pid, "name": f"Karte {nummer}",
            "extendedData": [{"name": "Number", "value": nummer}]}


_STOERER = {
    # Eine Katalogkarte desselben Sets mit überlanger localId.
    "localid_ueber_stellengrenze": ("karte", "1" + UEBER_STELLENGRENZE),
    # Sealed-Produkte (ohne Nummer) mit unbrauchbarer productId.
    "sealed_id_ueber_int4": ("sealed", UEBER_INT4),
    "sealed_id_text": ("sealed", "abc"),
    "sealed_id_wahrheitswert": ("sealed", True),
    "sealed_id_negativ": ("sealed", -7),
    "sealed_id_null": ("sealed", 0),
    # Ziffern einer anderen Schrift für 13700003: kein Produkt anlegen.
    "sealed_id_fremdziffern": ("sealed", "١٣٧٠٠٠٠٣"),
}


@pytest.mark.parametrize("stoerer", sorted(_STOERER))
def test_ein_stoerer_kippt_den_preis_abgleich_des_sets_nicht(db, monkeypatch, stoerer):
    art, wert = _STOERER[stoerer]
    db.add(TcgdexCatalog(card_id="test137-a", region="west", set_id="zq137s",
                         set_code="ZQ137S", local_id="007"))
    if art == "karte":
        db.add(TcgdexCatalog(card_id="test137-b", region="west", set_id="zq137s",
                             set_code="ZQ137S", local_id=wert))
    db.commit()
    eins_vorher = db.query(SealedCatalog).filter(SealedCatalog.product_id == 1).count()

    products = [
        _karte("007/100", 13700001),
        {"productId": 13700002, "name": "ZQ137 Elite Trainer Box"},   # gültiges Sealed
    ]
    if art == "sealed":
        products.append({"productId": wert, "name": "ZQ137 Kaputte Box"})
    prices = [
        {"productId": 13700001, "subTypeName": "Normal", "marketPrice": 2.5},
        {"productId": 13700002, "subTypeName": "Normal", "marketPrice": 99.0},
    ]
    # Gruppenname „ZQ137S: …" → Namens-Präfix = vertrauter Treffer.
    _mock_tcgplayer(monkeypatch, [{"groupId": 13701, "name": "ZQ137S: Testset"}], products, prices)

    asyncio.run(catalog_svc.fill_region_from_tcgplayer(db, "west"))

    db.expire_all()
    assert db.get(TcgdexCatalog, "test137-a").price_usd == Decimal("2.5")
    sealed = db.get(SealedCatalog, 13700002)
    assert sealed is not None and sealed.price_usd == Decimal("99")
    # Kein Produkt mit unbrauchbarer Kennung angelegt (der Bereich gehört nur
    # diesem Test; die gültigen sind 13700001/13700002).
    ids = {r.product_id for r in db.query(SealedCatalog).filter(
        SealedCatalog.product_id.between(13700000, 13799999))}
    assert ids == {13700002}
    if stoerer == "sealed_id_negativ":
        assert db.get(SealedCatalog, -7) is None
    if stoerer == "sealed_id_null":
        assert db.get(SealedCatalog, 0) is None
    if stoerer == "sealed_id_wahrheitswert":   # True == 1: kein Produkt 1
        assert db.query(SealedCatalog).filter(SealedCatalog.product_id == 1).count() == eins_vorher
    if art == "karte":
        assert db.get(TcgdexCatalog, "test137-b").price_usd is None


def test_text_productid_findet_ihren_text_preissatz(db, monkeypatch):
    """Sealed-productId als Text („13700020"): Schlüssel 13700020, Preis aus
    dem Preissatz mit derselben Text-Kennung — neu angelegt und aufgefrischt
    (Gegenprüfer/Fremdprüfer: vorher suchte der Preis mit der Zahl)."""
    db.add(SealedCatalog(product_id=13700021, region="west", name="ZQ137 Alt",
                         price_usd=Decimal("40"), price_usd_updated="2026-01-01T00:00:00+00:00"))
    db.add(TcgdexCatalog(card_id="test137-t", region="west", set_id="zq137t", set_code="ZQ137T", local_id="1"))
    db.commit()
    products = [_karte("1/100", 13700022),
                {"productId": "13700020", "name": "ZQ137 Box Text"},
                {"productId": "13700021", "name": "ZQ137 Alt neu"}]
    prices = [{"productId": 13700022, "subTypeName": "Normal", "marketPrice": 1.5},
              {"productId": "13700020", "subTypeName": "Normal", "marketPrice": 55.0},
              {"productId": "13700021", "subTypeName": "Normal", "marketPrice": 45.0}]
    _mock_tcgplayer(monkeypatch, [{"groupId": 13703, "name": "ZQ137T: Testset"}], products, prices)

    asyncio.run(catalog_svc.fill_region_from_tcgplayer(db, "west"))

    db.expire_all()
    assert db.get(TcgdexCatalog, "test137-t").price_usd == Decimal("1.5")   # Set lief
    assert db.get(SealedCatalog, 13700020).price_usd == Decimal("55")
    alt = db.get(SealedCatalog, 13700021)
    assert (alt.name, alt.price_usd) == ("ZQ137 Alt neu", Decimal("45"))
    assert alt.price_usd_updated != "2026-01-01T00:00:00+00:00"


def test_fremdziffern_productid_ueberschreibt_kein_anderes_produkt(db, monkeypatch):
    """„١٣٧٠٠٠٣١" (arabisch-indische Ziffern) darf die bestehende Zeile
    13700031 nicht treffen (Gegenprüfer: Name, Set und Preis überschrieben)."""
    db.add(SealedCatalog(product_id=13700031, region="west", name="ZQ137 Echte Box",
                         set_code="ZQ137E", price_usd=Decimal("10")))
    db.add(TcgdexCatalog(card_id="test137-f", region="west", set_id="zq137f", set_code="ZQ137F", local_id="1"))
    db.commit()
    products = [_karte("1/100", 13700032), {"productId": "١٣٧٠٠٠٣١", "name": "ZQ137 Fremde Box"}]
    prices = [{"productId": 13700032, "subTypeName": "Normal", "marketPrice": 1.5},
              {"productId": 13700031, "subTypeName": "Normal", "marketPrice": 999.0}]
    _mock_tcgplayer(monkeypatch, [{"groupId": 13704, "name": "ZQ137F: Testset"}], products, prices)

    asyncio.run(catalog_svc.fill_region_from_tcgplayer(db, "west"))

    db.expire_all()
    assert db.get(TcgdexCatalog, "test137-f").price_usd == Decimal("1.5")   # Set lief
    echt = db.get(SealedCatalog, 13700031)
    assert (echt.name, echt.set_code, echt.price_usd) == ("ZQ137 Echte Box", "ZQ137E", Decimal("10"))


def test_fuehrende_nullen_im_schluessel_wie_bisher(db, monkeypatch):
    """localId „000" und „007" treffen die Produktnummern „0/…" und „7/…"
    (vorher str(int(lid)), jetzt lstrip — gleiches Ergebnis)."""
    db.add(TcgdexCatalog(card_id="test137-n0", region="west", set_id="zq137n", set_code="ZQ137N", local_id="000"))
    db.add(TcgdexCatalog(card_id="test137-n7", region="west", set_id="zq137n", set_code="ZQ137N", local_id="007"))
    db.commit()
    products = [_karte("000/100", 13700010), _karte("7/100", 13700011)]
    prices = [{"productId": 13700010, "subTypeName": "Normal", "marketPrice": 1.25},
              {"productId": 13700011, "subTypeName": "Normal", "marketPrice": 3.75}]
    _mock_tcgplayer(monkeypatch, [{"groupId": 13702, "name": "ZQ137N: Testset"}], products, prices)

    asyncio.run(catalog_svc.fill_region_from_tcgplayer(db, "west"))

    db.expire_all()
    assert db.get(TcgdexCatalog, "test137-n0").price_usd == Decimal("1.25")
    assert db.get(TcgdexCatalog, "test137-n7").price_usd == Decimal("3.75")


def test_ueberlanger_nenner_kippt_die_set_pruefung_nicht(db, monkeypatch):
    """Fremd-Vokabular-Treffer (abbreviation) wird über die Nenner geprüft
    (#64) — ein Nenner über der Stellengrenze warf dort ValueError."""
    db.add(PokemonSet(code="ZQ137V", name="ZQ137 Verifiziert", card_count_official=100))
    db.add(TcgdexCatalog(card_id="test137-v", region="west", set_id="zq137-ohne-gruppe",
                         set_code="ZQ137V", local_id="2"))
    db.commit()
    products = [_karte("001/100", 13700021), _karte("002/100", 13700022), _karte("003/100", 13700023),
                _karte("004/" + UEBER_STELLENGRENZE, 13700024)]
    prices = [{"productId": 13700022, "subTypeName": "Normal", "marketPrice": 4.5}]
    _mock_tcgplayer(monkeypatch, [{"groupId": 13703, "abbreviation": "ZQ137V", "name": "Fremdset ohne Präfix"}],
                    products, prices)

    asyncio.run(catalog_svc.fill_region_from_tcgplayer(db, "west"))

    db.expire_all()
    assert db.get(TcgdexCatalog, "test137-v").price_usd == Decimal("4.5")


# ── Set-Sync: Kartenzahlen ───────────────────────────────────────────────────


@pytest.mark.parametrize("detail, brief, erwartet", [
    ({"cardCount": {"official": UEBER_INT4, "total": "abc"}}, CardCount(official=80, total=117), (80, 117)),
    ({"cardCount": "kaputt"}, CardCount(official=63, total=92), (63, 92)),
    ({"cardCount": {"official": True, "total": -3}}, None, (None, None)),
    ({"cardCount": {"official": 10, "total": "12"}}, CardCount(official=UEBER_INT4, total=UEBER_INT4), (10, 12)),
    ({}, CardCount(official=UEBER_INT4, total=10**40), (None, None)),
    ({"cardCount": {"official": 0}}, CardCount(official=50, total=None), (50, None)),
])
def test_region_sync_schreibt_nur_kartenzahlen_im_spaltenbereich(db, monkeypatch, detail, brief, erwartet):
    sets = [TcgdexSetBrief(id="ZQ137R", name="ZQ137 Region", cardCount=brief)]

    async def get_sets(region):
        return sets

    async def get_set(sid, lang):
        return {"serie": {"id": "zq"}, **detail}

    monkeypatch.setattr(tcgdex, "get_sets", get_sets)
    monkeypatch.setattr(tcgdex, "get_set", get_set)

    created = asyncio.run(set_sync._sync_region_sets(db, "ja", {}, set()))
    db.commit()                      # vorher: 22003 bzw. AttributeError

    assert created == 1
    db.expire_all()
    row = db.get(PokemonSet, "ZQ137R")
    assert (row.card_count_official, row.card_count_total) == erwartet


def test_set_sync_westen_schreibt_kartenzahl_ueber_int4_nicht(db, monkeypatch):
    """Durch `sync_sets` (Anreicherung `_enrich`): EIN Commit für alle Sets —
    ein Wert über int4 kippte vorher den ganzen Set-Sync."""
    en = [TcgdexSetBrief(id="ZQ137W", name="ZQ137 West", cardCount=CardCount(official=30, total=33))]

    async def get_sets(region):
        return en if region == "en" else []

    async def get_set(sid, lang):
        if sid == "ZQ137W":
            return {"cardCount": {"official": UEBER_INT4, "total": 10**30}}
        return {}

    monkeypatch.setattr(tcgdex, "get_sets", get_sets)
    monkeypatch.setattr(tcgdex, "get_set", get_set)

    # sync_sets reichert ALLE Sets an und löscht Pocket-Sets — die Tabelle
    # gehört nicht diesem Test: vorher sichern, danach zurückschreiben
    # (Fremdprüfer: sonst beeinflusst der Test andere Tests der Suite).
    spalten = [c.key for c in PokemonSet.__table__.columns]
    vorher = [{k: getattr(r, k) for k in spalten} for r in db.query(PokemonSet)]
    db.rollback()
    try:
        ergebnis = asyncio.run(set_sync.sync_sets())

        assert ergebnis.get("created", 0) >= 1
        db.expire_all()
        row = db.get(PokemonSet, "ZQ137W")
        assert row is not None
        assert (row.card_count_official, row.card_count_total) == (30, 33)
    finally:
        db.rollback()
        codes = {z["code"] for z in vorher}
        db.query(PokemonSet).filter(~PokemonSet.code.in_(codes)).delete(synchronize_session=False)
        for z in vorher:
            db.merge(PokemonSet(**z))
        db.commit()
