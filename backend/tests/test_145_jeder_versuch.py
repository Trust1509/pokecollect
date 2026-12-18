"""
#145 (Owner 06.12.2026): Jeder Versuch an Gemini zählt gegen das Tageslimit —
auch Wiederholungen nach 429/5xx/Netzfehler und Versuche, die endgültig
scheitern. Ist das Limit erreicht, geht kein (weiterer) Versuch hinaus.

Durch die echte Tür: POST /api/v1/scan mit dem ECHTEN `gemini.extract` und der
echten Retry-Schleife; nur das Netz ist ein httpx.MockTransport, der jeden
Versuch mitzählt, und das Warten zwischen den Versuchen ist auf 0 gesetzt
(nur test_wiederholungen_zaehlen_einzeln wartet 2 × 0,1 s, siehe dort).
Erfundene Testtage 2099-05-*, erfundener Key.
"""

import functools

import httpx
import pytest

import app.api.v1.scan as scan_api
from app.database import SessionLocal
from app.models.gemini_usage import GeminiUsage
from app.services.scan import gemini, rate_window, vlm
from app.services.scan.rate_window import gemini_rate

_OK = {"candidates": [{"content": {"parts": [{"text": "[]"}]}}],
       "usageMetadata": {"totalTokenCount": 11}}


def _zeile(tag):
    db = SessionLocal()
    try:
        row = db.get(GeminiUsage, tag)
        return None if row is None else (row.requests, row.tokens)
    finally:
        db.close()


def _tag_setzen(tag, stand):
    db = SessionLocal()
    try:
        row = db.get(GeminiUsage, tag)
        if row is not None:
            db.delete(row)
            db.flush()
        if stand is not None:
            db.add(GeminiUsage(day=tag, requests=stand[0], tokens=stand[1]))
        db.commit()
    finally:
        db.close()


