"""
Gemini-Tageslimit durchsetzen + Content-Type-Validierung am Scan (Issue #3).
Gemini wird gemockt — kein echter API-Call.
"""

from datetime import datetime, timezone

import pytest

from app.database import SessionLocal
from app.models.gemini_usage import GeminiUsage
from app.services.scan import gemini
from app.services.scan.gemini import GeminiResult
from app.services.zahlen import INT4_MAX


def _today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


@pytest.fixture()
def gemini_calls(monkeypatch):
    """Gemini als aktiviert simulieren; Aufrufe zählen statt echter API-Calls."""
    calls: list[str] = []

    async def fake_extract(data, api_key, model=None, mime_type="image/jpeg", *, vor_versuch=None):
        # #145: wie das echte extract — vor dem Senden bucht der Aufrufer den
        # Versuch; lehnt er ab (Tageslimit), wird nichts gesendet.
        if vor_versuch is not None:
            art = await vor_versuch()
            if art is not None:
                return GeminiResult(None, None, art)
        calls.append(mime_type)
        return GeminiResult([], 7)  # keine Karten erkannt, 7 Tokens verbraucht

    monkeypatch.setattr(gemini, "is_enabled", lambda key: True)
    monkeypatch.setattr(gemini, "extract", fake_extract)
    return calls


@pytest.fixture()
def tageszaehler_zurueck():
    """Heutige Zeile in gemini_usage vorher merken, nachher genau so zurücklegen
    (auch wenn der Test scheitert) — samt den Buchungen des Tests selbst.
    Gab es vorher keine Zeile, bleibt keine stehen (#141 NA1, Fremdprüfer)."""
    db = SessionLocal()
    try:
        row = db.get(GeminiUsage, _today())
        prev = (row.requests, row.tokens) if row else None
    finally:
        db.close()

    yield

    db = SessionLocal()
    try:
        row = db.get(GeminiUsage, _today())
        if row is not None:
            if prev is not None:
                row.requests, row.tokens = prev
            else:
                db.delete(row)
        elif prev is not None:
            db.add(GeminiUsage(day=_today(), requests=prev[0], tokens=prev[1]))
        db.commit()
    finally:
        db.close()


@pytest.fixture()
def daily_limit_reached(client, tageszaehler_zurueck):
    """Limit 1 setzen + heutigen Zähler auf 1 → Limit erreicht; danach den
    vorherigen ROHWERT der Einstellung zurücklegen (#141 NA1: vorher immer 0)
    und den Zähler über tageszaehler_zurueck."""
    from app.models.setting import AppSetting

    db = SessionLocal()
    try:
        row = db.get(AppSetting, "gemini_daily_limit")
        limit_vorher = row.value if row else None
    finally:
        db.close()

    r = client.put("/api/v1/settings", json={"gemini_daily_limit": 1})
    assert r.status_code == 200
    db = SessionLocal()
    try:
        row = db.get(GeminiUsage, _today())
        if row:
            row.requests = 1
        else:
            db.add(GeminiUsage(day=_today(), requests=1, tokens=0))
        db.commit()
    finally:
        db.close()

    yield

    db = SessionLocal()
    try:
        row = db.get(AppSetting, "gemini_daily_limit")
        if limit_vorher is None:
            if row is not None:
                db.delete(row)
        elif row is not None:
            row.value = limit_vorher
        else:
            db.add(AppSetting(key="gemini_daily_limit", value=limit_vorher))
        db.commit()
    finally:
        db.close()


