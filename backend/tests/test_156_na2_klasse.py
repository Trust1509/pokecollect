"""
#156 Nacharbeit 2: Ein Fremdwert kostet höchstens sich selbst.

R1 Jede Schleife über Fremddaten isoliert je Element (Kernfund: ein falsch
   typisiertes Kartenfeld rollte über `get_card_by_set` den ganzen Preislauf
   zurück; NUL kippte `sync_catalog` und den Set-Sync).
R2 Nie 0 / unter einem Cent schreiben.
R3 Ein fremder Zeitstempel ist plausibel (nicht Zukunft, nicht uralt) oder zählt nicht.
R4 Ein Stempel deckt nur, was im selben Zug geschrieben wurde; Ausweichen auf
   eine andere Variante nur bei FEHLEN, nie bei kaputt.
R5 Steuerzeichen-Prüfung NACH dem Trimmen. R6 Trennschärfe.

GEMOCKT wird NUR die Netzgrenze: httpx per `MockTransport` (TCGdex UND tcgcsv) —
nie `fetch_tcgdex_card`, `get_card` oder eine andere Funktion zwischen Netz und
Schreiben. Element-Fehler beim Schreiben werden mit einem echten PostgreSQL-
Trigger erzeugt. Alle Eingaben erfunden.
"""

import asyncio
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import text

from app.database import SessionLocal
from app.models.card import PokemonCard, PreisHistorie
from app.models.pokemon_set import PokemonSet
from app.models.sealed import SealedCatalog
from app.models.tcgdex_catalog import TcgdexCatalog
from app.services import catalog as catalog_svc
from app.services import pricing, set_sync, tcgcsv, tcgdex
from app.services.tcgdex import Pricing
from app.services.zahlen import (
    ist_nullpreis, preis_aus_fremddaten, text_aus_fremddaten, zeitstempel_aus_fremddaten,
)

NAN = float("nan")


def _jetzt(tage=0):
    return (datetime.now(timezone.utc) + timedelta(days=tage)).isoformat()


# ── Netzgrenze: httpx.MockTransport für TCGdex UND tcgcsv ────────────────────


class Netz:
    """Routen nach Pfad-Ende. TCGdex: `routen["sets/zq156n/1"] = {...}` (Sprache egal);
    tcgcsv: `routen["3/groups"]`. Unbekannt → 404."""

    def __init__(self, monkeypatch):
        self.routen: dict = {}
        self.anfragen: list[str] = []
        echte = self.echte = httpx.AsyncClient

        def handler(request: httpx.Request) -> httpx.Response:
            pfad = request.url.path.strip("/")
            self.anfragen.append(pfad)
            for ende, body in self.routen.items():
                if pfad.endswith(ende):
                    if isinstance(body, Exception):
                        raise body                      # Transportfehler, der KEIN httpx.HTTPError ist
                    if isinstance(body, bytes):
                        return httpx.Response(200, content=body)
                    return httpx.Response(200, content=json.dumps(body).encode())
            return httpx.Response(404, content=b"{}")

        monkeypatch.setattr(httpx, "AsyncClient",
                            lambda **kw: echte(transport=httpx.MockTransport(handler), **kw))


@pytest.fixture()
def netz(monkeypatch):
    # tcgcsv wartet 250 ms je Abruf — im Test unnötig (die Pause ist Etikette, kein Verhalten)
    orig = tcgcsv._get_json

    async def schnell(path, *, sleep=None):
        async def kein_schlaf(_):
            return None
        return await orig(path, sleep=kein_schlaf)

    monkeypatch.setattr(tcgcsv, "_get_json", schnell)
    return Netz(monkeypatch)


@pytest.fixture()
def db(client):
    s = SessionLocal()
    yield s
    try:
        s.rollback()
        for tbl in ("tcgdex_catalog", "sealed_catalog", "pokemon_sets"):
            s.execute(text(f"DROP TRIGGER IF EXISTS zq156_stoerer ON {tbl}"))
        s.execute(text("DROP FUNCTION IF EXISTS zq156_stoerer()"))
        s.query(PreisHistorie).filter(PreisHistorie.karte_id.in_(
            s.query(PokemonCard.id).filter(PokemonCard.kartenname.like("ZQ156R%")))
        ).delete(synchronize_session=False)
        s.query(PokemonCard).filter(PokemonCard.kartenname.like("ZQ156R%")).delete(synchronize_session=False)
        s.query(SealedCatalog).filter(SealedCatalog.product_id.between(15960000, 15969999)).delete(
            synchronize_session=False)
        s.query(TcgdexCatalog).filter(TcgdexCatalog.card_id.like("test156r%")).delete(synchronize_session=False)
        s.query(TcgdexCatalog).filter(TcgdexCatalog.card_id.like("zq156r%")).delete(synchronize_session=False)
        s.query(PokemonSet).filter(PokemonSet.code.like("ZQ156R%")).delete(synchronize_session=False)
        s.commit()
    finally:
        s.close()