@pytest.fixture()
def gemini_netz(client, monkeypatch):
    """Gemini als Lese-Stufe mit erfundenem Key; Antworten je Versuch aus einer Liste."""
    zustand = {"antworten": [], "gesendet": 0, "tag": None}

    def handler(request):
        if request.url.host != "generativelanguage.googleapis.com":
            return httpx.Response(404)
        zustand["gesendet"] += 1
        a = zustand["antworten"].pop(0)
        if isinstance(a, Exception):
            raise a
        return a

    echt = httpx.AsyncClient

    def client_fabrik(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return echt(*args, **kwargs)

    monkeypatch.setattr(gemini.httpx, "AsyncClient", client_fabrik)
    monkeypatch.setattr(gemini, "_post_mit_retry",
                        functools.partial(vlm.post_with_retry, backoffs=(0.0, 0.0, 0.0)))
    monkeypatch.setattr(scan_api, "_reader_config",
                        lambda db: ("gemini", "erfundener-key", "gemini-2.5-flash", None))

    def einrichten(tag, stand, limit, antworten):
        zustand["tag"] = tag
        zustand["antworten"] = list(antworten)
        monkeypatch.setattr(scan_api, "_today_utc", lambda: tag)
        monkeypatch.setattr(scan_api, "gemini_tageslimit", lambda db: limit)
        _tag_setzen(tag, stand)

    yield einrichten, zustand
    if zustand["tag"]:
        _tag_setzen(zustand["tag"], None)


def _scan(client, png_bytes):
    r = client.post("/api/v1/scan", files={"file": ("scan.png", png_bytes, "image/png")})
    assert r.status_code == 200, r.text
    return r.json()


def _uhr_steht(mp):
    """Leert das 60-s-Fenster, hält die Uhr (rate_window._jetzt) an und legt nach
    dem Test den vorherigen Inhalt von gemini_rate zurück."""
    with gemini_rate._lock:
        vorher = list(gemini_rate._events)
        gemini_rate._events.clear()
    t0 = rate_window._jetzt()
    mp.setattr(rate_window, "_jetzt", lambda: t0)
    try:
        yield t0
    finally:
        with gemini_rate._lock:
            gemini_rate._events.clear()
            gemini_rate._events.extend(vorher)


@pytest.fixture()
def rate_uhr_steht(monkeypatch):
    """Die Uhr des 60-s-Fensters steht still: Während des Scans fällt kein Eintrag
    aus dem Fenster (#155). Liefert den festen Zeitpunkt. Das Fenster wird vorher
    geleert: Das Aufräumen setzt zeitlich geordnete Einträge voraus, ein
    nachträglich eingefügter alter Eintrag hinter neueren bliebe sonst
    unbemerkt stehen. Nach dem Test steht der alte Inhalt wieder da."""
    yield from _uhr_steht(monkeypatch)


def test_uhr_steht_legt_das_fenster_zurueck():
    with gemini_rate._lock:
        vorher = list(gemini_rate._events)
    gemini_rate.record(requests=2, tokens=5, now=rate_window._jetzt() - 1.0)  # erfunden
    mit_eintrag = list(gemini_rate._events)
    assert mit_eintrag != vorher
    try:
        with pytest.MonkeyPatch.context() as mp:
            gen = _uhr_steht(mp)
            next(gen)
            assert list(gemini_rate._events) == [], "Fenster im Test leer"
            gen.close()
        assert list(gemini_rate._events) == mit_eintrag, "Vorzustand nicht zurückgelegt"
    finally:
        with gemini_rate._lock:
            gemini_rate._events.clear()
            gemini_rate._events.extend(vorher)


@pytest.mark.parametrize("alter", [None, 59.9], ids=["leeres-fenster", "eintrag-59_9s-alt"])
def test_wiederholungen_zaehlen_einzeln(client, gemini_netz, png_bytes, monkeypatch,
                                        rate_uhr_steht, alter):
    # #155: Ein 59,9 s alter Eintrag fiele bei laufender Uhr nach 0,1 s aus dem
    # Fenster — der Scan wartet hier 2 × 0,1 s zwischen den Versuchen, die
    # Differenz wäre dann 2 statt 3. Mit stehender Uhr ist sie in beiden
    # Ausgangszuständen genau (3, 11).
    einrichten, z = gemini_netz
    einrichten("2099-05-01", (3, 0), 0, [httpx.Response(429), httpx.Response(503), httpx.Response(200, json=_OK)])
    monkeypatch.setattr(gemini, "_post_mit_retry",
                        functools.partial(vlm.post_with_retry, backoffs=(0.1, 0.1, 0.1)))
    if alter is not None:
        gemini_rate.record(requests=1, tokens=0, now=rate_uhr_steht - alter)
    rpm_vorher, tpm_vorher = gemini_rate.snapshot()
    if alter is not None:
        assert rpm_vorher >= 1, "der alte Eintrag steht im Fenster"
    body = _scan(client, png_bytes)
    assert z["gesendet"] == 3
    assert body["engine"] == "gemini"
    assert _zeile("2099-05-01") == (6, 11), "drei Versuche, Tokens nur der gültigen Antwort"
    rpm, tpm = gemini_rate.snapshot()
    assert (rpm - rpm_vorher, tpm - tpm_vorher) == (3, 11)


@pytest.mark.parametrize("antworten, art", [
    ([httpx.Response(503)] * 4, "gemini_fehler"),
    ([httpx.Response(429)] * 4, "rate_limit"),
    ([httpx.ConnectError("weg")] * 4, "gemini_fehler"),
    ([httpx.Response(401)], "key_ungueltig"),
])
def test_endgueltig_gescheiterte_versuche_zaehlen(client, gemini_netz, png_bytes, antworten, art):
    einrichten, z = gemini_netz
    einrichten("2099-05-02", None, 0, antworten)
    body = _scan(client, png_bytes)
    assert z["gesendet"] == len(antworten)
    assert body["engine"] == "ocr"
    assert body["hinweis_art"] == art
    assert _zeile("2099-05-02") == (len(antworten), 0)


def test_limit_stoppt_die_wiederholungen(client, gemini_netz, png_bytes):
    # Limit 5, heute 3: zwei Versuche gehen hinaus (beide 429), der dritte nicht.
    einrichten, z = gemini_netz
    einrichten("2099-05-03", (3, 0), 5, [httpx.Response(429)] * 4)
    body = _scan(client, png_bytes)
    assert z["gesendet"] == 2
    assert body["engine"] == "ocr"
    assert body["hinweis_art"] == "tageslimit"
    assert body["limit_erreicht"] is True
    assert _zeile("2099-05-03") == (5, 0)


def test_erreichtes_limit_sendet_nichts(client, gemini_netz, png_bytes):
    einrichten, z = gemini_netz
    einrichten("2099-05-04", (5, 9), 5, [httpx.Response(200, json=_OK)])
    body = _scan(client, png_bytes)
    assert z["gesendet"] == 0
    assert body["hinweis_art"] == "tageslimit"
    assert body["limit_erreicht"] is True
    assert body["hinweis"]
    assert _zeile("2099-05-04") == (5, 9)


def test_letzter_freier_platz_wird_genutzt(client, gemini_netz, png_bytes):
    einrichten, z = gemini_netz
    einrichten("2099-05-05", (4, 0), 5, [httpx.Response(200, json=_OK)])
    body = _scan(client, png_bytes)
    assert z["gesendet"] == 1
    assert body["engine"] == "gemini"
    assert body["limit_erreicht"] is False
    assert _zeile("2099-05-05") == (5, 11)


# ── Nacharbeit 1 ─────────────────────────────────────────────────────────────


def test_nicht_zaehlbarer_versuch_geht_nicht_hinaus(client, gemini_netz, png_bytes, monkeypatch):
    # Fremdprüfer NA1 (BLOCKER): scheitert die Buchung, wird nicht gesendet; der
    # Scan läuft über die OCR mit eigenem Hinweis, ohne „Limit erreicht".
    from sqlalchemy import text

    einrichten, z = gemini_netz
    einrichten("2099-05-06", (1, 0), 0, [httpx.Response(200, json=_OK)])
    monkeypatch.setattr(scan_api, "_VERSUCH_SQL",
                        text("SELECT 1 / 0 WHERE :day <> '' OR :grenze > 0 OR :kappe > 0"))
    body = _scan(client, png_bytes)
    assert z["gesendet"] == 0
    assert body["engine"] == "ocr"
    assert body["hinweis_art"] == "zaehlung_fehler"
    assert body["hinweis"]
    assert body["limit_erreicht"] is False
    assert _zeile("2099-05-06") == (1, 0)


def test_limit_rohwert_ueber_bigint_zaehlt_trotzdem(client, gemini_netz, png_bytes):
    # Blindprüfer NA1: ein Rohwert über bigint (Restore) ließ jeden Versuch
    # ungezählt hinausgehen. Jetzt geklemmt: gezählt und gesendet.
    einrichten, z = gemini_netz
    einrichten("2099-05-07", (2, 0), 10**20, [httpx.Response(200, json=_OK)])
    body = _scan(client, png_bytes)
    assert z["gesendet"] == 1
    assert body["engine"] == "gemini"
    assert _zeile("2099-05-07") == (3, 11)


def test_tokens_gehen_auf_den_tag_der_versuche(client, gemini_netz, png_bytes, monkeypatch):
    # Blindprüfer NA1: „EIN Tag je Scan" war ungetestet. Der Tag springt nach dem
    # ersten Abruf (Mitternacht während des Scans); Versuche UND Tokens gehören
    # zum ersten Tag.
    einrichten, z = gemini_netz
    einrichten("2099-05-08", None, 0, [httpx.Response(503), httpx.Response(200, json=_OK)])
    _tag_setzen("2099-05-09", None)
    tage = iter(["2099-05-08"] + ["2099-05-09"] * 20)
    monkeypatch.setattr(scan_api, "_today_utc", lambda: next(tage))
    try:
        _scan(client, png_bytes)
        assert z["gesendet"] == 2
        assert _zeile("2099-05-08") == (2, 11)
        assert _zeile("2099-05-09") is None
    finally:
        _tag_setzen("2099-05-09", None)


# ── Nacharbeit 2 ─────────────────────────────────────────────────────────────


def test_buchungen_laufen_ausserhalb_der_ereignisschleife(client, gemini_netz, png_bytes, monkeypatch):
    # Blindprüfer NA1 (WICHTIG): Eine Buchung kann bis zur Sperrfrist bzw. bis zum
    # Pool-Timeout warten — liefe sie auf der Ereignisschleife, hielte sie alle
    # anderen Anfragen an. Beide Buchungen müssen in einem Thread ohne laufende
    # Schleife stattfinden.
    import asyncio

    einrichten, z = gemini_netz
    einrichten("2099-05-10", None, 0, [httpx.Response(200, json=_OK)])
    auf_schleife = []

    def beobachte(fn):
        def huelle(*args):
            try:
                asyncio.get_running_loop()
                auf_schleife.append(fn.__name__)
            except RuntimeError:
                pass
            return fn(*args)
        return huelle

    monkeypatch.setattr(scan_api, "_versuch_buchen", beobachte(scan_api._versuch_buchen))
    monkeypatch.setattr(scan_api, "_tokens_buchen", beobachte(scan_api._tokens_buchen))
    body = _scan(client, png_bytes)
    assert body["engine"] == "gemini"
    assert _zeile("2099-05-10") == (1, 11), "beide Buchungen müssen gelaufen sein"
    assert auf_schleife == [], f"auf der Ereignisschleife gebucht: {auf_schleife}"


def test_abgelehnter_versuch_zaehlt_nicht_im_live_fenster(client, gemini_netz, png_bytes):
    # Blindprüfer NA1 (NIT): RPM zählt nur gesendete Versuche.
    einrichten, z = gemini_netz
    einrichten("2099-05-11", (5, 0), 5, [httpx.Response(200, json=_OK)])
    rpm_vorher, _ = gemini_rate.snapshot()
    body = _scan(client, png_bytes)
    assert body["hinweis_art"] == "tageslimit"
    rpm, _ = gemini_rate.snapshot()
    assert rpm <= rpm_vorher  # <=: ältere Einträge können währenddessen aus dem 60-s-Fenster fallen