def test_scan_limit_falls_back_to_ocr(client, gemini_calls, daily_limit_reached, png_bytes):
    """Limit erreicht → Gemini wird NICHT gerufen, OCR-Fallback + Hinweis."""
    r = client.post(
        "/api/v1/scan",
        files={"file": ("scan.png", png_bytes, "image/png")},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert gemini_calls == [], "Gemini darf bei erreichtem Limit nicht gerufen werden"
    assert body["engine"] == "ocr"
    assert body["limit_erreicht"] is True
    assert body["hinweis"]


def test_scan_below_limit_uses_gemini(client, gemini_calls, tageszaehler_zurueck, png_bytes):
    """Ohne Limit (0 = unbegrenzt) läuft der Scan über Gemini + Usage-Buchung."""
    usage_before = client.get("/api/v1/scan/usage").json()["today"]

    r = client.post(
        "/api/v1/scan",
        files={"file": ("scan.png", png_bytes, "image/png")},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert gemini_calls == ["image/png"]
    assert body["engine"] == "gemini"
    assert body["limit_erreicht"] is False
    assert body["hinweis"] is None

    # Der Aufrufer bucht (Issue #9: aus gemini.py gehoben; #145: je Versuch)
    usage_after = client.get("/api/v1/scan/usage").json()["today"]
    assert usage_after["requests"] == usage_before["requests"] + 1
    assert usage_after["tokens"] == usage_before["tokens"] + 7


def test_scan_rejects_non_image_content_type(client, png_bytes):
    r = client.post(
        "/api/v1/scan",
        files={"file": ("scan.txt", png_bytes, "text/plain")},
    )
    assert r.status_code == 400


# ── #139: Durchsetzung mit einem Wert aus einem Alt-Backup ───────────────────


@pytest.fixture()
def limit_roh(client, daily_limit_reached):
    """gemini_daily_limit ROH in die DB schreiben (wie ein Restore), danach zurück.

    Hängt AUSDRÜCKLICH an daily_limit_reached: So baut pytest dieses Fixture
    immer danach auf und davor ab — unabhängig von der Reihenfolge der
    Testparameter (Blindprüfer #139 NA1: vertauscht blieb Limit 1 stehen).
    Ob der Wert ankam, belegt jeder Test über GET /settings (eine andere
    Session); das Zurücklesen hier fängt nur ein fehlgeschlagenes Schreiben.
    """
    from app.models.setting import AppSetting

    zustand = {}

    def setzen(wert):
        db = SessionLocal()
        try:
            row = db.get(AppSetting, "gemini_daily_limit")
            # daily_limit_reached hat das Limit über die API gesetzt — die Zeile
            # gibt es also immer (#141 Punkt 4: der Zweig „keine Zeile" war tot).
            assert row is not None, "daily_limit_reached legt die Zeile an"
            if "vorher" not in zustand:
                zustand["vorher"] = row.value
            row.value = wert
            db.commit()
            gespeichert = db.get(AppSetting, "gemini_daily_limit").value
        finally:
            db.close()
        assert gespeichert == wert, "Rohwert kam nicht in der Datenbank an"

    yield setzen

    if "vorher" in zustand:
        db = SessionLocal()
        try:
            row = db.get(AppSetting, "gemini_daily_limit")
            if row is not None:
                row.value = zustand["vorher"]
            db.commit()
        finally:
            db.close()


# Die drei Fälle starten bei „Limit 1 über die API, heute 1 Anfrage" (= erreicht);
# der dritte stellt das Limit vorher über die API auf 0. Erst der ROHWERT
# entscheidet das Ergebnis. daily_limit_reached setzt danach auch den
# Tageszähler zurück (inkl. der Buchung dieses Scans).


def _tageszaehler_setzen(anfragen: int) -> None:
    db = SessionLocal()
    try:
        row = db.get(GeminiUsage, _today())
        row.requests = anfragen
        db.commit()
    finally:
        db.close()


@pytest.mark.parametrize("roh", ["²", "1__0", "_10", "+ 2"])
def test_scan_mit_unlesbarem_limit_laeuft_ueber_gemini(client, gemini_calls, limit_roh, png_bytes,
                                                        roh):
    # #124/#139: vorher warf int("²") in der Limit-Prüfung → jeder Scan 500.
    # Unlesbar = 0 = UNBEGRENZT, wie die Einstellungsseite es anzeigt. Ein sehr
    # hoher Tageszähler trennt „unbegrenzt" von „irgendein Ersatz-Limit"
    # (Blindprüfer #139 NA1: Ersatzwert 1500 oder „or 5" blieb sonst grün).
    # #141 Punkt 3: INT4_MAX statt 10**6 — der höchste Wert der Spalte, auf dem
    # auch die Buchung deckelt. Jedes Ersatz-Limit von 1 bis INT4_MAX gilt damit
    # als erreicht, nur „unbegrenzt" lässt Gemini laufen (NA1, Fremdprüfer:
    # mit INT4_MAX - 1 blieb ein Ersatz-Limit INT4_MAX grün).
    # #141 NA1 (Blindprüfer): „1__0", „_10", „+ 2" lehnt die Seite ab (0); eine
    # eigene Lesart, die „+", „_" und Leerraum ENTFERNT, läse 10 bzw. 2 und
    # sperrte. Beispielwerte trennen nicht JEDE denkbare Lesart — nur die, die
    # hier oder im Sperr-Test unten als Rohwert stehen.
    _tageszaehler_setzen(INT4_MAX)
    limit_roh(roh)
    assert client.get("/api/v1/settings").json()["gemini_daily_limit"] == 0
    r = client.post("/api/v1/scan", files={"file": ("scan.png", png_bytes, "image/png")})
    assert r.status_code == 200, r.text
    assert gemini_calls == ["image/png"], "unlesbar = unbegrenzt: Gemini muss laufen"
    assert r.json()["limit_erreicht"] is False


def test_scan_setzt_das_limit_durch_das_die_seite_anzeigt(client, gemini_calls, limit_roh,
                                                           png_bytes):
    # „+2" zeigt die Einstellungsseite als 2 an — die Durchsetzung muss dasselbe
    # lesen: bei 1 Anfrage heute ist das Limit 2 NICHT erreicht (#139 Punkt 1).
    limit_roh("+2")
    assert client.get("/api/v1/settings").json()["gemini_daily_limit"] == 2
    r = client.post("/api/v1/scan", files={"file": ("scan.png", png_bytes, "image/png")})
    assert r.status_code == 200, r.text
    assert gemini_calls == ["image/png"], "Limit 2 bei 1 Anfrage heute: Gemini muss laufen"
    assert r.json()["limit_erreicht"] is False


@pytest.mark.parametrize("roh, limit", [("+1", 1), ("1_0", 10), (" 2 ", 2)])
def test_scan_sperrt_mit_dem_rohwert_den_die_seite_anzeigt(client, gemini_calls, limit_roh,
                                                            png_bytes, roh, limit):
    # Gegenrichtung: über die API unbegrenzt (0), heute genau `limit` Anfragen;
    # erst der Rohwert SPERRT. Liest die Durchsetzung ihn anders als die Seite
    # (z. B. als unlesbar → 0 = unbegrenzt), liefe Gemini — Mutationsprobe #139.
    # #141 Punkt 2: „+1" allein ließ eine eigene Lesart grün, die nur „+"
    # annimmt; „1_0" (Unterstrich) und „ 2 " (Leerraum) trennen auch die. Die
    # Gegenrichtung (Lesart, die zu viel annimmt) prüft der Unlesbar-Test oben.
    assert client.put("/api/v1/settings", json={"gemini_daily_limit": 0}).status_code == 200
    _tageszaehler_setzen(limit)
    limit_roh(roh)
    assert client.get("/api/v1/settings").json()["gemini_daily_limit"] == limit
    r = client.post("/api/v1/scan", files={"file": ("scan.png", png_bytes, "image/png")})
    assert r.status_code == 200, r.text
    assert gemini_calls == [], f"Limit {limit} bei {limit} Anfragen heute: Gemini darf nicht laufen"
    assert r.json()["limit_erreicht"] is True