def _trigger(db, tabelle, spalte, wert):
    """Ein echter Schreibfehler an GENAU einem Element: PostgreSQL lehnt INSERT/UPDATE
    dieser Zeile ab (ein Fehler, den keine Vorprüfung im Code kennt)."""
    db.execute(text(f"""
        CREATE OR REPLACE FUNCTION zq156_stoerer() RETURNS trigger AS $$
        BEGIN
            IF NEW.{spalte}::text = '{wert}' THEN
                RAISE EXCEPTION 'Teststörer % ', NEW.{spalte}::text;
            END IF;
            RETURN NEW;
        END $$ LANGUAGE plpgsql"""))
    db.execute(text(f"""
        CREATE TRIGGER zq156_stoerer BEFORE INSERT OR UPDATE ON {tabelle}
        FOR EACH ROW EXECUTE FUNCTION zq156_stoerer()"""))
    db.commit()


# ══ R1: Isolation je Element ═════════════════════════════════════════════════

P1_STOERER = [
    pytest.param({"rarity": 5}, id="rarity_zahl"),
    pytest.param({"set": "x"}, id="set_text"),
    pytest.param({"localId": 7}, id="localid_zahl"),
    pytest.param({"variants": [1]}, id="variants_liste"),
    # #163 NA2: `{"variants": {"holo": "kaputt"}}` gehört nicht mehr hierher — das kaputte Flag sperrt
    # nur Reverse-Karten (test_163_na1_klasse, test_k5_*); eine Karte ohne Reverse bekommt ihren €.
]


@pytest.mark.parametrize("stoerer", P1_STOERER)
def test_p1_falsch_typisiertes_kartenfeld_kippt_den_preislauf_nicht(db, netz, stoerer):
    """Durch die echte Tür: `refresh_prices_for_cards` → `fetch_tcgdex_card` →
    `get_card_by_set` → Modellprüfung, nur httpx gemockt."""
    ids = []
    for nr in ("1", "2"):
        c = PokemonCard(kartenname=f"ZQ156R Karte {nr}", besessen=True, set_id="zq156n", karten_nr=nr,
                        sprache="EN")
        db.add(c)
        db.flush()
        ids.append(c.id)
    db.commit()
    netz.routen["sets/zq156n/1"] = {"id": "zq156n-1", "pricing": {"cardmarket": {"avg30": 9.0}}, **stoerer}
    netz.routen["sets/zq156n/2"] = {"id": "zq156n-2", "pricing": {"cardmarket": {"avg30": 2.5}}}

    asyncio.run(pricing.refresh_prices_for_cards(db, ids))

    db.expire_all()
    assert db.get(PokemonCard, ids[1]).wert_eur == Decimal("2.50")   # Nachbar bekommt seinen Preis
    assert db.get(PokemonCard, ids[0]).wert_eur is None              # Störer: kein (falscher) Preis
    assert db.query(PreisHistorie).filter(PreisHistorie.karte_id == ids[1]).count() == 1


def test_p1_fehler_der_preisfindung_einer_karte_kostet_nur_diese_karte(db, netz, monkeypatch):
    """Zweite Linie: auch ein Fehler, den `get_card_by_set` nicht fängt, bleibt bei der Karte."""
    ids = []
    for nr in ("1", "2"):
        c = PokemonCard(kartenname=f"ZQ156R Karte {nr}", besessen=True, set_id="zq156n", karten_nr=nr,
                        sprache="EN")
        db.add(c)
        db.flush()
        ids.append(c.id)
    db.commit()
    netz.routen["sets/zq156n/2"] = {"id": "zq156n-2", "pricing": {"cardmarket": {"avg30": 2.5}}}
    echt = netz.echte

    def handler(request):
        if request.url.path.endswith("sets/zq156n/1"):
            raise RuntimeError("Transportfehler (Test)")   # kein httpx.HTTPError
        return httpx.Response(200, content=json.dumps(
            {"id": "zq156n-2", "pricing": {"cardmarket": {"avg30": 2.5}}}).encode())

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: echt(transport=httpx.MockTransport(handler), **kw))

    asyncio.run(pricing.refresh_prices_for_cards(db, ids))

    db.expire_all()
    assert db.get(PokemonCard, ids[1]).wert_eur == Decimal("2.50")
    assert db.get(PokemonCard, ids[0]).wert_eur is None


def _katalog_netz(netz, karten, set_id="zq156n"):
    netz.routen["/sets"] = [{"id": set_id, "name": "ZQ156R Testset"}]
    netz.routen.pop("sets/" + set_id, None)
    netz.routen["sets/" + set_id] = {"id": set_id, "cards": karten, "serie": {"id": "zq"}}


