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


def _today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


@pytest.fixture()
def gemini_calls(monkeypatch):
    """Gemini als aktiviert simulieren; Aufrufe zählen statt echter API-Calls."""
    calls: list[str] = []

    async def fake_extract(data, api_key, model=None, mime_type="image/jpeg"):
        calls.append(mime_type)
        return GeminiResult([], 7)  # keine Karten erkannt, 7 Tokens verbraucht

    monkeypatch.setattr(gemini, "is_enabled", lambda key: True)
    monkeypatch.setattr(gemini, "extract", fake_extract)
    return calls


@pytest.fixture()
def daily_limit_reached(client):
    """Limit 1 setzen + heutigen Zähler auf 1 → Limit erreicht; danach zurücksetzen."""
    r = client.put("/api/v1/settings", json={"gemini_daily_limit": 1})
    assert r.status_code == 200
    db = SessionLocal()
    try:
        row = db.get(GeminiUsage, _today())
        prev = (row.requests, row.tokens) if row else None
        if row:
            row.requests = 1
        else:
            db.add(GeminiUsage(day=_today(), requests=1, tokens=0))
        db.commit()
    finally:
        db.close()

    yield

    client.put("/api/v1/settings", json={"gemini_daily_limit": 0})
    db = SessionLocal()
    try:
        row = db.get(GeminiUsage, _today())
        if row:
            if prev is not None:
                row.requests, row.tokens = prev
            else:
                db.delete(row)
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


def test_scan_below_limit_uses_gemini(client, gemini_calls, png_bytes):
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

    # _record_usage wurde vom Aufrufer gebucht (Issue #9: aus gemini.py gehoben)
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
            if "vorher" not in zustand:
                zustand["vorher"] = row.value if row else None
            if row:
                row.value = wert
            else:
                db.add(AppSetting(key="gemini_daily_limit", value=wert))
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
            if zustand["vorher"] is None:
                if row is not None:
                    db.delete(row)  # vorher gab es keine Zeile — keine hinterlassen
            elif row is not None:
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


def test_scan_mit_unlesbarem_limit_laeuft_ueber_gemini(client, gemini_calls, limit_roh, png_bytes):
    # #124/#139: vorher warf int("²") in _gemini_limit_reached → jeder Scan 500.
    # Unlesbar = 0 = UNBEGRENZT, wie die Einstellungsseite es anzeigt. Ein sehr
    # hoher Tageszähler trennt „unbegrenzt" von „irgendein Ersatz-Limit"
    # (Blindprüfer #139 NA1: Ersatzwert 1500 oder „or 5" blieb sonst grün).
    _tageszaehler_setzen(10**6)
    limit_roh("²")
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


def test_scan_sperrt_mit_dem_rohwert_den_die_seite_anzeigt(client, gemini_calls, limit_roh,
                                                            png_bytes):
    # Gegenrichtung: über die API unbegrenzt (0), heute 1 Anfrage; erst der
    # Rohwert „+1" SPERRT. Liest die Durchsetzung „+1" anders als die Seite
    # (z. B. als unlesbar → 0 = unbegrenzt), liefe Gemini — Mutationsprobe #139.
    assert client.put("/api/v1/settings", json={"gemini_daily_limit": 0}).status_code == 200
    limit_roh("+1")
    assert client.get("/api/v1/settings").json()["gemini_daily_limit"] == 1
    r = client.post("/api/v1/scan", files={"file": ("scan.png", png_bytes, "image/png")})
    assert r.status_code == 200, r.text
    assert gemini_calls == [], "Limit 1 bei 1 Anfrage heute: Gemini darf nicht laufen"
    assert r.json()["limit_erreicht"] is True
