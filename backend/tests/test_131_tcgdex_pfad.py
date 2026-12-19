"""
#131: Kennungen gehen prozentkodiert in den TCGdex-Pfad.

Netzfrei: Der ECHTE httpx-Client aus tcgdex._client läuft, nur der Transport
ist eine MockTransport. Geprüft wird der TATSÄCHLICH gesendete Pfad
(request.url.raw_path) — nicht der String vor httpx; httpx darf "%2B" und
"%25" nicht zurückverwandeln. Gemessen gegen api.tcgdex.net (02.12.2026, Issue
#131): /sets/SM5+ → 404, /sets/SM5%2B → 200; /cards/exu-%3F → 404,
/cards/exu-%253F → 200. Kennungen sind erfunden bzw. aus dem Issue.
"""

from __future__ import annotations

import asyncio

import httpx
import pytest

from app.services import tcgdex


@pytest.fixture()
def gesendet(monkeypatch):
    """Ersetzt den Transport; liefert die Liste der rohen Pfade (Bytes → str)."""
    pfade: list[str] = []
    echt = httpx.AsyncClient

    def handler(request: httpx.Request) -> httpx.Response:
        pfade.append(request.url.raw_path.decode("ascii"))
        return httpx.Response(404)

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: echt(transport=httpx.MockTransport(handler), **kw))
    return pfade


def test_set_mit_plus_geht_als_2b(gesendet):
    asyncio.run(tcgdex.get_set("SM5+", "ja"))
    assert gesendet == ["/v2/ja/sets/SM5%2B"]


def test_karte_mit_prozent_geht_als_25(gesendet):
    asyncio.run(tcgdex.get_card("exu-%3F", "en"))
    assert gesendet == ["/v2/en/cards/exu-%253F"]


def test_gewoehnliche_kennung_bleibt_byte_gleich(gesendet):
    asyncio.run(tcgdex.get_card("swsh3-136", "en"))
    asyncio.run(tcgdex.get_set("sv04.5", "de"))
    asyncio.run(tcgdex.get_card_by_set("sv04.5", "7", "en"))
    assert gesendet == ["/v2/en/cards/swsh3-136", "/v2/de/sets/sv04.5", "/v2/en/sets/sv04.5/7"]


def test_karte_ueber_set_mit_plus_und_gewoehnlicher_local_id(gesendet):
    asyncio.run(tcgdex.get_card_by_set("SM5+", "12", "ja"))
    assert gesendet == ["/v2/ja/sets/SM5%2B/12"]


def test_karte_ueber_set_beide_segmente_kodiert(gesendet):
    asyncio.run(tcgdex.get_card_by_set("SM5+", "TG01+", "ja"))
    assert gesendet == ["/v2/ja/sets/SM5%2B/TG01%2B"]


def test_schraegstrich_bleibt_im_segment(gesendet):
    # Ein "/" in einer Kennung darf keinen zweiten Pfadabschnitt öffnen.
    asyncio.run(tcgdex.get_card("a/b", "en"))
    assert gesendet == ["/v2/en/cards/a%2Fb"]


def test_mehrsprachig_nutzt_dieselbe_kodierung(gesendet):
    asyncio.run(tcgdex.fetch_card_by_set_multilang("SM5+", "1", "ja"))
    assert gesendet
    assert all(p.startswith("/v2/") and "/sets/SM5%2B/1" in p for p in gesendet)


def test_kennung_mit_leerzeichen_geht_als_20(gesendet):
    # quote_plus würde "+" daraus machen — TCGdex läse das als Pluszeichen.
    asyncio.run(tcgdex.get_card("a b", "en"))
    asyncio.run(tcgdex.get_set("a b", "en"))
    assert gesendet == ["/v2/en/cards/a%20b", "/v2/en/sets/a%20b"]


UNBRAUCHBAR = [".", "..", "", 123, None]
UNBRAUCHBAR_IDS = ["punkt", "zwei-punkte", "leer", "int", "none"]


@pytest.mark.parametrize("kennung", UNBRAUCHBAR, ids=UNBRAUCHBAR_IDS)
def test_unbrauchbare_kennung_sendet_nichts_get_card(gesendet, kennung):
    assert asyncio.run(tcgdex.get_card(kennung, "en")) is None
    assert gesendet == []


@pytest.mark.parametrize("kennung", UNBRAUCHBAR, ids=UNBRAUCHBAR_IDS)
def test_unbrauchbare_kennung_sendet_nichts_get_set(gesendet, kennung):
    assert asyncio.run(tcgdex.get_set(kennung, "en")) is None
    assert gesendet == []


@pytest.mark.parametrize("kennung", UNBRAUCHBAR, ids=UNBRAUCHBAR_IDS)
def test_unbrauchbare_kennung_sendet_nichts_get_card_by_set(gesendet, kennung):
    # je Segment einzeln: kaputtes Set mit guter localId und umgekehrt
    assert asyncio.run(tcgdex.get_card_by_set(kennung, "7", "de")) is None
    assert asyncio.run(tcgdex.get_card_by_set("sv01", kennung, "de")) is None
    assert gesendet == []


def test_multilang_mit_punkt_als_local_id_sendet_nichts(gesendet):
    # Scan-Nummer "./091" → local_id "." (resolver.py:272)
    assert asyncio.run(tcgdex.fetch_card_by_set_multilang("sv01", ".", "de")) is None
    assert gesendet == []