def test_s4_nul_in_kartenfeldern_kippt_sync_catalog_und_den_preis_abgleich_nicht(db, netz):
    db.add(PokemonSet(code="ZQ156R", name="ZQ156R Testset", set_id="zq156n"))
    # bestehende Karte: alter Name bleibt, wenn der neue unbrauchbar ist
    db.add(TcgdexCatalog(card_id="zq156r-5", region="west", set_id="zq156n", set_code="ZQ156R",
                         local_id="5", name="Alter Name", name_en="Old Name"))
    db.add(TcgdexCatalog(card_id="zq156r-7", region="west", set_id="zq156n", set_code="ZQ156R",
                         local_id="7", local_id_num=7, name="Sieben"))
    db.commit()
    _katalog_netz(netz, [
        {"id": "zq156r-1", "name": "Gut", "localId": "1"},
        {"id": "zq156r-2", "name": "Kaputt\x00", "localId": "2"},
        {"id": "zq156r-3", "name": "Drei", "localId": "3\x00"},
        {"id": "zq156r-4", "name": "Vier", "localId": "4", "image": "https://assets.tcgdex.net/a\x00b"},
        {"id": "zq156r\x00-6", "name": "Sechs", "localId": "6"},
        {"id": "zq156r-5", "name": "Neu\x00", "localId": "5"},
        {"id": "zq156r-7", "name": "Sieben", "localId": "7\x00"},
        "kein Objekt", 7,
    ])
    netz.routen["3/groups"] = {"success": True, "results": [{"groupId": 15961, "name": "ZQ156R: Testset"}]}
    netz.routen["3/15961/products"] = {"success": True, "results": [
        {"productId": 15960001, "name": "Gut", "extendedData": [{"name": "Number", "value": "001/100"}]}]}
    netz.routen["3/15961/prices"] = {"success": True, "results": [
        {"productId": 15960001, "subTypeName": "Normal", "marketPrice": 2.5}]}

    ergebnis = asyncio.run(catalog_svc.sync_catalog(db))

    db.expire_all()
    assert ergebnis["created"] >= 1
    assert db.get(TcgdexCatalog, "zq156r-1").name == "Gut"
    assert db.get(TcgdexCatalog, "zq156r-1").price_usd == Decimal("2.5")     # fill_region lief danach
    zwei = db.get(TcgdexCatalog, "zq156r-2")
    assert zwei is None or zwei.name is None                                  # nie NUL gespeichert
    drei = db.get(TcgdexCatalog, "zq156r-3")
    assert drei is None or drei.local_id is None
    assert db.query(TcgdexCatalog).filter(TcgdexCatalog.card_id.like("zq156r%6")).count() == 0
    fuenf = db.get(TcgdexCatalog, "zq156r-5")
    assert (fuenf.name, fuenf.name_en) == ("Alter Name", "Old Name")         # kaputt ≠ fehlt: alter Wert bleibt
    sieben = db.get(TcgdexCatalog, "zq156r-7")
    assert (sieben.local_id, sieben.local_id_num) == ("7", 7)


def test_s4_nul_in_der_region_kippt_den_katalog_der_region_nicht(db, netz):
    netz.routen["/sets"] = [{"id": "ZQ156RJ", "name": "ZQ156R JP"}]
    netz.routen["sets/ZQ156RJ"] = {"id": "ZQ156RJ", "serie": {"id": "zq"}, "cards": [
        {"id": "zq156rj-1", "name": "Gut", "localId": "1"},
        {"id": "zq156rj-2", "name": "Kaputt\x00", "localId": "2\x00"},
        {"id": "zq156rj\x00-3", "name": "Id kaputt", "localId": "3"}]}
    existing: dict = {}

    created, _ = asyncio.run(catalog_svc._index_region_cards(db, "ja", existing))
    db.commit()

    db.expire_all()
    assert db.get(TcgdexCatalog, "zq156rj-1").name == "Gut"
    assert created >= 1
    assert db.query(TcgdexCatalog).filter(TcgdexCatalog.card_id.like("zq156rj%3")).count() == 0


def _sets_sichern(db):
    spalten = [c.key for c in PokemonSet.__table__.columns]
    return [{k: getattr(r, k) for k in spalten} for r in db.query(PokemonSet)]


def _sets_zurueck(db, vorher):
    db.rollback()
    codes = {z["code"] for z in vorher}
    db.query(PokemonSet).filter(~PokemonSet.code.in_(codes)).delete(synchronize_session=False)
    for z in vorher:
        db.merge(PokemonSet(**z))
    db.commit()


def test_s5_set_id_mit_nul_gelangt_nicht_in_eine_bestehende_zeile(db, netz):
    db.add(PokemonSet(code="ZQ156RE", name="ZQ156R Bestehend"))     # ohne set_id
    db.commit()
    netz.routen["/sets"] = [{"id": "ZQ156R\x00E", "name": "Kaputte Kennung"}, {"id": "ZQ156RG", "name": "ZQ156R Gut"}]
    netz.routen["sets/ZQ156R\x00E"] = {"abbreviation": {"official": "zq156re"}}
    # (Pfad mit NUL wird gar nicht abgerufen — die Route steht nur zur Vollständigkeit)
    netz.routen["sets/ZQ156RG"] = {"abbreviation": {"official": "zq156rgg"}}
    vorher = _sets_sichern(db)
    db.rollback()
    try:
        asyncio.run(set_sync.sync_sets())

        db.expire_all()
        assert db.get(PokemonSet, "ZQ156RE").set_id is None            # nicht die NUL-Kennung
        gut = db.query(PokemonSet).filter(PokemonSet.set_id == "ZQ156RG").one()
        assert gut.code == "ZQ156RGG"
    finally:
        _sets_zurueck(db, vorher)


def test_set_sync_schreibfehler_eines_sets_kostet_nur_dieses_set(db, netz):
    """Echter Schreibfehler (Trigger) bei einem NEUEN und einem BESTEHENDEN Set."""
    db.add(PokemonSet(code="ZQ156RBAD", name="Bestehend kaputt"))
    db.add(PokemonSet(code="ZQ156RALT", name="ZQ156R Alt"))
    db.commit()
    _trigger(db, "pokemon_sets", "name", "ZQ156R Kaputt")
    netz.routen["/sets"] = [{"id": "ZQ156RN1", "name": "ZQ156R Kaputt"}, {"id": "ZQ156RN2", "name": "ZQ156R Gut"}]
    netz.routen["sets/ZQ156RN1"] = {}
    netz.routen["sets/ZQ156RN2"] = {}
    vorher = _sets_sichern(db)
    db.rollback()
    try:
        asyncio.run(set_sync.sync_sets())

        db.expire_all()
        assert db.query(PokemonSet).filter(PokemonSet.set_id == "ZQ156RN2").count() == 1
        assert db.query(PokemonSet).filter(PokemonSet.set_id == "ZQ156RN1").count() == 0
    finally:
        _sets_zurueck(db, vorher)


def test_region_sets_schreibfehler_eines_sets_kostet_nur_dieses_set(db, netz):
    _trigger(db, "pokemon_sets", "code", "ZQ156RJBAD")
    netz.routen["/sets"] = [{"id": "ZQ156RJBAD", "name": "ZQ156R Kaputt"}, {"id": "ZQ156RJOK", "name": "ZQ156R Gut"}]
    netz.routen["sets/ZQ156RJBAD"] = {"serie": {"id": "zq"}}
    netz.routen["sets/ZQ156RJOK"] = {"serie": {"id": "zq"}}

    created = asyncio.run(set_sync._sync_region_sets(db, "ja", {}, set()))
    db.commit()

    assert created == 1
    assert db.get(PokemonSet, "ZQ156RJOK") is not None
    assert db.get(PokemonSet, "ZQ156RJBAD") is None


def _usd_netz(netz, produkte, preise):
    netz.routen["3/groups"] = {"success": True, "results": [{"groupId": 15961, "name": "ZQ156R: Testset"}]}
    netz.routen["3/15961/products"] = {"success": True, "results": produkte}
    netz.routen["3/15961/prices"] = {"success": True, "results": preise}


def _karte(nr, pid):
    return {"productId": pid, "name": f"Karte {nr}", "extendedData": [{"name": "Number", "value": f"{nr}/100"}]}


def test_preis_abgleich_schreibfehler_einer_karte_und_eines_sealed_kostet_nur_diese(db, netz):
    for i, nr in enumerate(("1", "2")):
        db.add(TcgdexCatalog(card_id=f"test156r-{'bad' if i == 0 else 'ok'}", region="west", set_id="zq156n",
                             set_code="ZQ156R", local_id=nr))
    db.commit()
    _trigger(db, "tcgdex_catalog", "card_id", "test156r-bad")
    _usd_netz(netz,
              [_karte("001", 15960001), _karte("002", 15960002),
               {"productId": 15960031, "name": "ZQ156R Box"}],
              [{"productId": 15960001, "subTypeName": "Normal", "marketPrice": 1.5},
               {"productId": 15960002, "subTypeName": "Normal", "marketPrice": 2.5},
               {"productId": 15960031, "subTypeName": "Normal", "marketPrice": 9.0}])

    ergebnis = asyncio.run(catalog_svc.fill_region_from_tcgplayer(db, "west"))

    db.expire_all()
    assert db.get(TcgdexCatalog, "test156r-ok").price_usd == Decimal("2.5")
    assert db.get(TcgdexCatalog, "test156r-bad").price_usd is None
    assert db.get(SealedCatalog, 15960031).price_usd == Decimal("9")
    assert ergebnis["prices"] == 1


def test_preis_abgleich_schreibfehler_eines_sealed_kostet_nur_dieses_produkt(db, netz):
    db.add(TcgdexCatalog(card_id="test156r-ok", region="west", set_id="zq156n", set_code="ZQ156R", local_id="1"))
    db.commit()
    _trigger(db, "sealed_catalog", "product_id", "15960099")
    _usd_netz(netz,
              [_karte("001", 15960001), {"productId": 15960099, "name": "ZQ156R Kaputt"},
               {"productId": 15960032, "name": "ZQ156R Gut"}],
              [{"productId": 15960001, "subTypeName": "Normal", "marketPrice": 1.5},
               {"productId": 15960032, "subTypeName": "Normal", "marketPrice": 8.0}])

    asyncio.run(catalog_svc.fill_region_from_tcgplayer(db, "west"))

    db.expire_all()
    assert db.get(TcgdexCatalog, "test156r-ok").price_usd == Decimal("1.5")
    assert db.get(SealedCatalog, 15960099) is None
    assert db.get(SealedCatalog, 15960032).price_usd == Decimal("8")


def test_anreicherung_und_repass_schreibfehler_einer_zeile_kostet_nur_diese_zeile(db, netz):
    for cid in ("test156r-bad", "test156r-ok"):
        db.add(TcgdexCatalog(card_id=cid, region="west", local_id="1"))
    db.commit()
    _trigger(db, "tcgdex_catalog", "rarity", "Rare")        # nur die Karte mit Seltenheit „Rare" scheitert
    netz.routen["cards/test156r-bad"] = {"id": "test156r-bad", "rarity": "Rare"}
    netz.routen["cards/test156r-ok"] = {"id": "test156r-ok", "rarity": "Common",
                                        "pricing": {"cardmarket": {"avg": 2.5}}}

    ergebnis = asyncio.run(catalog_svc.enrich_catalog(db, limit=100000))

    db.expire_all()
    assert db.get(TcgdexCatalog, "test156r-ok").enriched is True
    assert db.get(TcgdexCatalog, "test156r-ok").price_eur == Decimal("2.50")
    assert db.get(TcgdexCatalog, "test156r-bad").enriched is False        # kommt im nächsten Lauf wieder dran
    assert ergebnis["failed"] >= 1


def test_repass_schreibfehler_einer_zeile_kostet_nur_diese_zeile(db, netz):
    for cid in ("test156r-bad", "test156r-ok"):
        db.add(TcgdexCatalog(card_id=cid, region="west", local_id="1", enriched=True))
    db.commit()
    _trigger(db, "tcgdex_catalog", "price_eur", "7.77")
    netz.routen["cards/test156r-bad"] = {"id": "test156r-bad", "pricing": {"cardmarket": {"avg": 7.77}}}
    netz.routen["cards/test156r-ok"] = {"id": "test156r-ok", "pricing": {"cardmarket": {"avg": 2.5}}}

    asyncio.run(catalog_svc.refresh_catalog_eur(db, limit=100000))

    db.expire_all()
    assert db.get(TcgdexCatalog, "test156r-ok").price_eur == Decimal("2.50")
    assert db.get(TcgdexCatalog, "test156r-ok").price_eur_checked is not None
    assert db.get(TcgdexCatalog, "test156r-bad").price_eur is None


# ══ R2: nie 0 / unter einem Cent ═════════════════════════════════════════════


@pytest.mark.parametrize("wert", [0, 0.004, -0.0, 5e-324, 0.0], ids=["null", "unter_cent", "minus_null", "denormal", "null_float"])
def test_r2_cardmarket_nullpreis_ueberschreibt_den_alten_wert_nicht(db, netz, wert):
    c1 = PokemonCard(kartenname="ZQ156R Alt", besessen=True, set_id="zq156n", karten_nr="1", sprache="EN",
                     wert_eur=Decimal("7.00"))
    c2 = PokemonCard(kartenname="ZQ156R Alt2", besessen=True, set_id="zq156n", karten_nr="2", sprache="EN",
                     wert_eur=Decimal("7.00"))
    db.add_all([c1, c2])
    db.flush()
    i1, i2 = c1.id, c2.id
    db.commit()
    netz.routen["sets/zq156n/1"] = {"id": "x1", "pricing": {"cardmarket": {"avg30": wert, "avg7": 2.0}}}
    netz.routen["sets/zq156n/2"] = {"id": "x2", "pricing": {"cardmarket": {"avg30": wert}}}   # kein gültiger Wert

    asyncio.run(pricing.refresh_prices_for_cards(db, [i1, i2]))

    db.expire_all()
    assert db.get(PokemonCard, i1).wert_eur == Decimal("2.00")     # nächster gültiger Wert der Kette
    assert db.get(PokemonCard, i2).wert_eur == Decimal("7.00")     # keiner gültig: alter Wert bleibt
    assert db.query(PreisHistorie).filter(PreisHistorie.karte_id == i2).count() == 0
    assert db.query(PreisHistorie).filter(PreisHistorie.karte_id == i1, PreisHistorie.wert_eur == 0).count() == 0


@pytest.mark.parametrize("wert", [0, 0.004, -0.0, 5e-324])
def test_r2_nullpreis_im_katalog_ist_kein_preis_nie_eine_null(db, netz, wert):
    db.add(TcgdexCatalog(card_id="test156r-a", region="west", set_id="zq156n", set_code="ZQ156R", local_id="1",
                         price_usd=Decimal("5")))
    db.add(TcgdexCatalog(card_id="test156r-b", region="west", set_id="zq156n", set_code="ZQ156R", local_id="2"))
    db.commit()
    _usd_netz(netz, [_karte("001", 15960001), _karte("002", 15960002), {"productId": 15960031, "name": "ZQ156R Box"}],
              [{"productId": 15960001, "subTypeName": "Normal", "marketPrice": wert},
               {"productId": 15960002, "subTypeName": "Normal", "marketPrice": 2.5},
               {"productId": 15960031, "subTypeName": "Normal", "marketPrice": wert}])

    asyncio.run(catalog_svc.fill_region_from_tcgplayer(db, "west"))

    db.expire_all()
    a = db.get(TcgdexCatalog, "test156r-a")
    assert a.price_usd is None                                  # „kein Preis" (found-or-NULL), nie 0.00
    assert db.get(TcgdexCatalog, "test156r-b").price_usd == Decimal("2.5")
    assert db.get(SealedCatalog, 15960031).price_usd is None


def test_r2_catalog_prices_nullpreis_ist_fehlend_und_darf_ausweichen():
    pr = Pricing.model_validate({"cardmarket": {"avg": 0, "avg-holo": 3.0, "low": 0.004, "trend": 1.5},
                                 "tcgplayer": {"normal": {"marketPrice": 0}, "holofoil": {"marketPrice": 4.0}}})
    out = catalog_svc.catalog_prices(pr)
    assert (out["eur"], out["eur_low"], out["eur_trend"]) == (3.0, None, 1.5)
    assert out["usd"] == 4.0                                    # Normal „fehlt" → erste Variante mit Preis


def test_r2_untergrenze_in_der_routine():
    assert preis_aus_fremddaten(0) is None and preis_aus_fremddaten(0.004) is None
    assert preis_aus_fremddaten(0.005) == 0.01 and preis_aus_fremddaten(0.01) == 0.01
    assert ist_nullpreis(0) and ist_nullpreis(-0.0) and ist_nullpreis(0.004) and ist_nullpreis(5e-324)
    assert not ist_nullpreis(0.005) and not ist_nullpreis(True) and not ist_nullpreis("0") and not ist_nullpreis(NAN)
    assert not ist_nullpreis(-1)


# ══ R3: plausibler Zeitstempel ═══════════════════════════════════════════════


@pytest.mark.parametrize("wert", [
    "9999-12-31T00:00:00.000Z", "2999-01-01T00:00:00Z", "kaputt", "1999-12-31T00:00:00Z", "", "   ",
    "2026-13-45T00:00:00Z", {"x": 1}, 20261201, None, "2" * 65,
])
def test_r3_unplausibler_zeitstempel_zaehlt_nicht(wert):
    assert zeitstempel_aus_fremddaten(wert) is None


def test_r3_plausible_zeitstempel_bleiben():
    for ok in ("2026-12-01T10:00:00.000Z", "2026-12-01", "2026-12-01T10:00:00+01:00", " 2026-12-01 ".strip()):
        assert zeitstempel_aus_fremddaten(ok) == ok
    assert zeitstempel_aus_fremddaten(_jetzt(0)) is not None
    assert zeitstempel_aus_fremddaten(_jetzt(0.5)) is not None          # Toleranz: höchstens ein Tag
    assert zeitstempel_aus_fremddaten(_jetzt(2)) is None
    assert zeitstempel_aus_fremddaten(" 2026-12-01 ") == "2026-12-01"   # getrimmt (R5)


@pytest.mark.parametrize("stand", ["9999-12-31T00:00:00.000Z", "2999-01-01T00:00:00Z", "kaputt"])
def test_r3_unplausibler_stand_aus_tcgdex_macht_den_preis_nicht_ewig_frisch(db, netz, stand):
    for i in (1, 2):
        db.add(TcgdexCatalog(card_id=f"test156r-{i}", region="west", local_id=str(i)))
    db.commit()
    netz.routen["cards/test156r-1"] = {"id": "test156r-1", "pricing": {"tcgplayer": {
        "updated": stand, "normal": {"marketPrice": 10.0}}}}
    netz.routen["cards/test156r-2"] = {"id": "test156r-2", "pricing": {"tcgplayer": {
        "updated": _jetzt(-1), "normal": {"marketPrice": 3.5}}}}

    asyncio.run(catalog_svc.enrich_catalog(db, limit=100000))

    db.expire_all()
    s1, s2 = db.get(TcgdexCatalog, "test156r-1"), db.get(TcgdexCatalog, "test156r-2")
    assert s1.enriched is True and s2.enriched is True
    assert s1.price_usd is None and s1.price_usd_updated is None        # R4: der ganze $-Stand bleibt leer
    assert s2.price_usd == Decimal("3.5") and s2.price_usd_updated is not None   # Kontrolle


def test_r3_zukunfts_stempel_aus_altdaten_ist_nicht_frisch(db, monkeypatch):
    assert pricing._usd_stand_frisch("2999-01-01T00:00:00+00:00") is False
    assert pricing._usd_stand_frisch(_jetzt(-1)) is True                 # Kontrolle
    assert pricing._usd_stand_frisch(_jetzt(-40)) is False               # alt wie bisher
    # …und durch die echte Funktion: Karte mit Altdaten-Zukunftsstempel bekommt keinen $-Wert
    async def kurs():
        return Decimal("0.90")
    monkeypatch.setattr(pricing.fx, "usd_eur_rate", kurs)
    monkeypatch.setattr(pricing, "_cardmarket_oauth_fallback", lambda d, c: None)
    db.add(TcgdexCatalog(card_id="test156r-z", region="west", price_usd=Decimal("10"),
                         price_usd_updated="2999-01-01T00:00:00+00:00"))
    db.add(TcgdexCatalog(card_id="test156r-g", region="west", price_usd=Decimal("10"), price_usd_updated=_jetzt(-1)))
    ids = []
    for cid in ("test156r-z", "test156r-g"):
        c = PokemonCard(kartenname=f"ZQ156R {cid}", besessen=True, tcgdex_card_id=cid)
        db.add(c)
        db.flush()
        ids.append(c.id)
    db.commit()

    asyncio.run(pricing.refresh_prices_for_cards(db, ids))

    db.expire_all()
    assert db.get(PokemonCard, ids[0]).wert_eur is None
    assert db.get(PokemonCard, ids[1]).wert_eur == Decimal("9.00")


# ══ R4: Stempel nur für Geschriebenes; Ausweichen nur bei FEHLEN ═════════════


def test_r4_p4_anreicherung_schreibt_keinen_basispreis_unter_frischem_stempel_neben_alten_varianten(db, netz):
    alt = _jetzt(-90)
    db.add(TcgdexCatalog(card_id="test156r-h", region="west", local_id="1", price_usd=Decimal("5"),
                         price_usd_holo=Decimal("80"), price_usd_updated=alt))
    db.add(TcgdexCatalog(card_id="test156r-n", region="west", local_id="2"))
    db.commit()
    for cid in ("test156r-h", "test156r-n"):
        netz.routen[f"cards/{cid}"] = {"id": cid, "pricing": {"tcgplayer": {
            "updated": _jetzt(-1), "normal": {"marketPrice": 10.0}}}}

    asyncio.run(catalog_svc.enrich_catalog(db, limit=100000))

    db.expire_all()
    h, n = db.get(TcgdexCatalog, "test156r-h"), db.get(TcgdexCatalog, "test156r-n")
    assert (h.price_usd, h.price_usd_holo, h.price_usd_updated) == (Decimal("5"), Decimal("80"), alt)
    assert h.enriched is True
    assert n.price_usd == Decimal("10") and n.price_usd_updated is not None    # Kontrolle: saubere Zeile wie bisher
    assert pricing._usd_stand_frisch(h.price_usd_updated) is False             # der Holo-Preis wird nicht frisch


def test_r4_s3_kaputter_normalpreis_weicht_nicht_auf_holofoil_aus(db, netz):
    for cid in ("test156r-1", "test156r-2", "test156r-3"):
        db.add(TcgdexCatalog(card_id=cid, region="west", local_id="1"))
    db.commit()
    stand = _jetzt(-1)
    netz.routen["cards/test156r-1"] = {"id": "test156r-1", "pricing": {
        "tcgplayer": {"updated": stand, "normal": {"marketPrice": 1e9}, "holofoil": {"marketPrice": 50.0}},
        "cardmarket": {"avg": 1e9, "avg-holo": 5.0}}}
    # Kontrolle: Normal FEHLT (nur Holofoil) → wie bisher auf die Variante ausweichen
    netz.routen["cards/test156r-2"] = {"id": "test156r-2", "pricing": {
        "tcgplayer": {"updated": stand, "holofoil": {"marketPrice": 4.0}},
        "cardmarket": {"avg-holo": 3.0}}}
    netz.routen["cards/test156r-3"] = {"id": "test156r-3", "pricing": {
        "tcgplayer": {"updated": stand, "normal": {"marketPrice": 2.5}}, "cardmarket": {"avg": 1.5, "avg-holo": 9.0}}}

    asyncio.run(catalog_svc.enrich_catalog(db, limit=100000))

    db.expire_all()
    k, f, s = (db.get(TcgdexCatalog, f"test156r-{i}") for i in (1, 2, 3))
    assert (k.price_usd, k.price_usd_updated, k.price_eur) == (None, None, None)   # kaputt → Stand bleibt leer
    assert (f.price_usd, f.price_eur) == (Decimal("4"), Decimal("3.00"))            # fehlt → ausweichen
    assert (s.price_usd, s.price_eur) == (Decimal("2.5"), Decimal("1.50"))          # sauber: wie vor dem Slice


def test_r4_ganzer_stand_tcgcsv_schreibt_alle_spalten_im_selben_zug_wie_der_stempel(db, netz):
    """Fehlt der Basispreis in der Quelle, aber Varianten sind da: auch `price_usd` ist
    found-or-NULL, damit der frische Stempel keinen alten Basispreis deckt."""
    db.add(TcgdexCatalog(card_id="test156r-a", region="west", set_id="zq156n", set_code="ZQ156R", local_id="1",
                         price_usd=Decimal("5"), price_usd_updated=_jetzt(-20)))
    db.commit()
    _usd_netz(netz, [_karte("001", 15960001),
                     dict(_karte("001", 15960011), name="Karte 001 (Poke Ball Pattern)")],
              [{"productId": 15960011, "subTypeName": "Normal", "marketPrice": 6.0}])

    asyncio.run(catalog_svc.fill_region_from_tcgplayer(db, "west"))

    db.expire_all()
    a = db.get(TcgdexCatalog, "test156r-a")
    assert a.price_usd is None and a.price_usd_pokeball == Decimal("6")
    assert pricing._usd_stand_frisch(a.price_usd_updated) is True


# ══ R5 / R6: Text und Trennschärfe ═══════════════════════════════════════════


def test_r5_trimmen_vor_der_steuerzeichen_pruefung():
    assert text_aus_fremddaten("SSP\n") == "SSP"
    assert text_aus_fremddaten("\t SSP \r\n") == "SSP"
    assert text_aus_fremddaten("S\nSP") is None
    assert text_aus_fremddaten("S\x00SP") is None
    assert set_sync._kuerzel_official({"abbreviation": {"official": "ssp\n"}}) == "SSP"
    assert set_sync._kuerzel_official({"abbreviation": {"official": "S\nSP"}}) == ""


def test_r6_trennschaerfe_ersatzzeichen_laenge_kuerzel_zeitstempel():
    assert text_aus_fremddaten("a\ud800b") is None                       # einzelnes Ersatzzeichen (Cs)
    assert text_aus_fremddaten("é Ж 日本語 ü") == "é Ж 日本語 ü"          # Kontrolle: nichts Echtes geht verloren
    assert text_aus_fremddaten("x" * 500) == "x" * 500 and text_aus_fremddaten("x" * 501) is None
    assert set_sync._kuerzel_official({"abbreviation": {"official": "x" * 40}}) == "X" * 40
    assert set_sync._kuerzel_official({"abbreviation": {"official": "x" * 41}}) == ""
    assert zeitstempel_aus_fremddaten("2026-12-01" + " " * 60) == "2026-12-01"   # Rand-Leerraum zählt nicht zur Länge
    assert zeitstempel_aus_fremddaten("2026-12-01T10:00:00" + "0" * 60) is None  # echt zu lang


def test_s4_schreibfehler_einer_karte_kippt_sync_catalog_nicht(db, netz):
    """Echter Schreibfehler (Trigger) an EINER Karte, die keine Vorprüfung kennt."""
    db.add(PokemonSet(code="ZQ156R", name="ZQ156R Testset", set_id="zq156n"))
    db.commit()
    _trigger(db, "tcgdex_catalog", "card_id", "zq156r-bad")
    _katalog_netz(netz, [{"id": "zq156r-bad", "name": "Kaputt", "localId": "1"},
                         {"id": "zq156r-ok", "name": "Gut", "localId": "2"}])

    ergebnis = asyncio.run(catalog_svc.sync_catalog(db))

    db.expire_all()
    assert db.get(TcgdexCatalog, "zq156r-ok").name == "Gut"
    assert db.get(TcgdexCatalog, "zq156r-bad") is None
    assert ergebnis["created"] == 1


def test_s4_schreibfehler_einer_karte_kippt_den_region_katalog_nicht(db, netz):
    _trigger(db, "tcgdex_catalog", "card_id", "zq156rj-bad")
    netz.routen["/sets"] = [{"id": "ZQ156RJ", "name": "ZQ156R JP"}]
    netz.routen["sets/ZQ156RJ"] = {"id": "ZQ156RJ", "serie": {"id": "zq"}, "cards": [
        {"id": "zq156rj-bad", "name": "Kaputt", "localId": "1"},
        {"id": "zq156rj-ok", "name": "Gut", "localId": "2"}]}

    created, _ = asyncio.run(catalog_svc._index_region_cards(db, "ja", {}))
    db.commit()

    db.expire_all()
    assert (created, db.get(TcgdexCatalog, "zq156rj-ok").name) == (1, "Gut")
    assert db.get(TcgdexCatalog, "zq156rj-bad") is None


def test_abruf_eines_sets_der_scheitert_kippt_set_sync_und_kataloge_nicht(db, netz):
    """`gather` über alle Set-Details: ein Fehler beim Abruf EINES Sets riss alle mit."""
    db.add(PokemonSet(code="ZQ156R", name="ZQ156R Testset", set_id="zq156n"))
    db.commit()
    netz.routen["/sets"] = [{"id": "zq156x", "name": "ZQ156R Kaputt"}, {"id": "zq156n", "name": "ZQ156R Gut"}]
    netz.routen["sets/zq156x"] = RuntimeError("Transportfehler (Test)")
    netz.routen["sets/zq156n"] = {"id": "zq156n", "serie": {"id": "zq"}, "abbreviation": {"official": "zq156rn"},
                                  "cards": [{"id": "zq156r-1", "name": "Gut", "localId": "1"}]}
    vorher = _sets_sichern(db)
    db.rollback()
    try:
        asyncio.run(set_sync.sync_sets())
        db.expire_all()
        assert db.query(PokemonSet).filter(PokemonSet.set_id == "zq156n").count() == 1    # Nachbar angelegt/aufgelöst
    finally:
        _sets_zurueck(db, vorher)

    asyncio.run(catalog_svc.sync_catalog(db))                      # West
    db.expire_all()
    assert db.get(TcgdexCatalog, "zq156r-1").name == "Gut"

    netz.routen["sets/ZQ156RJ"] = RuntimeError("Transportfehler (Test)")
    netz.routen["sets/zq156n"] = {"id": "zq156n", "serie": {"id": "zq"},
                                  "cards": [{"id": "zq156rj-1", "name": "Region Gut", "localId": "1"}]}
    netz.routen["/sets"] = [{"id": "ZQ156RJ", "name": "Kaputt"}, {"id": "zq156n", "name": "Gut"}]
    created, _ = asyncio.run(catalog_svc._index_region_cards(db, "ja", {}))     # Region
    db.commit()
    assert created == 1 and db.get(TcgdexCatalog, "zq156rj-1").name == "Region Gut"


def test_p1_get_card_by_set_gibt_none_und_die_fallback_sprache_springt_ein(db, netz):
    netz.routen["en/sets/zq156n/1"] = {"id": "zq156n-1", "rarity": 5, "pricing": {"cardmarket": {"avg30": 9.0}}}
    netz.routen["de/sets/zq156n/1"] = {"id": "zq156n-1", "pricing": {"cardmarket": {"avg30": 3.5}}}

    assert asyncio.run(tcgdex.get_card_by_set("zq156n", "1", "en")) is None      # unbrauchbar ≠ Ausnahme
    karte = asyncio.run(tcgdex.fetch_card_by_set_multilang("zq156n", "1", "en"))
    assert karte is not None and karte.pricing.cardmarket.avg30 == 3.5            # de springt ein
